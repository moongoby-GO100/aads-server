import asyncio
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.services import auto_rag as rag


def row(n, score=0.9):
    return dict(id=n, role='user', content='private content', created_at=None,
                session_id='session', session_name='name', similarity=score)


class Pool:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.active = 0
        self.max_active = 0

    @asynccontextmanager
    async def acquire(self):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            yield self
        finally:
            self.active -= 1

    def transaction(self):
        @asynccontextmanager
        async def transaction():
            yield
        return transaction()

    async def execute(self, sql):
        pass

    async def fetch(self, sql, *args):
        self.calls.append(sql)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return await response()
        return response


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(rag, '_RAG_TOP_K', 2)
    if hasattr(rag, '_MESSAGE_SCOPE_CACHE'):
        rag._MESSAGE_SCOPE_CACHE.clear()
    if hasattr(rag, '_MESSAGE_SEARCH_SEMAPHORE'):
        monkeypatch.setattr(rag, '_MESSAGE_SEARCH_SEMAPHORE', asyncio.Semaphore(2))


def install(monkeypatch, pool):
    monkeypatch.setitem(sys.modules, 'app.core.db_pool', SimpleNamespace(get_pool=lambda: pool))


@pytest.mark.asyncio
async def test_sufficient_index_and_scope(monkeypatch):
    pool = Pool([[row(i) for i in range(4)]])
    install(monkeypatch, pool)
    assert len(await rag._search_chat_messages([1], 'session', 'AADS')) == 4
    assert len(pool.calls) == 1
    assert 'w.project_key = $3' in pool.calls[0]


@pytest.mark.asyncio
async def test_short_index_merges_recent_and_cache_expires(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(rag.time, 'monotonic', lambda: clock[0])
    pool = Pool([[row(1, .8)], [row(1, .8), row(2, .95)], [row(3)], [row(i) for i in range(4)]])
    install(monkeypatch, pool)
    result = await rag._search_chat_messages([1], 'session', 'AADS')
    assert [r['msg_id'] for r in result] == ['2', '1']
    assert 'MATERIALIZED' in pool.calls[1]
    await rag._search_chat_messages([1], 'session', 'AADS')
    assert len(pool.calls) == 3
    clock[0] += 601
    await rag._search_chat_messages([1], 'session', 'AADS')
    assert len(pool.calls) == 4


@pytest.mark.asyncio
async def test_timeout_and_recent_failure(monkeypatch):
    pool = Pool([TimeoutError(), [row(1)], [row(2)], RuntimeError('secret')])
    install(monkeypatch, pool)
    assert len(await rag._search_chat_messages([1], 'session', 'AADS')) == 1
    assert len(await rag._search_chat_messages([1], 'session', 'OTHER')) == 1


@pytest.mark.asyncio
async def test_concurrency_and_cancellation(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    async def wait():
        entered.set()
        await release.wait()
        return [row(i) for i in range(4)]
    pool = Pool([wait, wait, wait])
    install(monkeypatch, pool)
    tasks = [asyncio.create_task(rag._search_chat_messages([1], 'session', str(i))) for i in range(3)]
    await entered.wait()
    await asyncio.sleep(.02)
    assert pool.active == 2 and len(pool.calls) == 2
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    await asyncio.sleep(.02)
    assert len(pool.calls) == 3
    release.set()
    await asyncio.gather(*tasks[1:])
    assert pool.active == 0


@pytest.mark.asyncio
async def test_log_excludes_content(monkeypatch):
    events = []
    monkeypatch.setattr(rag, 'logger', SimpleNamespace(info=lambda *a, **kw: events.append((a, kw)), warning=lambda *a, **kw: events.append((a, kw))))
    pool = Pool([[row(i) for i in range(4)]])
    install(monkeypatch, pool)
    await rag._search_chat_messages([123456], 'session', 'AADS')
    assert len(events) == 1
    assert 'private content' not in str(events) and '123456' not in str(events)


@pytest.mark.asyncio
async def test_wait_timeout_never_acquires_connection(monkeypatch):
    monkeypatch.setattr(rag, '_MESSAGE_WAIT_SECONDS', .01)
    semaphore = rag._MESSAGE_SEARCH_SEMAPHORE
    await semaphore.acquire()
    await semaphore.acquire()
    pool = Pool([])
    install(monkeypatch, pool)
    try:
        assert await rag._search_chat_messages([1], 'session', 'AADS') == []
        assert pool.active == 0 and not pool.calls
    finally:
        semaphore.release()
        semaphore.release()


@pytest.mark.asyncio
@pytest.mark.parametrize('project,expected', [
    ('CEO', 'w.project_key = ANY($3::text[])'),
    ('aads', 'w.project_key = $3'),
    (None, 's.workspace_id = (SELECT workspace_id'),
])
async def test_both_stages_keep_scope_and_transaction_local_settings(monkeypatch, project, expected):
    class CheckingPool(Pool):
        def __init__(self):
            super().__init__([[row(1)], [row(2)]])
            self.acquisitions = 0
            self.settings = []
        @asynccontextmanager
        async def acquire(self):
            assert self.active == 0
            self.acquisitions += 1
            async with super().acquire() as conn:
                yield conn
        async def execute(self, sql):
            self.settings.append(sql)
    pool = CheckingPool()
    install(monkeypatch, pool)
    await rag._search_chat_messages([1], 'session', project)
    assert pool.acquisitions == 2 and all(expected in sql for sql in pool.calls)
    assert all('m.embedding_ver = 2' in sql for sql in pool.calls)
    assert pool.settings == ["SET LOCAL statement_timeout = '1500ms'", "SET LOCAL hnsw.iterative_scan = 'relaxed_order'", 'SET LOCAL enable_sort = off', "SET LOCAL statement_timeout = '3000ms'"]


@pytest.mark.asyncio
async def test_failure_log_contains_only_exception_type(monkeypatch):
    events = []
    monkeypatch.setattr(rag, 'logger', SimpleNamespace(info=lambda *a, **kw: events.append((a, kw)), warning=lambda *a, **kw: events.append((a, kw))))
    pool = Pool([RuntimeError('private question and content'), RuntimeError('private content')])
    install(monkeypatch, pool)
    assert await rag._search_chat_messages([1], 'session', 'AADS') == []
    assert len(events) == 3 and 'private' not in str(events)
    assert events[0][1] == {'error_type': 'RuntimeError'}
