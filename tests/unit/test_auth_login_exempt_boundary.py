import pytest
from fastapi.testclient import TestClient

from app.main import app as main_app
from app.yeoljeong_main import app as yeoljeong_app


@pytest.fixture(params=[main_app, yeoljeong_app], ids=["main", "yeoljeong"])
def client(request):
    return TestClient(request.param, follow_redirects=False)


@pytest.mark.parametrize("path", [
    "/api/v1/auth/login/e2e-inject",
    "/api/v1/auth/e2e-inject",
    "/api/v1/auth/login/anything",
    "/api/v1/auth/loginx",
])
def test_login_paths_require_authentication(client, path):
    assert client.get(path).status_code == 401


def test_login_exact_path(client):
    assert client.post("/api/v1/auth/login", json={}).status_code == 422
    assert client.get("/api/v1/auth/login").status_code == 405


@pytest.mark.parametrize("path", [
    "/api/v1/auth/register",
    "/api/v1/auth/recovery/find-id",
    "/api/v1/auth/recovery/password-reset-request",
    "/api/v1/auth/recovery/sms/request",
    "/api/v1/auth/recovery/sms/confirm",
])
def test_public_auth_post_validation(client, path):
    assert client.post(path).status_code == 422


def test_recovery_options(client):
    assert client.get("/api/v1/auth/recovery/options").status_code == 200
