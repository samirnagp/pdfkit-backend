"""Heavy helpers that run in a separate process, so the web server stays responsive.

Usage:  python worker.py excel INPUT.pdf OUTPUT.xlsx MAX_PAGES
Prints one JSON line, for example {"mode": "tables", "tables": 3, "pages": 2}
Exit codes: 0 = ok, 2 = nothing could be extracted (for example a scanned PDF), 1 = any other error.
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
                    ws.append(r)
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
                        ws.append([to_cell(p) for p in re.split(r"\s{2,}", line.strip())])
            if ws.max_row <= 1 and ws["A1"].value is None:
                return None
            autosize(ws)
        n_pages = len(pages)
    wb.save(out)
    return {"mode": mode, "tables": tables, "pages": n_pages}


def main():
    if len(sys.argv) < 5 or sys.argv[1] != "excel":
        print("usage: worker.py excel INPUT OUTPUT MAX_PAGES", file=sys.stderr)
        return 1
    try:
        info = pdf_to_excel(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 1
    if info is None:
        return 2
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    sys.exit(main())
