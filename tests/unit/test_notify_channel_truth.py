"""텔레그램 전송 실패를 성공으로 보고하지 않는지 확인한다. HTTP 는 전부 mock."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.api.ceo_chat_tools import execute_tool
from app.services import telegram_bot
from app.services.tool_executor import ToolExecutor

TOKEN = "123:unit-test"

OK = httpx.Response(
    200,
    json={"ok": True, "result": {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}}},
)
API_ERROR = httpx.Response(
    400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
)
SERVER_ERROR = httpx.Response(500, json={"ok": False, "error_code": 500, "description": "Internal"})

FAILURES = [
    pytest.param(httpx.ConnectError("[Errno 111] Connection refused"), "connect_failed", id="refused"),
    pytest.param(httpx.ConnectTimeout("timed out"), "connect_failed", id="timeout"),
    pytest.param(API_ERROR, "api_error", id="ok-false"),
    pytest.param(SERVER_ERROR, "api_error", id="http-500"),
]


@pytest.fixture(autouse=True)
def clear_notify_dedup():
    ToolExecutor._notify_dedup_cache = {}
    yield
    ToolExecutor._notify_dedup_cache = {}


@pytest.fixture
def bot(monkeypatch):
    instance = telegram_bot.TelegramBot(token=TOKEN, chat_id="1")
    assert instance.is_ready
    monkeypatch.setattr(telegram_bot, "get_telegram_bot", lambda: instance)
    return instance


@pytest.fixture
def no_bot(monkeypatch):
    monkeypatch.setattr(telegram_bot, "get_telegram_bot", lambda: None)


def _http(outcome):
    if isinstance(outcome, Exception):
        mock = AsyncMock(side_effect=outcome)
    else:
        mock = AsyncMock(return_value=outcome)
    return patch.object(httpx.AsyncClient, "request", mock)


async def _notify(channel="telegram"):
    return await ToolExecutor()._notify_channel({"message": "알림 시험", "channel": channel})


@pytest.mark.asyncio
async def test_notify_channel_success(bot):
    with _http(OK) as request:
        result = await _notify()

    assert result["sent"] is True
    assert result["results"]["telegram"]["success"] is True
    assert "reason" not in result
    request.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,reason", FAILURES)
async def test_notify_channel_reports_failure(bot, outcome, reason):
    with _http(outcome):
        result = await _notify()

    assert result["sent"] is False
    assert result["reason"] == reason
    assert result["results"]["telegram"]["success"] is False
    assert result["results"]["telegram"]["reason"] == reason
    assert TOKEN not in str(result)


@pytest.mark.asyncio
async def test_notify_channel_bot_none(no_bot):
    result = await _notify()

    assert result["sent"] is False
    assert result["reason"] == "not_configured"


@pytest.mark.asyncio
async def test_notify_channel_slack_is_not_sent(bot):
    with _http(OK) as request:
        result = await _notify("slack")

    assert result["sent"] is False
    assert result["results"]["slack"]["success"] is False
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,reason", FAILURES)
@pytest.mark.parametrize("name", ["send_telegram", "send_alert_message"])
async def test_executor_send_tools_report_failure(bot, name, outcome, reason):
    with _http(outcome):
        result = await getattr(ToolExecutor(), f"_{name}")({"message": "알림 시험"})

    assert result["reason"] == reason
    assert reason in result["error"]
    assert "완료" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,reason", FAILURES)
@pytest.mark.parametrize("name", ["send_telegram", "send_alert_message"])
async def test_chat_send_tools_report_failure(bot, name, outcome, reason):
    with _http(outcome):
        result = await execute_tool(name, {"message": "알림 시험"}, "")

    assert result.startswith("[ERROR]")
    assert reason in result
    assert "완료" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["send_telegram", "send_alert_message"])
async def test_send_tools_bot_none(no_bot, name):
    direct = await getattr(ToolExecutor(), f"_{name}")({"message": "알림 시험"})
    chat = await execute_tool(name, {"message": "알림 시험"}, "")

    assert direct["reason"] == "not_configured"
    assert "not_configured" in chat


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["send_telegram", "send_alert_message"])
async def test_send_tools_success(bot, name):
    with _http(OK):
        direct = await getattr(ToolExecutor(), f"_{name}")({"message": "알림 시험"})
        chat = await execute_tool(name, {"message": "알림 시험"}, "")

    assert "완료" in direct
    assert "완료" in chat


@pytest.mark.asyncio
async def test_send_message_on_unready_bot_is_not_configured():
    result = await telegram_bot.TelegramBot(token="", chat_id="").send_message("알림 시험")

    assert result["ok"] is False
    assert result["reason"] == "not_configured"
