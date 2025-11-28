import json
import os
import aiofiles
from datetime import datetime

async def create_audit_log(db_data, final_fields, user_inputs, llm_keys, output_dir, provider_patient_id):
    audit_log = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "patient_id": provider_patient_id,
        "field_sources": {}
    }

    # DB fields
    for key, value in db_data.items():
        if key in final_fields:
            audit_log["field_sources"][key] = {
                "value": final_fields[key],
                "source": "DB"
            }

    # User input fields
    for key in user_inputs:
        if key in final_fields and final_fields[key]:
            audit_log["field_sources"][key] = {
                "value": final_fields[key],
                "source": "User"
            }

    # LLM fields
    for key in llm_keys:
        if key in final_fields and final_fields[key]:
            audit_log["field_sources"][key] = {
                "value": final_fields[key],
                "source": "LLM"
            }

    # Raw extracted before rewrite
    if "Raw_Extracted" in final_fields:
        audit_log["raw_extracted_fields"] = final_fields["Raw_Extracted"]

    log_filename = os.path.join(output_dir, f"{provider_patient_id}_audit_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
    async with aiofiles.open(log_filename, "w") as f:
        await f.write(json.dumps(audit_log, indent=2))

    print(f"📜 Audit log saved: {log_filename}")
