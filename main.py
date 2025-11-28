import os
import pdfplumber
import json
import asyncio
from openai import AsyncAzureOpenAI
from jinja2 import Template
from docx import Document
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas
from dotenv import load_dotenv
from datetime import datetime
from db import fetch_db_data, fetch_appeal_automation_data
from dataclasses import dataclass
from typing import Dict, Any
import re
from audit import create_audit_log
import pypdfium2 as pdfium
import pytesseract
import aiofiles

# Load env
load_dotenv()

AZURE_API_KEY = os.getenv("AZURE_OPENAI_API_KEY")
AZURE_API_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT")
AZURE_API_VERSION = os.getenv("AZURE_OPENAI_VERSION")
DOB_OUTPUT_FORMAT = os.getenv("DOB_OUTPUT_FORMAT", "%m/%d/%Y")
# Azure OpenAI deployment name for chat-completions (deployment, not base model)
AZURE_DEPLOYMENT_CHAT = os.getenv("AZURE_OPENAI_DEPLOYMENT_CHAT")

# Configure Tesseract executable: do not hardcode paths
import shutil
_tess_cmd = os.getenv("TESSERACT_CMD")
if _tess_cmd:
    pytesseract.pytesseract.tesseract_cmd = _tess_cmd
elif not shutil.which("tesseract"):
    raise RuntimeError(
        "Tesseract not found. Set TESSERACT_CMD or add 'tesseract' to PATH."
    )

# ---------------------------
# Read Medical Record PDF
# ---------------------------
async def read_document_pdf(filepath, use_ocr=False, min_chars: int = 180):
    """Read text from a single PDF file with sequential fallbacks.

    Order:
    1) pdfplumber → if good enough, return
    2) pypdfium2 text extraction → if good enough, return
    3) OCR via Tesseract (only if use_ocr=True) → if good enough, return

    If none meet the quality threshold, return the longest non-empty attempt.
    """
    def _read_sync():
        if not os.path.exists(filepath):
            return ""

        def is_good(text: str) -> bool:
            if not text:
                return False
            s = text.strip()
            if len(s) >= min_chars:
                return True
            # Fallback heuristic: number of word-tokens
            try:
                tokens = re.findall(r"[A-Za-z0-9]{3,}", s)
                if len(tokens) >= 35:
                    return True
            except Exception:
                pass
            return False

        attempts = []  # (name, text)

        # 1) pdfplumber
        try:
            with pdfplumber.open(filepath) as pdf:
                text_pp = []
                for page in pdf.pages:
                    page_text = page.extract_text() or ""
                    if page_text:
                        text_pp.append(page_text)
            text_pp = "\n".join(text_pp).strip()
            if is_good(text_pp):
                return text_pp
            attempts.append(("pdfplumber", text_pp))
        except Exception:
            attempts.append(("pdfplumber", ""))

        # 2) pypdfium2 (layout text)
        try:
            pdf = pdfium.PdfDocument(filepath)
            text_pf = ""
            for i in range(len(pdf)):
                page = pdf[i]
                tp = page.get_textpage()
                text_pf += tp.get_text_range() + "\n"
            text_pf = text_pf.strip()
            if is_good(text_pf):
                return text_pf
            attempts.append(("pypdfium2", text_pf))
        except Exception:
            attempts.append(("pypdfium2", ""))

        # 3) OCR (heavy)
        if use_ocr:
            try:
                pdf = pdfium.PdfDocument(filepath)
                ocr_text = ""
                tesseract_cfg = "--oem 3 --psm 6"
                for i in range(len(pdf)):
                    page = pdf[i]
                    pil_image = page.render(scale=3).to_pil()
                    for angle in (0, 90, 180, 270):
                        img = pil_image if angle == 0 else pil_image.rotate(angle, expand=True)
                        ocr_text += pytesseract.image_to_string(img, lang="eng", config=tesseract_cfg) + "\n"
                ocr_text = ocr_text.strip()
                if is_good(ocr_text):
                    return ocr_text
                attempts.append(("ocr", ocr_text))
            except Exception:
                attempts.append(("ocr", ""))

        # Return the longest non-empty attempt if quality not met
        if attempts:
            longest = max(attempts, key=lambda kv: len(kv[1] or ""))
            return (longest[1] or "").strip()
        return ""
    
    return await asyncio.to_thread(_read_sync)

