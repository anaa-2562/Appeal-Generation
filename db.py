import os
from typing import List, Dict
import pyodbc
import re
import asyncio
from dotenv import load_dotenv

# Load env variables
load_dotenv()

DB_SERVER = os.getenv("SQL_SERVER")
DB_NAME = os.getenv("SQL_DATABASE")  # hx_live
DB_DEV_NAME = os.getenv("SQL_DATABASE_DEV", "hx_dev")  # hx_dev for Appeal_Submission_Automation
DB_USER = os.getenv("SQL_USERNAME")
DB_PASSWORD = os.getenv("SQL_PASSWORD")

# ---------------------------
# Instantiable DB configuration
# ---------------------------
from dataclasses import dataclass

@dataclass
class DatabaseConfig:
    server: str
    live_db: str
    dev_db: str
    username: str
    password: str
    driver: str = "ODBC Driver 18 for SQL Server"

    @classmethod
    def from_env(cls) -> "DatabaseConfig":
        return cls(
            server=os.getenv("SQL_SERVER", ""),
            live_db=os.getenv("SQL_DATABASE", ""),
            dev_db=os.getenv("SQL_DATABASE_DEV", "hx_dev"),
            username=os.getenv("SQL_USERNAME", ""),
            password=os.getenv("SQL_PASSWORD", ""),
        )

def extract_icn_from_notes(notes: str) -> str:
    """Extract ICN/Claim Number from AR notes text.

    More permissive than before: recognizes Claim No/Number/ID, ICN, DCN, Ref#, etc.
    Normalizes tokens to alphanumeric and chooses the one with the most digits;
    if multiple have trailing XNN suffix, prefers the highest NN.
    """
    if not notes:
        return ""

    text = str(notes)
    # Normalize whitespace for easier matching
    text_norm = re.sub(r"\s+", " ", text, flags=re.M)

    # Collect candidates from various label patterns commonly seen in AR notes
    patterns = [
        r"\bI\s*C\s*N\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                               # ICN
        r"\bC\s*L\s*A\s*I\s*M\s*(?:Number|No|#|Id|ID)\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})", # Claim Number variants
        r"\bD\s*C\s*N\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                               # DCN
        r"\bRef(?:erence)?\s*(?:No|#)?\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                # Ref# / Reference No
        r"\bClaim\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                                      # bare Claim:
    ]

    candidates = []
    for pat in patterns:
        m = re.search(pat, text_norm, flags=re.I)
        if m:
            token = re.sub(r"[^A-Za-z0-9]", "", m.group(1)).upper()
            # Require at least one digit to avoid matching plain words
            if token and re.search(r"\d", token):
                candidates.append(token)

    if not candidates:
        return ""

    def score_icn(icn: str) -> int:
        # Prefer numeric suffix after 'X' at end (e.g., ...X03)
        m = re.search(r"X(\d{2})$", icn)
        if m:
            try:
                return 1000 + int(m.group(1))  # weight suffix higher than digit count
            except Exception:
                return -1
        # Secondary: more digits is better
        digits = re.findall(r"\d", icn)
        return len(digits)

    # Choose best candidate
    best = max(candidates, key=score_icn)
    return best

