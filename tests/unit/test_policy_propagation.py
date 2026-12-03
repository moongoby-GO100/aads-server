"""프로젝트 정책 전파 회귀: 잡음, 결정 주입, revision별 영향 확인 TODO."""
from __future__ import annotations

import json
import re
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import handover_store, workspace_preloader
from app.services.project_change_promoter import classify_pipeline_job

NOW = datetime.now(timezone.utc)
TENANT = str(uuid.UUID(int=1))
OTHER_TENANT = str(uuid.UUID(int=2))
SOURCE = str(uuid.UUID(int=10))
PEER = str(uuid.UUID(int=11))
WORKSPACE = uuid.UUID(int=20)


class Pool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def bind_pool(monkeypatch, conn):
    monkeypatch.setattr("app.core.db_pool.get_pool", lambda: Pool(conn))


@pytest.mark.parametrize("orchestrator", [False, True])
async def test_go100_strategic_changes_exclude_headers_and_duplicate_jobs(monkeypatch, orchestrator):
    headers = [
        "NO_AUTO_REWORK NO_REUSE_FAILED_WORKTREE:true GOAL_MILESTONE: next",
        "PUSH_ONLY:true", "DEPLOY_POLICY_REASON: 승인", "START_BASE: origin/main",
        "NO_REUSE_FAILED_WORKTREE:true", "TARGET: /repo", "TASK_ID: task",
        "GOAL_ID: goal", "MILESTONE: first", "REWORK_OF: old", "RETRY_OF: old",
        "APPROVAL: yes", "PRIORITY: P1", "SIZE: M", "ALLOW_DUP_JOB", "CUSTOM_HEADER: yes",
    ]
    base = dict(project="GO100", category="architecture_decision", created_at=NOW,
                updated_at=NOW, referenced_count=0, confidence=0.9)
    rows = [dict(base, id=f"noise-{i}", subject=f"GO100 구조 변경 감지: {header}",
                 detail=json.dumps({"job_id": f"noise-{i}"})) for i, header in enumerate(headers)]
    rows += [
        dict(base, id="good-1", subject="GO100 구조 변경 감지: DB 경로를 메모리로 전환",
             detail=json.dumps({"job_id": "runner-good"})),
        dict(base, id="good-2", subject="GO100 기능 변경 감지: 동일 작업의 다른 카테고리",
             detail=json.dumps({"job_id": "runner-good"})),
        dict(base, id="manual", subject="수동 결정", detail="JSON이 아닌 기존 detail"),
        dict(base, id="manual-2", subject="다른 수동 결정", detail=""),
    ]

    async def fetch(sql, scope, categories, pattern, *limits):
        assert scope == ["GO100"]
        assert "architecture_decision" in categories
        assert "subject !~ $3" in sql
        assert "PARTITION BY project, COALESCE(" in sql
        assert "substring(detail::text" in sql
        assert sql.index("WHERE job_rn = 1") < sql.rindex("LIMIT")
        if orchestrator:
            assert "WHERE rn <= $4" in sql and limits == (2,)
        # Simulate the SQL filter/window contract on historical rows.
        regex = re.compile(pattern.replace("[[:space:]]", r"\s").replace("[[:space:]:]", r"[\s:]"))
        selected, seen = [], set()
        for row in rows:
            if regex.search(row["subject"]):
                continue
            try:
                job_id = json.loads(row["detail"]).get("job_id")
            except (ValueError, AttributeError):
                job_id = None
            key = job_id or row["id"]
            if key not in seen:
                selected.append(row)
                seen.add(key)
        return selected[:2 if orchestrator else 6]

    bind_pool(monkeypatch, SimpleNamespace(fetch=fetch))
    block = await workspace_preloader._get_strategic_project_changes(["GO100"], orchestrator)
    assert "DB 경로를 메모리로 전환" in block
    assert "수동 결정" in block
    assert "동일 작업" not in block
    assert "다른 수동 결정" in block if not orchestrator else "다른 수동 결정" not in block
    assert all(header not in block for header in headers)
    assert "good-2" not in block.fact_ids


