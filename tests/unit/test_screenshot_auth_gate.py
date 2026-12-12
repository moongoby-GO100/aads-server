import re
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.auth import router
from app.auth import get_current_user

ROOT = Path(__file__).parents[2]


def _client_with_auth_dependency(dependency) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = dependency
    return TestClient(app)


def test_nginx_auth_gate_accepts_authenticated_user() -> None:
    async def authenticated_user() -> dict:
        return {"user_id": "fixture-user"}

    response = _client_with_auth_dependency(authenticated_user).get("/api/v1/auth/nginx")

    assert response.status_code == 204
    assert response.content == b""
    assert response.headers["cache-control"] == "no-store"

    head_response = _client_with_auth_dependency(authenticated_user).head("/api/v1/auth/nginx")
    assert head_response.status_code == 204


def test_nginx_auth_gate_preserves_auth_failure_status() -> None:
    async def unauthenticated_user() -> dict:
        raise HTTPException(status_code=401, detail="Invalid token")

    response = _client_with_auth_dependency(unauthenticated_user).get("/api/v1/auth/nginx")

    assert response.status_code == 401


def test_all_aads_screenshot_locations_require_cookie_auth() -> None:
    config = (ROOT / "nginx-aads.conf").read_text(encoding="utf-8")
    flags = re.MULTILINE | re.DOTALL
    auth_blocks = re.findall(r"location = /_screenshots_auth \{(.*?)^    \}", config, flags)
    screenshot_blocks = re.findall(r"location /screenshots/ \{(.*?)^    \}", config, flags)

    assert len(auth_blocks) == 2
    assert len(screenshot_blocks) == 2
    for block in auth_blocks:
        assert "internal;" in block
        assert "proxy_pass http://aads_api/api/v1/auth/nginx;" in block
        assert "proxy_pass_request_body off;" in block
        assert "proxy_set_header Cookie $http_cookie;" in block
        assert 'proxy_set_header Authorization "";' in block
        assert 'proxy_set_header X-Monitor-Key "";' in block
        assert 'proxy_set_header X-Handover-Key "";' in block
        assert 'proxy_set_header X-Tenant-ID "";' in block
    for block in screenshot_blocks:
        assert "auth_request /_screenshots_auth;" in block
        assert 'add_header Cache-Control "no-store, no-cache, must-revalidate" always;' in block
        assert 'add_header X-Content-Type-Options "nosniff" always;' in block
