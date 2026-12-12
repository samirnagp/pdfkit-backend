"""Heavy helpers that run in a separate process, so the web server stays responsive.

Usage:  python worker.py excel     INPUT.pdf  OUTPUT.xlsx MAX_PAGES
        python worker.py wordexcel INPUT.docx OUTPUT.xlsx
        python worker.py html      INPUT.html OUTPUT.pdf  PAGE(A4|Letter) MAX_PAGES
Prints one JSON line, for example {"mode": "tables", "tables": 3, "pages": 2}
Exit codes: 0 = ok, 2 = nothing could be extracted, 3 = too many pages, 1 = any other error.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

NUM = re.compile(r"^-?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")


def to_cell(value):
    """Clean a cell. Numbers become real numbers so Excel can add them up; codes such as 00123 stay text."""
    if value is None:
        return ""
    s = str(value).replace("\n", " ").strip()
    if NUM.match(s) and not re.match(r"^-?0\d", s.replace(",", "")):
        try:
            n = float(s.replace(",", ""))
            return int(n) if n.is_integer() and "." not in s else n
        except ValueError:
            return s
    return s


def put_row(ws, values):
    """Append a row. Text is always stored as TEXT, so a cell such as =HYPERLINK(...) can never run as a formula."""
    ws.append([None] * len(values))
    for cell, v in zip(ws[ws.max_row], values):
        cell.value = v
        if isinstance(v, str):
            cell.data_type = "s"


def autosize(ws):
    for col in ws.columns:
        longest = max((len(str(c.value)) for c in col if c.value is not None), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(max(10, longest + 2), 60)


def _pdf_text_page_count(path, max_pages):
    import pdfplumber
    with pdfplumber.open(path) as pdf:
        pages = pdf.pages[:max_pages]
        return len(pages), sum(bool((page.extract_text() or "").strip()) for page in pages)


def _ocr_pdf_if_needed(src, workdir, max_pages):
    page_count, text_pages = _pdf_text_page_count(src, max_pages)
    if page_count and text_pages == page_count:
        return src, 0
    ocr_path = Path(workdir) / "ocr-searchable.pdf"
    language = os.getenv("PDF_EXCEL_OCR_LANG", "eng")
    command = [
        "ocrmypdf", "--skip-text", "--optimize", "0",
        "--tesseract-timeout", "60", "--max-image-mpixels", "100",
        "-l", language, str(src), str(ocr_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=240)
    except FileNotFoundError:
        raise RuntimeError("OCR is unavailable on this server. Please try the OCR PDF tool first.")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Automatic OCR timed out. Please use OCR PDF first, then retry PDF to Excel.")
    if result.returncode != 0 or not ocr_path.is_file() or ocr_path.stat().st_size == 0:
        detail = (result.stderr or result.stdout or "").strip()[-500:]
        message = "Automatic OCR could not process this PDF. Please use OCR PDF first."
        raise RuntimeError(message + ((" (" + detail + ")") if detail else ""))
    return ocr_path, max(0, page_count - text_pages)


def _clean_table_rows(table):
    return [
        [to_cell(cell) for cell in row]
        for row in table
        if row and any(cell not in (None, "") for cell in row)
    ]


def pdf_to_excel(src, out, max_pages):
    import pdfplumber
    from openpyxl import Workbook
    from openpyxl.styles import Font

    workdir = Path(out).parent
    searchable_pdf, ocr_pages = _ocr_pdf_if_needed(src, workdir, max_pages)
    wb = Workbook()
    ws = wb.active
    ws.title = "Transactions"
    tables = 0
    rows_written = 0
    text_rows = 0
    previous_header = None

    with pdfplumber.open(searchable_pdf) as pdf:
        pages = pdf.pages[:max_pages]
        for page in pages:
            extracted = page.extract_tables() or []
            if not extracted:
                try:
                    extracted = page.extract_tables(table_settings={
                        "vertical_strategy": "text",
                        "horizontal_strategy": "text",
                        "min_words_vertical": 2,
                        "min_words_horizontal": 1,
                    }) or []
                except Exception:
                    extracted = []

            page_had_table = False
            for table in extracted:
                rows = _clean_table_rows(table)
                if not rows:
                    continue
                header = tuple(str(v).strip().casefold() for v in rows[0])
                if previous_header and header == previous_header:
                    rows = rows[1:]
                if not rows:
                    continue
                if rows_written and len(rows[0]) != len(previous_header or ()):
                    put_row(ws, [])
                for row in rows:
                    put_row(ws, row)
                    rows_written += 1
                previous_header = header
                tables += 1
                page_had_table = True

            if not page_had_table and not tables:
                layout_text = page.extract_text(layout=True) or ""
                for line in layout_text.splitlines():
                    if line.strip():
                        put_row(ws, [to_cell(part) for part in re.split(r"\s{2,}", line.strip())])
                        text_rows += 1

    if rows_written == 0 and text_rows == 0:
        return None

    if tables:
        for cell in ws[1]:
            cell.font = Font(bold=True)
    autosize(ws)
    wb.save(out)
    return {
        "mode": "ocr-tables" if ocr_pages and tables else "ocr-text" if ocr_pages else "tables" if tables else "text",
        "tables": tables,
        "pages": len(pages),
        "ocr_pages": ocr_pages,
        "rows": rows_written + text_rows,
        "sheets": 1,
    }

MAX_TABLES = 100
MAX_ROWS = 50000
CELL_LIMIT = 32000          # Excel stores at most 32,767 characters in one cell


def word_to_excel(src, out):
    """Word tables to Excel: one sheet per table. A document with no tables gives one 'Text' sheet, one paragraph per row."""
    from docx import Document
    from openpyxl import Workbook
    from openpyxl.styles import Font

    doc = Document(src)
    wb = Workbook()
    wb.remove(wb.active)
    tables = 0
    rows_total = 0
    for t in doc.tables[:MAX_TABLES]:
        rows = []
        for row in t.rows:
            seen, cells = set(), []
            for c in row.cells:
                key = id(c._tc)                  # a merged cell is returned once per column: keep its text once
                cells.append("" if key in seen else c.text[:CELL_LIMIT])
                seen.add(key)
            if any(x.strip() for x in cells):
                rows.append([to_cell(x) for x in cells])
        if not rows:
            continue
        rows_total += len(rows)
        if rows_total > MAX_ROWS:
            raise ValueError("too many rows")
        ws = wb.create_sheet(f"Table {tables + 1}"[:31])
        for r in rows:
            put_row(ws, r)
        for c in ws[1]:
            c.font = Font(bold=True)
        autosize(ws)
        tables += 1
    mode = "tables"
    if not tables:
        mode = "text"
        ws = wb.create_sheet("Text")
        for p in doc.paragraphs:
            if p.text.strip():
                put_row(ws, [p.text.strip()[:CELL_LIMIT]])
                if ws.max_row > MAX_ROWS:
                    raise ValueError("too many rows")
        if ws.max_row <= 1 and ws["A1"].value is None:
            return None
        autosize(ws)
    wb.save(out)
    return {"mode": mode, "tables": tables}


def html_to_pdf(src, out, page, max_pages):
    """Uploaded HTML file to PDF. No JavaScript runs, and NOTHING is fetched: no web addresses, no local files.
    Only images and fonts embedded in the file itself (data: addresses) are allowed."""
    from weasyprint import CSS, HTML, default_url_fetcher

    def blocked_fetcher(url, *args, **kwargs):
        if url.startswith("data:"):
            return default_url_fetcher(url, *args, **kwargs)
        raise ValueError("blocked")

    raw = open(src, "rb").read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    size = "Letter" if page == "Letter" else "A4"
    doc = HTML(string=text, base_url="about:blank", url_fetcher=blocked_fetcher).render(
        stylesheets=[CSS(string="@page { size: %s; margin: 15mm }" % size)])
    if len(doc.pages) > int(max_pages):
        return "too_many_pages"
    doc.write_pdf(out)
    return {"pages": len(doc.pages)}


def main():
    a = sys.argv
    try:
        if len(a) >= 5 and a[1] == "excel":
            info = pdf_to_excel(a[2], a[3], int(a[4]))
        elif len(a) >= 4 and a[1] == "wordexcel":
            info = word_to_excel(a[2], a[3])
        elif len(a) >= 6 and a[1] == "html":
            info = html_to_pdf(a[2], a[3], a[4], a[5])
            if info == "too_many_pages":
                return 3
        else:
            print("usage: see the top of worker.py", file=sys.stderr)
            return 1
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 1
    if info is None:
        return 2
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    sys.exit(main())
