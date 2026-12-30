"""Offline checks for patrol scope routing and the switching boundary."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import patrol_guard
from app.services import patrol_model_routing as routing


def notice(act=False, scope=None):
    return (
        patrol_guard.NOTICE_PREFIX + "1건\n이번 1건\n"
        + (scope if scope is not None else patrol_guard.scope_line({"AADS"}, act))
        + "\n안녕, 코드 수정 설계\n승인 카드, 배포, 러너 작업은 생성하거나 실행하지 마세요."
        + "\n순찰 키 " + "a" * 64
    )


@pytest.mark.parametrize("act,expected", [(False, "efficiency"), (True, "quality")])
def test_policy_uses_scope_not_notice_words(act, expected):
    token = patrol_guard.bind_turn(notice(act), "system_trigger", "session")
    try:
        assert routing._work_policy() == expected
    finally:
        patrol_guard.reset_turn(token)


@pytest.mark.parametrize("content,intent", [
    (notice(scope="순찰 범위 v1 {broken"), "system_trigger"),
    (notice(), "user"),
    ("안녕", "system_trigger"),
    (notice(scope=patrol_guard.scope_line(set(), False)), "system_trigger"),
])
def test_unknown_scope_has_no_policy(content, intent):
    token = patrol_guard.bind_turn(content, intent, "session")
    try:
        assert routing._work_policy() is None
    finally:
        patrol_guard.reset_turn(token)


def row(name, tier, cost, provider="anthropic", output=None):
    return {
        "model_id": name, "provider": provider, "tier": tier,
        "input_cost": cost, "output_cost": cost if output is None else output,
        "is_active": True, "is_executable": True, "supports_tools": True,
        "verification_status": "verified",
        "metadata": {"execution_backend": routing._BACKENDS[provider]},
    }


def names(rows):
    return [item["model_id"] for item in rows]


def test_policy_orders_mixed_registration_data():
    s = row("fake-premium-1", "S", 8)
    a = row("fake-standard-1", "A", 1)
    c = row("fake-low-1", "C", 0)
    missing_price = row("fake-unknown-price-1", "S", None)
    missing_tier = row("fake-unknown-tier-1", None, 0)
    pool = [c, missing_price, s, missing_tier, a]
    assert names(routing._policy_pool(pool, [], "efficiency")) == names([a, s, c, missing_tier, missing_price])
    assert names(routing._policy_pool(pool, [], "quality")) == names([s, a, c, missing_tier, missing_price])


def test_insufficient_data_none_policy_and_peers():
    a = row("fake-a-1", "A", 1)
    s = row("fake-s-2", "S", 7)
    unknown = row("fake-unknown-3", None, 0)
    pool = [a, s, unknown]
    legacy = sorted(pool, key=routing._rank)
    assert routing._policy_pool(pool, [], None) == legacy
    assert routing._policy_pool([a, unknown], [], "quality") == sorted([a, unknown], key=routing._rank)
    assert names(routing._policy_pool(pool, [a["model_id"]], "quality"))[0] == a["model_id"]
    assert names(routing._policy_pool(pool, [unknown["model_id"]], "quality"))[0] == unknown["model_id"]


def test_latest_precedes_cheaper_stale_model_and_invalid_tier_is_unknown():
    stale = row("fake-family-1", "A", 0)
    latest = row("fake-family-2", "A", 5)
    invalid = row("fake-other-3", "X", 0)
    pool = [stale, latest, invalid]
    assert names(routing._policy_pool(pool, [], "efficiency")) == names([latest, stale, invalid])
    assert names(routing._policy_pool(pool, [], "quality")) == names([latest, stale, invalid])


@pytest.mark.parametrize("value", [None, "invalid", "NaN", "Infinity", -1])
def test_unknown_or_invalid_prices_are_not_free(value):
    assert routing._cost(value) == Decimal("Infinity")


def test_candidates_diversify_keep_selected_and_pinned(monkeypatch):
    monkeypatch.setattr(routing.model_roles, "role_map_list", lambda _: {})
    monkeypatch.setattr(routing.quota, "resolve_model_group", lambda *_: ("subscription", None))
    rows = [
        row("fake-premium-1", "S", 5), row("fake-standard-1", "A", 1),
        row("gpt-fake-premium-1", "S", 5, "codex"), row("gpt-fake-standard-1", "A", 1, "codex"),
        row("gemini-fake-premium-1-medium", "S", 5, "antigravity"),
        row("gemini-fake-standard-1-medium", "A", 1, "antigravity"),
    ]
    for policy, suffix in [("efficiency", "standard"), ("quality", "premium")]:
        candidates = routing._candidates(rows, "auto", None, False, True, policy)
        assert len({provider for provider, _ in candidates[:3]}) == 3
        assert all(suffix in model for _, model in candidates[:3])
        selected = rows[0]["model_id"]
        assert routing._candidates(rows, selected, "anthropic", False, True, policy)[0] == ("anthropic", selected)
        assert routing._candidates(rows, selected, "anthropic", True, True, policy) == [("anthropic", selected)]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["second_account", "next_model", "all_missing", "quota", "write"])
async def test_switching_boundary(monkeypatch, case):
    rows = [row("fake-standard-1", "A", 1), row("fake-premium-1", "S", 5)]
    monkeypatch.setattr(routing.model_roles, "role_map_list", lambda _: {})
    monkeypatch.setattr(routing.ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(routing.ms, "_list_registered_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(routing.ms, "_build_active_project_context", lambda _: "")
    monkeypatch.setattr(routing.ms, "_relay_turn_execution_id", lambda: "turn")
    monkeypatch.setattr(routing.quota, "resolve_model_group", lambda *_: ("subscription", None))
    monkeypatch.setattr(routing, "_accounts", AsyncMock(return_value={"slot1", "slot2"}))
    monkeypatch.setattr(routing.quota, "finish_subscription", AsyncMock())
    calls = []

    async def reserve(*, allowed_accounts, **kwargs):
        if case == "quota":
            return {"allowed": False, "reason": "quota_exhausted"}
        ref = min(allowed_accounts)
        return {"allowed": True, "account_ref": ref, "reservation_id": ref, "group": "subscription"}

    async def dispatch(provider, model, ref, *args, on_write_attempt=None):
        calls.append((model, ref))
        if case == "write":
            on_write_attempt()
            yield {"type": "error", "content": "reset"}
        elif case == "second_account" and ref == "slot1":
            yield {"type": "error", "content": "weekly limit"}
        elif case == "all_missing" or (case == "next_model" and len(calls) == 1):
            yield {"type": "error", "error_code": "model_not_found"}
        else:
            yield {"type": "done"}

    monkeypatch.setattr(routing.quota, "reserve_subscription", reserve)
    monkeypatch.setattr(routing, "_dispatch", dispatch)
    token = patrol_guard.bind_turn(notice(False), "system_trigger", "session")
    try:
        events = [event async for event in routing.stream_patrol(
            "auto", None, "prompt", [], True, "session", pinned=False
        )]
    finally:
        patrol_guard.reset_turn(token)
    if case == "second_account":
        assert calls == [("fake-standard-1", "slot1"), ("fake-standard-1", "slot2")]
        assert events[-1]["type"] == "done"
    elif case == "next_model":
        assert [model for model, _ in calls] == ["fake-standard-1", "fake-premium-1"]
        assert events[-1]["type"] == "done"
    elif case == "all_missing":
        assert len(calls) == 2
        assert (events[-1]["reason"], events[-1]["recovery_action"]) == ("model_not_found", "check_model")
    elif case == "quota":
        assert calls == []
        assert (events[-1]["reason"], events[-1]["recovery_action"]) == ("quota_exhausted", "wait_for_reset")
    else:
        assert len(calls) == 1
        assert events[-1]["recovery_action"] == "check_result"
