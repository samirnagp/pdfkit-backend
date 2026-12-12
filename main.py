"""PDFKit backend: server-side conversions (Office <-> PDF, OCR, compress, protect)."""
import hmac
import json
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
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

import upload_guard
from upload_guard import GuardError, check_render_size, run_limited

log = logging.getLogger("pdfkit")
logging.basicConfig(level=logging.INFO)

# ---- Config (all overridable with environment variables) ----
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
TIMEOUT = int(os.getenv("CONVERT_TIMEOUT", "300"))          # seconds per external command
RATE = int(os.getenv("RATE_LIMIT_PER_MIN", "20"))           # requests per IP per minute
MAX_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))       # quick jobs at once (compress, protect, unlock, PDF to JPG)
MAX_HEAVY = int(os.getenv("MAX_HEAVY_JOBS", "1"))           # slow jobs at once (Office, PDF to Word, OCR)
QUEUE_WAIT = int(os.getenv("QUEUE_WAIT_SECONDS", "120"))    # how long a request may wait for a free slot before "busy"
MAX_PAGES = int(os.getenv("MAX_IMAGE_PAGES", "100"))        # PDF -> JPG page cap
WORD_TIMEOUT = int(os.getenv("WORD_ACCURATE_TIMEOUT", "60"))   # auto mode: most seconds the full-layout converter may take
WORD_SKIP_MIN = int(os.getenv("WORD_SKIP_MINUTES", "30"))      # after a time-out, auto mode skips full layout for this long (slow server)
MAX_WORD_PAGES = int(os.getenv("MAX_WORD_PAGES", "30"))     # PDF -> Word page cap (it is CPU heavy)
MAX_EXCEL_PAGES = int(os.getenv("MAX_EXCEL_PAGES", "50"))
# PDF-to-Excel may run OCRmyPDF plus coordinate TSV and character-box passes.
EXCEL_TESSERACT_TIMEOUT = max(30, int(os.getenv("PDF_EXCEL_TESSERACT_TIMEOUT", "180")))
EXCEL_TIMEOUT = max(TIMEOUT, 3 * EXCEL_TESSERACT_TIMEOUT + 180)
HTML_MAX_MB = int(os.getenv("HTML_MAX_MB", "5"))             # HTML to PDF: biggest HTML file
HTML_MAX_PAGES = int(os.getenv("HTML_MAX_PAGES", "100"))     # HTML to PDF: page cap
HTML_TIMEOUT = int(os.getenv("HTML_TIMEOUT", "60"))          # HTML to PDF: seconds   # PDF -> Excel page cap
PROXY_SECRET = os.getenv("PROXY_SECRET", "")                 # shared with the Cloudflare Worker (see src/index.js)
HEALTH_DETAILS = os.getenv("HEALTH_DETAILS", "0") == "1"      # show tool list and job counts on /health
API_KEY = os.getenv("API_KEY", "")                          # optional: browsers must send it in the X-API-Key header
def _parse_origins(raw: str) -> list[str]:
    """Parse browser origins (scheme + host + optional port; never URL paths)."""
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values or values == ["*"]:
        return ["*"]
    if "*" in values:
        raise ValueError("ALLOWED_ORIGINS cannot combine * with explicit origins.")
    parsed = []
    for value in values:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc or parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise ValueError(f"Invalid ALLOWED_ORIGINS entry {value!r}; use an origin such as https://example.com without a path.")
        parsed.append(f"{parts.scheme.lower()}://{parts.netloc.lower()}")
    return list(dict.fromkeys(parsed))


ORIGINS = _parse_origins(os.getenv("ALLOWED_ORIGINS", "http://localhost:8080"))
HEAVY_RATE = int(os.getenv("HEAVY_RATE_PER_MIN", "6"))      # slow tools (Office, PDF to Word, OCR) per IP per minute
TMP_TTL = int(os.getenv("TMP_TTL_SECONDS", "900"))          # delete leftover upload folders older than this (keep above CONVERT_TIMEOUT)
SWEEP_EVERY = int(os.getenv("SWEEP_EVERY_SECONDS", "60"))   # how often the cleaner runs
HEAVY_PATHS = ("/api/word-to-pdf", "/api/excel-to-pdf", "/api/powerpoint-to-pdf", "/api/pdf-to-word", "/api/ocr", "/api/pdf-to-excel", "/api/word-to-excel", "/api/html-to-pdf")

