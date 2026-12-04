"""턴 모델 계약 — 요청 모델은 턴 시작에 한 번 정하고 이후 경로는 읽기만 한다.

2026-10-02 하루에 모델 바꿔치기 수정이 5건 들어갔다(6개 결정 지점이 서로 덮어씀).
행렬: {Opus 5.5, codex gpt-6.1-sol} x {정상, 인터럽트, 재개, 자동응답, 401 인증 실패, 정체}.
기대: 고정 모델을 먼저 실행하고 재시도한다. 동급 모델로 전환하면 이력과 배너를 남긴다.
"""
from __future__ import annotations

import asyncio
import inspect
import json

import pytest

from app.services import chat_service, model_registry, model_selector
from app.services import turn_model_contract as tmc
from app.services.intent_router import IntentResult

OPUS = "claude-opus-5-5"
SOL = "codex:gpt-6.1-sol"
MODELS = [OPUS, SOL]


def _pinned(model):
    return tmc.build_turn_contract(
        model_override=model, intent_override=None, intent_model="claude-sonnet", operational_default=None,
    )


def _auto_reaction(default_model):
    return tmc.build_turn_contract(
        model_override=None, intent_override="auto_reaction", intent_model="claude-sonnet",
        operational_default=default_model,
    )


def _attempts(contract, model_override, fallbacks):
    """send_message_stream과 같은 모델 선택기로 전체 시도 순서를 만든다."""
    base = contract.requested_model
    count = chat_service._PINNED_MODEL_ATTEMPTS + len(fallbacks) if contract.user_pinned else 3
    return [
        chat_service._plan_attempt_model(model_override, base, fallbacks, n, user_pinned=contract.user_pinned)
        for n in range(count)
    ]


@pytest.fixture
def same_tier_registry(monkeypatch):
    def row(provider, model_id, tier, group, **overrides):
        return {
            "provider": provider, "model_id": model_id, "tier": tier, "fallback_group": group,
            "is_active": True, "is_executable": True, "is_selectable": True,
            "verification_status": "verified", **overrides,
        }

    rows = [
        row("anthropic", OPUS, "S", "premium"),
        row("codex", "gpt-6-astra", "S", "premium", release_date="2026-09-03"),
        row("codex", "gpt-6.2-astra", "S", "premium", release_date="2026-11-17"),
        row("codex", "gpt-6.2-sol", "A", "standard", release_date="2026-11-17"),
        row("codex", "gpt-6.1-sol", "A", "standard", release_date="2026-09-29"),
        row("codex", "gpt-6-sol", "A", "standard", release_date="2026-09-03"),
        row("codex", "gpt-test-wrong-group", "S", "standard", release_date="2026-12-03"),
        row("antigravity", "claude-opus-5-5-high", None, None),
        row("antigravity", "claude-sonnet-5-5-high", None, None),
        row("antigravity", "gemini-4-high", "S", "premium"),
    ]

    async def list_rows(*, active_only=False):
        return [entry for entry in rows if not active_only or entry["is_active"]]

    monkeypatch.setattr(model_registry, "list_registered_models", list_rows)
    monkeypatch.setattr(model_selector, "_list_registered_models", list_rows)
    return rows


# ── 계약 생성 ────────────────────────────────────────────────────────────

def test_auto_selection_tokens_match_selector_and_chat_service():
    assert set(tmc.AUTO_ROUTED_DB_DEFAULT_MODELS) == set(chat_service._AUTO_ROUTED_DB_DEFAULT_MODELS)
    assert set(tmc.AUTO_ROUTED_DB_DEFAULT_MODELS) == set(model_selector._AUTO_ROUTED_DB_DEFAULT_MODELS)


@pytest.mark.parametrize("model", MODELS)
def test_selected_model_is_pinned_and_recorded_as_requested(model):
    c = _pinned(model)
    assert (c.requested_model, c.source, c.user_pinned) == (model, tmc.SOURCE_USER_SELECT, True)
    assert c.policy_exempt is True
    assert c.fallback_chain == []


