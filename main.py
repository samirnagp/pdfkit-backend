"""PDFKit backend: server-side conversions (Office <-> PDF, OCR, compress, protect).""""""PDFKit backend: server-side conversions (Office <-> PDF, OCR, compress, protect)."""
import hmac
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

log = logging.getLogger("pdfkit")
logging.basicConfig(level=logging.INFO)

# ---- Config (all overridable with environment variables) ----
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
TIMEOUT = int(os.getenv("CONVERT_TIMEOUT", "300"))          # seconds per external command
RATE = int(os.getenv("RATE_LIMIT_PER_MIN", "20"))           # requests per IP per minute
MAX_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))       # heavy jobs at once
MAX_PAGES = int(os.getenv("MAX_IMAGE_PAGES", "100"))        # PDF -> JPG page cap
WORD_TIMEOUT = int(os.getenv("WORD_ACCURATE_TIMEOUT", "60"))   # auto mode: seconds allowed for the full-layout converter
MAX_WORD_PAGES = int(os.getenv("MAX_WORD_PAGES", "30"))     # PDF -> Word page cap (it is CPU heavy)
API_KEY = os.getenv("API_KEY", "")                          # optional: browsers must send it in the X-API-Key header
ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
HEAVY_RATE = int(os.getenv("HEAVY_RATE_PER_MIN", "6"))      # slow tools (Office, PDF to Word, OCR) per IP per minute
TMP_TTL = int(os.getenv("TMP_TTL_SECONDS", "900"))          # delete leftover upload folders older than this (keep above CONVERT_TIMEOUT)
SWEEP_EVERY = int(os.getenv("SWEEP_EVERY_SECONDS", "60"))   # how often the cleaner runs
HEAVY_PATHS = ("/api/word-to-pdf", "/api/excel-to-pdf", "/api/powerpoint-to-pdf", "/api/pdf-to-word", "/api/ocr")

jobs = threading.BoundedSemaphore(MAX_JOBS)

# LibreOffice is slow to start with a brand-new profile, so every request reuses one profile.
# A shared profile can run only one conversion at a time, hence the lock.
LO_PROFILE = Path(os.getenv("LO_PROFILE") or Path.home() / "lo_profile")
office_lock = threading.Lock()

app = FastAPI(title="PDFKit API", docs_url="/docs")

# ---- Simple in-memory per-IP rate limit ----
_hits = defaultdict(deque)


@app.middleware("http")
async def limits(request: Request, call_next):
    if request.method == "POST":
        # 1. Refuse oversized uploads before reading the body (multipart overhead gets 1 MB of slack)
        try:
            size = int(request.headers.get("content-length", "0"))
        except ValueError:
            size = 0
        if size > (MAX_MB + 1) * 1024 * 1024:
            return JSONResponse({"detail": f"File too large (max {MAX_MB} MB)."}, status_code=413)
        # 2. Only allowed websites may use the API from a browser, and the key must match when one is set
        origin = request.headers.get("origin")
        if origin and ORIGINS != ["*"] and origin not in ORIGINS:
            return JSONResponse({"detail": "This website is not allowed to use the API."}, status_code=403)
        if API_KEY and not hmac.compare_digest(request.headers.get("x-api-key", ""), API_KEY):
            return JSONResponse({"detail": "Missing or invalid API key."}, status_code=401)
        # 3. Per-IP rate limits: one for all tools, a stricter one for the slow tools
        fwd = request.headers.get("x-forwarded-for", "")
        ip = fwd.split(",")[0].strip() or (request.client.host if request.client else "?")
        now = time.time()
        checks = [(ip, RATE)]
        if request.url.path in HEAVY_PATHS:
            checks.append((ip + "|heavy", HEAVY_RATE))
        for key, limit in checks:
            q = _hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= limit:
                return JSONResponse({"detail": "Too many requests. Please wait a minute."}, status_code=429,
                                    headers={"Retry-After": "60"})
        for key, _ in checks:
            _hits[key].append(now)
    return await call_next(request)


# Added last = outermost, so every response (even 429) carries CORS headers
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Word-Mode"],
)


# ---- Housekeeping: remove stale temp folders if a request died mid-way ----
def _sweeper():
    """Delete upload folders left behind (crash, timeout, closed browser) and forget idle IPs."""
    while True:
        time.sleep(SWEEP_EVERY)
        cutoff = time.time() - TMP_TTL
        for d in Path(tempfile.gettempdir()).glob("pdfkit_*"):
            try:
                if d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    log.info("removed leftover folder %s", d.name)
            except OSError:
                pass
        now = time.time()
        for k in [k for k, q in list(_hits.items()) if not q or now - q[-1] > 60]:
            _hits.pop(k, None)