def extract_icn_from_eob(eob_text: str) -> str:
    """Extract claim identifier (ICN/CCN/TCN/DCN/Claim Number) from EOB text.

    Recognizes a wide variety of payer labels and formats. Falls back to a
    generic token heuristic (common for tokens like EL########...).
    """
    if not eob_text:
        return ""

    text = str(eob_text)
    # Normalize whitespace for easier matching
    text_norm = re.sub(r"\s+", " ", text, flags=re.M)

    # Look near well-known labels first
    patterns = [
        r"\bI\s*C\s*N\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                                   # ICN
        r"\bC\s*L\s*A\s*I\s*M\s*(?:Number|No|#|Id|ID)\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",   # Claim Number variants
        r"\bC\s*L\s*A\s*I\s*M\s*Control\s*Number\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",       # Claim Control Number (CCN)
        r"\bPayer\s*Claim\s*Control\s*Number\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",             # PCCN
        r"\bTransaction\s*Control\s*Number\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                # TCN
        r"\bControl\s*(?:No|Number|#)\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                      # Control Number / #
        r"\bD\s*C\s*N\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                                     # DCN
        r"\bRef(?:erence)?\s*(?:No|Number|#)?\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",              # Reference #
        r"\bClaim\b\s*[:#-]?\s*([A-Za-z0-9-]{5,})",                                          # bare Claim:
    ]
    for pat in patterns:
        m = re.search(pat, text_norm, flags=re.I)
        if m:
            token = re.sub(r"[^A-Za-z0-9]", "", m.group(1)).upper()
            if token:
                return token

    # Fallback: look for common token shapes like EL########... or alnum strings >= 8
    fallback_patterns = [
        r"\b[A-Z]{1,3}\d{8,}\b",     # e.g., EL467830170021748517
        r"\b\d{9,}\b",               # long digit sequences (last resort)
    ]
    for fp in fallback_patterns:
        m = re.search(fp, text_norm)
        if m:
            return m.group(0).upper()

    return ""

def validate_icn_match(appeal_icn: str, ar_icn: str, eob_icn: str) -> dict:
    """Validate if ICNs from different sources match.
    
    Returns:
        dict with 'match' (bool), 'sources' (list), 'message' (str)
    """
    # Normalize ICNs (remove spaces, convert to uppercase)
    appeal_icn = str(appeal_icn or "").strip().upper()
    ar_icn = str(ar_icn or "").strip().upper()
    eob_icn = str(eob_icn or "").strip().upper()
    
    sources = []
    if appeal_icn:
        sources.append("Appeal_Automation")
    if ar_icn:
        sources.append("AR_Notes")
    if eob_icn:
        sources.append("EOB")
    
    if len(sources) < 2:
        return {
            "match": False,
            "sources": sources,
            "message": "Insufficient ICN data for validation"
        }
    
    # Check if all non-empty ICNs match
    non_empty_icns = [icn for icn in [appeal_icn, ar_icn, eob_icn] if icn]
    all_match = len(set(non_empty_icns)) == 1
    
    if all_match:
        return {
            "match": True,
            "sources": sources,
            "message": f"ICN matches across {', '.join(sources)}"
        }
    else:
        return {
            "match": False,
            "sources": sources,
            "message": f"ICN mismatch: Appeal({appeal_icn}), AR({ar_icn}), EOB({eob_icn})"
        }

def extract_submission_mode(notes: str) -> str:
    if not notes:
        return ""
    notes_lower = notes.lower()
    if "portal" in notes_lower:
        return "Portal"
    if "fax" in notes_lower:
        return "Fax"
    if "mail" in notes_lower:
        return "Mail"
    return ""

