"""모델 이름 기준 최신 표시와 목록 API의 실행 권한 불변 계약."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from app.api import llm_models
from app.services.model_registry import annotate_latest, classify_model_listing


# Existing registry/Claude contract names; no release-date metadata is required.
ANTHROPIC_NAMES = (
    "claude-opus", "claude-opus-46", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5",
    "claude-sonnet", "claude-sonnet-5", "claude-sonnet-5-5",
    "claude-haiku", "claude-haiku-5-5",
    "claude-fable-5", "claude-fable-5-1", "claude-fable-5-2",
)


def model(provider, model_id, **fields):
    return {"provider": provider, "model_id": model_id, "is_active": True,
            "is_selectable": True, "is_executable": True, **fields}


def test_anthropic_thirteen_names_have_four_latest_families():
    rows = annotate_latest(model("anthropic", name) for name in ANTHROPIC_NAMES)
    assert len(rows) == 13
    assert {row["model_id"] for row in rows if row["is_latest"]} == {
        "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2",
    }


@pytest.mark.parametrize("provider,name,family,version", [
    ("anthropic", "claude-opus-5-5", "claude-opus", (5, 5)),
    ("openai", "gpt-6.2-sol", "gpt-sol", (6, 2)),
    ("openai", "gpt-5.4-mini", "gpt-mini", (5, 4)),
    ("gemini", "gemini-3.8-flash", "gemini-flash", (3, 8)),
    ("qwen", "qwen3.8-max", "qwen-max", (3, 8)),
    ("anthropic", "claude-opus-46", "claude-opus", (4, 6)),
])
def test_family_and_numeric_version(provider, name, family, version):
    assert classify_model_listing(provider, name) == {
        "family": family, "version_key": version, "listing_class": "chat",
    }


@pytest.mark.parametrize("provider,name", [
    ("anthropic", "claude-opus"), ("gemini", "gemini-flash"),
    ("qwen", "qwen-max"), ("anthropic", "claude-fable-latest"),
    ("openai", "gpt-6.2-sol-latest"),
])
def test_aliases_are_never_latest(provider, name):
    row = annotate_latest([model(provider, name)])[0]
    assert row["listing_class"] == "alias"
    assert row["is_latest"] is False


@pytest.mark.parametrize("provider,name", [
    ("pc_ollama", "bge-m3"), ("google", "imagen-4.0-generate-001"),
    ("kling", "kling-v3"), ("naver", "naver-search"),
    ("mistral", "codestral-embed"), ("openai", "text-embedding-3-small"),
    ("gemini", "gemini-3.1-flash-image-preview"), ("mistral", "voxtral-small-24b"),
    ("openai", "tts-1-hd"), ("mistral", "mistral-ocr-2512"),
    ("groq", "llama-guard-4-12b"), ("self", "pgvector-cosine"),
    ("self", "internal-llm-5"), ("searxng", "local-2"), ("naver", "local-2"),
    ("kling", "new-3"), ("litellm", "genspark-2"),
    ("openai", "dall-e-3"), ("black-forest-labs", "flux-1.1-pro"),
    ("runway", "gen-4-turbo"), ("pika", "pika-2.2"),
])
def test_non_chat_models_are_never_latest(provider, name):
    row = annotate_latest([model(provider, name)])[0]
    assert row["listing_class"] == "non_chat"
    assert row["is_latest"] is False


def test_healthcare_special_variant_is_not_latest():
    rows = annotate_latest([model("openai", "gpt-6.2-sol-healthcare"),
                            model("openai", "gpt-6.1-sol")])
    assert rows[0]["listing_class"] == "special"
    assert rows[0]["is_latest"] is False
    assert rows[1]["is_latest"] is True


@pytest.mark.parametrize("date", ["2025-04-14", "2504"])
def test_snapshot_requires_undated_name_in_same_provider(date):
    snapshot = model("openai", f"gpt-4.1-{date}")
    assert classify_model_listing("openai", snapshot["model_id"])["listing_class"] == "snapshot"
    rows = annotate_latest([snapshot, model("openai", "gpt-4.1")])
    assert rows[0]["listing_class"] == "snapshot"
    assert rows[0]["is_latest"] is False
    assert rows[1]["is_latest"] is True
    rows = annotate_latest([snapshot, model("codex", "gpt-4.1")])
    assert rows[0]["listing_class"] == "chat"
    assert rows[0]["is_latest"] is True


def test_antigravity_efforts_share_family_and_latest_version():
    names = [f"claude-opus-{version}-{effort}"
             for version in ("5", "5-5") for effort in ("low", "medium", "high", "xhigh")]
    rows = annotate_latest(model("antigravity", name) for name in names)
    assert {r["family"] for r in rows} == {"claude-opus"}
    assert {r["model_id"] for r in rows if r["is_latest"]} == {
        f"claude-opus-5-5-{effort}" for effort in ("low", "medium", "high", "xhigh")
    }


def test_numeric_order_equivalence_and_provider_isolation():
    rows = annotate_latest([
        model("anthropic", "claude-opus-46"), model("anthropic", "claude-opus-4.6"),
        model("anthropic", "claude-opus-5-5"), model("anthropic", "claude-opus-5.5"),
        model("antigravity", "claude-opus-4-6-high"),
    ])
    assert [row["is_latest"] for row in rows] == [False, False, True, True, True]
    assert classify_model_listing("anthropic", "claude-opus-46")["version_key"] == (4, 6)
    rows = annotate_latest([model("gemini", "gemini-3.9-flash"),
                            model("gemini", "gemini-3.10-flash")])
    assert [row["is_latest"] for row in rows] == [False, True]


def test_o3_retired_from_latest_only_when_openai_gpt6_is_present():
    old = [model("openai", name) for name in ("o3", "o3-mini", "o3-pro")]
    assert all(row["is_latest"] for row in annotate_latest(old))
    assert all(row["is_latest"] for row in annotate_latest(old + [model("codex", "gpt-6.2-sol")]))
    rows = annotate_latest(old + [model("openai", "gpt-6.2-sol")])
    assert [row["is_latest"] for row in rows] == [False, False, False, True]


def test_annotation_preserves_order_duplicates_flags_and_source_rows():
    rows = [model("anthropic", "claude-opus-5-5", family="claude", metadata={"x": 1}),
            model("anthropic", "claude-opus-5-5", is_active=False, is_executable=False)]
    original = deepcopy(rows)
    annotated = annotate_latest(rows)
    assert rows == original
    assert len(annotated) == len(rows)
    for before, after in zip(rows, annotated):
        assert after is not before
        assert {k: after[k] for k in before if k != "family"} == {
            k: v for k, v in before.items() if k != "family"
        }
        # 관리자 비활성 행은 최신 후보가 아니다(활성 행만 최신).
        assert after["is_latest"] is bool(before["is_active"])
        assert "version_key" not in after
    assert annotate_latest([]) == []


@pytest.mark.parametrize("view", ["full", "selector"])
@pytest.mark.asyncio
async def test_api_visibility_does_not_change_latest_or_snapshot_class(monkeypatch, view):
    rows = [model("openai", "gpt-4.1-2025-04-14"),
            model("openai", "gpt-4.1", is_active=False),
            model("openai", "gpt-6.1-sol"),
            model("openai", "gpt-6.2-sol", is_active=False)]
    monkeypatch.setattr(llm_models, "list_registered_models", AsyncMock(return_value=rows))
    response = await llm_models.list_llm_models(None, True, view, False)
    assert [row["model_id"] for row in response["models"]] == [rows[0]["model_id"], rows[2]["model_id"]]
    assert [row["listing_class"] for row in response["models"]] == ["snapshot", "chat"]
    # 비활성 gpt-6.2-sol 은 최신 후보가 아니므로 활성 gpt-6.1-sol 이 최신이다.
    assert [row["is_latest"] for row in response["models"]] == [False, True]


@pytest.mark.parametrize("view", ["full", "selector"])
@pytest.mark.parametrize("active_only,include_unavailable", [(False, False), (False, True),
                                                           (True, False), (True, True)])
@pytest.mark.asyncio
async def test_api_all_rows_have_boolean_latest_and_keep_visibility(monkeypatch, view,
                                                                  active_only, include_unavailable):
    blocked = model("anthropic", "claude-fable-5-2", is_active=False,
                    is_selectable=False, is_executable=False, retired_at=None,
                    verification_status="review_required", discovery_source="anthropic_oauth_api",
                    metadata={"activation_candidate": True, "activation_review_reason": "http_429",
                              "activation_probe": {"status": "failed", "error": "http_429"}})
    rows = [*(model("anthropic", name) for name in ANTHROPIC_NAMES if name != blocked["model_id"]),
            blocked, model("openai", "gpt-6.2-sol-healthcare"), model("pc_ollama", "bge-m3"),
            model("gemini", "gemini-flash"), model("auto", "mixture"), model("auto", "auto"),
            model("openrouter", "hidden-9"), model("openai", "gpt-5.4", is_active=False)]
    original = deepcopy(rows)
    fetch = AsyncMock(return_value=rows)
    monkeypatch.setattr(llm_models, "list_registered_models", fetch)
    response = await llm_models.list_llm_models("anthropic", active_only, view, include_unavailable)
    expected = [row for row in rows if row["provider"] != "openrouter"
                and (not active_only or row["is_active"] or (row is blocked and include_unavailable))]
    assert response["total"] == len(expected)
    assert [row["model_id"] for row in response["models"]] == [row["model_id"] for row in expected]
    fetch.assert_awaited_once_with(provider="anthropic", active_only=False)
    for before, after in zip(expected, response["models"]):
        assert type(after["is_latest"]) is bool
        assert isinstance(after["family"], str)
        assert after["listing_class"] in {"chat", "non_chat", "snapshot", "alias", "special"}
        for field in ("is_active", "is_selectable", "is_executable"):
            assert after[field] is before[field]
        if before is blocked:
            assert after["status"] == "detected_unavailable"
            assert after["listing_class"] == "chat"
            assert after["is_latest"] is True
        if view == "full":
            assert {key: after[key] for key in before if key != "family"} == {
                key: value for key, value in before.items() if key != "family"
            }
    assert rows == original


@pytest.mark.parametrize("name,family,version", [
    ("gemma-3-27b-it", "gemma-27b-it", (3,)),
    ("gemma-3-12b-it", "gemma-12b-it", (3,)),
    ("llama-3.3-70b-versatile", "llama-70b-versatile", (3, 3)),
    ("qwen3-0.6b", "qwen-0.6b", (3,)),
])
def test_parameter_size_is_not_a_version(name, family, version):
    assert classify_model_listing("gemini", name) == {
        "family": family, "version_key": version, "listing_class": "chat",
    }


def test_gemma_sizes_are_separate_families_and_both_latest():
    rows = annotate_latest([model("gemini", "gemma-3-27b-it"), model("gemini", "gemma-3-12b-it")])
    assert [row["family"] for row in rows] == ["gemma-27b-it", "gemma-12b-it"]
    assert [row["is_latest"] for row in rows] == [True, True]


def test_mixtral_expert_size_is_not_in_version():
    info = classify_model_listing("mistral", "mixtral-8x7b")
    assert info["version_key"] == ()
    assert info["family"] == "mixtral-8x7b"


def test_admin_disabled_newer_row_does_not_hide_active_older_row():
    rows = annotate_latest([model("openai", "gpt-6-sol", is_active=False),
                            model("openai", "gpt-5-sol")])
    assert [row["is_latest"] for row in rows] == [False, True]


def test_detected_unavailable_newer_row_stays_latest():
    blocked = model("openai", "gpt-6-sol", is_active=False, is_selectable=False,
                    is_executable=False, retired_at=None,
                    verification_status="review_required", discovery_source="openai_api",
                    metadata={"activation_candidate": True, "activation_review_reason": "http_429",
                              "activation_probe": {"status": "failed", "error": "http_429"}})
    rows = annotate_latest([blocked, model("openai", "gpt-5-sol")])
    assert [row["is_latest"] for row in rows] == [True, False]