jobs = threading.BoundedSemaphore(MAX_JOBS)
heavy_jobs = threading.BoundedSemaphore(MAX_HEAVY)   # separate lane so a slow OCR never blocks quick tools

# LibreOffice is slow to start with a brand-new profile, so every request reuses one profile.
# A shared profile can run only one conversion at a time, hence the lock.
LO_PROFILE = Path(os.getenv("LO_PROFILE") or Path.home() / "lo_profile")
office_lock = threading.Lock()

PUBLIC_DOCS = os.getenv("PUBLIC_DOCS", "0").strip().lower() in ("1", "true", "yes")
app = FastAPI(title="PDFKit API", docs_url="/docs" if PUBLIC_DOCS else None,
              redoc_url=None, openapi_url="/openapi.json" if PUBLIC_DOCS else None)

# ---- Simple in-memory per-IP rate limit ----
_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def _error_response(request: Request, content: dict, status_code: int, headers: dict | None = None):
    response = JSONResponse(content, status_code=status_code, headers=headers)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.middleware("http")
async def limits(request: Request, call_next):
    if request.method == "POST":
        # 1. Refuse oversized uploads before reading the body (multipart overhead gets 1 MB of slack)
        try:
            size = int(request.headers.get("content-length", "0"))
        except ValueError:
            size = 0
        if size > (MAX_MB + 1) * 1024 * 1024:
            return _error_response(request, {"detail": f"File too large (max {MAX_MB} MB)."}, 413)
        # 2. Only allowed websites may use the API from a browser, and the key must match when one is set
        origin = request.headers.get("origin")
        if origin and ORIGINS != ["*"] and origin not in ORIGINS:
            return _error_response(request, {"detail": "This website is not allowed to use the API."}, 403)
        if API_KEY and not hmac.compare_digest(request.headers.get("x-api-key", "").encode("utf-8", "ignore"), API_KEY.encode()):
            return _error_response(request, {"detail": "Missing or invalid API key."}, 401)
        # 3. Per-IP rate limits: one for all tools, a stricter one for the slow tools
        # Uvicorn's ProxyHeadersMiddleware (enabled in Docker CMD) rewrites
        # request.client only for configured trusted proxies. Never trust XFF
        # directly here: clients can forge that header.
        ip = request.client.host if request.client else "unknown"
        # Behind the Cloudflare Worker every request arrives from the same internal address, so the real visitor IP
        # is taken from X-Client-IP, but only when the Worker proves it sent it with the shared secret.
        if PROXY_SECRET and hmac.compare_digest(request.headers.get("x-proxy-secret", "").encode("utf-8", "ignore"), PROXY_SECRET.encode()):
            ip = (request.headers.get("x-client-ip") or ip)[:64]
        now = time.time()
        checks = [(ip, RATE)]
        if request.url.path in HEAVY_PATHS:
            checks.append((ip + "|heavy", HEAVY_RATE))
        with _hits_lock:
            for key, limit in checks:
                q = _hits[key]
                while q and now - q[0] > 60:
                    q.popleft()
                if len(q) >= limit:
                    return _error_response(request, {"detail": "Too many requests. Please wait a minute."}, 429,
                                           headers={"Retry-After": "60"})
            for key, _ in checks:
                _hits[key].append(now)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Added last = outermost, so every response (even 429) carries CORS headers
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Word-Mode", "X-Excel-Mode", "X-Excel-OCR", "X-Repair-Method"],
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
        with _hits_lock:
            for k in [k for k, q in list(_hits.items()) if not q or now - q[-1] > 60]:
                _hits.pop(k, None)


threading.Thread(target=_sweeper, daemon=True).start()


# ---- Helpers ----
def run(cmd):
    try:
        run_limited(cmd, capture_output=True, timeout=TIMEOUT, check=True)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Conversion timed out. Try a smaller file.")
    except subprocess.CalledProcessError as e:
        log.error("%s failed: %s", cmd[0], e.stderr.decode(errors="ignore")[-500:])
        raise HTTPException(422, "Could not process this file. It may be corrupt or protected.")