def get_appeal_base_dir(provider_patient_id):
    """Return the directory where source PDFs live.

    APPEAL_BASE_DIR must be provided via environment; no hardcoded external path.
    In Docker, set APPEAL_BASE_DIR to /app/Appeal and bind mount your host folder.
    """
    root = os.getenv("APPEAL_BASE_DIR")
    if not root:
        raise RuntimeError(
            "APPEAL_BASE_DIR is not set. Configure it via environment (or .env)."
        )
    return os.path.join(root, str(provider_patient_id))

async def read_medical_pdf(provider_patient_id):
    """Read all document types for a patient and combine the text."""
    base_dir = get_appeal_base_dir(provider_patient_id)
    
    combined_text = ""
    
    # Read Medical Records (MRI.pdf)
    mr_path = os.path.join(base_dir, f"{provider_patient_id}_MRI.pdf")
    mr_text = await read_document_pdf(mr_path, use_ocr=True)
    if mr_text:
        combined_text += f"=== MEDICAL RECORDS ===\n{mr_text}\n\n"
    
    # Read EOB
    eob_path = os.path.join(base_dir, f"{provider_patient_id}_EOB.pdf")
    eob_text = await read_document_pdf(eob_path, use_ocr=False)
    if eob_text:
        combined_text += f"=== EOB ===\n{eob_text}\n\n"
    
    # Read Referral Documents
    referral_path = os.path.join(base_dir, f"referral_{provider_patient_id}.pdf")
    referral_text = await read_document_pdf(referral_path, use_ocr=True)
    if referral_text:
        combined_text += f"=== REFERRAL DOCUMENTS ===\n{referral_text}\n\n"
    
    return combined_text

# ---------------------------
# Normalize Fields
# ---------------------------
def normalize_fields(fields):
    if fields.get("DOB"):
        dob_value = str(fields["DOB"]).strip()
        parsed = None
        for fmt in [
            "%d-%b-%Y", "%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%b %d, %Y"
        ]:
            try:
                parsed = datetime.strptime(dob_value, fmt)
                break
            except Exception:
                continue
        if parsed:
            try:
                fields["DOB"] = parsed.strftime(DOB_OUTPUT_FORMAT)
            except Exception:
                # Fallback to MM/DD/YYYY if provided format is invalid
                fields["DOB"] = parsed.strftime("%m/%d/%Y")

    if fields.get("DOS"):
        try:
            fields["DOS"] = datetime.strptime(fields["DOS"], "%m/%d/%Y").strftime("%m/%d/%Y")
        except:
            pass

    if fields.get("Billed_Amount"):
        amt = str(fields["Billed_Amount"]).strip()
        if amt and not amt.startswith("$"):
            fields["Billed_Amount"] = f"${amt}"

    # Clean Referred_Doctor to keep only the provider's name (ignore numeric IDs/NPI)
    if fields.get("Referred_Doctor"):
        ref_val = str(fields["Referred_Doctor"]).strip()
        # Drop all digits anywhere
        ref_val = re.sub(r"\d+", "", ref_val)
        # Remove brackets with numbers like (NPI 1234567890)
        ref_val = re.sub(r"\([^)]*\d+[^)]*\)", "", ref_val)
        # Collapse multiple spaces/commas and trim
        ref_val = re.sub(r"\s{2,}", " ", ref_val)
        ref_val = ref_val.strip(" ,-")
        fields["Referred_Doctor"] = ref_val

    return fields

