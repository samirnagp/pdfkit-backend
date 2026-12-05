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
        # All columns must stay together on every page; rows continue vertically.
        assert len(pdf) >= 2

        page_texts = [page.get_text("text") for page in pdf]
        for page_number, page_text in enumerate(page_texts, start=1):
            missing_headers = [
                header for header in headers if header not in page_text
            ]
            assert not missing_headers, (
                f"Page {page_number} is missing column headers: "
                + ", ".join(missing_headers)
            )

        # Every generated invoice must be present, not just the first and last.
        import re

        invoice_ids = {
            match.group(0)
            for page_text in page_texts
            for match in re.finditer(r"INV-\\d{4}", page_text)
        }
        expected_invoice_ids = {f"INV-{number:04d}" for number in range(1, 81)}
        assert invoice_ids == expected_invoice_ids, (
            f"Missing invoice IDs: {sorted(expected_invoice_ids - invoice_ids)}; "
            f"unexpected IDs: {sorted(invoice_ids - expected_invoice_ids)}"
        )

        # The sheet's first page should be A4 landscape.
        assert pdf[0].rect.width > pdf[0].rect.height