threading.Thread(target=_sweeper, daemon=True).start()


# ---- Helpers ----
def run(cmd):
    try:
        subprocess.run(cmd, capture_output=True, timeout=TIMEOUT, check=True)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Conversion timed out. Try a smaller file.")
    except subprocess.CalledProcessError as e:
        log.error("%s failed: %s", cmd[0], e.stderr.decode(errors="ignore")[-500:])
        raise HTTPException(422, "Could not process this file. It may be corrupt or protected.")


def save_upload(up: UploadFile, workdir: Path, exts: set) -> Path:
    ext = Path(up.filename or "").suffix.lower()
    if ext not in exts:
        raise HTTPException(415, f"Unsupported file type. Allowed: {', '.join(sorted(exts))}")
    dest = workdir / f"input{ext}"  # never use the client's filename on disk
    size = 0
    with open(dest, "wb") as f:
        while chunk := up.file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_MB * 1024 * 1024:
                raise HTTPException(413, f"File too large (max {MAX_MB} MB).")
            f.write(chunk)
    if ext == ".pdf":
        with open(dest, "rb") as f:
            if b"%PDF" not in f.read(1024):
                raise HTTPException(400, "This does not look like a valid PDF.")
    return dest


def process(up: UploadFile, exts: set, work):
    """Save upload -> run work(workdir, src) -> stream result -> delete temp files."""
    workdir = Path(tempfile.mkdtemp(prefix="pdfkit_"))
    try:
        src = save_upload(up, workdir, exts)
        if not jobs.acquire(timeout=30):
            raise HTTPException(503, "Server is busy. Please try again shortly.")
        try:
            t0 = time.time()
            out, media, suffix, *extra = work(workdir, src)
            log.info("%s finished in %.1fs", getattr(work, "__qualname__", "job"), time.time() - t0)
        finally:
            jobs.release()
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        log.exception("Unexpected error")
        # HTTPException keeps the CORS headers, so the browser shows a real message
        raise HTTPException(500, "Unexpected server error.")
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(up.filename or "file").stem)[:60] or "file"
    return FileResponse(
        out,
        media_type=media,
        filename=f"{stem}{suffix}",
        headers=extra[0] if extra else None,
        background=BackgroundTask(shutil.rmtree, workdir, True),
    )


# ---- Conversion workers: each returns (output_path, media_type, filename_suffix) ----
PDF = "application/pdf"


def office_to_pdf(workdir: Path, src: Path):
    with office_lock:
        run([
            "soffice", f"-env:UserInstallation=file://{LO_PROFILE}",
            "--headless", "--norestore", "--convert-to", "pdf",
            "--outdir", str(workdir), str(src),
        ])
    out = workdir / "input.pdf"
    if not out.exists():
        raise HTTPException(422, "Conversion failed.")
    return out, PDF, ".pdf"


def _warm_up():
    """Create the LibreOffice profile at start-up so the first real conversion is fast."""
    try:
        with office_lock:
            subprocess.run(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless",
                            "--norestore", "--terminate_after_init"], capture_output=True, timeout=120)
        log.info("LibreOffice warmed up")
    except Exception as e:
        log.warning("LibreOffice warm-up skipped: %s", e)


threading.Thread(target=_warm_up, daemon=True).start()


def _page_count(src: Path):
    try:
        try:
            import pymupdf
        except ImportError:
            import fitz as pymupdf
        with pymupdf.open(str(src)) as d:
            return len(d)
    except Exception:
        return None


WORD_SCRIPT = "import sys;from pdf2docx import Converter;c=Converter(sys.argv[1]);c.convert(sys.argv[2]);c.close()"


def pdf_to_word_accurate(workdir: Path, src: Path):
    """Full-layout converter. It runs in a separate process: it is CPU heavy and would otherwise
    starve the web server, which makes other uploads look stuck."""
    n = _page_count(src)
    if n and n > MAX_WORD_PAGES:
        raise HTTPException(413, f"This PDF has {n} pages. PDF to Word is limited to {MAX_WORD_PAGES} pages on this server.")
    out = workdir / "output.docx"
    run([sys.executable, "-W", "ignore", "-c", WORD_SCRIPT, str(src), str(out)])
    if not out.exists():
        raise HTTPException(422, "Could not convert this PDF (scanned PDFs need OCR first).")
    return out, DOCX, ".docx"


