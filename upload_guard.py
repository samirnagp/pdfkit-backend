"""Upload safety checks for PDFKit: real file-type checks, ZIP-bomb limits, page-size limits and a process runner
that kills the whole process group on timeout. Standard library only."""
import os
import re
import shutil
import signal
import subprocess
import zipfile
from pathlib import Path

MAX_ZIP_ENTRIES = int(os.getenv("MAX_ZIP_ENTRIES", "3000"))
MAX_ZIP_TOTAL_MB = int(os.getenv("MAX_ZIP_TOTAL_MB", "300"))     # total size after unpacking
MAX_ZIP_RATIO = int(os.getenv("MAX_ZIP_RATIO", "100"))           # per file, when the file is over 1 MB
MAX_RENDER_MPIXELS = int(os.getenv("MAX_RENDER_MPIXELS", "100"))  # biggest single page image we will draw
PDF_TAIL_ALLOWANCE = 4096                                        # bytes allowed after the last %%EOF


class GuardError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


BAD_START = [
    (b"MZ", "a Windows program"), (b"\x7fELF", "a Linux program"), (b"#!", "a script"),
    (b"\xca\xfe\xba\xbe", "a program"), (b"\xcf\xfa\xed\xfe", "a program"),
    (b"<?php", "a script"), (b"<script", "a script"), (b"<html", "a web page"), (b"<!DOCTYPE", "a web page"),
]
ZIP_EXTS = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
OLE_EXTS = {".doc", ".xls", ".ppt"}
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _reject_known_programs(head: bytes, allow_zip: bool = False, allow_markup: bool = False):
    h = head.lstrip(b"\xef\xbb\xbf")[:16]
    for sig, what in BAD_START:
        if allow_markup and what in ("a web page",):
            continue
        if h.startswith(sig) or h.lower().startswith(sig.lower()):
            raise GuardError(415, f"This file is {what}, not a document.")
    if not allow_zip and h.startswith(b"PK"):
        raise GuardError(415, "This file is an archive, not a PDF.")


def check_pdf(path: Path, lenient: bool = False):
    size = path.stat().st_size
    with open(path, "rb") as f:
        head = f.read(1024)
        _reject_known_programs(head)                          # always, even in repair mode
        if lenient:                                           # Repair PDF accepts damaged files
            if b"%PDF-" not in head:
                raise GuardError(400, "This does not look like a PDF.")
            return
        if not head.startswith(b"%PDF-") or not re.match(rb"%PDF-[12]\.\d", head[:8]):
            raise GuardError(400, "This does not look like a valid PDF.")
        f.seek(max(0, size - 2048 - PDF_TAIL_ALLOWANCE))
        tail = f.read()
    pos = tail.rfind(b"%%EOF")
    if pos == -1:
        raise GuardError(400, "This PDF looks incomplete. Try the Repair PDF tool first.")
    if len(tail) - (pos + 5) > PDF_TAIL_ALLOWANCE:
        raise GuardError(400, "This file has extra data after the PDF and was rejected.")


def check_zip(path: Path, ext: str):
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise GuardError(413, "This file contains too many parts.")
            total = 0
            names = set()
            for i in infos:
                n = i.filename
                if n.startswith(("/", "\\")) or ".." in n.replace("\\", "/").split("/") or "\\" in n:
                    raise GuardError(415, "This file contains unsafe paths.")
                total += i.file_size
                if total > MAX_ZIP_TOTAL_MB * 1024 * 1024:
                    raise GuardError(413, "This file expands to an unsafe size.")
                if i.file_size > 1024 * 1024 and i.compress_size > 0 and i.file_size / i.compress_size > MAX_ZIP_RATIO:
                    raise GuardError(413, "This file looks like a decompression bomb.")
                names.add(n)
            need = "[Content_Types].xml" if ext in {".docx", ".xlsx", ".pptx"} else "mimetype"
            if need not in names:
                raise GuardError(415, "This is not a valid Office document.")
    except zipfile.BadZipFile:
        raise GuardError(415, "This is not a valid Office document.")


def check_office(path: Path, ext: str):
    with open(path, "rb") as f:
        head = f.read(8192)
    if ext in ZIP_EXTS:
        if not head.startswith(b"PK\x03\x04"):
            raise GuardError(415, "This file does not match its type.")
        check_zip(path, ext)
    elif ext in OLE_EXTS:
        if not head.startswith(OLE_MAGIC):
            raise GuardError(415, "This file does not match its type.")
    elif ext == ".rtf":
        if not head.lstrip().startswith(b"{\\rtf"):
            raise GuardError(415, "This file does not match its type.")
    elif ext in {".html", ".htm"}:
        _reject_known_programs(head, allow_markup=True)
        if b"\x00" in head:
            raise GuardError(415, "This is not an HTML file.")
    elif ext == ".csv":
        _reject_known_programs(head)
        if b"\x00" in head:
            raise GuardError(415, "This is not a text spreadsheet.")
    else:
        raise GuardError(415, "Unsupported file type.")


def validate_upload(path: Path, ext: str, lenient: bool = False):
    """Call right after the upload is saved. Raises GuardError."""
    if ext == ".pdf":
        check_pdf(path, lenient)
    else:
        check_office(path, ext)


def run_limited(cmd, capture_output=True, timeout=None, check=False, text=False):
    """Like subprocess.run, but the program gets its own process group (so LibreOffice helpers are killed
    too on timeout) and CPU and output-size limits via prlimit when available."""
    argv = list(cmd)
    if shutil.which("prlimit"):
        cpu = int((timeout or 300) + 30)
        argv = ["prlimit", f"--cpu={cpu}", f"--fsize={400 * 1024 * 1024}", "--core=0", "--"] + argv
    p = subprocess.Popen(argv, stdout=subprocess.PIPE if capture_output else None,
                         stderr=subprocess.PIPE if capture_output else None,
                         start_new_session=True, text=text)

    def kill():
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            p.kill()
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill(); p.communicate()
        raise subprocess.TimeoutExpired(cmd, timeout)
    except BaseException:
        kill(); raise
    if check and p.returncode:
        raise subprocess.CalledProcessError(p.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def check_render_size(src: Path, dpi: int, max_pages: int):
    """Stop a PDF that declares a gigantic page from exhausting memory when rendered to images."""
    try:
        r = run_limited(["pdfinfo", "-f", "1", "-l", str(max_pages), str(src)], timeout=20, text=True)
    except Exception:
        raise GuardError(422, "Could not read this PDF. It may be damaged or protected.")
    for m in re.finditer(r"Page\s+\d+\s+size:\s+([\d.]+)\s+x\s+([\d.]+)\s+pts", r.stdout or ""):
        w, h = float(m.group(1)), float(m.group(2))
        if (w / 72 * dpi) * (h / 72 * dpi) > MAX_RENDER_MPIXELS * 1_000_000:
            raise GuardError(413, "A page in this PDF is too large to convert at this quality.")