def save_upload(up: UploadFile, workdir: Path, exts: set, lenient: bool = False) -> Path:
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
    try:
        upload_guard.validate_upload(dest, ext, lenient)   # magic bytes, disguised programs, ZIP bombs
    except GuardError as e:
        raise HTTPException(e.status, e.message)
    return dest


def process(up: UploadFile, exts: set, work, heavy: bool = False, lenient: bool = False):
    """Save upload -> run work(workdir, src) -> stream result -> delete temp files."""
    workdir = Path(tempfile.mkdtemp(prefix="pdfkit_"))
    try:
        src = save_upload(up, workdir, exts, lenient)
        lane = heavy_jobs if heavy else jobs
        if not lane.acquire(timeout=QUEUE_WAIT):
            raise HTTPException(503, "The server is busy converting other files. Please wait a minute and try again.")
        try:
            t0 = time.time()
            out, media, suffix, *extra = work(workdir, src)
            log.info("%s finished in %.1fs", getattr(work, "__qualname__", "job"), time.time() - t0)
        finally:
            lane.release()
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
    response_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if extra:
        response_headers.update(extra[0])
    return FileResponse(
        out,
        media_type=media,
        filename=f"{stem}{suffix}",
        headers=response_headers,
        background=BackgroundTask(shutil.rmtree, workdir, True),
    )


# ---- Conversion workers: each returns (output_path, media_type, filename_suffix) ----
PDF = "application/pdf"


def prepare_excel_for_pdf(workdir: Path, src: Path) -> Path:
    """Prepare XLSX print layout to keep all columns together.

    Missing column widths are estimated from cell contents. XLSX sheets are
    scaled to one page wide while rows may continue across multiple pages.
    Other spreadsheet formats retain LibreOffice's existing import/print
    settings.
    """
    if src.suffix.lower() != ".xlsx":
        return src

    try:
        from openpyxl import load_workbook
        from openpyxl.worksheet.properties import PageSetupProperties
        from openpyxl.utils import get_column_letter

        workbook = load_workbook(src)
        for sheet in workbook.worksheets:
            if sheet.sheet_state != "visible":
                continue

            # Add useful widths only where the workbook has not set one.
            # Preserve deliberate author-supplied widths and cap auto widths
            # so a single long cell cannot make the whole sheet impractical.
            for column_number in range(1, sheet.max_column + 1):
                letter = get_column_letter(column_number)
                has_explicit_width = letter in sheet.column_dimensions
                dimension = sheet.column_dimensions[letter]
                if not has_explicit_width or not dimension.customWidth:
                    longest = max(
                        (len(str(cell.value)) for cell in sheet[letter] if cell.value is not None),
                        default=8,
                    )
                    dimension.width = min(max(longest + 2, 10), 32)

            total_width = sum(
                sheet.column_dimensions[get_column_letter(i)].width or 8.43
                for i in range(1, sheet.max_column + 1)
            )

            setup = sheet.sheet_properties.pageSetUpPr
            if setup is None:
                sheet.sheet_properties.pageSetUpPr = PageSetupProperties(
                    fitToPage=True, autoPageBreaks=False
                )
            else:
                setup.fitToPage = True
                setup.autoPageBreaks = False

            # Keep every column together on each printed page. Rows may continue
            # vertically across pages, with the header row repeated for context.
            # Wide sheets may scale down; landscape orientation and auto-width caps
            # help preserve readability without splitting related columns apart.
            sheet.page_setup.fitToWidth = 1
            sheet.page_setup.fitToHeight = 0
            sheet.print_title_rows = "1:1"
            sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
            if sheet.max_column > 6:
                sheet.page_setup.orientation = "landscape"
            elif not sheet.page_setup.orientation:
                sheet.page_setup.orientation = "portrait"

            # Reduce wasted printable area without changing the sheet's content.
            sheet.page_margins.left = 0.25
            sheet.page_margins.right = 0.25
            sheet.page_margins.top = 0.5
            sheet.page_margins.bottom = 0.5

        prepared = workdir / "input-print-ready.xlsx"
        workbook.save(prepared)
        return prepared
    except Exception as exc:
        log.warning("Could not apply Excel print layout; using original workbook: %s", exc)
        return src