@pytest.mark.parametrize(("evidence", "category"), [
    ("architecture db api feature", "architecture_decision"),
    ("db api feature", "data_model_change"),
    ("api feature", "api_contract"),
    ("feature", "feature_change"),
])
def test_pipeline_job_has_one_fact_with_title_and_category_priority(evidence, category):
    changes = classify_pipeline_job({
        "job_id": "runner-policy", "project": "GO100", "status": "done",
        "instruction": "NO_AUTO_REWORK\nPUSH_ONLY:true\nTARGET: /repo\nTITLE: 거래 경로 정책 공지",
        "result_output": evidence,
    })
    assert len(changes) == 1
    change = changes[0]
    assert change.category == category
    assert change.subject.endswith("거래 경로 정책 공지")
    assert "NO_AUTO_REWORK" not in change.subject
    assert set(json.loads(change.detail)["categories"]) <= set(change.tags)


def test_pipeline_title_falls_back_past_control_headers():
    change, = classify_pipeline_job({
        "job_id": "runner-fallback", "project": "GO100", "status": "done",
        "instruction": "NO_AUTO_REWORK\nALLOW_DUP_JOB\nDEPLOY_POLICY_REASON: 승인\n"
                       "START_BASE: main\nNO_REUSE_FAILED_WORKTREE:true\nTARGET: /repo\n"
                       "TASK_ID: task\nGOAL_ID: goal\nMILESTONE: one\nREWORK_OF: old\n"
                       "RETRY_OF: old\nAPPROVAL: yes\nPRIORITY: P1\nSIZE: M\n거래 경로 기능 개선",
    })
    assert change.subject.endswith("거래 경로 기능 개선")


def decision_rows():
    return [dict(entry_key=f"policy-{i}", title=f"결정 {i}", summary="요약" if i else None,
                 body="본문" * 100, priority="P0" if i == 0 else "P1", updated_at=NOW)
            for i in range(7)]


@pytest.mark.parametrize("flag", [None, {"enabled": True, "scope": "global"}])
async def test_decisions_default_on_tenant_scoped_max_five_and_1200_chars(monkeypatch, flag):
    rows = decision_rows()
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value=flag),
                           fetchval=AsyncMock(return_value=TENANT), fetch=AsyncMock(return_value=rows))
    bind_pool(monkeypatch, conn)
    block = await workspace_preloader._get_project_decisions(["GO100"], SOURCE)
    assert block.startswith("## 진행 중인 프로젝트 결정:\n")
    assert block.count("\n- ") == 5 and len(block) <= 1200
    assert f"[{NOW:%m/%d}][P0] 결정 0 — {'본문' * 80} (policy-0)" in block
    assert "policy-5" not in block
    sql, tenant, scope = conn.fetch.await_args.args
    assert tenant == TENANT and scope == ["GO100"]
    for condition in ("tenant_id = $1::uuid", "project_key = ANY($2::text[])", "status = 'active'",
                      "interval '14 days'", "entry_type = 'decision'", "priority IN ('P0', 'P1')", "LIMIT 5"):
        assert condition in sql
    assert sql.index("policy_broadcast", sql.index("ORDER BY")) < sql.index("priority, updated_at DESC")
    rows[0]["summary"] = "긴 요약" * 1000
    assert len(await workspace_preloader._get_project_decisions(["GO100"], SOURCE)) == 1200


@pytest.mark.parametrize("reason", ["disabled", "flag_failure", "ledger_failure", "unknown_tenant", "no_session"])
async def test_decision_section_skips_disabled_or_failed_queries(monkeypatch, reason):
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value={"enabled": reason != "disabled"}),
                           fetchval=AsyncMock(return_value=None if reason == "unknown_tenant" else TENANT),
                           fetch=AsyncMock(return_value=decision_rows()))
    if reason == "flag_failure":
        conn.fetchrow.side_effect = RuntimeError("feature flag unavailable")
    if reason == "ledger_failure":
        conn.fetch.side_effect = RuntimeError("ledger unavailable")
    bind_pool(monkeypatch, conn)
    assert await workspace_preloader._get_project_decisions(["GO100"], None if reason == "no_session" else SOURCE) == ""
    if reason != "ledger_failure":
        conn.fetch.assert_not_awaited()


