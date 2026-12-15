# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Individual Coworking License Agreement V2 (15 Dec 2026): v1's wording, no company field
required of a person, and a schedule with one row per space, each with its own dates and
fees. The "all of the member's spaces" version lists two cabins held on two separate
contracts without merging them. Every name and amount here is invented."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.storage import LocalStorage
from tests.test_agreements import storage  # noqa: F401
from tests.test_client_api import hub  # noqa: F401
from tests.test_coworking_agreement import (
    TERMS,
    document_bytes,
    onboard,
    setup_coworking,
    text_of,
)
from tests.test_resources import V1

V2 = Path(__file__).parent / "fixtures" / "individual_coworking_v2_all_spaces.docx"


def test_v2_prints_each_space_with_its_own_dates_and_fees_for_a_person(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    desks = setup_coworking(api, hub)
    first = onboard(api, hub, desks[:1], **TERMS)
    tenant, contract = first["tenant"], first["contract"]
    second = api.post(
        f"{V1}/contracts",
        json={
            "tenant_id": tenant["id"],
            "property_id": hub["property"]["id"],
            "space_id": desks[1]["id"],
            "start_date": "2030-02-01",
            "monthly_rent": "4200",
        },
    )
    assert second.status_code == 201, second.text
    typed = api.patch(
        f"{V1}/contracts/{second.json()['id']}", json={"contract_type": "COWORKING_LICENCE"}
    )
    assert typed.status_code == 200, typed.text
    made = api.post(
        f"{V1}/contract-templates",
        data={
            "contract_type": "COWORKING_LICENCE",
            "name": "Individual Coworking License Agreement V2",
        },
        files={"file": ("v2.docx", V2.read_bytes(), "application/octet-stream")},
    )
    assert made.status_code == 201, made.text
    assert any(p.startswith("space.") for p in made.json()["placeholders"])
    assert api.post(f"{V1}/contract-templates/{made.json()['id']}/approve").status_code == 200

    url = f"{V1}/contracts/{contract['id']}/agreement"
    details = api.put(f"{url}/details", json={"values": {"entity_type": "INDIVIDUAL"}})
    assert details.status_code == 200, details.text
    missing = api.get(url).json()["missing"]
    assert not any("CIN" in m or "GSTIN" in m for m in missing), missing
    generated = api.post(f"{url}/documents")
    assert generated.status_code == 201, generated.text
    text = text_of(document_bytes(api, storage, generated.json()["id"]))
    assert "SCHEDULE OF LICENSED SPACES" in text
    for name, start, rent in (("WS-1", "01 Jan 2030", "5,000"), ("WS-2", "01 Feb 2030", "4,200")):
        assert name in text and start in text and rent in text, (name, start, rent)
    assert "{{" not in text and "{%" not in text
    # The signed Aakash wording (15 Dec 2026), not v1's.
    for clause in (
        "from Monday to Friday",
        "Conference Room: The conference room is equipped with a projector",
        "only on a pre-booking basis, for only 15 hours per month",
        "There is a 2 (Two) months security deposit",
        "based on the invoice",
    ):
        assert clause in text, clause
    assert "Monday to Saturday" not in text
    # The two contracts stay separate, with their own dates.
    second_now = api.get(f"{V1}/contracts/{second.json()['id']}").json()
    assert (second_now["start_date"], second_now["group_id"]) == ("2030-02-01", None)
