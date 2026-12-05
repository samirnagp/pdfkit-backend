"""Real LibreOffice integration coverage for Excel-to-PDF pagination."""
import shutil

import fitz
import pytest
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import main


def test_excel_to_pdf_fits_wide_workbook_to_one_page_width_and_multiple_pages(tmp_path):
    """Export a 12-column, 80-row XLSX and inspect the actual rendered PDF."""
    if not shutil.which("soffice"):
        pytest.skip("LibreOffice (soffice) is required for this integration test")

    headers = [
        "Invoice ID",
        "Customer",
        "Date",
        "Product",
        "Description",
        "Quantity",
        "Unit Price",
        "Tax",
        "Discount",
        "Total",
        "Payment Status",
        "Reference",
    ]

    source = tmp_path / "wide-multipage.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Wide multi-page data"
    sheet.append(headers)

    for row_number in range(1, 81):
        sheet.append(
            [
                f"INV-{row_number:04d}",
                f"Customer {row_number:03d}",
                f"2026-01-{(row_number % 28) + 1:02d}",
                f"Product {row_number % 9}",
                f"Description for invoice item {row_number}",
                row_number % 7 + 1,
                125.50 + row_number,
                18.0,
                5.0,
                125.50 + row_number + 18.0 - 5.0,
                "Paid" if row_number % 2 else "Pending",
                f"REF-{row_number:05d}",
            ]
        )

    sheet.freeze_panes = "A2"
    sheet.sheet_view.showGridLines = False
    sheet.row_dimensions[1].height = 24
    for column_number in range(1, len(headers) + 1):
        column = get_column_letter(column_number)
        sheet.column_dimensions[column].width = 18
        cell = sheet.cell(row=1, column=column_number)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    workbook.save(source)

    pdf_path, media_type, suffix = main.office_to_pdf(tmp_path, source)

    assert media_type == main.PDF
    assert suffix == ".pdf"
    assert pdf_path.exists()
    assert pdf_path.stat().st_size > 0

    with fitz.open(pdf_path) as pdf:
        # 80 data rows must continue vertically; fit-to-height must not squash
        # the whole workbook onto one page.
        assert len(pdf) >= 2

        first_page = pdf[0]
        # A4 landscape confirms the wide sheet was laid out horizontally.
        assert first_page.rect.width > first_page.rect.height

        first_page_text = first_page.get_text("text")
        missing_headers = [header for header in headers if header not in first_page_text]
        assert not missing_headers, (
            "The first PDF page is missing columns: " + ", ".join(missing_headers)
        )