@pytest.mark.parametrize("token", ["", "auto", "mixture", "auto-default-llm", "qwen-turbo", None])
def test_auto_tokens_are_not_a_user_choice_and_never_become_requested_model(token):
    c = tmc.build_turn_contract(
        model_override=token, intent_override=None, intent_model="claude-sonnet", operational_default=OPUS,
    )
    assert c.user_pinned is False
    assert c.requested_model == OPUS
    assert c.source == tmc.SOURCE_AUTO_ROUTED
    assert c.policy_exempt is False


@pytest.mark.parametrize("model", MODELS)
def test_auto_reaction_uses_operational_default_and_is_policy_exempt(model):
    c = _auto_reaction(model)
    assert (c.requested_model, c.source, c.user_pinned) == (model, tmc.SOURCE_AUTO_REACTION_DEFAULT, False)
    assert c.policy_exempt is True


def test_auto_reaction_without_db_default_falls_back_to_intent_model():
    c = tmc.build_turn_contract(
        model_override=None, intent_override="auto_reaction", intent_model="claude-sonnet", operational_default=None,
    )
    assert c.requested_model == "claude-sonnet"


def test_apply_to_intent_result_only_attaches_contract():
    c = _pinned(OPUS)
    ir = IntentResult(intent="execute", model="claude-opus", use_tools=True, tool_group="all")
    c.apply_to_intent_result(ir)
    assert ir.turn_model_contract is c and ir.policy_exempt is True
    assert ir.model == "claude-opus"


# ── 선택창 저장값 정규화 (32745da4 흡수) ─────────────────────────────────

@pytest.mark.asyncio
async def test_openai_selection_is_normalized_to_codex_when_verified_row_exists(monkeypatch):
    seen = []

    async def _prefer(provider, model_id):
        seen.append((provider, model_id))
        return "codex"

    monkeypatch.setattr(model_selector, "_prefer_codex_for_openai_pinned", _prefer)
    assert await tmc.normalize_selected_model("openai:gpt-6.1-sol") == "codex:gpt-6.1-sol"
    assert seen == [("openai", "gpt-6.1-sol")]


@pytest.mark.asyncio
async def test_openai_selection_kept_without_runnable_codex_row(monkeypatch):
    async def _prefer(provider, model_id):
        return provider

    monkeypatch.setattr(model_selector, "_prefer_codex_for_openai_pinned", _prefer)
    assert await tmc.normalize_selected_model("openai:gpt-6.1-sol") == "openai:gpt-6.1-sol"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [OPUS, SOL, "gpt-6.1-sol", "anthropic:claude-opus-5-5", "mixture"])
async def test_non_openai_selection_is_untouched_and_does_not_hit_registry(monkeypatch, value):
    async def _boom(*_a, **_k):
        raise AssertionError("registry must not be consulted")

    monkeypatch.setattr(model_selector, "_prefer_codex_for_openai_pinned", _boom)
    assert await tmc.normalize_selected_model(value) == value


@pytest.mark.asyncio
async def test_normalization_failure_keeps_original_value(monkeypatch):
    async def _boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(model_selector, "_prefer_codex_for_openai_pinned", _boom)
    assert await tmc.normalize_selected_model("openai:gpt-6.1-sol") == "openai:gpt-6.1-sol"


