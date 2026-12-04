"""Next-step approval minimization preserves the legacy classifier and card paths."""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.services import next_step_proposals as nsp


FLAG = "APPROVAL_MIN_NEXTSTEP_AUTO"
PUSH_ONLY = "PUSH_ONLY:true\nDEPLOY_POLICY: push_only"
RUNNER_APPROVE = ("approve", "tool=pipeline_runner_submit")
RUNNER_AUTO = ("auto", "approval_min:runner_push_only", "runner_push_only")


def runner_step(**changes):
    return {
        "title": "검사 보강",
        "tool": "pipeline_runner_submit",
        "tool_input": {"project": "AADS", "instruction": PUSH_ONLY},
        **changes,
    }


LEGACY_CASES = [
    ({"title": "후속 조치 검토"}, ("auto", "auto_class"), "low"),
    ({"title": "로그 확인", "tool": "read_file"}, ("auto", "auto_class"), "low"),
    ({"title": "러너 작업", "tool": "pipeline_runner_submit"}, ("auto", "auto_class"), "low"),
    # 2026-12-04 runner-dda9cebf: 결함 교정으로 기대값 변경
    ({"title": "새 목표 생성"}, ("ceo", "goal_state_change"), "high"),
    ({"title": "P0 변경"}, ("ceo", "goal_state_change"), "high"),
    ({"title": "새 목표 생성", "risk": "critical"}, ("ceo", "risk=critical"), "critical"),
    ({"title": "목표 완료 판정"}, ("ceo", "goal_state_change"), "high"),
    ({"title": "실매매 주문 점검"}, ("ceo", "live_trading:실매매"), "high"),
    ({"title": "마이그레이션 적용"}, ("ceo", "destructive_or_db_write"), "high"),
    ({"title": "예상 비용 $6"}, ("ceo", "cost_payment"), "high"),
    ({"title": "API 배포", "risk": "medium"}, ("release", "deploy_restart"), "high"),
    ({"title": "서비스 재시작"}, ("release", "deploy_restart"), "high"),
    ({"title": "초안 등록", "tool": "canonical_document_register", "tool_input": {}},
     ("approve", "tool=canonical_document_register"), "low"),
    (runner_step(), RUNNER_APPROVE, "low"),
]


@pytest.mark.parametrize("step,legacy,risk", LEGACY_CASES)
def test_off_matches_legacy_snapshot(monkeypatch, step, legacy, risk):
    monkeypatch.delenv(FLAG, raising=False)
    title, tool = step["title"], step.get("tool", "")
    category, reason = legacy
    assert nsp.approval_class(step) == legacy
    assert nsp._normalize(step, 0) == {
        "title": title,
        "document_id": None,
        "source_text": title + "\n",
        "detail": "",
        "tool": tool,
        "rollback": "",
        "risk": risk,
        "original_risk": step.get("risk", "low"),
        "original_tool": tool,
        "reason": reason,
        "approval_class": category,
        "index": "1",
        "explicit_card": "0" if category == "auto" else "1",
        "preserve_detail": "0",
        **({"tool_input": step["tool_input"]} if "tool_input" in step else {}),
    }


@pytest.mark.parametrize("step,legacy,risk", LEGACY_CASES[:-1])
def test_on_does_not_change_existing_classes(monkeypatch, step, legacy, risk):
    monkeypatch.setenv(FLAG, "on")
    result = nsp._normalize(step, 0)
    assert nsp.approval_class(step) == (result["approval_class"], result["reason"]) == legacy
    assert result["risk"] == risk
    assert result.get("approval_min_category") == ("read_only" if step.get("tool") == "read_file" else None)


