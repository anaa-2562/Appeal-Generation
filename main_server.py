import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Form, BackgroundTasks, Query, HTTPException, APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

#from fastapi.middleware.trustedhost import TrustedHostMiddleware
#from starlette.middleware.proxy_headers import ProxyHeadersMiddleware

from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.middleware.httpsredirect import HTTPSRedirectMiddleware
from fastapi.middleware import Middleware
from proxy_headers import ProxyHeadersMiddleware

from db import fetch_db_data, fetch_appeal_automation_data, extract_icn_from_eob, validate_icn_match, extract_icn_from_notes
from main import (
    read_medical_pdf,
    read_document_pdf,
    get_appeal_base_dir,
    extract_fields_with_llm,
    coerce_string_fields,
    extract_from_ar_notes,
    fallback_extract_from_medical_text,
    get_normalized_denial_category,
    normalize_fields,
    rewrite_fields_for_letter,
    derive_denial_reason,
    select_template_with_ai,
    generate_appeal_letter,
    validate_fields,
)
import asyncio
import aiofiles
from utils import save_as_pdf_mri, build_pdf_mri_bytes
from typing import Optional, Dict, Any
from azure.storage.blob.aio import ContainerClient
import io as _io
import pypdfium2 as _pdfium
from reportlab.pdfgen import canvas as _rl_canvas
from reportlab.lib.pagesizes import LETTER as _RL_LETTER
from reportlab.lib.utils import ImageReader as _ImageReader
import re as _re
from PIL import Image as _PIL_Image
import pytesseract as _tesseract

load_dotenv()
app = FastAPI(title="Appeal Letter Service")
app.add_middleware(ProxyHeadersMiddleware)

#app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")



# Configurable base path (empty stays empty; no fallback)
_cfg_base = (os.getenv("APP_BASE_PATH") or "").strip()
if not _cfg_base:
    APP_BASE_PATH = ""
else:
    if not _cfg_base.startswith("/"):
        _cfg_base = "/" + _cfg_base
    APP_BASE_PATH = _cfg_base.rstrip("/")

router_prefix = APP_BASE_PATH or ""

# Static and templates
if not os.path.exists("staticAppealFiling"):
    os.makedirs("staticAppealFiling", exist_ok=True)
if not os.path.exists("templates_web"):
    os.makedirs("templates_web", exist_ok=True)
static_mount_path = f"{APP_BASE_PATH}/staticAppealFiling" if APP_BASE_PATH else "/staticAppealFiling"
app.mount(static_mount_path, StaticFiles(directory="staticAppealFiling"), name="staticAppealFiling")
templates = Jinja2Templates(directory="templates_web")
api = APIRouter(prefix=router_prefix)
# ✅ Register global template variable for use in HTML
templates.env.globals["APP_BASE_PATH"] = APP_BASE_PATH
app.add_middleware(SessionMiddleware, secret_key=os.getenv("SESSION_SECRET", "dev-secret"), same_site="lax")

from session_store import store as _sess_store
app.add_event_handler("startup", lambda: asyncio.create_task(_sess_store.ensure_indexes()))

# cookie session id util
import uuid as _uuid
def _get_sid(request: Request) -> str:
    sid = (request.session or {}).get("sid") if hasattr(request, "session") else None
    if not sid:
        sid = _uuid.uuid4().hex
        request.session["sid"] = sid
    return sid

from models.fields import FieldsModel, validate_with_pydantic

# ---------------------------
# Claim ID validation
# ---------------------------
_CLAIM_ID_RE = _re.compile(r"^\d{4,}$")  # at least 4 digits

def _normalize_claim_id(value: str) -> Optional[str]:
    s = str(value or "").strip()
    if _CLAIM_ID_RE.fullmatch(s):
        return s
    return None

async def _resolve_claim_dir(claim_id: str) -> str:
    # If configured to use blob, try fetching to cache first
    if (os.getenv("APPEAL_SOURCE", "local").lower() == "blob"):
        cached = await _fetch_claim_from_blob_to_cache(claim_id)
        if cached and os.path.exists(cached):
            # Verify cache has files
            files = [f for f in os.listdir(cached) if _is_supported_doc(f)] if os.path.isdir(cached) else []
            if files:
                print(f"[Blob] Using cached dir {cached} with {len(files)} files")
                return cached
            else:
                print(f"[Blob] Cache dir {cached} exists but is empty")
    # Local resolution (no APPEAL_BASE_DIR dependency)
    candidates = []
    try:
        candidates.append(os.path.join(os.getcwd(), "Appeal", claim_id))
    except Exception:
        pass
    candidates.append(os.path.join("Appeal", claim_id))
    for p in candidates:
        try:
            if p and os.path.exists(p):
                return p
        except Exception:
            continue
    # As a last resort, return a predictable path to avoid exceptions
    return os.path.join("Appeal", claim_id)

