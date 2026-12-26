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
                body="메모리 경로로 전환", metadata={"policy_broadcast": True, "policy_targets": ["*"]},
                source_session_id=SOURCE,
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


def add_target_sessions(conn):
    """후보 3곳: 제목에 #119 / role_key 보유 / 무관(디자이너)."""
    # 테스트 UUID(int=N)는 앞 8자가 전부 0 이라 prefix 매칭 시험에 쓸 수 없다 — 앞자리가 다른 id 를 쓴다.
    ids = {"scalping": "a1b2c3d4-0000-4000-8000-000000000001",
           "engine": "b2c3d4e5-0000-4000-8000-000000000002",
           "designer": "c3d4e5f6-0000-4000-8000-000000000003"}
    conn.sessions += [
        dict(id=ids["scalping"], tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW,
             title="#119 kiwoom-scalping 전환", role_key="trader"),
        dict(id=ids["engine"], tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW,
             title="실매매엔진 점검", role_key="Engine-Owner"),
        dict(id=ids["designer"], tenant_id=TENANT, workspace_id=WORKSPACE, updated_at=NOW,
             title="디자이너", role_key="designer"),
    ]
    return ids


def todo_sessions(conn):
    return sorted(t["session_id"] for t in conn.todos)


async def save_with_targets(conn, *targets, **overrides):
    metadata = {"policy_broadcast": True}
    if targets:
        metadata["policy_targets"] = targets[0]
    return await handover_store.upsert_handover_entry(**dict(save_kwargs(conn), metadata=metadata, **overrides))


def warned(caplog, event):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(event + " ")]


@pytest.mark.parametrize("targets", [
    (), (None,), ([],), ("",), ("   ",), ("*",), (" * ",), (["*", "*"],), (["*", ""],), ([" * "],),
])
async def test_policy_without_targets_creates_nothing(ledger, caplog, targets):
    conn, resolver, creator = ledger
    add_target_sessions(conn)
    with caplog.at_level("WARNING", logger=handover_store.logger.name):
        entry, changed = await save_with_targets(conn, *targets)
    assert changed and len(conn.events) == 1  # 핸드오버 저장 자체는 성공
    assert entry["policy_broadcast"] == {"created_sessions": 0, "skipped_reason": "no_targets"}
    assert conn.todos == [] and creator.await_count == 0
    resolver.assert_not_called()
    warnings = warned(caplog, "policy_broadcast_no_targets")
    assert len(warnings) == 1 and "entry_key=memory-policy" in warnings[0]


async def test_policy_target_string_asterisk_reaches_zero_sessions(ledger):
    conn, _, _ = ledger
    add_target_sessions(conn)
    conn.sessions[1]["title"] = "별표 * 가 든 제목"
    entry, _ = await save_with_targets(conn, "*")
    assert conn.todos == [] and entry["policy_broadcast"]["created_sessions"] == 0


@pytest.mark.parametrize("wildcard", [["*"], ("*",)])
async def test_policy_target_exact_wildcard_reaches_every_candidate(ledger, wildcard):
    conn, _, _ = ledger
    ids = add_target_sessions(conn)
    entry, _ = await save_with_targets(conn, wildcard)
    assert todo_sessions(conn) == sorted([PEER, *ids.values()])
    assert entry["policy_broadcast"] == {"created_sessions": 4}


async def test_policy_target_mixed_wildcard_is_ignored(ledger):
    conn, _, _ = ledger
    ids = add_target_sessions(conn)
    conn.sessions[1]["title"] = "별표 * 가 든 제목"
    entry, _ = await save_with_targets(conn, ["*", ids["scalping"][:8]])
    assert todo_sessions(conn) == [ids["scalping"]]
    assert entry["policy_broadcast"] == {"created_sessions": 1}


async def test_policy_target_plain_string_is_single_target(ledger):
    conn, _, _ = ledger
    ids = add_target_sessions(conn)
    entry, _ = await save_with_targets(conn, "#119")
    assert todo_sessions(conn) == [ids["scalping"]]
    assert entry["policy_broadcast"] == {"created_sessions": 1}


async def test_policy_broadcast_result_zero_when_todos_already_exist(ledger):
    conn, _, creator = ledger
    add_target_sessions(conn)
    conn.todos += [dict(session_id=s["id"], metadata={"entry_key": "memory-policy", "revision": 1})
                   for s in conn.sessions]
    entry, changed = await save_with_targets(conn, ["*"])
    assert changed and entry["policy_broadcast"] == {"created_sessions": 0}
    creator.assert_not_awaited()


