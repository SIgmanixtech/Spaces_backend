"""Run the real API against the disposable test database for end-to-end tests.

    python -m tests.e2e_server            # serves http://127.0.0.1:8001

Everything is the production application except sign-in: Supabase Auth is
replaced by a stand-in that accepts one fixed test account and signs tokens
with a throwaway key, so a client can log in without a real password.

It refuses to start unless TEST_DATABASE_URL names the local database spaces_test
(tests/db_guard.py). On start it migrates that database and EMPTIES every table.
"""

import os
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dotenv import dotenv_values

from tests.db_guard import TEST_DATABASE_NAME, refuse_unless_test_database

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PORT = int(os.environ.get("E2E_PORT", "8001"))
E2E_EMAIL = "e2e-admin@example.com"
# LOCAL DEMO ONLY: the stand-in accepts this code for any requested mobile number or email.
# Production codes are sent and verified by Supabase Auth; the application never accepts a
# fixed code.
DEMO_OTP = "000000"
E2E_PASSWORD = "e2e-only-password"
ISSUER = "http://supabase.test/auth/v1"
AUDIENCE = "authenticated"

_local_env = dotenv_values(BACKEND_ROOT / ".env")
_url = os.environ.get("TEST_DATABASE_URL") or _local_env.get("TEST_DATABASE_URL")
if not _url:
    sys.exit("TEST_DATABASE_URL is not configured.")
# Same checks as the test suite, before the app is imported or anything connects: only
# the local disposable spaces_test, never the application database, Supabase, a pooler,
# a remote host or an address hiding its host or database in the options.
_refusal = refuse_unless_test_database(
    _url, {os.environ.get("DATABASE_URL"), _local_env.get("DATABASE_URL")}
)
if _refusal:
    sys.exit(f"Refusing to start the e2e server. {_refusal}")

os.environ.update(
    {
        "APP_ENV": "test",
        "LOG_LEVEL": "WARNING",
        "RATE_LIMITS_ENABLED": "false",
        "DATABASE_URL": _url,
        "SUPABASE_URL": "http://supabase.test",
        "CORS_ALLOWED_ORIGINS": "http://localhost:8080,http://localhost:8081,http://localhost:5173",
        # Uploads go to a throwaway folder, never to Supabase Storage.
        "STORAGE_BACKEND": "local",
        "LOCAL_STORAGE_DIR": tempfile.mkdtemp(prefix="sigmanix-e2e-uploads-"),
    }
)

import jwt  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.api.dependencies import get_token_verifier  # noqa: E402
from app.core.errors import UnauthorizedError  # noqa: E402
from app.core.security import TokenVerifier  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import get_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.models.tenant import Tenant  # noqa: E402
from app.models.user import AppUser  # noqa: E402
from app.services.auth import Invitation, SupabaseSession, get_auth_gateway  # noqa: E402
from app.services.reimbursements import seed_expense_types  # noqa: E402

ADMIN_ID = uuid.uuid4()
# Tenants already invited and activated, as the property team would leave them (there is
# no public registration). They sign in with E2E_PASSWORD, or with DEMO_OTP.
E2E_CUSTOMERS = {
    "priya-e2e@example.com": (uuid.uuid4(), "Priya Nair"),
    "ravi-e2e@example.com": (uuid.uuid4(), "Ravi Kumar"),
}
_key = ec.generate_private_key(ec.SECP256R1())