def pdf_to_word_fast(workdir: Path, src: Path):
    """LibreOffice import: much faster than pdf2docx, but the layout is simpler (text may sit in frames)."""
    with office_lock:
        run(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless", "--norestore",
             "--infilter=writer_pdf_import", "--convert-to", "docx:MS Word 2007 XML",
             "--outdir", str(workdir), str(src)])
    out = workdir / "input.docx"
    if not out.exists():
        raise HTTPException(422, "Could not convert this PDF (scanned PDFs need OCR first).")
    return out, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def pdf_to_word_auto(workdir: Path, src: Path):
    """Try the full-layout converter with a time limit; if it is too slow, fall back to the fast one."""
    out = workdir / "output.docx"
    code = WORD_SCRIPT
    try:
        subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(src), str(out)],
                       capture_output=True, timeout=WORD_TIMEOUT, check=True)
        if out.exists():
            return out, DOCX, ".docx", {"X-Word-Mode": "full-layout"}
    except subprocess.TimeoutExpired:
        log.warning("full-layout conversion exceeded %ss, using the fast converter", WORD_TIMEOUT)
    except Exception as e:
        log.warning("full-layout conversion failed (%s), using the fast converter", e)
    out_fast, media, suffix = pdf_to_word_fast(workdir, src)
    return out_fast, media, suffix, {"X-Word-Mode": "fast-fallback"}





def pdf_to_jpg(dpi: int):
    def work(workdir: Path, src: Path):
        run(["pdftoppm", "-jpeg", "-r", str(dpi), "-l", str(MAX_PAGES), str(src), str(workdir / "page")])
        images = sorted(workdir.glob("page-*.jpg"))
        if not images:
            raise HTTPException(422, "No pages could be rendered.")
        out = workdir / "pages.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for i, img in enumerate(images, 1):
                z.write(img, f"page-{i}.jpg")
        return out, "application/zip", "-pages.zip"
    return work


def compress(level: str):
    def work(workdir: Path, src: Path):
        out = workdir / "output.pdf"
        run([
            "gs", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.4", f"-dPDFSETTINGS=/{level}",
            "-dNOPAUSE", "-dQUIET", "-dBATCH", f"-sOutputFile={out}", str(src),
        ])
        # Never return a bigger file than the original
        if out.stat().st_size >= src.stat().st_size:
            return src, PDF, "-compressed.pdf"
        return out, PDF, "-compressed.pdf"
    return work


def protect(password: str):
    def work(workdir: Path, src: Path):
        import pikepdf
        out = workdir / "output.pdf"
        try:
            with pikepdf.open(src) as pdf:
                pdf.save(out, encryption=pikepdf.Encryption(user=password, owner=password, R=6))
        except Exception as e:
            log.error("pikepdf failed: %s", e)
            raise HTTPException(422, "Could not protect this PDF (is it already encrypted?).")
        return out, PDF, "-protected.pdf"
    return work


def unlock(password: str):
    def work(workdir: Path, src: Path):
        import pikepdf
        out = workdir / "output.pdf"
        try:
            with pikepdf.open(src, password=password) as pdf:
                pdf.save(out, encryption=False)         # False = write the file without any encryption
        except pikepdf.PasswordError:
            raise HTTPException(400, "Incorrect password." if password else "This PDF needs a password to open. Enter it and try again.")
        except Exception as e:
            log.error("unlock failed: %s", e)
            raise HTTPException(422, "Could not unlock this PDF.")
        return out, PDF, "-unlocked.pdf"
    return work


def ocr(lang: str):
    def work(workdir: Path, src: Path):
        out = workdir / "output.pdf"
        run(["ocrmypdf", "--skip-text", "--optimize", "1", "-l", lang, str(src), str(out)])
        return out, PDF, "-ocr.pdf"
    return work


# ---- Routes ----
@app.get("/health")
def health():
    # "tools" lists the API routes this deployment really has, so you can see at a glance which version is live
    return {"status": "ok", "tools": sorted({r.path for r in app.routes if getattr(r, "path", "").startswith("/api/")})}


