import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from inspect import getsource
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import goal_report


@pytest.mark.asyncio
async def test_report_owner_priority_and_tenant_fence():
    conn = SimpleNamespace(fetchval=AsyncMock(return_value='owner'), execute=AsyncMock())
    assert await goal_report._post_to_lead(conn, 'goal', 'report')
    sql = conn.fetchval.call_args.args[0]
    assert 's.tenant_id = g.tenant_id' in sql
    assert 'ORDER BY (s.id = g.owner_session_id) DESC' in sql
    assert "s.role_key LIKE '%Lead'" in sql
    assert conn.execute.call_args.args[1] == 'owner'


@pytest.mark.asyncio
async def test_invalid_or_foreign_owner_without_valid_fallback_does_not_send():
    conn = SimpleNamespace(fetchval=AsyncMock(return_value=None), execute=AsyncMock())
    assert not await goal_report._post_to_lead(conn, 'goal', 'report')
    conn.execute.assert_not_called()


def row(sid, milestone='m'):
    return dict(session_id=sid, goal_id='goal', milestone_id=milestone, title='막힌 항목',
                updated_at=datetime.now(timezone.utc), failed_links=2)


def setup(monkeypatch, rows, used=0):
    conn = SimpleNamespace(fetchval=AsyncMock(side_effect=[True, used]),
                           fetch=AsyncMock(return_value=rows), execute=AsyncMock(),
                           transaction=lambda: nullcontext())
    pool = SimpleNamespace(acquire=lambda: nullcontext(conn))
    monkeypatch.setattr('app.core.db_pool.get_pool', lambda: pool)
    enqueue = AsyncMock(return_value={'queue_id': 'q', 'created': True})
    monkeypatch.setitem(sys.modules, 'app.services.chat_service',
                        SimpleNamespace(enqueue_next_step_reaction=enqueue))
    monkeypatch.setenv('GOAL_BLOCKED_TRIAGE_ENABLED', 'true')
    monkeypatch.delenv('GOAL_BLOCKED_TRIAGE_MAX_SESSIONS_PER_DAY', raising=False)
    return conn, enqueue


@pytest.mark.asyncio
async def test_one_digest_per_session_and_real_queue(monkeypatch):
    conn, enqueue = setup(monkeypatch, [row('s', 'm1'), row('s', 'm2')])
    assert await goal_report.triage_blocked_milestones() == {'sent': 1}
    enqueue.assert_awaited_once()
    args, kwargs = enqueue.call_args
    assert args[0] == 's'
    assert 'm1' in args[1] and 'm2' in args[1] and 'superseded_by' in args[1]
    assert kwargs['dedupe_key'].startswith('goal_blocked_triage:s:')
    assert 'INSERT INTO chat_messages' not in getsource(goal_report.triage_blocked_milestones)
    assert any('INSERT INTO goal_report_log' in c.args[0] for c in conn.execute.call_args_list)


@pytest.mark.asyncio
async def test_default_daily_cap_ten(monkeypatch):
    _, enqueue = setup(monkeypatch, [row(str(i)) for i in range(15)])
    assert await goal_report.triage_blocked_milestones() == {'sent': 10}
    assert enqueue.await_count == 10


@pytest.mark.asyncio
async def test_cap_counts_previous_cycles(monkeypatch):
    _, enqueue = setup(monkeypatch, [row('s')], used=10)
    assert await goal_report.triage_blocked_milestones() == {'sent': 0}
    enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_same_day_queue_reuse_not_counted(monkeypatch):
    _, enqueue = setup(monkeypatch, [row('s')])
    enqueue.return_value = {'queue_id': 'existing', 'created': False}
    assert await goal_report.triage_blocked_milestones() == {'sent': 0}


@pytest.mark.asyncio
async def test_disabled(monkeypatch):
    _, enqueue = setup(monkeypatch, [row('s')])
    monkeypatch.setenv('GOAL_BLOCKED_TRIAGE_ENABLED', 'false')
    assert await goal_report.triage_blocked_milestones() == {'sent': 0}
    enqueue.assert_not_called()


def test_candidate_pause_recent_links_and_24h_fences():
    sql = goal_report.BLOCKED_TRIAGE_CANDIDATES_SQL
    for part in ('g.paused_at IS NULL', 'FROM owner_pause', "INTERVAL '24 hours'",
                 'l.superseded_by IS NULL', 'q.session_id=s.id', 'q.dedupe_key =',
                 's.tenant_id=g.tenant_id', "m.status='blocked'", 'priority_rank, m.updated_at, m.id'):
        assert part in sql