def office_to_pdf(workdir: Path, src: Path):
    conversion_src = prepare_excel_for_pdf(workdir, src)
    with office_lock:
        run([
            "soffice", f"-env:UserInstallation=file://{LO_PROFILE}",
            "--headless", "--norestore", "--convert-to", "pdf",
            "--outdir", str(workdir), str(conversion_src),
        ])
    out = workdir / f"{conversion_src.stem}.pdf"
    if not out.exists():
        raise HTTPException(422, "Conversion failed.")
    return out, PDF, ".pdf"


def _warm_up():
    """Create the LibreOffice profile at start-up so the first real conversion is fast."""
    try:
        with office_lock:
            run_limited(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless",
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


def normalize_docx_compatibility(path: Path) -> Path:
    """Remove legacy Word compatibilityMode=14 without corrupting OOXML prefixes.

    ElementTree stores namespace URIs internally, but mc:Ignorable contains
    prefix names as plain text. Registering the original prefixes before
    serialization keeps values such as mc:Ignorable="w14" valid.
    """
    import xml.etree.ElementTree as ET

    if not path.is_file():
        raise FileNotFoundError(path)

    namespaces = {
        "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
        "o": "urn:schemas-microsoft-com:office:office",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
        "v": "urn:schemas-microsoft-com:vml",
        "w10": "urn:schemas-microsoft-com:office:word",
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
        "sl": "http://schemas.openxmlformats.org/schemaLibrary/2006/main",
    }

    for prefix, uri in namespaces.items():
        ET.register_namespace(prefix, uri)

    ns = namespaces["w"]
    with zipfile.ZipFile(path, "r") as source_zip:
        settings = source_zip.read("word/settings.xml")
        root = ET.fromstring(settings)

        removed = 0
        for item in list(root.findall(f".//{{{ns}}}compatSetting")):
            name = item.get(f"{{{ns}}}name")
            value = item.get(f"{{{ns}}}val")
            if name == "compatibilityMode" and value == "14":
                parent = root
                for candidate in root.iter():
                    if item in list(candidate):
                        parent = candidate
                        break
                parent.remove(item)
                removed += 1

        if not removed:
            return path

        updated_settings = ET.tostring(
            root, encoding="utf-8", xml_declaration=True
        )
        temp_path = path.with_name(path.name + ".compat-tmp")
        try:
            with zipfile.ZipFile(temp_path, "w") as target:
                for entry in source_zip.infolist():
                    data = (
                        updated_settings
                        if entry.filename == "word/settings.xml"
                        else source_zip.read(entry.filename)
                    )
                    target.writestr(entry, data)
            temp_path.replace(path)
        finally:
            if temp_path.exists():
                temp_path.unlink()

    return path


def _docx_has_content(path: Path) -> bool:
    """True if the Word file holds some text or at least one picture (so we never hand back an empty document)."""
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
            media = [n for n in z.namelist() if n.startswith("word/media/")]
        text = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", xml)).strip()
        return len(text) >= 20 or len(media) > 0
    except Exception:
        return False


WORD_SCRIPT = "import sys;from pdf2docx import Converter;c=Converter(sys.argv[1]);c.convert(sys.argv[2]);c.close()"


def pdf_to_word_accurate(workdir: Path, src: Path):
    """Full-layout converter. It runs in a separate process: it is CPU heavy and would otherwise
    starve the web server, which makes other uploads look stuck."""
    n = _page_count(src)
    if n and n > MAX_WORD_PAGES:
        raise HTTPException(413, f"This PDF has {n} pages. PDF to Word is limited to {MAX_WORD_PAGES} pages on this server.")
    out = workdir / "output.docx"
    run([sys.executable, "-W", "ignore", "-c", WORD_SCRIPT, str(src), str(out)])
    if not out.exists() or not _docx_has_content(out):
        raise HTTPException(422, "No text could be extracted. This looks like a scanned PDF: run OCR PDF first, or use the Page pictures mode.")
    return out, DOCX, ".docx"


def pdf_to_word_fast(workdir: Path, src: Path):
    """LibreOffice import: much faster than pdf2docx, but the layout is simpler (text may sit in frames)."""
    with office_lock:
        run(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless", "--norestore",
             "--infilter=writer_pdf_import", "--convert-to", "docx:MS Word 2007 XML",
             "--outdir", str(workdir), str(src)])
    out = workdir / "input.docx"
    if not out.exists() or not _docx_has_content(out):
        raise HTTPException(422, "No text could be extracted. This looks like a scanned PDF: run OCR PDF first, or use the Page pictures mode.")
    return out, DOCX, ".docx"


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def pdf_to_word_images(workdir: Path, src: Path):
    """Last resort for scanned PDFs: every page becomes a picture inside a Word file (not editable text)."""
    from docx import Document
    from docx.shared import Inches, Mm
    try:
        check_render_size(src, 110, MAX_WORD_PAGES)
    except GuardError as e:
        raise HTTPException(e.status, e.message)
    run(["pdftoppm", "-jpeg", "-r", "110", "-l", str(MAX_WORD_PAGES), str(src), str(workdir / "pg")])
    imgs = sorted(workdir.glob("pg-*.jpg"))
    if not imgs:
        raise HTTPException(422, "No pages could be rendered.")
    d = Document()
    sec = d.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin = sec.right_margin = sec.top_margin = sec.bottom_margin = Inches(0.5)
    max_h = Inches(10.0)
    for n, img in enumerate(imgs):
        shp = d.add_picture(str(img), width=Inches(7.0))
        if shp.height > max_h:                      # landscape or very tall pages: shrink to fit
            r = max_h / shp.height
            shp.height, shp.width = int(shp.height * r), int(shp.width * r)
        if n < len(imgs) - 1:
            d.add_page_break()
    out = workdir / "output.docx"
    d.save(out)
    return out, DOCX, ".docx"


