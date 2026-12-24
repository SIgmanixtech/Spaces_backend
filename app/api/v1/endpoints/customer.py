"""The signed-in customer's own account, bookings and contracts (role CUSTOMER).

No request names a tenant or customer: the account comes from the access token,
and any id that is not the customer's own answers 404.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.api.dependencies import (
    CurrentCustomer,
    DbSession,
    ListParams,
    SignedInCustomer,
    get_token_verifier,
)
from app.api.responses import NOT_FOUND, PROTECTED, VALIDATION_ERROR, _error
from app.api.v1.endpoints.agreements import agreement_read
from app.api.v1.endpoints.files import Storage, StorageFactory
from app.api.v1.endpoints.invoices import pdf_response
from app.core.errors import ForbiddenError, NotFoundError
from app.core.rate_limit import limit_message, limit_sign_in
from app.core.security import TokenVerifier
from app.models.agreement import BookingDocument, ContractDocument
from app.models.company import CompanyProfile
from app.models.enums import BookingStatus
from app.models.property import Property
from app.models.space import Space
from app.models.user import AppUser
from app.schemas.agreement import AgreementDetails, AgreementRead, DocumentRead, LinkRead
from app.schemas.auth import SessionRead
from app.schemas.booking_agreement import CustomerBookingAgreement
from app.schemas.client import (
    ContractFromBooking,
    CustomerBooking,
    CustomerBookingCancel,
    CustomerBookingCreate,
    CustomerBookingReschedule,
    CustomerContract,
    CustomerDashboard,
    CustomerGroupBookingCreate,
    CustomerPaymentDetails,
    CustomerProfile,
    CustomerProfileUpdate,
    CustomerRegistration,
    HoldExtensionRequest,
    OtpRequest,
    OtpResult,
    OtpVerify,
    PasswordRecovery,
    PhoneOtpRequest,
    PhoneOtpVerify,
    SetPassword,
)
from app.schemas.client_billing import CustomerDeposit, CustomerInvoice, CustomerPayment
from app.schemas.client_rentals import RentalEstimate, RentalRequestCreate, RentalRequestRead
from app.schemas.common import Page
from app.schemas.payment_hold import CheckoutStart, PaymentHoldRead
from app.services.agreements import AgreementService
from app.services.auth import (
    SupabaseAuthGateway,
    SupabaseSession,
    get_auth_gateway,
    open_session,
)
from app.services.booking_agreements import (
    CUSTOMER_STATUSES,
    LIFECYCLE,
    BookingAgreementService,
)
from app.services.catalogue import CatalogueService
from app.services.client_access import NOT_ACTIVATED, ClientAccessService
from app.services.customer_billing import CustomerBillingService
from app.services.customer_registration import CustomerRegistrationService
from app.services.customer_rentals import CustomerRentalService
from app.services.customers import (
    CustomerService,
    finish_code_sign_in,
    normalize_phone,
)
from app.services.payment_holds import PaymentHoldService
from app.services.rental_policy import Duration

# Mounted at /client (and at the older /customer) by the v1 router.
router = APIRouter(tags=["Client: customer"])
Gateway = Annotated[SupabaseAuthGateway, Depends(get_auth_gateway)]
Verifier = Annotated[TokenVerifier, Depends(get_token_verifier)]
HELD = {409: _error("The space is not free for that time, or has no price for that period.")}


@router.post(
    "/password-recovery", status_code=202, responses=VALIDATION_ERROR, summary="Reset password"
)
def password_recovery(request: Request, body: PasswordRecovery, gateway: Gateway) -> dict[str, str]:
    """Public. Sends a reset link if the address has an account; the answer is the same
    either way."""
    limit_message(request, str(body.email))
    gateway.recover(str(body.email))
    return {"message": "If an account uses that email, a reset link is on its way."}


@router.post(
    "/auth/set-password",
    response_model=SessionRead,
    responses={
        **VALIDATION_ERROR,
        401: _error("The link has expired or was already used."),
        403: _error("Not an invited tenant."),
    },
    summary="Set a password from an invitation or reset link",
)
def set_password(
    request: Request, body: SetPassword, session: DbSession, gateway: Gateway, verifier: Verifier
) -> SessionRead:
    """Public (the link's token is the proof). An invited tenant sets a password (the first
    time activates their client access); any active customer sets a new one from a reset
    link. Returns a session."""
    limit_sign_in(request, body.access_token)
    claims = verifier.verify(body.access_token)
    user = session.get(AppUser, claims.subject)
    if user is None:
        raise ForbiddenError(NOT_ACTIVATED)
    ClientAccessService(session, None, gateway).activate(
        user, body.access_token, body.password.get_secret_value()
    )
    expires_in = (
        max(0, int(claims.expires_at - datetime.now(UTC).timestamp()))
        if claims.expires_at
        else 3600
    )
    return open_session(
        session, verifier, SupabaseSession(body.access_token, body.refresh_token, expires_in)
    )


@router.get("/me", response_model=CustomerProfile, responses=PROTECTED, summary="My profile")
def my_profile(user: SignedInCustomer, session: DbSession) -> CustomerProfile:
    return CustomerService(session, user).profile()


@router.patch("/me", response_model=CustomerProfile, responses=PROTECTED, summary="Update profile")
def update_profile(
    user: SignedInCustomer, session: DbSession, body: CustomerProfileUpdate
) -> CustomerProfile:
    return CustomerService(session, user).update_profile(body.model_dump(exclude_unset=True))


@router.get(
    "/bookings", response_model=Page[CustomerBooking], responses=PROTECTED, summary="My bookings"
)
def my_bookings(
    user: SignedInCustomer,
    session: DbSession,
    query: ListParams,
    status: BookingStatus | None = None,
) -> Page[CustomerBooking]:
    items, total = CustomerService(session, user).bookings(query, status)
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.post(
    "/bookings",
    response_model=CustomerBooking,
    status_code=201,
    responses={**PROTECTED, **NOT_FOUND, **HELD},
    summary="Book a space",
)
def book(
    user: SignedInCustomer,
    session: DbSession,
    storage: StorageFactory,
    body: CustomerBookingCreate,
) -> CustomerBooking:
    """Re-prices and re-checks availability on the server. The booking is PENDING until
    the property team confirms it. The time range must be whole billing periods."""
    return CustomerService(session, user).book(
        CatalogueService(session, storage),
        space_id=body.space_id,
        billing_period=body.billing_period,
        start_at=body.start_at,
        end_at=body.end_at,
        notes=body.notes,
    )


@router.post(
    "/bookings/group",
    response_model=list[CustomerBooking],
    status_code=201,
    responses={**PROTECTED, **NOT_FOUND, **HELD},
    summary="Book several spaces (e.g. 5 seats) for the same time",
)
def book_group(
    user: SignedInCustomer,
    session: DbSession,
    storage: StorageFactory,
    body: CustomerGroupBookingCreate,
) -> list[CustomerBooking]:
    """All of them are booked, or none is (409 names the space that is not free). They
    share a group id; requesting a contract for one of them covers all of them."""
    return CustomerService(session, user).book_group(
        CatalogueService(session, storage),
        space_ids=body.space_ids,
        billing_period=body.billing_period,
        start_at=body.start_at,
        end_at=body.end_at,
        notes=body.notes,
    )


@router.get(
    "/bookings/{booking_id}",
    response_model=CustomerBooking,
    responses={**PROTECTED, **NOT_FOUND},
    summary="One of my bookings",
)
def my_booking(
    user: SignedInCustomer, session: DbSession, booking_id: uuid.UUID
) -> CustomerBooking:
    return CustomerService(session, user).booking(booking_id)


@router.get(
    "/bookings/{booking_id}/payment-details",
    response_model=CustomerPaymentDetails | None,
    responses={**PROTECTED, **NOT_FOUND},
    summary="Bank and UPI details to pay for my booking",
)
def my_booking_payment_details(
    user: SignedInCustomer, session: DbSession, booking_id: uuid.UUID
) -> CustomerPaymentDetails | None:
    """The company that bills the space, as on its invoices: the space's default issuer,
    else the property's company. None when the booking is cancelled, or when no bank account
    or UPI id is recorded (the property team then shares the details)."""
    booking = CustomerService(session, user).own_booking(booking_id)
    if booking.status == BookingStatus.CANCELLED.value:
        return None
    space = session.get(Space, booking.space_id)
    prop = session.get(Property, booking.property_id)
    profile_id = (space.default_issuer_id if space else None) or (
        prop.company_profile_id if prop else None
    )
    profile = session.get(CompanyProfile, profile_id) if profile_id else None
    if profile is None or not (profile.bank_account_number or profile.upi_id):
        return None
    return CustomerPaymentDetails(
        payee=profile.legal_name,
        bank_name=profile.bank_name,
        bank_account_name=profile.bank_account_name or profile.legal_name,
        bank_account_number=profile.bank_account_number,
        bank_ifsc=profile.bank_ifsc,
        bank_branch=profile.bank_branch,
        upi_id=profile.upi_id,
        reference=booking.reference,
    )


@router.get(
    "/bookings/{booking_id}/agreement",
    response_model=CustomerBookingAgreement | None,
    responses={**PROTECTED, **NOT_FOUND},
    summary="My booking's agreement, once the property team has approved it",
)
def my_booking_agreement(
    user: SignedInCustomer, session: DbSession, booking_id: uuid.UUID
) -> CustomerBookingAgreement | None:
    booking = CustomerService(session, user).own_booking(booking_id)
    shown = [
        d
        for d in BookingAgreementService(session, user).documents(booking.id)
        if d.status in CUSTOMER_STATUSES
    ]
    if not shown:
        return None
    doc = shown[0]  # newest first
    return CustomerBookingAgreement(
        document_id=doc.id,
        reference=doc.reference,
        status=doc.status,
        lifecycle=LIFECYCLE.get(doc.status, doc.status),
        generated_on=doc.generated_on,
        signed_on=doc.signed_on,
        has_signed_copy=doc.signed_object_path is not None,
    )


@router.get(
    "/booking-documents/{document_id}/download",
    response_model=LinkRead,
    responses={**PROTECTED, **NOT_FOUND},
    summary="A short-lived link to my booking agreement (DOCX) or its signed copy (PDF)",
)
def download_my_booking_agreement(
    user: SignedInCustomer,
    session: DbSession,
    storage: Storage,
    document_id: uuid.UUID,
    signed: bool = False,
) -> LinkRead:
    document = session.get(BookingDocument, document_id)
    if document is None or document.status not in CUSTOMER_STATUSES:
        raise NotFoundError("Document not found.")
    # Raises 404 unless the booking is this customer's.
    CustomerService(session, user).own_booking(document.booking_id)
    url = BookingAgreementService(session, user, storage).link(document_id, signed=signed)
    return LinkRead(url=url, expires_in=300)


@router.post(
    "/bookings/{booking_id}/reschedule",
    response_model=CustomerBooking,
    responses={**PROTECTED, **NOT_FOUND, **HELD},
    summary="Move one of my bookings",
)
def reschedule_booking(
    user: SignedInCustomer,
    session: DbSession,
    storage: StorageFactory,
    booking_id: uuid.UUID,
    body: CustomerBookingReschedule,
) -> CustomerBooking:
    """Pending or confirmed bookings that have not started. The new time is re-priced and
    re-checked on the server, and the booking waits for the property team to confirm it."""
    return CustomerService(session, user).reschedule(
        CatalogueService(session, storage),
        booking_id,
        billing_period=body.billing_period,
        start_at=body.start_at,
        end_at=body.end_at,
    )


@router.post(
    "/bookings/{booking_id}/cancel",
    response_model=CustomerBooking,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("The booking cannot be cancelled now.")},
    summary="Cancel one of my bookings",
)
def cancel_booking(
    user: SignedInCustomer,
    session: DbSession,
    booking_id: uuid.UUID,
    body: CustomerBookingCancel | None = None,
) -> CustomerBooking:
    """Pending or confirmed bookings that have not started yet."""
    return CustomerService(session, user).cancel(booking_id, body.reason if body else None)


@router.post(
    "/otp/request", status_code=202, responses=VALIDATION_ERROR, summary="Email a sign-in code"
)
def request_otp(request: Request, body: OtpRequest, gateway: Gateway) -> dict[str, str]:
    """Public. Emails a one-time sign-in code (its length is a Supabase setting). Only existing
    accounts get one; an unknown address gets the same answer and nothing is sent."""
    limit_message(request, str(body.email))
    gateway.send_otp(str(body.email).strip().lower())
    if getattr(gateway, "test_mode", False):
        return {
            "message": "Test mode: no code is sent. Enter the test code you were given.",
            "test_mode": "true",
        }
    return {"message": "A sign-in code is on its way. It is valid for a few minutes."}


@router.post(
    "/otp/verify",
    response_model=OtpResult,
    responses={**VALIDATION_ERROR, 401: _error("The code is wrong or has expired.")},
    summary="Check an emailed sign-in code",
)
def verify_otp(
    request: Request, body: OtpVerify, session: DbSession, gateway: Gateway, verifier: Verifier
) -> OtpResult:
    """Public. SIGNED_IN with a session, or REGISTRATION_REQUIRED for a new customer, who
    then completes /customer/onboarding."""
    limit_sign_in(request, str(body.email))
    supabase_session = gateway.verify_otp(str(body.email).strip().lower(), body.code)
    return finish_code_sign_in(session, verifier, supabase_session)


@router.post(
    "/phone-otp/request",
    status_code=202,
    responses={**VALIDATION_ERROR, 503: _error("SMS sign-in is not configured.")},
    summary="Text a sign-in code to a mobile number",
)
def request_phone_otp(request: Request, body: PhoneOtpRequest, gateway: Gateway) -> dict[str, str]:
    """Public. The answer is the same whether or not the number has an account."""
    phone = normalize_phone(body.phone)
    limit_message(request, phone)
    gateway.send_phone_otp(phone)
    if getattr(gateway, "test_mode", False):
        return {
            "message": "Test mode: no code is sent. Enter the test code you were given.",
            "test_mode": "true",
        }
    return {"message": "A sign-in code is on its way by SMS. It is valid for a few minutes."}


@router.post(
    "/phone-otp/verify",
    response_model=OtpResult,
    responses={**VALIDATION_ERROR, 401: _error("The code is wrong or has expired.")},
    summary="Check a texted sign-in code",
)
def verify_phone_otp(
    request: Request, body: PhoneOtpVerify, session: DbSession, gateway: Gateway, verifier: Verifier
) -> OtpResult:
    phone = normalize_phone(body.phone)
    limit_sign_in(request, phone)
    supabase_session = gateway.verify_phone_otp(phone, body.code)
    return finish_code_sign_in(session, verifier, supabase_session)


@router.post(
    "/bookings/{booking_id}/contract",
    response_model=CustomerContract,
    status_code=201,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("The booking or space cannot be contracted.")},
    summary="Turn a reservation into a contract request",
)
def contract_from_booking(
    user: CurrentCustomer, session: DbSession, booking_id: uuid.UUID, body: ContractFromBooking
) -> CustomerContract:
    """The booking is replaced by a contract request that holds the space for its dates, so
    no other customer can take it. If the property team rejects it, the space is free again."""
    return CustomerService(session, user).request_contract(
        booking_id, body.start_date, body.months, body.notes
    )


@router.post(
    "/contracts/{contract_id}/withdraw",
    response_model=CustomerContract,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("The contract is no longer a request.")},
    summary="Withdraw my contract request",
)
def withdraw_contract(
    user: CurrentCustomer, session: DbSession, contract_id: uuid.UUID
) -> CustomerContract:
    return CustomerService(session, user).withdraw_contract(contract_id)


@router.post(
    "/contracts/{contract_id}/hold-extension",
    response_model=CustomerContract,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("The request no longer holds its space.")},
    summary="Ask for my contract request to be held longer",
)
def ask_hold_extension(
    user: CurrentCustomer, session: DbSession, contract_id: uuid.UUID, body: HoldExtensionRequest
) -> CustomerContract:
    """The property team approves (the hold moves) or declines (it stays). Until then
    the request keeps its current hold date."""
    return CustomerService(session, user).ask_hold_extension(contract_id, body.until, body.reason)


@router.get(
    "/contracts/{contract_id}/agreement",
    response_model=AgreementRead,
    responses={**PROTECTED, **NOT_FOUND},
    summary="My contract's agreement: what is needed and its documents",
)
def my_agreement(
    user: CurrentCustomer, session: DbSession, contract_id: uuid.UUID
) -> AgreementRead:
    contract = CustomerService(session, user).own_contract(contract_id)
    return agreement_read(AgreementService(session, user), contract)


@router.put(
    "/contracts/{contract_id}/agreement/details",
    response_model=AgreementRead,
    responses={**PROTECTED, **NOT_FOUND, **VALIDATION_ERROR},
    summary="Save the details my agreement needs",
)
def save_agreement_details(
    user: CurrentCustomer, session: DbSession, contract_id: uuid.UUID, body: AgreementDetails
) -> AgreementRead:
    """Only customer fields are accepted; prices, dates, type and template are not."""
    contract = CustomerService(session, user).own_contract(contract_id)
    service = AgreementService(session, user)
    service.save_details(contract, body.values)
    return agreement_read(service, contract)


@router.post(
    "/contracts/{contract_id}/agreement/documents",
    response_model=DocumentRead,
    status_code=201,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("Not ready to generate; says why.")},
    summary="Generate my agreement document",
)
def generate_my_agreement(
    user: CurrentCustomer, session: DbSession, storage: Storage, contract_id: uuid.UUID
) -> DocumentRead:
    contract = CustomerService(session, user).own_contract(contract_id)
    return DocumentRead.model_validate(AgreementService(session, user, storage).generate(contract))


@router.get(
    "/contract-documents/{document_id}/download",
    response_model=LinkRead,
    responses={**PROTECTED, **NOT_FOUND},
    summary="A short-lived link to one of my agreement documents",
)
def download_my_agreement(
    user: CurrentCustomer, session: DbSession, storage: Storage, document_id: uuid.UUID
) -> LinkRead:
    document = session.get(ContractDocument, document_id)
    if document is None:
        raise NotFoundError("Document not found.")
    # Raises 404 unless the document's contract is this customer's.
    CustomerService(session, user).own_contract(document.contract_id)
    return LinkRead(
        url=AgreementService(session, user, storage).document_link(document), expires_in=300
    )


@router.get(
    "/dashboard", response_model=CustomerDashboard, responses=PROTECTED, summary="My dashboard"
)
def my_dashboard(user: SignedInCustomer, session: DbSession) -> CustomerDashboard:
    """Upcoming bookings with their status, active leases with the next rent date, and what
    recently happened to the customer's bookings and leases."""
    return CustomerService(session, user).dashboard()


