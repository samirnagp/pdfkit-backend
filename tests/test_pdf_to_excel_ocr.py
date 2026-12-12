"""Regression tests for OCR-assisted PDF-to-Excel extraction."""
import json
import sys
import types

import pytest
from openpyxl import load_workbook

import worker


class FakePage:
    def __init__(self, text, table):
        self._text = text
        self._table = table

    def extract_text(self, layout=False):
        return self._text

    def extract_tables(self, table_settings=None):
        return [self._table] if self._table else []


class FakePdf:
    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def install_fake_pdfplumber(monkeypatch, original_pages, ocr_pages):
    def open_pdf(path):
        return FakePdf(ocr_pages if str(path).endswith("ocr-searchable.pdf") else original_pages)

    monkeypatch.setitem(sys.modules, "pdfplumber", types.SimpleNamespace(open=open_pdf))


def test_scanned_pdf_runs_ocr_and_combines_repeated_transaction_headers(tmp_path, monkeypatch):
    header = ["Date", "Description", "Debit", "Credit", "Balance"]
    rows_one = [header, ["01-01-2026", "Opening balance", "", "", "1000.00"]]
    rows_two = [header, ["02-01-2026", "ATM withdrawal", "100.00", "", "900.00"]]
    original = [FakePage("", None), FakePage("", None)]
    after_ocr = [FakePage("Date Description Debit Credit Balance", rows_one),
                 FakePage("Date Description Debit Credit Balance", rows_two)]
    install_fake_pdfplumber(monkeypatch, original, after_ocr)

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        output = command[-1]
        with open(output, "wb") as stream:
            stream.write(b"%PDF-ocr-test")
        return types.SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    source = tmp_path / "scanned.pdf"
    source.write_bytes(b"%PDF-original")
    output = tmp_path / "transactions.xlsx"

    info = worker.pdf_to_excel(source, output, 50)

    assert len(calls) == 1
    assert info["ocr_pages"] == 2
    assert info["sheets"] == 1
    workbook = load_workbook(output, data_only=True)
    assert workbook.sheetnames == ["Transactions"]
    values = list(workbook["Transactions"].values)
    assert len(values) == 3
    assert values[0] == tuple(header)
    assert values[1][1] == "Opening balance"
    assert values[2][1] == "ATM withdrawal"


def test_selectable_text_pdf_skips_automatic_ocr(tmp_path, monkeypatch):
    header = ["Date", "Description", "Amount"]
    pages = [FakePage("Date Description Amount", [header, ["01-01-2026", "Salary", "5000.00"]])]
    install_fake_pdfplumber(monkeypatch, pages, pages)

    def unexpected_ocr(*args, **kwargs):
        pytest.fail("OCR should not run for a PDF with selectable text")

    monkeypatch.setattr(worker.subprocess, "run", unexpected_ocr)
    source = tmp_path / "selectable.pdf"
    source.write_bytes(b"%PDF-original")
    output = tmp_path / "transactions.xlsx"

    info = worker.pdf_to_excel(source, output, 50)

    assert info["ocr_pages"] == 0
    assert info["mode"] == "tables"
    workbook = load_workbook(output, data_only=True)
    assert workbook.sheetnames == ["Transactions"]
    assert workbook["Transactions"].max_row == 2