def _is_supported_doc(filename: str) -> bool:
    try:
        low = (filename or "").lower()
        return low.endswith(".pdf") or low.endswith(".jpg") or low.endswith(".jpeg") or low.endswith(".png")
    except Exception:
        return False

async def _read_any_document_text(path: str, use_ocr: bool = True) -> str:
    try:
        low = (path or "").lower()
        if low.endswith(".pdf"):
            return await read_document_pdf(path, use_ocr=use_ocr)
        if low.endswith((".jpg", ".jpeg", ".png")):
            def _ocr_sync():
                img = _PIL_Image.open(path)
                return (_tesseract.image_to_string(img, lang="eng") or "").strip()
            return await asyncio.to_thread(_ocr_sync)
    except Exception:
        return ""
    return ""

async def _fetch_claim_from_blob_to_cache(claim_id: str) -> Optional[str]:
    base = os.getenv("BLOB_CONTAINER_BASE_URL")
    sas = os.getenv("BLOB_SAS_TOKEN")
    if not base or not sas:
        print(f"[Blob] Missing BLOB_CONTAINER_BASE_URL or BLOB_SAS_TOKEN")
        return None
    url = f"{base}?{sas.lstrip('?')}"
    
    cache_dir = os.path.join("blob_cache", str(claim_id))
    try:
        import shutil
        shutil.rmtree(cache_dir, ignore_errors=True)
        os.makedirs(cache_dir, exist_ok=True)
    except Exception as e:
        print(f"[Blob] Failed to create cache dir {cache_dir}: {e}")
        return None

    claim_id_s = str(claim_id)
    claim_id_l = claim_id_s.lower()
    found = False
    downloaded_files = []
    # Prefer folder-style listing: <FOLDER_BLOB>/<claim_id>/ or <claim_id>/
    prefix_root = os.getenv("FOLDER_BLOB", "").strip("/")
    prefixes = []
    if prefix_root:
        prefixes.extend([
            f"{prefix_root}/{claim_id_s}/",
            f"{prefix_root}/{claim_id_l}/",
        ])
    prefixes.extend([f"{claim_id_s}/", f"{claim_id_l}/"]) 
    
    try:
        cc = ContainerClient.from_container_url(url)
        try:
            for p in prefixes:
                try:
                    async for blob in cc.list_blobs(name_starts_with=p):
                        name = blob.name or ""
                        if not _is_supported_doc(name):
                            continue
                        try:
                            blob_client = cc.get_blob_client(blob.name)
                            downloader = await blob_client.download_blob()
                            data = await downloader.readall()
                            local_path = os.path.join(cache_dir, os.path.basename(name))
                            async with aiofiles.open(local_path, "wb") as f:
                                await f.write(data)
                            found = True
                            downloaded_files.append(os.path.basename(name))
                            print(f"[Blob] Downloaded {blob.name} -> {local_path}")
                        except Exception as e:
                            print(f"[Blob] Failed to download {blob.name}: {e}")
                            continue
                except Exception as e:
                    print(f"[Blob] Error listing prefix {p}: {e}")
                    continue
            # Fallback: scan container and pick files containing claim id
            if not found:
                print(f"[Blob] Prefix scan found nothing, trying fallback scan...")
                iterator = (
                    cc.list_blobs(name_starts_with=prefix_root)
                    if prefix_root else cc.list_blobs()
                )
                async for blob in iterator:
                    name_l = (blob.name or "").lower()
                    if not _is_supported_doc(name_l):
                        continue
                    base_name = os.path.basename(blob.name or "")
                    if (claim_id_s in base_name) or (claim_id_l in base_name.lower()):
                        try:
                            blob_client = cc.get_blob_client(blob.name)
                            downloader = await blob_client.download_blob()
                            data = await downloader.readall()
                            local_path = os.path.join(cache_dir, base_name)
                            async with aiofiles.open(local_path, "wb") as f:
                                await f.write(data)
                            found = True
                            downloaded_files.append(base_name)
                            print(f"[Blob] Downloaded (fallback) {blob.name} -> {local_path}")
                        except Exception as e:
                            print(f"[Blob] Failed to download (fallback) {blob.name}: {e}")
                            continue
        finally:
            await cc.close()
    except Exception as e:
        print(f"[Blob] Container client error: {e}")
        return None

    if found:
        print(f"[Blob] Successfully cached {len(downloaded_files)} files for claim {claim_id}: {downloaded_files}")
        return cache_dir
    else:
        print(f"[Blob] No files found for claim {claim_id} (tried prefixes: {prefixes})")
        return None

