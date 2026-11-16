# EasyPDF / PDFKit backend

FastAPI service for the existing EasyPDF frontend. This corrected package preserves the existing API route paths, HTTP methods, multipart field names, form parameters, and response types. It is intended for the existing Docker deployment on Render; no frontend route or API rename is required.

## API contract (preserved)

| Method | Endpoint | Upload field | Additional form fields | Result |
|---|---|---|---|---|
| GET | `/health` | — | — | Health + installed API route list + active job counts |
| POST | `/api/word-to-pdf` | `file` | — | PDF |
| POST | `/api/excel-to-pdf` | `file` | — | PDF |
| POST | `/api/powerpoint-to-pdf` | `file` | — | PDF |
| POST | `/api/pdf-to-word` | `file` | `mode=auto\|fast\|accurate\|images` | DOCX |
| POST | `/api/pdf-to-jpg` | `file` | `dpi=72..300` | ZIP of JPG pages |
| POST | `/api/compress` | `file` | `level=screen\|ebook\|printer` | PDF |
| POST | `/api/protect` | `file` | `password` (4–64 chars) | Password-protected PDF |
| POST | `/api/unlock` | `file` | `password` | Unlocked PDF (requires the correct password where applicable) |
| POST | `/api/pdf-to-excel` | `file` | — | XLSX |
| POST | `/api/repair` | `file` | — | Repaired PDF |
| POST | `/api/ocr` | `file` | `lang` (e.g. `eng`, `hin`, `eng+hin`) | Searchable PDF |

The route inventory is also exposed by `GET /health` and `/openapi.json`. All uploads continue to use `multipart/form-data` and the field name `file`.

## Corrections in this package

- CORS entries are normalized as browser origins and invalid path-bearing values are rejected. Do not put `/repo/` or any other URL path in `ALLOWED_ORIGINS`.
- `.env` and local secrets are excluded from the deployment archive and Docker build context. Configure production values in Render's Environment page.
- The middleware no longer trusts a client-supplied `X-Forwarded-For` value directly. Uvicorn's proxy middleware only accepts forwarded headers from `TRUSTED_PROXY_IPS`; set that to the actual trusted ingress proxy range/configuration for your hosting platform.
- Rate-limit bookkeeping is protected against concurrent in-process updates and stale client entries are cleaned up.
- API responses include `Cache-Control: no-store`; responses also include `X-Content-Type-Options: nosniff`.
- Compression and PDF-to-Excel verify that the generated output exists and is non-empty before returning it.
- Exact Python dependency versions are pinned in `requirements.txt` to make rebuilds more reproducible. Upgrade deliberately and run the tests/build before deployment.
- Automated API contract, CORS, validation, upload-limit, and rate-limit tests are included in `tests/` and wired into CI.

## Render deployment

1. Upload/push this folder to the backend GitHub repository (keep the repository's existing branch and service settings unless you intentionally change them).
2. In Render, open the existing backend Web Service. Confirm **Runtime = Docker** and the Dockerfile path is `./Dockerfile`.
3. Set the Health Check Path to `/health`.
4. In Render → Environment, add/update at least:

   ```env
   ALLOWED_ORIGINS=https://easypdf.website,https://www.easypdf.website,https://easypdf.co.in,https://www.easypdf.co.in
   MAX_UPLOAD_MB=25
   CONVERT_TIMEOUT=300
   RATE_LIMIT_PER_MIN=20
   HEAVY_RATE_PER_MIN=6
   MAX_CONCURRENT_JOBS=2
   MAX_HEAVY_JOBS=1
   ```

   Remove any GitHub Pages entry containing a repository path. Add `https://samirnagp.github.io` only if you still serve a frontend from that exact origin. Do not include trailing paths or trailing slashes.
5. `TRUSTED_PROXY_IPS` is deliberately not guessed. Configure it only from the current Render proxy/network documentation for your service. The Docker default trusts localhost only. Do not use `*` unless the app is reachable exclusively through a trusted ingress proxy and direct client access is impossible.
6. Deploy. Check `https://api.easypdf.co.in/health` and `https://api.easypdf.co.in/docs`. Confirm the `tools` list includes all routes above.
7. Test each conversion using non-sensitive sample documents. Do not test unlock/protect using real confidential files during rollout.

**Resource note:** LibreOffice, Ghostscript, Poppler, and Tesseract are installed in the image. Use at least 1 GB RAM; 2 GB is recommended for Office conversion/OCR. A small/free instance may run out of memory on large documents.

## Local Docker test

```bash
cp .env.example .env
# Edit ALLOWED_ORIGINS for your local frontend if needed.
docker build -t pdfkit-api .
docker run --rm --env-file .env -p 8000:8000 pdfkit-api
curl http://localhost:8000/health
curl -F 'file=@sample.docx' http://localhost:8000/api/word-to-pdf -o sample.pdf
```

## Automated tests

The contract/security tests do not require LibreOffice, Ghostscript, Tesseract, or actual conversion binaries:

```bash
python -m pip install -r requirements-test.txt
python -m pytest -q
python -m py_compile main.py worker.py tests/*.py
```

The tests verify route preservation, OpenAPI presence, CORS preflight and rejection, file extension/PDF header validation, DPI/OCR parameter validation, request-size enforcement, response cache/security headers, and rate-limit behavior. They do **not** prove that real conversions work; run the Docker smoke tests with sample files before switching production traffic.

## Rate limiting and multiple instances

The included per-IP rate limiter is in-memory and applies per process/container. It is useful as a basic guard for a single Render instance, but counters reset on restart and are not shared across multiple instances. For multi-instance deployments or stronger abuse controls, enable Cloudflare/WAF rate limiting or move counters to a shared Redis-backed limiter. CORS is a browser policy, not authentication; non-browser clients can call public endpoints directly. Do not put a private API secret in frontend JavaScript.

## Files and secrets

- `main.py` is the production FastAPI app.
- `worker.py` is the PDF-to-Excel worker.
- `main1.py`, `main2.py`, and `editor.js` from the original archive were excluded from the corrected deployment package because the Dockerfile never used them. They are not deleted from your original ZIP/repository; retain them separately if you need historical copies.
- `.env.example` is safe to commit. `.env` is not included in this package. Never commit Render secrets or Cloudflare tunnel tokens.

## Important scope / verification note

This package preserves the route contract and includes source-level fixes plus automated tests. The tests were run in the build environment. The Docker image and external conversion binaries were not run here, and no live Render deployment was changed. Validate a Docker build and sample-file conversions before replacing the running service.