_full_slow_until = 0.0


def pdf_to_word_auto(workdir: Path, src: Path):
    """Full layout (time limited) -> fast converter -> page pictures. Never returns an empty document.
    If the full-layout converter times out, it is skipped for a while so the next files are not slowed down too."""
    global _full_slow_until
    out = workdir / "output.docx"
    if time.time() >= _full_slow_until:
        n = _page_count(src) or 1
        budget = min(WORD_TIMEOUT, max(20, 10 * n))          # about 10 s per page, at least 20 s
        try:
            run_limited([sys.executable, "-W", "ignore", "-c", WORD_SCRIPT, str(src), str(out)],
                           capture_output=True, timeout=budget, check=True)
            if out.exists() and _docx_has_content(out):
                normalize_docx_compatibility(out)
                return out, DOCX, ".docx", {"X-Word-Mode": "full-layout"}
            log.warning("full-layout conversion produced an empty document")
        except subprocess.TimeoutExpired:
            _full_slow_until = time.time() + WORD_SKIP_MIN * 60
            log.warning("full-layout conversion exceeded %ss; skipping it for %s minutes", budget, WORD_SKIP_MIN)
        except Exception as e:
            log.warning("full-layout conversion failed (%s), using the fast converter", e)
    else:
        log.info("skipping full-layout conversion (the server was too slow recently)")
    try:
        out_fast, media, suffix = pdf_to_word_fast(workdir, src)
        return out_fast, media, suffix, {"X-Word-Mode": "fast-fallback"}
    except HTTPException as e:
        log.warning("fast conversion gave nothing (%s), using page pictures", e.detail)
    out_img, media, suffix = pdf_to_word_images(workdir, src)
    return out_img, media, suffix, {"X-Word-Mode": "images-fallback"}


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def pdf_to_excel(workdir: Path, src: Path):
    """Tables (or, failing that, text columns) from a PDF into an .xlsx file. Runs in its own process."""
    out = workdir / "output.xlsx"
    try:
        r = run_limited([sys.executable, str(Path(__file__).with_name("worker.py")), "excel", str(src), str(out), str(MAX_EXCEL_PAGES)],
                           capture_output=True, text=True, timeout=EXCEL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "PDF-to-Excel conversion timed out. Try a smaller file or use OCR PDF first.")
    if r.returncode == 2:
        raise HTTPException(422, "No readable text or transaction tables were found, even after automatic OCR. Please check the PDF or try OCR PDF manually.")
    if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        detail = (r.stderr or "").strip()[-500:]
        log.error("excel worker failed: %s", detail)
        if "Automatic OCR" in detail or "OCR is unavailable" in detail or "Coordinate OCR" in detail:
            raise HTTPException(422, detail)
        raise HTTPException(422, "Could not extract this PDF. It may be damaged, protected, or use an unsupported layout.")
    try:
        info = json.loads(r.stdout.strip().splitlines()[-1])
        mode = info.get("mode", "tables")
        ocr_pages = int(info.get("ocr_pages", 0))
    except Exception:
        mode, ocr_pages = "tables", 0
    return out, XLSX, ".xlsx", {"X-Excel-Mode": mode, "X-Excel-OCR": "applied" if ocr_pages else "not-needed"}