def _find_doc(base_dir: str, claim_id: str, kind: str) -> Optional[str]:
    """Locate a document by kind in a claim folder using flexible naming.

    kind: 'mr' | 'referral' | 'eob'
    Matches filenames containing the claim id (case-insensitive) and a keyword
    like 'mri', 'ref', or 'eob'. Also supports exact legacy patterns.
    Returns absolute path or None.
    """
    try:
        cid = str(claim_id)
        if not os.path.isdir(base_dir):
            return None
        target = None
        for name in os.listdir(base_dir):
            low = name.lower()
            if cid.lower() not in low:
                continue
            if kind == 'mr' and ('mri' in low):
                target = name
                break
            if kind == 'eob' and ('eob' in low):
                target = name
                break
            if kind == 'referral' and ('ref' in low or 'referral' in low):
                target = name
                break
        # Fallback to strict names if heuristic missed
        if not target:
            patterns = {
                'mr': [f"{cid}_MRI.pdf", f"{cid}_mri.pdf"],
                'eob': [f"{cid}_EOB.pdf", f"eob_{cid}.pdf"],
                'referral': [
                    f"referral_{cid}.pdf", f"Referral_{cid}.pdf",
                    f"referral_{cid}.jpg", f"referral_{cid}.jpeg", f"referral_{cid}.png",
                ],
            }[kind]
            for p in patterns:
                if os.path.exists(os.path.join(base_dir, p)):
                    target = p
                    break
        # New: Accept keyword-only filenames when claim id is not in the name (common in blob folders)
        if not target and kind in ('mr', 'eob'):
            keyword = 'mri' if kind == 'mr' else 'eob'
            candidates = []
            for name in os.listdir(base_dir):
                low = name.lower()
                if not _is_supported_doc(name):
                    continue
                # skip files that are clearly the other types
                if kind == 'mr' and 'eob' in low:
                    continue
                if kind == 'eob' and 'mri' in low:
                    continue
                if (keyword in low) or (kind == 'mr' and ('medical' in low or 'record' in low or 'mr' == low.split('.')[0])) or (kind == 'eob' and ('explanation' in low or 'benefit' in low)):
                    try:
                        mtime = os.path.getmtime(os.path.join(base_dir, name))
                    except Exception:
                        mtime = 0
                    candidates.append((mtime, name))
            if candidates:
                candidates.sort(reverse=True)
                target = candidates[0][1]
        # Last-resort: choose any supported file by recency, excluding obvious mismatches
        if not target and kind in ('mr','eob'):
            candidates = []
            for name in os.listdir(base_dir):
                low = name.lower()
                if not _is_supported_doc(name):
                    continue
                if kind == 'mr' and 'eob' in low:
                    continue
                if kind == 'eob' and 'mri' in low:
                    continue
                try:
                    mtime = os.path.getmtime(os.path.join(base_dir, name))
                except Exception:
                    mtime = 0
                candidates.append((mtime, name))
            if candidates:
                candidates.sort(reverse=True)
                target = candidates[0][1]
        # Last-resort: for referral, accept any supported file that has the claim id but is not MRI/EOB
        if not target and kind == 'referral':
            candidates = []
            for name in os.listdir(base_dir):
                low = name.lower()
                if _is_supported_doc(name) and ('mri' not in low and 'eob' not in low) and (cid.lower() in low):
                    try:
                        candidates.append((os.path.getmtime(os.path.join(base_dir, name)), name))
                    except Exception:
                        candidates.append((0, name))
            if candidates:
                # pick most recent
                candidates.sort(reverse=True)
                target = candidates[0][1]
        # Content-based referral detection when filenames are random digits (no claim id)
        if not target and kind == 'referral':
            scored = []
            for name in os.listdir(base_dir):
                low = name.lower()
                if not _is_supported_doc(name):
                    continue
                if 'mri' in low or 'eob' in low:
                    continue
                fpath = os.path.join(base_dir, name)
                try:
                    import asyncio
                    text = asyncio.run(_read_any_document_text(fpath, use_ocr=True))
                except Exception:
                    text = ''
                t = (text or '').lower()
                score = 0
                # simple keyword scoring for referrals/orders
                for kw in ('referral', 'referring physician', 'referring provider', 'physician order', 'provider order', 'referring doctor', 'order for', 'referr'):
                    if kw in t:
                        score += 1
                if score > 0:
                    try:
                        mtime = os.path.getmtime(fpath)
                    except Exception:
                        mtime = 0
                    scored.append((score, mtime, name))
            if scored:
                scored.sort(reverse=True)
                target = scored[0][2]
        if target:
            return os.path.join(base_dir, target)
    except Exception:
        return None
    return None