@router.get(
    "/contracts", response_model=list[CustomerContract], responses=PROTECTED, summary="My contracts"
)
def my_contracts(user: CurrentCustomer, session: DbSession) -> list[CustomerContract]:
    """Read-only: contracts are drafted, activated and ended by the property team."""
    return CustomerService(session, user).contracts()


@router.get(
    "/contracts/{contract_id}",
    response_model=CustomerContract,
    responses={**PROTECTED, **NOT_FOUND},
    summary="One of my contracts",
)
def my_contract(
    user: CurrentCustomer, session: DbSession, contract_id: uuid.UUID
) -> CustomerContract:
    return CustomerService(session, user).contract(contract_id)


# --- invoices, payments and deposits (read-only) ------------------------------------------


def _billing(user: AppUser, session: Session) -> CustomerBillingService:
    return CustomerBillingService(session, user, CustomerService(session, user)._own_tenant())


@router.get(
    "/invoices",
    response_model=list[CustomerInvoice],
    responses=PROTECTED,
    summary="My invoices",
)
def my_invoices(user: CurrentCustomer, session: DbSession) -> list[CustomerInvoice]:
    """Issued (and cancelled) invoices only, newest first. Paid amounts count verified
    payments only; recorded payments show as awaiting verification."""
    return _billing(user, session).invoices()