# ---------------------------
# User DOB input formatter
# ---------------------------
def format_dob_input(text):
    s = str(text).strip()
    digits = re.sub(r"\D", "", s)
    # Handle common compact forms: MMDDYY, MMDDYYYY, DDMMYYYY, YYYYMMDD
    if len(digits) == 6:  # assume MMDDYY
        mm, dd, yy = digits[:2], digits[2:4], digits[4:6]
        return f"{mm}/{dd}/{yy}"
    if len(digits) == 8:
        # Try MMDDYYYY first
        mm, dd, yyyy = digits[:2], digits[2:4], digits[4:8]
        try:
            datetime.strptime(f"{mm}/{dd}/{yyyy}", "%m/%d/%Y")
            return f"{mm}/{dd}/{yyyy}"
        except Exception:
            # Fallback: try DDMMYYYY
            dd, mm, yyyy = digits[:2], digits[2:4], digits[4:8]
            try:
                datetime.strptime(f"{dd}/{mm}/{yyyy}", "%d/%m/%Y")
                return f"{dd}/{mm}/{yyyy}"
            except Exception:
                # Fallback: try YYYYMMDD
                yyyy, mm, dd = digits[:4], digits[4:6], digits[6:8]
                return f"{mm}/{dd}/{yyyy}"
    # If already has separators, return as is
    if "/" in s or "-" in s:
        return s
    return s

# ---------------------------
# Ensure User Input
# ---------------------------
def ensure_fields(fields, required_keys):
    for key in required_keys:
        if not fields.get(key) or str(fields[key]).strip() == "":
            user_val = input(f"Enter {key}: ")
            if key == "DOB":
                # Auto-insert separators for digit-only inputs like 120625 → 12/06/25
                fields[key] = format_dob_input(user_val)
            else:
                fields[key] = user_val

    if fields.get("Reason"):
        reason = fields["Reason"]
        if "-" in reason:
            fields["Denial_Reason"] = reason.split("-", 1)[1].strip()
        else:
            fields["Denial_Reason"] = reason.strip()
    else:
        fields["Denial_Reason"] = ""
    return fields

# ---------------------------
# Validate Fields
# ---------------------------
def validate_fields(fields, source_log=None):
    if source_log is None:
        source_log = {}
    errors = []

    if fields.get("DOB"):
        try:
            datetime.strptime(fields["DOB"], "%m/%d/%Y")
        except ValueError:
            errors.append(f"Invalid DOB format: {fields['DOB']}")
            source_log["DOB"] = "User (invalid auto) → corrected"

    if fields.get("Billed_Amount"):
        amt = re.sub(r"[^\d.]", "", str(fields["Billed_Amount"]))
        if amt:
            fields["Billed_Amount"] = f"${amt}"
        else:
            errors.append(f"Invalid Billed_Amount: {fields['Billed_Amount']}")

    if fields.get("CPT_Code"):
        if not re.match(r"^\d{5}$", str(fields["CPT_Code"]).strip()):
            errors.append(f"Invalid CPT_Code: {fields['CPT_Code']}")

    if fields.get("Units"):
        try:
            fields["Units"] = int(fields["Units"])
            if fields["Units"] <= 0:
                errors.append("Units must be positive")
        except:
            errors.append(f"Invalid Units: {fields['Units']}")

    return fields, errors, source_log

# ---------------------------
# Text sanitization (fix mojibake like "patientâ€™s" → "patient’s")
# ---------------------------
def sanitize_text(text):
    if not isinstance(text, str):
        return text
    replacements = {
        "â€™": "’",  # right single quote
        "â€˜": "‘",  # left single quote
        "â€œ": "“",  # left double quote
        "â€\x9d": "”",  # right double quote (rare encoded form)
        "â€�": "”",
        "â€“": "–",  # en dash
        "â€”": "—",  # em dash
        "â€¦": "…",  # ellipsis
        "Â": "",     # stray control when UTF-8 misread as cp1252
    }
    for bad, good in replacements.items():
        text = text.replace(bad, good)
    return text

