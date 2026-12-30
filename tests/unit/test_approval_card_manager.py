"""Manager decisions against private in-memory policy/card rows, including transaction races."""
import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api import project_docs
from app.core import db_pool
from app.services import approval_card_execution as execution
from app.services import approval_card_manager as manager
from app.services import doc_auto_resolve, next_step_proposals
from app.services import session_auto_approve_policy as policy
from tests.unit.test_approval_card_execution import DOCUMENT, MEMBER, SUBMISSION, ApprovalStore
from tests.unit.test_session_auto_approve_policy import (
    DB,
    NOW,
    OTHER_SESSION,
    OTHER_TENANT,
    SESSION,
    TENANT,
)

REASON = "담당 세션의 문서 초안 검토 결과를 확인했습니다"
PROJECT = {"project": "AADS", "scope": "single_call", "target": "target-fp", "file_fp": "file-fp"}


class ManagerDB(DB):
    """Translate PostgreSQL syntax only. The real predicates, writes and rollback run in SQLite."""

    def __init__(self):
        super().__init__()
        self.db.create_function("clock_timestamp", 0, lambda: NOW)
        self.db.create_function("btrim", 1, lambda value: value.strip() if value else value)
        self.db.executescript("""
            ALTER TABLE agent_permission_requests ADD COLUMN max_executions int;
            ALTER TABLE agent_permission_requests ADD COLUMN work_key text;
            ALTER TABLE agent_permission_requests ADD COLUMN source_message_id text;
            ALTER TABLE chat_deferred_reactions ADD COLUMN status text DEFAULT 'pending';
            ALTER TABLE chat_deferred_reactions ADD COLUMN created_at real DEFAULT (now());
            ALTER TABLE chat_deferred_reactions ADD COLUMN updated_at real;
            ALTER TABLE chat_sessions ADD COLUMN workspace_id text;
            ALTER TABLE chat_sessions ADD COLUMN role_key text;
            CREATE TABLE work_item_change_sets (
                id text, tenant_id text, project text, target_type text, target_id text, action text,
                base_version int, patch text, patch_hash text, rationale text, expected_effect text, rollback_plan text,
                risk_tier text, state text, requested_by text, decided_by text, decided_at real, updated_at real,
                environment text, risk_factors text
            );
            CREATE TABLE work_item_change_set_approval_routes (
                id text, tenant_id text, project text, change_set_id text, required_role text,
                approval_request_id text, state text, decided_at real
            );
            CREATE TABLE work_item_change_set_approval_decisions (
                tenant_id text, project text, change_set_id text, route_id text, actor_session_id text,
                decision text, reason text, UNIQUE (tenant_id, route_id, actor_session_id)
            );
            CREATE TABLE work_item_events (
                tenant_id text, project text, aggregate_type text, aggregate_id text, event_type text,
                actor_session_id text, actor_role_key text, payload text, correlation_id text, causation_id text
            );
            CREATE TABLE work_items (id text, tenant_id text, project text, title text);
            CREATE TABLE milestones (id text, tenant_id text, project text, title text);
            CREATE TABLE goals (id text, tenant_id text, project text, title text);
            CREATE TABLE chat_workspaces (id text, tenant_id text, project_key text, name text, display_name text);
            CREATE TABLE tenants (id text, kind text, status text, deleted_at text);
            CREATE TABLE tenant_memberships (id text, tenant_id text, user_id text, role text, status text, deleted_at text);
            CREATE TABLE saas_users (id text, email text, role text, status text, deleted_at text);
            CREATE TABLE project_document_heads (id text, tenant_id text, project_key text, document_key text,
                                                  latest_revision_id text);
            ALTER TABLE chat_messages ADD COLUMN cost real;
            ALTER TABLE chat_messages ADD COLUMN tokens_in int;
            ALTER TABLE chat_messages ADD COLUMN tokens_out int;
            ALTER TABLE chat_messages ADD COLUMN sources text;
            ALTER TABLE chat_messages ADD COLUMN tools_called text;
        """)
        self.db.execute("INSERT INTO tenants VALUES (?,?, 'active', NULL)", (TENANT, MEMBER["tenant_kind"]))
        self.db.execute("INSERT INTO saas_users VALUES ('ceo',?, 'ceo','active',NULL)", (MEMBER["email"],))
        self.db.execute("INSERT INTO tenant_memberships VALUES ('m',?, 'ceo','owner','active',NULL)", (TENANT,))
        self.db.execute("INSERT INTO chat_workspaces VALUES ('manager',?,'CEO','[CEO] 통합지시',NULL)", (TENANT,))
        self.db.execute("INSERT INTO chat_workspaces VALUES ('requester',?,'AADS','[AADS] 개발',NULL)", (TENANT,))
        self.db.execute("UPDATE chat_sessions SET workspace_id='manager'")
        self.db.execute("INSERT INTO chat_sessions(id, tenant_id, workspace_id) VALUES (?,?,'requester')",
                        (OTHER_SESSION, TENANT))
        self.policy_id = self.grant(excluded=[policy.MANAGER_DECIDE_MARKER], max_count=1)
        self.card_id = self.card(session=OTHER_SESSION, scope=PROJECT)

    def is_in_transaction(self):
        # DB.transaction serializes independent logical connections on the SQLite handle.
        return self.transaction_owner is asyncio.current_task()

    def query(self, sql, args):
        if "pg_advisory_xact_lock" in sql:
            assert self.is_in_transaction()
            return self.db.execute("SELECT 1")
        sql = sql.replace("isfinite(expires_at)", "expires_at < 1e30")
        sql = sql.replace(
            "to_char(expires_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI:SS')",
            "datetime(expires_at, 'unixepoch', '+9 hours')",
        )
        sql = sql.replace("approval_scope || $3::jsonb", "json_patch(approval_scope,$3)")
        sql = sql.replace(" FOR UPDATE OF p", "").replace(" FOR UPDATE OF a", "")
        sql = sql.replace(" FOR UPDATE OF c", "").replace("FOR UPDATE LIMIT", "LIMIT")
        sql = sql.replace(" FOR SHARE OF m, u, t", "").replace(" FOR SHARE OF s,w", "")
        sql = sql.replace("approval_scope || $6::jsonb", "json_patch(approval_scope,$6)")
        sql = sql.replace("jsonb_set(approval_scope, '{doc_auto_resolve}', $4::jsonb)",
                          "json_set(approval_scope, '$.doc_auto_resolve', json($4))")
        sql = sql.replace("$3::text = ANY(p.excluded_categories)",
                          "EXISTS(SELECT 1 FROM json_each(p.excluded_categories) WHERE value=$3)")
        sql = sql.replace("LEAST(", "min(").replace("interval '2 hours'", "7200").replace("::timestamptz", "")
        if "SET decision=$3" in sql:
            args = (*args[:6], args[6].timestamp())
        if "SET approval_scope = approval_scope || jsonb_build_object(" in sql:
            sql = sql[:sql.index("SET approval_scope")] + (
                "SET approval_scope=json_set(approval_scope,'$.used',1) " + sql[sql.index("WHERE id = $1::uuid"):]
            )
            sql = sql.replace("::int", "")
        if "SELECT id::text AS id, tenant_id, decided_by, max_executions" in sql:
            sql = sql[:sql.index("AND COALESCE(gate_source")] + "AND work_key=$1 LIMIT 1"
            sql = sql.replace("::int", "")
        return super().query(sql, args)

    async def decide(self, card_id=None, decision="approved", reason=REASON):
        return await manager.decide_managed_card(self, TENANT, SESSION, card_id or self.card_id, decision, reason)