@router.get(
    "/invoices/{invoice_id}",
    response_model=CustomerInvoice,
    responses={**PROTECTED, **NOT_FOUND},
    summary="One of my invoices, with its payments",
)
def my_invoice(user: CurrentCustomer, session: DbSession, invoice_id: uuid.UUID) -> CustomerInvoice:
    return _billing(user, session).invoice(invoice_id)


@router.get(
    "/invoices/{invoice_id}/pdf",
    response_class=Response,
    responses={
        **PROTECTED,
        **NOT_FOUND,
        200: {"content": {"application/pdf": {}}},
        409: _error("The PDF is not ready yet."),
    },
    summary="One of my issued invoices as a PDF",
)
def my_invoice_pdf(
    user: CurrentCustomer, session: DbSession, storage: StorageFactory, invoice_id: uuid.UUID
) -> Response:
    """Only the customer's own ISSUED invoices; 404 for any other."""
    return pdf_response(*_billing(user, session).pdf(invoice_id, storage))


@router.get(
    "/payments",
    response_model=list[CustomerPayment],
    responses=PROTECTED,
    summary="My payment history",
)
def my_payments(user: CurrentCustomer, session: DbSession) -> list[CustomerPayment]:
    """Every payment recorded against my issued invoices, with its status."""
    return _billing(user, session).payments()


