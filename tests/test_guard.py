"""Tests for upload_guard (standard library only). Run with: python -m pytest -q   or   python tests/test_guard.py"""
import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import upload_guard as g

PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
tmp = Path(tempfile.mkdtemp())


def write(name, data):
    p = tmp / name
    p.write_bytes(data)
    return p


def zip_bytes(entries, compress=zipfile.ZIP_DEFLATED):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", compress) as z:
        for n, d in entries.items():
            z.writestr(n, d)
    return b.getvalue()


def rejects(fn, *a, status=None):
    try:
        fn(*a)
    except g.GuardError as e:
        return status is None or e.status == status
    return False


def test_valid_pdf_accepted():
    g.validate_upload(write("ok.pdf", PDF), ".pdf")


def test_programs_disguised_as_pdf_rejected():
    assert rejects(g.validate_upload, write("a.pdf", b"MZ\x90\x00" + b"\0" * 300), ".pdf")
    assert rejects(g.validate_upload, write("b.pdf", b"\x7fELF" + b"\0" * 300), ".pdf")
    assert rejects(g.validate_upload, write("c.pdf", b"#!/bin/sh\nrm -rf /\n" + b" " * 100), ".pdf")
    assert rejects(g.validate_upload, write("d.pdf", b"PK\x03\x04" + b"\0" * 300), ".pdf")
    assert rejects(g.validate_upload, write("e.pdf", b"<html><script>x</script></html>" + b" " * 100), ".pdf")


def test_pdf_marker_must_be_at_start():
    assert rejects(g.validate_upload, write("f.pdf", b"MZ" + b"\0" * 100 + PDF), ".pdf")       # old check let this pass
    assert rejects(g.validate_upload, write("g.pdf", b"hello world\n" + PDF), ".pdf")


def test_payload_after_eof_rejected():
    assert rejects(g.validate_upload, write("h.pdf", PDF + b"MZ" * 4000), ".pdf")


def test_repair_mode_is_lenient_but_still_blocks_programs():
    g.validate_upload(write("i.pdf", b"junk\n" + PDF), ".pdf", True)
    g.validate_upload(write("j.pdf", PDF.replace(b"%%EOF", b"")), ".pdf", True)
    assert rejects(g.validate_upload, write("k.pdf", b"MZ" + b"\0" * 100 + PDF), ".pdf", True)


def test_office_files_need_the_right_signature():
    docx = zip_bytes({"[Content_Types].xml": "<x/>", "word/document.xml": "<d/>"})
    g.validate_upload(write("ok.docx", docx), ".docx")
    assert rejects(g.validate_upload, write("bad.docx", b"MZ" + b"\0" * 100), ".docx")
    assert rejects(g.validate_upload, write("noct.docx", zip_bytes({"a.txt": "hi"})), ".docx")
    assert rejects(g.validate_upload, write("bad.doc", PDF), ".doc")
    g.validate_upload(write("ok.rtf", b"{\\rtf1\\ansi hello}"), ".rtf")
    assert rejects(g.validate_upload, write("bad.csv", b"MZ\x90\x00,a,b\n"), ".csv")


def test_zip_bomb_rejected():
    bomb = zip_bytes({"[Content_Types].xml": "<x/>", "word/big.xml": b"0" * (60 * 1024 * 1024)})
    assert rejects(g.validate_upload, write("bomb.docx", bomb), ".docx", status=413)
    many = zip_bytes({"[Content_Types].xml": "<x/>", **{f"f{i}.xml": "x" for i in range(3100)}})
    assert rejects(g.validate_upload, write("many.docx", many), ".docx", status=413)
    evil = zip_bytes({"[Content_Types].xml": "<x/>", "../../etc/passwd": "x"})
    assert rejects(g.validate_upload, write("evil.docx", evil), ".docx", status=415)


def test_run_limited_kills_slow_commands():
    import subprocess
    import time
    t = time.time()
    try:
        g.run_limited(["sleep", "30"], timeout=1)
        assert False, "should time out"
    except subprocess.TimeoutExpired:
        pass
    assert time.time() - t < 5


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
    print("\nAll guard tests passed.")