@pytest.mark.parametrize("flag", ["1", "true", "yes", "on", " TRUE "])
def test_on_promotes_structured_runner(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    step = runner_step()
    result = nsp._normalize(step, 0)
    assert nsp.approval_class(step) == RUNNER_APPROVE
    assert (result["approval_class"], result["reason"], result["approval_min_category"]) == RUNNER_AUTO
    assert result["explicit_card"] == "0"


@pytest.mark.parametrize("flag", ["", "0", "false", "enabled"])
def test_other_flag_values_keep_card(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    assert nsp._normalize(runner_step(), 0)["approval_class"] == "approve"


@pytest.mark.parametrize("cost", [0, "1.5", "5.00"])
def test_runner_accepts_finite_cost_in_range(cost):
    assert nsp.approval_min_class(runner_step(estimated_cost_usd=cost)) == RUNNER_AUTO


@pytest.mark.parametrize("cost", ["6", "abc", "NaN", "Infinity", "-0.01", "1,5", None])
def test_runner_with_invalid_cost_keeps_card(cost):
    assert nsp.approval_min_class(runner_step(estimated_cost_usd=cost)) == (*RUNNER_APPROVE, None)


@pytest.mark.parametrize("inp", [
    {"project": "AADS", "instruction": "DEPLOY_POLICY: push_only"},
    {"project": "AADS", "instruction": "PUSH_ONLY:true"},
    {"project": "AADS", "instruction": "PUSH_ONLY:true\nDEPLOY_POLICY: none"},
    {"project": "AADS", "instruction": PUSH_ONLY + "\nmigrations/schema.sql 확인"},
    {"project": "AADS", "instruction": PUSH_ONLY + "\n운영 API 배포"},
    {"project": "AADS", "instruction": PUSH_ONLY + "\n마이그레이션 적용"},
    {"project": "AADS", "instruction": PUSH_ONLY + "\n실매매 주문 실행"},
    {"project": "AADS", "instruction": PUSH_ONLY + "\n예상 비용 $6"},
    {"instruction": PUSH_ONLY},
    {"project": " ", "instruction": PUSH_ONLY},
    {"project": 1, "instruction": PUSH_ONLY},
    {"project": "AADS", "instruction": True},
    None,
])
def test_runner_with_unverified_policy_keeps_card(monkeypatch, inp):
    monkeypatch.setenv(FLAG, "on")
    result = nsp._normalize(runner_step(detail=PUSH_ONLY, tool_input=inp), 0)
    assert (result["approval_class"], result["reason"]) == RUNNER_APPROVE
    assert "approval_min_category" not in result


def test_only_legacy_reads_get_label():
    from app.services.session_auto_approve_policy import READ_ACTIONS

    for tool in READ_ACTIONS:
        step = {"title": "현황 확인", "tool": f" {tool.upper()} "}
        assert nsp.approval_min_class(step) == (*nsp.approval_class(step), "read_only")
        step["risk"] = "critical"
        assert nsp.approval_min_class(step) == ("ceo", "risk=critical", None)


def test_runner_adds_no_free_text_cost_parsing():
    assert nsp.approval_min_class(runner_step(detail="표시용 비용 1,5달러")) == RUNNER_AUTO


@pytest.mark.parametrize("title", ["운영 API 배포", "마이그레이션 적용", "실매매 주문 실행", "예상 비용 $6"])
def test_legacy_gate_wins_over_eligible_runner_input(title):
    step = runner_step(title=title)
    legacy = nsp.approval_class(step)
    assert legacy[0] in ("ceo", "release")
    assert nsp.approval_min_class(step) == (*legacy, None)


@pytest.fixture
def delivery(monkeypatch):
    from app.core import db_pool
    from app.services import chat_service, session_auto_approve_policy

    conn = AsyncMock()

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    monkeypatch.setattr(db_pool, "get_pool", Pool)
    monkeypatch.setattr(nsp, "_current_bubble_id", AsyncMock(return_value=""))
    monkeypatch.setattr(nsp, "_session_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(session_auto_approve_policy, "try_apply_policy", AsyncMock(return_value=None))
    enqueue = AsyncMock(return_value={"queue_id": "q", "queue_status": "pending", "created": True})
    monkeypatch.setattr(chat_service, "enqueue_next_step_reaction", enqueue)
    return conn, enqueue


def test_propose_persists_labels_and_queues_exact_runner_inputs(monkeypatch, delivery):
    monkeypatch.setenv(FLAG, "on")
    conn, enqueue = delivery
    conn.fetchval.side_effect = [0, "runner-notify", 0, "read-notify", 0, "plain-notify"]
    runner = runner_step(tool_input={"project": "AADS", "instruction": PUSH_ONLY + "\n" + "가" * 900})
    result = asyncio.run(nsp.propose("session", [
        runner, {"title": "파일 확인", "tool": "read_file"}, {"title": "후속 조치 검토"},
    ], tenant_id="tenant"))

    assert result["cards"] == []
    assert result["auto_fired"] == 3
    assert [item["reason"] for item in result["auto"]] == [RUNNER_AUTO[1], "auto_class", "auto_class"]
    counts = conn.fetchval.await_args_list[::2]
    assert all("approval_scope->>'approval_min_category'" in call.args[0] for call in counts)
    assert [call.args[1:] for call in counts] == [("session", True), ("session", False), ("session", False)]
    runner_row, read_row, plain_row = [call.args for call in conn.fetchval.await_args_list[1::2]]
    assert "approval_scope" in runner_row[0] and "approval_scope" in read_row[0]
    assert json.loads(runner_row[-1]) == {"approval_min_category": "runner_push_only"}
    assert json.loads(read_row[-1]) == {"approval_min_category": "read_only"}
    assert "approval_scope" not in plain_row[0]
    prompt = enqueue.await_args_list[0].args[1]
    assert json.dumps({"tool": runner["tool"], "tool_input": runner["tool_input"]}) in prompt
    assert nsp.reinjected_message_reason(prompt) is None
    monkeypatch.delenv(FLAG)
    assert nsp.reinjected_message_reason(prompt) is None


@pytest.mark.parametrize("require_card", [False, True])
def test_promotion_preserves_forced_card_and_daily_cap(monkeypatch, delivery, require_card):
    monkeypatch.setenv(FLAG, "on")
    conn, enqueue = delivery
    conn.fetchval.side_effect = [None, "card"] if require_card else [30, None, "card", 29, "legacy-notify"]
    steps = [runner_step()]
    if not require_card:
        steps.append({"title": "후속 조치 검토"})
    result = asyncio.run(nsp.propose("session", steps, tenant_id="tenant", require_card=require_card))

    assert result["cards"] == [{"id": "card", "title": "검사 보강",
                                "reason": "require_card" if require_card else RUNNER_APPROVE[1]}]
    card_insert = next(call.args for call in conn.fetchval.await_args_list if "'pending', $6" in call.args[0])
    policy = json.loads(card_insert[9])
    assert policy["policy_class_reason"] == RUNNER_APPROVE[1]
    assert "approval_min_category" not in policy
    assert enqueue.await_count == (0 if require_card else 1)


def test_off_uses_original_notify_query_and_payload(monkeypatch, delivery):
    monkeypatch.delenv(FLAG, raising=False)
    conn, enqueue = delivery
    conn.fetchval.side_effect = [0, "notify"]
    result = asyncio.run(nsp.propose("session", [{"title": "현황 확인", "tool": "read_file"}], tenant_id="tenant"))
    assert "approval_min_category" not in result["auto"][0]
    assert conn.fetchval.await_args_list[0].args[1:] == ("session",)
    assert all("approval_scope" not in call.args[0] for call in conn.fetchval.await_args_list)
    assert enqueue.await_args.args[1].endswith('[next_step_metadata] {"risk": "low", "tool": "read_file"}\n')
