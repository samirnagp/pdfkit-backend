import main

EXPECTED_POST_ROUTES = {
    "/api/word-to-pdf",
    "/api/excel-to-pdf",
    "/api/powerpoint-to-pdf",
    "/api/pdf-to-word",
    "/api/pdf-to-jpg",
    "/api/compress",
    "/api/protect",
    "/api/unlock",
    "/api/pdf-to-excel",
    "/api/repair",
    "/api/ocr",
}


def test_health_reports_all_existing_api_routes(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert EXPECTED_POST_ROUTES.issubset(set(body["tools"]))


def test_openapi_keeps_existing_route_contract(client):
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    assert EXPECTED_POST_ROUTES.issubset(set(paths))
    schema_ref = paths["/api/compress"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]["$ref"]
    schema_name = schema_ref.rsplit("/", 1)[-1]
    assert "file" in schema["components"]["schemas"][schema_name]["required"]


def test_health_has_nosniff_header(client):
    response = client.get("/health")
    assert response.headers.get("x-content-type-options") == "nosniff"


def test_cors_preflight_accepts_production_origin(client):
    response = client.options(
        "/api/compress",
        headers={
            "Origin": "https://easypdf.website",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "https://easypdf.website"


def test_disallowed_origin_is_rejected(client):
    response = client.post(
        "/api/compress",
        headers={"Origin": "https://not-your-site.example"},
        files={"file": ("bad.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 403


def test_upload_extension_validation_is_preserved(client):
    response = client.post(
        "/api/word-to-pdf",
        files={"file": ("notes.txt", b"not a document", "text/plain")},
    )
    assert response.status_code == 415


def test_pdf_header_validation_rejects_non_pdf(client):
    response = client.post(
        "/api/compress",
        files={"file": ("not-a-pdf.pdf", b"this is not a pdf", "application/pdf")},
    )
    assert response.status_code == 400


def test_pdf_to_jpg_rejects_out_of_range_dpi(client):
    response = client.post(
        "/api/pdf-to-jpg",
        data={"dpi": "500"},
        files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 400


def test_ocr_language_validation_rejects_invalid_language(client):
    response = client.post(
        "/api/ocr",
        data={"lang": "english;rm -rf"},
        files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 400


def test_rate_limit_returns_retry_after(client, monkeypatch):
    monkeypatch.setattr(main, "RATE", 1)
    first = client.post("/api/compress", files={"file": ("x.txt", b"x", "text/plain")})
    second = client.post("/api/compress", files={"file": ("x.txt", b"x", "text/plain")})
    assert first.status_code == 415
    assert second.status_code == 429
    assert second.headers.get("retry-after") == "60"


def test_response_headers_prevent_caching_of_api_errors(client):
    response = client.post("/api/compress", files={"file": ("x.txt", b"x", "text/plain")})
    assert response.status_code == 415
    assert response.headers.get("cache-control") == "no-store"


def test_origin_parser_rejects_repository_paths():
    import pytest
    with pytest.raises(ValueError, match="without a path"):
        main._parse_origins("https://example.com/my-repo/")


def test_upload_size_limit_is_enforced_while_streaming(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_MB", 0)
    response = client.post(
        "/api/compress",
        files={"file": ("too-large.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 413


def test_client_cannot_choose_its_rate_limit_identity_with_forwarded_for(client, monkeypatch):
    monkeypatch.setattr(main, "RATE", 1)
    first = client.post(
        "/api/compress",
        headers={"X-Forwarded-For": "198.51.100.10"},
        files={"file": ("x.txt", b"x", "text/plain")},
    )
    second = client.post(
        "/api/compress",
        headers={"X-Forwarded-For": "203.0.113.20"},
        files={"file": ("x.txt", b"x", "text/plain")},
    )
    assert first.status_code == 415
    assert second.status_code == 429



def test_excel_to_pdf_prepares_xlsx_to_fit_one_page_width(tmp_path):
    from openpyxl import Workbook, load_workbook

    source = tmp_path / "wide.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Wide data"
    sheet.append(["A", "B", "C", "D", "E", "F", "G"])
    sheet.append([1, 2, 3, 4, 5, 6, 7])
    workbook.save(source)

    prepared_path = main.prepare_excel_for_pdf(tmp_path, source)
    assert prepared_path != source
    prepared = load_workbook(prepared_path)
    settings = prepared["Wide data"].page_setup
    assert prepared["Wide data"].sheet_properties.pageSetUpPr.fitToPage is True
    assert settings.fitToWidth == 1
    assert settings.fitToHeight == 0
    assert settings.orientation == "landscape"
    assert settings.paperSize == "9"  # A4 paper size code


def test_excel_to_pdf_keeps_non_xlsx_source_unchanged(tmp_path):
    source = tmp_path / "legacy.xls"
    source.write_bytes(b"legacy")
    assert main.prepare_excel_for_pdf(tmp_path, source) == source
