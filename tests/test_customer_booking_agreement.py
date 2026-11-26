# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Customers see their booking's agreement once the property team approves it, and can
download it (and its signed copy); never another customer's, never a draft (20 Nov 2026)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_agreements import SIGNED_PDF, storage  # noqa: F401
from tests.test_booking_agreements import SIGNERS, agreement_docx, store
from tests.test_client_api import CUSTOMER, book, hub, priya, ravi  # noqa: F401
from tests.test_resources import V1

ADMIN = f"{V1}/admin"


def test_customer_sees_approved_booking_agreement_only(
    api: TestClient,
    priya: TestClient,
    ravi: TestClient,
    hub: dict,
    storage,  # noqa: ANN001
) -> None:
    mine = book(priya, hub["seat1"])
    assert api.post(f"{V1}/bookings/{mine['id']}/confirm").status_code == 200

    # Nothing yet.
    response = priya.get(f"{CUSTOMER}/bookings/{mine['id']}/agreement")
    assert response.status_code == 200 and response.json() is None

    doc = store(api, mine["id"], agreement_docx())
    # A draft under review is not shown, nor downloadable.
    assert priya.get(f"{CUSTOMER}/bookings/{mine['id']}/agreement").json() is None
    assert priya.get(f"{CUSTOMER}/booking-documents/{doc['id']}/download").status_code == 404

    assert api.post(f"{ADMIN}/booking-documents/{doc['id']}/approve").status_code == 200
    seen = priya.get(f"{CUSTOMER}/bookings/{mine['id']}/agreement").json()
    assert seen["reference"] == doc["reference"] and seen["status"] == "APPROVED"
    assert seen["has_signed_copy"] is False
    link = priya.get(f"{CUSTOMER}/booking-documents/{doc['id']}/download")
    assert link.status_code == 200 and link.json()["url"]
    assert (
        priya.get(f"{CUSTOMER}/booking-documents/{doc['id']}/download?signed=true").status_code
        == 404
    )

    # Another customer gets nothing.
    assert ravi.get(f"{CUSTOMER}/bookings/{mine['id']}/agreement").status_code == 404
    assert ravi.get(f"{CUSTOMER}/booking-documents/{doc['id']}/download").status_code == 404

    signed = api.post(
        f"{ADMIN}/booking-documents/{doc['id']}/signed-copy",
        data={"signed_on": "2026-11-18", "signers": SIGNERS},
        files={"file": ("signed.pdf", SIGNED_PDF, "application/pdf")},
    )
    assert signed.status_code == 201, signed.text
    seen = priya.get(f"{CUSTOMER}/bookings/{mine['id']}/agreement").json()
    assert seen["status"] == "SIGNED" and seen["has_signed_copy"] is True
    assert (
        priya.get(f"{CUSTOMER}/booking-documents/{doc['id']}/download?signed=true").status_code
        == 200
    )