OFFICE = {
    "word-to-pdf": {".doc", ".docx", ".odt", ".rtf"},
    "excel-to-pdf": {".xls", ".xlsx", ".ods", ".csv"},
    "powerpoint-to-pdf": {".ppt", ".pptx", ".odp"},
}


def _office_route(exts):
    def endpoint(file: UploadFile = File(...)):
        return process(file, exts, office_to_pdf)
    return endpoint


for slug, exts in OFFICE.items():
    app.add_api_route(f"/api/{slug}", _office_route(exts), methods=["POST"])


@app.post("/api/pdf-to-word")
def api_pdf_to_word(file: UploadFile = File(...), mode: str = Form("auto")):
    works = {"auto": pdf_to_word_auto, "fast": pdf_to_word_fast, "accurate": pdf_to_word_accurate}
    if mode not in works:
        raise HTTPException(400, "mode must be auto, fast or accurate.")
    return process(file, {".pdf"}, works[mode])


@app.post("/api/pdf-to-jpg")
def api_pdf_to_jpg(file: UploadFile = File(...), dpi: int = Form(150)):
    if not 72 <= dpi <= 300:
        raise HTTPException(400, "dpi must be between 72 and 300.")
    return process(file, {".pdf"}, pdf_to_jpg(dpi))


@app.post("/api/compress")
def api_compress(file: UploadFile = File(...), level: str = Form("ebook")):
    if level not in {"screen", "ebook", "printer"}:  # screen = smallest, printer = best quality
        raise HTTPException(400, "level must be screen, ebook or printer.")
    return process(file, {".pdf"}, compress(level))


@app.post("/api/protect")
def api_protect(file: UploadFile = File(...), password: str = Form(...)):
    if not 4 <= len(password) <= 64:
        raise HTTPException(400, "Password must be 4-64 characters.")
    return process(file, {".pdf"}, protect(password))


@app.post("/api/unlock")
def api_unlock(file: UploadFile = File(...), password: str = Form("")):
    if len(password) > 128:
        raise HTTPException(400, "Password is too long.")
    return process(file, {".pdf"}, unlock(password))


@app.post("/api/ocr")
def api_ocr(file: UploadFile = File(...), lang: str = Form("eng")):
    if not re.fullmatch(r"[a-z]{3}(\+[a-z]{3})*", lang):
        raise HTTPException(400, "Invalid language code, e.g. eng or eng+hin.")
    return process(file, {".pdf"}, ocr(lang))

import hmac
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

log = logging.getLogger("pdfkit")
logging.basicConfig(level=logging.INFO)

# ---- Config (all overridable with environment variables) ----
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
TIMEOUT = int(os.getenv("CONVERT_TIMEOUT", "300"))          # seconds per external command
RATE = int(os.getenv("RATE_LIMIT_PER_MIN", "20"))           # requests per IP per minute
MAX_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))       # heavy jobs at once
MAX_PAGES = int(os.getenv("MAX_IMAGE_PAGES", "100"))        # PDF -> JPG page cap
WORD_TIMEOUT = int(os.getenv("WORD_ACCURATE_TIMEOUT", "60"))   # auto mode: seconds allowed for the full-layout converter
MAX_WORD_PAGES = int(os.getenv("MAX_WORD_PAGES", "30"))     # PDF -> Word page cap (it is CPU heavy)
API_KEY = os.getenv("API_KEY", "")                          # optional: browsers must send it in the X-API-Key header
ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
HEAVY_RATE = int(os.getenv("HEAVY_RATE_PER_MIN", "6"))      # slow tools (Office, PDF to Word, OCR) per IP per minute
TMP_TTL = int(os.getenv("TMP_TTL_SECONDS", "900"))          # delete leftover upload folders older than this (keep above CONVERT_TIMEOUT)
SWEEP_EVERY = int(os.getenv("SWEEP_EVERY_SECONDS", "60"))   # how often the cleaner runs
HEAVY_PATHS = ("/api/word-to-pdf", "/api/excel-to-pdf", "/api/powerpoint-to-pdf", "/api/pdf-to-word", "/api/ocr")

jobs = threading.BoundedSemaphore(MAX_JOBS)

# LibreOffice is slow to start with a brand-new profile, so every request reuses one profile.
# A shared profile can run only one conversion at a time, hence the lock.
LO_PROFILE = Path(os.getenv("LO_PROFILE") or Path.home() / "lo_profile")
office_lock = threading.Lock()

app = FastAPI(title="PDFKit API", docs_url="/docs")

