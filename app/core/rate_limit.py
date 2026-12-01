"""Limits on the requests anyone can make without signing in (security review, 1 Dec 2026).

Strict per account from one address, and wide per address: people in one office or
building share an address, and one of them must not block the others.

Counts are kept in this process's memory. That suits one running copy of the app; with
several, each counts on its own, and a restart clears them. Supabase Auth has limits of
its own as well. Accounts are kept only as salted hashes.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request

from app.core.config import get_settings
from app.core.errors import TooManyRequestsError


@dataclass(frozen=True)
class Limit:
    name: str
    count: int
    seconds: int


MINUTE = 60
# Checking a password or a code.
SIGN_IN_ACCOUNT = Limit("sign-in-account", 10, 15 * MINUTE)
SIGN_IN_ADDRESS = Limit("sign-in-address", 100, 15 * MINUTE)
# Sending an email or SMS: codes, reset links, new accounts.
MESSAGE_ACCOUNT = Limit("message-account", 5, 15 * MINUTE)
MESSAGE_ADDRESS = Limit("message-address", 30, 15 * MINUTE)
# Sentence search may call a paid AI service.
SEARCH_ADDRESS = Limit("search-address", 30, MINUTE)
PUBLIC_ADDRESS = Limit("public-address", 300, MINUTE)

MAX_KEYS = 50_000


class RateLimiter:
    """A sliding window per key. A refused request is not counted, so waiting always helps."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], tuple[int, deque[float]]] = {}
        self._salt = secrets.token_bytes(16)

    def check(self, *checks: tuple[Limit, str]) -> None:
        """Count one request against every limit, or refuse it and count it against none."""
        with self._lock:
            now = self._clock()
            found: list[tuple[Limit, tuple[str, str], deque[float]]] = []
            wait = 0.0
            for limit, who in checks:
                key = (limit.name, self._hash(who))
                _, hits = self._hits.get(key, (limit.seconds, deque()))
                while hits and hits[0] <= now - limit.seconds:
                    hits.popleft()
                if len(hits) >= limit.count:
                    wait = max(wait, hits[0] + limit.seconds - now)
                found.append((limit, key, hits))
            if wait > 0:
                raise TooManyRequestsError(max(1, math.ceil(wait)))
            for limit, key, hits in found:
                hits.append(now)
                # Put back last, so the first keys are the ones used least recently.
                self._hits.pop(key, None)
                self._hits[key] = (limit.seconds, hits)
            if len(self._hits) > MAX_KEYS:
                self._forget(now)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    def _hash(self, value: str) -> str:
        return hashlib.sha256(self._salt + value.encode()).hexdigest()

    def _forget(self, now: float) -> None:
        for key in [
            k for k, (span, hits) in self._hits.items() if not hits or hits[-1] <= now - span
        ]:
            del self._hits[key]
        while len(self._hits) > MAX_KEYS:  # still too many: the least recently used go first
            del self._hits[next(iter(self._hits))]


limiter = RateLimiter()


def client_address(request: Request, *, behind_proxy: bool) -> str:
    """Who is calling. In production Railway's edge sets X-Real-IP and replaces one sent by
    the caller; X-Forwarded-For is not used, because its first entry may be the caller's own
    claim. Elsewhere only the connection itself is trusted. One IPv6 home network counts as
    one address."""
    peer = request.client.host if request.client else "unknown"
    value = (request.headers.get("x-real-ip") or "").strip() if behind_proxy else ""
    for candidate in (value, peer):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            return str(ipaddress.ip_network((address, 64), strict=False))
        return str(address)
    return peer


def _address(request: Request) -> str | None:
    settings = get_settings()
    if not settings.rate_limits_enabled:
        return None
    return client_address(request, behind_proxy=settings.is_production)


def _limit(request: Request, account: str, per_account: Limit, per_address: Limit) -> None:
    address = _address(request)
    if address is not None:
        who = f"{address}|{account.strip().casefold()}"
        limiter.check((per_account, who), (per_address, address))


def limit_sign_in(request: Request, account: str) -> None:
    _limit(request, account, SIGN_IN_ACCOUNT, SIGN_IN_ADDRESS)


def limit_message(request: Request, account: str) -> None:
    _limit(request, account, MESSAGE_ACCOUNT, MESSAGE_ADDRESS)


def limit_public(request: Request) -> None:
    address = _address(request)
    if address is not None:
        limiter.check((PUBLIC_ADDRESS, address))


def limit_search(request: Request) -> None:
    address = _address(request)
    if address is not None:
        limiter.check((SEARCH_ADDRESS, address))
