"""ORM models. Import every model module here so Alembic autogenerate sees it."""

from app.models.access import (
    AccessCredential,
    AccessDevice,
    AccessEvent,
    PropertyMemberInfo,
    TenantMember,
)
from app.models.account import Account
from app.models.activity import ActivityLog
from app.models.agreement import (
    AgreementPolicy,
    BookingDocument,
    ContractAddendum,
    ContractDocument,
    ContractSignedCopy,
    ContractTemplate,
)
from app.models.allocation import Allocation, AllocationClaim
from app.models.amenity import Amenity, PropertyAmenity
from app.models.asset import Asset
from app.models.billing_policy import BillingPolicy, ReconciliationException
from app.models.booking import Booking
from app.models.building import Building, Floor
from app.models.company import CompanyProfile, PropertyIssuer, PropertyOwner, SpaceAllocation
from app.models.crm import (
    Lead,
    LeadContact,
    LeadImportBatch,
    LeadInterest,
    LeadNote,
    LeadTask,
    Proposal,
    ProposalSpace,
)
from app.models.file import StoredFile
from app.models.invoice import (
    DepositAdjustment,
    Invoice,
    InvoiceAllocation,
    InvoiceLine,
    InvoiceSeries,
    Payment,
    PaymentAllocation,
)
from app.models.layout import Layout
from app.models.meta import MetaLeadEvent, MetaLeadForm
from app.models.notification import Notification
from app.models.payment_hold import PaymentHold
from app.models.pricing import BillingProfile, PricingRule
from app.models.property import Property
from app.models.reimbursement import (
    ReimbursementExpense,
    ReimbursementExpenseType,
    ReimbursementTerm,
)
from app.models.space import Space
from app.models.tenant import Tenant, TenantDocument, TenantOccupancy
from app.models.user import AppUser

__all__ = [
    "AccessCredential",
    "AccessDevice",
    "AccessEvent",
    "PropertyMemberInfo",
    "TenantMember",
    "BookingDocument",
    "PaymentHold",
    "ActivityLog",
    "Allocation",
    "AllocationClaim",
    "Amenity",
    "AppUser",
    "Asset",
    "BillingProfile",
    "CompanyProfile",
    "InvoiceAllocation",
    "PropertyIssuer",
    "PropertyOwner",
    "SpaceAllocation",
    "AgreementPolicy",
    "BillingPolicy",
    "ContractDocument",
    "ReconciliationException",
    "ContractAddendum",
    "ContractSignedCopy",
    "ContractTemplate",
    "Booking",
    "Building",
    "Floor",
    "Layout",
    "Notification",
    "Account",
    "Invoice",
    "InvoiceLine",
    "InvoiceSeries",
    "Lead",
    "LeadImportBatch",
    "LeadInterest",
    "LeadNote",
    "LeadContact",
    "LeadTask",
    "MetaLeadEvent",
    "MetaLeadForm",
    "Proposal",
    "ProposalSpace",
    "DepositAdjustment",
    "Payment",
    "PaymentAllocation",
    "Property",
    "PricingRule",
    "PropertyAmenity",
    "ReimbursementExpense",
    "ReimbursementExpenseType",
    "ReimbursementTerm",
    "Space",
    "StoredFile",
    "Tenant",
    "TenantDocument",
    "TenantOccupancy",
]

# Codes for new properties, spaces and assets are generated (16 Nov 2026).
from app.models.codes import register as _register_codes  # noqa: E402

_register_codes()