async def _set_status(session_id: str, claim_id: str, phases, ai_checks, fields=None, letter=None, template_path=None, done: bool=False):
    state = {
        "phases": phases,
        "ai_checks": ai_checks,
        "fields": fields or {},
        "letter": letter or "",
        "template_path": template_path or "",
        "is_done": done,
    }
    await _sess_store.upsert_state(session_id, claim_id, state)

async def run_pipeline_live(claim_id: str, session_id: str):
    phases = [
        ("Starting extraction pipeline…", True),
        ("Fetched DB data", False),
        ("Medical record text extracted", False),
        ("LLM extraction", False),
        ("Refining fields", False),
        ("Extraction pipeline complete", False),
    ]
    ai_checks = {}
    def add_check(ok: bool, label: str):
        ai_checks[label] = bool(ok)

    # DB
    db_data = await fetch_db_data(claim_id) or {}
    appeal_data = await fetch_appeal_automation_data(claim_id) or {}
    phases[1] = (phases[1][0], bool(db_data))
    add_check(bool(db_data.get("AR_Notes")), "AR Notes found")
    await _set_status(session_id, claim_id, phases, ai_checks)

    # Medical: read from resolved directory (supports blob + local)
    base_dir = await _resolve_claim_dir(claim_id)
    med_text = ""
    try:
        mr_path = _find_doc(base_dir, claim_id, 'mr')
        if mr_path:
            t = await read_document_pdf(mr_path, use_ocr=True)
            if t:
                med_text += f"=== MEDICAL RECORDS ===\n{t}\n\n"
        ref_path = _find_doc(base_dir, claim_id, 'referral')
        if ref_path:
            t = await read_document_pdf(ref_path, use_ocr=True)
            if t:
                med_text += f"=== REFERRAL DOCUMENTS ===\n{t}\n\n"
    except Exception:
        pass
    phases[2] = (phases[2][0], bool(med_text) and len(med_text) > 50)
    await _set_status(session_id, claim_id, phases, ai_checks)

    # LLM
    llm_fields = await extract_fields_with_llm(db_data, med_text)
    llm_fields = coerce_string_fields(llm_fields, [
        "CPT_Description","Service_Justification","Clinical_Findings",
        "Medical_Necessity_Justification","Procedure"
    ])
    phases[3] = (phases[3][0], bool(llm_fields))
    fields = {**db_data}
    for k, v in (llm_fields or {}).items():
        if isinstance(v, str):
            if v.strip():
                fields[k] = v
        elif v is not None:
            fields[k] = v
    for k in [
        "Patient_Name","Policy_No","DOB","ICN_Number","DOS",
        "Billed_Amount","Referred_Doctor","Procedure",
    ]:
        v = appeal_data.get(k)
        if isinstance(v, str):
            if v.strip():
                fields[k] = v
        elif v is not None:
            fields[k] = v
    await _set_status(session_id, claim_id, phases, ai_checks, fields=fields)

    # AR/EOB
    ar_icn = extract_icn_from_notes(db_data.get("AR_Notes", ""))
    for k, v in (extract_from_ar_notes(db_data.get("AR_Notes", "")) or {}).items():
        if v and not str(fields.get(k, "")).strip():
            fields[k] = v
    base_dir = await _resolve_claim_dir(claim_id)
    eob_path = _find_doc(base_dir, claim_id, 'eob') or os.path.join(base_dir, f"{claim_id}_EOB.pdf")
    eob_text = await read_document_pdf(eob_path, use_ocr=True) if (eob_path and os.path.exists(eob_path)) else ""
    eob_icn = extract_icn_from_eob(eob_text)
    if eob_icn:
        fields["ICN_Number"] = eob_icn
        add_check(True, "ICN fetched from EOB")
        validation = validate_icn_match(fields.get("ICN_Number", ""), ar_icn, eob_icn)
        if validation.get("match"):
            add_check(True, "ICN (AR Notes–EOB match)")
        else:
            ai_checks["ICN (AR Notes–EOB mismatch)"] = False
    else:
        if ar_icn:
            fields["ICN_Number"] = ar_icn
        add_check(False, "ICN fetched from EOB")
    await _set_status(session_id, claim_id, phases, ai_checks, fields=fields)

    # Normalize/Rewrite
    for k, v in (fallback_extract_from_medical_text(med_text) or {}).items():
        if v and not str(fields.get(k, "")).strip():
            fields[k] = v
    fields["Denial_Category"] = get_normalized_denial_category(fields)
    fields = normalize_fields(fields)
    # server-side validation via Pydantic
    fields, val_errors = validate_with_pydantic(fields)
    if val_errors:
        # expose validation errors into warning panel; keep processing
        state = await _sess_store.get_state(session_id, claim_id)
        prev = (state or {}).get("warning", "")
        warn = (prev + ("; " if prev else "") + "; ".join(val_errors)).strip()
        await _sess_store.upsert_state(session_id, claim_id, {"warning": warn})
    fields["Denial_Reason"] = derive_denial_reason(fields, db_data.get("AR_Notes", ""))
    fields = await rewrite_fields_for_letter(fields)
    add_check(bool(fields.get("Procedure")), "Procedure extracted")
    add_check(bool(fields.get("Clinical_Findings")), "Clinical findings extracted")
    add_check(bool(fields.get("Service_Justification")), "Service justification extracted")
    cpt_ok = bool(_re.match(r"^\d{5}$", str(fields.get("CPT_Code", ""))))
    if (not cpt_ok) and ("CPT_Code" in (fields.get("Omit") or [])):
        ai_checks["CPT not needed for this appeal"] = False
    else:
        ai_checks["CPT code extracted"] = cpt_ok
    # Denial match
    def _classify(t: str):
        t = (t or "").lower()
        # TFL synonyms
        tfl_terms = [
            "tfl", "timely", "late filing", "untimely", "past timely",
            "time limit", "time-limit", "time limit for filing", "filing has expired", "expired for filing"
        ]
        if any(k in t for k in tfl_terms):
            return "tfl"
        if ("auth" in t) or ("authorization" in t):
            return "auth"
        if ("medical" in t) and ("necess" in t):
            return "medical"
        return None
    code_type = _classify(fields.get("Denial_Code_Text", ""))
    cat_type = _classify(fields.get("Denial_Category", ""))
    if code_type and cat_type and code_type == cat_type:
        ai_checks["Denial code matches"] = True
    else:
        ai_checks["Denial code does not match"] = False
    # Warning when denial category is missing or mismatch with code text
    warning_msg = ""
    if not (fields.get("Denial_Category") or "").strip():
        warning_msg = "Denial category is missing – user intervention needed."
    elif not (code_type and cat_type and code_type == cat_type):
        warning_msg = "Denial category does not match denial code – user intervention needed."
    # Compute a template if any hint is available; otherwise leave empty
    both_missing = (not (fields.get("Denial_Category") or "").strip()) and (not (fields.get("Denial_Code_Text") or "").strip())
    if both_missing:
        template_path = ""
        letter = ""
    else:
        # For template selection only, derive a temporary category from code text if missing
        selection_category = (fields.get("Denial_Category") or "").strip().lower()
        if not selection_category:
            if code_type == "tfl":
                selection_category = "tfl"
            elif code_type == "auth":
                selection_category = "no auth"
            elif code_type == "medical":
                selection_category = "medical necessity"
        fields_for_selection = dict(fields)
        if selection_category:
            fields_for_selection["Denial_Category"] = selection_category
        template_path = await select_template_with_ai(fields_for_selection, db_data.get("AR_Notes", ""))
        letter = await generate_appeal_letter(fields_for_selection)

    # Allow generate only when a template is selected
    allow_generate = bool(template_path)
    phases[4] = (phases[4][0], True)
    await _sess_store.upsert_state(session_id, claim_id, {"warning": warning_msg, "allow_generate": allow_generate})
    await _set_status(session_id, claim_id, phases, ai_checks, fields=fields, letter=letter, template_path=template_path)

    # Done
    phases[5] = (phases[5][0], True)
    await _set_status(session_id, claim_id, phases, ai_checks, fields=fields, letter=letter, template_path=template_path, done=True)

