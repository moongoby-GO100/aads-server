import asyncio
import re
import sqlite3
from uuid import uuid4

from app.services.session_relay_cancel import cancel_queued_relay
from app.services.tool_executor import ToolExecutor, current_chat_session_id


class Conn:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
          CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, tenant_id TEXT);
          CREATE TABLE session_relay (id TEXT PRIMARY KEY, origin_session_id TEXT,
              status TEXT, error TEXT);
        ''')

    def sql(self, sql):
        sql = sql.replace('::uuid', '').replace('::text', '').replace('RETURNING r.id AS id', 'RETURNING id AS id')
        sql = sql.replace('UPDATE session_relay r SET', 'UPDATE session_relay AS r SET')
        sql = re.sub(r'left\(r.id, 8\)', 'substr(r.id, 1, 8)', sql)
        return re.sub(r'\$(\d+)', r'?\1', sql)

    async def fetchrow(self, sql, *args):
        row = self.db.execute(self.sql(sql), args).fetchone()
        self.db.commit()
        return row

    async def fetch(self, sql, *args):
        return self.db.execute(self.sql(sql), args).fetchall()


def setup():
    conn = Conn()
    tenant, origin, relay = (str(uuid4()) for _ in range(3))
    conn.db.execute('INSERT INTO chat_sessions VALUES (?, ?)', (origin, tenant))
    conn.db.execute('INSERT INTO session_relay VALUES (?, ?, ?, ?)', (relay, origin, 'queued', None))
    return conn, tenant, origin, relay


def test_cancel_idempotent_and_scope():
    async def run():
        c, t, o, r = setup()
        assert (await cancel_queued_relay(c, str(uuid4()), r, o, '사유 다섯 글자'))['status'] == 'not_found'
        assert (await cancel_queued_relay(c, t, r, str(uuid4()), '사유 다섯 글자'))['status'] == 'not_found'
        assert (await cancel_queued_relay(c, t, r, o, '짧음'))['status'] == 'invalid_reason'
        assert (await cancel_queued_relay(c, t, r, o, '사유 다섯 글자'))['status'] == 'cancelled'
        assert (await cancel_queued_relay(c, t, r, o, '사유 다섯 글자'))['status'] == 'already_cancelled'
    asyncio.run(run())


def test_delivered_and_finished():
    async def run():
        for state, expected in [('pending', 'already_delivered'), ('answered', 'finished'), ('failed', 'finished'), ('blocked', 'finished')]:
            c, t, o, r = setup()
            c.db.execute('UPDATE session_relay SET status=?', (state,))
            assert (await cancel_queued_relay(c, t, r, o, '사유 다섯 글자'))['status'] == expected
    asyncio.run(run())


def test_short_id_must_be_unique():
    async def run():
        c, t, o, r = setup()
        another = r[:8] + str(uuid4())[8:]
        c.db.execute('INSERT INTO session_relay VALUES (?, ?, ?, ?)', (another, o, 'queued', None))
        assert (await cancel_queued_relay(c, t, r[:8], o, '사유 다섯 글자'))['status'] == 'ambiguous_id'
        c.db.execute('DELETE FROM session_relay WHERE id=?', (another,))
        assert (await cancel_queued_relay(c, t, r[:8], o, '사유 다섯 글자'))['status'] == 'cancelled'
    asyncio.run(run())


def test_conditional_claim_and_cancel_only_one_wins():
    async def run(cancel_first):
        c, t, o, r = setup()
        async def claim():
            return c.db.execute("UPDATE session_relay SET status='pending' WHERE id=? AND status='queued'", (r,)).rowcount
        async def cancel():
            return (await cancel_queued_relay(c, t, r, o, '사유 다섯 글자'))['status']
        if cancel_first:
            cancelled, claimed = await asyncio.gather(cancel(), claim())
        else:
            claimed, cancelled = await asyncio.gather(claim(), cancel())
        assert (cancelled == 'cancelled', claimed) in [(True, 0), (False, 1)]
        assert cancelled in ('cancelled', 'already_delivered')
    asyncio.run(run(True))
    asyncio.run(run(False))


def test_context_required_and_tool_catalog():
    from app.services.tool_registry import ToolRegistry
    from mcp_servers import aads_tools_bridge
    token = current_chat_session_id.set('')
    try:
        executor = ToolExecutor()
        assert asyncio.run(executor._session_relay_cancel({'session_id': str(uuid4())}))['error'] == 'origin_session_missing'
    finally:
        current_chat_session_id.reset(token)
    names = set(ToolRegistry().list_all())
    bridge_names = {x['name'] for x in aads_tools_bridge._get_tool_definitions()}
    assert {'ask_session', 'session_relay_list', 'session_relay_cancel'} <= names & bridge_names
    assert {'session_relay_list', 'session_relay_cancel'} <= aads_tools_bridge._SESSION_BOUND_TOOLS


def test_paused_cancel_does_not_block_next_queued_relay():
    async def run():
        c, t, o, r = setup()
        next_id = str(uuid4())
        c.db.execute('INSERT INTO session_relay VALUES (?, ?, ?, ?)', (next_id, o, 'queued', 'goal_paused'))
        c.db.execute("UPDATE session_relay SET error='goal_paused' WHERE id=?", (r,))
        assert (await cancel_queued_relay(c, t, r, o, '사유 다섯 글자'))['status'] == 'cancelled'
        assert c.db.execute("UPDATE session_relay SET status='pending' WHERE id=? AND status='queued'", (r,)).rowcount == 0
        assert c.db.execute("UPDATE session_relay SET status='pending' WHERE id=? AND status='queued'", (next_id,)).rowcount == 1
    asyncio.run(run())


def test_list_exposes_wait_reasons_and_kst():
    from datetime import datetime, timezone
    from app.services.session_relay_cancel import list_queued_relays

    class ListConn:
        async def fetch(self, sql, tenant, origin):
            assert "s.tenant_id=$1::uuid" in sql
            assert "r.origin_session_id=$2::uuid" in sql
            assert "g.paused_at IS NOT NULL" in sql
            return [{'id': str(uuid4()), 'target_title': '담당', 'question': '지시',
                     'created_at': datetime(2026, 1, 1, tzinfo=timezone.utc),
                     'goal_paused': True, 'earlier_pair': True}]

    rows = asyncio.run(list_queued_relays(ListConn(), str(uuid4()), str(uuid4())))
    assert rows[0]['waiting_reasons'] == ['goal_paused', 'earlier_pair']
    assert rows[0]['created_at'] == '2026-01-01T09:00:00+09:00'
