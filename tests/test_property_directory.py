# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Property-first My Accounts views of 24 Dec 2026: properties with their companies and
contracts, each property's tenants, billing entities linked to properties, payments per
property and payer, a shared signature image, and contracts by commencement date. All names
and references are invented."""

from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.storage import LocalStorage
from tests.sellers import signed_seller, storage  # noqa: F401  (fixtures)
from tests.test_billing import ADMIN, account_with_contract
from tests.test_client_access import contract_for, new_tenant
from tests.test_client_api import MONDAY, hub  # noqa: F401
from tests.test_contract_signing import profile_for
from tests.test_payments import act, issued, record, to
from tests.test_team_and_finance import add_member, as_user, gateway  # noqa: F401

D = Decimal
DIR = f"{ADMIN}/property-directory"


@pytest.fixture
def seller(api: TestClient, hub: dict, storage: LocalStorage) -> dict:
    """Invoices here are issued, which needs a signed, verified seller."""
    return signed_seller(api, hub["property"]["id"])


def test_a_property_lists_every_tenant_whatever_its_agreement(
    api: TestClient, hub: dict, seller: dict
) -> None:
    _, signed = account_with_contract(api, hub)  # Cabin 1, agreement signed
    waiting = new_tenant(api, name="Bluebird LLP", email="hi@bluebird.example")
    unsigned = contract_for(api, waiting, {**hub, "cabin": hub["seat2"]})  # no agreement yet

    props = {p["name"]: p for p in api.get(f"{DIR}/properties").json()}
    hub_row = props["Sigma Hub"]
    assert (hub_row["companies"], hub_row["contracts"], hub_row["active_contracts"]) == (2, 2, 2)

    rows = api.get(f"{DIR}/properties/{hub['property']['id']}/tenants").json()
    by_name = {r["name"]: r for r in rows}
    assert set(by_name) == {"Acme Pvt Ltd", "Bluebird LLP"}
    acme, bluebird = by_name["Acme Pvt Ltd"], by_name["Bluebird LLP"]
    assert acme["agreement_status"] == "SIGNED" and acme["account_id"]
    assert acme["spaces"] == ["Cabin 1"] and acme["contracts"] == 1
    # Not hidden for a missing agreement: listed with what it actually has.
    assert bluebird["agreement_status"] is None and bluebird["account_id"] is None
    assert bluebird["spaces"] == ["Seat 2"]
    assert bluebird["occupancy"] == acme["occupancy"] == "UPCOMING"  # both start in 60 days
    assert unsigned["reference"] != signed["reference"]

    found = api.get(
        f"{DIR}/properties/{hub['property']['id']}/tenants", params={"search": "bluebird"}
    ).json()
    assert [r["name"] for r in found] == ["Bluebird LLP"]
    none = api.get(
        f"{DIR}/properties/{hub['property']['id']}/tenants", params={"occupancy": "ENDED"}
    ).json()
    assert none == []
    missing = "00000000-0000-0000-0000-000000000001"
    assert api.get(f"{DIR}/properties/{missing}/tenants").status_code == 404

    # Contracts by commencement date.
    start = (MONDAY + timedelta(days=60)).date()
    on = api.get(
        f"{ADMIN}/contracts",
        params={"property_id": hub["property"]["id"], "start_from": str(start)},
    ).json()
    assert on["total"] == 2
    later = api.get(
        f"{ADMIN}/contracts", params={"start_from": str(start + timedelta(days=1))}
    ).json()
    assert later["total"] == 0
    backwards = api.get(
        f"{ADMIN}/contracts",
        params={"start_from": str(start), "start_to": str(start - timedelta(days=1))},
    )
    assert backwards.status_code == 400


def test_billing_entities_linked_to_properties(api: TestClient, hub: dict, seller: dict) -> None:
    other = profile_for(
        api, hub["property"]["id"], legal_name="Second Issuer LLP", gstin=None, pan=None, cin=None
    )
    # profile_for made Second Issuer the property's own company; give it back to the seller.
    owner = api.put(
        f"{ADMIN}/company-profiles/{seller['id']}/properties",
        json={"property_ids": [hub["property"]["id"]]},
    )
    assert owner.status_code == 200, owner.text
    allowed = api.put(
        f"{ADMIN}/properties/{hub['property']['id']}/issuers",
        json={"company_profile_ids": [other["id"]]},
    )
    assert allowed.status_code == 200, allowed.text
    default = api.put(
        f"{ADMIN}/spaces/{hub['seat1']['id']}/issuer", json={"company_profile_id": other["id"]}
    )
    assert default.status_code == 200, default.text

    links = {
        r["legal_name"]: r
        for r in api.get(f"{DIR}/entity-links").json()
        if r["property_id"] == hub["property"]["id"]
    }
    mine, theirs = links[seller["legal_name"]], links["Second Issuer LLP"]
    assert (mine["owner"], mine["issuer"], mine["default_spaces"]) == (True, True, 0)
    assert (theirs["owner"], theirs["issuer"], theirs["default_spaces"]) == (False, True, 1)
    assert theirs["property_code"] == hub["property"]["code"]


def test_one_signature_image_for_another_entity(
    api: TestClient, hub: dict, seller: dict, storage: LocalStorage
) -> None:
    other = profile_for(
        api,
        hub["property"]["id"],
        legal_name="Petal Projects Pvt Ltd",
        gstin=None,
        pan=None,
        cin=None,
        signatory_name="Asha Rao",
        signatory_designation="Director",
    )
    assert other["has_signature"] is False
    files_before = len(list(storage.root.rglob("*")))
    shared = api.put(f"{ADMIN}/company-profiles/{other['id']}/signature/from/{seller['id']}")
    assert shared.status_code == 200, shared.text
    body = shared.json()
    assert body["has_signature"] is True
    # Only the image: each keeps its own signatory.
    assert (body["signatory_name"], body["signatory_designation"]) == ("Asha Rao", "Director")
    source = api.get(f"{ADMIN}/company-profiles/{seller['id']}").json()
    assert source["has_signature"] is True
    assert source["signatory_name"] != "Asha Rao"
    # The same stored image, not a copy.
    assert len(list(storage.root.rglob("*"))) == files_before
    assert api.get(f"{ADMIN}/company-profiles/{other['id']}/signature").status_code == 200
    # Removing it from one leaves the other's.
    api.delete(f"{ADMIN}/company-profiles/{other['id']}/signature")
    assert api.get(f"{ADMIN}/company-profiles/{seller['id']}/signature").status_code == 200

    blank = profile_for(
        api, hub["property"]["id"], legal_name="Blank LLP", gstin=None, pan=None, cin=None
    )
    refused = api.put(f"{ADMIN}/company-profiles/{seller['id']}/signature/from/{blank['id']}")
    assert refused.status_code == 400
    itself = api.put(f"{ADMIN}/company-profiles/{seller['id']}/signature/from/{seller['id']}")
    assert itself.status_code == 400


def test_payments_by_property_and_payer_leave_none_out(
    api: TestClient, hub: dict, seller: dict, gateway, signing_key
) -> None:
    account, contract = account_with_contract(api, hub)
    bill = issued(api, account, "10000", contract_id=contract["id"])
    paid = record(api, account, "6000", allocations=[to(bill, "6000")])
    act(api, f"payments/{paid['id']}/verify")
    advance = record(api, account, "2500", purpose="ADVANCE")  # no contract, no invoice
    act(api, f"payments/{advance['id']}/verify")
    record(api, account, "1000", allocations=[to(bill, "1000")])  # recorded, not verified
    held = record(api, account, "30000", purpose="SECURITY_DEPOSIT", contract_id=contract["id"])
    act(api, f"payments/{held['id']}/verify")

    places = {p["name"]: p for p in api.get(f"{DIR}/payment-places").json()}
    hub_place = places["Sigma Hub"]
    assert (hub_place["payments"], D(hub_place["received"])) == (3, 36000)
    loose = places["Not linked to a property"]
    assert (loose["property_id"], loose["payments"], D(loose["received"])) == (None, 1, 2500)

    payer = api.get(f"{DIR}/payment-payers", params={"property_id": hub["property"]["id"]}).json()
    assert len(payer) == 1
    assert (D(payer[0]["received"]), D(payer[0]["awaiting"])) == (36000, 1000)
    # As each payment shows it: the deposit is held, not "not allocated"; the one awaiting
    # verification is fully allocated.
    assert D(payer[0]["unallocated"]) == 0
    unplaced = api.get(f"{DIR}/payment-payers").json()
    assert D(unplaced[0]["unallocated"]) == 2500

    tenant = payer[0]["tenant_id"]
    at_hub = api.get(
        f"{DIR}/payments", params={"tenant_id": tenant, "property_id": hub["property"]["id"]}
    ).json()
    assert at_hub["total"] == 3  # verified, awaiting verification, and the deposit
    elsewhere = api.get(f"{DIR}/payments", params={"tenant_id": tenant, "unplaced": True}).json()
    assert [p["id"] for p in elsewhere["items"]] == [advance["id"]]

    # Payments stay behind their permission; the directory behind viewing My Accounts.
    member = add_member(api, "VIEW_ACCOUNTS")
    with as_user(signing_key, member["id"]) as asha:
        assert asha.get(f"{DIR}/properties").status_code == 200
        assert asha.get(f"{DIR}/payment-places").status_code == 403
        assert asha.get(f"{DIR}/payments").status_code == 403