async def fetch_db_data(provider_patient_id: str) -> dict:
    def _fetch_sync():
        try:
            conn = pyodbc.connect(
                f'DRIVER={{ODBC Driver 18 for SQL Server}};'
                f'SERVER={DB_SERVER};'
                f'DATABASE={DB_NAME};'
                f'UID={DB_USER};'
                f'PWD={DB_PASSWORD};'
            )
        except Exception as e:
            print(f"DB connect failed: {e}")
            return {}
        cursor = conn.cursor()
        data = {}

        # Get latest RecId for this UniqueId, limited to submitted records in campaign 63
        cursor.execute(
            """
            SELECT MAX(RecID) AS LastSubmittedRecID
            FROM PRD_ARData WITH (NOLOCK)
            WHERE UniqueId = ? AND Campaign_Id = 63 AND SubmittedOn IS NOT NULL
            """,
            provider_patient_id,
        )
        row = cursor.fetchone()
        if not row or not row[0]:
            print(f"No submitted RecId found for {provider_patient_id}")
            return {}
        latest_rec_id = int(row[0])

        # Also get ALL RecIds for this UniqueId (for AR-notes-derived fields like ICN, Submission_Mode)
        cursor.execute(
            """
            SELECT RecID FROM PRD_ARData WITH (NOLOCK)
            WHERE UniqueId = ?
            """,
            provider_patient_id,
        )
        all_rec_ids = [r[0] for r in cursor.fetchall()] or [latest_rec_id]

        # Find the latest RecID that has Denial_Category populated (from denial file import)
        # Denial_Category only comes in denial file, so we need the latest RecID regardless of SubmittedOn status
        cursor.execute(
            """
            SELECT TOP 1 RecId
            FROM PRD_LOB_AR_Fields_Values WITH (NOLOCK)
            WHERE FieldId = 209 AND RecId IN (
                SELECT RecID FROM PRD_ARData WITH (NOLOCK) WHERE UniqueId = ?
            )
            AND fieldvalue IS NOT NULL AND fieldvalue != ''
            ORDER BY RecId DESC
            """,
            provider_patient_id,
        )
        denial_rec_id_row = cursor.fetchone()
        denial_rec_id = int(denial_rec_id_row[0]) if denial_rec_id_row and denial_rec_id_row[0] else latest_rec_id

        def get_field(field_id, rec_id=None):
            """Fetch field value for a given field id at specified RecID (defaults to latest_rec_id)."""
            target_rec_id = rec_id if rec_id is not None else latest_rec_id
            cursor.execute(
                """
                SELECT TOP 1 fieldvalue
                FROM PRD_LOB_AR_Fields_Values
                WHERE FieldId = ? AND RecId = ?
                ORDER BY RecId DESC
                """,
                field_id,
                target_rec_id,
            )
            row = cursor.fetchone()
            return row[0] if row else ""

        def get_field_text(field_id):
            """Fetch the FieldValueText column for a given field id at the latest RecID."""
            cursor.execute(
                """
                SELECT TOP 1 FieldValueText
                FROM PRD_LOB_AR_Fields_Values
                WHERE FieldId = ? AND RecId = ?
                ORDER BY RecId DESC
                """,
                field_id,
                latest_rec_id,
            )
            row = cursor.fetchone()
            return row[0] if row else ""

        # Always from DB (use latest for field values)
        # AR_Notes come from latest RecID where SubmittedOn IS NOT NULL (user input from last submission)
        data["Primary_Insurance_Name"] = get_field(18)
        data["AR_Notes"]               = get_field(21)  # From latest RecID with SubmittedOn IS NOT NULL
        data["DOS"]                    = get_field(23)
        data["Provider_Name"]          = get_field(24)
        data["Patient_Name"]           = get_field(25)
        data["Denial_Date"]            = get_field(208)
        # Denial_Category comes from latest RecID (regardless of SubmittedOn status) - only source for this field
        data["Denial_Category"]        = get_field(209, denial_rec_id)
        # New: Pull Denial Code text (FieldId 301) to drive AI-based denial reasoning
        data["Denial_Code_Text"]       = get_field_text(301)

        # Map Payer_Name alias for templates
        data["Payer_Name"] = data.get("Primary_Insurance_Name", "")

        # Build combined AR notes across all recids for richer parsing of ICN/submission mode
        if all_rec_ids:
            rec_ids_str = ",".join([str(r) for r in all_rec_ids])
            cursor.execute(
                f"""
                SELECT fieldvalue
                FROM PRD_LOB_AR_Fields_Values WITH (NOLOCK)
                WHERE FieldId = 21 AND RecId IN ({rec_ids_str})
                """
            )
            all_notes_rows = cursor.fetchall()
            combined_notes = " \n".join([row[0] for row in all_notes_rows if row and row[0]])
        else:
            combined_notes = data.get("AR_Notes", "")

        data["ICN_Number"]      = extract_icn_from_notes(combined_notes)
        data["Submission_Mode"] = extract_submission_mode(combined_notes)

        conn.close()
        return data
    
    return await asyncio.to_thread(_fetch_sync)