@pytest.mark.parametrize(("targets", "expected"), [
    ((), {"created_sessions": 0, "skipped_reason": "no_targets"}),
    (("*",), {"created_sessions": 0, "skipped_reason": "no_targets"}),
    ((["*"],), {"created_sessions": 0}),
    ((["#119"],), {"created_sessions": 0}),
    ((["없는세션"],), {"created_sessions": 0}),
])
async def test_policy_unchanged_resave_reports_without_rebroadcast(ledger, targets, expected):
    conn, resolver, creator = ledger
    add_target_sessions(conn)
    await save_with_targets(conn, *targets)
    before = (len(conn.todos), creator.await_count, resolver.call_count)
    entry, changed = await save_with_targets(conn, *targets)
    assert not changed and entry["revision"] == 1 and len(conn.events) == 1
    assert entry["policy_broadcast"] == expected
    assert (len(conn.todos), creator.await_count, resolver.call_count) == before


@pytest.mark.parametrize("targets", [["*"], ["#119", "실매매엔진"]])
async def test_policy_all_sessions_failing_is_broadcast_failed(ledger, targets):
    conn, _, creator = ledger
    add_target_sessions(conn)
    creator.side_effect = RuntimeError("todo store unavailable")
    entry, changed = await save_with_targets(conn, targets)
    assert changed and len(conn.events) == 1 and creator.await_count >= 2
    assert entry["policy_broadcast"] == {"created_sessions": 0, "skipped_reason": "broadcast_failed"}


async def test_policy_partial_failure_reports_success_count(ledger, caplog):
    conn, _, creator = ledger
    ids = add_target_sessions(conn)
    success = creator.side_effect

    async def fail_engine(**kwargs):
        if kwargs["session_id"] == ids["engine"]:
            raise RuntimeError("one session unavailable")
        return await success(**kwargs)

    creator.side_effect = fail_engine
    with caplog.at_level("WARNING", logger=handover_store.logger.name):
        entry, _ = await save_with_targets(conn, ["*"])
    assert entry["policy_broadcast"] == {"created_sessions": 3}
    assert "failed=1 attempted=4" in warned(caplog, "policy_broadcast_session_failures")[0]


async def test_policy_duplicate_skip_plus_failure_reports_broadcast_failed(ledger):
    conn, _, creator = ledger
    ids = add_target_sessions(conn)
    conn.todos.append({
        "session_id": ids["scalping"],
        "metadata": {"source": "policy_broadcast", "entry_key": "memory-policy", "revision": 1},
    })
    creator.side_effect = RuntimeError("todo store unavailable")

    entry, _ = await save_with_targets(conn, [ids["scalping"], ids["engine"]])

    assert entry["policy_broadcast"] == {"created_sessions": 0, "skipped_reason": "broadcast_failed"}
    assert creator.await_count == 1


async def test_policy_target_success_plus_failure_reports_created_count(ledger, caplog):
    conn, _, creator = ledger
    ids = add_target_sessions(conn)
    success = creator.side_effect

    async def fail_engine(**kwargs):
        if kwargs["session_id"] == ids["engine"]:
            raise RuntimeError("todo store unavailable")
        return await success(**kwargs)

    creator.side_effect = fail_engine
    with caplog.at_level("WARNING", logger=handover_store.logger.name):
        entry, _ = await save_with_targets(conn, [ids["scalping"], ids["engine"]])

    assert entry["policy_broadcast"] == {"created_sessions": 1}
    assert "failed=1 attempted=2" in warned(caplog, "policy_broadcast_session_failures")[0]


async def test_policy_two_target_duplicates_report_zero_without_failure(ledger):
    conn, _, creator = ledger
    ids = add_target_sessions(conn)
    conn.todos += [
        {"session_id": session_id,
         "metadata": {"source": "policy_broadcast", "entry_key": "memory-policy", "revision": 1}}
        for session_id in (ids["scalping"], ids["engine"])
    ]

    entry, _ = await save_with_targets(conn, [ids["scalping"], ids["engine"]])

    assert entry["policy_broadcast"] == {"created_sessions": 0}
    creator.assert_not_awaited()


async def test_policy_targets_title_substring_only(ledger):
    conn, _, creator = ledger
    ids = add_target_sessions(conn)
    await handover_store.upsert_handover_entry(
        **dict(save_kwargs(conn), metadata={"policy_broadcast": True, "policy_targets": ["#119"]}))
    assert todo_sessions(conn) == [ids["scalping"]]
    assert creator.await_count == 1


