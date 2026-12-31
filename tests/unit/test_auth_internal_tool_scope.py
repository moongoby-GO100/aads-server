from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth as auth_router
from app.auth import get_current_user
from app.core import credential_vault

PATH = "/api/v1/auth/login/e2e-inject"
PARAMS = {"credential_id": "sample-credential", "tenant_id": "sample-tenant"}


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(auth_router.router, prefix="/api/v1")
    return app


@pytest.fixture
def vault_lookup(monkeypatch):
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(credential_vault, "get_credential", lookup)
    return lookup


def test_request_without_login_is_unauthorized(api, vault_lookup):
    assert TestClient(api).get(PATH, params=PARAMS).status_code == 401
    vault_lookup.assert_not_awaited()


@pytest.mark.parametrize("user", [
    {"user_id": "user-a", "is_internal_admin": False, "tenant_role": "member"},
    {"user_id": "user-b", "is_internal_admin": False, "tenant_role": "owner"},
    {"user_id": "user-c", "is_admin": True, "tenant_role": "admin"},
])
def test_non_internal_admin_is_forbidden(api, vault_lookup, user):
    api.dependency_overrides[get_current_user] = lambda: user
    assert TestClient(api).get(PATH, params=PARAMS).status_code == 403
    vault_lookup.assert_not_awaited()


def test_internal_admin_reaches_lookup(api, vault_lookup):
    api.dependency_overrides[get_current_user] = lambda: {"user_id": "admin", "is_internal_admin": True}
    assert TestClient(api).get(PATH, params=PARAMS).status_code == 404
    vault_lookup.assert_awaited_once()
