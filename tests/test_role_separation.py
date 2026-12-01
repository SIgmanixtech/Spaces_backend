# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Admin and customer permissions never overlap, on every documented operation (security
review of 1 Dec 2026). New endpoints are covered as soon as they exist."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator

from fastapi.testclient import TestClient

from app.main import app
from tests.test_client_api import priya  # noqa: F401

METHODS = {"get", "post", "put", "patch", "delete"}
# Signing in and out, and who is signed in, are for every account.
SHARED = {"/auth/login", "/auth/refresh", "/auth/logout", "/auth/me"}


def operations(prefix: str) -> Iterator[tuple[str, str, str]]:
    """(method, path after the prefix, URL with made-up ids)"""
    for path, item in app.openapi()["paths"].items():
        if path.startswith(prefix):
            url = re.sub(r"\{[^}]+\}", str(uuid.UUID(int=0)), path)
            for method in sorted(METHODS & item.keys()):
                yield method.upper(), path[len(prefix) :], url


def test_a_customer_is_refused_by_every_admin_operation(priya: TestClient) -> None:
    allowed = []
    checked = 0
    for method, name, url in operations("/admin/api/v1"):
        if name in SHARED:
            continue
        checked += 1
        status = priya.request(method, url).status_code
        if status != 403:
            allowed.append((method, name, status))
    assert checked > 200
    assert allowed == []


def test_an_admin_is_refused_by_every_signed_in_customer_operation(
    client: TestClient, api: TestClient
) -> None:
    allowed = []
    checked = 0
    for method, name, url in operations("/client/api/v1"):
        if name in SHARED or client.request(method, url).status_code != 401:
            continue  # shared, public, or a sign-in step
        checked += 1
        status = api.request(method, url).status_code
        if status != 403:
            allowed.append((method, name, status))
    assert checked > 25
    assert allowed == []
