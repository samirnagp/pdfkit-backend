---
title: PDFKit API
emoji: 📄
colorFrom: yellow
colorTo: red
sdk: docker
app_port: 8000
pinned: false
---

# PDFKit backend

FastAPI service that powers the tools a browser can't do alone.

| Endpoint | Input | Extra fields | Output |
|---|---|---|---|
| POST /api/word-to-pdf | doc, docx, odt, rtf | – | PDF |
| POST /api/excel-to-pdf | xls, xlsx, ods, csv | – | PDF |
| POST /api/powerpoint-to-pdf | ppt, pptx, odp | – | PDF |
| POST /api/pdf-to-word | pdf | mode: auto (default), fast, accurate or images | DOCX; never empty: falls back to page pictures for scanned PDFs |
| POST /api/pdf-to-jpg | pdf | dpi (72-300, default 150) | ZIP of JPGs |
| POST /api/compress | pdf | level: screen / ebook / printer | PDF |
| POST /api/protect | pdf | password (4-64 chars) | PDF |
| POST /api/unlock | pdf | password (empty if the file has no open password) | PDF without password or restrictions |
| POST /api/pdf-to-excel | pdf | – | XLSX (one sheet per table; falls back to text columns; header `X-Excel-Mode`) |
| POST /api/repair | pdf (a damaged header is accepted) | – | Repaired PDF (header `X-Repair-Method`: rebuilt or reprinted) |
| POST /api/ocr | pdf | lang (eng, hin, eng+hin) | searchable PDF |
| GET /health | – | – | {"status":"ok"} |

Every upload goes to a private temp folder and is deleted right after the response is sent.

## Environment variables
| Name | Default | Purpose |
|---|---|---|
| ALLOWED_ORIGINS | * | Comma-separated frontend URLs. **Set this in production**, e.g. `https://pdfkit.netlify.app` |
| MAX_UPLOAD_MB | 25 | Upload size limit |
| CONVERT_TIMEOUT | 300 | Seconds before a conversion is aborted |
| RATE_LIMIT_PER_MIN | 20 | POST requests per IP per minute |
| MAX_CONCURRENT_JOBS | 2 | Quick jobs at once (raise with more CPU/RAM) |
| MAX_HEAVY_JOBS | 1 | Slow jobs at once (Office, PDF to Word, OCR). They have their own lane, so quick tools never wait behind them |
| MAX_EXCEL_PAGES | 50 | PDF to Excel reads at most this many pages |
| WORD_ACCURATE_TIMEOUT | 60 | PDF to Word Auto: most seconds the full-layout converter may take (about 10 s per page, at least 20 s) |
| WORD_SKIP_MINUTES | 30 | After a time-out, Auto skips the full-layout converter this long, so later files are fast |
| QUEUE_WAIT_SECONDS | 120 | How long a request waits for a free slot before it answers "busy" |
| API_KEY | (empty) | If set, every POST must send header `X-API-Key` with this value. Not a secret (it sits in the website's code), but blocks casual misuse |
| HEAVY_RATE_PER_MIN | 6 | Stricter per-IP limit for Office, PDF to Word and OCR |
| TMP_TTL_SECONDS | 900 | Leftover upload folders older than this are deleted (keep above CONVERT_TIMEOUT) |
| SWEEP_EVERY_SECONDS | 60 | How often the cleaner runs |

## 1. Run locally
Requires Docker. Run these inside this folder:

    docker build -t pdfkit-api .
    docker run --rm -p 8000:8000 pdfkit-api

Test it:

    curl http://localhost:8000/health
    curl -F "file=@report.docx" http://localhost:8000/api/word-to-pdf -o report.pdf
    curl -F "file=@a.pdf" -F "password=secret1" http://localhost:8000/api/protect -o locked.pdf

Interactive docs: http://localhost:8000/docs

## 2. Deploy (pick one)
LibreOffice needs memory. Use **at least 1 GB RAM (2 GB recommended)**. Free 512 MB tiers will crash on Office files.

### Google Cloud Run (pay per use, scales to zero)
1. Install the gcloud CLI, then `gcloud auth login` and `gcloud config set project YOUR_PROJECT`.
2. Enable APIs: `gcloud services enable run.googleapis.com cloudbuild.googleapis.com`
3. From this folder:

       gcloud run deploy pdfkit-api --source . --region asia-south1 \
         --memory 2Gi --cpu 2 --concurrency 4 --timeout 300 \
         --allow-unauthenticated \
         --set-env-vars ALLOWED_ORIGINS=https://YOUR-SITE.netlify.app

4. Copy the printed service URL (https://pdfkit-api-xxxx.a.run.app).

### Render
1. Push this folder to a GitHub repo.
2. Render dashboard: New, Web Service, connect the repo, Runtime: **Docker**.
3. Choose an instance with 1 GB+ RAM (Starter or higher).
4. Add the env var ALLOWED_ORIGINS, set Health Check Path to `/health`, then Deploy.

### Railway
1. New Project, Deploy from GitHub repo (the Dockerfile is detected automatically).
2. Variables: add ALLOWED_ORIGINS.
3. Settings, Networking, Generate Domain.

## 3. Connect the frontend
Important: a page hosted on claude.ai cannot call outside servers. Use the copy you deploy to Netlify / GitHub Pages / Vercel.

Add this to the site's script and point API at your backend URL:

    const API = "https://YOUR-API-URL";

    async function convert(endpoint, file, extra = {}) {
      const fd = new FormData();
      fd.append("file", file);
      for (const [k, v] of Object.entries(extra)) fd.append(k, v);
      const r = await fetch(`${API}/api/${endpoint}`, { method: "POST", body: fd });
      if (!r.ok) {
        const e = await r.json().catch(() => ({}));
        throw new Error(e.detail || r.statusText);
      }
      return r.blob();   // use URL.createObjectURL(blob) for the download link
    }

    // examples
    // await convert("word-to-pdf", file);
    // await convert("compress", file, { level: "ebook" });
    // await convert("protect", file, { password: "secret1" });

## Hardening checklist
- Set ALLOWED_ORIGINS to your real domain only.
- Keep MAX_UPLOAD_MB modest and let the platform's own request limit sit above it.
- For heavy traffic, put Cloudflare in front and move the rate limit there.
- Add a login or API key before offering it to the public if costs matter.
