from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from anthropic import AsyncAnthropic

from app.services import intent_router, model_selector
from app.services.intent_router import IntentResult

REPO_ROOT = Path(__file__).resolve().parents[2]

TARGET_FILES = (
    "app/api/ceo_chat.py",
    "app/services/autonomous_executor.py",
    "app/services/deep_crawl_service.py",
    "app/services/intent_router.py",
    "app/services/model_selector.py",
    "app/services/tool_executor.py",
    "docker-compose.yml",
    "scripts/aads-pipeline-litellm-runner.114.service",
    "scripts/aads-pipeline-litellm-runner.211.service",
    "scripts/fix_bashrc_oauth.py",
    "scripts/llm_coding_test.py",
    "scripts/ocr_law_docs_20260826.py",
    "scripts/ocr_sickblack_extract.py",
)

_HARDCODED_KEY_PATTERNS = (
    re.compile(r"""LITELLM_MASTER_KEY["']?\s*[,=:-]+\s*["']?sk-[A-Za-z0-9_-]{4,}"""),
    re.compile(r"""LITELLM_MASTER_KEY:-sk-[A-Za-z0-9_-]{4,}"""),
    re.compile(r"""\b[A-Z_]+_KEY\s*=\s*["']sk-[A-Za-z0-9_-]{4,}["']"""),
)


def find_hardcoded_litellm_keys(text: str) -> list[tuple[int, str]]:
    """Detect hardcoded LiteLLM master keys in source/config text."""
    findings: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        for pat in _HARDCODED_KEY_PATTERNS:
            if pat.search(line):
                findings.append((lineno, stripped))
                break
    return findings


def test_detector_catches_fake_hardcoded_values():
    samples = [
        'LITELLM_API_KEY = os.getenv("LITELLM_MASTER_KEY", "sk-sample-fake-12345")',
        'KEY = os.environ.get("LITELLM_MASTER_KEY", "sk-fake-key-98765")',
        "      - LITELLM_MASTER_KEY=${LITELLM_MASTER_KEY:-sk-fake-compose-key}",
        "Environment=LITELLM_MASTER_KEY=sk-fake-systemd-key",
        'export PROXY_SAMPLE_KEY="sk-fake-bashrc-key"  # comment',
    ]
    for sample in samples:
        assert find_hardcoded_litellm_keys(sample), f"failed to detect: {sample}"

    safe_samples = [
        'LITELLM_API_KEY = os.getenv("LITELLM_MASTER_KEY", "")',
        "      - LITELLM_MASTER_KEY=${LITELLM_MASTER_KEY:-}",
        "# LITELLM_MASTER_KEY 는 EnvironmentFile에서 주입",
        'export PROXY_SAMPLE_KEY="$(grep -m1 ^LITELLM_MASTER_KEY= /root/aads/aads-server/.env 2>/dev/null | cut -d= -f2- | tr -d \'[:space:]\')"',
    ]
    for sample in safe_samples:
        assert find_hardcoded_litellm_keys(sample) == [], f"false positive: {sample}"


def test_scope_files_have_no_hardcoded_litellm_key():
    violations: list[str] = []
    for rel_path in TARGET_FILES:
        file_path = REPO_ROOT / rel_path
        assert file_path.exists(), f"missing target file: {rel_path}"
        content = file_path.read_text(encoding="utf-8")
        for lineno, _line in find_hardcoded_litellm_keys(content):
            violations.append(f"{rel_path}:{lineno}")
    assert violations == [], f"hardcoded LiteLLM key detected in: {violations}"


@pytest.mark.asyncio
async def test_stream_anthropic_empty_litellm_key_emits_error_without_http_call(monkeypatch):
    http_calls = 0

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(500, json={"error": "should not be called"})

    monkeypatch.setattr(model_selector, "_LITELLM_API_KEY", "")
    monkeypatch.setattr(model_selector, "LITELLM_API_KEY", "")
    client = model_selector._get_anthropic_client()
    client._client._transport = httpx.MockTransport(fail_if_called)
    monkeypatch.setattr(model_selector, "_anthropic", client)

    events = [
        event
        async for event in model_selector._stream_anthropic(
            IntentResult(intent="casual", model="claude-sonnet", use_tools=False, tool_group=""),
            "claude-sonnet",
            "system prompt",
            [{"role": "user", "content": "hello"}],
            tools=None,
        )
    ]

    error_events = [e for e in events if e.get("type") == "error"]
    assert http_calls == 0
    assert len(error_events) == 1
    assert "LITELLM_MASTER_KEY" in error_events[0].get("content", "")


@pytest.mark.asyncio
async def test_stream_anthropic_direct_client_not_blocked_by_empty_litellm_key(monkeypatch):
    http_calls = 0
    sse_payload = "".join(
        [
            "event: message_start\n",
            "data: "
            + json.dumps(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_test_direct",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 5, "output_tokens": 0},
                    },
                }
            )
            + "\n\n",
            "event: content_block_start\n",
            'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
            "event: content_block_delta\n",
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"direct-ok"}}\n\n',
            "event: content_block_stop\n",
            'data: {"type":"content_block_stop","index":0}\n\n',
            "event: message_delta\n",
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":2}}\n\n',
            "event: message_stop\n",
            'data: {"type":"message_stop"}\n\n',
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=sse_payload,
        )

    direct_client = AsyncAnthropic(
        auth_token="sk-ant-oat01-fake-direct-token",
        base_url="https://api.anthropic.com",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        max_retries=0,
    )

    monkeypatch.setattr(model_selector, "_LITELLM_API_KEY", "")
    monkeypatch.setattr(model_selector, "LITELLM_API_KEY", "")
    monkeypatch.setattr(model_selector, "_anthropic", direct_client)

    events = [
        event
        async for event in model_selector._stream_anthropic(
            IntentResult(intent="casual", model="claude-sonnet", use_tools=False, tool_group=""),
            "claude-sonnet",
            "system prompt",
            [{"role": "user", "content": "hello"}],
            tools=None,
        )
    ]

    assert http_calls == 1
    assert [e for e in events if e.get("type") == "error"] == []
    assert any(e.get("type") == "delta" and e.get("content") == "direct-ok" for e in events)


@pytest.mark.asyncio
async def test_get_intent_redis_uses_default_aads_redis_url(monkeypatch):
    import redis.asyncio as aioredis

    called: dict[str, object] = {}
    sentinel = object()

    async def fake_from_url(url: str, **kwargs):
        called["url"] = url
        called["kwargs"] = kwargs
        return sentinel

    monkeypatch.setattr(intent_router, "_intent_redis", None)
    monkeypatch.setattr(aioredis, "from_url", AsyncMock(side_effect=fake_from_url))

    res = await intent_router._get_intent_redis()

    assert res is sentinel
    assert called["url"] == "redis://aads-redis:6379/1"
    assert called["kwargs"] == {"decode_responses": True, "socket_connect_timeout": 1}
