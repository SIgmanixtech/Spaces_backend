"""Allowed values for status and type columns.

Stored as text with CHECK constraints (see ``app.models.mixins.enum_check``)
rather than PostgreSQL enum types, so adding a value is a simple migration.
"""

from enum import StrEnum


class UserRole(StrEnum):
    ADMIN = "ADMIN"
    # A customer of the client app: sees published properties and only their own records.
    CUSTOMER = "CUSTOMER"
    # A team member of the admin app (22 Dec 2026), e.g. the Accounts team: only what an
    # administrator granted (see Permission). Never a customer.
    STAFF = "STAFF"


class Permission(StrEnum):
    """What a team member may do in My Accounts (22 Dec 2026). Administrators have every
    permission; a team member only those granted. Checked by the API on every request."""

    VIEW_ACCOUNTS = "VIEW_ACCOUNTS"
    VIEW_BANK_DETAILS = "VIEW_BANK_DETAILS"
    EDIT_COMPANY_DETAILS = "EDIT_COMPANY_DETAILS"
    EDIT_BANK_DETAILS = "EDIT_BANK_DETAILS"
    MANAGE_INVOICES = "MANAGE_INVOICES"
    VIEW_PAYMENTS = "VIEW_PAYMENTS"
    RECORD_PAYMENTS = "RECORD_PAYMENTS"
    VIEW_DEPOSITS = "VIEW_DEPOSITS"
    MANAGE_DEPOSITS = "MANAGE_DEPOSITS"
    VIEW_REPORTS = "VIEW_REPORTS"
    EXPORT_REPORTS = "EXPORT_REPORTS"
    # 23 Dec 2026: deposits and invoice clean-up became separate grants.
    CLEAN_UP_INVOICES = "CLEAN_UP_INVOICES"


class OccupancyStatus(StrEnum):
    """Derived for properties and tenants from occupancies and bookings. Not stored."""

    VACANT = "VACANT"
    RESERVED = "RESERVED"
    OCCUPIED = "OCCUPIED"
    UNAVAILABLE = "UNAVAILABLE"


class SpaceStatus(StrEnum):
    """Derived for a space at the current moment. Not stored."""

    AVAILABLE = "AVAILABLE"
    BOOKED = "BOOKED"
    RESERVED = "RESERVED"
    OCCUPIED = "OCCUPIED"
    UNAVAILABLE = "UNAVAILABLE"


class PropertyStatus(StrEnum):
    """Operational state of a property. Occupancy is derived, never stored."""

    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    UNDER_MAINTENANCE = "UNDER_MAINTENANCE"


class ManagementType(StrEnum):
    """How the company holds a property."""

    OWNED = "OWNED"
    LEASED = "LEASED"
    MANAGED = "MANAGED"
    JOINT_VENTURE = "JOINT_VENTURE"


class LayoutStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"


class SpaceType(StrEnum):
    DESK = "DESK"
    PRIVATE_OFFICE = "PRIVATE_OFFICE"
    CABIN = "CABIN"
    MEETING_ROOM = "MEETING_ROOM"
    COWORKING = "COWORKING"
    # The whole floor: the single root every other space on a floor descends from.
    FLOOR = "FLOOR"
    PORTION = "PORTION"
    CONFERENCE_ROOM = "CONFERENCE_ROOM"
    TRAINING_ROOM = "TRAINING_ROOM"
    # Corridors, washrooms, service areas: part of the inventory, never rented.
    NON_RENTABLE = "NON_RENTABLE"
    # A workstation assigned to one occupant for the whole term.
    DEDICATED_WORKSTATION = "DEDICATED_WORKSTATION"
    # A hot desk: any member may use it, booked by the hour or day.
    FLEXIBLE_WORKSTATION = "FLEXIBLE_WORKSTATION"
    # One seat. Booking it holds that seat only, never its neighbours.
    SEAT = "SEAT"
    # Any other rentable space (storage, kiosk, studio...).
    OTHER = "OTHER"
    # A rentable parking slot (BR-032, D18): its own availability and pricing, held by the
    # same allocation engine as every other space.
    PARKING_SLOT = "PARKING_SLOT"


class SpaceOperationalStatus(StrEnum):
    """Whether a space can be used at all. Time-specific availability is derived."""

    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    UNDER_MAINTENANCE = "UNDER_MAINTENANCE"


class PriceUnit(StrEnum):
    HOUR = "HOUR"
    DAY = "DAY"
    MONTH = "MONTH"


class TenantStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class BookingStatus(StrEnum):
    """Only CONFIRMED (and, for history, COMPLETED) bookings hold their time range. A
    PENDING booking is a request: it reserves nothing until the property team confirms it,
    and confirming checks the space again (owner decision, 12 Nov 2026; migration 0023)."""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"


class AmenityStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class AmenityLevel(StrEnum):
    """Where an amenity assignment applies (BR-031). Derived from the ids it carries."""

    PROPERTY = "PROPERTY"
    BUILDING = "BUILDING"
    FLOOR = "FLOOR"
    SPACE = "SPACE"


class AssetStatus(StrEnum):
    OPERATIONAL = "OPERATIONAL"
    UNDER_MAINTENANCE = "UNDER_MAINTENANCE"
    OUT_OF_SERVICE = "OUT_OF_SERVICE"
    RETIRED = "RETIRED"


class FileKind(StrEnum):
    MAIN = "MAIN"
    GALLERY = "GALLERY"
    BUILDING = "BUILDING"
    INTERIOR = "INTERIOR"
    WORKSPACE = "WORKSPACE"
    FLOOR_PLAN = "FLOOR_PLAN"
    DOCUMENT = "DOCUMENT"
    ASSET = "ASSET"


class ContractType(StrEnum):
    """Which agreement a contract is. Set by an administrator, never inferred."""

    SPACE_LEASE = "SPACE_LEASE"
    COWORKING_LICENCE = "COWORKING_LICENCE"


class TemplateType(StrEnum):
    """What a Word template is for: the two contract types, and the agreement for a one-time
    booking (owner request of 19 Nov 2026, migration 0027). A booking template is never used
    for a contract, and a contract template never for a booking."""

    SPACE_LEASE = "SPACE_LEASE"
    COWORKING_LICENCE = "COWORKING_LICENCE"
    BOOKING_AGREEMENT = "BOOKING_AGREEMENT"


class ContractCategory(StrEnum):
    """What the agreement is for (BR-011, owner decisions D8.1-D8.3 of 2 Nov 2026). A separate
    field next to the agreement type; NULL on contracts and templates made before categories
    (D8.6) until an administrator sets it."""

    SPACE = "SPACE"
    OFFICE = "OFFICE"
    GOVERNMENT = "GOVERNMENT"
    PARKING = "PARKING"
    COMMERCIAL = "COMMERCIAL"


# D10.1-D10.2: the details each category requires before approval and generation.
CATEGORY_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "SPACE": (),
    "OFFICE": ("occupants",),
    "GOVERNMENT": ("government_department", "government_order_reference"),
    "PARKING": ("vehicle_registration",),
    "COMMERCIAL": ("expected_headcount",),
}
# D10.5-D10.6: categories that need an end date (fixed term). Others may be ongoing.
CATEGORIES_NEEDING_END_DATE = ("GOVERNMENT", "COMMERCIAL")


class AddendumStatus(StrEnum):
    """An addendum changes the terms of the same contract (LC-3). Its new terms apply only
    once it is signed by both parties (LC-4); until then the contract's terms stay."""

    DRAFT = "DRAFT"
    SIGNED = "SIGNED"
    CANCELLED = "CANCELLED"


class TemplateStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"


class DocumentStatus(StrEnum):
    GENERATED = "GENERATED"
    APPROVED = "APPROVED"
    SENT_FOR_SIGNATURE = "SENT_FOR_SIGNATURE"
    # Signed by some but not all parties (migration 0041). Not signed: the agreement is
    # SIGNED only when the fully signed copy is uploaded.
    PARTIALLY_SIGNED = "PARTIALLY_SIGNED"
    SIGNED = "SIGNED"
    SUPERSEDED = "SUPERSEDED"
    # The tenant declined to sign it (migration 0041), with the reason. Kept as a record;
    # a new document can then be generated.
    REJECTED = "REJECTED"


class ContractStatus(StrEnum):
    """Stored lifecycle of a contract (a tenant occupancy).

    PENDING     drafted; holds no inventory
    ACTIVE      holds its space (and everything inside it) for its dates
    CANCELLED   withdrawn before taking effect, or voided; holds nothing
    TERMINATED  ended early; holds its dates up to the termination date

    EXPIRED is not stored: an ACTIVE contract whose last day has passed reads as EXPIRED.
    """

    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    CANCELLED = "CANCELLED"
    TERMINATED = "TERMINATED"


# Contract statuses whose dates hold inventory.
HOLDING_CONTRACT_STATUSES = (ContractStatus.ACTIVE, ContractStatus.TERMINATED)