# ---- Simple in-memory per-IP rate limit ----
_hits = defaultdict(deque)


@app.middleware("http")
async def limits(request: Request, call_next):
    if request.method == "POST":
        # 1. Refuse oversized uploads before reading the body (multipart overhead gets 1 MB of slack)
        try:
            size = int(request.headers.get("content-length", "0"))
        except ValueError:
            size = 0
        if size > (MAX_MB + 1) * 1024 * 1024:
            return JSONResponse({"detail": f"File too large (max {MAX_MB} MB)."}, status_code=413)
        # 2. Only allowed websites may use the API from a browser, and the key must match when one is set
        origin = request.headers.get("origin")
        if origin and ORIGINS != ["*"] and origin not in ORIGINS:
            return JSONResponse({"detail": "This website is not allowed to use the API."}, status_code=403)
        if API_KEY and not hmac.compare_digest(request.headers.get("x-api-key", ""), API_KEY):
            return JSONResponse({"detail": "Missing or invalid API key."}, status_code=401)
        # 3. Per-IP rate limits: one for all tools, a stricter one for the slow tools
        fwd = request.headers.get("x-forwarded-for", "")
        ip = fwd.split(",")[0].strip() or (request.client.host if request.client else "?")
        now = time.time()
        checks = [(ip, RATE)]
        if request.url.path in HEAVY_PATHS:
            checks.append((ip + "|heavy", HEAVY_RATE))
        for key, limit in checks:
            q = _hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= limit:
                return JSONResponse({"detail": "Too many requests. Please wait a minute."}, status_code=429,
                                    headers={"Retry-After": "60"})
        for key, _ in checks:
            _hits[key].append(now)
    return await call_next(request)


# Added last = outermost, so every response (even 429) carries CORS headers
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Word-Mode"],
)


# ---- Housekeeping: remove stale temp folders if a request died mid-way ----
def _sweeper():
    """Delete upload folders left behind (crash, timeout, closed browser) and forget idle IPs."""
    while True:
        time.sleep(SWEEP_EVERY)
        cutoff = time.time() - TMP_TTL
        for d in Path(tempfile.gettempdir()).glob("pdfkit_*"):
            try:
                if d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    log.info("removed leftover folder %s", d.name)
            except OSError:
                pass
        now = time.time()
        for k in [k for k, q in list(_hits.items()) if not q or now - q[-1] > 60]:
            _hits.pop(k, None)


threading.Thread(target=_sweeper, daemon=True).start()


# ---- Helpers ----
def run(cmd):
    try:
        subprocess.run(cmd, capture_output=True, timeout=TIMEOUT, check=True)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Conversion timed out. Try a smaller file.")
    except subprocess.CalledProcessError as e:
        log.error("%s failed: %s", cmd[0], e.stderr.decode(errors="ignore")[-500:])
        raise HTTPException(422, "Could not process this file. It may be corrupt or protected.")


def save_upload(up: UploadFile, workdir: Path, exts: set) -> Path:
    ext = Path(up.filename or "").suffix.lower()
    if ext not in exts:
        raise HTTPException(415, f"Unsupported file type. Allowed: {', '.join(sorted(exts))}")
    dest = workdir / f"input{ext}"  # never use the client's filename on disk
    size = 0
    with open(dest, "wb") as f:
        while chunk := up.file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_MB * 1024 * 1024:
                raise HTTPException(413, f"File too large (max {MAX_MB} MB).")
            f.write(chunk)
    if ext == ".pdf":
        with open(dest, "rb") as f:
            if b"%PDF" not in f.read(1024):
                raise HTTPException(400, "This does not look like a valid PDF.")
    return dest


def process(up: UploadFile, exts: set, work):
    """Save upload -> run work(workdir, src) -> stream result -> delete temp files."""
    workdir = Path(tempfile.mkdtemp(prefix="pdfkit_"))
    try:
        src = save_upload(up, workdir, exts)
        if not jobs.acquire(timeout=30):
            raise HTTPException(503, "Server is busy. Please try again shortly.")
        try:
            t0 = time.time()
            out, media, suffix, *extra = work(workdir, src)
            log.info("%s finished in %.1fs", getattr(work, "__qualname__", "job"), time.time() - t0)
        finally:
            jobs.release()
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        log.exception("Unexpected error")
        # HTTPException keeps the CORS headers, so the browser shows a real message
        raise HTTPException(500, "Unexpected server error.")
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(up.filename or "file").stem)[:60] or "file"
    return FileResponse(
        out,
        media_type=media,
        filename=f"{stem}{suffix}",
        headers=extra[0] if extra else None,
        background=BackgroundTask(shutil.rmtree, workdir, True),
    )


