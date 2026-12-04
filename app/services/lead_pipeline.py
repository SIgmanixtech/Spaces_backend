"""The lead pipeline (owner request of 3 Dec 2026, migration 0035).

* Each contact with a lead is logged: how, the result, what the lead said and, when given,
  the next follow-up, which becomes a follow-up task owned by the lead's owner. A contact
  is kept as logged: there is no edit or delete; a mistake is put right by logging another.
  The first contact that reached the lead (any result but no answer) moves a New lead to
  Contacted.
* A lead can be declined (a reason; "other" needs a note) or put on hold (a date to check
  back), and reopened. Only an open lead can be closed, and not once a contract decides its
  stage. Closing changes nothing else: proposals, follow-ups and the history stay.
* The board: open leads by stage (the stored stage, or the contract stage after it), and
  the declined and on-hold leads. At most 50 cards a column, with the column's total.

History goes to the activity log, as for the rest of the CRM. What the lead said is not
copied there: it stays on the contact.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError
from app.models.crm import Lead, LeadContact, LeadTask
from app.models.enums import ContactOutcome, DeclineReason, LeadClosure, LeadStage
from app.models.user import AppUser
from app.schemas.crm import ContactRead, LeadPipeline, LeadRead, PipelineColumn
from app.services.base import commit, flush
from app.services.crm import STAGE_LABEL, CrmService, advance_stage
from app.services.lead_progress import (
    CONTRACT_COMPLETED,
    CONTRACT_PREPARED,
    TENANT_ACTIVATED,
    pipeline_stages,
)
from app.services.occupancy import business_today

CARDS_PER_COLUMN = 50
CHANNEL_LABEL = {
    "CALL": "Call",
    "WHATSAPP": "WhatsApp",
    "EMAIL": "Email",
    "VISIT": "Visit",
    "MEETING": "Meeting",
}
OUTCOME_LABEL = {
    ContactOutcome.REACHED: "Reached",
    ContactOutcome.NO_ANSWER: "No answer",
    ContactOutcome.CALL_BACK: "Call back later",
    ContactOutcome.INTERESTED: "Interested",
    ContactOutcome.NOT_INTERESTED: "Not interested",
    ContactOutcome.SITE_VISIT_BOOKED: "Site visit booked",
}
REASON_LABEL = {
    DeclineReason.TOO_EXPENSIVE: "Too expensive",
    DeclineReason.LOCATION: "Location",
    DeclineReason.CHOSE_ANOTHER: "Chose another place",
    DeclineReason.NO_RESPONSE: "No response",
    DeclineReason.REQUIREMENT_CHANGED: "Requirement changed",
    DeclineReason.OTHER: "Other",
}
# Board columns after the stored stages: a contract is being made, then won.
CONTRACT_COLUMNS = [
    (CONTRACT_PREPARED, "Contract Prepared", {CONTRACT_PREPARED}),
    ("WON", "Won", {CONTRACT_COMPLETED, TENANT_ACTIVATED}),
]
# A logged contact may say when it happened, a little ahead of the server clock at most.
CLOCK_SLACK = timedelta(minutes=5)


def _clean(text: str | None) -> str | None:
    return text.strip() or None if text else None


class LeadPipelineService(CrmService):
    def __init__(self, session: Session, actor: AppUser) -> None:
        super().__init__(session, actor)

    # --- contacts ---------------------------------------------------------------------------

    def contacts(self, lead_id: uuid.UUID) -> list[ContactRead]:
        lead = self._lead(lead_id)
        rows = self.session.execute(
            select(LeadContact, AppUser.email, LeadTask.due_date)
            .outerjoin(AppUser, AppUser.id == LeadContact.created_by)
            .outerjoin(LeadTask, LeadTask.id == LeadContact.follow_up_task_id)
            .where(LeadContact.lead_id == lead.id)
            .order_by(LeadContact.contacted_at.desc(), LeadContact.created_at.desc())
        ).all()
        return [
            ContactRead(
                id=c.id,
                lead_id=c.lead_id,
                channel=c.channel,
                outcome=c.outcome,
                contacted_at=c.contacted_at,
                summary=c.summary,
                follow_up_task_id=c.follow_up_task_id,
                follow_up_due=due,
                author_email=email,
                created_at=c.created_at,
            )
            for c, email, due in rows
        ]

    def log_contact(self, lead_id: uuid.UUID, values: dict[str, Any]) -> ContactRead:
        lead = self._lead(lead_id, lock=True)
        now = datetime.now(UTC)
        at = values.get("contacted_at") or now
        if at.tzinfo is None:
            raise BadRequestError("Give the time of the contact with its time zone.")
        if at > now + CLOCK_SLACK:
            raise BadRequestError("A contact cannot be in the future.")
        outcome = ContactOutcome(values["outcome"])
        summary = _clean(values.get("summary"))
        if summary is None and outcome != ContactOutcome.NO_ANSWER:
            raise BadRequestError("Say what the lead said.")
        due = values.get("next_follow_up")
        if due is not None and due < business_today():
            raise BadRequestError("The next follow-up cannot be in the past.")
        task = None
        if due is not None:
            task = LeadTask(
                lead_id=lead.id,
                title=f"Follow up: {OUTCOME_LABEL[outcome].lower()}",
                details=summary,
                due_date=due,
                owner_id=lead.owner_id,
                created_by=self.actor.id,
                updated_by=self.actor.id,
            )
            self.session.add(task)
            flush(self.session)
        contact = LeadContact(
            lead_id=lead.id,
            channel=values["channel"],
            outcome=outcome.value,
            contacted_at=at,
            summary=summary,
            follow_up_task_id=task.id if task else None,
            created_by=self.actor.id,
        )
        self.session.add(contact)
        flush(self.session)
        how = CHANNEL_LABEL[str(values["channel"])]
        self._log(
            "contact_logged",
            lead,
            f"Lead {lead.reference}: {how.lower()} logged, {OUTCOME_LABEL[outcome].lower()}"
            + (f"; next follow-up {due.isoformat()}" if due else "")
            + ".",
        )
        if outcome != ContactOutcome.NO_ANSWER:  # forward only; New -> Contacted
            advance_stage(
                self.session, self.actor, lead, LeadStage.CONTACTED, f"{how.lower()} logged"
            )
        commit(self.session)
        return next(c for c in self.contacts(lead.id) if c.id == contact.id)

    # --- declined, on hold, reopened ---------------------------------------------------------

    def _closable(self, lead: Lead) -> None:
        if lead.closed_status is not None:
            state = "declined" if lead.closed_status == LeadClosure.DECLINED else "on hold"
            raise ConflictError(f"Lead {lead.reference} is already {state}. Reopen it first.")
        stage = pipeline_stages(self.session, [lead])[lead.id]
        if stage not in {s.value for s in LeadStage}:
            raise ConflictError(
                f"Lead {lead.reference} has a contract. Cancel the contract instead; the "
                "lead follows it."
            )

    def decline(self, lead_id: uuid.UUID, reason: DeclineReason, note: str | None) -> LeadRead:
        lead = self._lead(lead_id, lock=True)
        self._closable(lead)
        note = _clean(note)
        if reason == DeclineReason.OTHER and note is None:
            raise BadRequestError("Say why the lead declined.")
        lead.closed_status = LeadClosure.DECLINED.value
        lead.decline_reason = reason.value
        lead.closed_note = note
        lead.hold_until = None
        self._close(lead)
        self._log(
            "declined",
            lead,
            f"Lead {lead.reference} marked declined: {REASON_LABEL[reason].lower()}.",
        )
        commit(self.session)
        return self.get(lead.id)

    def hold(self, lead_id: uuid.UUID, until: Any, note: str | None) -> LeadRead:
        lead = self._lead(lead_id, lock=True)
        self._closable(lead)
        if until <= business_today():
            raise BadRequestError("Choose a date after today to check back.")
        lead.closed_status = LeadClosure.ON_HOLD.value
        lead.decline_reason = None
        lead.closed_note = _clean(note)
        lead.hold_until = until
        self._close(lead)
        self._log(
            "put_on_hold", lead, f"Lead {lead.reference} put on hold until {until.isoformat()}."
        )
        commit(self.session)
        return self.get(lead.id)

    def _close(self, lead: Lead) -> None:
        lead.closed_at = datetime.now(UTC)
        lead.closed_by = self.actor.id
        lead.updated_by = self.actor.id

    def reopen(self, lead_id: uuid.UUID, note: str | None) -> LeadRead:
        lead = self._lead(lead_id, lock=True)
        if lead.closed_status is None:
            raise ConflictError(f"Lead {lead.reference} is already open.")
        was = "declined" if lead.closed_status == LeadClosure.DECLINED else "on hold"
        lead.closed_status = None
        lead.decline_reason = None
        lead.closed_note = None
        lead.hold_until = None
        lead.closed_at = None
        lead.closed_by = None
        lead.updated_by = self.actor.id
        note = _clean(note)
        self._log(
            "reopened",
            lead,
            f"Lead {lead.reference} reopened (was {was}) at "
            f"{STAGE_LABEL[LeadStage(lead.stage)]}" + (f": {note}" if note else "") + ".",
        )
        commit(self.session)
        return self.get(lead.id)

    # --- the board ---------------------------------------------------------------------------

    def board(
        self,
        *,
        property_id: uuid.UUID | None = None,
        owner_id: uuid.UUID | None = None,
        source: str | None = None,
        search: str | None = None,
    ) -> LeadPipeline:
        from app.repositories.base import text_search

        statement = select(Lead)
        for column, value in (
            (Lead.property_id, property_id),
            (Lead.owner_id, owner_id),
            (Lead.source, source),
        ):
            if value is not None:
                statement = statement.where(column == value)
        if search:
            statement = statement.where(
                text_search(
                    [
                        Lead.reference,
                        Lead.company_name,
                        Lead.contact_name,
                        Lead.contact_email,
                        Lead.contact_phone,
                    ],
                    search,
                )
            )
        leads = list(
            self.session.scalars(statement.order_by(Lead.stage_changed_at.desc(), Lead.id))
        )
        open_leads = [lead for lead in leads if lead.closed_status is None]
        stages = pipeline_stages(self.session, open_leads)
        groups: dict[str, list[Lead]] = defaultdict(list)
        for lead in open_leads:
            groups[stages[lead.id]].append(lead)
        keys: list[tuple[str, str, set[str]]] = [
            (s.value, STAGE_LABEL[s], {s.value}) for s in LeadStage
        ] + CONTRACT_COLUMNS
        columns = []
        for key, label, members in keys:
            found = [lead for m in members for lead in groups.get(m, [])]
            found.sort(key=lambda lead: lead.stage_changed_at, reverse=True)
            columns.append(self._column(key, label, found))
        closed = []
        for status, label in ((LeadClosure.DECLINED, "Declined"), (LeadClosure.ON_HOLD, "On Hold")):
            found = [lead for lead in leads if lead.closed_status == status]
            if status == LeadClosure.ON_HOLD:
                found.sort(key=lambda lead: lead.hold_until)  # type: ignore[arg-type,return-value]
            else:
                found.sort(key=lambda lead: lead.closed_at, reverse=True)  # type: ignore[arg-type,return-value]
            closed.append(self._column(status.value, label, found))
        return LeadPipeline(columns=columns, closed=closed)

    def _column(self, key: str, label: str, leads: list[Lead]) -> PipelineColumn:
        cards: list[LeadRead] = self._reads(leads[:CARDS_PER_COLUMN])
        return PipelineColumn(key=key, label=label, total=len(leads), cards=cards)