async def fetch_appeal_automation_data(claim_id: str) -> dict:
    """Fetch data from Appeal_Submission_Automation table in hx_live database.

    Maps the table fields to our application field names:
    - ClaimID -> (used as lookup key)
    - PatientName -> Patient_Name
    - MemberID -> Policy_No
    - DOB -> DOB
    - ClaimNumber -> ICN_Number (if not already set)
    - DOS -> DOS (if not already set)
    - BilledAmount -> Billed_Amount
    - ReferringPhysician -> Referred_Doctor
    - ProcedureName -> Procedure
    - MedicalCondition -> Clinical_Findings
    - CPT -> CPT_Code
    """
    def _fetch_sync():
        try:
            conn = pyodbc.connect(
                f'DRIVER={{ODBC Driver 18 for SQL Server}};'
                f'SERVER={DB_SERVER};'
                f'DATABASE={DB_NAME};'
                f'UID={DB_USER};'
                f'PWD={DB_PASSWORD};'
            )
        except Exception as e:
            print(f"hx_live DB connect failed: {e}")
            return {}
        
        cursor = conn.cursor()
        data = {}
        
        try:
            cursor.execute(
                """
                SELECT PatientName, MemberID, DOB, ClaimNumber, DOS, BilledAmount,
                       ReferringPhysician, ProcedureName, MedicalCondition, CPT, EOB
                FROM dbo.Appeal_Submission_Automation
                WHERE ClaimID = ?
                """,
                claim_id
            )
            row = cursor.fetchone()
            
            if row:
                data["Patient_Name"] = row[0] or ""
                data["Policy_No"] = row[1] or ""
                data["DOB"] = row[2] or ""
                data["ICN_Number"] = row[3] or ""  # Will be overridden if already set from AR notes
                data["DOS"] = row[4] or ""  # Will be overridden if already set from AR notes
                data["Billed_Amount"] = row[5] or ""
                data["Referred_Doctor"] = row[6] or ""
                # ProcedureName may contain multiple entries; pick the first
                proc_raw = (row[7] or "").strip()
                first_proc = proc_raw
                try:
                    parts = [p.strip() for p in re.split(r"[;|,/]+", proc_raw) if p and p.strip()]
                    if parts:
                        first_proc = parts[0]
                except Exception:
                    pass
                data["Procedure"] = first_proc
                if first_proc:
                    data["CPT_Description"] = first_proc
                data["Clinical_Findings"] = row[8] or ""
                # CPT field may contain multiple codes; prefer the first 5-digit sequence
                cpt_raw = row[9] or ""
                m = re.search(r"\b(\d{5})\b", str(cpt_raw))
                if m:
                    data["CPT_Code"] = m.group(1)
                else:
                    # Fallback: take first token-like digits sequence
                    try:
                        tokens = re.split(r"[^0-9]+", str(cpt_raw))
                        first_token = next((t for t in tokens if t), "")
                        data["CPT_Code"] = first_token[:5]
                    except Exception:
                        data["CPT_Code"] = str(cpt_raw)
                data["EOB"] = row[10] or ""
        except Exception as e:
            print(f"Error fetching appeal automation data: {e}")
        
        conn.close()
        return data
    
    return await asyncio.to_thread(_fetch_sync)