def test_failed_link_count_includes_only_active_unsuperseded_links():
    sql = goal_report.BLOCKED_TRIAGE_CANDIDATES_SQL
    start = sql.index('(SELECT count(*) FROM goal_task_links l')
    end = sql.index(') AS failed_links', start)
    failed_links_query = sql[start:end]
    assert 'l.superseded_by IS NULL' in failed_links_query
    assert "COALESCE(l.link_state, 'active') = 'active'" in failed_links_query


@pytest.mark.asyncio
async def test_remaining_daily_budget_and_override(monkeypatch):
    _, enqueue = setup(monkeypatch, [row(str(i)) for i in range(4)], used=2)
    monkeypatch.setenv('GOAL_BLOCKED_TRIAGE_MAX_SESSIONS_PER_DAY', '3')
    assert await goal_report.triage_blocked_milestones() == {'sent': 1}
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_parallel_cycle_cannot_send(monkeypatch):
    conn, enqueue = setup(monkeypatch, [row('s')])
    conn.fetchval.side_effect = [False]
    assert await goal_report.triage_blocked_milestones() == {'sent': 0}
    enqueue.assert_not_called()


def test_stage_timeout_and_common_trigger_guard():
    from pathlib import Path
    main = Path('app/main.py').read_text()
    assert 'asyncio.wait_for(triage_blocked_milestones(), _GOAL_STAGE_TIMEOUT)' in main
    chat = Path('app/services/chat_service.py').read_text()
    start = chat.index('async def enqueue_next_step_reaction(')
    assert '_safe_reaction_message(session_id, system_message)' in chat[start:start+1100]
    retry = Path('app/services/goal_retry_exhaust_triage.py').read_text()
    assert 'return await enqueue_next_step_reaction(' in retry


# --- my_milestones / report_goal_events: 닫힌 목표·마일스톤 숨김 (2026-12-02) ---
import re as _re
from unittest.mock import patch as _patch

_CLOSED_G = ('archived', 'cancelled', 'completed')
_CLOSED_M = ('completed', 'archived', 'superseded', 'cancelled', 'done', 'confirmed')


def _fake_my_milestones_pool(data):
    """SQL 의 상태 조건을 문자열에서 읽어 data 행에 적용하는 가짜 풀."""
    captured = {}

    async def fetchrow(sql, *a):
        return {"id": "s1", "role_key": "R", "title": "t"}

    async def fetch(sql, sid, role, include_done):
        captured['sql'] = sql
        g_list = _re.search(r"g\.status NOT IN \(([^)]*)\)", sql).group(1)
        m_list = _re.search(r"m\.status NOT IN \(([^)]*)\)", sql).group(1)
        g_set = set(_re.findall(r"'(\w+)'", g_list))
        m_set = set(_re.findall(r"'(\w+)'", m_list))
        return [r for r in data
                if include_done or (r["gs"] not in g_set and r["status"] not in m_set)]

    return SimpleNamespace(fetchrow=fetchrow, fetch=fetch), captured


def _mrow(mid, gs, status):
    return dict(milestone_id=mid, title=mid, status=status, sequence_order=1,
                completion_criteria='', due_date=None, reported_at=None, review_note='',
                goal_id='g', goal_title='G', project='AADS', i_am_lead=True,
                i_am_owner=True, gs=gs)


async def _run_my_milestones(include_done):
    from app.services.tool_executor import ToolExecutor
    data = [
        _mrow('open_active', 'active', 'in_progress'),
        _mrow('open_in_archived', 'archived', 'in_progress'),
        _mrow('m_completed', 'active', 'completed'),
        _mrow('m_archived', 'active', 'archived'),
        _mrow('m_superseded', 'active', 'superseded'),
    ]
    pool, cap = _fake_my_milestones_pool(data)
    with _patch('app.core.db_pool.get_pool', return_value=pool), \
         _patch('app.services.tool_executor._resolve_bound_chat_session_id', return_value='s1'):
        res = await ToolExecutor()._my_milestones({"include_done": include_done})
    return {m["milestone_id"] for m in res["milestones"]}, cap['sql']


@pytest.mark.asyncio
async def test_my_milestones_hides_open_milestone_of_archived_goal():
    ids, _ = await _run_my_milestones(False)
    assert 'open_in_archived' not in ids and 'open_active' in ids


