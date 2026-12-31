"""Approval routes require a tenant login even through the real middleware."""
import pytest
from fastapi.testclient import TestClient

from app.main import app, _is_monitor_key_path, _MONITOR_KEY_PATHS


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "pending"), ("GET", "notifications"), ("GET", "gate-status"),
    ("GET", "active"), ("GET", "history"),
    ("POST", "00000000-0000-0000-0000-000000000001/acknowledge"),
    ("POST", "acknowledge-all"),
    ("POST", "00000000-0000-0000-0000-000000000001/decide"),
    ("POST", "decide-bulk"),
    ("POST", "00000000-0000-0000-0000-000000000001/revoke"),
])
@pytest.mark.parametrize("headers", [{}, {"x-monitor-key": "arbitrary"}])
def test_requires_login(method, path, headers):
    client = TestClient(app, follow_redirects=False)
    assert client.request(method, f"/api/v1/approvals/{path}", headers=headers).status_code == 401


@pytest.mark.parametrize("prefix", _MONITOR_KEY_PATHS)
def test_monitor_path_boundary(prefix):
    assert _is_monitor_key_path(prefix)
    assert _is_monitor_key_path(prefix + "/child")
    assert not _is_monitor_key_path(prefix + "suffix")


@pytest.mark.parametrize("suffix", ["request", "pending", "history", "123/approve", "123/reject"])
def test_legacy_monitor_paths_remain_exempt(suffix):
    assert _is_monitor_key_path("/api/v1/approval/" + suffix)


def test_registered_routes_newly_requiring_login():
    changed = sorted({route.path for route in app.routes
                      if any(route.path.startswith(prefix) for prefix in _MONITOR_KEY_PATHS)
                      and not _is_monitor_key_path(route.path)})
    assert changed, "Expected registered approvals routes"
    assert all(path.startswith("/api/v1/approvals/") for path in changed), changed


def test_legacy_approval_is_still_middleware_exempt():
    client = TestClient(app, follow_redirects=False)
    # The old monitor-key dependency, not the JWT middleware, rejects this call.
    from app.api.approval import verify_monitor_key

    async def allow_monitor():
        return True

    app.dependency_overrides[verify_monitor_key] = allow_monitor
    try:
        assert client.post("/api/v1/approval/request", json={}).status_code == 422
        assert client.get("/api/v1/approval").status_code != 401
        assert client.get("/api/v1/approvalx").status_code == 401
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("role", ["admin", "member"])
def test_tenant_scoped_queries_and_acknowledgements(monkeypatch, role):
    from uuid import UUID
    from app import auth
    from app.core import db_pool

    tenant, other, empty = str(UUID(int=1)), str(UUID(int=2)), str(UUID(int=3))
    own, foreign = str(UUID(int=10)), str(UUID(int=11))

    class Pool:
        def __init__(self):
            self.cards = {own: tenant, foreign: other}

        async def fetch(self, sql, *args):
            if "count(*) OVER" in sql:
                assert "r.tenant_id = $3::uuid" in sql
                selected = args[2]
                return [{"id": own, "action_type": "tool", "action_summary": "own",
                         "risk_level": "low", "gate_source": "test", "tier": "approve",
                         "requested_by": "session", "work_key": "work", "at": "now",
                         "expires_in_min": 2, "source_message_id": None, "total": 1}] if selected == tenant else []
            assert "r.tenant_id = $2::uuid" in sql
            selected = args[1]
            return [{"id": own, "action_type": "tool", "action_summary": "own",
                     "risk_level": "low", "gate_source": "test", "requested_by": "session",
                     "decision": "notified", "at": "now"}] if selected == tenant else []

        async def fetchrow(self, sql, *args):
            if "SELECT count" in sql:
                assert "WHERE tenant_id = $1::uuid" in sql
                return {"waiting": int(args[0] == tenant), "unread": int(args[0] == tenant)}
            assert "tenant_id = $3::uuid" in sql
            if self.cards.get(args[0]) == args[2]:
                del self.cards[args[0]]
                return {"id": args[0]}
            return None

        async def fetchval(self, sql, *args):
            assert "tenant_id = $2::uuid" in sql
            ids = [key for key, value in self.cards.items() if value == args[1]]
            for key in ids:
                del self.cards[key]
            return len(ids)

    pool = Pool()
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setattr(auth, "verify_token", lambda token: {"sub": "test"} if token == "test" else None)
    user = {"user_id": "human", "auth_type": "human_session",
            "current_tenant": {"id": tenant},
            "current_membership": {"role": role, "status": "active", "tenant_id": tenant}}
    app.dependency_overrides[auth.get_current_user] = lambda: user
    client = TestClient(app, follow_redirects=False, headers={"Authorization": "Bearer test"})
    try:
        response = client.get("/api/v1/approvals/pending")
        assert response.status_code == 200
        pending = response.json()
        assert [item["id"] for item in pending["pending"]] == [own]
        assert pending["count"] == pending["total"] == 1
        response = client.get("/api/v1/approvals/notifications")
        assert response.status_code == 200
        notifications = response.json()
        assert [item["id"] for item in notifications["notifications"]] == [own]
        assert notifications["count"] == 1
        status = client.get("/api/v1/approvals/gate-status").json()
        assert status["waiting"] == status["unread_notifications"] == 1
        assert client.post(f"/api/v1/approvals/{foreign}/acknowledge").status_code == 404
        assert client.post("/api/v1/approvals/acknowledge-all").json()["acknowledged"] == 1
        assert pool.cards == {foreign: other}
        user["current_tenant"]["id"] = empty
        user["current_membership"]["tenant_id"] = empty
        pending = client.get("/api/v1/approvals/pending").json()
        assert pending["pending"] == [] and pending["total"] == pending["count"] == 0
        notifications = client.get("/api/v1/approvals/notifications").json()
        assert notifications["notifications"] == [] and notifications["count"] == 0
        status = client.get("/api/v1/approvals/gate-status").json()
        assert status["waiting"] == status["unread_notifications"] == 0
    finally:
        app.dependency_overrides.clear()
