from typing import Optional, Tuple, List
from pydantic import BaseModel, ValidationError, field_validator
import re as _re


class FieldsModel(BaseModel):
    ClaimID: Optional[int] = None
    Patient_Name: Optional[str] = ""
    DOB: Optional[str] = ""
    ICN_Number: Optional[str] = ""
    CPT_Description: Optional[str] = ""
    Billed_Amount: Optional[str] = ""
    Author_Phone: Optional[str] = ""
    Policy_No: Optional[str] = ""
    Author_Name: Optional[str] = ""
    Denial_Category: Optional[str] = ""
    Denial_Code_Text: Optional[str] = ""
    Referred_Doctor: Optional[str] = ""
    Units: Optional[int] = None
    CPT_Code: Optional[str] = ""
    Service_Justification: Optional[str] = ""
    Medical_Necessity_Justification: Optional[str] = ""
    Procedure: Optional[str] = ""
    Clinical_Findings: Optional[str] = ""

    @field_validator("ClaimID", mode="before")
    @classmethod
    def _validate_claim_id(cls, v):
        """Validate ClaimID as integer for MRI cases."""
        if v is None or v == "":
            return None
        try:
            # Convert to int if it's a string representation of a number
            if isinstance(v, str):
                v = v.strip()
                if not v:
                    return None
            return int(v)
        except (ValueError, TypeError):
            raise ValueError("ClaimID must be a valid integer")

    @field_validator("DOB")
    @classmethod
    def _validate_dob(cls, v: Optional[str]):
        if not v:
            return v
        import datetime as _dt
        s = str(v).strip()
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                d = _dt.datetime.strptime(s, fmt)
                return d.strftime("%m/%d/%Y")
            except Exception:
                continue
        raise ValueError("DOB must be a valid date (MM/DD/YYYY)")

    @field_validator("CPT_Code")
    @classmethod
    def _validate_cpt(cls, v: Optional[str]):
        if not v or str(v).strip() == "":
            return v
        s = str(v).strip()
        if _re.fullmatch(r"\d{5}", s):
            return s
        raise ValueError("CPT_Code must be 5 digits")

    @field_validator("Units", mode="before")
    @classmethod
    def _validate_units(cls, v):
        """Validate Units as integer for MRI cases."""
        if v is None or v == "":
            return None
        try:
            # Convert to int if it's a string representation of a number
            if isinstance(v, str):
                v = v.strip()
                if not v:
                    return None
            u = int(v)
            if u <= 0:
                raise ValueError("Units must be positive")
            return u
        except (ValueError, TypeError):
            raise ValueError("Units must be a positive integer")

    @field_validator("Billed_Amount")
    @classmethod
    def _validate_amount(cls, v: Optional[str]):
        if not v:
            return v
        s = str(v)
        digits = "".join(ch for ch in s if ch.isdigit() or ch == ".")
        if not digits:
            raise ValueError("Billed_Amount invalid")
        return f"${digits}"


def validate_with_pydantic(fields: dict) -> Tuple[dict, List[str]]:
    try:
        model = FieldsModel(**fields)
        return model.model_dump(), []
    except ValidationError as ve:
        messages = [err.get("msg", "invalid field") for err in ve.errors()]
        return fields, messages