@pytest.fixture
def chat_db(monkeypatch):
    db = ManagerDB()
    monkeypatch.setattr(db_pool, "get_pool", lambda: db)
    return db


@pytest.fixture
def db(monkeypatch, chat_db):
    monkeypatch.setattr(project_docs, "_notify_chat_of_approval_decision", AsyncMock(return_value={"status": "recorded"}))
    return chat_db


@pytest.mark.parametrize("decision,used", [("approved", 1), ("rejected", 0)])
async def test_single_decision_and_audit(db, decision, used):
    result = await db.decide(decision=decision)
    row = db.state(db.card_id)
    assert result["decision"] == row["decision"] == decision
    assert row["decided_by"] == f"manager:{db.policy_id}"
    assert row["max_executions"] == 1
    assert json.loads(row["approval_scope"]) == {
        **PROJECT, "scope": "single", "used": 0, "manager_session_id": SESSION, "manager_reason": REASON,
    }
    assert db.grant_state(db.policy_id)["used_count"] == used
    assert project_docs._notify_chat_of_approval_decision.call_args.kwargs["managed"]
    assert (await db.decide())["status"] == "needs_ceo"
    project_docs._notify_chat_of_approval_decision.assert_awaited_once()


@pytest.mark.parametrize("reason", ["", " 12345  6789 ", "a\tb\nc d e f g h i", None])
async def test_reason_required(db, reason):
    with pytest.raises(ValueError):
        await db.decide(reason=reason)
    assert db.state(db.card_id)["decision"] == "pending"