def word_to_excel(workdir: Path, src: Path):
    """Tables in a Word file into an .xlsx (one sheet per table). Runs in its own process."""
    if src.suffix.lower() != ".docx":          # DOC, ODT, RTF: let LibreOffice make a DOCX first
        with office_lock:
            run(["soffice", f"-env:UserInstallation=file://{LO_PROFILE}", "--headless", "--norestore",
                 "--convert-to", "docx", "--outdir", str(workdir), str(src)])
        src = workdir / "input.docx"
        if not src.exists():
            raise HTTPException(422, "Conversion failed.")
    out = workdir / "output.xlsx"
    try:
        r = run_limited([sys.executable, str(Path(__file__).with_name("worker.py")), "wordexcel", str(src), str(out)],
                        capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Conversion timed out. Try a smaller file.")
    if r.returncode == 2:
        raise HTTPException(422, "No tables or text were found in this document.")
    if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        log.error("word-excel worker failed: %s", (r.stderr or "")[-500:])
        raise HTTPException(422, "Could not read this document. It may be damaged or password-protected.")
    try:
        mode = json.loads(r.stdout.strip().splitlines()[-1]).get("mode", "tables")
    except Exception:
        mode = "tables"
    return out, XLSX, ".xlsx", {"X-Excel-Mode": mode}


def html_to_pdf(page: str):
    def work(workdir: Path, src: Path):
        if src.stat().st_size > HTML_MAX_MB * 1024 * 1024:
            raise HTTPException(413, f"HTML file too large (max {HTML_MAX_MB} MB).")
        out = workdir / "output.pdf"
        try:
            r = run_limited([sys.executable, str(Path(__file__).with_name("worker.py")), "html", str(src), str(out), page, str(HTML_MAX_PAGES)],
                            capture_output=True, text=True, timeout=HTML_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Conversion timed out. Try a smaller file.")
        if r.returncode == 3:
            raise HTTPException(413, f"Too many pages (max {HTML_MAX_PAGES}).")
        if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            log.error("html worker failed: %s", (r.stderr or "")[-500:])
            raise HTTPException(422, "Could not convert this HTML file.")
        return out, PDF, ".pdf"
    return work


def repair_pdf(workdir: Path, src: Path):
    """Rebuild a damaged PDF: first with qpdf (through pikepdf), then, if that fails, by re-printing it with Ghostscript."""
    import pikepdf
    out = workdir / "output.pdf"
    method = None
    try:
        with pikepdf.open(src) as pdf:               # pikepdf repairs broken cross-reference tables while opening
            if len(pdf.pages) > 0:
                pdf.save(out)
                method = "rebuilt"
    except pikepdf.PasswordError:
        raise HTTPException(400, "This PDF is password-protected. Unlock it first, then repair it.")
    except Exception as e:
        log.info("qpdf repair failed (%s), trying Ghostscript", e)
    if not method:
        try:
            run(["gs", "-dSAFER", "-o", str(out), "-sDEVICE=pdfwrite", "-dPDFSETTINGS=/default", "-dQUIET", str(src)])
            method = "reprinted"
        except Exception as e:                       # includes Ghostscript not being installed
            log.info("Ghostscript repair failed: %s", e)
            method = None
    ok = False
    if method and out.exists():
        try:
            with pikepdf.open(out) as chk:
                ok = len(chk.pages) > 0
        except Exception:
            ok = False
    if not ok:
        raise HTTPException(422, "This PDF is too damaged to repair. If you have another copy or the original file, use that instead.")
    return out, PDF, "-repaired.pdf", {"X-Repair-Method": method}


def pdf_to_jpg(dpi: int):
    def work(workdir: Path, src: Path):
        try:
            check_render_size(src, dpi, MAX_PAGES)
        except GuardError as e:
            raise HTTPException(e.status, e.message)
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
            "gs", "-dSAFER", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.4", f"-dPDFSETTINGS=/{level}",
            "-dNOPAUSE", "-dQUIET", "-dBATCH", f"-sOutputFile={out}", str(src),
        ])
        if not out.exists() or out.stat().st_size == 0:
            raise HTTPException(422, "Compression did not produce a valid output file.")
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
        run(["ocrmypdf", "--skip-text", "--optimize", "1", "--tesseract-timeout", "60", "--max-image-mpixels", "100", "-l", lang, str(src), str(out)])
        return out, PDF, "-ocr.pdf"
    return work


