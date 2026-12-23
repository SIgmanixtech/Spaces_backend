# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Account team permissions, advance and security-deposit payments, and My Accounts' balance
figures (22 Dec 2026, migration 0043). All names and references are invented. Needs the
migrated test database."""

import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.main import app
from app.models.enums import UserRole
from app.models.user import AppUser
from app.services.auth import get_auth_gateway
from app.services.occupancy import business_today
from app.storage import LocalStorage
from tests.conftest import make_token
from tests.sellers import seller_signed, storage  # noqa: F401  (fixtures)
from tests.test_billing import ADMIN, account_with_contract
from tests.test_client_api import hub, priya  # noqa: F401
from tests.test_payments import act, issued, record, to

D = Decimal
TODAY = business_today()


@pytest.fixture(autouse=True)
def _signed(seller_signed: dict) -> None:
    """Invoices here are issued, which needs the seller's signature."""


class FakeGateway:
    def __init__(self) -> None:
        self.created: list[tuple[str, str]] = []

    def create_user(self, email: str, password: str, full_name: str) -> str:
        self.created.append((email, password))
        return str(uuid.uuid4())


@pytest.fixture
def gateway() -> Iterator[FakeGateway]:
    fake = FakeGateway()
    app.dependency_overrides[get_auth_gateway] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_auth_gateway, None)


def as_user(signing_key, user_id: str) -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer {make_token(signing_key, user_id)}"})