@router.get(
    "/deposits",
    response_model=list[CustomerDeposit],
    responses=PROTECTED,
    summary="Security deposits in my contracts",
)
def my_deposits(user: CurrentCustomer, session: DbSession) -> list[CustomerDeposit]:
    """The deposit agreed in each approved contract (what was agreed, not a receipt)."""
    return _billing(user, session).deposits()


# --- long-term rental requests (become CRM leads) ----------------------------------------


def _rentals(user: AppUser, session: Session) -> CustomerRentalService:
    # A self-registered customer has no tenant: their enquiry is still theirs (created_by).
    return CustomerRentalService(session, user, CustomerService(session, user).tenant())


@router.post(
    "/rental-requests/estimate",
    response_model=RentalEstimate,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("Not offered for this space.")},
    summary="Estimate a long-term rental",
)
def estimate_rental(
    user: SignedInCustomer, session: DbSession, body: RentalRequestCreate
) -> RentalEstimate:
    """At the space's monthly price × months, with its availability. Holds nothing."""
    return _rentals(user, session).estimate(
        body.space_id, Duration(body.duration), body.start_date, body.count
    )


@router.post(
    "/rental-requests",
    response_model=RentalRequestRead,
    status_code=201,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("Not offered, taken, or already asked.")},
    summary="Ask for a long-term rental (monthly, quarterly, half-yearly, yearly)",
)
def request_rental(
    user: SignedInCustomer, session: DbSession, body: RentalRequestCreate
) -> RentalRequestRead:
    """Becomes a lead for the property team (CRM). Nothing is held or signed; a contract is
    prepared only after the property team reaches Space Selected."""
    return _rentals(user, session).request(
        body.space_id, Duration(body.duration), body.start_date, body.count, body.notes
    )


