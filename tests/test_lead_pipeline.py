# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""The lead and contract pipelines (owner request of 3 Dec 2026, migration 0035): sales
stages, logged contacts, declined and on-hold leads, and the two boards. Every name here is
invented. Needs the migrated test database."""

import threading
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_session_factory
from app.models.activity import ActivityLog
from app.models.crm import LeadContact
from app.models.user import AppUser
from app.services.lead_pipeline import LeadPipelineService
from app.services.occupancy import business_today
from tests.test_agreements import storage  # noqa: F401
from tests.test_client_access import agreement, contract_for, new_tenant
from tests.test_client_api import hub  # noqa: F401
from tests.test_contract_signing import pending_contract
from tests.test_crm import CRM, lead
from tests.test_proposals import propose
from tests.test_resources import V1

ADMIN = f"{V1}/admin"
TODAY = business_today()


def contact(api: TestClient, lead_id: str, code: int = 201, **body: object) -> dict:
    payload = {"channel": "CALL", "outcome": "REACHED", "summary": "Wants 6 seats", **body}
    response = api.post(f"{CRM}/leads/{lead_id}/contacts", json=payload)
    assert response.status_code == code, response.text
    return response.json()


def act(api: TestClient, lead_id: str, action: str, code: int = 200, **body: object) -> dict:
    response = api.post(f"{CRM}/leads/{lead_id}/{action}", json=body)
    assert response.status_code == code, response.text
    return response.json()


def get(api: TestClient, lead_id: str) -> dict:
    return api.get(f"{CRM}/leads/{lead_id}").json()


def history(db_session: Session, lead_id: str) -> list[str]:
    return list(
        db_session.scalars(
            select(ActivityLog.message)
            .where(ActivityLog.entity_type == "leads", ActivityLog.entity_id == uuid.UUID(lead_id))
            .order_by(ActivityLog.created_at)
        )
    )


def test_contacts_are_logged_with_what_was_said_and_the_next_follow_up(
    api: TestClient, admin_user: AppUser, db_session: Session
) -> None:
    made = lead(api, owner_id=str(admin_user.id))
    # No answer: logged, but the lead was not reached, so it stays New.
    missed = contact(api, made["id"], outcome="NO_ANSWER", summary=None)
    assert missed["summary"] is None and get(api, made["id"])["stage"] == "LEAD_CREATED"
    # Anything else needs what the lead said.
    said = contact(api, made["id"], 400, summary="  ")
    assert "what the lead said" in said["detail"]
    later = datetime.now(UTC) + timedelta(hours=1)
    assert "future" in contact(api, made["id"], 400, contacted_at=later.isoformat())["detail"]
    past = (TODAY - timedelta(days=1)).isoformat()
    assert "past" in contact(api, made["id"], 400, next_follow_up=past)["detail"]

    due = (TODAY + timedelta(days=2)).isoformat()
    reached = contact(
        api, made["id"], channel="WHATSAPP", outcome="CALL_BACK", summary="Call after 5 pm",
        next_follow_up=due,
    )  # fmt: skip
    assert (reached["channel"], reached["outcome"], reached["follow_up_due"]) == (
        "WHATSAPP",
        "CALL_BACK",
        due,
    )
    assert reached["author_email"] == admin_user.email
    now = get(api, made["id"])
    assert now["stage"] == "CONTACTED"  # the first contact that reached the lead
    assert (now["last_contact_outcome"], now["next_follow_up"]) == ("CALL_BACK", due)
    [task] = api.get(f"{CRM}/leads/{made['id']}/tasks").json()["items"]
    assert (task["due_date"], task["owner_id"], task["details"]) == (
        due,
        str(admin_user.id),
        "Call after 5 pm",
    )
    listed = api.get(f"{CRM}/leads/{made['id']}/contacts").json()
    assert [c["id"] for c in listed] == [reached["id"], missed["id"]]  # newest first
    # Kept as logged: there is no way to edit or delete one.
    path = f"{CRM}/leads/{made['id']}/contacts/{reached['id']}"
    assert api.patch(path, json={"summary": "x"}).status_code in (404, 405)
    assert api.delete(path).status_code in (404, 405)
    # The history names the contact but not what was said.
    messages = history(db_session, made["id"])
    assert any("whatsapp logged, call back later" in m for m in messages)
    assert not any("5 pm" in m for m in messages)
    assert any("to Contacted automatically" in m for m in messages)
    # A later contact never moves a lead back.
    api.post(f"{CRM}/leads/{made['id']}/stage", json={"stage": "NEGOTIATING"})
    contact(api, made["id"])
    assert get(api, made["id"])["stage"] == "NEGOTIATING"


def test_sending_a_proposal_moves_the_lead_forward_only(api: TestClient, hub: dict) -> None:
    made = lead(api)
    sent = propose(api, made["id"], property_id=hub["property"]["id"])
    assert get(api, made["id"])["stage"] == "LEAD_CREATED"  # a draft moves nothing
    api.post(f"{CRM}/proposals/{sent['id']}/send")
    assert get(api, made["id"])["stage"] == "PROPOSAL_SENT"
    api.post(f"{CRM}/leads/{made['id']}/stage", json={"stage": "NEGOTIATING"})
    again = propose(api, made["id"], property_id=hub["property"]["id"])
    api.post(f"{CRM}/proposals/{again['id']}/send")
    assert get(api, made["id"])["stage"] == "NEGOTIATING"


def test_declined_and_on_hold_leads_keep_everything_and_reopen(
    api: TestClient, db_session: Session
) -> None:
    made = lead(api)
    api.post(f"{CRM}/leads/{made['id']}/stage", json={"stage": "INTERESTED"})
    assert "why" in act(api, made["id"], "decline", 400, reason="OTHER")["detail"]
    declined = act(api, made["id"], "decline", reason="TOO_EXPENSIVE", note="Budget is 30k")
    assert (declined["closed_status"], declined["decline_reason"], declined["closed_note"]) == (
        "DECLINED",
        "TOO_EXPENSIVE",
        "Budget is 30k",
    )
    assert declined["stage"] == "INTERESTED" and declined["closed_at"]
    assert act(api, made["id"], "hold", 409, until=str(TODAY + timedelta(days=9)))
    # Contacts can still be logged; the stage does not move while it is closed.
    contact(api, made["id"])
    assert get(api, made["id"])["stage"] == "INTERESTED"
    listed = api.get(f"{CRM}/leads", params={"closed": "DECLINED"}).json()
    assert [i["id"] for i in listed["items"]] == [made["id"]]
    assert api.get(f"{CRM}/leads", params={"closed": "OPEN"}).json()["total"] == 0

    reopened = act(api, made["id"], "reopen", note="Budget approved")
    assert (reopened["closed_status"], reopened["decline_reason"], reopened["stage"]) == (
        None,
        None,
        "INTERESTED",
    )
    assert act(api, made["id"], "reopen", 409)
    assert "after today" in act(api, made["id"], "hold", 400, until=str(TODAY))["detail"]
    held = act(api, made["id"], "hold", until=str(TODAY + timedelta(days=30)))
    assert (held["closed_status"], held["hold_until"]) == (
        "ON_HOLD",
        str(TODAY + timedelta(days=30)),
    )
    messages = history(db_session, made["id"])
    for words in ("declined: too expensive", "reopened (was declined) at Interested", "on hold"):
        assert any(words in m for m in messages), words


def test_a_lead_with_a_contract_follows_it_and_a_closed_lead_gets_none(
    api: TestClient, hub: dict, storage: object
) -> None:
    made = lead(api)
    proposal = propose(
        api,
        made["id"],
        property_id=hub["property"]["id"],
        space_ids=[hub["cabin"]["id"]],
        monthly_rent="12000",
    )
    api.post(f"{CRM}/proposals/{proposal['id']}/send")
    api.post(
        f"{CRM}/proposals/{proposal['id']}/accept",
        json={"accepted_on": TODAY.isoformat(), "acceptance_note": "Email"},
    )
    tenant = new_tenant(api)
    api.post(f"{CRM}/leads/{made['id']}/tenant", json={"tenant_id": tenant["id"]})
    api.post(f"{CRM}/leads/{made['id']}/stage", json={"stage": "SPACE_SELECTED"})
    act(api, made["id"], "hold", until=str(TODAY + timedelta(days=5)))
    url = f"{ADMIN}/contracts/from-proposal/{proposal['id']}"
    refused = api.post(url)
    assert refused.status_code == 409 and "Reopen it first" in refused.json()["detail"]
    act(api, made["id"], "reopen")
    assert api.post(url).status_code == 201
    # Its contract decides its stage now: not moved by hand, not closed.
    now = get(api, made["id"])
    assert now["pipeline_stage"] == "CONTRACT_PREPARED"
    moved = api.post(f"{CRM}/leads/{made['id']}/stage", json={"stage": "NEGOTIATING"})
    assert moved.status_code == 409 and "follows its contract" in moved.json()["detail"]
    assert "has a contract" in act(api, made["id"], "decline", 409, reason="LOCATION")["detail"]
    board = api.get(f"{CRM}/pipeline").json()
    column = next(c for c in board["columns"] if c["key"] == "CONTRACT_PREPARED")
    assert [c["id"] for c in column["cards"]] == [made["id"]]


def test_the_lead_board_has_every_stage_in_order_and_the_closed_leads(
    api: TestClient, admin_user: AppUser
) -> None:
    first = lead(api, company_name="Alpha", owner_id=str(admin_user.id))
    second = lead(api, company_name="Beta")
    third = lead(api, company_name="Gamma")
    api.post(f"{CRM}/leads/{second['id']}/stage", json={"stage": "SITE_VISIT"})
    act(api, third["id"], "decline", reason="NO_RESPONSE")
    board = api.get(f"{CRM}/pipeline").json()
    assert [c["key"] for c in board["columns"]] == [
        "LEAD_CREATED",
        "CONTACTED",
        "INTERESTED",
        "SITE_VISIT",
        "PROPOSAL_SENT",
        "NEGOTIATING",
        "SPACE_SELECTED",
        "CONTRACT_PREPARED",
        "WON",
    ]
    assert [c["label"] for c in board["columns"]][:2] == ["New", "Contacted"]
    found = {c["key"]: [x["id"] for x in c["cards"]] for c in board["columns"]}
    assert found["LEAD_CREATED"] == [first["id"]] and found["SITE_VISIT"] == [second["id"]]
    closed = {c["key"]: (c["total"], [x["id"] for x in c["cards"]]) for c in board["closed"]}
    assert closed == {"DECLINED": (1, [third["id"]]), "ON_HOLD": (0, [])}
    mine = api.get(f"{CRM}/pipeline", params={"owner_id": str(admin_user.id)}).json()
    assert sum(c["total"] for c in mine["columns"]) == 1
    assert api.get(f"{CRM}/pipeline", params={"search": "beta"}).json()["columns"][3]["total"] == 1


def test_two_admins_logging_at_once_both_count(
    api: TestClient, db_session: Session, admin_user: AppUser
) -> None:
    made = lead(api)
    ready, failed = threading.Barrier(2), []

    def log(n: int) -> None:
        with get_session_factory()() as session:
            actor = session.get(AppUser, admin_user.id)
            ready.wait()
            try:
                LeadPipelineService(session, actor).log_contact(  # type: ignore[arg-type]
                    uuid.UUID(made["id"]),
                    {"channel": "CALL", "outcome": "REACHED", "summary": f"Call {n}"},
                )
            except Exception as exc:  # noqa: BLE001
                failed.append(repr(exc))

    threads = [threading.Thread(target=log, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert failed == []
    db_session.expire_all()
    rows = db_session.scalars(
        select(LeadContact).where(LeadContact.lead_id == uuid.UUID(made["id"]))
    ).all()
    assert len(rows) == 2
    moves = [m for m in history(db_session, made["id"]) if "to Contacted automatically" in m]
    assert len(moves) == 1  # moved once, not twice


def test_the_contract_board_shows_each_contract_and_what_it_needs(
    api: TestClient, hub: dict, storage: object
) -> None:
    board = api.get(f"{ADMIN}/contracts/pipeline").json()
    assert board["expiring_days"] == 60
    assert [c["key"] for c in board["columns"]] == [
        "DRAFT",
        "AGREEMENT_READY",
        "SENT_FOR_SIGNATURE",
        "SIGNED",
        "ACTIVE",
        "EXPIRING",
        "EXPIRED",
        "RENEWED",
        "TERMINATED",
        "CANCELLED",
    ]
    assert [c["ended"] for c in board["columns"]] == [False] * 6 + [True] * 4

    def where(contract_id: str) -> tuple[str, str | None]:
        cols = api.get(f"{ADMIN}/contracts/pipeline").json()["columns"]
        for column in cols:
            for card in column["cards"]:
                if card["id"] == contract_id:
                    return column["key"], card["next_step"]
        raise AssertionError("not on the board")

    pending = pending_contract(api, hub)
    assert where(pending["id"]) == ("DRAFT", "Make the agreement")
    api.post(f"{ADMIN}/contracts/{pending['id']}/cancel", json={"reason": "Changed plans"})
    assert where(pending["id"]) == ("CANCELLED", None)

    active = contract_for(api, new_tenant(api), hub)  # approved, not signed yet
    assert where(active["id"]) == ("ACTIVE", "Upload the signed copy")
    agreement(api, active, up_to="done")
    assert where(active["id"]) == ("ACTIVE", None)  # approved and signed: nothing needed
    only = api.get(f"{ADMIN}/contracts/pipeline", params={"property_id": str(uuid.uuid4())}).json()
    assert sum(c["total"] for c in only["columns"]) == 0
