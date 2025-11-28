## Appeal Letter Generator (UAT Deployment)

### Prerequisites
- Docker and docker compose
- SQL network access to hx_live

### Configuration
1. Create a `.env` file (see keys below):
   - `SQL_SERVER`, `SQL_DATABASE=hx_live`, `SQL_USERNAME`, `SQL_PASSWORD`
   - `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_VERSION`, `AZURE_OPENAI_DEPLOYMENT_CHAT`
   - Optionally set `APPEAL_HOST_DIR` to the host directory that contains claim PDFs
2. Place PDF inputs under the host folder:
   - `<APPEAL_HOST_DIR>/<ClaimId>/{<ClaimId>_MRI.pdf, <ClaimId>_EOB.pdf, referral_<ClaimId>.pdf}`

### Build and Run
```bash
docker compose build
APPEAL_HOST_DIR="/absolute/host/path/Appeal" docker compose up -d
```
Then open `http://localhost:8501`.

### Notes
- Reads AR Notes and fields from hx_live and selected admin fields from `Appeal_Submission_Automation` in hx_live.
- If EOB is missing, ICN falls back to AR Notes and the UI shows an intervention prompt.
- Output files are written inside the container under `/app/appeals`; download via UI.



