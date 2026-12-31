"""Exercise manager grants and workflow writes against the in-memory card store."""
import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api import project_docs
from app.services import approval_card_execution as execution
from app.services import approval_card_manager as manager
from app.services import changeset_card_decision
from app.services import goal_workflow_approval as workflow
from app.services import live_trading_guard, next_step_proposals
from app.services import session_auto_approve_policy as policy
from tests.unit.test_approval_card_execution import DOCUMENT
from tests.unit.test_secret_write_approval_gate import INPUT, TOOL
from tests.unit.test_approval_card_manager import (
    OTHER_SESSION,
    OTHER_TENANT,
    PROJECT,
    REASON,
    SESSION,
    TENANT,
    ManagerDB,
)

STRUCTURED = {"target": "지정한 대상", "impact": "해당 요청 한 건", "rollback": "기존 상태 복원"}
MANAGER = policy.MANAGER_DECIDE_MARKER
V2 = policy.OPT_IN_V2_MARKER


@pytest.fixture
def db(monkeypatch):
    from app.core import db_pool

    store = ManagerDB()
    monkeypatch.setattr(db_pool, "get_pool", lambda: store)
    monkeypatch.setattr(project_docs, "_notify_chat_of_approval_decision", AsyncMock(return_value={"status": "recorded"}))
    return store


def permissions(db, *markers):
    db.db.execute("UPDATE session_auto_approve_policies SET excluded_categories=?", (json.dumps(markers),))


def workspace(db, project, *, role="CEO"):
    db.db.execute("UPDATE chat_workspaces SET project_key='GO100', name='[GO100] 백억이' WHERE id='manager'")
    db.db.execute("UPDATE chat_sessions SET role_key=? WHERE id=?", (role, SESSION))
    db.db.execute("UPDATE chat_workspaces SET project_key=?, name=? WHERE id='requester'", (project, project))
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=?",
                  (json.dumps({**PROJECT, "project": project}),))


@pytest.mark.parametrize("project", ["GO100", "KIS"])
async def test_trading_manager_decides_only_trading_cards(db, project):
    workspace(db, project)
    cards = await manager.list_managed_cards(db, TENANT, SESSION)
    assert [card["id"] for card in cards["decidable"]] == [db.card_id]
    assert (await db.decide())["status"] == "approved"


@pytest.mark.parametrize("project,scope_project", [("AADS", "AADS"), ("KIS", "AADS"),
                                                   ("AADS", "GO100"), ("GO100", "unknown")])
async def test_trading_manager_denies_outside_and_ambiguous_cards(db, project, scope_project):
    workspace(db, project)
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=?", (json.dumps({"project": scope_project}),))
    permissions(db, MANAGER, "opt_in:any")
    for decision in ("approved", "rejected"):
        assert (await db.decide(decision=decision))["status"] == "needs_ceo"
    assert db.state(db.card_id)["decision"] == "pending"


async def test_trading_manager_must_be_ceo(db):
    workspace(db, "GO100", role="project_lead")
    assert (await db.decide())["status"] == "needs_ceo"


async def test_conflicting_workspace_label_blocks_both_decisions(db):
    db.db.execute("UPDATE chat_workspaces SET display_name='[SF] 개발' WHERE id='requester'")
    for decision in ("approved", "rejected"):
        assert await db.decide(decision=decision) == {"status": "needs_ceo", "reason": "unknown_project"}


@pytest.mark.parametrize("kind,fields", [
    ("critical_risk", {"risk": "critical"}),
    ("destructive_delete", {"action": "delete_file"}),
    ("approval_gate_change", {"scope": {"policy_class_reason": "approval_gate"}}),
    ("live_trading_order", {"gate": "live_trading", "action": "kis_order", "risk": "high"}),
    ("destructive_delete", {"scope": {"policy_manual_kinds": ["destructive_delete"]}}),
    ("credentials", {"scope": {"policy_class_reason": "credentials"}}),
    ("approval_gate_change", {"action": "approve_work_recipe_registration"}),
])
async def test_manual_kinds_require_specific_opt_in(db, kind, fields):
    marker = "opt_in:manual:" + kind
    card = db.card(session=OTHER_SESSION, **{**fields, "scope": {**PROJECT, **fields.get("scope", {})}})
    permissions(db, MANAGER, V2, "opt_in:any")
    for decision in ("approved", "rejected"):
        assert await db.decide(card, decision, STRUCTURED) == {"status": "needs_ceo", "reason": marker}
    permissions(db, V2, marker)
    assert (await db.decide(card, reason=STRUCTURED))["reason"] == MANAGER
    permissions(db, MANAGER, V2, marker)
    assert (await db.decide(card, reason=STRUCTURED))["status"] == "approved"
    assert db.grant_state(db.policy_id)["used_count"] == 1