@app.get("/", response_class=HTMLResponse)
async def root_redirect():
    # Redirect to configured base path (ensure trailing slash so the route matches)
    base = APP_BASE_PATH or "/"
    if not base.endswith("/"):
        base = base + "/"
    return RedirectResponse(base, status_code=302)

@api.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})

# Also accept missing trailing slash (e.g., /appeal-generation) only when using a base path
if router_prefix:
    @api.get("", response_class=HTMLResponse)
    async def index_no_slash(request: Request):
        return templates.TemplateResponse("index.html", {"request": request})

@api.get("/process")
async def process_get_redirect():
    # If someone hits /process via GET (e.g., refresh), send them to the base path index
    base = APP_BASE_PATH or "/"
    if not base.endswith("/"):
        base = base + "/"
    return RedirectResponse(base, status_code=302)

@api.post("/process", response_class=HTMLResponse)
async def process(request: Request, background_tasks: BackgroundTasks, claim_id: str = Form(...)):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        # Re-render index with error message when non-numeric
        return templates.TemplateResponse("index.html", {"request": request, "error": "Claim ID must be numeric."}, status_code=422)
    claim_id = claim_norm

    # Initialize and start background processing
    sid = _get_sid(request)
    await _sess_store.touch_session(sid, claim_id)
    await _set_status(sid, claim_id, [
        ("Starting extraction pipeline…", True),
        ("Fetched DB data", False),
        ("Medical record text extracted", False),
        ("LLM extraction", False),
        ("Refining fields", False),
        ("Extraction pipeline complete", False),
    ], {}, fields={})
    background_tasks.add_task(run_pipeline_live, claim_id, sid)
    
    # Redirect to GET {APP_BASE_PATH}/review so page can be refreshed
    return RedirectResponse(url=f"{APP_BASE_PATH}/review?claim_id={claim_id}", status_code=303)