async def upsert_appeal_automation(claim_id: str, updates: dict) -> None:
    """Create or update a row in dbo.Appeal_Submission_Automation with provided fields.

    - Filters update keys to existing columns via INFORMATION_SCHEMA.COLUMNS
    - If row exists (by ClaimID), performs UPDATE; otherwise INSERT
    - Swallows errors for unknown columns gracefully
    """
    if not claim_id or not isinstance(updates, dict) or not updates:
        return
    
    def _upsert_sync():
        try:
            conn = pyodbc.connect(
                f'DRIVER={{ODBC Driver 18 for SQL Server}};'
                f'SERVER={DB_SERVER};'
                f'DATABASE={DB_NAME};'
                f'UID={DB_USER};'
                f'PWD={DB_PASSWORD};'
            )
        except Exception as e:
            print(f"hx_live DB connect failed: {e}")
            return
        cursor = conn.cursor()

        # Discover existing columns
        cursor.execute(
            """
            SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA='dbo' AND TABLE_NAME='Appeal_Submission_Automation'
            """
        )
        cols = {row[0] for row in cursor.fetchall()}
        # Keep only known columns
        filtered = {k: v for k, v in updates.items() if k in cols}
        if not filtered:
            conn.close()
            return

        # Does row exist?
        cursor.execute(
            """
            SELECT COUNT(1) FROM dbo.Appeal_Submission_Automation WHERE ClaimID = ?
            """,
            claim_id,
        )
        exists = (cursor.fetchone() or [0])[0] == 1

        try:
            if exists:
                set_clause = ", ".join([f"{k} = ?" for k in filtered.keys()])
                params = list(filtered.values()) + [claim_id]
                print(f"UPDATE dbo.Appeal_Submission_Automation SET {set_clause} WHERE ClaimID = ?", params)
                cursor.execute(f"UPDATE dbo.Appeal_Submission_Automation SET {set_clause} WHERE ClaimID = ?", params)
            else:
                col_list = ["ClaimID"] + list(filtered.keys())
                placeholders = ",".join(["?"] * len(col_list))
                params = [claim_id] + list(filtered.values())
                cursor.execute(
                    f"INSERT INTO dbo.Appeal_Submission_Automation ({','.join(col_list)}) VALUES ({placeholders})",
                    params,
                )
            conn.commit()
        except Exception as e:
            print(f"Upsert Appeal_Submission_Automation failed: {e}")
        finally:
            conn.close()
    
    await asyncio.to_thread(_upsert_sync)

async def fetch_recent_denied_claims(limit: int = 50) -> list:
    """Return a lightweight list of recent denied claims (latest RecID per UniqueId).

    Each item: {"UniqueId", "Patient_Name", "Denial_Category", "DOS", "ICN_Number"}
    Uses existing field ids and helper logic; falls back gracefully if fields missing.
    """
    def _fetch_sync():
        try:
            conn = pyodbc.connect(
                f'DRIVER={{ODBC Driver 18 for SQL Server}};'
                f'SERVER={DB_SERVER};'
                f'DATABASE={DB_NAME};'
                f'UID={DB_USER};'
                f'PWD={DB_PASSWORD};'
            )
        except Exception as e:
            print(f"DB connect failed: {e}")
            return []
        cursor = conn.cursor()

        # Latest RecID per UniqueId (submitted in campaign 63)
        cursor.execute(
            f"""
            WITH Latest AS (
                SELECT UniqueId, MAX(RecID) AS LastRecID
                FROM PRD_ARData WITH (NOLOCK)
                WHERE Campaign_Id = 63 AND SubmittedOn IS NOT NULL
                GROUP BY UniqueId
            )
            SELECT TOP {limit} L.UniqueId, L.LastRecID
            FROM Latest L
            ORDER BY L.LastRecID DESC
            """
        )
        rows = cursor.fetchall() or []

        results = []
        for unique_id, last_rec_id in rows:
            # Find the latest RecID that has Denial_Category populated (from denial file import)
            # Denial_Category only comes in denial file, so we need the latest RecID regardless of SubmittedOn status
            cursor.execute(
                """
                SELECT TOP 1 RecId
                FROM PRD_LOB_AR_Fields_Values WITH (NOLOCK)
                WHERE FieldId = 209 AND RecId IN (
                    SELECT RecID FROM PRD_ARData WITH (NOLOCK) WHERE UniqueId = ?
                )
                AND fieldvalue IS NOT NULL AND fieldvalue != ''
                ORDER BY RecId DESC
                """,
                unique_id,
            )
            denial_rec_id_row = cursor.fetchone()
            denial_rec_id = int(denial_rec_id_row[0]) if denial_rec_id_row and denial_rec_id_row[0] else last_rec_id

            # Pull minimal fields similar to fetch_db_data
            def get_field(field_id, rec_id=None):
                """Fetch field value for a given field id at specified RecID (defaults to last_rec_id)."""
                target_rec_id = rec_id if rec_id is not None else last_rec_id
                cursor.execute(
                    """
                    SELECT TOP 1 fieldvalue
                    FROM PRD_LOB_AR_Fields_Values
                    WHERE FieldId = ? AND RecId = ?
                    ORDER BY RecId DESC
                    """,
                    field_id,
                    target_rec_id,
                )
                r = cursor.fetchone()
                return r[0] if r else ""

            patient_name     = get_field(25)
            # Denial_Category comes from latest RecID (regardless of SubmittedOn status) - only source for this field
            denial_category   = get_field(209, denial_rec_id)
            dos               = get_field(23)
            # AR_Notes come from latest RecID where SubmittedOn IS NOT NULL (user input from last submission)
            ar_notes          = get_field(21)
            icn               = extract_icn_from_notes(ar_notes)

            results.append({
                "UniqueId": str(unique_id),
                "Patient_Name": patient_name,
                "Denial_Category": denial_category,
                "DOS": dos,
                "ICN_Number": icn,
            })

        conn.close()
        return results
    
    return await asyncio.to_thread(_fetch_sync)