@router.get(
    "/rental-requests",
    response_model=list[RentalRequestRead],
    responses=PROTECTED,
    summary="My long-term rental requests",
)
def my_rental_requests(user: SignedInCustomer, session: DbSession) -> list[RentalRequestRead]:
    return _rentals(user, session).list()


# --- checkout holds (online payment; off until a gateway is approved) ---------------------


@router.post(
    "/checkout-holds",
    response_model=PaymentHoldRead,
    status_code=201,
    responses={**PROTECTED, **NOT_FOUND, 409: _error("Taken, not offered, or payments off.")},
    summary="Start checkout: hold the space for 10 minutes",
)
def start_checkout(
    user: CurrentCustomer, session: DbSession, body: CheckoutStart
) -> PaymentHoldRead:
    tenant = CustomerService(session, user)._own_tenant()
    hold = PaymentHoldService(session, user).start(
        tenant,
        space_id=body.space_id,
        billing_period=body.billing_period,
        start_at=body.start_at,
        end_at=body.end_at,
        notes=body.notes,
    )
    return PaymentHoldRead.model_validate(hold)


@router.get(
    "/checkout-holds/{hold_id}",
    response_model=PaymentHoldRead,
    responses={**PROTECTED, **NOT_FOUND},
    summary="My checkout hold",
)
def my_checkout(user: CurrentCustomer, session: DbSession, hold_id: uuid.UUID) -> PaymentHoldRead:
    tenant = CustomerService(session, user)._own_tenant()
    return PaymentHoldRead.model_validate(PaymentHoldService(session, user).get(tenant, hold_id))


