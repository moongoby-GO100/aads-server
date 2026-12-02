"""기억 회수 계측: 실제 반환, 턴 중복, 예산, fail-open 검증."""
import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.core import memory_recall as recall


@pytest.fixture
def db(monkeypatch):
    conn = MagicMock()
    conn.execute = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire.return_value = cm
    monkeypatch.setattr(recall, '_get_pool', lambda: pool)
    recall.begin_fact_recall_turn()
    return conn


async def flush():
    if recall._fact_write_tasks:
        await asyncio.gather(*list(recall._fact_write_tasks))


@pytest.mark.asyncio
async def test_counts_once_across_parallel_paths_and_again_next_turn(db, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(recall, 'logger', log)
    fid = uuid4()
    async def hit(path):
        recall.record_fact_recall([fid, fid], path)
    await asyncio.gather(hit('prompt_inject'), hit('semantic_search'), hit('tool_recall'))
    await flush()
    assert db.execute.await_count == 1
    sql, ids = db.execute.call_args.args
    assert ids == [fid]
    assert 'last_referenced_at = NOW()' in sql
    assert {c.kwargs['path'] for c in log.info.call_args_list} == {
        'prompt_inject', 'semantic_search', 'tool_recall'}
    assert sum(c.kwargs['unique_hits'] for c in log.info.call_args_list) == 1
    recall.begin_fact_recall_turn()
    recall.record_fact_recall([fid], 'semantic_search')
    await flush()
    assert db.execute.await_count == 2


@pytest.mark.asyncio
async def test_write_failure_does_not_escape_or_block_response(db):
    gate = asyncio.Event()
    async def fail(*args):
        await gate.wait()
        raise RuntimeError('DB offline')
    db.execute.side_effect = fail
    recall.record_fact_recall([uuid4()], 'semantic_search')
    # Caller continues while write is still pending.
    assert recall._fact_write_tasks
    gate.set()
    await flush()


@pytest.mark.asyncio
async def test_preload_counts_only_sections_injected(db, monkeypatch):
    from app.services import workspace_preloader as preload
    from app.services import ceo_pattern_tracker
    fid, dropped = uuid4(), uuid4()
    monkeypatch.setattr(preload, '_PRELOAD_ENABLED', True)
    monkeypatch.setattr(preload, '_PRELOAD_TOKEN_BUDGET', 50)
    for name, value in {
        '_get_error_pattern_warnings': '',
        '_get_strategic_project_changes': recall.FactContext('short fact', [fid]),
        '_get_recent_facts': recall.FactContext('long ' * 1000, [dropped]),
        '_get_last_session_summary': '',
    }.items():
        monkeypatch.setattr(preload, name, AsyncMock(return_value=value))
    monkeypatch.setattr(ceo_pattern_tracker, 'get_predicted_interests', AsyncMock(return_value=''))
    result = await preload.build_workspace_preload('AADS')
    assert 'short fact' in result
    assert 'long ' not in result
    await flush()
    # prompt_inject 는 로그만 — DB 쓰기 없음
    assert not db.execute.called


@pytest.mark.asyncio
async def test_deferred_rag_counts_when_consumed(db, monkeypatch):
    from app.services import context_builder as builder
    fid = uuid4()
    gate = asyncio.Event()
    async def build(*args):
        await gate.wait()
        return recall.FactContext('evidence', [fid])
    monkeypatch.setattr(builder, '_build_auto_rag_layer', build)
    monkeypatch.setattr(builder, '_AUTO_RAG_WAIT_MS', 0)
    sid = str(uuid4())
    result = await builder._build_auto_rag_layer_bounded('question', sid)
    assert 'evidence' not in result
    assert not db.execute.called
    gate.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not db.execute.called
    result = await builder._build_auto_rag_layer_bounded('question', sid)
    assert 'evidence' in result
    await flush()
    assert db.execute.await_count == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_rag_wrapper_preserves_ids_without_counting_before_consumption(db, monkeypatch):
    from app.services import context_builder as builder, auto_rag
    fid = uuid4()
    monkeypatch.setattr(auto_rag, 'build_auto_rag_context',
                        AsyncMock(return_value=recall.FactContext('fact', [fid])))
    block = await builder._build_auto_rag_layer('question', str(uuid4()))
    assert block.fact_ids == {fid}
    assert not db.execute.called


@pytest.mark.asyncio
async def test_prompt_inject_logs_but_never_writes(db, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(recall, 'logger', log)
    recall.record_fact_recall([uuid4()], 'prompt_inject', count=False)
    await flush()
    assert db.execute.await_count == 0
    assert len(log.info.call_args_list) == 1
    assert log.info.call_args.kwargs['path'] == 'prompt_inject'
    assert log.info.call_args.kwargs['unique_hits'] == 0


@pytest.mark.asyncio
async def test_prompt_inject_then_semantic_search_counts_once(db):
    fid = uuid4()
    recall.record_fact_recall([fid], 'prompt_inject', count=False)
    recall.record_fact_recall([fid], 'semantic_search')
    recall.record_fact_recall([fid], 'tool_recall')
    await flush()
    assert db.execute.await_count == 1
    assert db.execute.call_args.args[1] == [fid]