class AllocationSource(StrEnum):
    BOOKING = "BOOKING"
    CONTRACT = "CONTRACT"
    # A 10-minute checkout hold while the customer pays online (migration 0023).
    PAYMENT_HOLD = "PAYMENT_HOLD"


class PaymentHoldStatus(StrEnum):
    """A temporary checkout hold (see app/models/payment_hold.py)."""

    ACTIVE = "ACTIVE"
    CONVERTED = "CONVERTED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    RESOLVED = "RESOLVED"


class PricingTarget(StrEnum):
    """What a pricing rule prices: the property as a default, or one space."""

    PROPERTY = "PROPERTY"
    BUILDING = "BUILDING"
    SPACE = "SPACE"


class RateBasis(StrEnum):
    """What the amount is multiplied by. Separate from how often it is charged."""

    PER_SQFT = "PER_SQFT"
    PER_PERSON = "PER_PERSON"
    PER_FLOOR = "PER_FLOOR"
    PER_PORTION = "PER_PORTION"
    PER_CABIN = "PER_CABIN"
    PER_OFFICE = "PER_OFFICE"
    PER_WORKSTATION = "PER_WORKSTATION"
    PER_SEAT = "PER_SEAT"
    PER_ROOM = "PER_ROOM"
    PER_HALL = "PER_HALL"
    PER_UNIT = "PER_UNIT"


class BillingPeriod(StrEnum):
    """How long one charge of the amount covers."""

    HOURLY = "HOURLY"
    HALF_DAY = "HALF_DAY"
    FULL_DAY = "FULL_DAY"
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    CUSTOM = "CUSTOM"


class PricingStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"


class MaintenanceBasis(StrEnum):
    PER_SQFT = "PER_SQFT"
    FIXED = "FIXED"


class TaxTreatment(StrEnum):
    EXEMPT = "EXEMPT"
    INCLUDED = "INCLUDED"
    ADDITIONAL = "ADDITIONAL"


class DepositRule(StrEnum):
    NONE = "NONE"
    FIXED = "FIXED"
    MONTHS_OF_RENT = "MONTHS_OF_RENT"


class PaymentFrequency(StrEnum):
    MONTHLY = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    HALF_YEARLY = "HALF_YEARLY"
    ANNUALLY = "ANNUALLY"
    PER_BOOKING = "PER_BOOKING"
    CUSTOM = "CUSTOM"


class BookingChannel(StrEnum):
    """Where a booking was made: by an administrator, or by a customer in the client app."""

    ADMIN = "ADMIN"
    CUSTOMER = "CUSTOMER"


class RateSource(StrEnum):
    """Where a price came from.

    CONFIGURED  entered by an administrator
    DERIVED     calculated from another rule with a billing profile, then approved
    OVERRIDE    entered by an administrator to replace a derived rate for its period
    """

    CONFIGURED = "CONFIGURED"
    DERIVED = "DERIVED"
    OVERRIDE = "OVERRIDE"


class RoundingPolicy(StrEnum):
    """How derived amounts are rounded (half up)."""

    PAISA = "PAISA"
    RUPEE = "RUPEE"
    TEN_RUPEES = "TEN_RUPEES"


class ReimbursementMethod(StrEnum):
    """FIXED: an agreed amount per billing period (or once). ACTUAL: the admin enters what
    was really spent for each period."""

    FIXED = "FIXED"
    ACTUAL = "ACTUAL"


class ReimbursementRecurrence(StrEnum):
    RECURRING = "RECURRING"
    ONE_TIME = "ONE_TIME"


class ReimbursementStatus(StrEnum):
    """Only REVIEWED expenses may reach an invoice."""

    PENDING_REVIEW = "PENDING_REVIEW"
    REVIEWED = "REVIEWED"
    REJECTED = "REJECTED"


class LeadSource(StrEnum):
    """Where a lead came from (BR-008). Kept for the life of the lead."""

    MANUAL = "MANUAL"
    EXCEL = "EXCEL"
    META_ADS = "META_ADS"
    OTHER = "OTHER"
    # A long-term rental request a customer sent from the client app (12 Nov 2026).
    CLIENT_APP = "CLIENT_APP"
    # An enquiry from the public website form (16 Dec 2026, migration 0040).
    WEBSITE = "WEBSITE"