@pytest.mark.parametrize("same_card", [True, False])
async def test_racing_decisions_only_spend_once(db, same_card):
    second = db.card_id if same_card else db.card(session=OTHER_SESSION, scope=PROJECT)
    results = await asyncio.gather(db.decide(), db.decide(second))
    assert sorted(r["status"] for r in results) == ["approved", "needs_ceo"]
    assert db.grant_state(db.policy_id)["used_count"] == 1
    project_docs._notify_chat_of_approval_decision.assert_awaited_once()


async def test_debit_failure_rolls_back_card(db, monkeypatch):
    monkeypatch.setattr(policy, "consume_policy", AsyncMock(return_value=None))
    with pytest.raises(RuntimeError):
        await db.decide()
    assert db.state(db.card_id)["decision"] == "pending"
    project_docs._notify_chat_of_approval_decision.assert_not_awaited()


@pytest.mark.parametrize("sql", [
    "UPDATE session_auto_approve_policies SET enabled=false",
    "UPDATE session_auto_approve_policies SET excluded_categories='[]'",
    "UPDATE session_auto_approve_policies SET expires_at=now()",
    "UPDATE session_auto_approve_policies SET used_count=max_count",
    "UPDATE session_auto_approve_policies SET expires_at=NULL",
    "UPDATE session_auto_approve_policies SET max_count=NULL",
    "UPDATE chat_workspaces SET name='CEO' WHERE id='manager'",
    "UPDATE chat_workspaces SET project_key='AADS' WHERE id='manager'",
    "UPDATE tenant_memberships SET status='suspended'",
    "UPDATE saas_users SET role='member'",
    "UPDATE agent_permission_requests SET expires_at=now()",
])
async def test_invalid_authority_or_expired_card_leaves_pending(db, sql):
    db.db.execute(sql)
    before = db.state(db.card_id)
    for decision in ("approved", "rejected"):
        assert (await db.decide(decision=decision))["status"] == "needs_ceo"
    assert db.state(db.card_id) == before
    project_docs._notify_chat_of_approval_decision.assert_not_awaited()