@pytest.fixture
def all_permissions(db):
    permissions(db, MANAGER, policy.OPT_IN_MARKER, V2, "opt_in:any",
                "opt_in:goal_work_registration", "opt_in:goal_state_verified",
                *("opt_in:manual:" + kind for kind in policy._ALWAYS_MANUAL_CATEGORIES))


async def assert_human_only(db, card, reason):
    listed = await manager.list_managed_cards(db, TENANT, SESSION)
    assert card not in {item["id"] for item in listed["decidable"]}
    assert [(item["id"], item["reason"]) for item in listed["needs_ceo"]] == [(card, reason)]
    for decision in ("approved", "rejected"):
        assert await db.decide(card, decision, STRUCTURED) == {"status": "needs_ceo", "reason": reason}
    assert db.state(card)["decision"] == "pending"
    assert db.grant_state(db.policy_id)["used_count"] == 0
    project_docs._notify_chat_of_approval_decision.assert_not_awaited()


async def test_secret_gate_card_requires_human_with_all_markers(db, all_permissions, monkeypatch):
    # Capture the actual INSERT bindings, including the gate's redacted summary.
    insert = AsyncMock(side_effect=[None, "issued"])
    monkeypatch.setattr(db, "fetchval", insert)
    monkeypatch.setattr(next_step_proposals, "_current_bubble_id", AsyncMock(return_value=None))
    assert await live_trading_guard.request_approval(
        TOOL, INPUT, "test", session_id=OTHER_SESSION, tenant_id=TENANT,
    ) == "issued"
    sql, *args = insert.await_args.args
    assert "INSERT INTO agent_permission_requests" in sql
    tenant, key, tool, summary, session, scope, risk, decision, gate, tier, _ = args
    assert key.startswith("secret:") and json.loads(scope)["target"] == key
    assert (decision, tier, risk) == ("pending", "approve", "critical")
    card = db.card(tenant=tenant, session=session, action=tool, risk=risk, gate=gate, scope=json.loads(scope))
    db.db.execute("UPDATE agent_permission_requests SET work_key=?, action_summary=? WHERE id=?",
                  (key, summary, card))
    await assert_human_only(db, card, "secret_write_requires_ceo")


@pytest.mark.parametrize("action,scope,reason", [
    ("save_browser_credential", {}, "secret_write_requires_ceo"),
    ("vault_credential_input", {}, "vault_credential_input"),
    ("next_step", {"policy_tool_raw": "save_browser_credential"}, "secret_write_requires_ceo"),
    ("next_step", {"policy_tool_raw": TOOL, "tool_input": INPUT}, "secret_write_requires_ceo"),
    ("write_remote_file", {"tool_input": {"path": "/srv/app/.env"}}, "secret_write_requires_ceo"),
])
async def test_secret_storage_never_delegated(db, all_permissions, action, scope, reason):
    card = db.card(session=OTHER_SESSION, action=action, scope={**PROJECT, **scope})
    await assert_human_only(db, card, reason)


@pytest.mark.parametrize("module", [
    "approval_card_manager", "approval_card_execution", "changeset_card_decision", "session_auto_approve_policy",
])
def test_manager_code_is_protected_from_goal_preapproval(module):
    assert live_trading_guard.is_approval_protected_path(f"app/services/{module}.py")