# ── 행렬: 정상 ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "expected"), [
    (OPUS, ["codex:gpt-6.2-astra", "antigravity:claude-opus-5-5-high"]),
    ("codex:gpt-6.2-sol", [SOL, "antigravity:claude-sonnet-5-5-high"]),
])
async def test_pinned_turn_retries_requested_model_before_same_tier_fallback(same_tier_registry, model, expected):
    c = _pinned(model)
    fallbacks = await chat_service._turn_retry_fallback_models(c)
    # 새 계약은 원 모델 재시도를 모두 쓴 뒤에만 검증된 동급 후보로 전환한다.
    assert fallbacks == expected
    assert model not in fallbacks
    assert _attempts(c, model, fallbacks) == [(model, model, False)] * 3 + [
        (peer, peer, True) for peer in expected
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "value"), [
    ("is_active", False), ("is_executable", False), ("is_selectable", False),
    ("verification_status", "unverified"),
])
async def test_pinned_fallback_rejects_unavailable_models(same_tier_registry, flag, value):
    for row in same_tier_registry:
        if row["model_id"] in {"gpt-6.2-astra", "claude-opus-5-5-high"}:
            row[flag] = value
    assert await chat_service._turn_retry_fallback_models(_pinned(OPUS)) == ["codex:gpt-6-astra"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_normal_auto_turn_executes_requested_default_not_the_auto_token(model):
    c = tmc.build_turn_contract(
        model_override="auto-default-llm", intent_override=None, intent_model="claude-sonnet",
        operational_default=model,
    )
    for _override, effective, _retry in _attempts(c, "auto-default-llm", []):
        assert effective == model


# ── 행렬: 인터럽트 ───────────────────────────────────────────────────────

@pytest.mark.parametrize("model", MODELS)
def test_interrupt_break_leaves_contract_untouched(model):
    c = _pinned(model)
    override, effective, is_retry = chat_service._plan_attempt_model(model, c.requested_model, [], 0)
    assert effective == model and is_retry is False
    assert c.fallback_chain == []
    src = inspect.getsource(chat_service.send_message_stream)
    # 5cf57465: 인터럽트로 끊은 것은 실패가 아니라 다음 시도(예비 모델)로 넘어가지 않는다.
    assert src.index("if _interrupt_stream_break:") < src.index("_deferred_interrupt_pass")


# ── 행렬: 재개 ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("model", MODELS)
def test_resume_keeps_origin_requested_model_and_ignores_override_for_pinned(model):
    c = tmc.build_resume_contract(
        resolved_model="gpt-5.6-sol", origin_requested_model=model, origin_user_pinned=True,
        override_applied="gpt-5.6-sol",
    )
    assert (c.requested_model, c.source, c.user_pinned) == (model, tmc.SOURCE_RESUME_ORIGIN, True)
    assert c.fallback_chain == []
    assert c.policy_exempt is True


@pytest.mark.parametrize("model", MODELS)
def test_resume_of_unpinned_turn_records_override_switch(model):
    c = tmc.build_resume_contract(
        resolved_model="claude-fable-5-1", origin_requested_model=model, origin_user_pinned=False,
        override_applied="claude-fable-5-1",
    )
    assert c.requested_model == model and c.user_pinned is False
    assert [(e["from"], e["to"], e["kind"]) for e in c.fallback_chain] == [(model, "claude-fable-5-1", "resume_override")]


@pytest.mark.parametrize("model", MODELS)
def test_resume_without_origin_record_uses_session_fallback_and_says_so(model):
    c = tmc.build_resume_contract(
        resolved_model=model, origin_requested_model=None, origin_user_pinned=False, fallback_tier="session_current",
    )
    assert (c.requested_model, c.source) == (model, tmc.SOURCE_SESSION_FALLBACK)
    assert len(c.fallback_chain) == 1
    entry = c.fallback_chain[0]
    assert entry["kind"] == "session_fallback" and entry["to"] == model
    assert "origin_requested_model_missing:session_current" == entry["reason"]


def test_resume_single_stream_wires_contract_and_keeps_origin_first():
    src = inspect.getsource(chat_service._resume_single_stream)
    assert "build_resume_contract(" in src
    assert "resume_override_ignored_pinned" in src
    assert "fallback_info=_resume_contract.fallback_chain" in src
    assert src.index("resume_model_from_execution") < src.index("resume_model_from_session_current")
    # 이어쓰기에서도 원 모델 예산을 먼저 소진하고 동일 레지스트리 규칙을 적용한다.
    assert "_turn_retry_fallback_models(_resume_contract)" in src
    assert "[_resume_model] * _PINNED_MODEL_ATTEMPTS + _resume_fallback_models" in src


# ── 행렬: 자동응답 ───────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_auto_reaction_runs_operational_default_and_switches_only_with_record(model):
    c = _auto_reaction(model)
    fallbacks = await chat_service._turn_retry_fallback_models(c)
    plan = _attempts(c, None, fallbacks)
    assert plan[0][1] == model and plan[0][2] is False
    # 자동응답의 기존 전환은 chain과 배너에 남는다.
    prev = model
    for _override, effective, is_retry in plan[1:]:
        banner = chat_service._note_retry_model_switch(
            c.fallback_chain, prev_model=prev, new_model=effective, base_model=model, reason="한도 초과",
        )
        if effective != prev:
            assert is_retry is True
            assert banner and model in banner and effective in banner
        prev = effective
    switched = list(c.fallback_chain)
    assert all({"from", "to", "reason", "at"} <= set(e) for e in switched)
    if fallbacks:
        assert switched and switched[0]["from"] == model


# ── 행렬: 401 인증 실패 / 정체 ───────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("reason", ["인증 오류", "Codex 인증 실패(재로그인 필요)", "시간 초과", "한도 초과"])
async def test_pinned_fallback_switches_are_recorded_and_exhaustion_reports_classified_error(
    same_tier_registry, model, reason,
):
    c = _pinned(model)
    fallbacks = await chat_service._turn_retry_fallback_models(c)
    # 같은 모델 시도는 기록 없이 유지하고, 동급 전환만 기록·표시한다.
    assert len(fallbacks) == 2
    plan = _attempts(c, model, fallbacks)
    assert plan[:3] == [(model, model, False)] * 3
    previous = model
    for _, effective, switched in plan[1:]:
        banner = chat_service._note_retry_model_switch(
            c.fallback_chain, prev_model=previous, new_model=effective,
            base_model=model, reason=reason,
        )
        assert bool(banner) is switched
        previous = effective
    assert [(entry["from"], entry["to"]) for entry in c.fallback_chain] == [
        (model, fallbacks[0]), (fallbacks[0], fallbacks[1]),
    ]
    notice = tmc.pinned_failure_notice(model, reason, retried=True)
    assert model in notice and reason in notice
    assert "같은 모델 재시도와 동급 모델(codex·agy) 폴백이 모두 실패했습니다" in notice


def test_pinned_notice_for_auth_says_no_retry():
    notice = tmc.pinned_failure_notice(SOL, "인증 오류", retried=False)
    assert "재시도하지 않습니다" in notice


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_unpinned_failure_switches_with_chain_banner_and_actual_model(monkeypatch, model):
    c = _auto_reaction(model)

    async def _registered(chain, base):
        return chain

    monkeypatch.setattr(chat_service, "_drop_unregistered_codex_retry_candidates", _registered)
    fallbacks = await chat_service._turn_retry_fallback_models(c)
    assert fallbacks and model not in fallbacks
    override, effective, is_retry = chat_service._plan_attempt_model(None, model, fallbacks, 1)
    assert is_retry is True and effective == fallbacks[0] == override
    banner = chat_service._note_retry_model_switch(
        c.fallback_chain, prev_model=model, new_model=effective, base_model=model,
        reason=chat_service._safe_fallback_reason("401 Unauthorized"),
    )
    assert banner == chat_service._model_switch_banner(model, effective, "인증 오류")
    assert "응답 실패(인증 오류)" in banner and "실행 불가" not in banner
    assert c.fallback_chain[0]["from"] == model and c.fallback_chain[0]["to"] == effective
    assert c.fallback_chain[0]["reason"] == "인증 오류"


def test_retry_loop_gates_terminal_errors_on_user_pinned():
    src = inspect.getsource(chat_service.send_message_stream)
    assert "_turn_retry_fallback_models(_turn_contract)" in src
    assert "_plan_attempt_model(" in src
    assert "pinned_failure_notice(" in src
    assert "_pinned_retry_allowed(" in src and "if _last_fallback_attempt" in src
    # 5cf57465 / 62feede6 는 그대로: 인터럽트 중단 처리와 정체 가드.
    assert "_interrupt_stream_break" in src and "iter_with_stall_timeout(" in src and "StreamStallError" in src
    assert "_retry_fallback_chain: list = _turn_contract.fallback_chain" in src


def test_requested_model_is_recorded_once_from_contract():
    src = inspect.getsource(chat_service.send_message_stream)
    assert "build_turn_contract(" in src
    assert "_turn_contract.requested_model,\n" in src
    # 예전 지점: 선택창 값/auto 토큰을 그대로 requested_model 로 기록하던 UPDATE.
    assert "model_override or intent_result.model,\n                    )" not in src


# ── call_stream: 정책 강등 면제 / 강등 기록 / 고정 모델 무전환 ───────────

class _Stop(Exception):
    pass


def _patch_call_stream_preamble(monkeypatch, governed):
    async def _byok(_sid):
        return {"exempt": True, "providers": [], "user_id": "", "role": ""}

    async def _no_key(*_a, **_k):
        return ""

    async def _alias(model, provider=None):
        return model, {"provider": "anthropic", "model_id": model, "is_active": True, "is_executable": True}

    async def _temperature(_intent):
        return 0.3

    async def _stop(*_a, **_k):
        raise _Stop()

    monkeypatch.setattr(model_selector, "_byok_owner_context", _byok)
    monkeypatch.setattr(model_selector, "_get_db_key", _no_key)
    monkeypatch.setattr(model_selector, "_resolve_registered_model_alias", _alias)
    monkeypatch.setattr(model_selector, "_resolve_governed_intent_model", governed)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _stop)
    import app.services.intent_router as ir

    monkeypatch.setattr(ir, "resolve_intent_temperature", _temperature)


