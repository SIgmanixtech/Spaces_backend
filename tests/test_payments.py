# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Payments (readiness phase 7, migration 0034): allocation to invoices, verification,
rejection, reversal, proof and duplicates. Only verified money counts; nothing is overpaid.
All names and references are invented. Needs the migrated test database."""

import io
import threading
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.db.session import get_session_factory
from app.models import Tenant
from app.models.invoice import PaymentAllocation
from app.models.user import AppUser
from app.services.occupancy import business_today
from app.services.payments import PaymentService
from app.storage import LocalStorage
from tests.sellers import seller_signed, storage  # noqa: F401  (fixtures; both storage overrides)
from tests.test_billing import ADMIN, account_with_contract, draft
from tests.test_client_access import agreement, contract_for
from tests.test_client_api import hub, priya  # noqa: F401
from tests.test_resources import V1

CLIENT = f"{V1}/client"
D = Decimal
TODAY = business_today().isoformat()


@pytest.fixture(autouse=True)
def _signed(seller_signed: dict) -> None:
    """Every invoice here is issued, and none is issued without the seller's signature."""


PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def issued(api: TestClient, account: str, amount: str = "12000", **over: object) -> dict:
    made = draft(api, account, **over)
    lines = [{"category": "SPACE_FEE", "description": "Test charge", "amount": amount}]
    assert api.put(f"{ADMIN}/invoices/{made['id']}/lines", json={"lines": lines}).status_code == 200
    response = api.post(f"{ADMIN}/invoices/{made['id']}/issue")
    assert response.status_code == 200, response.text
    return response.json()


def record(api: TestClient, account: str, amount: str, code: int = 201, **body: object) -> dict:
    payload = {"amount": amount, "paid_on": TODAY, "method": "BANK_TRANSFER", **body}
    response = api.post(f"{ADMIN}/accounts/{account}/payments", json=payload)
    assert response.status_code == code, response.text
    return response.json()


def act(api: TestClient, path: str, code: int = 200, **body: object) -> dict:
    response = api.post(f"{ADMIN}/{path}", json=body or None)
    assert response.status_code == code, response.text
    return response.json()


def invoice(api: TestClient, made: dict) -> dict:
    return api.get(f"{ADMIN}/invoices/{made['id']}").json()


def state(api: TestClient, made: dict) -> tuple[str | None, D, D, D]:
    now = invoice(api, made)
    return (
        now["payment_state"],
        D(now["paid"]),
        D(now["awaiting_verification"]),
        D(now["outstanding"]),
    )


def to(invoice_: dict, amount: str) -> dict:
    return {"invoice_id": invoice_["id"], "amount": amount}


# --- allocation -------------------------------------------------------------------------------