# ---- Conversion workers: each returns (output_path, media_type, filename_suffix) ----
PDF = "application/pdf"


def office_to_pdf(workdir: Path, src: Path):
    with office_lock:
        run([
            "soffice", f"-env:UserInstallation=file://{LO_PROFILE}",
            "--headless", "--norestore", "--convert-to", "pdf",
            "--outdir", str(workdir), str(src),
        ])
    out = workdir / "input.pdf"
    if not out.exists():
        raise HTTPException(422, "Conversion failed.")
    return out, PDF, ".pdf"


def _warm_up():
    """Create the LibreOffice profile at start-up so the first real conversion is fast."""
    try:
        with office_lock:
            subprocess.run(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless",
                            "--norestore", "--terminate_after_init"], capture_output=True, timeout=120)
        log.info("LibreOffice warmed up")
    except Exception as e:
        log.warning("LibreOffice warm-up skipped: %s", e)


threading.Thread(target=_warm_up, daemon=True).start()


def _page_count(src: Path):
    try:
        try:
            import pymupdf
        except ImportError:
            import fitz as pymupdf
        with pymupdf.open(str(src)) as d:
            return len(d)
    except Exception:
        return None


WORD_SCRIPT = "import sys;from pdf2docx import Converter;c=Converter(sys.argv[1]);c.convert(sys.argv[2]);c.close()"


def pdf_to_word_accurate(workdir: Path, src: Path):
    """Full-layout converter. It runs in a separate process: it is CPU heavy and would otherwise
    starve the web server, which makes other uploads look stuck."""
    n = _page_count(src)
    if n and n > MAX_WORD_PAGES:
        raise HTTPException(413, f"This PDF has {n} pages. PDF to Word is limited to {MAX_WORD_PAGES} pages on this server.")
    out = workdir / "output.docx"
    run([sys.executable, "-W", "ignore", "-c", WORD_SCRIPT, str(src), str(out)])
    if not out.exists():
        raise HTTPException(422, "Could not convert this PDF (scanned PDFs need OCR first).")
    return out, DOCX, ".docx"


def pdf_to_word_fast(workdir: Path, src: Path):
    """LibreOffice import: much faster than pdf2docx, but the layout is simpler (text may sit in frames)."""
    with office_lock:
        run(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless", "--norestore",
             "--infilter=writer_pdf_import", "--convert-to", "docx:MS Word 2007 XML",
             "--outdir", str(workdir), str(src)])
    out = workdir / "input.docx"
    if not out.exists():
        raise HTTPException(422, "Could not convert this PDF (scanned PDFs need OCR first).")
    return out, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def pdf_to_word_auto(workdir: Path, src: Path):
    """Try the full-layout converter with a time limit; if it is too slow, fall back to the fast one."""
    out = workdir / "output.docx"
    code = WORD_SCRIPT
    try:
        subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(src), str(out)],
                       capture_output=True, timeout=WORD_TIMEOUT, check=True)
        if out.exists():
            return out, DOCX, ".docx", {"X-Word-Mode": "full-layout"}
    except subprocess.TimeoutExpired:
        log.warning("full-layout conversion exceeded %ss, using the fast converter", WORD_TIMEOUT)
    except Exception as e:
        log.warning("full-layout conversion failed (%s), using the fast converter", e)
    out_fast, media, suffix = pdf_to_word_fast(workdir, src)
    return out_fast, media, suffix, {"X-Word-Mode": "fast-fallback"}





def pdf_to_jpg(dpi: int):
    def work(workdir: Path, src: Path):
        run(["pdftoppm", "-jpeg", "-r", str(dpi), "-l", str(MAX_PAGES), str(src), str(workdir / "page")])
        images = sorted(workdir.glob("page-*.jpg"))
        if not images:
            raise HTTPException(422, "No pages could be rendered.")
        out = workdir / "pages.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for i, img in enumerate(images, 1):
                z.write(img, f"page-{i}.jpg")
        return out, "application/zip", "-pages.zip"
    return work


