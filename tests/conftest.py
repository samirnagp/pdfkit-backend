import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Set deterministic origins before importing the application module.
os.environ.setdefault(
    "ALLOWED_ORIGINS",
    "http://localhost:8080,https://easypdf.website,https://www.easypdf.website,https://easypdf.co.in,https://www.easypdf.co.in",
)

os.environ.setdefault("PUBLIC_DOCS", "1")      # tests read /openapi.json
os.environ.setdefault("HEALTH_DETAILS", "1")  # tests read the tool list on /health

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture
def client():
    with TestClient(main.app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def clear_rate_limits():
    with main._hits_lock:
        main._hits.clear()
    yield
    with main._hits_lock:
        main._hits.clear()