@pytest.mark.parametrize("fields", [
    {"session": SESSION}, {"tenant": OTHER_TENANT}, {"gate": "live_trading"},
    {"gate": "scheduled_job"}, {"risk": "critical"}, {"action": "save_browser_credential"},
    {"action": "vault_credential_input"}, {"action": "approve_work_recipe_registration"},
    {"action": "deploy_safe"}, {"action": "restart_service"}, {"action": "db_safe_write"},
    {"action": "payment"}, {"action": "unknown"}, {"gate": "goal_workflow", "scope": {"required_role": "ceo"}},
    {"scope": {"policy_manual_kinds": ["approval_gate_change"]}},
    {"scope": {"policy_class_reason": "credentials"}}, {"scope": {"estimated_cost_usd": "5.01"}},
    {"scope": {"estimated_cost_usd": "NaN"}}, {"scope": {"project": ""}}, {"scope": {"project": "unknown"}},
    {"scope": {"scope": "project"}}, {"scope": {"scope": "mission"}}, {"scope": {"scope": "session"}},
    {"scope": {"exec_tool": "deploy_safe"}}, {"scope": {"policy_tool_raw": ["bad"]}},
    {"action": "next_step", "gate": "next_step", "scope": {"policy_class_reason": "destructive_delete"}},
    {"action": "next_step", "gate": "next_step", "scope": {"policy_class_reason": "process_stop"}},
    {"action": "next_step", "gate": "next_step", "scope": {"policy_class_reason": "cost_payment"}},
    {"action": "next_step", "gate": "next_step", "scope": {"policy_class_reason": "approval_gate"}},
])
async def test_needs_ceo_on_approval_and_rejection(db, fields):
    fields = dict(fields)
    card = db.card(session=fields.pop("session", OTHER_SESSION), scope={**PROJECT, **fields.pop("scope", {})},
                   **fields)
    db.db.execute("UPDATE agent_permission_requests SET action_summary='안전한 읽기 작업' WHERE id=?", (card,))
    for decision in ("approved", "rejected"):
        result = await db.decide(card, decision)
        assert result["status"] == "needs_ceo" and result["reason"]
    assert db.state(card)["decision"] == "pending"
    assert db.grant_state(db.policy_id)["used_count"] == 0


@pytest.mark.parametrize("project", ["GO100", "kis", "[GO100] 백억이", "자동매매"])
@pytest.mark.parametrize("workspace", [True, False])
async def test_protected_projects_hidden_and_denied_for_both_decisions(db, project, workspace):
    if workspace:
        db.db.execute("UPDATE chat_workspaces SET project_key=? WHERE id='requester'", (project,))
    else:
        db.db.execute("UPDATE agent_permission_requests SET approval_scope=?", (json.dumps({"project": project}),))
    assert await manager.list_managed_cards(db, TENANT, SESSION) == {"decidable": [], "needs_ceo": []}
    for decision in ("approved", "rejected"):
        assert await db.decide(decision=decision) == {"status": "needs_ceo", "reason": "protected_project"}


async def test_list_only_visible_pending_cards_with_reasons(db):
    blocked = db.card(session=OTHER_SESSION, action="deploy_safe", scope=PROJECT)
    db.card(tenant=OTHER_TENANT, session=OTHER_SESSION, scope=PROJECT)
    cards = await manager.list_managed_cards(db, TENANT, SESSION)
    assert [x["id"] for x in cards["decidable"]] == [db.card_id]
    assert [(x["id"], x["reason"]) for x in cards["needs_ceo"]] == [(blocked, "production_deploy")]


async def test_direct_card_preserves_bound_payload_and_dispatches_once(db, monkeypatch):
    step = next_step_proposals._normalize({
        "title": "문서 등록", "tool": "canonical_document_register", "tool_input": DOCUMENT,
    }, 0)
    metadata = next_step_proposals._card_policy_metadata(step)
    scope = {**PROJECT, **metadata, **execution.direct_payload(step, metadata)}
    card = db.card(session=OTHER_SESSION, action="next_step", gate="next_step", scope=scope)
    dispatch = AsyncMock(return_value={"status": "succeeded"})
    monkeypatch.setattr(execution, "execute_approved_card", dispatch)
    await db.decide(card)
    stored = json.loads(db.state(card)["approval_scope"])
    assert stored["exec_input"] == DOCUMENT
    assert stored["exec_tool"] == "canonical_document_register"
    assert stored["approval_execution"]["status"] == "pending"
    dispatch.assert_awaited_once_with(card, TENANT)


