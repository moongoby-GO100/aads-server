from app.api import local_media_router


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class _Client:
    def __init__(self, response=None, error=None, **kwargs):
        self.response = response
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def get(self, url):
        if self.error:
            raise self.error
        return self.response


async def test_status_omits_agent_details_and_preserves_services(monkeypatch):
    payload = {
        "connected": 2,
        "agents": [{"agent_id": "private-agent", "hostname": "private-host"}],
    }
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda **kwargs: _Client(response=_Response(payload), **kwargs),
    )

    result = await local_media_router.local_status()

    assert result == {
        "pc_agent_connected": True,
        "services": ["embed (qwen3-embedding:0.6b)", "embed (bge-m3)", "ocr"],
    }
    assert "agents" not in result
    assert "private-agent" not in repr(result)
    assert "private-host" not in repr(result)


async def test_status_reports_disconnected_when_connected_is_zero(monkeypatch):
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda **kwargs: _Client(response=_Response({"connected": 0}), **kwargs),
    )

    result = await local_media_router.local_status()

    assert result["pc_agent_connected"] is False


async def test_status_exception_uses_fixed_error_and_logs_only_type(monkeypatch, caplog):
    secret_message = "private host and credentials"
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda **kwargs: _Client(error=RuntimeError(secret_message), **kwargs),
    )

    result = await local_media_router.local_status()

    assert result == {
        "pc_agent_connected": False,
        "error": "pc_agent_status_unavailable",
    }
    assert secret_message not in repr(result)
    assert secret_message not in caplog.text
    assert "exception_type=RuntimeError" in caplog.text
