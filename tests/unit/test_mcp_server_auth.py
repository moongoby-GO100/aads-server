"""MCP authentication and operation exposure boundaries."""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("JWT_SECRET_KEY", "unit-test-secret-key-that-is-long-enough")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import mcp_server


def test_mcp_requires_authentication():
    import app.main as main_module

    client = TestClient(main_module.app, raise_server_exceptions=False, follow_redirects=False)
    response = client.get("/mcp")
    assert response.status_code == 401


def test_valid_jwt_passes_mcp_middleware():
    import app.main as main_module
    from app import auth

    # Exercise the actual middleware with a deterministic downstream endpoint.
    app = FastAPI()
    app.middleware("http")(main_module.jwt_auth_middleware)

    @app.get("/mcp")
    async def endpoint():
        return {"reached": True}

    token = auth.create_token("1", "test@example.test")
    response = TestClient(app).get("/mcp", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == {"reached": True}


def test_setup_passes_allowlist_and_blocks_sensitive_paths(monkeypatch):
    app = FastAPI()

    async def endpoint():
        return {}

    app.add_api_route("/safe", endpoint, operation_id="health_check")
    blocked = {
        "get_health_check": "/api/v1/admin/private",
        "get_infra_check": "/api/v1/auth/private",
        "get_project_docs": "/api/v1/debug/private",
        "post_submit_directive": "/api/v1/stream/private",
    }
    for operation_id, path in blocked.items():
        app.add_api_route(path, endpoint, operation_id=operation_id)
    app.add_api_route("/other", endpoint, operation_id="get_health_check")
    app.add_api_route("/not-allowed", endpoint, operation_id="unlisted_operation")

    factory = MagicMock()
    logger = MagicMock()
    monkeypatch.setenv("MCP_ENABLED", "true")
    monkeypatch.setitem(sys.modules, "fastapi_mcp", SimpleNamespace(FastApiMCP=factory))
    monkeypatch.setattr(mcp_server, "logger", logger)
    mcp_server.setup_mcp(app)

    included = factory.call_args.kwargs["include_operations"]
    assert included == [op for op in mcp_server._EXPOSED_OPERATIONS if op not in blocked]
    assert "health_check" in included
    assert "unlisted_operation" not in included
    factory.return_value.mount.assert_called_once_with()
    logger.warning.assert_any_call(
        "mcp_exposed_operations_missing",
        operations=sorted(set(mcp_server._EXPOSED_OPERATIONS) - {"health_check"} - set(blocked)),
    )
    logger.warning.assert_any_call("mcp_exposed_operations_blocked", operations=sorted(blocked))


def test_disabled_mcp_does_not_initialize(monkeypatch):
    factory = MagicMock()
    monkeypatch.setenv("MCP_ENABLED", "false")
    monkeypatch.setitem(sys.modules, "fastapi_mcp", SimpleNamespace(FastApiMCP=factory))
    mcp_server.setup_mcp(FastAPI())
    factory.assert_not_called()
