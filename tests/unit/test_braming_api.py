from __future__ import annotations

import inspect
import re
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


def _build_client(*, override_admin=True):
    import app.api.braming as braming_api

    app = FastAPI()
    app.include_router(braming_api.router)
    if override_admin:
        async def internal_admin():
            return {"is_internal_admin": True}

        app.dependency_overrides[braming_api.require_internal_admin] = internal_admin
    return app, braming_api


@pytest.mark.asyncio
async def test_all_routes_reject_non_admin_without_calling_services(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret")
    app, api = _build_client(override_admin=False)

    async def regular_user():
        return {"user_id": "user", "is_internal_admin": False}

    app.dependency_overrides[api.get_current_user] = regular_user
    services = []
    for name, value in vars(api).copy().items():
        if inspect.iscoroutinefunction(value) and value.__module__ == "app.services.braming_service":
            mock = AsyncMock()
            monkeypatch.setattr(api, name, mock)
            services.append(mock)

    assert services
    assert api.router.routes
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        for route in api.router.routes:
            path = re.sub(r"\{[^}]+\}", "test-id", route.path)
            for method in route.methods:
                response = await client.request(method, path, json={})
                assert response.status_code == 403, (method, path, response.text)

    for service in services:
        service.assert_not_called()


@pytest.mark.asyncio
async def test_unauthenticated_request_is_rejected(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret")
    import app.auth as auth

    monkeypatch.setattr(auth, "JWT_AVAILABLE", True)
    app, _ = _build_client(override_admin=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/api/v1/braming/sessions")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_internal_admin_can_access_braming(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret")
    app, api = _build_client(override_admin=False)

    async def internal_admin():
        return {"user_id": "admin", "is_internal_admin": True}

    app.dependency_overrides[api.get_current_user] = internal_admin
    service = AsyncMock(return_value=[{"id": "session-1"}])
    monkeypatch.setattr(api, "list_sessions", service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/api/v1/braming/sessions")
    assert response.status_code == 200
    assert response.json() == {"items": [{"id": "session-1"}]}
    service.assert_awaited_once_with(limit=20, include_archived=False)


@pytest.mark.asyncio
async def test_get_sessions_can_include_archived(client_app, monkeypatch):
    app, api = client_app
    service = AsyncMock(return_value=[{"id": "archived", "status": "archived"}])
    monkeypatch.setattr(api, "list_sessions", service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/api/v1/braming/sessions?include_archived=true&limit=5")

    assert response.status_code == 200
    assert response.json() == {"items": [{"id": "archived", "status": "archived"}]}
    service.assert_awaited_once_with(limit=5, include_archived=True)


@pytest.mark.asyncio
async def test_get_graph_uses_optional_user_from_bearer(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret")
    app, _ = _build_client()

    mock_get_graph = AsyncMock(
        return_value={"session": {"id": "session-1"}, "nodes": [], "edges": []},
    )
    with patch("app.api.braming.verify_token", return_value={"sub": "ceo-1"}), \
         patch("app.api.braming.get_session_graph", new=mock_get_graph):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.get(
                "/api/v1/braming/sessions/session-1",
                headers={"Authorization": "Bearer token"},
            )

    assert resp.status_code == 200
    mock_get_graph.assert_awaited_once_with("session-1", current_user_id="ceo-1")


@pytest.mark.asyncio
async def test_update_node_vote_calls_service_with_current_user(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret")
    app, braming_api = _build_client()

    async def current_user():
        return {"user_id": "ceo-1"}

    app.dependency_overrides[braming_api.get_current_user] = current_user

    mock_set_node_vote = AsyncMock(return_value={
        "id": "node-1",
        "myVote": "down",
        "voteSummary": {"up": 1, "down": 2, "total": 3, "score": -1},
    })
    with patch("app.api.braming.set_node_vote", new=mock_set_node_vote):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.put(
                "/api/v1/braming/sessions/session-1/nodes/node-1/vote",
                json={"vote": "down"},
            )

    assert resp.status_code == 200
    assert resp.json()["node"]["myVote"] == "down"
    mock_set_node_vote.assert_awaited_once_with("session-1", "node-1", "ceo-1", "down")


@pytest.fixture
def client_app(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret")
    return _build_client()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,body,service,args,service_result,response",
    [
        ("POST", "/sessions/s/nodes", {"parent_id": "p", "node_type": "idea", "label": "수동", "content": "본문"},
         "create_manual_node", ("s", "p", "idea", "수동", "본문"), {"id": "n"}, {"node": {"id": "n"}}),
        ("POST", "/sessions/s/archive", None, "archive_session", ("s",),
         {"id": "s", "status": "archived"}, {"session": {"id": "s", "status": "archived"}}),
        ("POST", "/sessions/s/unarchive", None, "unarchive_session", ("s",),
         {"id": "s", "status": "completed"}, {"session": {"id": "s", "status": "completed"}}),
        ("GET", "/models", None, "list_braming_models", (), {"default_model": "model", "models": []},
         {"default_model": "model", "models": []}),
        ("PUT", "/sessions/s/model", {"model": "codex:gpt-6.2-sol"}, "set_session_model",
         ("s", "codex:gpt-6.2-sol"), {"id": "s"}, {"session": {"id": "s"}}),
        ("DELETE", "/sessions/s/nodes/n", None, "delete_node", ("s", "n"),
         {"deleted_ids": ["n"], "batch": "b"}, {"deleted_ids": ["n"], "batch": "b"}),
        ("POST", "/sessions/s/restore", {"batch": "b"}, "restore_batch", ("s", "b"), ["n"],
         {"restored_ids": ["n"]}),
        ("POST", "/sessions/s/nodes/n/regenerate", {"instruction": None}, "regenerate_node",
         ("s", "n", None), {"id": "n"}, {"node": {"id": "n"}}),
        ("POST", "/sessions/s/nodes/n/revert", None, "revert_node", ("s", "n"), {"id": "n"},
         {"node": {"id": "n"}}),
        ("POST", "/sessions/s/nodes/n/regenerate-children", {"instruction": "추가"}, "regenerate_children",
         ("s", "n", "추가"), {"items": [{"id": "new"}], "replaced_batch": "b"},
         {"items": [{"id": "new"}], "replaced_batch": "b"}),
    ],
)
async def test_new_braming_routes(client_app, monkeypatch, method, path, body, service, args, service_result, response):
    app, api = client_app
    mock_service = AsyncMock(return_value=service_result)
    monkeypatch.setattr(api, service, mock_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.request(method, f"/api/v1/braming{path}", json=body)

    assert resp.status_code == 200
    assert resp.json() == response
    mock_service.assert_awaited_once_with(*args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,body,service,status,detail",
    [
        ("POST", "/sessions", {"topic": "주제", "config": {"model": "missing"}}, "create_braming_session",
         400, "선택할 수 없는 브레인스토밍 모델입니다."),
        ("PUT", "/sessions/s/model", {"model": "missing"}, "set_session_model",
         400, "선택할 수 없는 브레인스토밍 모델입니다."),
        ("DELETE", "/sessions/s/nodes/n", None, "delete_node", 400, "주제 상자는 삭제할 수 없습니다."),
        ("POST", "/sessions/s/restore", {"batch": "b"}, "restore_batch", 409, "상위 상자가 아직 삭제 상태입니다."),
        ("POST", "/sessions/s/nodes/n/regenerate-children", {}, "regenerate_children",
         409, "그 사이 상자가 수정되었습니다. 다시 시도해 주세요."),
        ("POST", "/sessions/s/ideas", {"perspective_node_id": "n"}, "generate_ideas",
         502, "AI 응답을 받지 못했습니다. 다시 시도하거나 다른 모델을 골라 주세요."),
        ("POST", "/sessions/s/synthesize", None, "synthesize_session",
         503, "선택한 모델을 지금 쓸 수 없습니다. 다른 모델을 골라 주세요."),
        ("POST", "/sessions/s/nodes", {"parent_id": "p", "node_type": "idea", "label": "수동"},
         "create_manual_node", 409, "보관된 주제입니다. 주제를 되살린 뒤 수정해 주세요."),
    ],
)
async def test_braming_api_keeps_service_error_status(client_app, monkeypatch, method, path, body, service, status, detail):
    app, api = client_app
    monkeypatch.setattr(api, service, AsyncMock(side_effect=api.BramingError(status, detail)))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.request(method, f"/api/v1/braming{path}", json=body)

    assert resp.status_code == status
    assert resp.json() == {"detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize("action, service", [("regenerate", "regenerate_node"), ("regenerate-children", "regenerate_children")])
async def test_regenerate_instruction_limit(client_app, monkeypatch, action, service):
    app, api = client_app
    mock_service = AsyncMock()
    monkeypatch.setattr(api, service, mock_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            f"/api/v1/braming/sessions/s/nodes/n/{action}", json={"instruction": "가" * 1001},
        )

    assert resp.status_code == 422
    mock_service.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleted_node_maps_to_existing_not_found_status(client_app, monkeypatch):
    app, api = client_app
    monkeypatch.setattr(api, "get_node_detail", AsyncMock(side_effect=ValueError("브레인스토밍 노드를 찾을 수 없습니다: n")))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.get("/api/v1/braming/sessions/s/nodes/n")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_generate_ideas_passes_additional_options(client_app, monkeypatch):
    app, api = client_app
    service = AsyncMock(return_value=[])
    monkeypatch.setattr(api, "generate_ideas", service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/braming/sessions/s/ideas",
            json={"perspective_node_id": "p", "additional": True, "count": 2, "instruction": "방향"},
        )

    assert resp.status_code == 200
    service.assert_awaited_once_with("s", "p", additional=True, count=2, instruction="방향")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 6])
async def test_generate_ideas_rejects_invalid_count(client_app, monkeypatch, count):
    app, api = client_app
    service = AsyncMock()
    monkeypatch.setattr(api, "generate_ideas", service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/braming/sessions/s/ideas",
            json={"perspective_node_id": "p", "count": count},
        )

    assert resp.status_code == 422
    service.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_perspectives_passes_additional_options_and_preserves_topic(client_app, monkeypatch):
    app, api = client_app
    service = AsyncMock(return_value=[])
    monkeypatch.setattr(api, "generate_perspectives", service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/braming/sessions/s/perspectives",
            json={"topic": "  새 주제  ", "additional": True, "count": 2, "instruction": "방향"},
        )

    assert resp.status_code == 200
    service.assert_awaited_once_with(session_id="s", topic="새 주제", additional=True, count=2, instruction="방향")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 6])
async def test_generate_perspectives_rejects_invalid_count(client_app, monkeypatch, count):
    app, api = client_app
    service = AsyncMock()
    monkeypatch.setattr(api, "generate_perspectives", service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            "/api/v1/braming/sessions/s/perspectives",
            json={"count": count},
        )

    assert resp.status_code == 422
    service.assert_not_awaited()