@pytest.mark.parametrize("category,fields", [
    ("production_deploy", {"action": "deploy_safe", "risk": "high"}),
    ("db_write", {"action": "db_safe_write", "risk": "high"}),
    ("cost_over_5", {"action": "payment"}),
    ("cost_over_5", {"scope": {"estimated_cost_usd": "5.01"}}),
    ("external_send", {"action": "send_email"}),
])
async def test_selectable_categories_respect_effective_exclusions(db, category, fields):
    card = db.card(session=OTHER_SESSION, **{**fields, "scope": {**PROJECT, **fields.get("scope", {})}})
    permissions(db, MANAGER, V2, "opt_in:any", category)
    assert (await db.decide(card, reason=STRUCTURED))["reason"] == category
    permissions(db, MANAGER, V2)
    assert (await db.decide(card, reason=STRUCTURED))["status"] == "approved"


async def test_unknown_needs_any_and_never_overrides_human_only_cards(db):
    card = db.card(session=OTHER_SESSION, action="unknown", scope=PROJECT)
    assert (await db.decide(card))["reason"] == "opt_in:any"
    permissions(db, MANAGER, V2, "opt_in:any", "opt_in:manual:credentials")
    vault = db.card(session=OTHER_SESSION, action="vault_credential_input", scope=PROJECT)
    own = db.card(session=SESSION, scope={**PROJECT, "project": "CEO"})
    for decision in ("approved", "rejected"):
        assert (await db.decide(vault, decision))["reason"] == "vault_credential_input"
        assert "session_auto_approve_policy" in (await db.decide(own, decision))["reason"]
    assert (await db.decide(card))["status"] == "approved"
    with pytest.raises(HTTPException):
        policy.require_human_owner({"auth_type": "agent", "is_admin": True, "user_id": "ceo"})


@pytest.mark.parametrize("gate", ["vault_credential_input", "goal_workflow", "save_browser_credential"])
async def test_session_policy_cannot_bypass_secure_input_or_workflow(db, gate):
    permissions(db, MANAGER, V2, "opt_in:any", "opt_in:manual:credentials")
    card = db.card(session=SESSION, action=gate, gate=gate, scope={"project": "CEO"})
    assert await policy.apply_policy(db, card, TENANT, SESSION) is None
    assert db.state(card)["decision"] == "pending"


async def test_session_policy_cannot_auto_approve_secret_binding(db, all_permissions):
    card = db.card(session=SESSION, action=TOOL, gate="live_trading", risk="critical",
                   scope={"project": "CEO", "policy_class_reason": "credentials", "policy_manual_kinds": []})
    db.db.execute("UPDATE agent_permission_requests SET work_key='secret:binding' WHERE id=?", (card,))
    assert await policy.apply_policy(db, card, TENANT, SESSION) is None
    assert db.state(card)["decision"] == "pending"
    assert db.grant_state(db.policy_id)["used_count"] == 0


async def test_manager_cannot_expand_any_policy(db, monkeypatch):
    edit = AsyncMock()
    monkeypatch.setattr(policy, "put_policy", edit)
    permissions(db, MANAGER, V2, "opt_in:any", "opt_in:manual:approval_gate_change")
    card = db.card(session=OTHER_SESSION, action="approval_gate_change", scope=PROJECT)
    before = db.grant_state(db.policy_id)
    assert (await db.decide(card))["status"] == "approved"
    assert db.grant_state(db.policy_id) == {**before, "used_count": 1}
    edit.assert_not_awaited()


@pytest.mark.parametrize("missing", ["target", "impact", "rollback"])
async def test_combined_risk_and_structured_reason(db, missing):
    card = db.card(session=OTHER_SESSION, action="kis_order", gate="live_trading", risk="critical", scope=PROJECT)
    permissions(db, MANAGER, V2, "opt_in:manual:critical_risk", "opt_in:any")
    assert (await db.decide(card, reason=STRUCTURED))["reason"] == "opt_in:manual:live_trading_order"
    permissions(db, MANAGER, V2, "opt_in:manual:critical_risk", "opt_in:manual:live_trading_order")
    for reason in (REASON, {**STRUCTURED, missing: " "}, {**STRUCTURED, missing: None}):
        assert (await db.decide(card, reason=reason))["status"] == "needs_ceo"
    assert (await db.decide(card, reason=STRUCTURED))["status"] == "approved"


async def test_high_risk_db_write_requires_structured_reason(db, all_permissions):
    card = db.card(session=OTHER_SESSION, action="db_safe_write", risk="high", scope=PROJECT)
    assert await db.decide(card) == {"status": "needs_ceo", "reason": "structured_reason_required: target, impact, rollback"}
    assert (await db.decide(card, reason=STRUCTURED))["status"] == "approved"


