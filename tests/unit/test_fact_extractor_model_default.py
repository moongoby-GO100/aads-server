"""fact_extractor 기본 추출 모델 — qwen-turbo(상류 404) → qwen-flash. LLM 호출 없음."""
import importlib

import pytest

import app.services.fact_extractor as fe


@pytest.fixture(autouse=True)
def _restore_module(monkeypatch):
    yield
    monkeypatch.undo()
    importlib.reload(fe)


def test_default_model_is_qwen_flash(monkeypatch):
    monkeypatch.delenv("FACT_EXTRACTOR_MODEL", raising=False)
    mod = importlib.reload(fe)
    assert mod._HAIKU_MODEL == "qwen-flash"


def test_env_overrides_model(monkeypatch):
    monkeypatch.setenv("FACT_EXTRACTOR_MODEL", "custom-model")
    mod = importlib.reload(fe)
    assert mod._HAIKU_MODEL == "custom-model"
