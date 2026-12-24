# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Bank and UPI details shown to a customer after a booking request (owner request,
24 Dec 2026): those of the company that bills the space, only for their own booking."""

import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Booking
from app.models.company import CompanyProfile
from app.models.property import Property
from app.models.space import Space
from tests.test_client_api import CUSTOMER, hub  # noqa: F401
from tests.test_customer_self_service import customer


def _profile(db: Session, name: str, **bank: str) -> CompanyProfile:
    profile = CompanyProfile(legal_name=name, **bank)
    db.add(profile)
    db.flush()
    return profile


def _book(client: TestClient, space_id: str, hour: int) -> dict:
    made = client.post(
        f"{CUSTOMER}/bookings",
        json={
            "space_id": space_id,
            "billing_period": "HOURLY",
            "start_at": f"2030-01-07T{hour:02d}:00:00+05:30",
            "end_at": f"2030-01-07T{hour + 1:02d}:00:00+05:30",
        },
    )
    assert made.status_code == 201, made.text
    return made.json()


def test_a_customer_sees_where_to_pay_for_their_own_booking(
    verifier: None, signing_key, hub: dict, db_session: Session
) -> None:
    owner = _profile(
        db_session,
        "Sigma Ventures Pvt Ltd",
        bank_name="Demo Bank",
        bank_account_number="000111222333",
        bank_ifsc="DEMO0001234",
        bank_branch="Hitec City",
        upi_id="sigma@demo",
    )
    db_session.get(Property, uuid.UUID(hub["cabin"]["property_id"])).company_profile_id = owner.id
    db_session.commit()
    _, client = customer(db_session, signing_key, "payer@example.com")
    booking = _book(client, hub["seat1"]["id"], 9)

    got = client.get(f"{CUSTOMER}/bookings/{booking['id']}/payment-details")
    assert got.status_code == 200, got.text
    assert got.json() == {
        "payee": "Sigma Ventures Pvt Ltd",
        "bank_name": "Demo Bank",
        "bank_account_name": "Sigma Ventures Pvt Ltd",  # the legal name when none is recorded
        "bank_account_number": "000111222333",
        "bank_ifsc": "DEMO0001234",
        "bank_branch": "Hitec City",
        "upi_id": "sigma@demo",
        "reference": booking["reference"],
    }

    # Someone else's booking is not found.
    _, other = customer(db_session, signing_key, "other@example.com")
    assert other.get(f"{CUSTOMER}/bookings/{booking['id']}/payment-details").status_code == 404

    # The space's own billing company comes first, as on its invoices.
    upi_only = _profile(db_session, "Shiva Demo", upi_id="shiva@demo")
    db_session.get(Space, uuid.UUID(hub["seat1"]["id"])).default_issuer_id = upi_only.id
    db_session.commit()
    got = client.get(f"{CUSTOMER}/bookings/{booking['id']}/payment-details").json()
    assert (got["payee"], got["upi_id"], got["bank_account_number"]) == (
        "Shiva Demo",
        "shiva@demo",
        None,
    )

    # Nothing to show once the booking is cancelled.
    db_session.get(Booking, uuid.UUID(booking["id"])).status = "CANCELLED"
    db_session.commit()
    assert client.get(f"{CUSTOMER}/bookings/{booking['id']}/payment-details").json() is None


def test_no_details_when_the_billing_company_has_none_recorded(
    verifier: None, signing_key, hub: dict, db_session: Session
) -> None:
    empty = _profile(db_session, "No Bank Yet")
    db_session.get(Property, uuid.UUID(hub["cabin"]["property_id"])).company_profile_id = empty.id
    db_session.commit()
    _, client = customer(db_session, signing_key, "nobank@example.com")
    booking = _book(client, hub["seat1"]["id"], 10)
    got = client.get(f"{CUSTOMER}/bookings/{booking['id']}/payment-details")
    assert got.status_code == 200 and got.json() is None