def compress(level: str):
    def work(workdir: Path, src: Path):
        out = workdir / "output.pdf"
        run([
            "gs", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.4", f"-dPDFSETTINGS=/{level}",
            "-dNOPAUSE", "-dQUIET", "-dBATCH", f"-sOutputFile={out}", str(src),
        ])
        # Never return a bigger file than the original
        if out.stat().st_size >= src.stat().st_size:
            return src, PDF, "-compressed.pdf"
        return out, PDF, "-compressed.pdf"
    return work


def protect(password: str):
    def work(workdir: Path, src: Path):
        import pikepdf
        out = workdir / "output.pdf"
        try:
            with pikepdf.open(src) as pdf:
                pdf.save(out, encryption=pikepdf.Encryption(user=password, owner=password, R=6))
        except Exception as e:
            log.error("pikepdf failed: %s", e)
            raise HTTPException(422, "Could not protect this PDF (is it already encrypted?).")
        return out, PDF, "-protected.pdf"
    return work


def unlock(password: str):
    def work(workdir: Path, src: Path):
        import pikepdf
        out = workdir / "output.pdf"
        try:
            with pikepdf.open(src, password=password) as pdf:
                pdf.save(out, encryption=False)         # False = write the file without any encryption
        except pikepdf.PasswordError:
            raise HTTPException(400, "Incorrect password." if password else "This PDF needs a password to open. Enter it and try again.")
        except Exception as e:
            log.error("unlock failed: %s", e)
            raise HTTPException(422, "Could not unlock this PDF.")
        return out, PDF, "-unlocked.pdf"
    return work


def ocr(lang: str):
    def work(workdir: Path, src: Path):
        out = workdir / "output.pdf"
        run(["ocrmypdf", "--skip-text", "--optimize", "1", "-l", lang, str(src), str(out)])
        return out, PDF, "-ocr.pdf"
    return work


# ---- Routes ----
@app.get("/health")
def health():
    # "tools" lists the API routes this deployment really has, so you can see at a glance which version is live
    return {"status": "ok", "tools": sorted({r.path for r in app.routes if getattr(r, "path", "").startswith("/api/")})}


OFFICE = {
    "word-to-pdf": {".doc", ".docx", ".odt", ".rtf"},
    "excel-to-pdf": {".xls", ".xlsx", ".ods", ".csv"},
    "powerpoint-to-pdf": {".ppt", ".pptx", ".odp"},
}


def _office_route(exts):
    def endpoint(file: UploadFile = File(...)):
        return process(file, exts, office_to_pdf)
    return endpoint


for slug, exts in OFFICE.items():
    app.add_api_route(f"/api/{slug}", _office_route(exts), methods=["POST"])


@app.post("/api/pdf-to-word")
def api_pdf_to_word(file: UploadFile = File(...), mode: str = Form("auto")):
    works = {"auto": pdf_to_word_auto, "fast": pdf_to_word_fast, "accurate": pdf_to_word_accurate}
    if mode not in works:
        raise HTTPException(400, "mode must be auto, fast or accurate.")
    return process(file, {".pdf"}, works[mode])


@app.post("/api/pdf-to-jpg")
def api_pdf_to_jpg(file: UploadFile = File(...), dpi: int = Form(150)):
    if not 72 <= dpi <= 300:
        raise HTTPException(400, "dpi must be between 72 and 300.")
    return process(file, {".pdf"}, pdf_to_jpg(dpi))


@app.post("/api/compress")
def api_compress(file: UploadFile = File(...), level: str = Form("ebook")):
    if level not in {"screen", "ebook", "printer"}:  # screen = smallest, printer = best quality
        raise HTTPException(400, "level must be screen, ebook or printer.")
    return process(file, {".pdf"}, compress(level))


@app.post("/api/protect")
def api_protect(file: UploadFile = File(...), password: str = Form(...)):
    if not 4 <= len(password) <= 64:
        raise HTTPException(400, "Password must be 4-64 characters.")
    return process(file, {".pdf"}, protect(password))


@app.post("/api/unlock")
def api_unlock(file: UploadFile = File(...), password: str = Form("")):
    if len(password) > 128:
        raise HTTPException(400, "Password is too long.")
    return process(file, {".pdf"}, unlock(password))


@app.post("/api/ocr")
def api_ocr(file: UploadFile = File(...), lang: str = Form("eng")):
    if not re.fullmatch(r"[a-z]{3}(\+[a-z]{3})*", lang):
        raise HTTPException(400, "Invalid language code, e.g. eng or eng+hin.")
    return process(file, {".pdf"}, ocr(lang))
