"""A seller (company profile) with an uploaded signature, for tests that issue invoices: no
invoice is issued without one (owner request of 3 Dec 2026). Needs the ``storage`` fixture
below, so the image is stored locally. Every value is invented."""

import io
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app.api.v1.endpoints.files import get_storage, get_storage_factory
from app.main import app
from app.storage import LocalStorage
from tests.test_contract_signing import profile_for
from tests.test_resources import V1

ADMIN = f"{V1}/admin"


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[LocalStorage]:
    """Files stored locally, for uploads and for files read only when needed (both overrides)."""
    local = LocalStorage(tmp_path, "http://testserver")
    app.dependency_overrides[get_storage] = lambda: local
    app.dependency_overrides[get_storage_factory] = lambda: lambda: local
    yield local
    app.dependency_overrides.pop(get_storage, None)
    app.dependency_overrides.pop(get_storage_factory, None)


def png(shade: int = 0) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (60, 20), (shade, shade, shade)).save(out, "PNG")
    return out.getvalue()


def images(response) -> list[bytes]:  # noqa: ANN001
    pages = PdfReader(io.BytesIO(response.content)).pages
    return [image.image.convert("RGB").tobytes()[:3] for page in pages for image in page.images]


def verify(api: TestClient, profile: dict) -> dict:
    """Mark its details checked: only a verified profile issues invoices (14 Dec 2026)."""
    path = f"{ADMIN}/company-profiles/{profile['id']}/verification"
    response = api.post(path, json={"verified": True})
    assert response.status_code == 200, response.text
    return response.json()


# Bank details every issued invoice needs (22 Dec 2026); invented.
READY_BANK = {
    "bank_name": "Yes Bank",
    "bank_account_name": "SIGMANIX TEST",
    "bank_account_number": "000111222333",
    "bank_ifsc": "YESB0001196",
}


def sign(api: TestClient, profile: dict, shade: int = 0, verified: bool = True) -> dict:
    """Its signature image, bank details where it has none, and, unless asked not to,
    verified: ready to issue invoices."""
    missing = {k: v for k, v in READY_BANK.items() if not profile.get(k)}
    if missing:
        filled = api.patch(f"{ADMIN}/company-profiles/{profile['id']}", json=missing)
        assert filled.status_code == 200, filled.text
    path = f"{ADMIN}/company-profiles/{profile['id']}/signature"
    response = api.put(path, files={"signature": ("signature.png", png(shade))})
    assert response.status_code == 200, response.text
    return verify(api, response.json()) if verified else response.json()


def signed_seller(api: TestClient, property_id: str, **over: object) -> dict:
    """A new company profile, linked to the property, with a signature image."""
    return sign(api, profile_for(api, property_id, **over))


@pytest.fixture
def seller_signed(api: TestClient, hub: dict, storage: object) -> dict:
    return signed_seller(api, hub["property"]["id"])
