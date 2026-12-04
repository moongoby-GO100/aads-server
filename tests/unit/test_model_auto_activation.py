"""발견 모델 자동 활성화(실행 가능성 판정)·Anthropic 수집 폴백·회사별 신선도 노출 회귀 테스트."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.api import llm_models as llm_models_api
from app.services import model_registry
from app.services.model_registry import ProbeOutcome

NOW = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)


def _key_rows(*providers):
    return [
        {
            "id": idx, "provider": provider, "key_name": f"{provider.upper()}_KEY", "priority": 1,
            "is_active": True, "rate_limited_until": None, "last_used_at": NOW, "last_verified_at": NOW,
        }
        for idx, provider in enumerate(providers, start=1)
    ]


def _discovered(provider, model_id, raw=None, key_providers=None):
    key_state = model_registry._build_key_state(_key_rows(*(key_providers or [provider])))
    return model_registry._discovered_model_row(
        provider=provider, model_id=model_id, display_name=model_id, key_state=key_state,
        raw=raw or {}, source=f"{provider}_api",
    )


def _prober(results):
    calls = []

    async def probe(row):
        calls.append((row["provider"], row["model_id"]))
        return results.get(row["model_id"], ProbeOutcome(True))

    probe.calls = calls
    return probe


def _prior(model_id, provider, **fields):
    base = {
        "provider": provider, "model_id": model_id, "is_active": False, "is_executable": False,
        "activation_source": "review_required", "verification_status": "review_required",
        "discovery_source": f"{provider}_api", "retired_at": None, "activation_probe": None,
    }
    base.update(fields)
    return {(provider, model_id): base}


# ── (a) kimi/deepseek: 호출 성공 시 활성, 실패 시 review_required + 사유 ─────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("provider,model_id", [("kimi", "kimi-k3-preview"), ("deepseek", "deepseek-v4")])
async def test_discovered_model_is_inactive_until_probe_and_active_on_success(provider, model_id):
    row = _discovered(provider, model_id)
    assert row["is_active"] is False and row["is_executable"] is False
    assert row["verification_status"] == "review_required"
    assert row["metadata"]["activation_candidate"] is True

    probe = _prober({})
    summary = await model_registry.apply_activation_probes([row], {}, now=NOW, prober=probe)

    assert probe.calls == [(provider, model_id)]
    assert summary["activated"] == [f"{provider}:{model_id}"]
    assert row["is_active"] and row["is_selectable"] and row["is_executable"]
    assert row["verification_status"] == "verified"
    assert row["metadata"]["activation_probe"]["status"] == "ok"
    assert row["metadata"]["requires_admin_review"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,model_id", [("kimi", "kimi-k3-preview"), ("deepseek", "deepseek-v4")])
async def test_probe_failure_leaves_review_required_with_reason(provider, model_id):
    row = _discovered(provider, model_id)
    probe = _prober({model_id: ProbeOutcome(False, "http_404", False)})

    summary = await model_registry.apply_activation_probes([row], {}, now=NOW, prober=probe)

    assert summary["failed"] == [f"{provider}:{model_id}=http_404"]
    assert row["is_active"] is False and row["is_executable"] is False
    assert row["verification_status"] == "review_required"
    assert row["metadata"]["activation_review_reason"] == "http_404"
    assert row["metadata"]["activation_probe"] == {
        "status": "failed", "at": NOW.isoformat(), "error": "http_404", "transient": False, "max_tokens": 16,
        "attempts": 1, "next_retry_at": (NOW + timedelta(hours=24)).isoformat(),
        "error_detail_class": "unknown",  # 비일시 오류의 첫 실패는 24시간 뒤 재시도
    }


@pytest.mark.asyncio
async def test_excluded_model_types_and_missing_key_are_never_called():
    embedding = _discovered("deepseek", "deepseek-embedding-v1")
    tts = _discovered("kimi", "kimi-tts-1")
    no_key = _discovered("deepseek", "deepseek-v5", key_providers=["kimi"])
    probe = _prober({})

    await model_registry.apply_activation_probes([embedding, tts, no_key], {}, now=NOW, prober=probe)

    assert probe.calls == []
    assert embedding["metadata"]["activation_review_reason"] == "not_text_model"
    assert tts["metadata"]["activation_review_reason"] == "not_text_model"
    assert no_key["metadata"]["activation_review_reason"] == "no_runtime_key"
    assert not any(r["is_active"] for r in (embedding, tts, no_key))


@pytest.mark.asyncio
async def test_litellm_alias_follows_same_rule_and_google_alias_stays_blocked():
    alias = _discovered("litellm", "alias-fast-chat")
    google_alias = _discovered(
        "litellm", "alias-google-chat", raw={"litellm_params": {"model": "gemini/gemini-3-flash"}},
    )
    probe = _prober({})

    await model_registry.apply_activation_probes(
        [alias, google_alias], {}, now=NOW, prober=probe, google_routes_enabled=False,
    )

    assert probe.calls == [("litellm", "alias-fast-chat")]
    assert alias["is_active"] is True
    assert google_alias["is_active"] is False
    assert google_alias["metadata"]["activation_review_reason"] == "google_routes_disabled"


@pytest.mark.asyncio
async def test_judged_models_are_not_called_again_and_failures_retry_after_24h():
    ok_row = _discovered("kimi", "kimi-judged-ok")
    fresh_fail = _discovered("kimi", "kimi-fail-recent")
    old_fail = _discovered("kimi", "kimi-fail-old")
    prior = {}
    prior.update(_prior("kimi-judged-ok", "kimi", is_active=True, is_executable=True, activation_source="db",
                        verification_status="verified", activation_probe={"status": "ok", "at": NOW.isoformat()}))
    prior.update(_prior("kimi-fail-recent", "kimi", activation_probe={
        "status": "failed", "at": (NOW - timedelta(hours=3)).isoformat(), "error": "http_400", "transient": False}))
    prior.update(_prior("kimi-fail-old", "kimi", activation_probe={
        "status": "failed", "at": (NOW - timedelta(hours=25)).isoformat(), "error": "http_400", "transient": False}))
    probe = _prober({})

    await model_registry.apply_activation_probes([ok_row, fresh_fail, old_fail], prior, now=NOW, prober=probe)

    assert probe.calls == [("kimi", "kimi-fail-old")]
    assert ok_row["is_active"] is True
    assert fresh_fail["is_active"] is False
    assert fresh_fail["metadata"]["activation_review_reason"] == "http_400"
    assert old_fail["is_active"] is True


@pytest.mark.asyncio
async def test_transient_failure_retries_after_one_hour_and_halts_provider():
    rows = [_discovered("deepseek", f"deepseek-m{i}") for i in range(3)]
    probe = _prober({"deepseek-m0": ProbeOutcome(False, "http_429", True)})

    summary = await model_registry.apply_activation_probes(rows, {}, now=NOW, prober=probe)

    assert probe.calls == [("deepseek", "deepseek-m0")]
    assert sorted(summary["deferred"]) == ["deepseek:deepseek-m1", "deepseek:deepseek-m2"]

    retry_row = _discovered("deepseek", "deepseek-m0")
    prior = _prior("deepseek-m0", "deepseek", activation_probe={
        "status": "failed", "at": (NOW - timedelta(minutes=30)).isoformat(), "error": "http_429", "transient": True})
    probe2 = _prober({})
    await model_registry.apply_activation_probes([retry_row], prior, now=NOW, prober=probe2)
    assert probe2.calls == []
    prior[("deepseek", "deepseek-m0")]["activation_probe"]["at"] = (NOW - timedelta(minutes=61)).isoformat()
    await model_registry.apply_activation_probes([retry_row], prior, now=NOW, prober=probe2)
    assert probe2.calls == [("deepseek", "deepseek-m0")]


@pytest.mark.asyncio
async def test_previously_active_discovered_row_is_carried_not_demoted():
    row = _discovered("kimi", "kimi-legacy-active")
    prior = _prior("kimi-legacy-active", "kimi", is_active=True, is_executable=True, activation_source="db",
                   verification_status="verified")
    probe = _prober({})

    summary = await model_registry.apply_activation_probes([row], prior, now=NOW, prober=probe)

    assert probe.calls == []
    assert summary["carried_active"] == ["kimi:kimi-legacy-active"]
    assert row["is_active"] is True and row["verification_status"] == "verified"


# ── (b) 수동으로 끈 모델은 되살리지 않는다 ───────────────────────────────────────

@pytest.mark.asyncio
async def test_manually_disabled_model_is_not_restored_or_probed():
    never_probed = _discovered("kimi", "kimi-admin-off")
    probed_ok_before = _discovered("deepseek", "deepseek-admin-off")
    prior = {}
    prior.update(_prior("kimi-admin-off", "kimi", activation_source="manual"))
    prior.update(_prior("deepseek-admin-off", "deepseek", activation_source="manual",
                        activation_probe={"status": "ok", "at": (NOW - timedelta(days=2)).isoformat()}))
    probe = _prober({})

    summary = await model_registry.apply_activation_probes(
        [never_probed, probed_ok_before], prior, now=NOW, prober=probe,
    )

    assert probe.calls == []
    assert sorted(summary["manual_kept"]) == ["deepseek:deepseek-admin-off", "kimi:kimi-admin-off"]
    for row in (never_probed, probed_ok_before):
        assert row["is_active"] is False and row["is_selectable"] is False and row["is_executable"] is False
        assert row["activation_source"] == "manual"


@pytest.mark.asyncio
async def test_probe_ok_row_disabled_by_admin_stays_off_even_without_manual_source():
    row = _discovered("kimi", "kimi-off-after-ok")
    prior = _prior("kimi-off-after-ok", "kimi", activation_source="db",
                   activation_probe={"status": "ok", "at": (NOW - timedelta(days=1)).isoformat()})
    probe = _prober({})

    await model_registry.apply_activation_probes([row], prior, now=NOW, prober=probe)

    assert probe.calls == []
    assert row["is_active"] is False


@pytest.mark.asyncio
async def test_skip_keys_for_manually_enabled_rows_are_untouched():
    row = _discovered("kimi", "kimi-admin-on")
    before = dict(row)
    probe = _prober({})

    await model_registry.apply_activation_probes(
        [row], {}, now=NOW, prober=probe, skip_keys=[("kimi", "kimi-admin-on")],
    )

    assert probe.calls == []
    assert row["is_active"] == before["is_active"]


# ── (c) provider 당 호출 5건 상한 ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_per_provider_call_cap_is_five_and_rest_deferred():
    kimi = [_discovered("kimi", f"kimi-n{i:02d}") for i in range(8)]
    deepseek = [_discovered("deepseek", f"deepseek-n{i}") for i in range(2)]
    probe = _prober({})

    summary = await model_registry.apply_activation_probes(kimi + deepseek, {}, now=NOW, prober=probe)

    assert summary["probed"] == {"kimi": 5, "deepseek": 2}
    assert len([c for c in probe.calls if c[0] == "kimi"]) == 5
    assert len(summary["deferred"]) == 3
    deferred_rows = [r for r in kimi if r["metadata"].get("activation_review_reason") == "probe_deferred"]
    assert len(deferred_rows) == 3 and not any(r["is_active"] for r in deferred_rows)
    assert sum(1 for r in kimi if r["is_active"]) == 5


@pytest.mark.asyncio
async def test_deferred_models_are_called_in_next_run_without_repeating_judged_ones():
    rows = [_discovered("kimi", f"kimi-n{i:02d}") for i in range(7)]
    probe1 = _prober({})
    await model_registry.apply_activation_probes(rows, {}, now=NOW, prober=probe1)
    judged = set(probe1.calls)
    assert len(judged) == 5

    prior = {}
    for row in rows:
        probe_meta = row["metadata"].get("activation_probe")
        prior.update(_prior(
            row["model_id"], "kimi", is_active=bool(row["is_active"]), is_executable=bool(row["is_executable"]),
            activation_source=row["activation_source"], activation_probe=probe_meta,
        ))
    next_rows = [_discovered("kimi", f"kimi-n{i:02d}") for i in range(7)]
    probe2 = _prober({})
    await model_registry.apply_activation_probes(next_rows, prior, now=NOW + timedelta(hours=6), prober=probe2)

    assert set(probe2.calls).isdisjoint(judged)
    assert len(probe2.calls) == 2
    assert all(r["is_active"] for r in next_rows)


# ── 템플릿·코덱스 기존 규칙 유지 ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_codex_activates_only_when_host_probe_verified():
    verified = _discovered("codex", "gpt-9-verified", key_providers=[])
    pending = _discovered("codex", "gpt-9-pending", key_providers=[])
    probe = _prober({})

    await model_registry.apply_activation_probes(
        [verified, pending], {}, now=NOW, prober=probe, verified_codex_ids=["gpt-9-verified"],
    )

    assert probe.calls == []
    assert verified["is_active"] is True
    assert pending["is_active"] is False
    assert pending["metadata"]["activation_review_reason"] == "awaiting_host_cli_probe"


def test_template_rows_are_not_touched_by_probe_step():
    template_rows, _ = model_registry.build_registry_snapshots(_key_rows("anthropic"))
    snapshot = [dict(r) for r in template_rows]
    import asyncio

    probe = _prober({})
    asyncio.run(model_registry.apply_activation_probes(template_rows, {}, now=NOW, prober=probe))

    assert probe.calls == []
    assert [r["is_active"] for r in template_rows] == [r["is_active"] for r in snapshot]


# ── (d) Anthropic 수집 폴백 ─────────────────────────────────────────────────────

DOC_TEXT = """
| Claude Fable 5.1 | claude-fable-5-1 | anthropic.claude-fable-5-1-v1:0 |
Vertex: claude-fable-5-1@20261101, claude-sonnet-5@latest
`claude-opus-5-5` and `claude-haiku-4-5-20251001` ; claude-code is a tool, claude-3-5-sonnet-20241022.
Aliases: claude-sonnet-5. See https://docs.anthropic.com/claude-agent-sdk
"""


def test_extract_claude_model_ids_keeps_plain_ids_and_drops_cloud_forms():
    ids = model_registry.extract_claude_model_ids(DOC_TEXT)

    assert "claude-fable-5-1" in ids
    assert "claude-opus-5-5" in ids
    assert "claude-haiku-4-5-20251001" in ids
    assert "claude-sonnet-5" in ids
    assert "claude-code" not in ids
    assert not any("@" in i or ":" in i or "anthropic." in i for i in ids)
    assert ids == sorted(set(ids))


@pytest.fixture
def anthropic_oauth_runtime(monkeypatch):
    async def _key_records(_provider, include_rate_limited=False):
        return [{"key_name": "ANTHROPIC_AUTH_TOKEN", "value": "sk-ant-oat01-test"}]

    from app.core import llm_key_provider

    monkeypatch.setattr(llm_key_provider, "get_provider_key_records", _key_records)


@pytest.mark.asyncio
async def test_anthropic_uses_oauth_models_list_when_available(monkeypatch, anthropic_oauth_runtime):
    docs = AsyncMock(side_effect=AssertionError("docs must not be read when oauth list works"))
    monkeypatch.setattr(model_registry, "_list_anthropic_models_via_oauth", AsyncMock(return_value=[
        {"model_id": "claude-oauth-listed-1", "display_name": "X", "raw": {}},
    ]))
    monkeypatch.setattr(model_registry, "_read_anthropic_docs_model_ids", docs)

    rows, result = await model_registry._fetch_anthropic_models()

    assert [r["model_id"] for r in rows] == ["claude-oauth-listed-1"]
    assert result["status"] == "ok"
    assert result["discovery_source"] == "anthropic_oauth_api"
    docs.assert_not_called()


@pytest.mark.asyncio
async def test_anthropic_falls_back_to_docs_candidates_when_oauth_list_rejected(monkeypatch, anthropic_oauth_runtime):
    monkeypatch.setattr(model_registry, "_list_anthropic_models_via_oauth", AsyncMock(side_effect=RuntimeError("401")))
    monkeypatch.setattr(model_registry, "_read_anthropic_docs_model_ids", AsyncMock(
        return_value=(["claude-fable-5-1", "claude-opus-5-5"], 1_000.0),
    ))

    rows, result = await model_registry._fetch_anthropic_models()

    assert [r["model_id"] for r in rows] == ["claude-fable-5-1", "claude-opus-5-5"]
    assert all(r["raw"]["source"] == "anthropic_models_docs" for r in rows)
    assert result["status"] == "ok"
    assert result["discovery_source"] == "anthropic_docs"
    assert result["oauth_models_api"] == "RuntimeError"


@pytest.mark.asyncio
async def test_anthropic_docs_candidates_activate_only_after_call_check():
    passing = _discovered("anthropic", "claude-fable-5-1")
    failing = _discovered("anthropic", "claude-ghost-9")
    probe = _prober({"claude-ghost-9": ProbeOutcome(False, "http_404", False)})

    await model_registry.apply_activation_probes([passing, failing], {}, now=NOW, prober=probe)

    assert passing["is_active"] is True and passing["verification_status"] == "verified"
    assert failing["is_active"] is False
    assert failing["metadata"]["activation_review_reason"] == "http_404"


@pytest.mark.asyncio
async def test_anthropic_skipped_when_oauth_and_docs_both_unavailable(monkeypatch, anthropic_oauth_runtime):
    monkeypatch.setattr(model_registry, "_list_anthropic_models_via_oauth", AsyncMock(side_effect=RuntimeError("401")))
    monkeypatch.setattr(model_registry, "_read_anthropic_docs_model_ids", AsyncMock(side_effect=RuntimeError("down")))

    rows, result = await model_registry._fetch_anthropic_models()

    assert rows == []
    assert result["status"] == "skipped"
    assert result["error"] == "oauth_runtime_only_models_api_unavailable"


def test_anthropic_probe_does_not_read_api_key_env():
    import inspect

    source = inspect.getsource(model_registry._probe_anthropic_oauth)
    assert "ANTHROPIC_API_KEY" not in source
    assert "sk-ant-api03" not in inspect.getsource(model_registry)


# ── (e) 신선도 노출 필드 ────────────────────────────────────────────────────────

def _model_row(provider, model_id, *, first_seen, verification="review_required", source=None, probe=None):
    return {
        "provider": provider, "model_id": model_id, "first_seen_at": first_seen, "retired_at": None,
        "verification_status": verification, "discovery_source": source or f"{provider}_api", "activation_probe": probe,
    }


def _freshness_inputs():
    freshness = {
        "kimi": {"state": "ok", "reason_class": "", "last_attempt_at": NOW.isoformat(),
                 "last_success_at": NOW.isoformat()},
        "anthropic": {"state": "skipped", "reason_class": "oauth_runtime_only",
                      "last_attempt_at": NOW.isoformat(), "last_success_at": None},
        "deepseek": {"state": "error", "reason_class": "http_401", "last_attempt_at": NOW.isoformat(),
                     "last_success_at": (NOW - timedelta(days=3)).isoformat()},
        "openai": {"state": "error", "reason_class": "timeout", "last_attempt_at": NOW.isoformat(),
                   "last_success_at": (NOW - timedelta(hours=2)).isoformat()},
    }
    rows = [
        _model_row("kimi", "kimi-new-ok", first_seen=NOW - timedelta(days=1), verification="verified",
                   probe={"status": "ok", "at": (NOW - timedelta(days=1)).isoformat()}),
        _model_row("kimi", "kimi-new-pending", first_seen=NOW - timedelta(days=2)),
        _model_row("kimi", "kimi-old-pending", first_seen=NOW - timedelta(days=30)),
        _model_row("kimi", "kimi-old-ok", first_seen=NOW - timedelta(days=30), verification="verified",
                   probe={"status": "ok", "at": (NOW - timedelta(days=20)).isoformat()}),
        _model_row("kimi", "kimi-template", first_seen=NOW - timedelta(days=1), source="template"),
    ]
    return rows, freshness


def test_summarize_model_freshness_fields():
    rows, freshness = _freshness_inputs()

    report = model_registry.summarize_model_freshness(
        model_rows=rows, freshness=freshness, keyed_providers=["kimi", "anthropic", "mystery", "openai"], now=NOW,
    )

    kimi = report["providers"]["kimi"]
    assert kimi["last_success_at"] == NOW.isoformat()
    assert kimi["new_models_7d"] == 2
    assert kimi["auto_activated_7d"] == 1
    assert kimi["review_pending_7d"] == 1
    assert kimi["review_pending_total"] == 2
    assert report["window_days"] == 7
    assert report["keyed_providers_without_collector"] == ["mystery"]
    stuck = {item["provider"]: item for item in report["skipped_or_failed_24h"]}
    assert set(stuck) == {"anthropic", "deepseek"}
    assert stuck["anthropic"]["reason_class"] == "oauth_runtime_only"
    assert stuck["anthropic"]["hours_since_success"] is None
    assert stuck["deepseek"]["hours_since_success"] == 72.0
    assert report["skipped_or_failed_24h_providers"] == ["anthropic", "deepseek"]
    assert "openai" not in stuck
    assert report["providers"]["codex"]["has_collector"] is True


def test_summarize_model_freshness_ignores_retired_and_empty_inputs():
    retired = _model_row("kimi", "kimi-gone", first_seen=NOW)
    retired["retired_at"] = NOW

    report = model_registry.summarize_model_freshness(
        model_rows=[retired], freshness={}, keyed_providers=[], now=NOW,
    )

    assert report["providers"]["kimi"]["new_models_7d"] == 0
    assert report["skipped_or_failed_24h"] == []
    assert report["keyed_providers_without_collector"] == []


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


class _ReportConn:
    def __init__(self, model_rows):
        self.model_rows = model_rows

    async def fetch(self, query, *args):
        assert "FROM llm_models" in query
        return self.model_rows


@pytest.fixture
def freshness_db(monkeypatch):
    rows, freshness = _freshness_inputs()

    class _FrozenDatetime(datetime):  # 7일 창·stale 판정이 실제 시각에 의존해 시간이 지나면 깨지던 것을 고정한다
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(model_registry, "datetime", _FrozenDatetime)
    model_registry.invalidate_registry_cache()
    monkeypatch.setattr(model_registry, "get_pool", lambda: _Pool(_ReportConn(rows)))
    monkeypatch.setattr(model_registry, "_fetch_key_rows", AsyncMock(return_value=_key_rows("kimi", "mystery")))
    monkeypatch.setattr(model_registry, "list_provider_discovery_freshness", AsyncMock(return_value=freshness))
    yield
    model_registry.invalidate_registry_cache()


@pytest.mark.asyncio
async def test_get_model_freshness_report_reads_db_state(freshness_db):
    report = await model_registry.get_model_freshness_report()

    assert report["providers"]["kimi"]["review_pending_total"] == 2
    assert "mystery" in report["keyed_providers_without_collector"]
    assert "anthropic" in report["skipped_or_failed_24h_providers"]


@pytest.mark.asyncio
async def test_provider_summary_endpoint_adds_freshness_and_keeps_existing_fields(monkeypatch, freshness_db):
    monkeypatch.setattr(llm_models_api, "list_provider_summaries", AsyncMock(return_value=[
        {"provider": "kimi", "active_model_count": 1, "runtime_executable": True},
    ]))
    monkeypatch.setattr(llm_models_api, "_fetch_last_registry_sync", AsyncMock(return_value=None))
    monkeypatch.setattr(llm_models_api, "list_provider_discovery_freshness", AsyncMock(return_value={
        "kimi": {"state": "ok", "latest_confirmed": True},
    }))

    body = await llm_models_api.get_provider_summary()

    for existing in ("providers", "latest_confirmed_providers", "not_latest_confirmed_providers", "stale_providers",
                     "total", "active_provider_count", "runtime_executable_provider_count"):
        assert existing in body
    assert body["latest_confirmed_providers"] == ["kimi"]
    kimi = body["providers"][0]
    assert kimi["discovery_freshness"]["state"] == "ok"
    assert kimi["model_freshness"]["new_models_7d"] == 2
    assert kimi["model_freshness"]["auto_activated_7d"] == 1
    assert kimi["model_freshness"]["review_pending_7d"] == 1
    assert body["keyed_providers_without_collector"] == ["mystery"]
    assert body["skipped_or_failed_24h_providers"] == ["anthropic", "deepseek"]


@pytest.mark.asyncio
async def test_provider_summary_survives_freshness_report_failure(monkeypatch):
    monkeypatch.setattr(llm_models_api, "list_provider_summaries", AsyncMock(return_value=[{"provider": "kimi"}]))
    monkeypatch.setattr(llm_models_api, "_fetch_last_registry_sync", AsyncMock(return_value=None))
    monkeypatch.setattr(llm_models_api, "list_provider_discovery_freshness", AsyncMock(return_value={}))
    monkeypatch.setattr(llm_models_api, "get_model_freshness_report", AsyncMock(side_effect=RuntimeError("db")))

    body = await llm_models_api.get_provider_summary()

    assert body["total"] == 1
    assert body["keyed_providers_without_collector"] == []
    assert body["skipped_or_failed_24h_providers"] == []


def test_ops_health_check_exposes_model_freshness_without_dropping_fields():
    from pathlib import Path

    source = (Path(llm_models_api.__file__).parent / "ops.py").read_text(encoding="utf-8")
    assert '"model_freshness": model_freshness' in source
    health_src = source[source.index("async def health_check"):]
    health_src = health_src[: health_src.index('"checked_at"')]
    assert "get_model_freshness_report" not in health_src
    assert "get_cached_model_freshness" in health_src
    assert '"pipeline_healthy": pipeline_healthy and all_containers_ok' in source
    assert '"stalled_count": stalled_count' in source


# ── 재작업: AGY 행 구글 게이트 오분류 / 삭제 심볼 호환 / health-check 캐시 전용 ───────────

def test_antigravity_rows_are_not_google_api_routes_but_gemini_and_litellm_aliases_are():
    agy = {"provider": "antigravity", "model_id": "gemini-3.8-flash-high", "metadata": {}}
    assert model_registry._is_google_route(agy) is False
    assert model_registry._is_google_route({"provider": "gemini", "model_id": "gemini-3-flash"}) is True
    alias = {
        "provider": "litellm", "model_id": "alias-google-chat",
        "metadata": {"raw": {"litellm_params": {"model": "vertex_ai/gemini-3-pro"}}},
    }
    assert model_registry._is_google_route(alias) is True


@pytest.mark.asyncio
async def test_antigravity_gemini_named_row_is_not_marked_google_routes_disabled():
    row = {
        "provider": "antigravity", "model_id": "gemini-3.8-flash-high", "is_active": False,
        "metadata": {"model_source": "discovery", "activation_candidate": True, "execution_backend": "agy_cli"},
    }
    probe = _prober({})

    await model_registry.apply_activation_probes(
        [row], {}, now=NOW, prober=probe, google_routes_enabled=False,
    )

    assert row["metadata"].get("activation_review_reason") != "google_routes_disabled"
    assert probe.calls == [("antigravity", "gemini-3.8-flash-high")]


@pytest.mark.asyncio
async def test_gemini_provider_and_litellm_gemini_alias_still_google_routes_disabled():
    gemini = _discovered("gemini", "gemini-3-flash")
    alias = _discovered("litellm", "alias-g", raw={"litellm_params": {"model": "gemini/gemini-3-flash"}})
    probe = _prober({})

    await model_registry.apply_activation_probes(
        [gemini, alias], {}, now=NOW, prober=probe, google_routes_enabled=False,
    )

    assert probe.calls == []
    assert gemini["metadata"]["activation_review_reason"] == "google_routes_disabled"
    assert alias["metadata"]["activation_review_reason"] == "google_routes_disabled"


def test_legacy_symbols_remain_and_delegate_to_new_logic():
    assert model_registry._is_auto_executable_discovered("openai", "gpt-5.5") is True
    assert model_registry._is_auto_executable_discovered("openai", "gpt-image-2") is False
    assert model_registry._is_auto_executable_discovered("anthropic", "claude-opus-5") is True
    assert model_registry._is_auto_executable_discovered("gemini", "gemini-3-flash", {"supportedGenerationMethods": ["embedContent"]}) is False
    for provider, model_id in [("openai", "gpt-5.5"), ("anthropic", "claude-opus-5"), ("kimi", "kimi-k3")]:
        assert model_registry._is_auto_executable_discovered(provider, model_id) == model_registry._is_text_model_candidate(provider, model_id)
    assert model_registry._anthropic_key_supports_models_api("ANTHROPIC_AUTH_TOKEN") is True
    assert model_registry._anthropic_key_supports_models_api("") is False


@pytest.mark.asyncio
async def test_openai_compat_discovery_companies_go_through_activation_gate():
    groq = _discovered("groq", "llama-4-scout")
    together = _discovered("together", "meta-llama/llama-5")
    assert set(model_registry._OPENAI_COMPAT_DISCOVERY_BASE_URLS) >= {"groq", "together", "cerebras", "sambanova", "mistral", "openrouter", "minimax"}
    assert groq["is_active"] is False and together["is_active"] is False
    probe = _prober({})

    await model_registry.apply_activation_probes([groq, together], {}, now=NOW, prober=probe)

    assert probe.calls == [("groq", "llama-4-scout")]
    assert groq["is_active"] is True and groq["metadata"]["activation_probe"]["status"] == "ok"
    assert together["is_active"] is False
    assert together["metadata"]["activation_review_reason"] == "no_execution_path"


@pytest.mark.asyncio
async def test_activation_cap_applies_to_openai_compat_companies():
    rows = [_discovered("groq", f"llama-{i}") for i in range(8)]
    probe = _prober({})

    summary = await model_registry.apply_activation_probes(rows, {}, now=NOW, prober=probe)

    assert len(probe.calls) == 5
    assert len(summary["deferred"]) == 3


@pytest.mark.asyncio
async def test_cached_freshness_not_ready_without_touching_db_pool(monkeypatch):
    def boom():
        raise AssertionError("health-check path must not acquire the DB pool")

    monkeypatch.setattr(model_registry, "get_pool", boom)
    monkeypatch.setattr(model_registry, "_freshness_snapshot", None)

    assert model_registry.get_cached_model_freshness() == {"status": "not_ready"}


@pytest.mark.asyncio
async def test_refresh_fills_snapshot_and_failure_is_swallowed(monkeypatch, freshness_db):
    monkeypatch.setattr(model_registry, "_freshness_snapshot", None)
    await model_registry.refresh_model_freshness_cache()
    assert model_registry.get_cached_model_freshness()["providers"]["kimi"]["review_pending_total"] == 2

    monkeypatch.setattr(model_registry, "_freshness_snapshot", None)
    monkeypatch.setattr(model_registry, "get_pool", lambda: (_ for _ in ()).throw(RuntimeError("db")))
    await model_registry.refresh_model_freshness_cache()
    assert model_registry.get_cached_model_freshness() == {"status": "not_ready"}


# ── 3차 재작업: 키 복구·Google 정책 순서·자동활성 끔 상태 보존 ───────────────────────

_OK_PROBE = {"status": "ok", "at": (NOW - timedelta(days=2)).isoformat(), "error": "", "transient": False}


@pytest.mark.asyncio
async def test_probe_success_then_key_unavailable_then_key_restored_reactivates_after_reprobe():
    provider, model_id = "kimi", "kimi-k3-recover"

    # 1) 성공 이력이 있는 활성 모델의 키가 사라진다 → 시스템이 끈다(관리자 표식 아님).
    no_key = _discovered(provider, model_id, key_providers=["deepseek"])
    prior_active = _prior(model_id, provider, is_active=True, is_executable=True, activation_source="db",
                          verification_status="verified", activation_probe=_OK_PROBE)
    off_probe = _prober({})
    await model_registry.apply_activation_probes([no_key], prior_active, now=NOW, prober=off_probe)
    assert no_key["is_active"] is False
    assert no_key["metadata"]["activation_review_reason"] == "no_runtime_key"
    assert no_key["metadata"]["deactivation_source"] == "system"
    assert no_key["activation_source"] != "manual"
    assert off_probe.calls == []

    # 2) 그 상태가 저장된 뒤 키가 복구되면 수동 고정이 아니라 재-probe 후 다시 켠다.
    stored = _prior(model_id, provider, is_active=False, activation_source=no_key["activation_source"],
                    activation_probe=no_key["metadata"]["activation_probe"],
                    deactivation_source=no_key["metadata"]["deactivation_source"])
    restored = _discovered(provider, model_id)
    probe = _prober({})
    summary = await model_registry.apply_activation_probes([restored], stored, now=NOW, prober=probe)

    assert probe.calls == [(provider, model_id)]
    assert summary["manual_kept"] == []
    assert restored["is_active"] is True and restored["activation_source"] == "db"
    assert restored["metadata"].get("deactivation_source") is None


@pytest.mark.asyncio
async def test_system_disabled_model_stays_off_when_reprobe_fails():
    row = _discovered("kimi", "kimi-k3-recover-fail")
    stored = _prior("kimi-k3-recover-fail", "kimi", activation_source="fallback",
                    activation_probe=_OK_PROBE, deactivation_source="system")
    probe = _prober({"kimi-k3-recover-fail": ProbeOutcome(False, "http_401")})

    await model_registry.apply_activation_probes([row], stored, now=NOW, prober=probe)

    assert probe.calls == [("kimi", "kimi-k3-recover-fail")]
    assert row["is_active"] is False
    assert row["metadata"]["activation_review_reason"] == "http_401"


@pytest.mark.asyncio
async def test_admin_disabled_model_stays_off_after_key_restored():
    admin_manual = _discovered("kimi", "kimi-admin-off-restored")
    admin_marked = _discovered("deepseek", "deepseek-admin-off-restored")
    prior = {}
    prior.update(_prior("kimi-admin-off-restored", "kimi", activation_source="manual", activation_probe=_OK_PROBE))
    prior.update(_prior("deepseek-admin-off-restored", "deepseek", activation_source="db",
                        activation_probe=_OK_PROBE, deactivation_source="admin"))
    probe = _prober({})

    await model_registry.apply_activation_probes([admin_manual, admin_marked], prior, now=NOW, prober=probe)

    assert probe.calls == []
    assert admin_manual["is_active"] is False and admin_manual["activation_source"] == "manual"
    assert admin_marked["is_active"] is False and admin_marked["activation_source"] == "manual"


@pytest.mark.asyncio
async def test_google_policy_blocks_litellm_gemini_alias_even_with_probe_history_or_active_prior():
    raw = {"litellm_params": {"model": "gemini/gemini-3-flash"}}
    with_history = _discovered("litellm", "alias-g-history", raw=raw)
    active_prior = _discovered("litellm", "alias-g-active", raw=raw)
    system_off = _discovered("litellm", "alias-g-system-off", raw=raw)
    prior = {}
    prior.update(_prior("alias-g-history", "litellm", activation_source="db", is_active=True, is_executable=True,
                        activation_probe=_OK_PROBE))
    prior.update(_prior("alias-g-active", "litellm", activation_source="db", is_active=True, is_executable=True))
    prior.update(_prior("alias-g-system-off", "litellm", activation_probe=_OK_PROBE, deactivation_source="system"))
    probe = _prober({})

    await model_registry.apply_activation_probes(
        [with_history, active_prior, system_off], prior, now=NOW, prober=probe, google_routes_enabled=False,
    )

    assert probe.calls == []
    for row in (with_history, active_prior, system_off):
        assert row["is_active"] is False
        assert row["metadata"]["activation_review_reason"] == "google_routes_disabled"


@pytest.mark.asyncio
async def test_google_policy_does_not_block_antigravity_rows_and_allows_when_enabled():
    agy = _discovered("antigravity", "gemini-3-pro-agy")
    agy_prior = _prior("gemini-3-pro-agy", "antigravity", is_active=True, is_executable=True,
                       activation_source="db", activation_probe=_OK_PROBE)
    alias = _discovered("litellm", "alias-g-enabled", raw={"litellm_params": {"model": "gemini/gemini-3-flash"}})
    alias_prior = _prior("alias-g-enabled", "litellm", is_active=True, is_executable=True, activation_source="db",
                         activation_probe=_OK_PROBE)
    prior = {**agy_prior, **alias_prior}

    await model_registry.apply_activation_probes(
        [agy], agy_prior, now=NOW, prober=_prober({}), google_routes_enabled=False,
    )
    await model_registry.apply_activation_probes(
        [alias], prior, now=NOW, prober=_prober({}), google_routes_enabled=True,
    )

    assert agy["metadata"].get("activation_review_reason") != "google_routes_disabled"
    assert agy["is_active"] is True
    assert alias["is_active"] is True


@pytest.mark.asyncio
async def test_activation_disabled_flag_keeps_existing_state_and_blocks_only_new_activation():
    kept = _discovered("kimi", "kimi-auto-active")
    fresh = _discovered("kimi", "kimi-brand-new")
    prior = _prior("kimi-auto-active", "kimi", is_active=True, is_executable=True, activation_source="db",
                   verification_status="verified", activation_probe=_OK_PROBE)
    probe = _prober({})

    summary = await model_registry.apply_activation_probes(
        [kept, fresh], prior, now=NOW, prober=probe, activation_enabled=False,
    )

    assert probe.calls == []
    assert kept["is_active"] is True and kept["activation_source"] == "db"
    assert kept["verification_status"] == "verified"
    assert kept["metadata"]["activation_probe"] == _OK_PROBE
    assert summary["carried_active"] == ["kimi:kimi-auto-active"]
    assert fresh["is_active"] is False
    assert fresh["metadata"]["activation_review_reason"] == "auto_activation_disabled"


class _SyncTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _SyncConn:
    """sync 가 쓰는 SQL 만 흉내 낸다. llm_models UPSERT 결과를 다음 sync 의 활성화 상태로 돌려준다."""

    def __init__(self):
        self.models: dict[tuple[str, str], dict] = {}

    def transaction(self):
        return _SyncTx()

    async def fetchval(self, query, *args):
        assert "pg_try_advisory_lock" in query  # sync 직렬화 락
        return True

    async def fetch(self, query, *args):
        if "activation_source = 'manual'" in query:
            return []
        if query.strip() == "SELECT provider, model_id FROM llm_models":
            return [{"provider": p, "model_id": m} for p, m in self.models]
        if "SELECT provider, model_id, input_cost, output_cost, supports_thinking" in query:
            return []  # DB 우선 속성 조회 — 이 fake 는 저장된 가격·thinking 값이 없다.
        if "activation_probe" in query:
            return [
                {
                    "provider": p, "model_id": m, "is_active": v["is_active"], "is_executable": v["is_executable"],
                    "activation_source": v["activation_source"], "verification_status": v["verification_status"],
                    "discovery_source": v["discovery_source"], "retired_at": None,
                    "activation_probe": (v["metadata"].get("activation_probe") and
                                         json.dumps(v["metadata"]["activation_probe"])),
                    "deactivation_source": v["metadata"].get("deactivation_source"),
                }
                for (p, m), v in self.models.items()
            ]
        if "status = 'verified'" in query or "MAX(created_at) AS last_success_at" in query:
            return []
        if "INSERT INTO llm_model_candidates" in query or "SELECT provider, model_id, execution_model_id" in query:
            return []
        if "FROM model_routing_preferences" in query or "INSERT INTO model_routing_preferences" in query:
            return []
        raise AssertionError(f"unexpected fetch: {query[:80]}")

    async def execute(self, query, *args):
        if "INSERT INTO llm_models" in query:
            self.models[(args[0], args[1])] = {
                "is_active": args[11], "activation_source": args[12], "metadata": json.loads(args[14]),
                "discovery_source": args[16], "verification_status": args[17], "is_executable": args[22],
            }
        return "OK"


@pytest.mark.asyncio
async def test_sync_twice_with_auto_activate_off_keeps_active_state_and_probe_history(monkeypatch):
    conn = _SyncConn()
    row_template = _discovered("kimi", "kimi-auto-active")
    conn.models[("kimi", "kimi-auto-active")] = {
        "is_active": True, "activation_source": "db", "metadata": {"activation_probe": _OK_PROBE},
        "discovery_source": "kimi_api", "verification_status": "verified", "is_executable": True,
    }

    class _Acq:
        async def __aenter__(self_inner):
            return conn

        async def __aexit__(self_inner, *exc):
            return False

    class _P:
        def acquire(self_inner):
            return _Acq()

    async def fake_discover(key_rows, **kwargs):
        run = {"provider": "kimi", "status": "ok", "state": "ok", "count": 1, "model_source": "discovery",
               "last_success_at": NOW.isoformat()}
        return [dict(row_template, metadata=dict(row_template["metadata"]))], [run]

    monkeypatch.setenv("LLM_MODEL_AUTO_ACTIVATE", "0")
    monkeypatch.setattr(model_registry, "get_pool", lambda: _P())
    monkeypatch.setattr(model_registry, "_fetch_key_rows", AsyncMock(return_value=_key_rows("kimi")))
    monkeypatch.setattr(model_registry, "append_key_audit_log", AsyncMock())
    monkeypatch.setattr(model_registry, "discover_provider_model_rows", fake_discover)
    monkeypatch.setattr("app.services.ohvis_alert.notify", AsyncMock(return_value=True))

    for _ in range(2):
        result = await model_registry.sync_model_registry(triggered_by="test", reason="unit")
        assert result["ok"] is True
        saved = conn.models[("kimi", "kimi-auto-active")]
        assert saved["is_active"] is True and saved["is_executable"] is True
        assert saved["activation_source"] == "db"
        assert saved["metadata"]["activation_probe"] == _OK_PROBE


# ── 검수 지적(runner-b6dd5254) 회귀: 자동 활성화 끔은 codex 신규 활성화도 막는다 ─────────────

@pytest.mark.asyncio
async def test_codex_verified_new_row_stays_off_when_auto_activation_disabled():
    new = _discovered("codex", "gpt-9-new", key_providers=[])
    kept = _discovered("codex", "gpt-9-kept", key_providers=[])
    prior = _prior("gpt-9-kept", "codex", is_active=True, is_executable=True, activation_source="db",
                   verification_status="verified")

    summary = await model_registry.apply_activation_probes(
        [new, kept], prior, now=NOW, prober=_prober({}),
        verified_codex_ids=["gpt-9-new", "gpt-9-kept"], activation_enabled=False,
    )

    assert new["is_active"] is False
    assert new["metadata"]["activation_review_reason"] == "auto_activation_disabled"
    assert kept["is_active"] is True
    assert summary["activated"] == []
    assert summary["carried_active"] == ["codex:gpt-9-kept"]


# ── 검수 지적(runner-b6dd5254) 회귀: 수동 활성 Gemini 별칭도 Google 정책을 넘지 못한다 ────────

class _ManualSyncConn(_SyncConn):
    async def fetch(self, query, *args):
        if "activation_source = 'manual'" in query:
            return [
                {"provider": p, "model_id": m}
                for (p, m), v in self.models.items()
                if v["activation_source"] == "manual"
                and (v["is_active"] or v["metadata"].get("deactivation_source") == "policy_manual")
            ]
        return await super().fetch(query, *args)


async def _sync_manual_alias(monkeypatch, conn, row_template, google_enabled):
    class _Acq:
        async def __aenter__(self_inner):
            return conn

        async def __aexit__(self_inner, *exc):
            return False

    class _P:
        def acquire(self_inner):
            return _Acq()

    async def fake_discover(key_rows, **kwargs):
        run = {"provider": "litellm", "status": "ok", "state": "ok", "count": 1, "model_source": "discovery",
               "last_success_at": NOW.isoformat()}
        return [dict(row_template, metadata=dict(row_template["metadata"]))], [run]

    monkeypatch.setattr(model_registry, "get_pool", lambda: _P())
    monkeypatch.setattr(model_registry, "_fetch_key_rows", AsyncMock(return_value=_key_rows("litellm")))
    monkeypatch.setattr(model_registry, "append_key_audit_log", AsyncMock())
    monkeypatch.setattr(model_registry, "discover_provider_model_rows", fake_discover)
    monkeypatch.setattr(model_registry, "_google_commercial_routes_enabled", AsyncMock(return_value=google_enabled))
    monkeypatch.setattr("app.services.ohvis_alert.notify", AsyncMock(return_value=True))
    result = await model_registry.sync_model_registry(triggered_by="test", reason="unit")
    assert result["ok"] is True


@pytest.mark.asyncio
async def test_manual_active_gemini_alias_is_blocked_by_google_policy_and_restored_when_enabled(monkeypatch):
    conn = _ManualSyncConn()
    key = ("litellm", "alias-g-manual")
    row_template = _discovered("litellm", "alias-g-manual", raw={"litellm_params": {"model": "gemini/gemini-3-flash"}})
    conn.models[key] = {
        "is_active": True, "activation_source": "manual", "metadata": {},
        "discovery_source": "litellm_api", "verification_status": "verified", "is_executable": True,
    }

    await _sync_manual_alias(monkeypatch, conn, row_template, google_enabled=False)
    saved = conn.models[key]
    assert saved["is_active"] is False and saved["is_executable"] is False
    assert saved["activation_source"] == "manual"
    assert saved["metadata"]["deactivation_source"] == "policy_manual"
    assert saved["metadata"]["activation_review_reason"] == "google_routes_disabled"

    await _sync_manual_alias(monkeypatch, conn, row_template, google_enabled=True)
    saved = conn.models[key]
    assert saved["is_active"] is True and saved["is_executable"] is True
    assert saved["activation_source"] == "manual"
    assert saved["metadata"].get("deactivation_source") is None


# ── 429 backoff / Retry-After / 영구 실패 분류 ─────────────────────────────────

@pytest.mark.asyncio
async def test_429_records_exponential_backoff_and_retry_after_floor_then_activates():
    row = _discovered("kimi", "kimi-429")
    fail = _prober({"kimi-429": ProbeOutcome(False, "http_429", True)})
    await model_registry.apply_activation_probes([row], {}, now=NOW, prober=fail)
    p1 = row["metadata"]["activation_probe"]
    assert p1["attempts"] == 1 and p1["transient"] is True
    assert model_registry._parse_timestamp(p1["next_retry_at"]) == NOW + timedelta(minutes=5)

    # backoff 안에서는 호출하지 않는다(중복 probe 방지).
    prior = _prior("kimi-429", "kimi", activation_probe=p1)
    again = _prober({})
    r2 = _discovered("kimi", "kimi-429")
    await model_registry.apply_activation_probes([r2], prior, now=NOW + timedelta(minutes=4), prober=again)
    assert again.calls == [] and r2["is_active"] is False

    # backoff 후 2차 실패: 10분 vs Retry-After 3600초 → 더 긴 쪽.
    later = NOW + timedelta(minutes=6)
    r3 = _discovered("kimi", "kimi-429")
    fail2 = _prober({"kimi-429": ProbeOutcome(False, "http_429", True, 3600.0)})
    await model_registry.apply_activation_probes([r3], prior, now=later, prober=fail2)
    p2 = r3["metadata"]["activation_probe"]
    assert p2["attempts"] == 2
    assert model_registry._parse_timestamp(p2["next_retry_at"]) == later + timedelta(hours=1)

    # 시각이 지나면 재검증 성공 → 활성화.
    r4 = _discovered("kimi", "kimi-429")
    ok = _prober({})
    prior4 = _prior("kimi-429", "kimi", activation_probe=p2)
    await model_registry.apply_activation_probes([r4], prior4, now=later + timedelta(hours=1, minutes=1), prober=ok)
    assert ok.calls == [("kimi", "kimi-429")]
    assert r4["is_active"] and r4["is_executable"]


def test_backoff_is_capped_and_permanent_errors_start_at_24h():
    prior = {"status": "failed", "transient": True, "attempts": 20}
    attempts, due = model_registry._activation_next_retry(prior, ProbeOutcome(False, "http_429", True), NOW)
    assert due == NOW + timedelta(hours=6) and attempts == 21
    _, due = model_registry._activation_next_retry({}, ProbeOutcome(False, "http_429", True, 10**6), NOW)
    assert due == NOW + timedelta(hours=24)
    for err in ("http_401", "http_404"):
        attempts, due = model_registry._activation_next_retry({}, ProbeOutcome(False, err, False), NOW)
        assert attempts == 1 and due == NOW + timedelta(hours=24)
    assert model_registry._parse_retry_after("-1") is None
    assert model_registry._parse_retry_after("Wed, 21 Oct") is None
    assert model_registry._parse_retry_after("30") == 30.0


@pytest.mark.asyncio
async def test_transient_failure_does_not_demote_verified_or_manual_disabled_rows():
    ok_row = _discovered("kimi", "kimi-verified")
    off_row = _discovered("kimi", "kimi-admin-off")
    prior = {}
    prior.update(_prior("kimi-verified", "kimi", is_active=True, is_executable=True, activation_source="db",
                        verification_status="verified", activation_probe={"status": "ok", "at": NOW.isoformat()}))
    prior.update(_prior("kimi-admin-off", "kimi", activation_source="manual",
                        activation_probe={"status": "ok", "at": NOW.isoformat()}))
    probe = _prober({m: ProbeOutcome(False, "http_429", True) for m in ("kimi-verified", "kimi-admin-off")})
    await model_registry.apply_activation_probes([ok_row, off_row], prior, now=NOW, prober=probe)
    assert probe.calls == []
    assert ok_row["is_active"] is True and off_row["is_active"] is False
    assert off_row["metadata"]["manual_disabled"] is True


@pytest.mark.asyncio
async def test_single_oauth_account_preserves_retry_after_header(monkeypatch):
    seen = _fake_anthropic(monkeypatch, {"t1": (429, {"retry-after": "120"})})
    out = await model_registry._probe_anthropic_oauth("claude-fable-5-2")
    assert out == ProbeOutcome(False, "http_429", True, 120.0)
    assert seen == [("t1", "claude-fable-5-2")]


@pytest.mark.asyncio
async def test_has_due_activation_retry_only_for_due_transient_failures(monkeypatch):
    def rows(next_retry):
        return [{"activation_probe": {"status": "failed", "transient": True, "next_retry_at": next_retry.isoformat()}}]

    for offset, expected in ((timedelta(minutes=-1), True), (timedelta(minutes=30), False)):
        conn = _ReportConn(rows(datetime.now(timezone.utc) + offset))
        monkeypatch.setattr(model_registry, "get_pool", lambda c=conn: _Pool(c))
        assert await model_registry.has_due_activation_retry() is expected


# ── 재작업 라운드 1: 기존 기록 복구 · 동시 sync · 계정별 집계 · Retry-After 날짜 ──────────────

def test_legacy_failed_probe_without_next_retry_at_is_due_after_transient_interval():
    """운영의 Fable 5.2 기록(http_429, next_retry_at 없음)도 at + 1시간 뒤에는 재시도 대상이다."""
    legacy = {"status": "failed", "at": NOW.isoformat(), "error": "http_429", "transient": True, "max_tokens": 16}
    assert model_registry._probe_retry_due_at(legacy) == NOW + timedelta(hours=1)
    assert model_registry._probe_retry_due_at({**legacy, "transient": False}) == NOW + timedelta(hours=24)
    assert model_registry._probe_retry_due_at({"status": "failed"}) is None


@pytest.mark.asyncio
async def test_has_due_activation_retry_detects_legacy_record_without_next_retry_at(monkeypatch):
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    legacy = {"status": "failed", "at": old.isoformat(), "error": "http_429", "transient": True}
    conn = _ReportConn([{"activation_probe": legacy}])
    monkeypatch.setattr(model_registry, "get_pool", lambda: _Pool(conn))
    assert await model_registry.has_due_activation_retry() is True
    fresh = dict(legacy, at=datetime.now(timezone.utc).isoformat())
    conn = _ReportConn([{"activation_probe": fresh}])
    monkeypatch.setattr(model_registry, "get_pool", lambda: _Pool(conn))
    assert await model_registry.has_due_activation_retry() is False


@pytest.mark.asyncio
async def test_legacy_transient_failure_is_reprobed_and_activated_once_due():
    legacy = {"status": "failed", "at": NOW.isoformat(), "error": "http_429", "transient": True}
    prior = _prior("kimi-legacy", "kimi", activation_probe=legacy)
    early = _discovered("kimi", "kimi-legacy")
    skip = _prober({})
    await model_registry.apply_activation_probes([early], prior, now=NOW + timedelta(minutes=30), prober=skip)
    assert skip.calls == [] and early["is_active"] is False
    due = _discovered("kimi", "kimi-legacy")
    ok = _prober({})
    await model_registry.apply_activation_probes([due], prior, now=NOW + timedelta(hours=1, minutes=1), prober=ok)
    assert ok.calls == [("kimi", "kimi-legacy")] and due["is_active"] and due["is_executable"]


@pytest.mark.asyncio
async def test_concurrent_syncs_are_serialized_and_probe_each_model_once(monkeypatch):
    conn = _SyncConn()

    class _Acq:
        async def __aenter__(self_inner):
            return conn

        async def __aexit__(self_inner, *exc):
            return False

    class _P:
        def acquire(self_inner):
            return _Acq()

    template = _discovered("kimi", "kimi-race")

    async def fake_discover(key_rows, **kwargs):
        run = {"provider": "kimi", "status": "ok", "state": "ok", "count": 1, "model_source": "discovery",
               "last_success_at": NOW.isoformat()}
        return [dict(template, metadata=dict(template["metadata"]))], [run]

    calls = []

    async def slow_probe(row):
        calls.append(row["model_id"])
        await asyncio.sleep(0.05)  # 겹치면 두 번째 sync 가 같은 시점에 probe 를 시작할 수 있는 창
        return ProbeOutcome(True)

    monkeypatch.setattr(model_registry, "get_pool", lambda: _P())
    monkeypatch.setattr(model_registry, "probe_model_execution", slow_probe)
    monkeypatch.setattr(model_registry, "_fetch_key_rows", AsyncMock(return_value=_key_rows("kimi")))
    monkeypatch.setattr(model_registry, "append_key_audit_log", AsyncMock())
    monkeypatch.setattr(model_registry, "discover_provider_model_rows", fake_discover)
    monkeypatch.setattr("app.services.ohvis_alert.notify", AsyncMock(return_value=True))

    results = await asyncio.gather(*(model_registry.sync_model_registry(triggered_by="t", reason="r") for _ in range(3)))
    assert all(r["ok"] for r in results)
    assert calls == ["kimi-race"]  # 두 번째·세 번째 sync 는 첫 sync 의 성공 기록을 보고 probe 하지 않는다.
    saved = conn.models[("kimi", "kimi-race")]
    assert saved["is_active"] is True and saved["metadata"]["activation_probe"]["status"] == "ok"


def test_parse_retry_after_accepts_http_date_and_rejects_garbage():
    now = datetime(2026, 11, 11, 0, 0, 0, tzinfo=timezone.utc)
    assert model_registry._parse_retry_after("Wed, 11 Nov 2026 00:02:00 GMT", now=now) == 120.0
    assert model_registry._parse_retry_after("Tue, 10 Nov 2026 23:00:00 GMT", now=now) == 0.0  # 과거 → 즉시(backoff 가 하한)
    assert model_registry._parse_retry_after("soon", now=now) is None
    assert model_registry._parse_retry_after(None) is None


def test_aggregate_probe_failures_keeps_transient_and_longest_retry_after():
    agg = model_registry._aggregate_probe_failures
    assert agg([ProbeOutcome(False, "http_429", True, 120.0), ProbeOutcome(False, "http_401", False)]) == \
        ProbeOutcome(False, "http_429", True, 120.0)
    assert agg([ProbeOutcome(False, "http_429", True, 60.0), ProbeOutcome(False, "http_429", True, 900.0)]) == \
        ProbeOutcome(False, "http_429", True, 900.0)
    assert agg([ProbeOutcome(False, "http_429", True, None), ProbeOutcome(False, "http_429", True, 30.0)]).retry_after == 30.0
    assert agg([ProbeOutcome(False, "http_401", False), ProbeOutcome(False, "http_404", False)]) == \
        ProbeOutcome(False, "http_404", False)
    assert agg([]) == ProbeOutcome(False, "no_oauth_token", False)


def _fake_anthropic(monkeypatch, per_token):
    import anthropic
    import httpx
    from app.core import auth_provider

    seen = []

    class FakeClient:
        def __init__(self, token):
            self.token = token

        def with_options(self, **_):
            return self

        @property
        def messages(self):
            return self

        async def create(self, **kw):
            seen.append((self.token, kw["model"]))
            status, headers = per_token[self.token]
            resp = httpx.Response(status, headers=headers, request=httpx.Request("POST", "https://x"))
            cls = {429: anthropic.RateLimitError, 401: anthropic.AuthenticationError, 404: anthropic.NotFoundError}[status]
            raise cls("err", response=resp, body=None)

    async def tokens():
        return list(per_token)

    monkeypatch.setattr(auth_provider, "get_oauth_tokens_async", tokens)
    monkeypatch.setattr(auth_provider, "create_anthropic_client", lambda token: FakeClient(token))
    return seen


@pytest.mark.asyncio
async def test_oauth_probe_429_then_401_stays_transient_with_first_retry_after(monkeypatch):
    seen = _fake_anthropic(monkeypatch, {"t1": (429, {"retry-after": "120"}), "t2": (401, {})})
    out = await model_registry._probe_anthropic_oauth("claude-fable-5-2")
    assert out == ProbeOutcome(False, "http_429", True, 120.0)
    assert [m for _, m in seen] == ["claude-fable-5-2"] * 2


@pytest.mark.asyncio
async def test_oauth_probe_both_429_keeps_longest_wait_and_404_is_permanent(monkeypatch):
    _fake_anthropic(monkeypatch, {"t1": (429, {"retry-after": "900"}), "t2": (429, {"retry-after": "60"})})
    out = await model_registry._probe_anthropic_oauth("claude-fable-5-2")
    assert out == ProbeOutcome(False, "http_429", True, 900.0)
    _fake_anthropic(monkeypatch, {"t1": (404, {}), "t2": (401, {})})
    out = await model_registry._probe_anthropic_oauth("claude-fable-5-2")
    assert out.transient is False


@pytest.mark.asyncio
async def test_probe_model_execution_sends_row_execution_model_unchanged(monkeypatch):
    """사용자가 고른 모델과 다른 모델로 조용히 치환하지 않는다 — probe 는 행의 execution_model_id 로 호출한다."""
    captured = []

    async def fake(model):
        captured.append(model)
        return ProbeOutcome(True)

    monkeypatch.setattr(model_registry, "_probe_anthropic_oauth", fake)
    row = _discovered("anthropic", "claude-fable-5-2")
    row["metadata"]["execution_backend"] = "anthropic_oauth_direct"  # 비릴레이 행은 직접 OAuth probe
    await model_registry.probe_model_execution(row)
    assert captured == [str(row.get("execution_model_id") or row["model_id"])]
    assert "fable-5-2" in captured[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("second_result", ["timeout", "success"])
async def test_slow_second_oauth_account_preserves_first_retry_after(monkeypatch, second_result):
    """Scaled wall times reproduce 19s 429 + slow second account without a 25s outer cancellation."""
    import anthropic
    import httpx
    from app.core import auth_provider

    monkeypatch.setattr(model_registry, "_ACTIVATION_PROBE_TIMEOUT_SECONDS", 0.05)
    seen = []

    class Client:
        def __init__(self, token):
            self.token = token
            self.messages = self

        def with_options(self, **kwargs):
            return self

        async def create(self, **kwargs):
            seen.append((self.token, kwargs["model"]))
            if self.token == "one":
                await asyncio.sleep(0.04)
                response = httpx.Response(429, headers={"Retry-After": "3600"}, request=httpx.Request("POST", "https://fixture"))
                raise anthropic.RateLimitError("limited", response=response, body=None)
            await asyncio.sleep(0.03 if second_result == "success" else 1)
            return object()

    monkeypatch.setattr(auth_provider, "get_oauth_tokens_async", AsyncMock(return_value=["one", "two"]))
    monkeypatch.setattr(auth_provider, "create_anthropic_client", lambda token: Client(token))
    row = _discovered("anthropic", "claude-fable-5-2")
    row["metadata"]["execution_backend"] = "anthropic_oauth_direct"  # 비릴레이 행은 직접 OAuth probe
    await model_registry.apply_activation_probes([row], {}, now=NOW)
    assert seen == [("one", "claude-fable-5-2"), ("two", "claude-fable-5-2")]
    if second_result == "success":
        assert row["is_executable"] is True
    else:
        probe = row["metadata"]["activation_probe"]
        assert probe["error"] == "http_429"
        assert probe["next_retry_at"] == (NOW + timedelta(hours=1)).isoformat()
        assert row["is_executable"] is False


# ── Claude CLI 릴레이 행: 실제 응답(result·modelUsage)으로 활성화 판정 ─────────────

def _relay_row(model="claude-fable-5-2"):
    return {
        "provider": "anthropic", "model_id": model,
        "metadata": {"execution_backend": "claude_cli_relay"},
    }


def _patch_relay(monkeypatch, events):
    from app.services import model_selector

    async def fake_once(model, system_prompt, messages, **kwargs):
        assert kwargs.get("oauth_slot") in {"1", "2"}
        for ev in events:
            yield ev

    monkeypatch.setattr(model_selector, "_stream_cli_relay_once", fake_once)
    monkeypatch.setattr(model_registry, "_list_probe_slots", AsyncMock(return_value=["1"]))


def _done(text="OK", models=("claude-fable-5-2",), **extra):
    return {"type": "done", "result_text": text, "model_usage_models": list(models),
            "used_models": ["claude-fable-5-2"], **extra}


@pytest.mark.asyncio
async def test_cli_relay_success_requires_result_text_and_model_usage(monkeypatch):
    _patch_relay(monkeypatch, [{"type": "delta", "content": "OK"}, _done()])
    assert (await model_registry.probe_model_execution(_relay_row())).ok is True


@pytest.mark.asyncio
@pytest.mark.parametrize("done", [_done(text=""), _done(text="  "), _done(models=())])
async def test_cli_relay_delta_alone_does_not_activate(monkeypatch, done):
    _patch_relay(monkeypatch, [{"type": "delta", "content": "OK"}, done])
    assert (await model_registry.probe_model_execution(_relay_row())).ok is False


@pytest.mark.asyncio
async def test_cli_relay_success_without_delta(monkeypatch):
    _patch_relay(monkeypatch, [_done()])
    assert (await model_registry.probe_model_execution(_relay_row())).ok is True


@pytest.mark.asyncio
async def test_cli_relay_version_required_is_permanent_with_visible_reason(monkeypatch):
    msg = "There's an issue with the selected model. It does not support this model; version 2.1.290 or newer is required. /root/x"
    _patch_relay(monkeypatch, [{"type": "error", "content": msg}])
    out = await model_registry.probe_model_execution(_relay_row())
    assert out == ProbeOutcome(False, "cli_version_required:2.1.290", False, None, "cli_version", ("1",))
    row = _discovered("anthropic", "claude-fable-5-2")
    row["metadata"]["execution_backend"] = "claude_cli_relay"
    await model_registry.apply_activation_probes([row], {}, now=NOW, prober=_prober_fixed(out))
    assert row["is_active"] is False
    assert row["metadata"]["activation_probe"]["error"] == "cli_version_required:2.1.290"


def _prober_fixed(outcome):
    async def probe(row):
        return outcome
    return probe


@pytest.mark.asyncio
async def test_cli_429_with_future_reset_keeps_retry_after_in_next_retry(monkeypatch):
    _patch_relay(monkeypatch, [{"type": "error", "content": "API Error: 429 rate limit", "retry_after": 7200.0}])
    out = await model_registry.probe_model_execution(_relay_row())
    assert out == ProbeOutcome(False, "http_429", True, 7200.0, slots_tried=("1",))
    row = _discovered("anthropic", "claude-fable-5-2")
    await model_registry.apply_activation_probes([row], {}, now=NOW, prober=_prober_fixed(out))
    probe = row["metadata"]["activation_probe"]
    assert probe["transient"] is True
    assert model_registry._parse_timestamp(probe["next_retry_at"]) == NOW + timedelta(hours=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 504])
async def test_cli_5xx_is_transient(monkeypatch, status):
    _patch_relay(monkeypatch, [{"type": "error", "content": f"CLI Relay {status}: boom"}])
    out = await model_registry.probe_model_execution(_relay_row())
    assert out == ProbeOutcome(False, f"http_{status}", True, slots_tried=("1",))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404])
async def test_cli_auth_and_missing_are_permanent(monkeypatch, status):
    _patch_relay(monkeypatch, [{"type": "error", "content": f"API Error: {status} secret-token-xyz"}])
    out = await model_registry.probe_model_execution(_relay_row())
    assert out.transient is False and out.error == f"http_{status}" and "secret" not in out.error


@pytest.mark.asyncio
async def test_non_relay_anthropic_row_still_uses_direct_oauth_probe(monkeypatch):
    direct = AsyncMock(return_value=ProbeOutcome(True))
    monkeypatch.setattr(model_registry, "_probe_anthropic_oauth", direct)
    out = await model_registry.probe_model_execution({"provider": "anthropic", "model_id": "claude-x", "metadata": {}})
    assert out.ok and direct.await_count == 1


def test_map_cli_event_result_adds_result_text_and_model_usage_only():
    from app.services import model_selector

    event = {"type": "result", "is_error": False, "result": "OK", "usage": {"input_tokens": 3, "output_tokens": 1},
             "total_cost_usd": 0.01, "modelUsage": {"claude-fable-5-2[1m]": {}, "claude-haiku-4-5": {}}}
    done = model_selector._map_cli_event(event)[0]
    assert done["type"] == "done"
    assert done["result_text"] == "OK"
    assert done["model_usage_models"] == ["claude-fable-5-2", "claude-haiku-4-5"]
    for key in ("model", "actual_model", "model_verified", "model_mismatch", "used_models", "cost",
                "input_tokens", "output_tokens"):
        assert key in done
    empty = model_selector._map_cli_event({"type": "result", "result": "OK"})[0]
    assert empty["model_usage_models"] == []


def test_cli_probe_timeout_is_shorter_than_outer_wait_for():
    outer = model_registry._ACTIVATION_PROBE_TIMEOUT_SECONDS * 2 + 5
    assert model_registry._ACTIVATION_CLI_PROBE_TIMEOUT_SECONDS < outer


async def _run_cli_429(monkeypatch, windows, text="API Error: 429 rate limit"):
    """rate_limit_event + result.is_error 를 흘려 _stream_cli_relay_once 의 마지막 error 이벤트를 돌려준다."""
    import httpx

    from app.services import model_selector

    lines = [
        json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "unifiedWindows": windows}}),
        json.dumps({"type": "result", "is_error": True, "result": text}),
    ]

    class Resp:
        status_code = 200

        async def aiter_lines(self):
            for line in lines:
                yield line

    class Stream:
        async def __aenter__(self):
            return Resp()

        async def __aexit__(self, *a):
            return False

    class Health:
        status_code = 200

        def json(self):
            from scripts.claude_model_contract import CONTRACT_VERSION
            return {"claude_model_contract": {"version": CONTRACT_VERSION}, "slot_auth": {}}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return Health()

        def stream(self, *a, **k):
            return Stream()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    events = [e async for e in model_selector._stream_cli_relay_once(
        "claude-fable-5-2", "", [{"role": "user", "content": "ping"}], oauth_slot="1")]
    return events[-1]


@pytest.mark.asyncio
async def test_stream_cli_relay_once_error_carries_retry_after_from_reset(monkeypatch):
    """result.is_error 429 + 소진된 창의 resetsAt 이 미래 → error 이벤트에 retry_after(초) 가산."""
    import time as _t
    err = await _run_cli_429(monkeypatch, {"five_hour": {"utilization": 1.0, "resetsAt": _t.time() + 600}})
    assert err["type"] == "error" and 590 <= err["retry_after"] <= 600


@pytest.mark.asyncio
async def test_cli_429_simultaneously_exhausted_windows_keep_longest_wait(monkeypatch):
    import time as _t
    now = _t.time()
    err = await _run_cli_429(monkeypatch, {
        "five_hour": {"utilization": 1.0, "resetsAt": now + 600},
        "seven_day": {"utilization": 1.0, "resetsAt": now + 7200},
        "other": {"utilization": 0.2, "resetsAt": now + 9000},  # 소진 아님 → 무시
    })
    assert 7190 <= err["retry_after"] <= 7200


@pytest.mark.asyncio
async def test_cli_429_bad_window_value_does_not_erase_text_retry_after(monkeypatch):
    import time as _t
    err = await _run_cli_429(
        monkeypatch,
        {"five_hour": {"utilization": "unknown", "resetsAt": "garbage"},
         "seven_day": {"utilization": 1.0, "resetsAt": _t.time() + 100}},
        text="API Error: 429 retry-after: 7200",
    )
    assert err["retry_after"] == 7200.0


@pytest.mark.asyncio
async def test_cli_429_without_wait_info_has_no_retry_after_field(monkeypatch):
    err = await _run_cli_429(monkeypatch, {"five_hour": {"utilization": "x", "resetsAt": None}})
    assert err["type"] == "error" and "retry_after" not in err


@pytest.mark.asyncio
async def test_cli_relay_success_actually_activates_row_end_to_end(monkeypatch):
    """프로브 성공 → apply_activation_probes 가 행을 실제로 활성화(is_active·verified)한다."""
    _patch_relay(monkeypatch, [_done()])
    row = _discovered("anthropic", "claude-fable-5-2")
    row["metadata"]["execution_backend"] = "claude_cli_relay"
    assert row["is_active"] is False
    summary = await model_registry.apply_activation_probes([row], {}, now=NOW)
    assert summary["activated"] == ["anthropic:claude-fable-5-2"]
    assert row["is_active"] and row["is_executable"] and row["verification_status"] == "verified"
    assert row["metadata"]["activation_probe"]["status"] == "ok"


@pytest.mark.asyncio
async def test_probe_slot_selection_respects_quotas_and_reset(monkeypatch):
    from app.services import model_selector, oauth_usage_tracker

    monkeypatch.setattr(model_selector, "_get_claude_slot_records", AsyncMock(return_value={
        "1": {"priority": 1}, "2": {"priority": 2}, "3": {"priority": 3}}))
    monkeypatch.setattr(model_selector, "_LAST_RESORT_SLOTS", {"3"})
    monkeypatch.setattr(model_selector, "_is_slot_available", lambda slot: True)
    monkeypatch.setattr(model_selector, "_is_db_slot_rate_limited", lambda record: False)
    weekly = AsyncMock(return_value={"1": "reset"})
    monkeypatch.setattr(oauth_usage_tracker, "get_exhausted_slots", weekly)
    rows = []
    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=lambda *args: rows)
    class Pool:
        def acquire(self):
            return self
        async def __aenter__(self):
            return conn
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(model_registry, "get_pool", lambda: Pool())
    assert await model_registry._list_probe_slots() == ["2"]
    weekly.return_value = {}
    rows.append({"account_slot": "1", "five_hour_utilization": 100,
                 "five_hour_resets_at": datetime.now(timezone.utc) + timedelta(hours=1)})
    assert await model_registry._list_probe_slots() == ["2"]
    rows[0]["five_hour_resets_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await model_registry._list_probe_slots() == ["1", "2"]


@pytest.mark.asyncio
async def test_probe_slot_retries_and_preserves_rate_limit(monkeypatch):
    monkeypatch.setattr(model_registry, "_list_probe_slots", AsyncMock(return_value=["1", "2", "3"]))
    call = AsyncMock(side_effect=[ProbeOutcome(False, "http_429", True, 123),
                                  ProbeOutcome(False, "http_404", False, error_detail_class="model_unsupported")])
    monkeypatch.setattr(model_registry, "_probe_claude_cli_relay_slot", call)
    outcome = await model_registry._probe_claude_cli_relay("model")
    assert outcome == ProbeOutcome(False, "http_404", True, 123, "model_unsupported", ("1", "2"))
    assert call.await_count == 2
    row = _discovered("anthropic", "claude-fable-5-2")
    await model_registry.apply_activation_probes([row], {}, now=NOW, prober=_prober_fixed(outcome))
    record = row["metadata"]["activation_probe"]
    assert record["slot"] == "2" and record["slots_tried"] == ["1", "2"]
    call.reset_mock(side_effect=True)
    call.return_value = ProbeOutcome(False, "http_404")
    await model_registry._probe_claude_cli_relay("model")
    assert call.await_count == 1
    model_registry._list_probe_slots.return_value = []
    call.reset_mock()
    assert await model_registry._probe_claude_cli_relay("model") == ProbeOutcome(False, "no_available_slot", True)
    call.assert_not_awaited()


def test_fable_52_metadata_alias_and_wall_timeout():
    from app.services.intent_router import get_model_for_override
    model = "claude-fable-5-2"
    assert all(model in group for group in (model_registry._THINKING_MODELS, model_registry._VISION_MODELS,
                                             model_registry._CODING_MODELS))
    assert model_registry._display_name_for(model) == "Claude Fable 5.2"
    assert model_registry._canonical_model_id("claude-fable-5.2") == model
    assert get_model_for_override("claude-fable-5.2") == model
    assert get_model_for_override(model) == model
    assert get_model_for_override("claude-fable-latest") == "claude-fable-5-1"
    assert model not in model_registry._PROVIDER_MODELS.get("anthropic", ())
    assert model_registry._probe_wall_timeout(_relay_row()) == 65


@pytest.mark.asyncio
async def test_probe_uses_selected_slot_and_retries_429(monkeypatch):
    from app.services import model_selector
    monkeypatch.setattr(model_registry, "_list_probe_slots", AsyncMock(return_value=["2", "1", "3"]))
    seen = []
    async def relay(model, system_prompt, messages, **kwargs):
        slot = kwargs["oauth_slot"]
        seen.append(slot)
        assert kwargs["activation_probe"] is True
        if slot == "2":
            yield {"type": "error", "content": "429 rate limit", "retry_after": 30}
        else:
            yield _done()
    monkeypatch.setattr(model_selector, "_stream_cli_relay_once", relay)
    result = await model_registry._probe_claude_cli_relay("claude-fable-5-2")
    assert result.ok and result.slots_tried == ("2", "1") and seen == ["2", "1"]