# ---------------------------
# Derive Denial_Reason
# ---------------------------
def derive_denial_reason(fields, ar_notes_text):
    # 1) Use explicit Reason if present
    reason = str(fields.get("Reason", "")).strip()
    if reason:
        # If text like "No Auth - Lack of prior authorization" keep right side
        if "-" in reason:
            reason = reason.split("-", 1)[-1].strip()
        return reason

    # 2) Prefer Denial_Code_Text when available (more up-to-date than category)
    code_text = str(fields.get("Denial_Code_Text", "")).strip()
    if code_text:
        # Use LLM-lite heuristics first; else fall back to AI downstream
        if re.search(r"timely|late\s*fil(ing)?|tfl", code_text, flags=re.I):
            return "Past timely filing"
        if re.search(r"auth(orization)?\s*(not\s*obtained|required)", code_text, flags=re.I):
            # Leave nuanced wording to AI template; return generic
            return "Prior authorization issue"

    # 3) Infer from normalized Denial_Category
    category = str(fields.get("Denial_Category", "")).lower()
    if category == "no auth":
        return "Lack of prior authorization"
    if category == "medical necessity":
        return "Medical necessity not established"

    # 4) Try to parse from AR notes patterns
    text = str(ar_notes_text or "")
    patterns = [
        r"denied due to\s*[:\-]?\s*(.+)",
        r"denial reason\s*[:\-]?\s*(.+)",
        r"reason\s*[:\-]?\s*(.+)"
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.I)
        if m:
            extracted = m.group(1).strip()
            # Clamp overly long sentences
            return extracted.split(".")[0][:140]

    # 5) As a last resort, empty and let user fill
    return ""

# ---------------------------
# LLM Extraction
# ---------------------------
async def extract_fields_with_llm(db_data, med_text):
    client = AsyncAzureOpenAI(
        api_key=AZURE_API_KEY,
        api_version=AZURE_API_VERSION,
        azure_endpoint=AZURE_API_ENDPOINT
    )

    prompt = f"""
You are a medical billing assistant helping create insurance appeal letters.

Use BOTH AR Notes and Medical Records:
- Prefer AR Notes/DB for admin fields (Submission_Mode, Denial_Type/Category)
- Prefer Medical Records for clinical fields (Procedure, Units, CPT, Clinical_Findings, Diagnosis_Codes)
- Do not invent. If unknown, leave empty string.

Write concise, natural, insurer-friendly prose (no verbatim copying):
- Procedure: ≤30 words
- Service_Justification: ≤30 words
- Clinical_Findings: ≤40 words (only key positives)

Also decide which sections are NOT required for this denial subtype (e.g., in some No Auth cases CPT details or Diagnosis may be irrelevant). Include an array of keys to omit and a brief note explaining why.

Return a single JSON object with EXACTLY these keys (always include all keys; use empty string if unknown):
{{
  "Units": "",
  "CPT_Code": "",
  "CPT_Description": "",
  "Procedure": "",
  "Service_Justification": "",
  "Clinical_Findings": "",
  "Medical_Necessity_Justification": "",
  "Omit": [],                      
  "Omission_Notes": ""            
}}
Return JSON only (no text outside JSON).

    AR Notes:
{db_data.get("AR_Notes", "")}

    Medical Record:
{med_text[:8000]}
    """

    response = await client.chat.completions.create(
        model=AZURE_DEPLOYMENT_CHAT or "gpt-4.1",
        messages=[{"role": "user", "content": prompt}],
        temperature=0
    )
    try:
        return json.loads(response.choices[0].message.content)
    except Exception:
        return {}

# ---------------------------
# Denial category normalization
# ---------------------------
def get_normalized_denial_category(fields):
    value = (fields.get("Denial_Category") or fields.get("Denial_Type") or "").lower()
    value = value.strip()
    if "auth" in value:
        return "no auth"
    if "medical" in value and "necess" in value:
        return "medical necessity"
    return value