async def test_policy_targets_match_role_key_and_session_id_prefix(ledger):
    conn, _, _ = ledger
    ids = add_target_sessions(conn)
    prefix = ids["designer"][:8]
    targets = ["ENGINE-owner", prefix, "trade"]  # role_key 대소문자 무시 · id 앞 8자 · role_key 부분 일치는 불가
    await handover_store.upsert_handover_entry(
        **dict(save_kwargs(conn), metadata={"policy_broadcast": True, "policy_targets": targets}))
    assert todo_sessions(conn) == sorted([ids["engine"], ids["designer"]])
    # 전체 id 도 매칭, 8자 미만 prefix 는 id 매칭에 쓰지 않는다.
    conn.todos.clear()
    conn.entry = None
    await handover_store.upsert_handover_entry(
        **dict(save_kwargs(conn), metadata={"policy_broadcast": True, "policy_targets": [ids["scalping"], ids["engine"][:7]]}))
    assert todo_sessions(conn) == [ids["scalping"]]


async def test_policy_targets_no_match_creates_nothing_and_warns(ledger, caplog):
    conn, _, creator = ledger
    add_target_sessions(conn)
    with caplog.at_level("WARNING", logger=handover_store.logger.name):
        entry, changed = await handover_store.upsert_handover_entry(
            **dict(save_kwargs(conn), metadata={"policy_broadcast": True, "policy_targets": ["없는세션"]}))
    assert changed and len(conn.events) == 1  # 핸드오버 저장 자체는 성공
    assert entry["policy_broadcast"] == {"created_sessions": 0}
    assert conn.todos == [] and creator.await_count == 0
    warnings = [r.getMessage() for r in caplog.records if "policy_broadcast_no_target_match" in r.getMessage()]
    assert len(warnings) == 1
    assert "memory-policy" in warnings[0] and "없는세션" in warnings[0]


@pytest.mark.parametrize("malformed", [[""], [" ", 119, None], {"a": 1}, 119])
async def test_policy_targets_malformed_never_widens_to_all_sessions(ledger, caplog, malformed):
    conn, _, creator = ledger
    add_target_sessions(conn)
    with caplog.at_level("WARNING", logger=handover_store.logger.name):
        entry, _ = await save_with_targets(conn, malformed)
    assert conn.todos == [] and creator.await_count == 0
    assert entry["policy_broadcast"] == {"created_sessions": 0, "skipped_reason": "no_targets"}
    assert warned(caplog, "policy_broadcast_no_targets")


async def test_policy_targets_exclude_source_session(ledger):
    conn, _, _ = ledger
    ids = add_target_sessions(conn)
    # 발신 세션(SOURCE)을 전체 id·제목으로 지목해도 제외, 다른 후보만 생성.
    conn.sessions[0]["title"] = "발신 세션 #119"
    targets = [SOURCE, "#119", ids["engine"]]
    await handover_store.upsert_handover_entry(
        **dict(save_kwargs(conn), metadata={"policy_broadcast": True, "policy_targets": targets}))
    assert SOURCE not in todo_sessions(conn)
    assert todo_sessions(conn) == sorted([ids["scalping"], ids["engine"]])


async def test_policy_targets_same_revision_replay_creates_no_duplicates(ledger):
    conn, _, creator = ledger
    ids = add_target_sessions(conn)
    kwargs = dict(save_kwargs(conn), metadata={"policy_broadcast": True, "policy_targets": ["#119", "실매매엔진"]})
    entry, changed = await handover_store.upsert_handover_entry(**kwargs)
    assert changed and todo_sessions(conn) == sorted([ids["scalping"], ids["engine"]])
    entry, changed = await handover_store.upsert_handover_entry(**kwargs)
    assert not changed and len(conn.todos) == 2
    await handover_store._broadcast_policy_todos(entry, pool=Pool(conn))  # 명시 재실행
    assert len(conn.todos) == 2 and creator.await_count == 2
    # 새 revision 은 대상 세션에만 다시 한 건씩.
    await handover_store.upsert_handover_entry(**dict(kwargs, body="갱신된 정책"))
    assert len(conn.todos) == 4
    assert {t["metadata"]["revision"] for t in conn.todos} == {1, 2}
    assert ids["designer"] not in todo_sessions(conn)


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
    assert entry["policy_broadcast"] == (
        {"created_sessions": 1} if failure == "one_session"
        else {"created_sessions": 0, "skipped_reason": "broadcast_failed"})


@pytest.mark.parametrize("value", [False, "false", None, 1])
async def test_normal_handover_does_not_broadcast(ledger, value):
    conn, resolver, creator = ledger
    kwargs = dict(save_kwargs(conn), metadata={"policy_broadcast": value})
    for _ in range(2):  # 신규 저장과 내용 동일 재저장 모두
        entry, _changed = await handover_store.upsert_handover_entry(**kwargs)
        assert "policy_broadcast" not in entry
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