async def _run_until_stop(intent_result):
    try:
        async for _ in model_selector.call_stream(
            intent_result, "system", [{"role": "user", "content": "x"}], model_override=None,
        ):
            pass
    except _Stop:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_auto_reaction_default_is_not_downgraded_by_intent_policy(monkeypatch, model):
    calls = []

    async def _governed(**kwargs):
        calls.append(kwargs)
        return "claude-sonnet-5-5", "db policy allowed_models"

    _patch_call_stream_preamble(monkeypatch, _governed)
    c = _auto_reaction(model)
    ir = IntentResult(intent="execute", model=model, use_tools=True, tool_group="all")
    c.apply_to_intent_result(ir)
    await _run_until_stop(ir)
    assert calls == [], "계약이 정한 자동응답 기본 모델은 intent 정책이 건드리지 않는다"
    assert c.fallback_chain == []


@pytest.mark.asyncio
async def test_policy_downgrade_of_unpinned_auto_turn_is_recorded_with_reason(monkeypatch, caplog):
    async def _governed(**kwargs):
        return "claude-sonnet-5-5", "db policy allowed_models"

    _patch_call_stream_preamble(monkeypatch, _governed)
    c = tmc.build_turn_contract(
        model_override="auto-default-llm", intent_override=None, intent_model="claude-sonnet", operational_default=OPUS,
    )
    ir = IntentResult(intent="execute", model=OPUS, use_tools=True, tool_group="all")
    c.apply_to_intent_result(ir)
    with caplog.at_level("INFO"):
        await _run_until_stop(ir)
    assert len(c.fallback_chain) == 1
    entry = c.fallback_chain[0]
    assert (entry["from"], entry["to"], entry["kind"]) == (OPUS, "claude-sonnet-5-5", "policy_downgrade")
    assert "execute" in entry["reason"] and "db policy allowed_models" in entry["reason"]
    assert any("cascade_downgrade" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_call_stream_without_contract_keeps_legacy_policy_behavior(monkeypatch):
    calls = []

    async def _governed(**kwargs):
        calls.append(kwargs)
        return None, None

    _patch_call_stream_preamble(monkeypatch, _governed)
    ir = IntentResult(intent="execute", model=OPUS, use_tools=True, tool_group="all")
    await _run_until_stop(ir)
    assert len(calls) == 1


def test_call_stream_blocks_inner_switches_for_pinned_turns():
    src = inspect.getsource(model_selector.call_stream)
    assert "_pinned_no_switch" in src
    assert "and not _pinned_no_switch" in src  # Claude 최후 sonnet 강등
    assert "codex_pinned_no_switch" in src      # Codex -> Fable 전환


@pytest.fixture
def codex_401_harness(monkeypatch):
    """등록된 codex_cli 행이 401 을 내는 상황. 다른 모델로 넘어간 호출은 switched 에 쌓인다."""
    switched = []

    async def _no_key(*_a, **_k):
        return ""

    async def _byok(_sid):
        return {"exempt": True, "providers": [], "user_id": "", "role": ""}

    row = {"provider": "codex", "model_id": "gpt-6.1-sol", "is_active": True, "is_executable": True,
           "metadata": {"execution_backend": "codex_cli"}}

    async def _alias(model, provider=None):
        return "gpt-6.1-sol", row

    async def _row(model_id, provider=None):
        return row

    async def _models():
        return {"gpt-6.1-sol", "claude-fable-5-1"}

    async def _temperature(_intent):
        return 0.3

    async def _quota():
        return False, ""

    async def _codex(model, *_a, **_k):
        yield {"type": "error", "content": model_selector._codex_auth_failure_message("unauthorized")}

    async def _candidates(*_a, **_k):
        return ["claude-fable-5-1"]

    async def _relay(model, *_a, **_k):
        switched.append(model)
        yield {"type": "delta", "content": "fallback"}

    async def _anthropic(_intent, model, *_a, **_k):
        switched.append(model)
        yield {"type": "delta", "content": "fallback"}

    monkeypatch.setattr(model_selector, "_byok_owner_context", _byok)
    monkeypatch.setattr(model_selector, "_get_db_key", _no_key)
    monkeypatch.setattr(model_selector, "_resolve_registered_model_alias", _alias)
    monkeypatch.setattr(model_selector, "_get_registered_model_row", _row)
    monkeypatch.setattr(model_selector, "get_available_model_ids", _models)
    monkeypatch.setattr(model_selector, "_codex_quota_exhausted", _quota)
    monkeypatch.setattr(model_selector, "_stream_codex_relay", _codex)
    monkeypatch.setattr(model_selector, "_configured_llm_fallback_candidates", _candidates)
    monkeypatch.setattr(model_selector, "_stream_cli_relay", _relay)
    monkeypatch.setattr(model_selector, "_stream_anthropic", _anthropic)
    import app.services.intent_router as ir_mod

    monkeypatch.setattr(ir_mod, "resolve_intent_temperature", _temperature)
    return switched


async def _run_codex_turn(contract, *, model_override, locked):
    ir = IntentResult(intent="execute", model="gpt-6.1-sol", use_tools=True, tool_group="all")
    if locked:
        ir.model_locked = True
    contract.apply_to_intent_result(ir)
    return await asyncio.wait_for(
        _collect(model_selector.call_stream(
            ir, "system", [{"role": "user", "content": "x"}], model_override=model_override)),
        timeout=20,
    )


async def _collect(agen):
    return [e async for e in agen]


@pytest.mark.asyncio
@pytest.mark.parametrize("override,locked", [("codex:gpt-6.1-sol", True), ("gpt-6.1-sol", True)])
async def test_pinned_codex_401_is_returned_as_error_without_switching(codex_401_harness, override, locked):
    events = await _run_codex_turn(_pinned(SOL), model_override=override, locked=locked)
    assert codex_401_harness == [], "고정 Codex 모델은 다른 모델로 바뀌면 안 된다"
    assert events[-1]["type"] == "error"
    assert "Codex 인증 실패(재로그인 필요)" in events[-1]["content"]
    assert not any(e.get("type") == "model_fallback" for e in events)


@pytest.mark.asyncio
async def test_pinned_contract_blocks_codex_fallback_even_when_override_is_unqualified_and_unlocked(codex_401_harness):
    # 계약이 고정이면 model_locked/provider 접두사가 없어도 등록 행 폴백 체인이 돌지 않는다.
    events = await _run_codex_turn(_pinned(SOL), model_override=None, locked=False)
    assert codex_401_harness == []
    assert events[-1]["type"] == "error"


@pytest.mark.asyncio
async def test_unpinned_codex_401_still_falls_back_with_visible_notice(codex_401_harness):
    events = await _run_codex_turn(_auto_reaction(SOL), model_override=None, locked=False)
    assert codex_401_harness == ["claude-fable-5-1"]
    assert any(e.get("type") == "model_fallback" and e.get("to_model") == "claude-fable-5-1" for e in events)


@pytest.mark.asyncio
async def test_pinned_codex_quota_returns_error_to_chat_retry_loop(monkeypatch, codex_401_harness):
    async def quota_exhausted():
        return True, "weekly limit"

    async def unexpected_candidates(*_args, **_kwargs):
        pytest.fail("고정 턴의 한도 오류는 채팅 재시도 루프로 반환해야 한다")

    monkeypatch.setattr(model_selector, "_codex_quota_exhausted", quota_exhausted)
    monkeypatch.setattr(model_selector, "_configured_llm_fallback_candidates", unexpected_candidates)
    events = await _run_codex_turn(_pinned(SOL), model_override=SOL, locked=True)

    assert codex_401_harness == []
    assert events[-1]["type"] == "error" and "weekly limit" in events[-1]["content"]


@pytest.mark.asyncio
async def test_pinned_antigravity_peer_returns_error_without_inner_codex_switch(monkeypatch, codex_401_harness):
    model_id = "claude-opus-5-5-high"
    row = {
        "provider": "antigravity", "model_id": model_id,
        "is_active": True, "is_executable": True,
        "metadata": {"execution_backend": "antigravity_relay"},
    }
    calls = []

    async def alias(model, provider=None):
        assert (model, provider) == (model_id, "antigravity")
        return model, row

    async def agy(model, *_args, **_kwargs):
        calls.append(model)
        yield {"type": "error", "content": "AGY 429"}

    async def unexpected_codex():
        pytest.fail("고정 턴의 AGY 실패는 채팅 재시도 루프로 반환해야 한다")

    monkeypatch.setattr(model_selector, "_resolve_registered_model_alias", alias)
    monkeypatch.setattr(model_selector, "_stream_antigravity_relay", agy)
    monkeypatch.setattr(model_selector, "_get_codex_cli_fallback_model_from_db", unexpected_codex)
    events = await _run_codex_turn(_pinned(OPUS), model_override=f"antigravity:{model_id}", locked=True)

    assert calls == [model_id]
    assert events[-1] == {"type": "error", "content": "AGY 429"}


# ── actual_model: 메인 모델 vs 보조 모델 ─────────────────────────────────

def test_done_note_separates_aux_models_from_actual_model(caplog):
    c = _pinned(OPUS)
    event = {
        "actual_model": "claude-opus-5-5", "model_verified": True, "model_mismatch": False,
        "used_models": ["claude-haiku-4-5-20251001", "claude-opus-5-5"],
    }
    with caplog.at_level("INFO"):
        c.note_done(event, "claude-opus-5-5")
    assert c.aux_models == ["claude-haiku-4-5-20251001"]
    assert c.requested_model == OPUS
    assert any("turn_model_aux" in r.getMessage() for r in caplog.records)


def test_done_note_warns_when_actual_differs_without_any_recorded_switch(caplog):
    c = _pinned(OPUS)
    with caplog.at_level("WARNING"):
        c.note_done({"used_models": ["claude-opus-4-8"], "model_verified": True, "model_mismatch": True},
                    "claude-opus-4-8")
    assert any("turn_model_actual_differs" in r.getMessage() for r in caplog.records)
    assert c.fallback_chain == [], "원인 불명의 차이를 전환으로 위조해 기록하지 않는다"


def test_note_switch_dedupes_identical_consecutive_entries():
    c = _auto_reaction(OPUS)
    assert c.note_switch(OPUS, "claude-sonnet-5-5", reason="r", kind="policy_downgrade")
    assert c.note_switch(OPUS, "claude-sonnet-5-5", reason="r", kind="policy_downgrade") is None
    assert c.note_switch(OPUS, OPUS, reason="r", kind="policy_downgrade") is None
    assert len(c.fallback_chain) == 1
    json.dumps(c.fallback_chain)
