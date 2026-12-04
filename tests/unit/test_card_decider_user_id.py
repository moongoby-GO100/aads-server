"""승인 카드 결정자 기록 — decided_by 에는 사용자 id 가 들어가야 하고 tenant id 는 안 된다.

approvals_decide / approvals_decide_bulk 를 **실제로 실행**해 결정 UPDATE 의 $4(decided_by) 인자를 검사한다.
DB·외부 서비스 없음(메모리 가짜 pool).
"""
import asyncio

import pytest

from app.api import project_docs

TENANT = "2d701a8c-0000-4000-8000-000000000001"
USER = "6b4da42c-0000-4000-8000-000000000002"
MEMBER_USER = "79ee004e-0000-4000-8000-000000000003"


def run(coro):
    return asyncio.run(coro)


class Pool:
    """결정 UPDATE(WITH cur …)를 가로채 인자를 기록한다."""

    def __init__(self):
        self.updates = []

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchrow(self, sql, *args):
        if "action_type = $2" in sql:
            return None  # 레시피 등록 카드 아님
        if sql.lstrip().startswith("SELECT id FROM agent_permission_requests"):
            return {"id": args[0]}
        if "WITH cur AS" in sql:
            self.updates.append(args)
            request_id, decision = args[0], args[1]
            return dict(id=request_id, action_type="update", decision=decision, scope="single",
                        max_executions=1, requested_by="s", action_summary="x",
                        gate_source="live_trading", tenant_id=TENANT, scope_json="{}")
        return None

    async def fetchval(self, *a, **k):
        return None

    async def fetch(self, *a, **k):
        return []

    async def execute(self, *a, **k):
        return "OK"


@pytest.fixture
def pool(monkeypatch):
    from app.core import db_pool
    from app.services import approval_card_withdraw

    p = Pool()
    monkeypatch.setattr(db_pool, "get_pool", lambda: p)

    async def not_withdrawn(*a, **k):
        return None

    async def sync(*a, **k):
        return None

    async def notified(**k):
        return {"status": "recorded"}

    monkeypatch.setattr(approval_card_withdraw, "check_before_approval", not_withdrawn)
    monkeypatch.setattr(project_docs, "_sync_changeset_card", sync)
    monkeypatch.setattr(project_docs, "_notify_chat_of_approval_decision", notified)
    return p


def decide(context, request_id="card-1", decision="approved"):
    return project_docs.approvals_decide(
        request_id=request_id, decision=decision, reason="", scope="single", hours=2,
        max_executions=1, confirm_high_risk=False, context=context, chat_session_id=None)


def ctx(user=None, membership=None):
    c = {"tenant": {"id": TENANT}}
    if user is not None:
        c["user"] = user
    if membership is not None:
        c["membership"] = membership
    return c


def test_single_decision_records_user_id_not_tenant_id(pool):
    run(decide(ctx(user={"user_id": USER}, membership={"user_id": MEMBER_USER})))
    assert len(pool.updates) == 1
    decided_by = pool.updates[0][3]
    assert decided_by == USER and decided_by != TENANT


def test_user_id_fallbacks_follow_resolve_card_actor_order(pool):
    run(decide(ctx(user={"id": USER})))                         # user.id
    run(decide(ctx(user={}, membership={"user_id": MEMBER_USER})))  # membership.user_id
    assert [u[3] for u in pool.updates] == [USER, MEMBER_USER]


def test_rejection_also_records_user_id(pool):
    run(decide(ctx(user={"user_id": USER}), decision="rejected"))
    assert pool.updates[0][1] == "rejected" and pool.updates[0][3] == USER


def test_bulk_decision_records_user_id_for_every_card(pool):
    out = run(project_docs.approvals_decide_bulk(
        payload={"ids": ["c1", "c2", "c3"], "decision": "approved"},
        context=ctx(user={"user_id": USER})))
    assert out["decided"] == 3 and out["failed"] == []
    assert [u[3] for u in pool.updates] == [USER, USER, USER]
    assert TENANT not in {u[3] for u in pool.updates}


@pytest.mark.parametrize("context", [ctx(), ctx(user={}), ctx(user={"user_id": "  "})])
def test_missing_user_id_preserves_tenant_fallback(pool, context):
    run(decide(context))
    assert pool.updates[0][3] == TENANT


def test_bulk_missing_user_id_preserves_tenant_fallback(pool):
    out = run(project_docs.approvals_decide_bulk(
        payload={"ids": ["c1", "c2"], "decision": "approved"}, context=ctx()))
    assert out["decided"] == 2 and out["failed"] == []
    assert [u[3] for u in pool.updates] == [TENANT, TENANT]


def test_blank_primary_user_id_uses_next_available_id(pool):
    run(decide(ctx(user={"user_id": "  ", "id": USER})))
    assert pool.updates[0][3] == USER
