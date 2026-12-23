"""Company profiles (Phase 4B): the legal entity that owns properties and signs their
agreements. Generating an agreement copies the profile's values into the document, so an
edit here never changes a generated or signed agreement. History names changed fields,
never their values."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.company import CompanyProfile, PropertyIssuer
from app.models.property import Property
from app.models.space import Space
from app.models.user import AppUser
from app.schemas.company import CompanyProfileRead, InvoiceNumbers, ProfileProperty
from app.services.base import commit, flush, log_activity
from app.services.invoice_tax import (
    financial_year,
    next_number,
    number_text,
    set_next_number,
)
from app.services.occupancy import business_today
from app.services.tenant_signature import LINK_SECONDS, SIGNATURE_TYPES, check_signature
from app.storage import ObjectStorage

FIELD_NAMES = {
    "legal_name": "legal name",
    "registered_address": "registered address",
    "signatory_name": "signatory name",
    "signatory_designation": "signatory designation",
    "signatory_address": "signatory address",
    "gstin": "GSTIN",
    "pan": "PAN",
    "cin": "CIN",
    "notes": "notes",
    "phone": "phone",
    "email": "email",
    "bank_name": "bank name",
    "bank_account_name": "bank account name",
    "bank_account_number": "bank account number",
    "bank_ifsc": "IFSC",
    "bank_branch": "bank branch",
    "upi_id": "UPI ID",
    "lease_sac_code": "lease SAC code",
    "maintenance_sac_code": "maintenance SAC code",
    "entity_type": "company or person",
    "brand_names": "brand names",
}


class CompanyProfileService:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    def _log(self, action: str, profile: CompanyProfile, message: str) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type="company_profiles",
            entity_id=profile.id,
            property_id=None,
            message=message,
        )

    def _get(self, profile_id: uuid.UUID) -> CompanyProfile:
        profile = self.session.get(CompanyProfile, profile_id)
        if profile is None:
            raise NotFoundError("Company profile not found.")
        return profile

    def _reads(self, profiles: list[CompanyProfile]) -> list[CompanyProfileRead]:
        owned: dict[uuid.UUID, list[ProfileProperty]] = {p.id: [] for p in profiles}
        if profiles:
            for prop in self.session.scalars(
                select(Property)
                .where(Property.company_profile_id.in_(owned))
                .order_by(Property.name, Property.id)
            ):
                owned[prop.company_profile_id].append(  # type: ignore[index]
                    ProfileProperty(id=prop.id, name=prop.name, city=prop.city)
                )
        # Where else it may invoice (property_issuers), and the spaces that name it as their
        # default issuer (22 Dec 2026: shown on My Accounts).
        issues_for: dict[uuid.UUID, list[ProfileProperty]] = {p.id: [] for p in profiles}
        defaults: dict[uuid.UUID, int] = {}
        if profiles:
            for profile_id, prop in self.session.execute(
                select(PropertyIssuer.company_profile_id, Property)
                .join(Property, Property.id == PropertyIssuer.property_id)
                .where(PropertyIssuer.company_profile_id.in_(owned))
                .order_by(Property.name, Property.id)
            ):
                issues_for[profile_id].append(
                    ProfileProperty(id=prop.id, name=prop.name, city=prop.city)
                )
            defaults = dict(
                self.session.execute(
                    select(Space.default_issuer_id, func.count())
                    .where(Space.default_issuer_id.in_(owned), Space.archived_at.is_(None))
                    .group_by(Space.default_issuer_id)
                ).all()
            )
        return [
            CompanyProfileRead(
                **{k: getattr(p, k) for k in (*FIELD_NAMES, "id", "created_at", "updated_at")},
                properties=owned[p.id],
                issuer_properties=issues_for[p.id],
                default_issuer_spaces=defaults.get(p.id, 0),
                has_signature=p.signature_path is not None,
                has_logo=p.logo_path is not None,
                verification_status=p.verification_status,
                verified_at=p.verified_at,
                verification_note=p.verification_note,
                invoice_numbers=self._numbers(p),
            )
            for p in profiles
        ]

    def list(self) -> list[CompanyProfileRead]:
        return self._reads(
            list(
                self.session.scalars(
                    select(CompanyProfile).order_by(CompanyProfile.legal_name, CompanyProfile.id)
                )
            )
        )

    def get(self, profile_id: uuid.UUID) -> CompanyProfileRead:
        return self._reads([self._get(profile_id)])[0]

    def _no_duplicate(self, values: dict[str, Any], own: uuid.UUID | None) -> None:
        """One profile per legal entity (14 Dec 2026): the same GSTIN, legal name or brand
        name on another profile is refused. A brand is added to the entity's own profile."""
        others = [p for p in self.session.scalars(select(CompanyProfile)) if p.id != own]
        key = lambda v: " ".join(str(v).lower().split())  # noqa: E731
        gstin = values.get("gstin")
        names = {key(values["legal_name"])} if values.get("legal_name") else set()
        names |= {key(b) for b in values.get("brand_names") or []}
        for other in others:
            theirs = {key(other.legal_name)} | {key(b) for b in other.brand_names or []}
            if gstin and other.gstin == gstin:
                raise ConflictError(
                    f'GSTIN {gstin} is already on "{other.legal_name}". One profile per '
                    "registration: add a brand name to that profile instead."
                )
            clash = names & theirs
            if clash:
                raise ConflictError(
                    f'"{sorted(clash)[0]}" is already "{other.legal_name}" or one of its '
                    "brand names. Use that profile instead of a new one."
                )

    def create(self, values: dict[str, Any]) -> CompanyProfileRead:
        values = {
            k: v
            for k, v in values.items()
            if v is not None or k not in ("entity_type", "brand_names")
        }
        values["brand_names"] = [b.strip() for b in values.get("brand_names") or [] if b.strip()]
        self._no_duplicate(values, None)
        profile = CompanyProfile(**values, created_by=self.actor.id, updated_by=self.actor.id)
        self.session.add(profile)
        flush(self.session)
        self._log("created", profile, f'Company profile "{profile.legal_name}" was created.')
        commit(self.session)
        return self.get(profile.id)

    def update(self, profile_id: uuid.UUID, values: dict[str, Any]) -> CompanyProfileRead:
        profile = self._get(profile_id)
        if "brand_names" in values:
            values["brand_names"] = [b.strip() for b in values["brand_names"] or [] if b.strip()]
        if values.get("entity_type") is None:
            values.pop("entity_type", None)
        self._no_duplicate(
            {
                "gstin": values.get("gstin", profile.gstin),
                "legal_name": values.get("legal_name", profile.legal_name),
                "brand_names": values.get("brand_names", profile.brand_names),
            },
            profile.id,
        )
        changed = [k for k, v in values.items() if getattr(profile, k) != v]
        for key in changed:
            setattr(profile, key, values[key])
        if changed:
            profile.updated_by = self.actor.id
            self._log(
                "updated",
                profile,
                f'Company profile "{profile.legal_name}" was updated: '
                f"{', '.join(FIELD_NAMES[k] for k in changed)}. Agreements already generated "
                "keep the values they were made with.",
            )
        commit(self.session)
        return self.get(profile.id)

    # --- tax invoices (migration 0032) -------------------------------------------------------

    def _numbers(self, profile: CompanyProfile) -> InvoiceNumbers | None:
        if not profile.gstin:
            return None
        year = financial_year(business_today())
        number = next_number(self.session, profile.gstin, year)
        return InvoiceNumbers(
            financial_year=year,
            next_number=number,
            next_invoice=number_text(year, number) if number else None,
        )

    def set_next_number(self, profile_id: uuid.UUID, number: int) -> CompanyProfileRead:
        """The next tax invoice number of this financial year, for the profile's GSTIN
        (shared by every profile with it)."""
        profile = self._get(profile_id)
        if not profile.gstin:
            raise BadRequestError("Add the GSTIN first: each GSTIN has its own invoice numbers.")
        year = financial_year(business_today())
        set_next_number(self.session, profile.gstin, year, number)
        self._log(
            "updated",
            profile,
            f'Company profile "{profile.legal_name}": the next invoice number is '
            f"{number_text(year, number)}.",
        )
        commit(self.session)
        return self.get(profile.id)

    def set_signature(
        self, profile_id: uuid.UUID, data: bytes, storage: ObjectStorage
    ) -> CompanyProfileRead:
        """The signature printed on invoices issued from now on. The image before it is not
        deleted: invoices already issued keep printing it."""
        upload = check_signature(data)
        profile = self._get(profile_id)
        path = (
            f"company-profiles/{profile.id}/signature-{uuid.uuid4().hex}"
            f".{SIGNATURE_TYPES[upload.content_type]}"
        )
        storage.put(path, upload.data, upload.content_type)
        try:
            replaced = profile.signature_path is not None
            profile.signature_path = path
            profile.updated_by = self.actor.id
            self._log(
                "signature_replaced" if replaced else "signature_added",
                profile,
                f'Company profile "{profile.legal_name}": invoice signature '
                f"{'replaced' if replaced else 'added'}. Invoices already issued are unchanged.",
            )
            commit(self.session)
        except BaseException:
            self.session.rollback()
            storage.delete(path)
            raise
        return self.get(profile.id)

    def share_signature(self, profile_id: uuid.UUID, source_id: uuid.UUID) -> CompanyProfileRead:
        """Print another profile's signature image on this profile's invoices from now on
        (owner request of 24 Dec 2026). The same stored image is used, not a copy; signature
        images are never deleted (see set_signature), so the source keeps its own. Only the
        image is shared: each profile keeps its own authorised-signatory details. An image
        of a signature, not a certified digital signature."""
        if profile_id == source_id:
            raise BadRequestError("Choose another profile's signature.")
        source = self._get(source_id)
        if source.signature_path is None:
            raise BadRequestError(f'"{source.legal_name}" has no signature image to use.')
        profile = self._get(profile_id)
        replaced = profile.signature_path is not None
        profile.signature_path = source.signature_path
        profile.updated_by = self.actor.id
        self._log(
            "signature_replaced" if replaced else "signature_added",
            profile,
            f'Company profile "{profile.legal_name}": invoice signature '
            f"{'replaced with' if replaced else 'set to'} the signature image of "
            f'"{source.legal_name}". Invoices already issued are unchanged.',
        )
        commit(self.session)
        return self.get(profile.id)

    def remove_signature(self, profile_id: uuid.UUID) -> CompanyProfileRead:
        profile = self._get(profile_id)
        if profile.signature_path is None:
            raise NotFoundError("This profile has no signature image.")
        profile.signature_path = None
        profile.updated_by = self.actor.id
        self._log(
            "signature_removed",
            profile,
            f'Company profile "{profile.legal_name}": invoice signature removed. Invoices '
            "already issued are unchanged.",
        )
        commit(self.session)
        return self.get(profile.id)

    def set_logo(
        self, profile_id: uuid.UUID, data: bytes, storage: ObjectStorage
    ) -> CompanyProfileRead:
        """The logo printed on invoices issued from now on (22 Dec 2026). The image before it
        is not deleted: invoices already issued keep printing it."""
        try:  # the same rule as a signature: PNG or JPG, at most 2 MB
            upload = check_signature(data)
        except BadRequestError as exc:
            raise BadRequestError(exc.detail.replace("signature", "logo")) from exc
        profile = self._get(profile_id)
        path = (
            f"company-profiles/{profile.id}/logo-{uuid.uuid4().hex}"
            f".{SIGNATURE_TYPES[upload.content_type]}"
        )
        storage.put(path, upload.data, upload.content_type)
        try:
            replaced = profile.logo_path is not None
            profile.logo_path = path
            profile.updated_by = self.actor.id
            self._log(
                "logo_replaced" if replaced else "logo_added",
                profile,
                f'Company profile "{profile.legal_name}": invoice logo '
                f"{'replaced' if replaced else 'added'}. Invoices already issued are unchanged.",
            )
            commit(self.session)
        except BaseException:
            self.session.rollback()
            storage.delete(path)
            raise
        return self.get(profile.id)

    def remove_logo(self, profile_id: uuid.UUID) -> CompanyProfileRead:
        profile = self._get(profile_id)
        if profile.logo_path is None:
            raise NotFoundError("This profile has no logo.")
        profile.logo_path = None
        profile.updated_by = self.actor.id
        self._log(
            "logo_removed",
            profile,
            f'Company profile "{profile.legal_name}": invoice logo removed. Invoices already '
            "issued are unchanged.",
        )
        commit(self.session)
        return self.get(profile.id)

    def logo_link(self, profile_id: uuid.UUID, storage: ObjectStorage) -> str:
        profile = self._get(profile_id)
        if profile.logo_path is None:
            raise NotFoundError("This profile has no logo.")
        return storage.signed_url(profile.logo_path, LINK_SECONDS).url

    def signature_link(self, profile_id: uuid.UUID, storage: ObjectStorage) -> str:
        profile = self._get(profile_id)
        if profile.signature_path is None:
            raise NotFoundError("This profile has no signature image.")
        return storage.signed_url(profile.signature_path, LINK_SECONDS).url

    def set_properties(
        self, profile_id: uuid.UUID, property_ids: list[uuid.UUID]
    ) -> CompanyProfileRead:
        profile = self._get(profile_id)
        wanted = set(property_ids)
        found = {
            p.id: p
            for p in self.session.scalars(
                select(Property).where(Property.id.in_(wanted)).with_for_update()
            )
        }
        unknown = wanted - set(found)
        if unknown:
            raise BadRequestError(f"{len(unknown)} property id(s) do not exist.")
        current = list(
            self.session.scalars(
                select(Property).where(Property.company_profile_id == profile.id).with_for_update()
            )
        )
        removed = [p for p in current if p.id not in wanted]
        added = [p for p in found.values() if p.company_profile_id != profile.id]
        for prop in removed:
            prop.company_profile_id = None
        for prop in added:
            moved_from = prop.company_profile_id
            prop.company_profile_id = profile.id
            log_activity(
                self.session,
                self.actor,
                action="company_profile_set",
                entity_type="properties",
                entity_id=prop.id,
                property_id=prop.id,
                message=f'Property "{prop.name}" now belongs to company profile '
                f'"{profile.legal_name}"'
                + (" (moved from another profile)." if moved_from else "."),
            )
        for prop in removed:
            log_activity(
                self.session,
                self.actor,
                action="company_profile_unset",
                entity_type="properties",
                entity_id=prop.id,
                property_id=prop.id,
                message=f'Property "{prop.name}" no longer belongs to company profile '
                f'"{profile.legal_name}".',
            )
        if added or removed:
            self._log(
                "properties_changed",
                profile,
                f'Company profile "{profile.legal_name}": {len(added)} property(ies) added, '
                f"{len(removed)} removed.",
            )
        commit(self.session)
        return self.get(profile.id)