class StandInAuth:
    """Issues genuinely signed, short-lived tokens. Knows the fixed admin account and
    any customer who signs up while the server runs (as Supabase would, with email
    confirmation switched off)."""

    def __init__(self) -> None:
        self.accounts: dict[str, tuple[uuid.UUID, str]] = {E2E_EMAIL: (ADMIN_ID, E2E_PASSWORD)}
        for email, (user_id, _name) in E2E_CUSTOMERS.items():
            self.accounts[email] = (user_id, E2E_PASSWORD)
        self.refresh_tokens: dict[str, tuple[uuid.UUID, str | None, str | None]] = {}
        self.code_users: dict[str, uuid.UUID] = {}
        self.code_users_pending: set[str] = set()

    def create_user(self, email: str, password: str, full_name: str) -> str:
        """An administrator adds a team member (22 Dec 2026): they sign in with this password.
        Returns the user id, as Supabase does."""
        user_id = uuid.uuid4()
        self.accounts[email.lower()] = (user_id, password)
        return str(user_id)

    def _issue(
        self, user_id: uuid.UUID = ADMIN_ID, email: str | None = E2E_EMAIL, phone: str | None = None
    ) -> SupabaseSession:
        now = datetime.now(UTC)
        token = jwt.encode(
            {
                "sub": str(user_id),
                "iss": ISSUER,
                "aud": AUDIENCE,
                "iat": now,
                "exp": now + timedelta(minutes=30),
                "email": email,
                "phone": phone.lstrip("+") if phone else None,
                "jti": uuid.uuid4().hex,
            },
            _key,
            algorithm="ES256",
        )
        refresh = uuid.uuid4().hex
        self.refresh_tokens[refresh] = (user_id, email, phone)
        return SupabaseSession(access_token=token, refresh_token=refresh, expires_in=1800)

    def sign_in(self, email: str, password: str) -> SupabaseSession:
        account = self.accounts.get(email.lower())
        if account is None or account[1] != password:
            raise UnauthorizedError("Incorrect email or password.")
        return self._issue(account[0], email.lower())

    def recover(self, email: str) -> None:
        return None

    # --- one-time codes (local demo: DEMO_OTP, see above) ----------------------------------

    def _code_user(self, contact: str) -> uuid.UUID:
        if contact.lower() in self.accounts:
            return self.accounts[contact.lower()][0]
        return self.code_users.setdefault(contact, uuid.uuid4())

    def send_phone_otp(self, phone: str) -> None:
        self.code_users_pending.add(phone)

    def verify_phone_otp(self, phone: str, code: str) -> SupabaseSession:
        if code != DEMO_OTP or phone not in self.code_users_pending:
            raise UnauthorizedError("That code is wrong or has expired. Ask for a new one.")
        return self._issue(self._code_user(phone), None, phone)

    def send_otp(self, email: str) -> None:
        self.code_users_pending.add(email)

    def verify_otp(self, email: str, code: str) -> SupabaseSession:
        if code != DEMO_OTP or email not in self.code_users_pending:
            raise UnauthorizedError("That code is wrong or has expired. Ask for a new one.")
        return self._issue(self._code_user(email), email)

    # --- client app invitations (local stand-in for Supabase's admin API) -------------

    def _account(self, email: str) -> uuid.UUID:
        email = email.lower()
        if email not in self.accounts:
            self.accounts[email] = (uuid.uuid4(), "")  # invited: no password yet
        return self.accounts[email][0]

    def invite(self, email: str, full_name: str) -> Invitation:
        return self.invitation_link(email, full_name)  # no email here: always a link

    def invitation_link(self, email: str, full_name: str) -> Invitation:
        user_id = self._account(email)
        session = self._issue(user_id, email.lower())
        link = (
            "http://localhost:5173/set-password#access_token="
            f"{session.access_token}&refresh_token={session.refresh_token}&type=invite"
        )
        return Invitation(str(user_id), email_requested=False, link=link)

    def set_password(self, access_token: str, password: str) -> None:
        claims = jwt.decode(access_token, options={"verify_signature": False})
        for email, (user_id, _) in self.accounts.items():
            if str(user_id) == claims["sub"]:
                self.accounts[email] = (user_id, password)
                return
        raise UnauthorizedError("This link has expired or was already used. Ask for a new one.")

    def refresh(self, refresh_token: str) -> SupabaseSession:
        owner = self.refresh_tokens.pop(refresh_token, None)  # single use, as with Supabase
        if owner is None:
            raise UnauthorizedError("The session has expired. Sign in again.")
        return self._issue(*owner)

    def sign_out(self, access_token: str) -> None:
        self.refresh_tokens.clear()


def prepare_database() -> None:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    command.upgrade(config, "head")
    with get_session_factory()() as session:
        tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
        session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        seed_expense_types(session)  # reference data the migrations seed
        session.add(AppUser(id=ADMIN_ID, email=E2E_EMAIL, role=UserRole.ADMIN))
        now = datetime.now(UTC)
        for email, (user_id, name) in E2E_CUSTOMERS.items():
            session.add(AppUser(id=user_id, email=email, full_name=name, role=UserRole.CUSTOMER))
            session.flush()
            session.add(
                Tenant(
                    name=name,
                    email=email,
                    user_id=user_id,
                    client_invited_at=now,
                    client_activated_at=now,
                )
            )
        session.commit()


def main() -> None:
    prepare_database()
    stand_in = StandInAuth()
    public_key = _key.public_key()
    app.dependency_overrides[get_auth_gateway] = lambda: stand_in
    app.dependency_overrides[get_token_verifier] = lambda: TokenVerifier(
        issuer=ISSUER, audience=AUDIENCE, key_resolver=lambda _token: public_key
    )
    print(f"E2E API on http://127.0.0.1:{PORT}/api/v1 (database: {TEST_DATABASE_NAME})", flush=True)
    print(f"LOCAL DEMO sign-in code for the activated test tenants: {DEMO_OTP}", flush=True)
    print(
        f"Activated test tenants: {', '.join(E2E_CUSTOMERS)} (password as the admin's)", flush=True
    )
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
