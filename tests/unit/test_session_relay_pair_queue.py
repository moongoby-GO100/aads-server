"""같은 쌍 추가지시의 등록, 제한, 순차 배달 회귀시험."""
import asyncio
import hashlib
import sqlite3
from contextlib import asynccontextmanager, closing
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import session_relay as relay

ORIGIN = '00000000-0000-0000-0000-000000000001'
TARGET = '00000000-0000-0000-0000-000000000002'


class Pool:
    def __init__(self):
        self.rows = []
        self.queries = []
        self.locks = 0

    @asynccontextmanager
    async def acquire(self):
        yield self

    transaction = acquire

    async def execute(self, sql, *args):
        self.queries.append(sql)
        if 'pg_advisory_xact_lock' in sql:
            self.locks += 1
        if 'INSERT INTO session_relay' in sql:
            self.rows.append(dict(id=args[0], origin=args[1], target=args[2],
                                  question=args[4], goal_id=args[5], context=args[6] if len(args) > 6 else None,
                                  status='queued' if "'queued'" in sql else 'pending'))
        if "status='pending' WHERE" in sql:
            row = next(r for r in self.rows if r['id'] == args[0])
            if row['status'] != 'queued':
                return 'UPDATE 0'
            row['status'] = 'pending'
            return 'UPDATE 1'
        return 'UPDATE 0'

    async def fetchval(self, sql, *args):
        self.queries.append(sql)
        if 'FROM pg_attribute' in sql:
            return getattr(self, 'has_context', True)
        if 'FROM session_relay' not in sql:
            return '담당'
        # 기존 행 목록을 스냅샷으로 옮기고 실제 쌍 검사 SQL을 실행한다.
        with closing(sqlite3.connect(":memory:")) as db:
            db.create_function("now", 0, lambda: 100000)
            db.create_function("md5", 1, lambda q: hashlib.md5(q.encode()).digest())
            db.executescript("""
                CREATE TABLE session_relay (id, origin_session_id, target_session_id,
                    question, status, goal_id, pending_reply, created_at);
                CREATE TABLE goals (id, paused_at);
                INSERT INTO goals VALUES ('paused', 'now');
            """)
            db.executemany("INSERT INTO session_relay VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                (r['id'], r['origin'], r['target'], r['question'], r['status'],
                 'paused' if r.get('paused') else r['goal_id'], r.get('pending_reply'),
                 0 if r.get('old') else 99000 + i)
                for i, r in enumerate(self.rows)
            ])
            sql = sql.replace("::uuid", "").replace("::int", "")
            sql = sql.replace("interval '2 hours'", "7200").replace("interval '1 hour'", "3600")
            return db.execute(sql, {str(i): arg for i, arg in enumerate(args, 1)}).fetchone()[0]

    async def fetch(self, sql, *args):
        self.queries.append(sql)
        if "WHERE status = 'queued'" in sql:
            assert 'created_at ASC, id ASC' in sql
            candidates = {}
            for r in self.rows:
                if r['status'] == 'queued' and not r.get('paused'):
                    candidates.setdefault(r['target'], r)
            return [r.copy() for r in sorted(candidates.values(), key=lambda r: r.get('order', self.rows.index(r)))][:args[0]]
        return []

    async def fetchrow(self, *args):
        return {'title': '담당', 'role_key': '담당'}