@pytest.mark.parametrize("sql", [
    "UPDATE session_auto_approve_policies SET enabled=false",
    "UPDATE session_auto_approve_policies SET expires_at=now()",
    "UPDATE session_auto_approve_policies SET excluded_categories='[]'",
    "UPDATE tenant_memberships SET role='member'",
    "UPDATE saas_users SET status='disabled'",
])
async def test_execution_rechecks_original_policy_and_owner_including_last_debit(db, sql, monkeypatch):
    # Execution now re-reads the actual approved card as well as its grant.
    step = next_step_proposals._normalize({
        "title": "문서 등록", "tool": "canonical_document_register", "tool_input": DOCUMENT,
    }, 0)
    metadata = next_step_proposals._card_policy_metadata(step)
    scope = {**PROJECT, **metadata, **execution.direct_payload(step, metadata)}
    card_id = db.card(session=OTHER_SESSION, action="next_step", gate="next_step", scope=scope)
    monkeypatch.setattr(execution, "execute_approved_card", AsyncMock())
    assert (await db.decide(card_id))["status"] == "approved"
    card = execution.DirectExecution(card_id, TENANT, OTHER_SESSION, "manager:" + db.policy_id,
                                     "canonical_document_register", "lease", manager_session_id=SESSION)
    grant = db.grant_state(db.policy_id)
    assert grant["used_count"] == grant["max_count"] == 1
    assert (await execution._execution_context(db, card))["user"]["user_id"] == "ceo"
    db.db.execute(sql)
    with pytest.raises(HTTPException) as exc:
        await execution._execution_context(db, card, lock=True)
    assert exc.value.status_code == 403


async def test_revocation_between_decision_and_claim_prevents_dispatch(db, monkeypatch):
    from tests.unit.test_approval_card_execution import CARD
    from tests.unit.test_approval_card_execution import SESSION as store_session
    from tests.unit.test_approval_card_execution import TENANT as EXEC_TENANT

    class Store(ApprovalStore):
        async def fetchrow(self, sql, *args):
            if "FROM agent_permission_requests a" in sql:
                row = await db.fetchrow(sql, TENANT, db.card_id)
                scope = json.loads(row["approval_scope"])
                row.update(requested_by=store_session, approval_scope={**scope, "exec_tool": self.tool})
                return row
            if "FROM session_auto_approve_policies" in sql:
                assert args == (EXEC_TENANT, SESSION, policy.MANAGER_DECIDE_MARKER, db.policy_id)
                return await db.fetchrow(sql, TENANT, *args[1:])
            row = await super().fetchrow(sql, *args)
            scope = json.loads(row["scope_json"])
            row["scope_json"] = json.dumps({**scope, "manager_session_id": SESSION})
            return row

    store = Store()
    store.decided_by = "manager:" + db.policy_id
    assert (await db.decide())["status"] == "approved"
    assert db.grant_state(db.policy_id)["used_count"] == 1
    db.db.execute("UPDATE session_auto_approve_policies SET enabled=false")
    dispatch = AsyncMock()
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)
    monkeypatch.setattr("app.services.runner_todo_sync.finish_direct_approval_todo", AsyncMock())
    result = await execution.execute_approved_card(CARD, EXEC_TENANT)
    assert result == {"status": "failed", "reason": "approval_card_policy_disabled_or_expired"}
    dispatch.assert_not_awaited()


@pytest.mark.parametrize("instruction", [
    "DEPLOY_POLICY: bluegreen\nPUSH_ONLY: true", "PUSH_ONLY: true\nDEPLOY_POLICY: push_only\n마이그레이션 적용",
    "PUSH_ONLY: true\nDEPLOY_POLICY: push_only\n승인 게이트 설정 변경",
])
async def test_unsafe_executable_instruction_overrides_safe_metadata(db, instruction):
    step = next_step_proposals._normalize({
        "title": "테스트", "tool": "pipeline_runner_submit", "tool_input": SUBMISSION,
    }, 0)
    metadata = next_step_proposals._card_policy_metadata(step)
    scope = {**PROJECT, **metadata, "exec_tool": "pipeline_runner_submit",
             "exec_input": {**SUBMISSION, "instruction": instruction}}
    card = db.card(session=OTHER_SESSION, action="next_step", gate="next_step", scope=scope)
    assert (await db.decide(card))["status"] == "needs_ceo"
    assert db.state(card)["decision"] == "pending"


