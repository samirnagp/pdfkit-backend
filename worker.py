"""Heavy helpers that run in a separate process, so the web server stays responsive.

Usage:  python worker.py excel     INPUT.pdf  OUTPUT.xlsx MAX_PAGES
        python worker.py wordexcel INPUT.docx OUTPUT.xlsx
        python worker.py html      INPUT.html OUTPUT.pdf  PAGE(A4|Letter) MAX_PAGES
Prints one JSON line, for example {"mode": "tables", "tables": 3, "pages": 2}
Exit codes: 0 = ok, 2 = nothing could be extracted, 3 = too many pages, 1 = any other error.
"""
import json
import re
import sys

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


def pdf_to_excel(src, out, max_pages):
    import pdfplumber
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)
    tables = 0
    with pdfplumber.open(src) as pdf:
        pages = pdf.pages[:max_pages]
        for pno, page in enumerate(pages, 1):
            for tno, tbl in enumerate(page.extract_tables(), 1):
                rows = [[to_cell(c) for c in row] for row in tbl if row and any(c not in (None, "") for c in row)]
                if not rows:
                    continue
                ws = wb.create_sheet(f"Page{pno}-Table{tno}"[:31])
                for r in rows:
                    put_row(ws, r)
                for c in ws[1]:
                    c.font = Font(bold=True)
                autosize(ws)
                tables += 1
        mode = "tables"
        if not tables:
            # No ruled tables: split every text line into columns wherever there are 2 or more spaces in a row.
            mode = "text"
            ws = wb.create_sheet("Text")
            for pno, page in enumerate(pages, 1):
                for line in (page.extract_text(layout=True) or "").splitlines():
                    if line.strip():
                        put_row(ws, [to_cell(p) for p in re.split(r"\s{2,}", line.strip())])
            if ws.max_row <= 1 and ws["A1"].value is None:
                return None
            autosize(ws)
        n_pages = len(pages)
    wb.save(out)
    return {"mode": mode, "tables": tables, "pages": n_pages}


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