@api.get("/review", response_class=HTMLResponse)
async def review_get(request: Request, claim_id: str = Query(...)):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        return RedirectResponse("/", status_code=302)
    claim_id = claim_norm
    
    # Load state from Mongo
    sid = _get_sid(request)
    await _sess_store.touch_session(sid)
    state = await _sess_store.get_state(sid, claim_id)
    
    phases = state.get("phases") or [
        ("Starting extraction pipeline…", False),
        ("Fetched DB data", False),
        ("Medical record text extracted", False),
        ("LLM extraction", False),
        ("Refining fields", False),
        ("Extraction pipeline complete", False),
    ]
    ai_checks = state.get("ai_checks") or {}
    fields = state.get("fields") or {}
    template_path = state.get("template_path") or ""
    template_name = os.path.basename(template_path) if template_path else ""
    warning = state.get("warning") or ""
    allow_generate = bool(state.get("allow_generate", False))
    progress_pct = int(round(100 * (sum(1 for _, ok in phases if ok) / len(phases)))) if phases else 0
    
    return templates.TemplateResponse("review.html", {
        "request": request,
        "claim_id": claim_id,
        "fields": fields,
        "ai_checks": ai_checks,
        "phases": phases,
        "progress_pct": progress_pct,
        "template_name": template_name,
        "warning": warning,
        "allow_generate": allow_generate,
    })

@api.get("/status")
async def status(request: Request, claim_id: str):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        return JSONResponse({"error": "Invalid claim id. Must be numeric."}, status_code=400)
    sid = _get_sid(request)
    await _sess_store.touch_session(sid)
    state = await _sess_store.get_state(sid, claim_id)
    phases = state.get("phases") or []
    ai_checks = state.get("ai_checks") or {}
    fields = state.get("fields") or {}
    is_done = bool(state.get("is_done"))
    template_path = state.get("template_path") or ""
    warning = state.get("warning") or ""
    allow_generate = bool(state.get("allow_generate", True))
    # Progress: show 100% when pipeline is done, regardless of individual check results
    if is_done:
        progress_pct = 100
    else:
        progress_pct = int(round(100 * (sum(1 for _, ok in phases if ok) / len(phases)))) if phases else 0
        # Avoid showing a confusing near-complete bar before completion
        if progress_pct > 95:
            progress_pct = 95
    return JSONResponse({
        "phases": phases,
        "ai_checks": ai_checks,
        "fields": fields,
        "is_done": is_done,
        "progress_pct": progress_pct,
        "template_name": os.path.basename(template_path) if template_path else "",
        "warning": warning,
        "allow_generate": allow_generate,
    })


