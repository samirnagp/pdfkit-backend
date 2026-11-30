"""Tests for Word to Excel, HTML to PDF (blocked fetcher) and HTML upload checks. Run: python tests/test_new_tools.py"""
import subprocess
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
tmp = Path(tempfile.mkdtemp())


def need_office():
    """The Word to Excel tests need python-docx and openpyxl. Skip them if they are not installed."""
    try:
        import docx, openpyxl  # noqa: F401
    except ImportError:
        try:
            import pytest
            pytest.skip("python-docx / openpyxl not installed")
        except ImportError:
            return False
    return True


def make_docx(path, with_table=True, text="Hello"):
    from docx import Document
    d = Document()
    d.add_paragraph(text)
    if with_table:
        t = d.add_table(rows=3, cols=3)
        for r, row in enumerate([["Name", "Qty", "Note"], ["Pen", "1,200", '=HYPERLINK("http://evil.example","x")'], ["Pad", "7.5", "00123"]]):
            for c, v in enumerate(row):
                t.cell(r, c).text = v
        t.cell(2, 0).merge(t.cell(2, 1))
    d.save(path)


def worker(*args):
    return subprocess.run([sys.executable, str(ROOT / "worker.py"), *map(str, args)], capture_output=True, text=True)


def test_word_to_excel_tables_and_formula_safety():
    if not need_office():
        return
    from openpyxl import load_workbook
    src, out = tmp / "a.docx", tmp / "a.xlsx"
    make_docx(src)
    r = worker("wordexcel", src, out)
    assert r.returncode == 0, r.stderr
    ws = load_workbook(out)["Table 1"]
    assert ws["A1"].value == "Name"
    assert ws["B2"].value == 1200                                  # clean number
    assert ws["C2"].value.startswith("=") and ws["C2"].data_type == "s"   # stays TEXT, never a formula
    assert ws["C3"].value == "00123"                                # codes keep their zeros


def test_word_without_tables_gives_text_sheet():
    if not need_office():
        return
    from openpyxl import load_workbook
    src, out = tmp / "b.docx", tmp / "b.xlsx"
    make_docx(src, with_table=False, text="Only a paragraph")
    assert worker("wordexcel", src, out).returncode == 0
    assert load_workbook(out)["Text"]["A1"].value == "Only a paragraph"


def test_empty_word_file_exit_code_2():
    if not need_office():
        return
    from docx import Document
    src = tmp / "c.docx"
    Document().save(src)
    assert worker("wordexcel", src, tmp / "c.xlsx").returncode == 2


def test_html_fetcher_blocks_files_and_network():
    seen = {}

    class FakeHTML:
        def __init__(self, string=None, base_url=None, url_fetcher=None):
            seen["fetch"] = url_fetcher
        def render(self, stylesheets=None):
            class D: pages = [1]
            D.write_pdf = lambda self, p: open(p, "wb").write(b"%PDF-1.4 fake %%EOF")
            return D()
    fake = types.ModuleType("weasyprint")
    fake.HTML, fake.CSS = FakeHTML, lambda string: string
    fake.default_url_fetcher = lambda url, *a, **k: {"string": "ok"}
    sys.modules["weasyprint"] = fake
    import importlib
    import worker as w
    importlib.reload(w)
    src = tmp / "p.html"
    src.write_text("<h1>Hi</h1>")
    assert w.html_to_pdf(str(src), str(tmp / "p.pdf"), "A4", 10) == {"pages": 1}
    f = seen["fetch"]
    assert f("data:text/plain;base64,AAAA") == {"string": "ok"}
    for bad in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data/", "https://example.com/x.css", "ftp://x/y"):
        try:
            f(bad)
            assert False, "should be blocked: " + bad
        except ValueError:
            pass
    fake.HTML.render = lambda self, stylesheets=None: type("D", (), {"pages": list(range(50))})()
    assert w.html_to_pdf(str(src), str(tmp / "q.pdf"), "A4", 10) == "too_many_pages"


def test_html_upload_checks():
    import upload_guard as g
    ok = tmp / "ok.html"
    ok.write_text("<!DOCTYPE html><html><body>Hi</body></html>")
    g.validate_upload(ok, ".html")
    for name, data in (("exe.html", b"MZ\x90\x00" + b"\0" * 50), ("sh.html", b"#!/bin/sh\nrm -rf /"), ("zip.html", b"PK\x03\x04" + b"\0" * 50)):
        p = tmp / name
        p.write_bytes(data)
        try:
            g.validate_upload(p, ".html")
            assert False, name
        except g.GuardError:
            pass


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok  ", n)
    print("\nAll new-tool tests passed.")