@pytest.mark.asyncio
async def test_my_milestones_hides_completed_archived_superseded():
    ids, sql = await _run_my_milestones(False)
    assert ids == {'open_active'}
    for st in _CLOSED_M:
        assert f"'{st}'" in sql
    for st in _CLOSED_G:
        assert f"'{st}'" in sql


@pytest.mark.asyncio
async def test_my_milestones_include_done_shows_all():
    ids, _ = await _run_my_milestones(True)
    assert len(ids) == 5


def test_report_goal_events_sql_filters_closed_goal_status():
    src = getsource(goal_report.report_goal_events)
    assert "g.status NOT IN ('archived', 'cancelled')" in src

def _ledger_order(rows, ledger, rank):
    """Python mirror of the SQL ORDER BY: never-sent first, oldest send, rank, id."""
    def key(r):
        last = ledger.get(r['session_id'])
        return (last is not None, last or 0, rank[r['session_id']], r['milestone_id'])
    return sorted(rows, key=key)


def test_triage_sql_orders_unsent_sessions_first():
    sql = goal_report.BLOCKED_TRIAGE_CANDIDATES_SQL
    assert "max(q2.created_at)" in sql and "q2.dedupe_key LIKE 'goal_blocked_triage:%'" in sql
    assert 'ORDER BY last_triage_at ASC NULLS FIRST, priority_rank, m.updated_at, m.id' in sql
    assert 'COALESCE(m.owner_session_id, g.owner_session_id)' in sql


@pytest.mark.asyncio
async def test_unsent_session_selected_before_resent_high_priority(monkeypatch):
    rank = {'old_hi': 0, 'new_lo': 9}
    ordered = _ledger_order([row('old_hi', 'a'), row('new_lo', 'b')], {'old_hi': 5}, rank)
    _, enqueue = setup(monkeypatch, ordered)
    monkeypatch.setenv('GOAL_BLOCKED_TRIAGE_MAX_SESSIONS_PER_DAY', '1')
    assert await goal_report.triage_blocked_milestones() == {'sent': 1}
    assert enqueue.call_args.args[0] == 'new_lo'


@pytest.mark.asyncio
async def test_all_sessions_covered_over_two_days(monkeypatch):
    """15 sessions, cap 10: day 1 sends 10, day 2 (clock +25h) must reach the other 5.

    The fake DB keeps the delivery ledger (session_id, dedupe_key, created_at) written
    by enqueue and applies the SQL WHERE rules (24h window / same-date dedupe_key, with
    the date taken from the real $2 argument). The daily-cap count is computed from the
    ledger by KST day, and the clock is advanced so the cap reopens via the real date
    change. _ledger_order is a Python mirror of the SQL ORDER BY; the real ordering is
    confirmed by the read-only production DB run in item 4 of the task's verification.
    """
    sids = [f's{i:02d}' for i in range(15)]
    rank = {sid: i for i, sid in enumerate(sids)}
    clock = [datetime(2026, 12, 1, 9, 0, tzinfo=goal_report._KST)]
    ledger: list[dict] = []

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0]

    monkeypatch.setattr(goal_report, 'datetime', FakeDT)

    async def fetchval(sql, *args):
        if 'pg_try_advisory_xact_lock' in sql:
            return True
        start = datetime.fromisoformat(args[0]).replace(tzinfo=goal_report._KST)
        end = start + timedelta(days=1)
        return len({e['session_id'] for e in ledger if start <= e['created_at'] < end})

    async def fetch(sql, states, day):
        eligible = []
        for sid in sids:
            sent = [e for e in ledger if e['session_id'] == sid]
            if any(e['created_at'] > clock[0] - timedelta(hours=24) for e in sent):
                continue
            if any(e['dedupe_key'] == f'goal_blocked_triage:{sid}:{day}' for e in sent):
                continue
            eligible.append(row(sid, sid))
        last = {}
        for e in ledger:
            last[e['session_id']] = max(last.get(e['session_id'], 0), e['created_at'].timestamp())
        return _ledger_order(eligible, last, rank)

    async def enqueue(sid, message, dedupe_key, reuse_seconds=0):
        ledger.append(dict(session_id=sid, dedupe_key=dedupe_key, created_at=clock[0]))
        return {'queue_id': 'q', 'created': True}

    conn = SimpleNamespace(fetchval=fetchval, fetch=fetch, execute=AsyncMock(),
                           transaction=lambda: nullcontext())
    monkeypatch.setattr('app.core.db_pool.get_pool',
                        lambda: SimpleNamespace(acquire=lambda: nullcontext(conn)))
    monkeypatch.setitem(sys.modules, 'app.services.chat_service',
                        SimpleNamespace(enqueue_next_step_reaction=enqueue))
    monkeypatch.setenv('GOAL_BLOCKED_TRIAGE_ENABLED', 'true')
    monkeypatch.delenv('GOAL_BLOCKED_TRIAGE_MAX_SESSIONS_PER_DAY', raising=False)

    assert await goal_report.triage_blocked_milestones() == {'sent': 10}
    day1 = {e['session_id'] for e in ledger}
    assert len(day1) == 10
    unseen = set(sids) - day1
    assert len(unseen) == 5

    clock[0] += timedelta(hours=25)  # next KST date; the cap reopens by date change
    assert await goal_report.triage_blocked_milestones() == {'sent': 10}
    day2 = {e['session_id'] for e in ledger[10:]}
    assert unseen <= day2
    assert {e['session_id'] for e in ledger} == set(sids)
    keys = [e['dedupe_key'] for e in ledger]
    assert len(keys) == len(set(keys)) == 20
    assert len({k.rsplit(':', 1)[1] for k in keys}) == 2


