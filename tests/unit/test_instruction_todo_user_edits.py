"""사용자 조작과 자동 동기화 간의 회귀 시험."""
import pytest

from tests.unit.test_instruction_todo_sync import RELAY_FLAG

pytest_plugins = ("tests.unit.test_instruction_todo_sync",)
from app.services import instruction_todo_sync as sync


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
async def test_user_status_and_title_survive_transitions(store, source):
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET status='in_progress', title='사용자 제목'")
    if source == 'instruction':
        store.db.execute("UPDATE chat_interrupt_states SET state='DONE'")
    else:
        store.db.execute("UPDATE session_relay SET status='answered'")
    for _ in range(2):
        await sync.sync_instruction_todos()
    item, = store.items()
    assert (item['title'], item['status']) == ('사용자 제목', 'in_progress')


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
async def test_deleted_item_not_recreated(store, source):
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute('DELETE FROM chat_todo_items')
    await sync.sync_instruction_todos()
    assert store.items() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
async def test_in_progress_preserved_and_no_redundant_update(store, source):
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET status='in_progress'")
    if source == 'instruction':
        store.db.execute("UPDATE chat_interrupt_states SET state='DONE'")
    else:
        store.db.execute("UPDATE session_relay SET status='answered'")
    await sync.sync_instruction_todos()
    assert store.items()[0]['status'] == 'in_progress'
    updates = store.updates
    await sync.sync_instruction_todos()
    assert store.updates == updates


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
async def test_cancel_preserves_manual_title_and_terminal_state(store, source):
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET title='내 제목', status='in_progress'")
    if source == 'instruction':
        store.db.execute("UPDATE chat_interrupt_states SET state='CANCELLED'")
    else:
        store.db.execute("UPDATE session_relay SET error='cancelled_by_origin'")
    await sync.sync_instruction_todos()
    item, = store.items()
    assert (item['title'], item['status']) == ('내 제목', 'skipped')
    before = store.items()
    await sync.sync_instruction_todos()
    assert store.items() == before


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
@pytest.mark.parametrize('action', ['delete', 'edit'])
async def test_scan_to_lock_race(store, monkeypatch, source, action):
    from tests.unit.test_instruction_todo_sync import Connection
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    if source == 'instruction':
        store.db.execute("UPDATE chat_interrupt_states SET state='DONE'")
    else:
        store.db.execute("UPDATE session_relay SET status='answered'")
    original = Connection.fetchrow

    async def race(conn, sql, *args):
        if sql.startswith('SELECT * FROM chat_todo_items WHERE session_id=$1 AND source=$2'):
            if action == 'delete':
                conn.db.execute('DELETE FROM chat_todo_items')
            else:
                conn.db.execute("UPDATE chat_todo_items SET title='경합 제목', status='in_progress'")
        return await original(conn, sql, *args)

    monkeypatch.setattr(Connection, 'fetchrow', race)
    await sync.sync_instruction_todos()
    if action == 'delete':
        assert store.items() == []
    else:
        item, = store.items()
        assert (item['title'], item['status']) == ('경합 제목', 'in_progress')


@pytest.mark.asyncio
async def test_history_write_failure_rolls_back_and_retries(store, monkeypatch):
    from tests.unit.test_instruction_todo_sync import Connection
    store.instruction()
    execute = Connection.execute

    async def fail(conn, sql, *args):
        if sql.startswith('INSERT INTO system_memory'):
            raise RuntimeError('history write')
        return await execute(conn, sql, *args)

    monkeypatch.setattr(Connection, 'execute', fail)
    assert (await sync.sync_instruction_todos())['errors'] == 1
    assert not store.items()
    assert not store.db.execute('SELECT * FROM system_memory').fetchall()
    monkeypatch.setattr(Connection, 'execute', execute)
    await sync.sync_instruction_todos()
    assert len(store.items()) == 1


@pytest.mark.asyncio
async def test_history_read_failure_isolated(store, monkeypatch):
    from tests.unit.test_instruction_todo_sync import Connection
    store.flag(RELAY_FLAG)
    store.instruction()
    store.relay()
    fetchrow = Connection.fetchrow

    async def fail(conn, sql, *args):
        if sql.startswith('SELECT value FROM system_memory') and args[0] == 'ceo_instruction':
            raise RuntimeError('history read')
        return await fetchrow(conn, sql, *args)

    monkeypatch.setattr(Connection, 'fetchrow', fail)
    assert (await sync.sync_instruction_todos())['errors'] == 1
    assert [item['source'] for item in store.items()] == ['relay_followup']


@pytest.mark.asyncio
async def test_history_retention_and_privacy(store):
    import json
    from datetime import UTC, datetime
    store.db.execute("INSERT INTO system_memory(category,key,value) VALUES(?,?,?)", (
        'instruction_todo_sync', 'ceo_instruction', json.dumps({'old': 0, 'recent': datetime.now(UTC).timestamp()})))
    mid = store.instruction()
    await sync.sync_instruction_todos()
    raw, = store.db.execute('SELECT value FROM system_memory').fetchone()
    history = json.loads(raw)
    assert 'old' not in history and 'recent' in history
    assert mid not in raw and len(history) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('scope,expected', [(None, 0), ('global', 2), ('session', 1), ('unknown', 0)])
async def test_instruction_scope(store, scope, expected):
    from tests.unit.test_instruction_todo_sync import ORIGIN, OTHER
    if scope is None:
        store.db.execute("DELETE FROM feature_flags WHERE flag_key='instruction_todos'")
    else:
        store.flag('instruction_todos', scope=f'session:{ORIGIN[:8]}' if scope == 'session' else scope)
    store.instruction(session=ORIGIN)
    store.instruction(session=OTHER)
    await sync.sync_instruction_todos()
    assert len(store.items()) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
@pytest.mark.parametrize('status', ['completed', 'skipped', 'failed'])
async def test_closed_items_remain_untouched(store, source, status):
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET status=?, title='닫힘', updated_at=42", (status,))
    before = store.items()
    if source == 'instruction':
        store.db.execute("UPDATE chat_interrupt_states SET state='CANCELLED'")
    else:
        store.db.execute("UPDATE session_relay SET error='cancelled_by_origin'")
    await sync.sync_instruction_todos()
    assert store.items() == before


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
async def test_clear_does_not_recreate(store, source):
    from app.services import chat_todo_service as todos
    from tests.unit.test_instruction_todo_sync import ORIGIN
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET status='completed'")
    async with store.acquire() as conn:
        assert await todos.clear_session_todos(session_id=ORIGIN, conn=conn) == 1
    await sync.sync_instruction_todos()
    assert store.items() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['instruction', 'relay'])
async def test_missing_auto_title_does_not_overwrite(store, source):
    store.flag(RELAY_FLAG)
    getattr(store, source)()
    await sync.sync_instruction_todos()
    store.db.execute("UPDATE chat_todo_items SET metadata=json_remove(metadata, '$.auto_title')")
    before = store.items()
    if source == 'instruction':
        store.db.execute("UPDATE chat_interrupt_states SET state='DONE'")
    else:
        store.db.execute("UPDATE session_relay SET status='answered'")
    await sync.sync_instruction_todos()
    assert store.items() == before