async def test_direct_execution_rechecks_category_before_dispatch(db, monkeypatch):
    step = next_step_proposals._normalize({
        "title": "문서 등록", "tool": "canonical_document_register", "tool_input": DOCUMENT,
    }, 0)
    metadata = next_step_proposals._card_policy_metadata(step)
    scope = {**PROJECT, **metadata, **execution.direct_payload(step, metadata)}
    card_id = db.card(session=OTHER_SESSION, action="next_step", gate="next_step", scope=scope)
    permissions(db, MANAGER, V2)
    monkeypatch.setattr(execution, "execute_approved_card", AsyncMock())
    assert (await db.decide(card_id))["status"] == "approved"
    card = execution.DirectExecution(card_id, TENANT, OTHER_SESSION, "manager:" + db.policy_id,
                                     scope["exec_tool"], "lease", manager_session_id=SESSION)
    assert (await execution._execution_context(db, card))["user"]["user_id"] == "ceo"
    permissions(db, MANAGER, V2, "doc_draft")
    with pytest.raises(HTTPException, match="doc_draft"):
        await execution._execution_context(db, card)


async def test_document_submission_rechecks_permission_after_decision(db, monkeypatch):
    from app.services import doc_auto_resolve

    revision = str(uuid4())
    binding = {"project": "AADS", "document_key": "doc", "revision_id": revision, "option": "revise"}
    db.db.execute("INSERT INTO project_document_heads VALUES (?,?,?,?,?)", (str(uuid4()), TENANT, "AADS", "doc", revision))
    scope = {**PROJECT, "doc_auto_resolve": binding, "policy_tool_raw": "", "policy_class_reason": "auto_class",
             "policy_manual_kinds": ["credentials"]}
    card = db.card(session=OTHER_SESSION, action="next_step", gate="next_step", risk="medium", scope=scope)
    db.db.execute("UPDATE agent_permission_requests SET action_summary=? WHERE id=?",
                  (doc_auto_resolve.card_marker("AADS", "doc", revision, "revise"), card))
    permissions(db, MANAGER, V2, "opt_in:manual:credentials")
    finish = project_docs.finish_card_decision

    async def revoke(*args, **kwargs):
        permissions(db, MANAGER, V2)
        return await finish(*args, **kwargs)

    monkeypatch.setattr(project_docs, "finish_card_decision", revoke)
    submit = AsyncMock()
    monkeypatch.setattr(doc_auto_resolve, "on_card_approved", submit)
    assert (await db.decide(card))["status"] == "approved"
    submit.assert_not_awaited()
    assert project_docs._notify_chat_of_approval_decision.call_args.kwargs["card_execution"]["status"] == "failed"


async def approved_guard_card(db, tool, inputs, **fields):
    scope = {**PROJECT, "target": live_trading_guard._target_key(inputs),
             "file_fp": live_trading_guard._file_fingerprint(inputs), **fields}
    card = db.card(session=OTHER_SESSION, action=tool, gate="live_trading", scope=scope)
    key = live_trading_guard._work_key(OTHER_SESSION, tool, live_trading_guard._approval_payload(inputs))
    db.db.execute("UPDATE agent_permission_requests SET work_key=? WHERE id=?", (key, card))
    assert (await db.decide(card, reason=STRUCTURED))["status"] == "approved"
    return card


@pytest.mark.parametrize("revoked", [False, True])
async def test_guard_rechecks_manual_marker_and_consumes_once(db, monkeypatch, revoked):
    inputs = {"project": "AADS", "command": "test command"}
    tool = "kis_order"
    permissions(db, MANAGER, V2, "opt_in:manual:live_trading_order")
    card = await approved_guard_card(db, tool, inputs)
    if revoked:
        permissions(db, MANAGER, V2)
    monkeypatch.setattr(live_trading_guard, "_active_goal_ids", AsyncMock(return_value=[]))
    results = await asyncio.gather(*(live_trading_guard.is_approved(tool, inputs, OTHER_SESSION) for _ in range(2)))
    assert results.count(True) == int(not revoked)
    assert json.loads(db.state(card)["approval_scope"])["used"] == int(not revoked)