@pytest.mark.asyncio
async def test_message_asks_for_response_format(monkeypatch):
    _, enqueue = setup(monkeypatch, [row('s', 'm1')])
    await goal_report.triage_blocked_milestones()
    msg = enqueue.call_args.args[1]
    assert 'id=<앞 8자> 선택=<①~⑤> 결과=<한 줄>' in msg
    assert '① 승인 범위 안 재제출' in msg and '⑤ 대표님 상신' in msg


def _target_session(milestone_owner, goal_owner):
    """Python mirror of the SQL join target: COALESCE(milestone owner, goal owner)."""
    return milestone_owner if milestone_owner is not None else goal_owner


def test_target_session_prefers_milestone_owner_in_sql():
    sql = goal_report.BLOCKED_TRIAGE_CANDIDATES_SQL
    assert 'JOIN chat_sessions s ON s.id=COALESCE(m.owner_session_id, g.owner_session_id)' in sql
    assert 'COALESCE(g.owner_session_id, m.owner_session_id)' not in sql
    for status in ('archived', 'cancelled', 'completed'):
        assert status not in sql
    assert "g.status IN ('active', 'blocked')" in sql


@pytest.mark.asyncio
async def test_milestone_owner_receives_digest(monkeypatch):
    sid = _target_session('ms_owner', 'goal_lead')
    _, enqueue = setup(monkeypatch, [row(sid, 'm1')])
    assert await goal_report.triage_blocked_milestones() == {'sent': 1}
    assert enqueue.call_args.args[0] == 'ms_owner'


@pytest.mark.asyncio
async def test_goal_lead_receives_digest_without_milestone_owner(monkeypatch):
    sid = _target_session(None, 'goal_lead')
    _, enqueue = setup(monkeypatch, [row(sid, 'm1'), row(sid, 'm2')])
    assert await goal_report.triage_blocked_milestones() == {'sent': 1}
    assert enqueue.call_args.args[0] == 'goal_lead'
    assert 'm1' in enqueue.call_args.args[1] and 'm2' in enqueue.call_args.args[1]


@pytest.mark.asyncio
async def test_over_cap_sessions_carry_over_first(monkeypatch):
    """Cap 2 with 3 sessions: day 1 sends s0,s1; day 2 must start with the leftover s2."""
    sids = ['s0', 's1', 's2']
    rank = {s: i for i, s in enumerate(sids)}
    ledger = {}
    conn, enqueue = setup(monkeypatch, [])
    monkeypatch.setenv('GOAL_BLOCKED_TRIAGE_MAX_SESSIONS_PER_DAY', '2')
    conn.fetchval = AsyncMock(side_effect=[True, 0, True, 0])

    async def fetch(sql, states, day):
        return _ledger_order([row(s, s) for s in sids], ledger, rank)
    conn.fetch = fetch

    async def rec(sid, message, dedupe_key, reuse_seconds=0):
        ledger[sid] = len(ledger) + 1
        return {'queue_id': 'q', 'created': True}
    enqueue.side_effect = rec
    assert await goal_report.triage_blocked_milestones() == {'sent': 2}
    assert [c.args[0] for c in enqueue.call_args_list] == ['s0', 's1']
    enqueue.reset_mock(side_effect=False)
    enqueue.side_effect = rec
    assert await goal_report.triage_blocked_milestones() == {'sent': 2}
    assert enqueue.call_args_list[0].args[0] == 's2'