def test_part_full_and_several_payments_count_only_once_verified(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, _ = account_with_contract(api, hub)
    bill = issued(api, account)
    first = record(api, account, "5000", allocations=[to(bill, "5000")], external_reference="T1")
    assert (first["status"], first["invoice_reference"]) == ("RECORDED", bill["reference"])
    assert state(api, bill) == ("UNPAID", 0, 5000, 12000)  # recorded is not received
    act(api, f"payments/{first['id']}/verify")
    assert state(api, bill) == ("PARTLY_PAID", 5000, 0, 7000)
    second = record(api, account, "7000", allocations=[to(bill, "7000")], external_reference="T2")
    assert state(api, bill) == ("PARTLY_PAID", 5000, 7000, 7000)
    # Nothing more fits: even 0.01 would overpay it, counting what waits for verification.
    over = record(api, account, "0.01", 409, allocations=[to(bill, "0.01")])
    assert "more than is left to pay" in over["detail"]
    act(api, f"payments/{second['id']}/verify")
    assert state(api, bill) == ("PAID", 12000, 0, 0)
    payments = api.get(f"{ADMIN}/payments", params={"invoice_id": bill["id"]}).json()["items"]
    assert {p["reference"] for p in payments} == {first["reference"], second["reference"]}
    assert all(p["verified_by_name"] and p["recorded_by_name"] for p in payments)


def test_one_payment_pays_several_invoices_and_the_rest_waits(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, _ = account_with_contract(api, hub)
    rent, upkeep = issued(api, account, "12000"), issued(api, account, "1500")
    money = record(api, account, "20000", allocations=[to(rent, "12000"), to(upkeep, "1500")])
    assert (money["invoice_id"], money["invoice_reference"]) == (None, "")
    assert (D(money["allocated"]), D(money["unallocated"])) == (13500, 6500)
    act(api, f"payments/{money['id']}/verify")
    assert state(api, rent)[0] == state(api, upkeep)[0] == "PAID"
    # The rest is shown apart and never taken off what is owed.
    [balance] = api.get(f"{ADMIN}/billing/balances", params={"account_id": account}).json()
    assert (D(balance["outstanding"]), D(balance["unallocated_received"])) == (0, 6500)
    waiting = api.get(f"{ADMIN}/payments", params={"unallocated": True}).json()["items"]
    assert [p["id"] for p in waiting] == [money["id"]]
    later = issued(api, account, "8000")
    refused = act(api, f"payments/{money['id']}/allocations", 409, **to(later, "6500.01"))
    assert "left of payment" in refused["detail"]
    act(api, f"payments/{money['id']}/allocations", 201, **to(later, "6500"))
    assert state(api, later) == ("PARTLY_PAID", 6500, 0, 1500)
    assert api.get(f"{ADMIN}/payments", params={"unallocated": True}).json()["items"] == []
    # The same invoice twice, or allocations above the payment, are refused.
    record(api, account, "100", 400, allocations=[to(later, "50"), to(later, "50")])
    record(api, account, "100", 400, allocations=[to(later, "60"), to(rent, "50")])
    again = act(api, f"payments/{money['id']}/allocations", 409, **to(rent, "1"))
    assert "more than is left" in again["detail"]


def test_money_received_before_any_invoice_is_kept_apart(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, _ = account_with_contract(api, hub)
    early = record(api, account, "3000", external_reference="ADV1")
    assert (D(early["allocated"]), D(early["unallocated"])) == (0, 3000)
    [balance] = api.get(f"{ADMIN}/billing/balances", params={"account_id": account}).json()
    assert (D(balance["unallocated_pending"]), D(balance["unallocated_received"])) == (3000, 0)
    assert D(balance["outstanding"]) == 0  # nothing invoiced; never below zero


def test_only_issued_invoices_of_the_same_account_and_currency(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, _ = account_with_contract(api, hub)
    other, _ = account_with_contract(
        api, {**hub, "cabin": hub["seat1"]}, name="Other Ltd", email="o@other.example"
    )
    theirs = issued(api, other)
    draft_ = draft(api, account)
    usd = issued(api, account, currency="USD")
    cancelled = issued(api, account)
    act(api, f"invoices/{cancelled['id']}/cancel", reason="Test")
    assert (
        "this tenant account"
        in record(api, account, "10", 400, allocations=[to(theirs, "10")])["detail"]
    )
    for wrong in (draft_, cancelled):
        assert (
            "only an issued"
            in record(api, account, "10", 409, allocations=[to(wrong, "10")])["detail"]
        )
    assert "USD" in record(api, account, "10", 400, allocations=[to(usd, "10")])["detail"]
    record(api, account, "0", 422)
    future = (business_today().replace(year=business_today().year + 1)).isoformat()
    assert "future" in record(api, account, "10", 400, paid_on=future)["detail"]


# --- verification, rejection, reversal --------------------------------------------------------


def test_reject_reverse_and_remove_keep_their_history(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, _ = account_with_contract(api, hub)
    bill = issued(api, account)
    wrong = record(api, account, "12000", allocations=[to(bill, "12000")], external_reference="R1")
    act(api, f"payments/{wrong['id']}/reject", 422)
    rejected = act(api, f"payments/{wrong['id']}/reject", reason="Not in the bank statement")
    assert (rejected["status"], rejected["rejected_by_name"]) == ("REJECTED", "admin@example.com")
    assert state(api, bill) == ("UNPAID", 0, 0, 12000)  # rejected counts for nothing
    for step in ("verify", "reverse"):
        act(api, f"payments/{wrong['id']}/{step}", 409, reason="x")
    # Its allocation stays as history and cannot be removed; the reference can be used again.
    allocation = rejected["allocations"][0]["id"]
    act(api, f"payment-allocations/{allocation}/remove", 409, reason="x")

    paid = record(api, account, "12000", allocations=[to(bill, "12000")], external_reference="R1")
    act(api, f"payments/{paid['id']}/reverse", 409, reason="Bounced")  # not verified yet
    act(api, f"payments/{paid['id']}/verify")
    act(api, f"payments/{paid['id']}/verify", 409)
    assert state(api, bill)[0] == "PAID"
    reversed_ = act(api, f"payments/{paid['id']}/reverse", reason="Cheque bounced")
    assert (reversed_["status"], reversed_["reverse_reason"]) == ("REVERSED", "Cheque bounced")
    assert reversed_["reversed_by_name"] and reversed_["verified_at"]
    assert state(api, bill) == ("UNPAID", 0, 0, 12000)  # owed again
    assert D(reversed_["unallocated"]) == 0

    # A recorded allocation can be removed, with a reason, and is kept.
    moved = record(api, account, "4000", allocations=[to(bill, "4000")], external_reference="R2")
    act(api, f"invoices/{bill['id']}/cancel", 409, reason="Wrong")  # still paid by it
    path = f"payment-allocations/{moved['allocations'][0]['id']}/remove"
    act(api, path, 422)
    kept = act(api, path, reason="Wrong invoice")
    assert kept["allocations"][0]["remove_reason"] == "Wrong invoice"
    assert (D(kept["allocated"]), D(kept["unallocated"])) == (0, 4000)
    act(api, path, 409, reason="Again")
    assert state(api, bill) == ("UNPAID", 0, 0, 12000)
    # Reversed and rejected payments do not keep an invoice from being cancelled.
    act(api, f"invoices/{bill['id']}/cancel", reason="Wrong")
    history = api.get(
        f"{ADMIN}/activity", params={"entity_type": "payments", "entity_id": paid["id"]}
    ).json()["items"]
    assert [h["action"] for h in history] == ["reversed", "verified", "recorded"]


def test_a_reference_is_used_once_per_account(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, _ = account_with_contract(api, hub)
    other, _ = account_with_contract(
        api, {**hub, "cabin": hub["seat1"]}, name="Other Ltd", email="o@other.example"
    )
    one, two = issued(api, account), issued(api, account)
    record(api, account, "10", allocations=[to(one, "10")], external_reference="UTR77")
    clash = record(api, account, "10", 409, allocations=[to(two, "10")], external_reference="UTR77")
    assert "already has this bank_transfer reference" in clash["detail"]
    record(api, account, "10", method="UPI", external_reference="UTR77")  # another method
    record(api, other, "10", external_reference="UTR77")  # another tenant


def test_two_admins_cannot_allocate_the_same_money(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    account, _ = account_with_contract(api, hub)
    bill = issued(api, account)
    payments = [record(api, account, "12000")["id"] for _ in range(4)]
    admin = db_session.scalar(select(AppUser).where(AppUser.role == "ADMIN"))
    ready, done, refused, failed = threading.Barrier(4), [], [], []

    def allocate(payment_id: str) -> None:
        with get_session_factory()() as session:
            actor = session.get(AppUser, admin.id)
            ready.wait()
            try:
                PaymentService(session, actor).allocate(
                    uuid.UUID(payment_id), uuid.UUID(bill["id"]), D("12000")
                )
                done.append(payment_id)
            except ConflictError:
                refused.append(payment_id)
            except Exception as exc:  # anything else is a failure of this test
                failed.append(repr(exc))

    threads = [threading.Thread(target=allocate, args=(p,)) for p in payments]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert failed == []
    assert (len(done), len(refused)) == (1, 3)
    db_session.expire_all()
    live = db_session.scalars(
        select(PaymentAllocation).where(PaymentAllocation.removed_at.is_(None))
    ).all()
    assert [str(a.payment_id) for a in live] == done
    assert state(api, bill) == ("UNPAID", 0, 12000, 12000)


# --- proof ------------------------------------------------------------------------------------


def test_proof_is_private_and_fixed_once_verified(
    api: TestClient, hub: dict, storage: LocalStorage, priya: TestClient
) -> None:
    account, _ = account_with_contract(api, hub)
    made = record(api, account, "10")
    path = f"{ADMIN}/payments/{made['id']}/proof"
    assert api.get(path).status_code == 404
    for name, data in (("x.txt", b"hello"), ("x.pdf", b"%PDF-1.4 cut short"), ("e.pdf", b"")):
        assert api.put(path, files={"file": (name, data)}).status_code == 400, name
    big = PDF + b"0" * (10 * 1024 * 1024)
    assert api.put(path, files={"file": ("big.pdf", big)}).status_code == 400
    shown = api.put(path, files={"file": ("slip.pdf", PDF)})
    assert shown.status_code == 200, shown.text
    assert (shown.json()["has_proof"], shown.json()["proof_file_name"]) == (True, "slip.pdf")
    out = io.BytesIO()
    Image.new("RGB", (8, 8)).save(out, "PNG")
    assert api.put(path, files={"file": ("slip.png", out.getvalue())}).status_code == 200
    link = api.get(path).json()
    assert link["expires_in"] == 300
    stored = link["url"].split("/files/local/")[1].split("?")[0].replace("%2F", "/")
    assert stored.startswith(f"payments/{made['id']}/") and storage.get(stored)[:4] == b"\x89PNG"
    assert priya.get(path).status_code == 403
    act(api, f"payments/{made['id']}/verify")
    assert api.put(path, files={"file": ("new.pdf", PDF)}).status_code == 409


# --- the customer -----------------------------------------------------------------------------


def test_customers_see_what_pays_their_invoices(
    api: TestClient, hub: dict, storage: LocalStorage, priya: TestClient, db_session: Session
) -> None:
    mine = db_session.scalar(select(Tenant).where(Tenant.email == "priya@example.com"))
    contract = contract_for(api, {"id": str(mine.id)}, hub)
    agreement(api, contract, up_to="done")
    account = api.get(f"{ADMIN}/accounts/by-tenant/{mine.id}").json()["account_id"]
    one, two, three = (issued(api, account, a) for a in ("100", "200", "300"))
    both = record(api, account, "500", allocations=[to(one, "100"), to(two, "200")])
    act(api, f"payments/{both['id']}/verify")
    bounced = record(api, account, "50", allocations=[to(three, "50")])
    act(api, f"payments/{bounced['id']}/verify")
    act(api, f"payments/{bounced['id']}/reverse", reason="Returned by the bank")

    payments = {p["reference"]: p for p in priya.get(f"{CLIENT}/payments").json()}
    shown = payments[both["reference"]]
    assert shown["invoice_id"] is None and shown["status"] == "VERIFIED"
    assert sorted((a["invoice_reference"], D(a["amount"])) for a in shown["allocations"]) == sorted(
        [(one["reference"], D(100)), (two["reference"], D(200))]
    )
    assert payments[bounced["reference"]]["status"] == "REVERSED"
    for hidden in ("notes", "reverse_reason", "has_proof", "recorded_by_name", "unallocated"):
        assert hidden not in shown
    detail = priya.get(f"{CLIENT}/invoices/{one['id']}").json()
    assert [p["reference"] for p in detail["payments"]] == [both["reference"]]
    assert (detail["payment_state"], D(detail["paid"])) == ("PAID", 100)


@pytest.mark.parametrize("status", ["RECORDED", "VERIFIED"])
def test_a_payment_with_money_left_can_be_allocated_later(
    api: TestClient, hub: dict, storage: LocalStorage, status: str
) -> None:
    account, _ = account_with_contract(api, hub)
    made = record(api, account, "300")
    if status == "VERIFIED":
        act(api, f"payments/{made['id']}/verify")
    bill = issued(api, account, "300")
    done = act(api, f"payments/{made['id']}/allocations", 201, **to(bill, "300"))
    assert (D(done["allocated"]), done["invoice_id"]) == (300, bill["id"])
    expected = "PAID" if status == "VERIFIED" else "UNPAID"
    assert state(api, bill)[0] == expected