@pytest.mark.parametrize("denial", ["revoked", "expired", "marker", "db_error"])
async def test_guard_denial_blocks_tool_without_consuming(db, all_permissions, monkeypatch, denial):
    tool = "patch_remote_file"
    inputs = {"project": "AADS", "path": "app/services/approval_card_manager.py",
              "session_id": OTHER_SESSION, "tenant_id": TENANT}
    monkeypatch.setattr(live_trading_guard, "_ENABLED", True)
    monkeypatch.setattr(live_trading_guard, "_active_goal_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(live_trading_guard, "_file_fingerprint", lambda _: "file-fp")
    card = await approved_guard_card(db, tool, inputs, policy_manual_kinds=["approval_gate_change"])
    if denial == "revoked":
        db.db.execute("UPDATE session_auto_approve_policies SET enabled=false")
    elif denial == "expired":
        db.db.execute("UPDATE session_auto_approve_policies SET expires_at=now()")
    elif denial == "marker":
        permissions(db, MANAGER, V2)
    elif denial == "db_error":
        monkeypatch.setattr(manager, "manager_authority", AsyncMock(side_effect=RuntimeError("DB unavailable")))
    assert await live_trading_guard.is_approved(tool, inputs, OTHER_SESSION, "critical") is False
    assert json.loads(db.state(card)["approval_scope"])["used"] == 0
    goal = AsyncMock(return_value="goal")
    monkeypatch.setattr(live_trading_guard, "goal_policy_allows", goal)
    monkeypatch.setattr(live_trading_guard, "request_approval", AsyncMock(return_value="pending"))
    blocked = json.loads(await live_trading_guard.check(tool, inputs))
    assert blocked["blocked"] is True and blocked["error"] == "live_trading_approval_required"
    goal.assert_not_awaited()
    if denial == "db_error":
        assert manager.manager_authority.await_count == 2
    assert json.loads(db.state(card)["approval_scope"])["used"] == 0


def goal_card(db, role, *, project="AADS"):
    change_id, target_id = str(uuid4()), str(uuid4())
    patch = [{"op": "replace", "path": "/title", "value": "수정한 이름"}]
    patch_hash = workflow.canonical_patch_hash(patch)
    risk = "A2" if role == "project_lead" else "A3"
    scope = {"project": project, "required_role": role, "target_id": target_id, "target_type": "task",
             "change_set_id": change_id, "patch_hash": patch_hash, "base_version": 1}
    card = db.card(session=OTHER_SESSION, action="update", gate="goal_workflow", risk=risk.lower(), scope=scope)
    db.db.execute("INSERT INTO work_items VALUES (?,?,?,?)", (target_id, TENANT, project, "기존 이름"))
    db.db.execute(
        """INSERT INTO work_item_change_sets VALUES (?,?,?,'task',?,'update',1,?,?, '변경 이유', '영향', '복구',
           ?,'pending',?,NULL,NULL,NULL,'dev',NULL)""",
        (change_id, TENANT, project, target_id, json.dumps(patch), patch_hash, risk, OTHER_SESSION),
    )
    db.db.execute("INSERT INTO work_item_change_set_approval_routes VALUES (?,?,?,?,?,?,'pending',NULL)",
                  (str(uuid4()), TENANT, project, change_id, role, card))
    return card, change_id, patch


@pytest.mark.parametrize("role", ["ceo", "project_lead"])
@pytest.mark.parametrize("decision", ["approved", "rejected"])
async def test_goal_card_and_route_commit_together(db, role, decision, monkeypatch):
    card, change_id, patch = goal_card(db, role)
    monkeypatch.setattr(workflow, "_issue_route_approval_decision", AsyncMock())
    listed = await manager.list_managed_cards(db, TENANT, SESSION)
    item = next(x for x in listed["decidable"] if x["id"] == card)
    assert (item["target_name"], item["action"], item["patch"], item["rationale"], item["rollback_plan"]) == (
        "기존 이름", "update", patch, "변경 이유", "복구",
    )
    result = await db.decide(card, decision)
    assert result["change_set"]["state"] == decision
    assert db.state(card)["decision"] == decision
    assert db.state(card)["decided_by"] == "manager:" + db.policy_id
    assert db.db.execute("SELECT state FROM work_item_change_set_approval_routes").fetchone()[0] == decision
    record = db.db.execute("SELECT * FROM work_item_change_set_approval_decisions").fetchone()
    assert record["actor_session_id"] == SESSION and record["change_set_id"] == change_id
    audit = json.loads(record["reason"])
    assert audit["delegated_by_policy"] is True and audit["policy_id"] == db.policy_id
    assert audit["manager_session_id"] == SESSION and "human_card" not in audit
    assert db.grant_state(db.policy_id)["used_count"] == int(decision == "approved")
    if decision == "approved":
        await manager.recheck_managed_execution(db, TENANT, card, lock=False)


async def test_goal_reviewer_and_mismatched_route_cannot_be_decided(db):
    card, _, _ = goal_card(db, "independent_reviewer")
    for decision in ("approved", "rejected"):
        assert "work_item_change_set_decide" in (await db.decide(card, decision))["reason"]
    db.db.execute("UPDATE work_item_change_set_approval_routes SET required_role='ceo'")
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=json_set(approval_scope,'$.required_role',"
                  "'project_lead') WHERE id=?", (card,))
    assert (await db.decide(card))["status"] == "needs_ceo"
    assert db.state(card)["decision"] == "pending"


async def test_goal_route_missing_project_is_mismatch(db):
    card, _, _ = goal_card(db, "ceo")
    row = db.state(card)
    scope = json.loads(row["approval_scope"])
    del scope["project"]
    route = await changeset_card_decision.managed_route(db, TENANT, card, lock=False)
    assert changeset_card_decision.managed_route_block(row, scope, route) == "approval_route_mismatch"
    db.db.execute("UPDATE agent_permission_requests SET approval_scope=? WHERE id=?", (json.dumps(scope), card))
    for decision in ("approved", "rejected"):
        assert await db.decide(card, decision) == {"status": "needs_ceo", "reason": "approval_route_mismatch"}
    assert db.state(card)["decision"] == "pending"
    assert db.grant_state(db.policy_id)["used_count"] == 0


async def test_ceo_decision_does_not_complete_independent_review(db, monkeypatch):
    from app.services.goal_work_hierarchy import ActorScope

    card, change_id, _ = goal_card(db, "ceo")
    db.db.execute("INSERT INTO work_item_change_set_approval_routes VALUES (?,?,?,?,?,?,'pending',NULL)",
                  (str(uuid4()), TENANT, "AADS", change_id, "independent_reviewer", str(uuid4())))
    issue = AsyncMock()
    monkeypatch.setattr(workflow, "_issue_route_approval_decision", issue)
    db.db.execute("UPDATE agent_permission_requests SET decision='approved', decided_by='ceo' WHERE id=?", (card,))
    actor = ActorScope(tenant_id=TENANT, session_id=SESSION, role_key="CEO", project="CEO",
                       workspace_kind="ceo_integrated", user_id="ceo", owner_verified=True)
    result = await changeset_card_decision.sync_card_decision(
        db, tenant_id=TENANT, request_id=card, decision="approved", actor=actor, user_id="ceo", reason=REASON,
    )
    assert result["state"] == "pending"
    assert db.state(card)["decision"] == "approved"
    assert dict(db.db.execute("SELECT required_role,state FROM work_item_change_set_approval_routes")) == {
        "ceo": "approved", "independent_reviewer": "pending",
    }
    issue.assert_not_awaited()


def add_review(db, change_id, state="pending", tenant=TENANT):
    db.db.execute("INSERT INTO work_item_change_set_approval_routes VALUES (?,?,?,?,?,?,?,NULL)",
                  (str(uuid4()), tenant, "AADS", change_id, "independent_reviewer", str(uuid4()), state))


@pytest.mark.parametrize("states", [("pending",), ("rejected",), ("approved", "pending")])
async def test_delegated_approval_waits_for_all_reviews(db, states):
    card, change_id, _ = goal_card(db, "ceo")
    for state in states:
        add_review(db, change_id, state)
    before_card = dict(db.state(card))
    before_routes = [tuple(row) for row in db.db.execute("SELECT * FROM work_item_change_set_approval_routes")]
    before_change = tuple(db.db.execute("SELECT * FROM work_item_change_sets").fetchone())
    result = await db.decide(card)
    assert result == {"status": "needs_ceo", "reason": manager._REVIEW_FIRST}
    assert dict(db.state(card)) == before_card
    assert [tuple(row) for row in db.db.execute("SELECT * FROM work_item_change_set_approval_routes")] == before_routes
    assert tuple(db.db.execute("SELECT * FROM work_item_change_sets").fetchone()) == before_change
    assert db.grant_state(db.policy_id)["used_count"] == 0


async def test_review_listing_then_approval_and_execution_recheck(db, monkeypatch):
    card, change_id, _ = goal_card(db, "ceo")
    add_review(db, change_id)
    monkeypatch.setattr(workflow, "_issue_route_approval_decision", AsyncMock())
    listed = await manager.list_managed_cards(db, TENANT, SESSION)
    assert any(x["id"] == card and x["reason"] == manager._REVIEW_FIRST for x in listed["needs_ceo"])
    assert all(x["id"] != card for x in listed["decidable"])
    db.db.execute("UPDATE work_item_change_set_approval_routes SET state='approved' WHERE required_role='independent_reviewer'")
    listed = await manager.list_managed_cards(db, TENANT, SESSION)
    assert any(x["id"] == card for x in listed["decidable"])
    result = await db.decide(card)
    assert result["change_set"]["state"] == "approved"
    await manager.recheck_managed_execution(db, TENANT, card, lock=False)


async def test_other_tenant_review_does_not_block(db, monkeypatch):
    card, change_id, _ = goal_card(db, "ceo")
    add_review(db, change_id, tenant=OTHER_TENANT)
    monkeypatch.setattr(workflow, "_issue_route_approval_decision", AsyncMock())
    assert (await db.decide(card))["status"] == "approved"


async def test_rejection_allowed_before_review(db, monkeypatch):
    card, change_id, _ = goal_card(db, "ceo")
    add_review(db, change_id)
    monkeypatch.setattr(workflow, "_issue_route_approval_decision", AsyncMock())
    assert (await db.decide(card, "rejected"))["status"] == "rejected"


async def test_unreadable_review_status_fails_closed(db, monkeypatch):
    card, _, _ = goal_card(db, "ceo")
    fetchval = db.fetchval

    async def missing(sql, *args):
        if "required_role='independent_reviewer'" in sql:
            return None
        return await fetchval(sql, *args)

    monkeypatch.setattr(db, "fetchval", missing)
    assert (await db.decide(card))["reason"] == manager._REVIEW_FIRST


async def test_goal_execution_rechecks_delegated_policy(db, monkeypatch):
    card, change_id, _ = goal_card(db, "project_lead")
    monkeypatch.setattr(workflow, "_issue_route_approval_decision", AsyncMock())
    db.db.execute("UPDATE work_item_change_sets SET environment='production'")
    permissions(db, MANAGER, V2)
    assert (await db.decide(card, reason=STRUCTURED))["status"] == "approved"
    row = {"id": change_id, "risk_tier": "A2", "base_version": 1}
    assert await workflow._approval_evidence(db, tenant_id=TENANT, row=row, execution=True)
    permissions(db, MANAGER, V2, "production_deploy")
    with pytest.raises(HTTPException, match="production_deploy"):
        await workflow._approval_evidence(db, tenant_id=TENANT, row=row, execution=True)


async def test_goal_failure_rolls_back_all_writes(db, monkeypatch):
    card, _, _ = goal_card(db, "ceo")
    monkeypatch.setattr(workflow, "append_event", AsyncMock(side_effect=RuntimeError("event failure")))
    with pytest.raises(RuntimeError, match="event failure"):
        await db.decide(card)
    assert db.state(card)["decision"] == "pending"
    assert db.db.execute("SELECT state FROM work_item_change_sets").fetchone()[0] == "pending"
    assert db.db.execute("SELECT state FROM work_item_change_set_approval_routes").fetchone()[0] == "pending"
    assert not db.db.execute("SELECT * FROM work_item_change_set_approval_decisions").fetchone()
    assert db.grant_state(db.policy_id)["used_count"] == 0
    project_docs._notify_chat_of_approval_decision.assert_not_awaited()