async def test_document_card_requires_server_binding_and_only_submits_once(db, monkeypatch):
    revision_id = str(uuid4())
    binding = {"project": "AADS", "document_key": "doc", "revision_id": revision_id, "option": "revise"}
    db.db.execute("INSERT INTO project_document_heads VALUES (?,?,?,?,?)", (str(uuid4()), TENANT, "AADS", "doc", revision_id))
    async def issue(session_id, steps, context, tenant_id, *, require_card):
        assert require_card and tenant_id == TENANT
        step = next_step_proposals._normalize(steps[0], 0)
        scope = {**PROJECT, **next_step_proposals._card_policy_metadata(step)}
        card = db.card(session=session_id, action="next_step", gate="next_step", risk=step["risk"], scope=scope)
        db.db.execute("UPDATE agent_permission_requests SET action_summary=? WHERE id=?",
                      (next_step_proposals._summary_of(step, context), card))
        assert (await db.decide(card))["status"] == "needs_ceo"
        return {"cards": [{"id": card}]}

    monkeypatch.setattr(next_step_proposals, "propose", issue)
    monkeypatch.setattr(doc_auto_resolve, "find_card", AsyncMock(return_value=None))
    submit = AsyncMock(return_value={"job_id": "runner-12345678"})
    monkeypatch.setattr(doc_auto_resolve, "_submit_locked", submit)
    created = await doc_auto_resolve.create_card(
        db, TENANT, "AADS", {"document_key": "doc"},
        {"id": revision_id, "title": "설계 문서", "source_session_id": OTHER_SESSION},
        doc_auto_resolve.Resolution("ceo_card"),
    )
    card = created["card_id"]
    assert json.loads(db.state(card)["approval_scope"])["doc_auto_resolve"] == binding
    results = await asyncio.gather(db.decide(card), db.decide(card))
    assert sorted(r["status"] for r in results) == ["approved", "needs_ceo"]
    submit.assert_awaited_once()
    assert submit.await_args.kwargs["feedback"].startswith("관리 세션이 대리 승인한 안")
    assert project_docs._notify_chat_of_approval_decision.call_args.kwargs["card_execution"] == {
        "status": "document_submitted", "job_id": "runner-12345678",
    }


@pytest.mark.parametrize("decision, label", [("approved", "대리 승인"), ("rejected", "대리 거절")])
async def test_requester_chat_note_and_prompt_use_manager_identity(chat_db, monkeypatch, decision, label):
    from app.services import chat_service

    db = chat_db
    trigger = AsyncMock()
    monkeypatch.setattr(chat_service, "trigger_ai_reaction", trigger)
    db.db.execute(
        """UPDATE agent_permission_requests SET decision=?, decided_by='manager:grant',
           action_summary='문서 열람', approval_scope=? WHERE id=?""",
        (decision, json.dumps({**PROJECT, "scope": "single"}), db.card_id),
    )
    result = await project_docs._notify_chat_of_approval_decision(
        session_id=OTHER_SESSION, request_id=db.card_id, tool="read_file", summary="문서 열람",
        decision=decision, scope="single", grant_executions=1, hours=2, managed=True,
    )
    note = db.db.execute("SELECT content FROM chat_messages").fetchone()[0]
    assert "관리 세션 " + label in note
    trigger.assert_not_awaited()
    prompt = db.db.execute(
        "SELECT system_message FROM chat_deferred_reactions WHERE id=?", (result["queue_id"],)
    ).fetchone()[0]
    assert "관리 세션이 " + label in prompt
    assert "요청 내용: 문서 열람" in prompt


def test_mixed_batch_identifies_delegated_approval():
    prompt = project_docs._next_step_decision_prompt([
        {"decision": "approved", "active": True, "decided_by": "manager:grant", "action_summary": "문서 확인"},
        {"decision": "approved", "active": True, "decided_by": "user", "action_summary": "검토"},
    ])
    assert "관리 세션 대리 승인" in prompt and "대표님" not in prompt