# ---------------------------
# LLM Rewrite
# ---------------------------
async def rewrite_fields_for_letter(fields):
    client = AsyncAzureOpenAI(
        api_key=AZURE_API_KEY,
        api_version=AZURE_API_VERSION,
        azure_endpoint=AZURE_API_ENDPOINT
    )

    prompt = f"""
Rewrite ALL extracted fields into clear, natural clinician-style prose (no verbatim copying).

Global rules:
- Be precise and insurer-friendly; expand unclear abbreviations
- Keep each field concise; remove fluff and irrelevant negatives
- No bullet points, quotes, or headings; plain sentences only

Per-field brevity:
- Procedure: ≤20 words, 1 sentence
- Service_Justification: ≤40 words, 1–2 sentences, focus on why necessary
- Clinical_Findings: ≤60 words, 1–2 sentences, only key positive/relevant findings
- Medical_Necessity_Justification: ≤60 words, tie findings to necessity

Input Data:
- Procedure: {fields.get("Procedure","")}
- Service Justification: {fields.get("Service_Justification","")}
- Clinical Findings (raw): {fields.get("Clinical_Findings","")}
- Medical Necessity Justification: {fields.get("Medical_Necessity_Justification","")}

Return JSON only:
{{
  "Procedure": "",
  "Service_Justification": "",
  "Clinical_Findings": "",
  "Medical_Necessity_Justification": ""
}}
    """

    response = await client.chat.completions.create(
        model=AZURE_DEPLOYMENT_CHAT or "gpt-4.1",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3
    )
    try:
        rewritten = json.loads(response.choices[0].message.content)
        fields["Raw_Extracted"] = {
            "Procedure": fields.get("Procedure", ""),
            "Service_Justification": fields.get("Service_Justification", ""),
            "Clinical_Findings": fields.get("Clinical_Findings", ""),
            "Medical_Necessity_Justification": fields.get("Medical_Necessity_Justification", "")
        }
        fields.update({k: v for k, v in rewritten.items() if k not in ("Omit","Omission_Notes") and v})
        # Apply omissions if model advises
        omit_keys = rewritten.get("Omit") or []
        if isinstance(omit_keys, list):
            for key in omit_keys:
                if key in fields:
                    fields[key] = ""
            # expose omissions for UI diagnostics
            fields["Omit"] = omit_keys
        if rewritten.get("Omission_Notes"):
            fields["Omission_Notes"] = rewritten["Omission_Notes"]
    except Exception as e:
        print(f"⚠️ Rewrite failed: {e}")
    return fields

# ---------------------------
# Heuristic fallback extraction from medical text
# ---------------------------
def fallback_extract_from_medical_text(med_text):
    out = {}
    try:
        # CPT code: 5 digits
        m = re.search(r"\b(\d{5})\b", med_text)
        if m:
            out.setdefault("CPT_Code", m.group(1))

        # Units: look for 'units' pattern
        m = re.search(r"\b(\d{1,3})\s*units?\b", med_text, flags=re.I)
        if m:
            out.setdefault("Units", m.group(1))
    except Exception:
        pass
    return out

# ---------------------------
# Coerce non-string values to strings or empty for expected string fields
# ---------------------------
def coerce_string_fields(fields_dict, keys):
    for k in keys:
        v = fields_dict.get(k)
        if isinstance(v, (dict, list)):
            fields_dict[k] = ""
        elif v is None:
            fields_dict[k] = ""
        elif isinstance(v, str) and v.strip() in ("{}", "[]"):
            fields_dict[k] = ""
    return fields_dict
# ---------------------------
# Extract key fields from AR Notes
# ---------------------------
def extract_from_ar_notes(ar_text):
    out = {}
    if not ar_text:
        return out
    text = str(ar_text)
    try:
        # CPT code (5 digits)
        m = re.search(r"\b(\d{5})\b", text)
        if m:
            out["CPT_Code"] = m.group(1)

        # Units pattern
        m = re.search(r"\b(\d{1,3})\s*units?\b", text, flags=re.I)
        if m:
            out["Units"] = m.group(1)
    except Exception:
        pass
    return out