@pytest.fixture
def harness(monkeypatch):
    pool = Pool()
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    monkeypatch.setattr(relay, '_hop_basis', AsyncMock(return_value=(0, 'direct_turn')))
    monkeypatch.setattr(relay, '_resolve_target', AsyncMock(return_value={
        'id': TARGET, 'title': '담당', 'role_key': 'DataEngineOwner'}))
    monkeypatch.setattr(relay, '_relay_goal', AsyncMock(return_value=None))
    monkeypatch.setattr(relay, '_relay_paused', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_target_is_busy', AsyncMock(return_value=False))
    monkeypatch.setattr(relay, '_run_relay', AsyncMock())
    monkeypatch.setattr(relay, 'reconcile_orphan_relays', AsyncMock(return_value={
        'answered': 0, 'failed': 0}))
    pool.rows.append(dict(id='active', origin=TARGET, target=ORIGIN,
                          question='기존 질문', status='pending', goal_id=None))
    return pool


@pytest.mark.asyncio
async def test_pair_inflight_queues_followup(harness):
    out = await relay.ask(ORIGIN, TARGET, '추가 지시')
    assert out['sent'] and out['queued'] and out['reason'] == 'pair_in_flight'
    assert harness.rows[-1]['status'] == 'queued'
    assert harness.rows[-1]['id'] == out['relay_id']
    assert '추가지시' in out['message'] and harness.locks == 1
    relay._run_relay.assert_not_called()


@pytest.mark.asyncio
async def test_queue_limit_and_duplicate_question(harness):
    for i in range(5):
        assert (await relay.ask(ORIGIN, TARGET, f'추가지시 {i}'))['queued']
    out = await relay.ask(ORIGIN, TARGET, '여섯째 지시')
    assert out['sent'] is False and out['error'] == 'pair_queue_full'
    out = await relay.ask(ORIGIN, TARGET, '추가지시 0')
    assert out['sent'] is False and out['error'] == 'duplicate_question'
    out = await relay.ask(ORIGIN, TARGET, '기존 질문')
    assert out['error'] == 'duplicate_question'
    assert len(harness.rows) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal', ['answered', 'failed', 'expired'])
async def test_pending_blocks_then_terminal_releases_fifo(harness, terminal):
    first = await relay.ask(ORIGIN, TARGET, '먼저')
    second = await relay.ask(ORIGIN, TARGET, '나중')
    assert (await relay.dispatch_queued_relays())['sent'] == 0
    relay._run_relay.assert_not_called()
    harness.rows[0]['status'] = terminal
    assert (await relay.dispatch_queued_relays())['sent'] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.call_args.args[0] == first['relay_id']
    assert (await relay.dispatch_queued_relays())['sent'] == 0
    harness.rows[1]['status'] = 'answered'
    assert (await relay.dispatch_queued_relays())['sent'] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.call_args.args[0] == second['relay_id']


@pytest.mark.asyncio
async def test_old_pending_does_not_block_ask(harness):
    harness.rows[0]['old'] = True
    out = await relay.ask(ORIGIN, TARGET, '기존 질문')
    assert out['sent'] and not out.get('queued')
    assert harness.rows[-1]['status'] == 'pending'
    await asyncio.sleep(0)
    relay._run_relay.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_pending_does_not_block_drainer(harness):
    out = await relay.ask(ORIGIN, TARGET, '추가지시')
    harness.rows[0]['old'] = True
    assert (await relay.dispatch_queued_relays())['sent'] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.call_args.args[0] == out['relay_id']
    queries = [q for q in harness.queries if '(created_at, id)' in q]
    assert queries and all(relay._PAIR_RECENT_SQL in q for q in queries)


@pytest.mark.asyncio
@pytest.mark.parametrize("context", ["공유 원문", "", "가" * (relay.CONTEXT_LIMIT + 10)])
async def test_queued_question_and_context_reach_prompt(harness, context):
    question = "질" * 2499 + "끝"
    out = await relay.ask(ORIGIN, TARGET, question, context)
    assert out['reason'] == 'pair_in_flight'
    assert harness.rows[-1]['question'] == question
    assert harness.rows[-1]['context'] == context[:relay.CONTEXT_LIMIT]
    harness.rows[0]['status'] = 'answered'
    assert (await relay.dispatch_queued_relays())['sent'] == 1
    await asyncio.sleep(0)
    prompt = relay._run_relay.call_args.args[2]
    assert question in prompt
    if context:
        assert '── 공유된 내용 ──' in prompt
        assert context[:relay.CONTEXT_LIMIT] in prompt
        if len(context) > relay.CONTEXT_LIMIT:
            assert context not in prompt
    else:
        assert '── 공유된 내용 ──' not in prompt


@pytest.mark.asyncio
async def test_queue_before_context_migration(harness):
    harness.has_context = False
    out = await relay.ask(ORIGIN, TARGET, '질문', '공유 내용')
    assert out['queued'] and harness.rows[-1]['context'] is None
    harness.rows[0]['status'] = 'answered'
    assert (await relay.dispatch_queued_relays())['sent'] == 1
    await asyncio.sleep(0)
    assert '── 공유된 내용 ──' not in relay._run_relay.call_args.args[2]


@pytest.mark.asyncio
async def test_busy_targets_do_not_consume_delivery_batch(harness):
    harness.rows.clear()
    for i in range(5):
        harness.rows.append(dict(id=str(i), origin=ORIGIN, target=str(i + 10),
                                 question='질문', status='queued', goal_id=None, context=None))
    relay._target_is_busy.side_effect = lambda target: int(target) < 13
    assert (await relay.dispatch_queued_relays())['sent'] == 2
    await asyncio.sleep(0)
    assert [c.args[0] for c in relay._run_relay.call_args_list] == ['3', '4']


@pytest.mark.asyncio
async def test_oldest_target_is_examined_first(harness):
    harness.rows.clear()
    for target, order in [('a', 2), ('z', 1)]:
        harness.rows.append(dict(id=target, origin=ORIGIN, target=target, order=order,
                                 question='질문', status='queued', goal_id=None, context=None))
    await relay.dispatch_queued_relays()
    assert [c.args[0] for c in relay._target_is_busy.call_args_list] == ['z', 'a']
    assert any('ORDER BY created_at ASC, sort_id ASC' in q for q in harness.queries)


@pytest.mark.asyncio
async def test_reverse_and_paused_queued_do_not_block_valid_question(harness):
    harness.rows.clear()
    harness.rows.extend([
        dict(id='reverse', origin=TARGET, target=ORIGIN, question='역방향', status='queued', goal_id=None, context=None),
        dict(id='first', origin=ORIGIN, target=TARGET, question='먼저', status='queued', goal_id='paused', context=None, paused=True),
        dict(id='second', origin=ORIGIN, target=TARGET, question='나중', status='queued', goal_id=None, context=None),
    ])
    relay._target_is_busy.side_effect = lambda target: target == ORIGIN
    assert (await relay.dispatch_queued_relays())['sent'] == 1
    await asyncio.sleep(0)
    assert relay._run_relay.call_args.args[0] == 'second'
    assert [r['status'] for r in harness.rows] == ['queued', 'queued', 'pending']
    assert (await relay.dispatch_queued_relays())['sent'] == 0
    relay._run_relay.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_queued_does_not_fill_pair_queue(harness):
    for i in range(5):
        harness.rows.append(dict(id=str(i), origin=ORIGIN, target=TARGET, question=str(i),
                                 status='queued', goal_id=None, old=True))
    out = await relay.ask(ORIGIN, TARGET, '새 질문')
    assert out['sent'] and out['queued']
