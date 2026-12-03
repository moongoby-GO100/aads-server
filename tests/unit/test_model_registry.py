from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.services import model_registry


def test_build_registry_snapshots_normalizes_provider_and_activates_models():
    now = datetime.now(timezone.utc)
    model_rows, provider_rows = model_registry.build_registry_snapshots(
        [
            {
                "id": 1,
                "provider": "alibaba",
                "key_name": "ALIBABA_API_KEY",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    qwen_summary = next(row for row in provider_rows if row["provider"] == "qwen")
    assert qwen_summary["status"] == "active"
    assert qwen_summary["active_key_count"] == 1
    assert qwen_summary["available_key_count"] == 1
    assert qwen_summary["active_model_count"] > 0

    active_qwen_models = [row for row in model_rows if row["provider"] == "qwen" and row["is_active"]]
    assert active_qwen_models
    assert all(row["linked_key_name"] == "ALIBABA_API_KEY" for row in active_qwen_models)


def test_build_registry_snapshots_registers_openai_astra_template():
    now = datetime.now(timezone.utc)
    model_rows, _ = model_registry.build_registry_snapshots(
        [
            {
                "id": 2,
                "provider": "openai",
                "key_name": "OPENAI_API_KEY",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    astra_row = next(row for row in model_rows if row["provider"] == "openai" and row["model_id"] == "gpt-6-astra")
    assert astra_row["display_name"] == "GPT-6 Astra"
    assert astra_row["input_cost"] == model_registry._decimal(10.0)
    assert astra_row["output_cost"] == model_registry._decimal(50.0)
    assert astra_row["supports_tools"] is True
    assert astra_row["supports_thinking"] is True
    assert astra_row["supports_vision"] is True
    assert astra_row["supports_coding"] is True
    assert astra_row["metadata"]["execution_backend"] == "openai_compatible_direct"
    assert astra_row["capabilities"]["responses_api_required_for_tools"] is True
    assert astra_row["capabilities"]["reasoning_effort"] == ["low", "medium", "high", "xhigh", "max"]


def test_build_registry_snapshots_registers_codex_astra_template():
    now = datetime.now(timezone.utc)
    model_rows, _ = model_registry.build_registry_snapshots(
        [
            {
                "id": 3,
                "provider": "codex",
                "key_name": "CODEX_CHATGPT_OAUTH",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    astra_row = next(row for row in model_rows if row["provider"] == "codex" and row["model_id"] == "gpt-6-astra")
    assert astra_row["display_name"] == "GPT-6 Astra (Codex CLI)"
    assert astra_row["metadata"]["execution_backend"] == "codex_cli"
    assert astra_row["execution_model_id"] == "gpt-6-astra"
    assert astra_row["supports_tools"] is True
    assert astra_row["supports_thinking"] is True
    assert astra_row["supports_vision"] is True
    assert astra_row["supports_coding"] is True
    assert astra_row["capabilities"]["codex_cli"] is True
    assert astra_row["capabilities"]["chatgpt_credits"] is True


def test_registry_sync_template_keeps_codex_sol_registered():
    now = datetime.now(timezone.utc)
    rows, _ = model_registry.build_registry_snapshots([
        {
            "id": 4, "provider": "codex", "key_name": "CODEX_CHATGPT_OAUTH",
            "priority": 1, "is_active": True, "rate_limited_until": None,
            "last_used_at": now, "last_verified_at": now,
        }
    ])
    sol = next(row for row in rows if row["provider"] == "codex" and row["model_id"] == "gpt-6-sol")
    assert sol["display_name"] == "GPT-6 Sol (Codex CLI)"
    assert sol["execution_model_id"] == "gpt-6-sol"
    assert sol["metadata"]["execution_backend"] == "codex_cli"
    assert sol["is_active"] is True
    assert sol["is_executable"] is True


def test_codex_template_does_not_register_gpt_61_sol():
    # codex(ChatGPT 계정)는 gpt-6.1-sol 미지원 — `codex exec -m gpt-6.1-sol` 이
    # HTTP 400 invalid_request_error "not supported when using Codex with a ChatGPT account"
    # 를 반환한다(2026-09-30 실측). 지원이 열리면 이 테스트를 먼저 고쳐라.
    assert "gpt-6.1-sol" not in model_registry._PROVIDER_MODELS["codex"]
    now = datetime.now(timezone.utc)
    rows, _ = model_registry.build_registry_snapshots([
        {
            "id": 4, "provider": "codex", "key_name": "CODEX_CHATGPT_OAUTH",
            "priority": 1, "is_active": True, "rate_limited_until": None,
            "last_used_at": now, "last_verified_at": now,
        }
    ])
    assert not [r for r in rows if r["provider"] == "codex" and r["model_id"] == "gpt-6.1-sol"]


def test_gpt_61_sol_pricing_display_name_and_capabilities():
    assert model_registry._pricing_for("gpt-6.1-sol") == {
        "input_cost": "2.0", "output_cost": "10.0", "unit": "usd_per_1m_tokens",
    }
    assert model_registry._display_name_for("gpt-6.1-sol") == "GPT-6.1 Sol"
    assert "gpt-6.1-sol" in model_registry._THINKING_MODELS
    assert "gpt-6.1-sol" in model_registry._VISION_MODELS
    assert "gpt-6.1-sol" in model_registry._CODING_MODELS


def test_provider_models_literal_has_no_duplicate_keys():
    import ast

    tree = ast.parse(Path(model_registry.__file__).read_text(encoding="utf-8"))
    dict_node = next(
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and getattr(node.target, "id", "") == "_PROVIDER_MODELS"
    )
    keys = [k.value for k in dict_node.keys if isinstance(k, ast.Constant)]
    assert len(keys) == len(set(keys)), f"duplicate provider keys: {keys}"
    assert keys.count("codex") == 1


def test_codex_astra_migration_adds_runner_model_config_cycle():
    sql = Path("migrations/155_runner_model_config_gpt6_astra.sql").read_text()

    assert "runner_model_config" in sql
    assert "'codex:gpt-6-astra'" in sql
    assert "size = 'XL'" in sql
    assert "'claude-fable-5-1', 'codex:gpt-6-astra'" in sql


def test_build_registry_snapshots_registers_current_deepseek_models():
    now = datetime.now(timezone.utc)
    model_rows, provider_rows = model_registry.build_registry_snapshots(
        [
            {
                "id": 10,
                "provider": "deepseek",
                "key_name": "DEEPSEEK_API_KEY",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    deepseek_models = {row["model_id"]: row for row in model_rows if row["provider"] == "deepseek"}
    assert set(deepseek_models) == {"deepseek-flash", "deepseek-v4-pro"}
    assert deepseek_models["deepseek-v4-pro"]["supports_thinking"] is True
    assert deepseek_models["deepseek-flash"]["metadata"]["execution_model_id"] == "deepseek-flash"
    assert deepseek_models["deepseek-flash"]["execution_model_id"] == "deepseek-flash"
    assert deepseek_models["deepseek-v4-pro"]["metadata"]["execution_model_id"] == "deepseek-v4-pro"
    assert deepseek_models["deepseek-v4-pro"]["execution_model_id"] == "deepseek-v4-pro"

    deepseek_summary = next(row for row in provider_rows if row["provider"] == "deepseek")
    assert deepseek_summary["runtime_executable"] is True
    assert deepseek_summary["active_model_count"] == 2
    assert deepseek_summary["active_model_source"] == "template"


def test_catalog_registers_latest_models_and_subscription_metadata():
    now = datetime.now(timezone.utc)
    key_rows = [
        {
            "id": index,
            "provider": provider,
            "key_name": f"{provider.upper()}_API_KEY",
            "priority": 1,
            "is_active": True,
            "rate_limited_until": None,
            "last_used_at": now,
            "last_verified_at": now,
        }
        for index, provider in enumerate(("openai", "codex", "gemini", "groq", "qwen", "kimi", "minimax", "mistral"), 1)
    ]
    model_rows, _ = model_registry.build_registry_snapshots(key_rows)
    catalog = {(row["provider"], row["model_id"]): row for row in model_rows}

    expected = {
        ("openai", "gpt-6-sol"),
        ("openai", "gpt-6-luna"),
        ("codex", "gpt-6-sol"),
        ("gemini", "gemini-3.8-flash"),
        ("groq", "groq-qwen3.8-27b"),
        ("qwen", "qwen3.8-max"),
        ("kimi", "kimi-k3"),
        ("minimax", "minimax-m3"),
        ("mistral", "mistral-small-latest"),
    }
    assert expected <= set(catalog)
    assert catalog[("codex", "gpt-6-sol")]["metadata"]["billing_mode"] == "chatgpt_subscription_oauth"
    assert catalog[("groq", "groq-qwen3.8-27b")]["execution_model_id"] == "qwen/qwen3.8-27b"
    assert catalog[("kimi", "kimi-k3")]["metadata"]["api_billing_separate"] is True


def test_merge_filters_static_and_provider_shutdown_models():
    active = {
        "provider": "openai",
        "model_id": "gpt-6-sol",
        "family": "gpt",
        "metadata": {"raw": {"shutdown_date": None}},
    }
    static_retired = {
        "provider": "gemini",
        "model_id": "gemini-2.0-flash",
        "family": "gemini",
        "metadata": {},
    }
    dated_retired = {
        "provider": "openai",
        "model_id": "past-model",
        "family": "gpt",
        "metadata": {"raw": {"shutdown_date": "2020-01-01"}},
    }

    merged = model_registry._merge_model_rows([active, static_retired], [dated_retired])

    assert [(row["provider"], row["model_id"]) for row in merged] == [("openai", "gpt-6-sol")]


def test_build_registry_snapshots_marks_anthropic_oauth_as_runtime_only_discovery():
    now = datetime.now(timezone.utc)
    model_rows, provider_rows = model_registry.build_registry_snapshots(
        [
            {
                "id": 20,
                "provider": "anthropic",
                "key_name": "ANTHROPIC_AUTH_TOKEN",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    anthropic_summary = next(row for row in provider_rows if row["provider"] == "anthropic")
    assert anthropic_summary["runtime_executable"] is True
    assert anthropic_summary["auto_discovery_supported"] is True
    assert anthropic_summary["discovery_mode"] != "template_runtime_only"

    claude_row = next(row for row in model_rows if row["provider"] == "anthropic" and row["model_id"] == "claude-sonnet")
    assert claude_row["metadata"]["model_source"] == "template"
    assert claude_row["metadata"]["runtime_executable"] is True
    assert claude_row["metadata"]["auto_discovery_supported"] is True
    assert claude_row["metadata"]["accepted_aliases"] == [
        "claude-sonnet-4-6",
    ]
    assert claude_row["execution_model_id"] == "claude-sonnet-5-5"

    sonnet_55 = next(row for row in model_rows if row["provider"] == "anthropic" and row["model_id"] == "claude-sonnet-5-5")
    assert sonnet_55["execution_model_id"] == "claude-sonnet-5-5"
    assert sonnet_55["supports_thinking"] and sonnet_55["supports_vision"]
    assert float(sonnet_55["input_cost"]) == 2.0
    assert float(sonnet_55["output_cost"]) == 10.0

    fable_row = next(row for row in model_rows if row["provider"] == "anthropic" and row["model_id"] == "claude-fable-5-1")
    assert fable_row["execution_backend"] == "claude_cli_relay"
    assert fable_row["execution_model_id"] == "claude-fable-5-1"
    assert fable_row["metadata"]["accepted_aliases"] == [
        "claude-fable-5.1",
        "claude-fable-latest",
    ]
    assert fable_row["supports_thinking"] is True
    assert fable_row["supports_tools"] is True

    fable_alias_rows = [
        row
        for row in model_rows
        if row["provider"] == "anthropic"
        and row["model_id"] in {"claude-fable-5.1", "claude-fable-latest"}
    ]
    assert {row["model_id"] for row in fable_alias_rows} == {"claude-fable-5.1", "claude-fable-latest"}
    assert all(row["metadata"]["alias_of"] == "claude-fable-5-1" for row in fable_alias_rows)
    assert all(row["execution_model_id"] == "claude-fable-5-1" for row in fable_alias_rows)
    assert all(row["is_active"] is False for row in fable_alias_rows)
    assert all(row["is_selectable"] is False for row in fable_alias_rows)
    assert all(row["is_executable"] is False for row in fable_alias_rows)


def test_build_registry_snapshots_registers_opus_5_5_as_claude_cli_model():
    now = datetime.now(timezone.utc)
    model_rows, _ = model_registry.build_registry_snapshots(
        [
            {
                "id": 21,
                "provider": "anthropic",
                "key_name": "ANTHROPIC_AUTH_TOKEN",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    opus_row = next(
        row
        for row in model_rows
        if row["provider"] == "anthropic" and row["model_id"] == "claude-opus-5-5"
    )
    assert opus_row["display_name"] == "Claude Opus 5.5 (Claude CLI)"
    assert opus_row["execution_backend"] == "claude_cli_relay"
    assert opus_row["execution_model_id"] == "claude-opus-5-5"
    assert opus_row["input_cost"] == model_registry._decimal(4.0)
    assert opus_row["output_cost"] == model_registry._decimal(20.0)
    assert opus_row["supports_tools"] is True
    assert opus_row["supports_thinking"] is True
    assert opus_row["supports_vision"] is True
    assert opus_row["supports_coding"] is True


def test_build_registry_snapshots_marks_unknown_provider_for_review():
    _, provider_rows = model_registry.build_registry_snapshots(
        [
            {
                "id": 7,
                "provider": "custom-llm",
                "key_name": "CUSTOM_API_KEY",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": datetime.now(timezone.utc) + timedelta(minutes=5),
                "last_used_at": None,
                "last_verified_at": None,
            }
        ]
    )

    custom_summary = next(row for row in provider_rows if row["provider"] == "custom-llm")
    assert custom_summary["requires_admin_review"] is True
    assert custom_summary["template_available"] is False
    assert custom_summary["status"] == "review_required"


@pytest.mark.asyncio
async def test_filter_executable_models_respects_registry(monkeypatch):
    async def _executable_ids():
        return {"gpt-4o"}

    monkeypatch.setattr(model_registry, "get_executable_model_ids", _executable_ids)
    models = await model_registry.filter_executable_models(["gpt-4o", "deepseek-chat"])
    assert models == ["gpt-4o"]


@pytest.mark.asyncio
async def test_filter_executable_models_normalizes_prefixed_ids_and_version_suffixes(monkeypatch):
    async def _executable_ids():
        return {"gpt-5.3-codex", "claude-sonnet", "gemini-2.5-flash"}

    monkeypatch.setattr(model_registry, "get_executable_model_ids", _executable_ids)
    models = await model_registry.filter_executable_models(
        [
            "codex:gpt-5.3-codex",
            "claude:claude-sonnet-4-6",
            "litellm:gemini-2.5-flash",
            "deepseek-chat",
        ]
    )
    assert models == [
        "codex:gpt-5.3-codex",
        "claude:claude-sonnet-4-6",
        "litellm:gemini-2.5-flash",
    ]


@pytest.mark.asyncio
async def test_filter_executable_models_accepts_deepseek_compatibility_alias(monkeypatch):
    async def _executable_ids():
        return {"deepseek-v4-pro"}

    monkeypatch.setattr(model_registry, "get_executable_model_ids", _executable_ids)
    models = await model_registry.filter_executable_models(["deepseek-reasoner", "deepseek-chat"])
    assert models == ["deepseek-reasoner"]


@pytest.mark.asyncio
async def test_filter_executable_models_keeps_original_when_registry_empty(monkeypatch):
    async def _executable_ids():
        return set()

    monkeypatch.setattr(model_registry, "get_executable_model_ids", _executable_ids)
    models = await model_registry.filter_executable_models(["claude-sonnet", "deepseek-chat"])
    assert models == ["claude-sonnet", "deepseek-chat"]


def test_coerce_json_object_accepts_json_string():
    metadata = model_registry._coerce_json_object('{"execution_backend":"openai_compatible_direct","flag":true}')

    assert metadata == {
        "execution_backend": "openai_compatible_direct",
        "flag": True,
    }


@pytest.mark.asyncio
async def test_fetch_anthropic_models_reports_oauth_runtime_only(monkeypatch):
    async def _fake_key_records(_provider, include_rate_limited=False):
        assert _provider == "anthropic"
        assert include_rate_limited is False
        return [
            {
                "key_name": "ANTHROPIC_AUTH_TOKEN",
                "value": "sk-ant-oat01-test",
            }
        ]

    from app.core import llm_key_provider

    async def _oauth_unavailable():
        raise RuntimeError("oauth models api unavailable")

    async def _docs_unavailable():
        raise RuntimeError("docs unavailable")

    monkeypatch.setattr(llm_key_provider, "get_provider_key_records", _fake_key_records)
    monkeypatch.setattr(model_registry, "_list_anthropic_models_via_oauth", _oauth_unavailable)
    monkeypatch.setattr(model_registry, "_read_anthropic_docs_model_ids", _docs_unavailable)

    rows, result = await model_registry._fetch_anthropic_models()

    assert rows == []
    assert result["status"] == "skipped"
    assert result["error"] == "oauth_runtime_only_models_api_unavailable"
    assert result["runtime_executable"] is True
    assert result["auto_discovery_supported"] is False


@pytest.mark.asyncio
async def test_fetch_gemini_models_fetches_when_google_routes_disabled(monkeypatch):
    monkeypatch.delenv("AADS_ALLOW_GOOGLE_COMMERCIAL_ROUTES", raising=False)
    monkeypatch.setattr(model_registry, "_google_commercial_routes_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(model_registry, "_get_first_provider_key", AsyncMock(return_value="test-key"))
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"models": [{"name": "models/gemini-new"}]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            calls.append(url)
            kwargs_seen.append(kwargs)
            return Response()

    kwargs_seen = []
    monkeypatch.setattr(model_registry.httpx, "AsyncClient", Client)
    rows, result = await model_registry._fetch_gemini_models()
    assert calls == ["https://generativelanguage.googleapis.com/v1beta/models"]
    # 키는 쿼리 문자열이 아니라 헤더로만 전달한다 (URL 이 예외/로그에 실리는 유출 방지)
    assert "params" not in kwargs_seen[0]
    assert kwargs_seen[0]["headers"] == {"x-goog-api-key": "test-key"}
    assert rows[0]["model_id"] == "gemini-new"
    assert result["status"] == "ok"


@pytest.mark.parametrize("metadata", [
    {}, {"raw": {"created": 1700000000}}, {"release_date": "2026-10-30"},
    {"release_date": "2026-02-30", "release_date_source": "https://example.com/release", "release_date_verified_at": "2026-10-30T00:00:00Z"},
])
def test_release_unknown_is_null(metadata):
    assert model_registry.release_date_fields(metadata) == {
        "release_date": None, "release_date_source": None, "release_date_verified_at": None}


def test_release_survives_template_discovery_merge():
    metadata = {"release_date": "2026-10-01", "release_date_source": "https://example.com/release",
                "release_date_verified_at": "2026-10-30T00:00:00Z"}
    base = {"provider": "openai", "model_id": "test", "family": "test", "metadata": {}}
    discovered = {**base, "metadata": metadata}
    row, = model_registry._merge_model_rows([base], [discovered])
    assert model_registry.release_date_fields(row["metadata"]) == metadata
    row, = model_registry._merge_model_rows([row], [base])
    assert model_registry.release_date_fields(row["metadata"]) == metadata


@pytest.mark.asyncio
async def test_discovery_reports_observed_skips_without_latest_guarantee(monkeypatch):
    async def skipped(*_provider):
        return [], {"status": "skipped", "error": "google_routes_disabled", "runtime_executable": False}
    for name in ("_fetch_openai_models", "_fetch_anthropic_models", "_fetch_gemini_models",
                 "_fetch_litellm_models", "_fetch_kimi_models", "_fetch_deepseek_models", "_fetch_codex_cli_models",
                 "_fetch_antigravity_models",
                 "_fetch_openai_compatible_models"):
        monkeypatch.setattr(model_registry, name, skipped)
    rows, runs = await model_registry.discover_provider_model_rows([], enabled=True)
    assert rows == []
    assert all(run["status"] == "skipped" and run["observed_at"] for run in runs)
    assert [run["provider"] for run in runs] == list(model_registry._DISCOVERY_PROVIDERS)
    assert all("latest_catalog_guaranteed" not in run for run in runs)
    google = next(run for run in runs if run["provider"] == "gemini")
    assert google["error"] == "google_routes_disabled"
    assert google["runtime_executable"] is False


@pytest.mark.asyncio
async def test_disabled_discovery_has_observation_time():
    rows, runs = await model_registry.discover_provider_model_rows([], enabled=False)
    assert rows == []
    assert runs[0]["status"] == "skipped"
    assert runs[0]["observed_at"]
    assert "latest_catalog_guaranteed" not in runs[0]


def test_discovery_populates_reviewed_release_and_unknown_stays_null():
    row = model_registry._discovered_model_row(provider="openai", model_id="gpt-4.1",
        display_name="GPT 4.1", key_state={}, raw={"created": 1}, source="test")
    assert model_registry.release_date_fields(row["metadata"])["release_date"] == "2025-04-14"
    assert model_registry._reviewed_release_fields("openai", "gpt-4.1-2099-01-01") == {}
    assert model_registry._reviewed_release_fields("antigravity", "gpt-4.1") == {}


@pytest.mark.asyncio
async def test_release_upsert_postgres_preserves_only_release_tuple():
    """Exercise the actual sync UPDATE expression against isolated TEMP data."""
    import ast
    import inspect
    import json
    import os
    dsn = os.getenv("AADS_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("AADS_TEST_POSTGRES_DSN unavailable; PostgreSQL merge not verified")
    import asyncpg
    tree = ast.parse(inspect.getsource(model_registry.sync_model_registry))
    sql = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
               and isinstance(n.value, str) and "INSERT INTO llm_models" in n.value)
    expression = sql.split("metadata = ", 1)[1].split(",\n                            execution_model_id", 1)[0]
    conn = await asyncpg.connect(dsn, timeout=5, command_timeout=5)
    try:
        await conn.execute("CREATE TEMP TABLE registry_release_merge_test (model_id text PRIMARY KEY, metadata jsonb)")
        release = {"release_date": "2025-01-01", "release_date_source": "https://example.com/release",
                   "release_date_verified_at": "2026-10-30T00:00:00Z"}
        await conn.execute("INSERT INTO registry_release_merge_test VALUES ('test', $1::jsonb)",
                           json.dumps({**release, "raw": {"stale": True}, "discovery_requirement": "old"}))
        upsert = ("INSERT INTO registry_release_merge_test AS llm_models VALUES ('test', $1::jsonb) "
                  "ON CONFLICT (model_id) DO UPDATE SET metadata = " + expression)
        for incoming in ({"raw": {"fresh": True}}, {"raw": {"fresh": True}, **model_registry._reviewed_release_fields("openai", "gpt-4.1")}):
            await conn.execute(upsert, json.dumps(incoming))
            saved = json.loads(await conn.fetchval("SELECT metadata::text FROM registry_release_merge_test"))
            assert model_registry.release_date_fields(saved) == release
            assert saved["raw"] == {"fresh": True}
            assert "discovery_requirement" not in saved
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_discovery_observes_failures_without_changing_provider_set(monkeypatch):
    async def failed(*_provider):
        raise RuntimeError("test catalog unavailable")
    for name in ("_fetch_openai_models", "_fetch_anthropic_models", "_fetch_gemini_models",
                 "_fetch_litellm_models", "_fetch_kimi_models", "_fetch_deepseek_models", "_fetch_codex_cli_models",
                 "_fetch_antigravity_models",
                 "_fetch_openai_compatible_models"):
        monkeypatch.setattr(model_registry, name, failed)
    rows, runs = await model_registry.discover_provider_model_rows([], enabled=True)
    assert rows == []
    assert [run["provider"] for run in runs] == list(model_registry._DISCOVERY_PROVIDERS)
    assert all(run["status"] == ("skipped" if run["provider"] in model_registry.DEFAULT_HIDDEN_PROVIDERS else "failed")
               and run["observed_at"] for run in runs)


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
                "is_selectable": args[21],
            }
        return "OK"


def _discovered(provider, model_id):
    key_state = model_registry._build_key_state([{
        "id": 1, "provider": provider, "key_name": f"{provider.upper()}_KEY", "priority": 1,
        "is_active": True, "rate_limited_until": None,
        "last_used_at": None, "last_verified_at": None,
    }])
    return model_registry._discovered_model_row(
        provider=provider, model_id=model_id, display_name=model_id,
        key_state=key_state, raw={}, source=f"{provider}_api",
    )


@pytest.mark.asyncio
async def test_nontransient_retry_backoff_and_activation_survives_sync(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from copy import deepcopy

    now = datetime.now(timezone.utc)
    key = ('anthropic', 'claude-mythos-5')
    row = _discovered(*key)
    prior_probe = {'status': 'failed', 'error': 'cli_error', 'transient': False,
                   'attempts': 0, 'at': (now - timedelta(days=16)).isoformat(),
                   'next_retry_at': (now - timedelta(days=15)).isoformat()}
    prior = {key: {'is_active': False, 'activation_source': 'review_required', 'activation_probe': prior_probe}}
    fail = AsyncMock(return_value=model_registry.ProbeOutcome(False, 'cli_error'))
    for attempt, hours in ((1, 24), (2, 48), (3, 96), (4, 168), (5, 168)):
        candidate = deepcopy(row)
        await model_registry.apply_activation_probes([candidate], prior, now=now, prober=fail)
        record = candidate['metadata']['activation_probe']
        assert record['attempts'] == attempt
        assert record['at'] == now.isoformat()
        assert model_registry._probe_retry_due_at(record) == now + timedelta(hours=hours)
        assert record['error_detail_class'] == 'unknown'
        prior[key]['activation_probe'] = record
        now += timedelta(hours=hours)
    assert fail.await_count == 5

    manual = deepcopy(prior)
    manual[key]['activation_source'] = 'manual'
    skipped = AsyncMock()
    await model_registry.apply_activation_probes([deepcopy(row)], manual, now=now, prober=skipped)
    skipped.assert_not_awaited()

    class Conn(_SyncConn):
        def __init__(self):
            super().__init__()
            self.sql = []
        async def execute(self, query, *args):
            self.sql.append(query)
            return await super().execute(query, *args)
        async def fetch(self, query, *args):
            self.sql.append(query)
            if "WHERE provider = 'anthropic' AND is_executable = TRUE" in query:
                return []
            return await super().fetch(query, *args)
    conn = Conn()
    conn.models[key] = dict(prior[key], is_executable=False, verification_status='review_required',
                            discovery_source='anthropic_api', metadata={'activation_probe': prior[key]['activation_probe']})
    class Pool:
        def acquire(self):
            class Acquire:
                async def __aenter__(self): return conn
                async def __aexit__(self, *args): return False
            return Acquire()
    monkeypatch.setattr(model_registry, 'get_pool', lambda: Pool())
    monkeypatch.setattr(model_registry, '_fetch_key_rows', AsyncMock(return_value=[]))
    monkeypatch.setattr(model_registry, 'build_registry_snapshots', lambda _: ([], []))
    monkeypatch.setattr(model_registry, 'discover_provider_model_rows', AsyncMock(side_effect=lambda _: ( [deepcopy(row)], [])))
    monkeypatch.setattr(model_registry, '_google_commercial_routes_enabled', AsyncMock(return_value=False))
    monkeypatch.setattr(model_registry, 'refresh_model_freshness_cache', AsyncMock())
    monkeypatch.setattr(model_registry.cli_model_autoreg, 'autoregister_after_sync', AsyncMock(return_value={}))
    success = AsyncMock(return_value=model_registry.ProbeOutcome(True))
    monkeypatch.setattr(model_registry, 'probe_model_execution', success)
    monkeypatch.setenv('LLM_MODEL_AUTO_ACTIVATE', '1')
    # The backoff loop advanced the clock; make the saved deadline due for real sync.
    conn.models[key]['metadata']['activation_probe']['next_retry_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    for _ in range(2):
        result = await model_registry._sync_model_registry_locked()
        assert result['ok']
        saved = conn.models[key]
        assert saved['is_active'] and saved['is_executable']
        assert saved['verification_status'] == 'verified'
    success.assert_awaited_once()
    assert not any('model_routing_preferences' in q and any(w in q.upper() for w in ('INSERT', 'UPDATE', 'DELETE')) for q in conn.sql)


@pytest.mark.parametrize('message,expected', [
    ('unsupported model', 'model_unsupported'),
    ('permission denied', 'permission'),
    ('does not support this model; version 2.4.0 or newer', 'cli_version'),
    ('unrecognized failure', 'unknown'),
])
def test_cli_probe_error_detail_class(message, expected):
    outcome = model_registry._classify_cli_probe_error(message)
    assert outcome.error_detail_class == expected
    assert message not in outcome.error


@pytest.mark.asyncio
async def test_due_retry_precedes_new_candidates():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    retry = _discovered('anthropic', 'claude-mythos-5')
    fresh = _discovered('anthropic', 'claude-aaa-new')
    prior = {('anthropic', retry['model_id']): {'activation_probe': {
        'status': 'failed', 'transient': False, 'next_retry_at': (now - timedelta(seconds=1)).isoformat()}}}
    probe = AsyncMock(return_value=model_registry.ProbeOutcome(True))
    await model_registry.apply_activation_probes([fresh, retry], prior, now=now, prober=probe, max_per_provider=1)
    assert probe.call_args.args[0]['model_id'] == retry['model_id']


@pytest.mark.asyncio
async def test_nontransient_due_retry_is_detected(monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    class Connection:
        async def fetch(self, sql):
            assert "->>'transient' = 'true'" not in sql
            assert "activation_source IS DISTINCT FROM 'manual'" in sql
            return [{'activation_probe': {'status': 'failed', 'transient': False,
                     'next_retry_at': (now - timedelta(seconds=1)).isoformat()}}]
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    class Pool:
        def acquire(self): return Connection()
    monkeypatch.setattr(model_registry, 'get_pool', lambda: Pool())
    assert await model_registry.has_due_activation_retry(now=now)


async def _run_gemini_sync(monkeypatch, *, policy_enabled, prior_active):
    """정책 on/off 로 실제 sync(apply_activation_probes + UPSERT 변환 경로)를 돌린다."""
    from copy import deepcopy
    key = ('gemini', 'gemini-new-pro')
    row = _discovered(*key)
    conn = _SyncConn()
    if prior_active:
        conn.models[key] = {
            'is_active': True, 'is_selectable': True, 'is_executable': True, 'activation_source': 'db',
            'verification_status': 'verified', 'discovery_source': 'gemini_api', 'metadata': {},
        }

    class Pool:
        def acquire(self):
            class Acquire:
                async def __aenter__(self): return conn
                async def __aexit__(self, *args): return False
            return Acquire()
    monkeypatch.setattr(model_registry, 'get_pool', lambda: Pool())
    monkeypatch.setattr(model_registry, '_fetch_key_rows', AsyncMock(return_value=[]))
    monkeypatch.setattr(model_registry, 'build_registry_snapshots', lambda _: ([], []))
    monkeypatch.setattr(model_registry, 'discover_provider_model_rows', AsyncMock(side_effect=lambda _: ([deepcopy(row)], [])))
    monkeypatch.setattr(model_registry, '_google_commercial_routes_enabled', AsyncMock(return_value=policy_enabled))
    monkeypatch.setattr(model_registry, 'refresh_model_freshness_cache', AsyncMock())
    monkeypatch.setattr(model_registry.cli_model_autoreg, 'autoregister_after_sync', AsyncMock(return_value={}))
    probe = AsyncMock(return_value=model_registry.ProbeOutcome(True))
    monkeypatch.setattr(model_registry, 'probe_model_execution', probe)
    monkeypatch.setenv('LLM_MODEL_AUTO_ACTIVATE', '1')
    result = await model_registry._sync_model_registry_locked()
    assert result['ok']
    return conn.models[key], probe


@pytest.mark.asyncio
async def test_policy_off_existing_active_gemini_row_becomes_inactive(monkeypatch):
    saved, probe = await _run_gemini_sync(monkeypatch, policy_enabled=False, prior_active=True)
    assert saved['is_active'] is False and saved['is_selectable'] is False and saved['is_executable'] is False
    assert saved['metadata']['activation_review_reason'] == 'google_routes_disabled'
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_off_new_gemini_row_is_inactive(monkeypatch):
    saved, probe = await _run_gemini_sync(monkeypatch, policy_enabled=False, prior_active=False)
    assert saved['is_active'] is False and saved['is_selectable'] is False and saved['is_executable'] is False
    assert saved['metadata']['activation_review_reason'] == 'google_routes_disabled'
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_on_gemini_row_uses_normal_probe_path(monkeypatch):
    saved, probe = await _run_gemini_sync(monkeypatch, policy_enabled=True, prior_active=False)
    probe.assert_awaited_once()
    assert saved['is_active'] and saved['is_executable']
    assert saved['metadata'].get('activation_review_reason') != 'google_routes_disabled'


@pytest.mark.asyncio
async def test_discovery_failure_log_and_error_do_not_leak_api_key(monkeypatch, caplog):
    import logging

    import httpx

    url = "https://generativelanguage.googleapis.com/v1beta/models?key=test-key"
    request = httpx.Request("GET", url)
    response = httpx.Response(403, request=request)

    async def skipped(*_provider):
        return [], {"status": "skipped", "error": "x"}

    async def leaking(*_provider):
        raise httpx.HTTPStatusError(f"Client error '403 Forbidden' for url '{url}'", request=request, response=response)

    for name in ("_fetch_openai_models", "_fetch_anthropic_models", "_fetch_litellm_models",
                 "_fetch_kimi_models", "_fetch_deepseek_models", "_fetch_codex_cli_models",
                 "_fetch_antigravity_models", "_fetch_openai_compatible_models"):
        monkeypatch.setattr(model_registry, name, skipped)
    monkeypatch.setattr(model_registry, "_fetch_gemini_models", leaking)
    with caplog.at_level(logging.DEBUG):
        _rows, runs = await model_registry.discover_provider_model_rows([], enabled=True)
    gemini = next(run for run in runs if run["provider"] == "gemini")
    assert gemini["status"] == "failed"
    assert gemini["error"] == "http_403"
    assert "test-key" not in caplog.text
    assert "test-key" not in json.dumps(runs, default=str)
    assert "http_403" in caplog.text


@pytest.mark.parametrize("provider,model_id", list(model_registry._VERIFIED_RELEASES))
def test_reviewed_releases_pass_validation_and_discovery(provider, model_id):
    fields = model_registry._reviewed_release_fields(provider, model_id)
    assert model_registry.release_date_fields(fields) == fields
    row = model_registry._discovered_model_row(
        provider=provider, model_id=model_id, display_name=model_id,
        key_state={}, raw={"created": 1}, source="test",
    )
    assert model_registry.release_date_fields(row["metadata"]) == fields


@pytest.mark.parametrize("model_id", [
    "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra",
])
def test_codex_release_matches_openai(model_id):
    assert model_registry._reviewed_release_fields("codex", model_id) == (
        model_registry._reviewed_release_fields("openai", model_id)
    )


@pytest.mark.parametrize("base,provider,expected_date", [
    ("claude-opus-5-5", "anthropic", "2026-09-22"),
    ("claude-sonnet-5-5", "anthropic", "2026-09-28"),
    ("gemini-4-argon", None, "2026-09-30"),
    ("gemini-4-carbon", None, "2026-10-28"),
])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_agy_reviewed_effort_release(base, provider, expected_date, effort):
    fields = model_registry._reviewed_release_fields("antigravity", f"{base}-{effort}")
    assert fields["release_date"] == expected_date
    assert fields["release_date_verified_at"] == model_registry._RELEASES_VERIFIED_AT
    if provider:
        assert fields == model_registry._reviewed_release_fields(provider, base)


@pytest.mark.parametrize("provider,model_id", [
    ("anthropic", "claude-fable-5-3"), ("openai", "gpt-6.2-sol-20990101"),
    ("antigravity", "claude-opus-5-5-max"), ("antigravity", "gemini-4-unknown-high"),
    ("other", "gpt-6.2-sol"),
])
def test_unreviewed_release_ids_stay_null(provider, model_id):
    row = model_registry._discovered_model_row(
        provider=provider, model_id=model_id, display_name=model_id,
        key_state={}, raw={"created": 1793404800, "first_seen": "2026-11-01"}, source="test",
    )
    assert model_registry._reviewed_release_fields(provider, model_id) == {}
    assert all(value is None for value in model_registry.release_date_fields(row["metadata"]).values())


@pytest.mark.parametrize("provider,model_id,expected_date", [
    ("openai", "gpt-4.1", "2025-04-14"),
    ("openai", "gpt-4.1-mini", "2025-04-14"),
    ("openai", "gpt-4.1-nano", "2025-04-14"),
    ("anthropic", "claude-sonnet-4-5", "2025-09-29"),
    ("anthropic", "claude-sonnet-4-5-20250929", "2025-09-29"),
])
def test_original_release_verification_unchanged(provider, model_id, expected_date):
    fields = model_registry._reviewed_release_fields(provider, model_id)
    assert fields["release_date"] == expected_date
    assert fields["release_date_verified_at"] == "2026-10-30T11:08:43Z"


@pytest.mark.asyncio
async def test_list_registered_models_includes_tier_in_select():
    mock_conn = AsyncMock()
    mock_row_dict = {
        "provider": "anthropic",
        "model_id": "claude-opus-5-5",
        "display_name": "Claude Opus 5.5",
        "family": "opus",
        "category": "reasoning",
        "supports_tools": True,
        "supports_thinking": True,
        "supports_vision": True,
        "supports_coding": True,
        "input_cost": None,
        "output_cost": None,
        "is_active": True,
        "activation_source": "db",
        "linked_key_name": "ANTHROPIC_AUTH_TOKEN",
        "metadata": {},
        "updated_at": datetime.now(timezone.utc),
        "execution_model_id": None,
        "discovery_source": "template",
        "first_seen_at": None,
        "last_seen_at": None,
        "retired_at": None,
        "verification_status": "verified",
        "last_verified_at": datetime.now(timezone.utc),
        "capabilities": {},
        "pricing": {},
        "is_selectable": True,
        "is_executable": True,
        "tier": "S",
    }
    mock_conn.fetch = AsyncMock(return_value=[mock_row_dict])
    result = await model_registry._fetch_registry_rows(mock_conn)

    call_args = mock_conn.fetch.call_args[0][0]
    assert "tier" in call_args
    assert result
    assert result[0]["tier"] == "S"


def test_build_registry_snapshots_includes_tier_field():
    now = datetime.now(timezone.utc)
    model_rows, _ = model_registry.build_registry_snapshots(
        [
            {
                "id": 1,
                "provider": "anthropic",
                "key_name": "ANTHROPIC_AUTH_TOKEN",
                "priority": 1,
                "is_active": True,
                "rate_limited_until": None,
                "last_used_at": now,
                "last_verified_at": now,
            }
        ]
    )

    for row in model_rows:
        if row["provider"] == "anthropic":
            assert "tier" in row, f"tier key missing in row: {row['model_id']}"
            assert row["tier"] is None, f"tier should be None for {row['model_id']}, got {row['tier']}"

    alias_rows = [row for row in model_rows if row.get("is_selectable") is False]
    if alias_rows:
        for alias_row in alias_rows:
            if alias_row["provider"] == "anthropic":
                assert "tier" in alias_row, f"tier key missing in alias row: {alias_row['model_id']}"
                assert alias_row["tier"] is None


class _HideConn:
    def __init__(self, regclass="chat_model_preferences"):
        self.regclass = regclass
        self.executed: list[tuple[str, tuple]] = []

    async def fetchval(self, sql, *args):
        return self.regclass

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


@pytest.mark.asyncio
async def test_default_hidden_openrouter_inserts_hidden_row():
    conn = _HideConn()
    n = await model_registry._hide_default_provider_models(
        conn, [{"provider": "openrouter", "model_id": "x"}]
    )
    key = model_registry.build_chat_preference_key("x", "openrouter")
    assert n == 1 and len(conn.executed) == 1
    sql, args = conn.executed[0]
    assert "is_hidden" in sql and "TRUE" in sql
    assert args == (key[0], key[1], key[2])
    assert args[0] == "openrouter:x"


@pytest.mark.asyncio
async def test_default_hidden_preserves_existing_rows_via_do_nothing():
    conn = _HideConn()
    await model_registry._hide_default_provider_models(
        conn, [{"provider": "openrouter", "model_id": "x"}]
    )
    assert "ON CONFLICT (preference_key) DO NOTHING" in conn.executed[0][0]


@pytest.mark.asyncio
async def test_default_hidden_skips_other_providers():
    conn = _HideConn()
    n = await model_registry._hide_default_provider_models(
        conn,
        [{"provider": "anthropic", "model_id": "claude-x"}, {"provider": "openai", "model_id": "g"}],
    )
    assert n == 0 and conn.executed == []


def test_chat_preference_key_wrapper_matches_service():
    from app.api import llm_models

    cases = [
        ("claude-x", "anthropic", None),
        ("openrouter:a/b", None, None),
        ("mixture", None, None),
        ("auto", None, None),
        ("m", "OpenAI", "custom:key"),
    ]
    for mid, prov, pk in cases:
        assert llm_models._build_chat_preference_key(mid, prov, pk) == model_registry.build_chat_preference_key(mid, prov, pk)


@pytest.mark.asyncio
async def test_default_hidden_skips_when_table_missing():
    conn = _HideConn(regclass=None)
    n = await model_registry._hide_default_provider_models(
        conn, [{"provider": "openrouter", "model_id": "x"}]
    )
    assert n == 0 and conn.executed == []