# ---------------------------
# AI Template Selection
# ---------------------------
async def select_template_with_ai(fields, ar_notes_text):
    """Use AI to select the most appropriate template based on AR notes and denial context"""
    client = AsyncAzureOpenAI(
        api_key=AZURE_API_KEY,
        api_version=AZURE_API_VERSION,
        azure_endpoint=AZURE_API_ENDPOINT
    )

    denial_category = fields.get("Denial_Category", "").lower()
    # Use Denial_Code_Text as an override hint if present
    denial_hint = (fields.get("Denial_Code_Text", "") or "").lower()
    
    if "tfl" in denial_category or "timely" in fields.get("Denial_Reason"," ").lower() or "timely" in denial_hint or "late" in denial_hint:
        prompt = f"""
Analyze AR Notes and brief context to choose the best Timely Filing (TFL) template:

Template A (tfl_incorrect_payer_billed.txt): use when claim first sent to wrong/misrouted payer then resent to correct payer after deadline. Clues: "misrouted", "incorrect payer", "sent to UHC then Wellmed", "IPA", "resent".

Template B (tfl_courtesy_appeal.txt): use when internal/technical glitch delayed initial submission (e.g., billing software/queue error). Clues: "software glitch", "EXA", "not queued", "missed from batch", "courtesy appeal".

Template C (tfl_corrected_claim_after_tfl.txt): use when original claim timely but denied (e.g., coding), then corrected claim submitted after deadline. Clues: "corrected claim", "coding issue", "resubmitted", "after TFL".

AR Notes: {ar_notes_text[:2000]}
Denial Reason: {fields.get("Denial_Reason", "")}

Return only one filename among: tfl_incorrect_payer_billed.txt, tfl_courtesy_appeal.txt, tfl_corrected_claim_after_tfl.txt
"""
    elif "auth" in denial_category or "auth" in denial_hint:
        prompt = f"""
Analyze the AR Notes and determine which "No Auth" template to use:

Template 1 (auth_not_required.txt): Use when authorization was NOT REQUIRED
- Look for: "no authorization needed", "evicore confirmed", "no auth required", "authorization not needed"
- Key indicators: Clear confirmation that auth was not required for this specific case

Template 2 (auth_not_obtained.txt): Use when authorization was REQUIRED but NOT OBTAINED
- Look for: "urgent", "emergency", "critical condition", "retrospective authorization", "medical urgency"
- Key indicators: Authorization was needed but procedure was done due to medical urgency

AR Notes: {ar_notes_text[:2000]}
Denial Reason: {fields.get("Denial_Reason", "")}

Return only the template filename (e.g., "auth_not_required.txt" or "auth_not_obtained.txt")
"""
    elif "medical necessity" in denial_category:
        # Use the existing medical necessity template
        return "templates/medical_necessity.txt"
    else:
        # No generic fallback; prefer a known, present template
        return "templates/medical_necessity.txt"

    if "tfl" in denial_category or "timely" in fields.get("Denial_Reason"," ").lower():
        try:
            response = await client.chat.completions.create(
                model=AZURE_DEPLOYMENT_CHAT or "gpt-4o",
                messages=[{"role": "user", "content": prompt}],
                temperature=0
            )
            selected = response.choices[0].message.content.strip().lower()
            if "incorrect_payer" in selected or "misrouted" in selected:
                return "templates/tfl_incorrect_payer_billed.txt"
            if "courtesy" in selected or "glitch" in selected or "software" in selected:
                return "templates/tfl_courtesy_appeal.txt"
            if "corrected" in selected or "coding" in selected:
                return "templates/tfl_corrected_claim_after_tfl.txt"
            return "templates/tfl_courtesy_appeal.txt"
        except Exception as e:
            print(f"⚠️ AI template selection failed (TFL): {e}")
            return "templates/tfl_courtesy_appeal.txt"

    if "auth" in denial_category:
        try:
            response = await client.chat.completions.create(
                model=AZURE_DEPLOYMENT_CHAT or "gpt-4o",
        messages=[{"role": "user", "content": prompt}],
        temperature=0
    )
            selected_template = response.choices[0].message.content.strip()
            # Validate the selection
            if "not_required" in selected_template:
                return "templates/auth_not_required.txt"
            elif "not_obtained" in selected_template:
                return "templates/auth_not_obtained.txt"
            else:
                # Default fallback
                return "templates/auth_not_obtained.txt"
        except Exception as e:
            print(f"⚠️ AI template selection failed: {e}")
            # Default fallback
            return "templates/auth_not_obtained.txt"
    
    # No generic fallback; prefer a known, present template
    return "templates/medical_necessity.txt"

# ---------------------------
# Template Loader
# ---------------------------
async def generate_appeal_letter(fields):
    ar_notes_text = fields.get("AR_Notes", "")
    template_path = await select_template_with_ai(fields, ar_notes_text)

    async with aiofiles.open(template_path, "r", encoding="utf-8") as f:
        template_text = await f.read()

    # Create a copy of fields with all values wrapped in bold tags for PDF formatting
    bold_fields = {}
    for key, value in fields.items():
        if isinstance(value, str) and value.strip():
            # Wrap the field value in bold tags
            bold_fields[key] = f"<b>{value}</b>"
        else:
            bold_fields[key] = value

    template = Template(template_text)
    rendered = template.render(**bold_fields)
    
    # Remove bold formatting from the specific legal text
    legal_text = "Under the Texas Administrative Code (TAC), insurers must have a process for retrospective authorization or exceptions for medically urgent cases"
    if legal_text in rendered:
        # Replace the bold version with normal text
        bold_legal_text = f"<b>{legal_text}</b>"
        rendered = rendered.replace(bold_legal_text, legal_text)
    
    return sanitize_text(rendered)