def add_member(api: TestClient, *permissions: str, email: str = "asha@accounts.example") -> dict:
    response = api.post(
        f"{ADMIN}/team",
        json={
            "email": email,
            "full_name": "Asha Accounts",
            "password": "Temporary-123",
            "permissions": list(permissions),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


# --- team permissions -------------------------------------------------------------------------


def test_a_team_member_gets_only_what_was_granted_and_the_api_enforces_it(
    api: TestClient, gateway: FakeGateway, signing_key, hub: dict, storage: LocalStorage
) -> None:
    member = add_member(api, "VIEW_ACCOUNTS")
    assert gateway.created == [("asha@accounts.example", "Temporary-123")]
    assert (member["role"], member["permissions"]) == ("STAFF", ["VIEW_ACCOUNTS"])
    account, _ = account_with_contract(api, hub)
    profile = api.get(f"{ADMIN}/company-profiles").json()[0]
    api.patch(
        f"{ADMIN}/company-profiles/{profile['id']}",
        json={"bank_account_number": "123456789012", "bank_ifsc": "HDFC0001234"},
    )
    with as_user(signing_key, member["id"]) as asha:
        me = asha.get(f"{ADMIN}/auth/me").json()
        assert (me["role"], me["permissions"]) == ("STAFF", ["VIEW_ACCOUNTS"])
        # My Accounts can be read...
        assert asha.get(f"{ADMIN}/accounts").status_code == 200
        assert asha.get(f"{ADMIN}/finance/summary").status_code == 200
        seen = asha.get(f"{ADMIN}/company-profiles/{profile['id']}").json()
        # ...but bank details are masked without VIEW_BANK_DETAILS.
        assert seen["bank_details_hidden"] is True
        assert seen["bank_account_number"].endswith("9012")
        assert "12345678" not in seen["bank_account_number"]
        # Nothing else: no invoices drafted, no payments seen, no team, no CRM or properties.
        assert (
            asha.post(
                f"{ADMIN}/invoices", json={"account_id": account, "invoice_date": TODAY.isoformat()}
            ).status_code
            == 403
        )
        assert asha.get(f"{ADMIN}/payments").status_code == 403
        assert asha.get(f"{ADMIN}/team").status_code == 403
        assert asha.get(f"{ADMIN}/crm/leads").status_code == 403
        assert asha.post(f"{ADMIN}/properties", json={}).status_code == 403
        assert (
            asha.patch(
                f"{ADMIN}/company-profiles/{profile['id']}", json={"registered_address": "x"}
            ).status_code
            == 403
        )

    # Granted more: bank details show in full; company details can be edited, not the bank.
    changed = api.put(
        f"{ADMIN}/team/{member['id']}/permissions",
        json={"permissions": ["VIEW_ACCOUNTS", "VIEW_BANK_DETAILS", "EDIT_COMPANY_DETAILS"]},
    )
    assert changed.status_code == 200
    with as_user(signing_key, member["id"]) as asha:
        seen = asha.get(f"{ADMIN}/company-profiles/{profile['id']}").json()
        assert (seen["bank_account_number"], seen["bank_details_hidden"]) == (
            "123456789012",
            False,
        )
        address = asha.patch(
            f"{ADMIN}/company-profiles/{profile['id']}",
            json={"registered_address": "2 New Street, Hyderabad"},
        )
        assert address.status_code == 200, address.text
        bank = asha.patch(
            f"{ADMIN}/company-profiles/{profile['id']}", json={"bank_ifsc": "ICIC0000001"}
        )
        assert bank.status_code == 403 and "bank details" in bank.json()["detail"]
    # A masked number sent back is refused, so it never replaces the real one.
    masked = api.patch(
        f"{ADMIN}/company-profiles/{profile['id']}", json={"bank_account_number": "••••9012"}
    )
    assert masked.status_code in (400, 422)
    assert api.get(f"{ADMIN}/company-profiles/{profile['id']}").json()["bank_account_number"] == (
        "123456789012"
    )

    # Revoked, then switched off: refused at once.
    api.put(f"{ADMIN}/team/{member['id']}/permissions", json={"permissions": []})
    with as_user(signing_key, member["id"]) as asha:
        assert asha.get(f"{ADMIN}/accounts").status_code == 403
    api.put(f"{ADMIN}/team/{member['id']}/active", json={"active": False})
    with as_user(signing_key, member["id"]) as asha:
        assert asha.get(f"{ADMIN}/auth/me").status_code == 403
    team = api.get(f"{ADMIN}/team").json()
    assert {m["role"] for m in team} == {"ADMIN", "STAFF"}
    activity = api.get(f"{ADMIN}/activity", params={"entity_type": "app_users"})
    assert activity.status_code == 200
    messages = " ".join(i["message"] for i in activity.json()["items"])
    assert "granted Edit account details, View bank details" in messages
    assert "can no longer sign in" in messages


def test_administrators_and_customers_are_not_changed_from_the_team_page(
    api: TestClient, gateway: FakeGateway, admin_user: AppUser, db_session: Session
) -> None:
    admin = api.put(f"{ADMIN}/team/{admin_user.id}/permissions", json={"permissions": []})
    assert admin.status_code == 400
    assert api.get(f"{ADMIN}/auth/me").json()["permissions"][0] == "VIEW_ACCOUNTS"
    db_session.add(AppUser(id=uuid.uuid4(), email="buyer@example.com", role=UserRole.CUSTOMER))
    db_session.commit()
    refused = api.post(
        f"{ADMIN}/team",
        json={
            "email": "Buyer@example.com",
            "full_name": "Buyer",
            "password": "Temporary-123",
            "permissions": ["VIEW_ACCOUNTS"],
        },
    )
    assert refused.status_code == 409 and "customer" in refused.json()["detail"]
    assert gateway.created == []
    # Unknown permissions are refused by validation.
    bad = api.post(
        f"{ADMIN}/team",
        json={
            "email": "x@y.example",
            "full_name": "X",
            "password": "Temporary-123",
            "permissions": ["ALL"],
        },
    )
    assert bad.status_code == 422


# --- advances, deposits and the balance summary -------------------------------------------------


def test_deposits_are_held_apart_and_never_pay_an_invoice(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, contract = account_with_contract(api, hub)
    bill = issued(api, account, "10000")
    # A deposit needs its contract, and cannot be allocated to an invoice.
    no_contract = record(api, account, "50000", 400, purpose="SECURITY_DEPOSIT")
    assert "contract" in no_contract["detail"]
    record(
        api,
        account,
        "50000",
        400,
        purpose="SECURITY_DEPOSIT",
        contract_id=contract["id"],
        allocations=[to(bill, "10000")],
    )
    deposit = record(
        api,
        account,
        "50000",
        purpose="SECURITY_DEPOSIT",
        contract_id=contract["id"],
        external_reference="DEP-1",
    )
    assert deposit["purpose"] == "SECURITY_DEPOSIT" and D(deposit["unallocated"]) == 0
    act(api, f"payments/{deposit['id']}/verify")
    refused = act(api, f"payments/{deposit['id']}/allocations", 409, **to(bill, "10000"))
    assert "security deposit" in refused["detail"]
    # Not counted as money received for invoices.
    [balance] = api.get(f"{ADMIN}/billing/balances", params={"account_id": account}).json()
    assert (D(balance["outstanding"]), D(balance["unallocated_received"])) == (10000, 0)
    assert api.get(f"{ADMIN}/payments", params={"unallocated": True}).json()["items"] == []

    # Refunded and retained, with reasons; never more than is left.
    path = f"{ADMIN}/finance/deposits/{deposit['id']}/adjustments"
    day = TODAY.isoformat()
    kept = api.post(
        path, json={"kind": "RETAINED", "amount": "8000", "happened_on": day, "reason": "Damage"}
    )
    assert kept.status_code == 201, kept.text
    back = api.post(
        path, json={"kind": "REFUNDED", "amount": "40000", "happened_on": day, "reason": "Exit"}
    ).json()
    assert (D(back["received"]), D(back["utilised"]), D(back["refunded"])) == (50000, 8000, 40000)
    assert (D(back["refundable"]), back["state"]) == (2000, "OPEN")
    too_much = api.post(
        path, json={"kind": "REFUNDED", "amount": "2000.01", "happened_on": day, "reason": "x"}
    )
    assert too_much.status_code == 409
    future = (TODAY + timedelta(days=1)).isoformat()
    assert (
        api.post(
            path, json={"kind": "REFUNDED", "amount": "1", "happened_on": future, "reason": "x"}
        ).status_code
        == 400
    )
    history = api.get(f"{ADMIN}/finance/deposits/{deposit['id']}/history").json()
    assert [(h["kind"], h["reason"]) for h in history] == [
        ("RETAINED", "Damage"),
        ("REFUNDED", "Exit"),
    ]
    # Once part is refunded, the deposit cannot be reversed.
    act(api, f"payments/{deposit['id']}/reverse", 409, reason="bounced")

    listed = api.get(
        f"{ADMIN}/finance/deposits", params={"purpose": "SECURITY_DEPOSIT", "search": "DEP-1"}
    ).json()
    assert [r["reference"] for r in listed["items"]] == [deposit["reference"]]
    assert api.get(f"{ADMIN}/finance/deposits", params={"purpose": "ADVANCE"}).json()["total"] == 0


def test_the_balance_summary_reconciles_with_its_source_records(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, contract = account_with_contract(api, hub)
    first = issued(api, account, "10000")
    second = issued(api, account, "6000")
    total = D(first["total"]) + D(second["total"])
    paid = record(api, account, "4000", allocations=[to(first, "4000")])
    act(api, f"payments/{paid['id']}/verify")
    record(api, account, "1000", allocations=[to(second, "1000")])
    advance = record(api, account, "3000", purpose="ADVANCE")
    act(api, f"payments/{advance['id']}/verify")
    act(api, f"payments/{advance['id']}/allocations", 201, **to(second, "2500"))
    deposit = record(api, account, "24000", purpose="SECURITY_DEPOSIT", contract_id=contract["id"])
    act(api, f"payments/{deposit['id']}/verify")

    tenant_id = api.get(f"{ADMIN}/accounts/{account}").json()["tenant_id"]
    s = api.get(f"{ADMIN}/finance/summary", params={"tenant_id": tenant_id}).json()
    assert D(s["billed"]) == total and s["invoices_counted"] == 2
    # Paid: the verified payment and the advance allocated; the recorded one waits.
    assert D(s["paid"]) == 6500 and D(s["awaiting_verification"]) == 1000
    assert D(s["opening_balance"]) == 0
    assert D(s["closing_balance"]) == D(s["outstanding"]) == total - 6500
    assert (D(s["advance_received"]), D(s["advance_utilised"]), D(s["advance_remaining"])) == (
        3000,
        2500,
        500,
    )
    assert (D(s["deposit_received"]), D(s["deposit_refundable"])) == (24000, 24000)

    # A period starting tomorrow: everything is in the opening balance.
    later = (TODAY + timedelta(days=1)).isoformat()
    s2 = api.get(
        f"{ADMIN}/finance/summary", params={"tenant_id": tenant_id, "date_from": later}
    ).json()
    assert D(s2["opening_balance"]) == total - 6500 and D(s2["billed"]) == D(s2["paid"]) == 0
    assert D(s2["closing_balance"]) == D(s["closing_balance"])
    bad = api.get(
        f"{ADMIN}/finance/summary", params={"date_from": later, "date_to": TODAY.isoformat()}
    )
    assert bad.status_code == 400

    rows = api.get(
        f"{ADMIN}/finance/transactions", params={"tenant_id": tenant_id, "page_size": 50}
    ).json()
    kinds = sorted(r["kind"] for r in rows["items"])
    assert kinds == ["ADVANCE", "INVOICE", "INVOICE", "PAYMENT", "PAYMENT", "SECURITY_DEPOSIT"]
    assert sum(D(r["debit"]) for r in rows["items"]) == total
    csv = api.get(f"{ADMIN}/finance/transactions.csv", params={"tenant_id": tenant_id})
    assert csv.status_code == 200 and csv.text.startswith("Date,Type,Reference")

    # An entity's own page: its invoices, the unpaid ones, and the payments applied to them.
    issuer = first["issuer_id"]
    assert issuer and second["issuer_id"] == issuer
    mine = api.get(f"{ADMIN}/invoices", params={"issuer_profile_id": issuer}).json()
    assert mine["total"] == 2
    unpaid = api.get(f"{ADMIN}/invoices", params={"issuer_profile_id": issuer, "unpaid": True})
    assert unpaid.json()["total"] == 2  # neither is fully paid
    received = api.get(f"{ADMIN}/payments", params={"company_profile_id": issuer}).json()
    assert {p["id"] for p in received["items"]} >= {paid["id"], advance["id"]}
    other = str(uuid.uuid4())
    assert api.get(f"{ADMIN}/invoices", params={"issuer_profile_id": other}).json()["total"] == 0
    assert api.get(f"{ADMIN}/payments", params={"company_profile_id": other}).json()["total"] == 0