class LeadStage(StrEnum):
    """The sales stages stored on a lead, in order (owner request of 3 Dec 2026, migration
    0035; before it: Lead Created -> Lead Reviewed -> Space Selected). An administrator may
    move a lead to any of them; Contacted is also set by the first contact that reached the
    lead, and Proposal Sent when a proposal is sent. A contract is made only from Space
    Selected. Contract Prepared, Contract Completed and Tenant Activated come from contract
    and activation records and are not stored here (lead_progress.py)."""

    LEAD_CREATED = "LEAD_CREATED"  # shown as "New"
    CONTACTED = "CONTACTED"
    INTERESTED = "INTERESTED"
    SITE_VISIT = "SITE_VISIT"
    PROPOSAL_SENT = "PROPOSAL_SENT"
    NEGOTIATING = "NEGOTIATING"
    SPACE_SELECTED = "SPACE_SELECTED"


class LeadClosure(StrEnum):
    """A lead taken out of the open pipeline (migration 0035). Reopening clears it; the
    history keeps every step. Nothing is deleted."""

    DECLINED = "DECLINED"
    ON_HOLD = "ON_HOLD"


class DeclineReason(StrEnum):
    TOO_EXPENSIVE = "TOO_EXPENSIVE"
    LOCATION = "LOCATION"
    CHOSE_ANOTHER = "CHOSE_ANOTHER"
    NO_RESPONSE = "NO_RESPONSE"
    REQUIREMENT_CHANGED = "REQUIREMENT_CHANGED"
    OTHER = "OTHER"  # needs a note


class ContactChannel(StrEnum):
    CALL = "CALL"
    WHATSAPP = "WHATSAPP"
    EMAIL = "EMAIL"
    VISIT = "VISIT"
    MEETING = "MEETING"


class ContactOutcome(StrEnum):
    REACHED = "REACHED"
    NO_ANSWER = "NO_ANSWER"
    CALL_BACK = "CALL_BACK"
    INTERESTED = "INTERESTED"
    NOT_INTERESTED = "NOT_INTERESTED"
    SITE_VISIT_BOOKED = "SITE_VISIT_BOOKED"


class ProposalStatus(StrEnum):
    """A proposal made to a lead (Phase 4A).

    DRAFT      being prepared; the only status that can be edited
    SENT       given to the lead; "expired" is shown when past valid_until, never stored
    ACCEPTED   the lead's acceptance was recorded by an admin (date and note)
    REJECTED   the lead declined
    WITHDRAWN  taken back by the property team (e.g. replaced by a revised proposal)

    No status creates a contract, an allocation, a booking or a tenant.
    """

    DRAFT = "DRAFT"
    SENT = "SENT"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"


class LeadImportFileType(StrEnum):
    """Spreadsheet formats accepted by the lead import (Phase 3B-1)."""

    XLSX = "XLSX"
    CSV = "CSV"


class MetaLeadStatus(StrEnum):
    """A lead received from Meta Ads (Phase 3B-2).

    RECEIVED  stored, not processed yet
    IMPORTED  a CRM lead was created from it (exactly once)
    FAILED    could not become a lead (see last_error); an admin can reprocess it
    """

    RECEIVED = "RECEIVED"
    IMPORTED = "IMPORTED"
    FAILED = "FAILED"


class BillingFrequency(StrEnum):
    """How often a contract is invoiced. Amounts are always agreed per month."""

    MONTHLY = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    HALF_YEARLY = "HALF_YEARLY"
    YEARLY = "YEARLY"


class ChargeCategory(StrEnum):
    """The three charge categories (BR-009). Always separate lines; no fourth category.
    Advances are not a category (BR-010) and security deposits are never charged here."""

    SPACE_FEE = "SPACE_FEE"
    MAINTENANCE_FEE = "MAINTENANCE_FEE"
    REIMBURSEMENT_FEE = "REIMBURSEMENT_FEE"


class InvoiceStatus(StrEnum):
    """DRAFT (editable) -> ISSUED -> CANCELLED (with a reason). Paid / partly paid are
    worked out from verified payments, never stored."""

    DRAFT = "DRAFT"
    ISSUED = "ISSUED"
    CANCELLED = "CANCELLED"


class PaymentStatus(StrEnum):
    """RECORDED (entered by an admin, pending verification, not counted yet) -> VERIFIED
    (counted, BR-019) or REJECTED (with a reason). A VERIFIED payment that did not stay
    received (a bounced cheque, a returned transfer) becomes REVERSED, with a reason
    (migration 0034)."""

    RECORDED = "RECORDED"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"
    REVERSED = "REVERSED"