@api.post("/generate", response_class=HTMLResponse)
async def generate(request: Request):
    form = await request.form()
    claim_norm = _normalize_claim_id(form.get("claim_id", ""))
    if not claim_norm:
        return templates.TemplateResponse("index.html", {"request": request, "error": "Claim ID must be numeric."}, status_code=422)
    claim_id = claim_norm
    sid = _get_sid(request)
    await _sess_store.touch_session(sid)
    state = await _sess_store.get_state(sid, claim_id) or {"fields": {}}
    fields = state.get("fields", {}).copy()
    # apply edits from review form (all posted fields become strings)
    for k, v in form.items():
        if k == "claim_id":
            continue
        if v is None:
            continue
        fields[k] = str(v)

    # normalize and generate
    fields = normalize_fields(fields)
    fields, val_errors = validate_with_pydantic(fields)
    fields = normalize_fields(fields)
    fields, val_errors = validate_with_pydantic(fields)
    letter = await generate_appeal_letter(fields)

    # save outputs
    output_dir = os.path.join("appeals", claim_id)
    os.makedirs(output_dir, exist_ok=True)
    word_filename = os.path.join(output_dir, f"{claim_id}_appeal.docx")
    pdf_filename = os.path.join(output_dir, f"{claim_id}_appeal.pdf")
    # reuse existing helpers
    from main import save_as_word, save_as_pdf
    save_as_word(letter, word_filename)
    save_as_pdf(letter, pdf_filename)

    # detect attachment existence
    base_dir = await _resolve_claim_dir(claim_id)
    mr_exists = bool(_find_doc(base_dir, claim_id, 'mr'))
    ref_exists = bool(_find_doc(base_dir, claim_id, 'referral'))
    eob_exists = bool(_find_doc(base_dir, claim_id, 'eob'))

    # persist
    await _sess_store.upsert_state(sid, claim_id, {"fields": fields, "letter": letter})
    
    # Redirect to GET {APP_BASE_PATH}/editor so page can be refreshed
    return RedirectResponse(url=f"{APP_BASE_PATH}/editor?claim_id={claim_id}", status_code=303)

@api.get("/editor", response_class=HTMLResponse)
async def editor_get(request: Request, claim_id: str = Query(...)):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        return RedirectResponse("/", status_code=302)
    claim_id = claim_norm
    
    # Load state from Mongo
    sid = _get_sid(request)
    await _sess_store.touch_session(sid)
    state = await _sess_store.get_state(sid, claim_id) or {}
    letter = state.get("letter", "")
    
    # Check attachment existence
    base_dir = await _resolve_claim_dir(claim_id)
    mr_exists = bool(_find_doc(base_dir, claim_id, 'mr'))
    ref_exists = bool(_find_doc(base_dir, claim_id, 'referral'))
    eob_exists = bool(_find_doc(base_dir, claim_id, 'eob'))
    
    return templates.TemplateResponse("editor.html", {
        "request": request,
        "claim_id": claim_id,
        "letter": letter,
        "mr_exists": mr_exists,
        "ref_exists": ref_exists,
        "eob_exists": eob_exists,
    })


@api.post("/apply-edits", response_class=HTMLResponse)
async def apply_edits(request: Request, claim_id: str = Form(...), letter_text: str = Form(...)):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        return templates.TemplateResponse("index.html", {"request": request, "error": "Claim ID must be numeric."}, status_code=422)
    claim_id = claim_norm
    sid = _get_sid(request)
    await _sess_store.touch_session(sid)
    state = await _sess_store.get_state(sid, claim_id) or {}
    state["letter"] = letter_text
    fields = (state.get("fields") or {})
    output_dir = os.path.join("appeals", claim_id)
    os.makedirs(output_dir, exist_ok=True)
    word_filename = os.path.join(output_dir, f"{claim_id}_appeal.docx")
    pdf_filename = os.path.join(output_dir, f"{claim_id}_appeal.pdf")
    from main import save_as_word, save_as_pdf
    save_as_word(letter_text, word_filename)
    save_as_pdf(letter_text, pdf_filename)
    await _sess_store.upsert_state(sid, claim_id, {"letter": letter_text, "fields": fields})
    
    # Redirect to GET {APP_BASE_PATH}/editor so page can be refreshed
    return RedirectResponse(url=f"{APP_BASE_PATH}/editor?claim_id={claim_id}", status_code=303)