# Helper: latest submitted RecID for a list of UniqueIds
async def fetch_latest_recids_for_uniqueids(unique_ids: List[str]) -> Dict[str, int]:
    """Return a mapping of UniqueId -> latest submitted RecID (Campaign_Id = 63, SubmittedOn not null).

    Uses an IN (...) filter as per the new query requirement.
    """
    if not unique_ids:
        return {}
    
    def _fetch_sync():
        try:
            conn = pyodbc.connect(
                f'DRIVER={{ODBC Driver 18 for SQL Server}};'
                f'SERVER={DB_SERVER};'
                f'DATABASE={DB_NAME};'
                f'UID={DB_USER};'
                f'PWD={DB_PASSWORD};'
            )
        except Exception as e:
            print(f"DB connect failed: {e}")
            return {}
        cursor = conn.cursor()

        # Parameterize the IN list safely
        placeholders = ",".join(["?"] * len(unique_ids))
        query = f"""
            SELECT UniqueId, MAX(RecID) AS LatestSubmittedRecid
            FROM PRD_ARData WITH (NOLOCK)
            WHERE Campaign_Id = 63 AND SubmittedOn IS NOT NULL AND UniqueId IN ({placeholders})
            GROUP BY UniqueId
        """
        cursor.execute(query, unique_ids)
        rows = cursor.fetchall() or []
        out: Dict[str, int] = {}
        for uid, recid in rows:
            try:
                out[str(uid)] = int(recid)
            except Exception:
                continue
        conn.close()
        return out
    
    return await asyncio.to_thread(_fetch_sync)

# ---------------------------
# Structured DB Service (instantiable)
# ---------------------------
class DatabaseService:
    """Thin OO facade over existing DB functions for structured usage.

    Keeps backward compatibility by delegating to the module-level
    functions already used across the codebase.
    """

    # Utility passthroughs
    extract_icn_from_notes = staticmethod(extract_icn_from_notes)
    extract_icn_from_eob = staticmethod(extract_icn_from_eob)
    validate_icn_match = staticmethod(validate_icn_match)
    extract_submission_mode = staticmethod(extract_submission_mode)

    async def fetch_db_data(self, provider_patient_id: str) -> dict:
        return await fetch_db_data(provider_patient_id)

    async def fetch_appeal_automation_data(self, claim_id: str) -> dict:
        return await fetch_appeal_automation_data(claim_id)

    async def upsert_appeal_automation(self, claim_id: str, updates: dict) -> None:
        return await upsert_appeal_automation(claim_id, updates)

    async def fetch_recent_denied_claims(self, limit: int = 50) -> list:
        return await fetch_recent_denied_claims(limit)


# Singleton-style instance for convenient import
DB = DatabaseService()