# ---------------------------
# Save as Word/PDF
# ---------------------------
def save_as_word(letter_text, filename):
    doc = Document()
    for line in letter_text.split("\n"):
        doc.add_paragraph(line)
    doc.save(filename)

def save_as_pdf(letter_text, filename):
    c = canvas.Canvas(filename, pagesize=LETTER)
    width, height = LETTER
    y = height - 50
    for line in letter_text.split("\n"):
        c.drawString(50, y, line)
        y -= 15
        if y < 50:
            c.showPage()
            y = height - 50
    c.save()

# ---------------------------
# Main
# ---------------------------
@dataclass
class PipelineResult:
    provider_patient_id: str
    fields: Dict[str, Any]
    letter: str
    output_dir: str
    word_path: str
    pdf_path: str


class AppealPipeline:
    """Structured orchestrator for appeal generation.

    Extracts data from hx_live and Appeal_Submission_Automation, enriches with LLM,
    normalizes, rewrites, and writes outputs.
    """

    async def process_id(self, provider_patient_id: str) -> PipelineResult:
        # Fetch data from both databases
        db_data = await fetch_db_data(provider_patient_id)  # hx_live data
        appeal_data = await fetch_appeal_automation_data(provider_patient_id)  # hx_live automation
        med_text = await read_medical_pdf(provider_patient_id)

        # Step 1: Extract raw fields
        llm_fields = await extract_fields_with_llm(db_data, med_text)
        # Coerce any non-string placeholders the model might return (e.g., {}) to empty strings
        llm_fields = coerce_string_fields(llm_fields, [
            "CPT_Description","Service_Justification","Diagnosis_Codes",
            "Clinical_Findings","Medical_Necessity_Justification","Procedure"
        ])

        # Combine data with precedence: hx_live (db_data) + LLM, then override selected keys from Appeal_Submission_Automation (hx_live)
        fields = {**db_data, **llm_fields}
        # Overlay specific keys from Appeal_Submission_Automation so they come from that table now
        override_keys = [
            "Patient_Name",      # PatientName
            "Policy_No",         # MemberID
            "DOB",               # DOB
            "ICN_Number",        # ClaimNumber
            "DOS",               # DOS
            "Billed_Amount",     # BilledAmount
            "Referred_Doctor",   # ReferringPhysician
            "Procedure",         # ProcedureName
        ]
        for k in override_keys:
            v = appeal_data.get(k)
            if isinstance(v, str):
                if v.strip():
                    fields[k] = v
            elif v is not None:
                fields[k] = v

        # Populate ICN from EOB (CLI flow) and validate later in logs/UI
        try:
            base_dir = get_appeal_base_dir(provider_patient_id)
            eob_path = os.path.join(base_dir, f"{provider_patient_id}_EOB.pdf")
            eob_text = await read_document_pdf(eob_path, use_ocr=False)
            from db import extract_icn_from_eob
            eob_icn = extract_icn_from_eob(eob_text)
            if eob_icn:
                fields["ICN_Number"] = eob_icn
        except Exception:
            pass

        # Prefer explicit extraction from AR Notes when present
        ar_extracted = extract_from_ar_notes(db_data.get("AR_Notes", ""))
        for k, v in ar_extracted.items():
            if v and not str(fields.get(k, "")).strip():
                fields[k] = v

        # Heuristic fallbacks from medical text if still missing
        med_fallbacks = fallback_extract_from_medical_text(med_text)
        for k, v in med_fallbacks.items():
            if v and not str(fields.get(k, "")).strip():
                fields[k] = v

        # Normalize denial category so branching works consistently
        fields["Denial_Category"] = get_normalized_denial_category(fields)

        # Step 2: Normalize
        fields = normalize_fields(fields)

        # Step 3: Rewrite into natural appeal language
        fields = await rewrite_fields_for_letter(fields)

        # Step 4: User input (CLI only) - derive Denial_Reason and prompt if missing
        required_common = ["DOB", "Policy_No",
                           "Billed_Amount", "Author_Name", "Author_Phone", "Denial_Reason"]
        fields["Denial_Reason"] = derive_denial_reason(fields, db_data.get("AR_Notes", ""))

        # Only prompt for fields that remain missing after LLM + fallbacks
        missing_common = [k for k in required_common if not str(fields.get(k, "")).strip()]

        if fields.get("Denial_Category", "").lower() == "medical necessity":
            required_mn = [
                "Units", "CPT_Code", "CPT_Description",
                "Service_Justification",
                "Clinical_Findings", "Medical_Necessity_Justification"
            ]
            missing_mn = [k for k in required_mn if not str(fields.get(k, "")).strip()]
            fields = ensure_fields(fields, missing_common + missing_mn)
        elif fields.get("Denial_Category", "").lower() == "no auth":
            required_no_auth = [
                "Procedure", "Service_Justification", "Clinical_Findings", "Referred_Doctor"
            ]
            missing_no_auth = [k for k in required_no_auth if not str(fields.get(k, "")).strip()]
            fields = ensure_fields(fields, missing_common + missing_no_auth)

        # Defaults and aliases
        fields.setdefault("Payer_Name", fields.get("Primary_Insurance_Name", ""))
        fields.setdefault("Sender_Name", fields.get("Author_Name", ""))
        fields.setdefault("Sender_Title", fields.get("Author_Title", "Sr. Claim Analyst"))
        fields.setdefault("Billing_Software_Name", fields.get("Billing_Software_Name", "EXA"))
        fields.setdefault("Clearinghouse_Name", fields.get("Clearinghouse_Name", "Waystar"))
        fields.setdefault("Attached_Documents", fields.get("Attached_Documents", "POTF and medical records"))
        if not fields.get("Correct_Payer"):
            fields["Correct_Payer"] = fields.get("Payer_Name", "")
        if not fields.get("Original_Claim_ID"):
            fields["Original_Claim_ID"] = fields.get("ICN_Number", "")

        # Generate
        letter = await generate_appeal_letter(fields)

        # Save outputs
        output_dir = os.path.join("appeals", provider_patient_id)
        os.makedirs(output_dir, exist_ok=True)
        word_filename = os.path.join(output_dir, f"{provider_patient_id}_appeal.docx")
        pdf_filename = os.path.join(output_dir, f"{provider_patient_id}_appeal.pdf")
        save_as_word(letter, word_filename)
        save_as_pdf(letter, pdf_filename)

        # Audit log
        db_fields = ["Patient_Name","Primary_Insurance_Name","AR_Notes","DOS",
                         "Provider_Name","Denial_Date","Denial_Category","ICN_Number","Submission_Mode"]
        llm_keys = ["Units","CPT_Code","CPT_Description","Service_Justification","Clinical_Findings","Medical_Necessity_Justification",
                        "Reason","Procedure","Enclosures", "Procedure", "Service_Justification", "Clinical_Findings"]
        user_inputs = ["DOB","Policy_No","Referred_Doctor","Billed_Amount",
                           "Author_Name","Author_Phone"]
        try:
            await create_audit_log(db_data, fields, user_inputs, llm_keys, output_dir, provider_patient_id)
        except Exception:
            pass

        return PipelineResult(
            provider_patient_id=provider_patient_id,
            fields=fields,
            letter=letter,
            output_dir=output_dir,
            word_path=word_filename,
            pdf_path=pdf_filename,
        )

if __name__ == "__main__":
    ids = input("Enter Provider Patient IDs (comma separated): ").split(",")
    provider_ids = [i.strip() for i in ids]
    pipeline = AppealPipeline()
    async def main():
        for provider_patient_id in provider_ids:
            print(f"\n--- Processing {provider_patient_id} ---")
            res = await pipeline.process_id(provider_patient_id)
            print(f"\n✅ Appeal letter saved in: {res.output_dir}")
    asyncio.run(main())
