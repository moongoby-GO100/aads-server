"""교차검수 분리 프로세스(worker) — init_pool 뒤 model_roles 선적재 순서와 미선적재 시 실패 검증."""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from app.services import doc_cross_review, doc_cross_review_worker as worker  # noqa: E402
from app.services import model_roles  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    model_roles.reset_for_tests()
    yield
    model_roles.reset_for_tests()


class _Conn:
    async def fetchrow(self, sql, *a):
        return {"id": 1, "latest_revision_id": "r1"}


class _Acq:
    async def __aenter__(self):
        return _Conn()

    async def __aexit__(self, *a):
        return False


def _patch(monkeypatch, events, loader):
    async def init_pool():
        events.append("init_pool")

    async def close_pool():
        events.append("close_pool")

    async def execute_review(*a, **k):
        model_roles.role_list("bg_haiku_model")  # 동기 role_* — 루프 안
        events.append("execute_review")

    pool = MagicMock()
    pool.acquire = lambda: _Acq()
    monkeypatch.setattr(worker, "init_pool", init_pool)
    monkeypatch.setattr(worker, "close_pool", close_pool)
    monkeypatch.setattr(worker, "get_pool", lambda: pool)
    monkeypatch.setattr(doc_cross_review, "execute_review", execute_review)
    monkeypatch.setattr(model_roles, "ensure_loaded", loader)


async def test_preload_order(monkeypatch):
    events = []

    async def loader():
        events.append("ensure_loaded")
        model_roles._snapshot = {}
        model_roles._snapshot_expires = 10 ** 12

    _patch(monkeypatch, events, loader)
    assert await worker.run_worker("t", "p", "k", "r1") == "executed"
    assert events.index("init_pool") < events.index("ensure_loaded") < events.index("execute_review")


async def test_without_preload_raises(monkeypatch):
    events = []

    async def noop():
        events.append("ensure_loaded")

    _patch(monkeypatch, events, noop)
    with pytest.raises(model_roles.ModelRolesNotLoadedError):
        await worker.run_worker("t", "p", "k", "r1")
