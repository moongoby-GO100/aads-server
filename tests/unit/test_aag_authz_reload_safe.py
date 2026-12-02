"""hot-reload(app.services.* 만 importlib.reload) 뒤에도 AAG 권한 오류가 403 이어야 한다."""
from __future__ import annotations

import asyncio
import importlib

import pytest
from fastapi import HTTPException

import app.services.aag_governance as gov
import app.api.aag as aag_api


@pytest.fixture()
def reloaded(monkeypatch):
    monkeypatch.setenv("AAG_V2_ENABLED", "1")
    old = gov.AAGAuthorizationError
    old_wf = gov.AAGWorkflowError
    importlib.reload(gov)
    assert gov.AAGAuthorizationError is not old  # 재로드로 클래스 객체가 새로 생성됨
    yield
    # 다른 테스트가 import 시점에 바인딩한 원래 클래스로 되돌려 오염을 막는다.
    gov.AAGAuthorizationError = old
    gov.AAGWorkflowError = old_wf


def test_operations_without_actor_is_403_after_reload(reloaded):
    with pytest.raises(HTTPException) as ei:
        asyncio.run(aag_api.get_operations_v2(
            project="AADS", repository_id="r", target_ref="main", user={}))
    assert ei.value.status_code == 403
    assert ei.value.detail["code"] == "insufficient_permission"


def test_governance_error_maps_after_reload(reloaded):
    assert aag_api._governance_error(gov.AAGAuthorizationError("x")).status_code == 403
    assert aag_api._governance_error(gov.AAGWorkflowError("x")).status_code == 409


def test_exception_request_route_is_403_after_reload(reloaded):
    body = aag_api.ExceptionRequest.model_construct(
        project="AADS", stable_finding_key="k", reason="r", expires_at=None)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(aag_api.request_exception(body=body, user={}))
    assert ei.value.status_code == 403
