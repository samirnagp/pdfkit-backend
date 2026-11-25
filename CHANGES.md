# Security patch for pdfkit-backend

Copy these files over the same paths in your repo (they replace the old ones), then delete `security-headers.js`
from the repo (it is an Express file and does nothing in this project).

| File | Change |
|---|---|
| upload_guard.py (new) | Strict PDF check (%PDF- at byte 0, %%EOF, no payload after it); blocks .exe/ELF/script/archive files; Office files must match their type; ZIP-bomb limits; page-size limit; process runner that kills the whole process group |
| main.py | Uses the guard on every upload; /docs, /openapi.json hidden and /health trimmed (turn on with PUBLIC_DOCS=1 / HEALTH_DETAILS=1); real visitor IP for rate limits via the Worker + PROXY_SECRET; API key compare no longer crashes on odd characters; Ghostscript -dSAFER; OCR time and pixel limits |
| src/index.js | Worker only forwards /api/* and /health, rejects oversize uploads before waking the container, sends the visitor IP and PROXY_SECRET |
| Dockerfile | Copies upload_guard.py into the image |
| .env.example | New settings documented |
| tests/ | conftest turns docs/health on for tests; new tests/test_guard.py |

Deploy steps:
1. `npx wrangler secret put PROXY_SECRET`  (paste a long random value)
2. `python -m pytest -q`  (needs your requirements-test.txt)
3. `npx wrangler deploy`
