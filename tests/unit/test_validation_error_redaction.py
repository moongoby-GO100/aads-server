from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, field_validator

from app.core.validation_error_redaction import (
    SENSITIVE_PREFIXES,
    register_validation_error_handler,
)

SECRET = "fake-secret-redaction-test-123"
FIXED = {"detail": [{"type": "invalid_request", "loc": ["body"], "msg": "요청 형식을 확인해 주세요."}]}


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int
    value: str = "ok"

    @field_validator("value")
    @classmethod
    def validate_value(cls, value):
        if value != "ok":
            raise ValueError(f"invalid value: {value}")
        return value


@pytest.fixture
def client():
    app = FastAPI()
    register_validation_error_handler(app)

    async def endpoint(body: Body):
        return {"count": body.count}

    async def parameters(item: int, query: int):
        return {"item": item, "query": query}

    for path in ("/ordinary", "/api/v1/agent-vault", "/api/v1/agent-vault-x"):
        app.post(path)(endpoint)
        app.get(path + "/{item}")(parameters)

    @app.get("/manual")
    async def manual():
        raise RequestValidationError([{"type": "value_error", "loc": ("body",), "msg": "bad", "input": SECRET, "ctx": {"value": SECRET}, "url": SECRET}])

    @app.get("/http-error")
    async def http_error():
        raise HTTPException(422, detail={"code": "unchanged"})

    return TestClient(app)


@pytest.mark.parametrize("payload,headers", [
    ('"' + SECRET + '"', {"content-type": "application/json"}),
    ('["' + SECRET + '"]', {"content-type": "application/json"}),
    (SECRET, {"content-type": "text/plain"}),
    ('{"count": "' + SECRET, {"content-type": "application/json"}),
    ('{"count": 1, "unexpected": "' + SECRET + '"}', {"content-type": "application/json"}),
    ('{"count": "' + SECRET + '"}', {"content-type": "application/json"}),
])
@pytest.mark.parametrize("path", ["/ordinary", "/api/v1/agent-vault"])
def test_body_errors_redacted(client, caplog, path, payload, headers):
    response = client.post(path, content=payload, headers=headers)
    assert response.status_code == 422
    assert SECRET not in response.text
    assert SECRET not in caplog.text
    if path.endswith("agent-vault"):
        assert response.json() == FIXED
    else:
        assert all(set(error) <= {"type", "loc", "msg"} for error in response.json()["detail"])


def test_custom_validator_and_extra_field_location(client, caplog):
    for payload in ({"count": 1, "value": SECRET}, {"count": 1, SECRET: "x"}):
        response = client.post("/api/v1/agent-vault", json=payload)
        assert response.json() == FIXED
        assert SECRET not in response.text
    assert SECRET not in caplog.text
    # Ordinary paths preserve validator messages and locations by contract.
    response = client.post("/ordinary", json={"count": 1, "value": SECRET})
    assert SECRET in response.json()["detail"][0]["msg"]


def test_path_query_and_prefix_boundary(client):
    assert client.get("/api/v1/agent-vault/invalid", params={"query": "invalid"}).json() == FIXED
    for path in ("/ordinary", "/api/v1/agent-vault-x"):
        detail = client.get(path + "/invalid", params={"query": "invalid"}).json()["detail"]
        assert {entry["loc"][0] for entry in detail} == {"path", "query"}
        assert all(set(entry) == {"type", "loc", "msg"} for entry in detail)


def test_manual_validation_and_http_exception(client):
    assert client.get("/manual").json() == {"detail": [{"type": "value_error", "loc": ["body"], "msg": "bad"}]}
    assert client.get("/http-error").json() == {"detail": {"code": "unchanged"}}
    assert client.post("/ordinary", json={"count": 1}).json() == {"count": 1}


def test_handler_failure_is_fixed_and_unlogged(client, monkeypatch, caplog):
    def fail(_self):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(RequestValidationError, "errors", fail)
    response = client.post("/ordinary", json={"count": SECRET})
    assert response.status_code == 422
    assert response.json() == FIXED
    assert SECRET not in caplog.text


def test_sensitive_prefixes_and_registration_source(client):
    from app.core.validation_error_redaction import _sensitive_path

    explicitly_sensitive_paths = (
        "/api/v1/yeoljeong-finance/accounts",
        "/api/v1/yeoljeong-finance/contracts/signing",
        "/api/v1/yeoljeong-finance/employees/invites",
        "/api/v1/browser-bridge/sessions/register",
        "/api/v1/kakao-bot/agent/register",
        "/api/v1/kakao-bot/msgbot",
    )
    for path in explicitly_sensitive_paths:
        assert _sensitive_path(path), path

    for prefix in SENSITIVE_PREFIXES:
        assert _sensitive_path(prefix)
        assert _sensitive_path(prefix + "/child")
        assert not _sensitive_path(prefix + "-x")
    source = (Path(__file__).resolve().parents[2] / "app/main.py").read_text()
    assert "register_validation_error_handler(app)" in source