class PaymentPurpose(StrEnum):
    """What a payment is for (migration 0043). INVOICE pays invoices; ADVANCE is paid ahead
    and applied to invoices later; SECURITY_DEPOSIT is held and refundable, and is never
    allocated to an invoice (a deposit is not rent)."""

    INVOICE = "INVOICE"
    ADVANCE = "ADVANCE"
    SECURITY_DEPOSIT = "SECURITY_DEPOSIT"


class DepositAdjustmentKind(StrEnum):
    """What happened to (part of) a security deposit received (migration 0043)."""

    REFUNDED = "REFUNDED"
    RETAINED = "RETAINED"


class PaymentMethod(StrEnum):
    BANK_TRANSFER = "BANK_TRANSFER"
    UPI = "UPI"
    CHEQUE = "CHEQUE"
    CASH = "CASH"
    CARD = "CARD"
    OTHER = "OTHER"


class NotificationKind(StrEnum):
    """What an admin notification is about (owner request of 7 Dec 2026)."""

    NEW_LEAD = "NEW_LEAD"  # from the client app or Meta Ads
    BOOKING_REQUEST = "BOOKING_REQUEST"  # a customer asked for (or moved) a booking
    CONTRACT_REQUEST = "CONTRACT_REQUEST"  # a customer asked to turn a booking into one
    HOLD_EXTENSION = "HOLD_EXTENSION"  # a customer asked for more time on a held space
    FOLLOW_UP_DUE = "FOLLOW_UP_DUE"  # a lead follow-up due today or overdue
    LEAD_CHECK_BACK = "LEAD_CHECK_BACK"  # an on-hold lead's check-back date has come
    CONTRACT_ENDING = "CONTRACT_ENDING"  # an active contract ends within 60 days
    HOLD_ENDING = "HOLD_ENDING"  # a pending contract's hold ends within a day
    INVOICE_EMAIL_FAILED = "INVOICE_EMAIL_FAILED"  # an invoice could not be emailed


# --- member access (16 Dec 2026, migration 0040) -------------------------------------------


class MemberStatus(StrEnum):
    """A tenant member's standing. A suspended member gets no passes and no workspace info."""

    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"


class CredentialStatus(StrEnum):
    """Stored state of an access pass. Upcoming, active and expired are read from the
    booking or contract dates; only revocation is stored."""

    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"


class AccessDeviceKind(StrEnum):
    """What a device guards. ENTRANCE and COMMON open for any valid pass at the property;
    SPACE only for a pass whose space is that space, inside it or contains it; PARKING
    only for a pass with parking."""

    ENTRANCE = "ENTRANCE"
    COMMON = "COMMON"
    SPACE = "SPACE"
    PARKING = "PARKING"


class AccessDeviceStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"


class AccessDeviceAdapter(StrEnum):
    """How the backend talks to the device. SIMULATOR is for testing; BIOMAX is the BioMax
    N-MULTIBIO500, whose protocol is not yet verified (no hardware operation is sent)."""

    SIMULATOR = "SIMULATOR"
    BIOMAX = "BIOMAX"
    GATEWAY = "GATEWAY"


class AccessResult(StrEnum):
    GRANTED = "GRANTED"
    DENIED = "DENIED"


class BillingMethod(StrEnum):
    """How a part month is charged (billing policy, migration 0041). Never assumed: an
    administrator chooses it on a policy."""

    CALENDAR_DAYS = "CALENDAR_DAYS"
    FIXED_30_DAYS = "FIXED_30_DAYS"
    HALF_MONTH = "HALF_MONTH"


class MoneyRounding(StrEnum):
    NEAREST_PAISA = "NEAREST_PAISA"
    NEAREST_RUPEE = "NEAREST_RUPEE"


class BillingPolicyStatus(StrEnum):
    """DRAFT: previews only, marked "Policy not approved". APPROVED: the agreed rule.
    RETIRED: kept for the record."""

    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    RETIRED = "RETIRED"


class ExceptionStatus(StrEnum):
    """A reconciliation exception (migration 0041). OPEN until an administrator records
    the authorised decision; the amounts it reports are never changed here."""

    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    ACCEPTED = "ACCEPTED"


class ExceptionCategory(StrEnum):
    RENT_MISMATCH = "RENT_MISMATCH"
    UNDER_BILLED = "UNDER_BILLED"
    DEPOSIT = "DEPOSIT"
    HISTORICAL_INVOICE = "HISTORICAL_INVOICE"
    MISSING_DATA = "MISSING_DATA"
    OTHER = "OTHER"