async def test_preload_keeps_existing_sections_when_decision_query_fails(monkeypatch):
    monkeypatch.setattr(workspace_preloader, "_PRELOAD_ENABLED", True)
    monkeypatch.setattr(workspace_preloader, "_get_project_decisions", AsyncMock(side_effect=RuntimeError("db")))
    monkeypatch.setattr(workspace_preloader, "_get_strategic_project_changes", AsyncMock(return_value="기존 중요 변경"))
    for name in ("_get_recent_facts", "_get_last_session_summary", "_get_error_pattern_warnings"):
        monkeypatch.setattr(workspace_preloader, name, AsyncMock(return_value=""))
    monkeypatch.setattr("app.services.ceo_pattern_tracker.get_predicted_interests", AsyncMock(return_value=""))
    block = await workspace_preloader.build_workspace_preload("GO100", SOURCE)
    assert "기존 중요 변경" in block and "진행 중인 프로젝트 결정" not in block
    monkeypatch.setattr(workspace_preloader, "_get_project_decisions", AsyncMock(return_value="## 진행 중인 프로젝트 결정:\n- 결정"))
    assert "## 진행 중인 프로젝트 결정:" in await workspace_preloader.build_workspace_preload("GO100", SOURCE)


class LedgerConn:
    def __init__(self):
        self.entry = None
        self.events = []
        self.todos = []
        self.depth = 0
        self.workspaces = [dict(id=WORKSPACE, name="별칭 작업공간", settings={"project_key": "GO100"})]
        self.sessions = [dict(id=SOURCE, tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW),
                         dict(id=PEER, tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW)]

    @asynccontextmanager
    async def transaction(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    async def fetchrow(self, sql, *args):
        if "SELECT * FROM project_handover_entries" in sql:
            return self.entry
        if "INSERT INTO project_handover_entries" in sql or "UPDATE project_handover_entries" in sql:
            fields = ("tenant_id", "project_key", "entry_key", "entry_type", "title", "summary", "body",
                      "status", "priority", "source_kind", "source_session_id", "source_task_id", "source_path", "metadata")
            self.entry = dict(zip(fields, args[:14]), id=str(uuid.UUID(int=100)),
                              revision=self.entry["revision"] + 1 if self.entry else 1,
                              created_at=NOW, updated_at=NOW)
            return self.entry
        if "FROM chat_sessions" in sql and "FOR UPDATE" in sql:
            assert self.depth > 0 and args[1] == TENANT
            return {"id": args[0]}
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        assert "INSERT INTO project_handover_events" in sql
        self.events.append(args)

    async def fetch(self, sql, *args):
        if "FROM chat_workspaces" in sql:
            assert self.depth == 0, "broadcast must run after ledger commit"
            assert "tenant_id = $1::uuid" in sql and args == (TENANT,)
            return self.workspaces
        assert "FROM chat_sessions" in sql and "LIMIT 50" in sql
        assert "interval '14 days'" in sql and "ORDER BY updated_at DESC" in sql
        tenant, workspaces, source = args
        return sorted([s for s in self.sessions if s["tenant_id"] == tenant and s["workspace_id"] in workspaces
                       and s["id"] != source and s["updated_at"] >= NOW - timedelta(days=14)],
                      key=lambda s: s["updated_at"], reverse=True)[:50]

    async def fetchval(self, sql, session, key, revision):
        assert "SELECT EXISTS" in sql and "metadata->>'revision' = $3" in sql
        return any(t["session_id"] == session and t["metadata"]["entry_key"] == key
                   and str(t["metadata"]["revision"]) == revision for t in self.todos)


@pytest.fixture
def ledger(monkeypatch):
    conn = LedgerConn()
    resolver = Mock(side_effect=lambda name, settings: settings.get("project_key", "KIS"))
    monkeypatch.setitem(sys.modules, "app.services.chat_service", SimpleNamespace(_workspace_project_key_from_context=resolver))

    async def create(**kwargs):
        assert conn.depth == 1
        assert kwargs["titles"] == ["[P1] 정책 영향 확인: 거래 경로 정책"]
        assert kwargs["metadata"]["priority"] == "P1" and kwargs["source"] == "policy_broadcast"
        conn.todos.append(kwargs)
        return []

    creator = AsyncMock(side_effect=create)
    monkeypatch.setattr("app.services.chat_todo_service.create_todo_items", creator)
    return conn, resolver, creator


def save_kwargs(conn):
    return dict(tenant_id=TENANT, project_key="GO100", entry_key="memory-policy", title="거래 경로 정책",
                body="메모리 경로로 전환", metadata={"policy_broadcast": True}, source_session_id=SOURCE,
                pool=Pool(conn))


async def test_policy_save_creates_peer_todos_once_per_revision(ledger):
    conn, resolver, creator = ledger
    conn.workspaces.append(dict(id=uuid.UUID(int=21), name="다른 프로젝트", settings={"project_key": "KIS"}))
    conn.sessions += [dict(id=str(uuid.UUID(int=12)), tenant_id=OTHER_TENANT, workspace_id=WORKSPACE, updated_at=NOW),
                      dict(id=str(uuid.UUID(int=13)), tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW - timedelta(days=15)),
                      dict(id=str(uuid.UUID(int=14)), tenant_id=TENANT, workspace_id=uuid.UUID(int=21), updated_at=NOW)]
    kwargs = save_kwargs(conn)
    entry, changed = await handover_store.upsert_handover_entry(**kwargs)
    assert changed and entry["revision"] == 1 and len(conn.todos) == 1
    assert conn.todos[0]["session_id"] == PEER
    resolver.assert_any_call("별칭 작업공간", {"project_key": "GO100"})
    entry, changed = await handover_store.upsert_handover_entry(**kwargs)
    assert not changed and len(conn.todos) == 1 and len(conn.events) == 1
    # Even explicit replay of a broadcast must check durable TODO metadata.
    await handover_store._broadcast_policy_todos(entry, pool=Pool(conn))
    assert creator.await_count == 1
    entry, changed = await handover_store.upsert_handover_entry(**dict(kwargs, body="갱신된 정책"))
    assert changed and entry["revision"] == 2 and len(conn.todos) == 2
    assert [t["metadata"]["revision"] for t in conn.todos] == [1, 2]


async def test_policy_broadcast_only_latest_50_sessions(ledger):
    conn, _, _ = ledger
    conn.sessions += [dict(id=str(uuid.UUID(int=200 + i)), tenant_id=TENANT, workspace_id=WORKSPACE,
                           updated_at=NOW - timedelta(minutes=i + 1)) for i in range(55)]
    await handover_store.upsert_handover_entry(**save_kwargs(conn))
    assert len(conn.todos) == 50
    assert conn.todos[-1]["session_id"] == str(uuid.UUID(int=248))
    assert SOURCE not in [t["session_id"] for t in conn.todos]


@pytest.mark.parametrize("failure", ["discovery", "one_session"])
async def test_broadcast_errors_preserve_handover_and_other_sessions(ledger, failure):
    conn, _, creator = ledger
    kwargs = save_kwargs(conn)
    if failure == "discovery":
        conn.fetch = AsyncMock(side_effect=RuntimeError("discovery unavailable"))
    else:
        conn.sessions.append(dict(id=str(uuid.UUID(int=15)), tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW))
        success = creator.side_effect
        calls = 0

        async def fail_once(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("one session unavailable")
            return await success(**kwargs)

        creator.side_effect = fail_once
    entry, changed = await handover_store.upsert_handover_entry(**kwargs)
    assert changed and entry["revision"] == 1 and len(conn.events) == 1
    assert len(conn.todos) == (1 if failure == "one_session" else 0)


@pytest.mark.parametrize("value", [False, "false", None, 1])
async def test_normal_handover_does_not_broadcast(ledger, value):
    conn, resolver, creator = ledger
    await handover_store.upsert_handover_entry(**dict(save_kwargs(conn), metadata={"policy_broadcast": value}))
    resolver.assert_not_called()
    creator.assert_not_awaited()


async def test_new_policy_revision_with_same_title_survives_mission_title_dedup(monkeypatch):
    from app.services.chat_todo_service import create_todo_items

    monkeypatch.setattr("app.services.session_mission.is_mission_flag_on", AsyncMock(return_value=True))
    conn = LedgerConn()
    inserted = []

    async def fetchrow(sql, *args):
        if "FROM chat_sessions" in sql:
            return {"id": PEER}
        if "SELECT * FROM chat_todo_items" in sql:
            return inserted[0] if inserted else None
        assert "INSERT INTO chat_todo_items" in sql
        row = dict(id=str(uuid.uuid4()), session_id=PEER, title=args[3], status=args[4], metadata=args[7])
        inserted.append(row)
        return row

    conn.fetchrow = fetchrow
    for revision in (1, 2):
        await create_todo_items(session_id=PEER, titles=["[P1] 정책 영향 확인: 거래 경로 정책"],
                                source="policy_broadcast", metadata={"entry_key": "policy", "revision": revision}, conn=conn)
    assert len(inserted) == 2
    assert [json.loads(row["metadata"])["revision"] for row in inserted] == [1, 2]
