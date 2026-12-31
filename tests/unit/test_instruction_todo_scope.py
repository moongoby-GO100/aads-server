"""세션 범위 해석과 원본별 실패 격리."""
import logging
import sqlite3
from datetime import timedelta

import pytest

from app.services import instruction_todo_sync as sync
from tests.unit.test_instruction_todo_sync import Connection, NOW, ORIGIN, OTHER, RELAY_FLAG

pytest_plugins = ("tests.unit.test_instruction_todo_sync",)


@pytest.mark.asyncio
@pytest.mark.parametrize('source,flag', [('instruction', 'instruction_todos'), ('relay', RELAY_FLAG)])
@pytest.mark.parametrize('scope,expected', [
    ('prefix', 1), ('short', 0), ('missing', 0), ('ambiguous', 0),
    ('percent', 0), ('underscore', 0), ('mixed', 1), ('global', 2),
    ('unknown', 0), ('', 0),
])
async def test_scope_resolution(store, source, flag, scope, expected, caplog):
    assert ORIGIN[:8].lower() != OTHER[:8].lower()
    getattr(store, source)(**({'session': ORIGIN} if source == 'instruction' else {'origin': ORIGIN}))
    getattr(store, source)(**({'session': OTHER} if source == 'instruction' else {'origin': OTHER}))
    ambiguous = 'abcdef12'
    for suffix in ('0000-0000-0000-000000000001', '0000-0000-0000-000000000002'):
        store.db.execute('INSERT INTO chat_sessions VALUES (?, ?, ?, ?, ?)', (ambiguous + '-' + suffix, 'a', '', None, 'w'))
    scopes = {'prefix': 'session:' + ORIGIN[:8].upper(), 'short': 'session:' + ORIGIN[:7],
              'missing': 'session:deadbeef', 'ambiguous': 'session:' + ambiguous,
              'percent': 'session:abcd%123', 'underscore': 'session:abcd_123',
              'mixed': 'session:' + ORIGIN[:8] + ',abcd%123'}
    scope_value = scopes.get(scope, scope)
    async with store.acquire() as conn:
        with caplog.at_level(logging.WARNING):
            result = await sync._run_cycle(conn, {flag: {'enabled': True, 'scope': scope_value}}, NOW, NOW - timedelta(hours=2))
    assert result['errors'] == 0
    assert len(store.items()) == expected
    if scope in ('prefix', 'mixed'):
        assert store.items()[0]['session_id'] == ORIGIN
    if scope in ('short', 'missing', 'ambiguous', 'percent', 'underscore', 'mixed'):
        assert 'instruction_todo_scope' in caplog.text
        assert ORIGIN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('source,flag', [('instruction', 'instruction_todos'), ('relay', RELAY_FLAG)])
async def test_full_uuid_without_flag_storage(store, source, flag):
    getattr(store, source)()
    async with store.acquire() as conn:
        await sync._run_cycle(conn, {flag: {'enabled': True, 'scope': 'session:' + ORIGIN}}, NOW, NOW - timedelta(hours=2))
    assert len(store.items()) == 1
    assert not any('lower(id::text)' in sql for sql in store.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['instruction_todos', RELAY_FLAG])
@pytest.mark.parametrize('setting', ['missing', 'disabled'])
async def test_missing_or_disabled(store, flag, setting):
    store.instruction()
    store.relay()
    store.db.execute("DELETE FROM feature_flags")
    if setting == 'disabled':
        store.flag(flag, enabled=False)
    await sync.sync_instruction_todos()
    assert not store.items()


@pytest.mark.asyncio
@pytest.mark.parametrize('failed_flag', ['instruction_todos', RELAY_FLAG])
async def test_lookup_failure_isolated(store, monkeypatch, failed_flag, caplog):
    store.instruction()
    store.relay()
    store.flag(failed_flag, scope='session:' + ORIGIN[:8])
    store.flag(RELAY_FLAG if failed_flag == 'instruction_todos' else 'instruction_todos')
    fetch = Connection.fetch

    async def fail(conn, sql, *args):
        if 'lower(id::text)' in sql:
            assert conn.depth == 2
            raise RuntimeError('private session details')
        return await fetch(conn, sql, *args)

    monkeypatch.setattr(Connection, 'fetch', fail)
    result = await sync.sync_instruction_todos()
    assert result == {'saved': 1, 'errors': 1}
    assert [item['source'] for item in store.items()] == [
        'relay_followup' if failed_flag == 'instruction_todos' else 'ceo_instruction']
    assert 'instruction_todo_scope' in caplog.text
    assert 'private session details' not in caplog.text


def test_scope_column_length_limit(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.flag('instruction_todos', scope='x' * 21)