# ---- Routes ----
@app.get("/health")
def health():
    # "tools" lists the API routes this deployment really has, so you can see at a glance which version is live
    if not HEALTH_DETAILS:
        return {"status": "ok"}
    return {
        "status": "ok",
        "tools": sorted({r.path for r in app.routes if getattr(r, "path", "").startswith("/api/")}),
        # how many conversions are running right now (a heavy job count at its maximum means new slow jobs must wait)
        "running": {"heavy": f"{MAX_HEAVY - heavy_jobs._value}/{MAX_HEAVY}", "quick": f"{MAX_JOBS - jobs._value}/{MAX_JOBS}"},
    }


OFFICE = {
    "word-to-pdf": {".doc", ".docx", ".odt", ".rtf"},
    "excel-to-pdf": {".xls", ".xlsx", ".ods", ".csv"},
    "powerpoint-to-pdf": {".ppt", ".pptx", ".odp"},
}


def _office_route(exts):
    def endpoint(file: UploadFile = File(...)):
        return process(file, exts, office_to_pdf, heavy=True)
    return endpoint


for slug, exts in OFFICE.items():
    app.add_api_route(f"/api/{slug}", _office_route(exts), methods=["POST"])


@app.post("/api/pdf-to-word")
def api_pdf_to_word(file: UploadFile = File(...), mode: str = Form("auto")):
    works = {"auto": pdf_to_word_auto, "fast": pdf_to_word_fast, "accurate": pdf_to_word_accurate, "images": pdf_to_word_images}
    if mode not in works:
        raise HTTPException(400, "mode must be auto, fast, accurate or images.")
    return process(file, {".pdf"}, works[mode], heavy=True)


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


@app.post("/api/pdf-to-excel")
def api_pdf_to_excel(file: UploadFile = File(...)):
    return process(file, {".pdf"}, pdf_to_excel, heavy=True)


@app.post("/api/word-to-excel")
def api_word_to_excel(file: UploadFile = File(...)):
    return process(file, {".docx", ".doc", ".odt", ".rtf"}, word_to_excel, heavy=True)


@app.post("/api/html-to-pdf")
def api_html_to_pdf(file: UploadFile = File(...), page: str = Form("A4")):
    if page not in ("A4", "Letter"):
        raise HTTPException(400, "page must be A4 or Letter.")
    return process(file, {".html", ".htm"}, html_to_pdf(page), heavy=True)


@app.post("/api/repair")
def api_repair(file: UploadFile = File(...)):
    return process(file, {".pdf"}, repair_pdf, lenient=True)


@app.post("/api/ocr")
def api_ocr(file: UploadFile = File(...), lang: str = Form("eng")):
    if not re.fullmatch(r"[a-z]{3}(\+[a-z]{3})*", lang):
        raise HTTPException(400, "Invalid language code, e.g. eng or eng+hin.")
    return process(file, {".pdf"}, ocr(lang), heavy=True)