@router.post(
    "/checkout-holds/{hold_id}/cancel",
    response_model=PaymentHoldRead,
    responses={**PROTECTED, **NOT_FOUND},
    summary="Cancel my checkout and release the space",
)
def cancel_checkout(
    user: CurrentCustomer, session: DbSession, hold_id: uuid.UUID
) -> PaymentHoldRead:
    tenant = CustomerService(session, user)._own_tenant()
    return PaymentHoldRead.model_validate(PaymentHoldService(session, user).cancel(tenant, hold_id))


# --- self-registration (12 Nov 2026) --------------------------------------------------------


@router.post(
    "/auth/register",
    status_code=202,
    responses={**VALIDATION_ERROR, 403: _error("Registration is closed.")},
    summary="Create a customer account",
)
def register(
    request: Request, body: CustomerRegistration, session: DbSession, gateway: Gateway
) -> dict[str, str]:
    """Creates a CUSTOMER sign-in only: never a tenant, never another role. Supabase emails a
    confirmation link; the customer signs in after confirming. The same answer is given
    whether or not the email was already registered, so addresses cannot be probed."""
    limit_message(request, str(body.email))
    CustomerRegistrationService(session, gateway).register(
        body.full_name, str(body.email), body.phone, body.password
    )
    return {
        "detail": "Check your email for a link to confirm your account, then sign in. If you "
        "already have an account, sign in or reset your password."
    }