@api.get("/download/{kind}/{claim_id}")
async def download(kind: str, claim_id: str, doc: Optional[str] = Query(None)):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        return RedirectResponse("/", status_code=302)
    claim_id = claim_norm
    output_dir = os.path.join("appeals", claim_id)
    if kind == "docx":
        path = os.path.join(output_dir, f"{claim_id}_appeal.docx")
    elif kind == "pdf":
        path = os.path.join(output_dir, f"{claim_id}_appeal.pdf")
    elif kind == "mri_pdf":
        path = os.path.join(output_dir, f"{claim_id}_appeal_mri.pdf")
    elif kind == "merged":
        path = os.path.join(output_dir, f"{claim_id}_merged_package.pdf")
    elif kind == "raw":
        # Serve raw attachments from the source directory using flexible matching
        base_dir = await _resolve_claim_dir(claim_id)
        if doc not in ("mr", "referral", "eob"):
            return RedirectResponse("/", status_code=302)
        found = _find_doc(base_dir, claim_id, doc)
        path = found if found else ""
    else:
        return RedirectResponse("/", status_code=302)
    if not os.path.exists(path):
        return RedirectResponse("/", status_code=302)
    return FileResponse(path, filename=os.path.basename(path))


@api.post("/merge", response_class=HTMLResponse)
async def merge(request: Request, claim_id: str = Form(...), include_letter: str = Form("on"), include_mr: str = Form("off"), include_referral: str = Form("off"), include_eob: str = Form("off")):
    claim_norm = _normalize_claim_id(claim_id)
    if not claim_norm:
        return templates.TemplateResponse("index.html", {"request": request, "error": "Claim ID must be numeric."}, status_code=422)
    claim_id = claim_norm
    sid = _get_sid(request)
    await _sess_store.touch_session(sid)
    state = await _sess_store.get_state(sid, claim_id) or {}
    letter = state.get("letter", "")
    output_dir = os.path.join("appeals", claim_id)
    os.makedirs(output_dir, exist_ok=True)
    merged_path = os.path.join(output_dir, f"{claim_id}_merged_package.pdf")

    c = _rl_canvas.Canvas(merged_path, pagesize=_RL_LETTER)
    page_width, page_height = _RL_LETTER

    # 1) Letter with MRI header
    if include_letter == "on":
        try:
            header_path = None
            for n in ("mri_header.png","mri_header.PNG","mri_header.jpg","mri_header.JPG","mri_header.jpeg","mri_header.JPEG"):
                p = os.path.join("templates", n)
                if os.path.exists(p) and os.path.getsize(p) > 0:
                    header_path = p
                    break
            letter_pdf_bytes = build_pdf_mri_bytes(letter, header_path)
            letter_pdf = _pdfium.PdfDocument(_io.BytesIO(letter_pdf_bytes))
            for i in range(len(letter_pdf)):
                page = letter_pdf[i]
                pil = page.render(scale=1.5).to_pil()
                img_w, img_h = pil.size
                max_w, max_h = page_width - 40, page_height - 40
                scale = min(max_w / img_w, max_h / img_h)
                draw_w, draw_h = img_w * scale, img_h * scale
                x = (page_width - draw_w) / 2
                y = (page_height - draw_h) / 2
                if i > 0:
                    c.showPage()
                c.drawImage(_ImageReader(pil), x, y, width=draw_w, height=draw_h)
        except Exception:
            # fallback plain text
            y = page_height - 50
            for line in (letter or "").split("\n"):
                c.drawString(50, y, line)
                y -= 15
                if y < 50:
                    c.showPage()
                    y = page_height - 50

    # Helper to append pdfs
    def append_pdf(path: str):
        try:
            if not os.path.exists(path):
                return
            pdf = _pdfium.PdfDocument(path)
            for i in range(len(pdf)):
                page = pdf[i]
                pil = page.render(scale=1.5).to_pil()
                img_w, img_h = pil.size
                max_w, max_h = page_width - 40, page_height - 40
                scale = min(max_w / img_w, max_h / img_h)
                draw_w, draw_h = img_w * scale, img_h * scale
                x = (page_width - draw_w) / 2
                y = (page_height - draw_h) / 2
                c.showPage()
                c.drawImage(_ImageReader(pil), x, y, width=draw_w, height=draw_h)
        except Exception:
            pass

    base_dir = await _resolve_claim_dir(claim_id)
    if include_mr == "on":
        p = _find_doc(base_dir, claim_id, 'mr')
        if p: append_pdf(p)
    if include_referral == "on":
        p = _find_doc(base_dir, claim_id, 'referral')
        if p: append_pdf(p)
    if include_eob == "on":
        p = _find_doc(base_dir, claim_id, 'eob')
        if p: append_pdf(p)

    c.save()
    # Immediately return the merged PDF for download
    return FileResponse(merged_path, filename=os.path.basename(merged_path))

# Register the API router AFTER all @api routes are defined
app.include_router(api)
