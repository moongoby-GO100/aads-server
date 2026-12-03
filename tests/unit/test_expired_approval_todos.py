"""만료 승인 → 요청 세션 [P1] TODO 동기화 테스트 (메모리 안의 가짜 Connection).

가짜 DB 는 SQL 필터를 최소한만 흉내 낸다 — 기간(파라미터)·결정 종류까지만이다.
requested_by 정규식, 세션 일치, 작업키 일치, 시각 비교는 흉내 내지 않아서 Python 판정이 틀리면 드러난다.
"""
import asyncio
import copy
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.services import expired_approval_todos as mod

REPO = Path(__file__).resolve().parents[2]
NOW = datetime.now(timezone.utc)
AUTO = object()
HOUR = timedelta(hours=1)


class Db:
    def __init__(self, *sessions):
        self.sessions = {str(s) for s in sessions}
        self.approvals = []
        self.todos = []
        self.flag = None          # None = 행 없음, True/False = enabled
        self.flag_error = False
        self.lock_ok = True
        self.locked = False
        self.inserts = 0
        self.updates = 0
        self.queries = {}
        self.seq = 0

    @property
    def writes(self):
        return self.inserts + self.updates

    def _count(self, name):
        self.queries[name] = self.queries.get(name, 0) + 1

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def fetchval(self, sql, *args):
        assert 'pg_try_advisory_xact_lock' in sql and "hashtext('expired_approval_todos')" in sql
        self.locked = self.lock_ok
        return self.lock_ok

    async def fetchrow(self, sql, *args):
        if 'feature_flags' in sql:
            assert args == ('expired_approval_todos',)
            if self.flag_error:
                raise RuntimeError('relation "feature_flags" does not exist')
            return None if self.flag is None else {'enabled': self.flag}
        # runner_todo_sync._save 의 (세션, key, value) 조회
        sid, key, value = args
        return next((copy.deepcopy(t) for t in self.todos if str(t['session_id']) == str(sid)
                     and t['metadata'].get(key) == value), None)

    async def fetch(self, sql, *args):
        if 'FROM agent_permission_requests' in sql and 'id = ANY($1::uuid[])' in sql:
            # 이월 멤버 조회 — 기간 하한·LIMIT 은 SQL 에 없으니 흉내도 없다(있으면 아래 단언이 SQL 을 잡는다)
            self._count('carried')
            ids, reason = args
            assert isinstance(ids, list) and "decision = 'expired'" in sql
            for s in ids:  # Postgres 의 ::uuid[] 캐스트는 UUID 가 아닌 문자열이 하나라도 있으면 쿼리 전체를 실패시킨다
                if str(UUID(s)) != s:
                    raise ValueError(f'invalid input syntax for type uuid: "{s}"')
            rows = [r for r in self.approvals if str(r['id']) in ids and r['decision'] == 'expired'
                    and r['reason'] == reason]
            rows.sort(key=lambda r: (r['decided_at'], str(r['id'])), reverse=True)
            return [copy.deepcopy(r) for r in rows]
        if 'FROM agent_permission_requests' in sql and "decision = 'expired'" in sql:
            self._count('candidates')
            reason, cutoff = args
            rows = [r for r in self.approvals if r['decision'] == 'expired' and r['reason'] == reason
                    and r['decided_at'] is not None and r['decided_at'] >= cutoff
                    and ("gate_source <> 'goal_workflow'" not in sql or r['gate_source'] != 'goal_workflow')]
            rows.sort(key=lambda r: (r['decided_at'], str(r['id'])), reverse=True)
            limit = re.search(r'\bLIMIT\s+(\d+)', sql, re.I)  # SQL 에 LIMIT 이 있으면 실제처럼 자른다
            if limit:
                rows = rows[:int(limit.group(1))]
            return [copy.deepcopy(r) for r in rows]
        if 'FROM agent_permission_requests' in sql and "decision IN ('approved'" in sql:
            self._count('resolved')
            sids, since = args
            assert isinstance(sids, list) and all(s == s.lower() for s in sids)
            rows = [r for r in self.approvals if r['decision'] in ('approved', 'rejected', 'notified')
                    and r['created_at'] > since]
            rows.sort(key=lambda r: (r['created_at'], str(r['id'])))
            return [copy.deepcopy(r) for r in rows]
        if 'FROM chat_sessions' in sql:
            self._count('sessions')
            assert isinstance(args[0], list)
            for s in args[0]:  # Postgres 의 ::uuid[] 캐스트는 하이픈 위치가 어긋난 문자열을 거부하고, 쿼리 전체가 실패한다
                if str(UUID(s)) != s:
                    raise ValueError(f'invalid input syntax for type uuid: "{s}"')
            return [{'id': UUID(s)} for s in args[0] if s in self.sessions]
        if 'FROM chat_todo_items' in sql:
            self._count('todos')
            source, ids = args
            return [copy.deepcopy(t) for t in self.todos if t['source'] == source
                    and (t['status'] in ('pending', 'in_progress') or t['metadata'].get('approval_id') in ids)]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        assert self.locked, '잠금 없이 쓰기'
        if sql.startswith('INSERT'):
            sid, title, status, source, meta = args
            self.seq += 1
            self.todos.append(dict(id=uuid4(), session_id=sid, title=title, status=status, source=source,
                                   metadata=json.loads(meta), updated_at=NOW,
                                   created_at=NOW + timedelta(microseconds=self.seq)))
            self.inserts += 1
        elif sql.startswith('UPDATE'):
            tid, title, status, meta = args
            row = next(r for r in self.todos if r['id'] == tid)
            row.update(title=title, status=status, metadata=json.loads(meta), updated_at=NOW)
            self.updates += 1
        else:
            raise AssertionError(sql)

    # --- 헬퍼 ---------------------------------------------------------------
    def expire(self, sid, *, key=AUTO, risk='high', ago=HOUR, summary='운영 배포 승인 요청\n둘째 줄',
               **over):
        row = dict(id=uuid4(), requested_by=sid if sid is None else str(sid), work_key=f'wk-{uuid4().hex[:8]}' if key is AUTO else key,
                   action_summary=summary, risk_level=risk, gate_source='next_step', decision='expired',
                   reason='expired_without_decision', decided_at=NOW - ago,
                   created_at=NOW - ago - timedelta(minutes=10))
        row.update(over)
        self.approvals.append(row)
        return row

    def decide(self, expired_row, decision='approved', *, gap=timedelta(minutes=1), **over):
        row = dict(expired_row, id=uuid4(), decision=decision, reason='', decided_at=None,
                   created_at=expired_row['decided_at'] + gap)
        row.update(over)
        self.approvals.append(row)
        return row

    def open_todos(self, sid=None):
        return [t for t in self.todos if t['status'] in ('pending', 'in_progress')
                and (sid is None or str(t['session_id']) == str(sid))]

    def todo_of(self, row):
        return next(t for t in self.todos if t['metadata'].get('approval_id') == str(row['id']))


def aid(row):
    return str(row['id'])


@pytest.fixture
def sid():
    return str(uuid4())


@pytest.fixture
def sid2():
    return str(uuid4())


@pytest.fixture
def db(monkeypatch, sid, sid2):
    db = Db(sid, sid2)
    monkeypatch.setattr(mod, 'get_pool', lambda: db)
    return db


def go(**kw):
    return asyncio.run(mod.sync_expired_approval_todos(**kw))


# --- a) 기본 생성과 멱등 -------------------------------------------------------

def test_critical_expiry_becomes_pending_p1_todo_once(db, sid, sid2):
    crit = db.expire(sid, risk='critical', key='wk-a')
    db.expire(sid2, risk='medium', key='wk-b', ago=2 * HOUR)  # 다른 세션은 그 세션에만
    first = go()
    assert first == {'enabled': True, 'candidates': 2, 'carried': 0, 'created': 2, 'resolved': 0,
                     'superseded': 0, 'capped': 0}
    todos = [t for t in db.todos if str(t['session_id']) == sid]
    assert len(todos) == 1 and len(db.todos) == 2
    todo = todos[0]
    assert todo['status'] == 'pending' and todo['source'] == 'expired_approval'
    assert todo['title'].startswith('[P1] 만료 승인 재판단:')
    assert '운영 배포 승인 요청' in todo['title'] and '둘째 줄' not in todo['title']
    assert todo['title'].endswith(f'({aid(crit)[:8]})')
    meta = todo['metadata']
    assert meta['priority'] == 'P1' and meta['kind'] == 'expired_approval'
    assert meta['approval_id'] == aid(crit)
    assert meta['risk_level'] == 'critical' and meta['gate_source'] == 'next_step'
    assert meta['work_key'] == 'wk-a' and meta['expired_at'] == crit['decided_at'].isoformat()
    assert meta['reason'] == '결정 없이 만료됨 — 아직 필요하면 다시 요청하고, 필요 없으면 건너뜀 처리'
    # 두 번째 실행: 중복 생성 0, UPDATE 0
    writes = db.writes
    second = go()
    assert (second['created'], second['resolved'], second['superseded'], second['capped']) == (0, 0, 0, 0)
    assert db.writes == writes and db.updates == 0 and len(db.todos) == 2


def test_title_is_cut_to_60_chars_and_handles_empty_summary(db, sid):
    long_row = db.expire(sid, summary='가' * 100)
    empty_row = db.expire(sid, summary='', ago=2 * HOUR)
    go()
    assert db.todo_of(long_row)['title'] == f"[P1] 만료 승인 재판단: {'가' * 60} ({aid(long_row)[:8]})"
    assert '(요약 없음)' in db.todo_of(empty_row)['title']


def test_human_edits_to_open_todo_are_not_overwritten(db, sid):
    db.expire(sid)
    go()
    db.todos[0]['title'] = '내가 바꾼 제목'
    db.todos[0]['status'] = 'in_progress'
    writes = db.writes
    go()
    assert db.writes == writes
    assert db.todos[0]['title'] == '내가 바꾼 제목' and db.todos[0]['status'] == 'in_progress'


# --- b) 만료 뒤 같은 세션·작업키로 결정이 난 경우 -----------------------------------

def test_resolved_before_first_sync_creates_nothing(db, sid, sid2):
    row = db.expire(sid, key='wk-a')
    db.decide(row, 'approved')
    result = go()
    assert db.todos == [] and result['created'] == 0 and result['resolved'] == 0


def test_open_todo_is_completed_when_approved_later(db, sid):
    row = db.expire(sid, key='wk-a')
    go()
    assert db.todo_of(row)['status'] == 'pending'
    approved = db.decide(row, 'approved')
    result = go()
    todo = db.todo_of(row)
    assert todo['status'] == 'completed' and result['resolved'] == 1
    assert todo['metadata']['reason'] == f'만료 뒤 다시 결정됨: {aid(approved)[:8]}'
    assert todo['metadata']['audit'][-1]['to'] == 'completed'
    writes = db.writes
    go()
    assert db.writes == writes  # 닫힌 뒤 다시 쓰지 않는다


@pytest.mark.parametrize('decision', ['rejected', 'notified'])
def test_rejected_and_notified_also_resolve(db, sid, decision):
    row = db.expire(sid, key='wk-a')
    go()
    db.decide(row, decision)
    go()
    assert db.todo_of(row)['status'] == 'completed'


def test_unrelated_decisions_do_not_resolve(db, sid, sid2):
    row = db.expire(sid, key='wk-a')
    db.decide(row, 'approved', requested_by=sid2)                              # 다른 세션
    db.decide(row, 'approved', work_key='wk-other')                            # 다른 작업키
    db.expire(sid2, key='wk-z', ago=5 * HOUR)  # 더 오래된 만료가 있어 조회 하한이 내려간다 — 시각 비교는 Python 몫
    db.decide(row, 'approved', gap=-timedelta(minutes=5))                      # 만료보다 앞서 만든 결정
    db.decide(row, 'pending')                                                  # 결정 아님
    go()
    assert db.todo_of(row)['status'] == 'pending'
    # 같은 세션·같은 작업키의 대문자 requested_by 는 같은 세션으로 본다
    db.decide(row, 'approved', requested_by=sid.upper())
    go()
    assert db.todo_of(row)['status'] == 'completed'


# --- c) 사람이 닫은 TODO 는 다시 열지 않는다 ----------------------------------------

@pytest.mark.parametrize('terminal', ['skipped', 'completed'])
def test_human_closed_todo_is_not_reopened(db, sid, terminal):
    db.expire(sid)
    go()
    db.todos[0]['status'] = terminal
    writes = db.writes
    result = go()
    assert db.todos[0]['status'] == terminal and len(db.todos) == 1
    assert db.writes == writes and result['created'] == 0


def test_human_closed_todo_is_not_rewritten_by_later_resolution(db, sid):
    row = db.expire(sid, key='wk-a')
    go()
    db.todos[0]['status'] = 'skipped'
    db.decide(row, 'approved')
    writes = db.writes
    result = go()
    assert db.todos[0]['status'] == 'skipped' and db.writes == writes and result['resolved'] == 0


# --- d) 세션 상한 -------------------------------------------------------------

def test_session_cap_keeps_critical_first_then_recent(db, sid, sid2):
    crit = [db.expire(sid, risk='critical', ago=10 * HOUR), db.expire(sid, risk='critical', ago=9 * HOUR)]
    other = [db.expire(sid, risk='high', ago=n * HOUR) for n in (1, 2, 3, 4, 5)]
    db.expire(sid2, risk='high')  # 상한은 세션별이다
    first = go()
    assert first['created'] == 6 and first['capped'] == 2 and first['candidates'] == 8
    chosen = {t['metadata']['approval_id'] for t in db.open_todos(sid)}
    assert len(db.open_todos(sid)) == 5
    assert chosen == {aid(r) for r in crit + other[:3]}
    assert len(db.open_todos(sid2)) == 1
    writes = db.writes
    second = go()
    assert second['created'] == 0 and second['capped'] == 2 and db.writes == writes


def test_per_session_cap_is_a_parameter(db, sid):
    for n in range(1, 5):
        db.expire(sid, ago=n * HOUR)
    result = go(per_session_cap=2)
    assert len(db.open_todos(sid)) == 2 and result['capped'] == 2


# --- e) UUID 가 아니거나 세션이 없는 요청자 ----------------------------------------

def test_non_uuid_and_unknown_sessions_are_skipped(db, sid):
    db.expire('not-a-session-id')
    db.expire('x' * 36)                      # 길이만 36 (SQL 정규식도 못 거른다)
    db.expire('----' + 'a' * 32)             # uuid.UUID 는 받아 주지만 PG ::uuid[] 는 거부 — 정규형만 조회에 넘겨야 한다
    db.expire('')
    db.expire(None)
    db.expire(str(uuid4()))                  # 형식은 맞지만 chat_sessions 에 없다
    ok = db.expire(sid.upper())              # 대문자 UUID 는 소문자 세션으로 처리한다
    result = go()
    assert result['candidates'] == 1 and result['created'] == 1
    assert len(db.todos) == 1 and str(db.todos[0]['session_id']) == sid
    assert db.todos[0]['metadata']['approval_id'] == aid(ok)
    assert db.queries['sessions'] == 1  # 세션 확인은 사이클당 1회 일괄 조회


def test_nothing_to_do_without_valid_candidates(db):
    db.expire('not-a-session-id')
    assert go()['candidates'] == 0
    assert db.queries.get('sessions', 0) == 0 and db.writes == 0


# --- f) lookback --------------------------------------------------------------

def test_expiry_outside_lookback_is_ignored(db, sid):
    old = db.expire(sid, ago=timedelta(days=15))
    recent = db.expire(sid, ago=timedelta(days=13))
    go()
    assert [t['metadata']['approval_id'] for t in db.todos] == [aid(recent)]
    go(lookback_days=20)
    assert {t['metadata']['approval_id'] for t in db.todos} == {aid(recent), aid(old)}


def test_goal_workflow_cards_are_excluded_by_the_query(db, sid):
    db.expire(sid, gate_source='goal_workflow')
    assert go()['candidates'] == 0 and db.todos == []


# --- g) 스위치와 잠금 ----------------------------------------------------------

def test_flag_disabled_writes_nothing(db, sid):
    db.expire(sid)
    db.flag = False
    assert go() == {'enabled': False}
    assert db.writes == 0 and db.queries == {}


def test_flag_row_enabled_runs(db, sid):
    db.expire(sid)
    db.flag = True
    assert go()['created'] == 1


def test_flag_lookup_failure_skips_the_cycle(db, sid):
    db.expire(sid)
    db.flag_error = True
    result = go()
    assert result['skipped'] == 'flag_lookup_failed' and not result['enabled']
    assert db.writes == 0 and db.queries == {}


def test_lock_not_acquired_writes_nothing(db, sid):
    db.expire(sid)
    db.lock_ok = False
    result = go()
    assert result['skipped'] == 'lock_busy' and result['created'] == 0
    assert db.writes == 0 and db.queries == {}


# --- h) 스케줄러 등록 -----------------------------------------------------------

def test_main_registers_the_job_after_runner_todo_sync():
    src = (REPO / 'app/main.py').read_text(encoding='utf-8')
    assert 'id="expired_approval_todos"' in src
    assert 'from app.services.expired_approval_todos import sync_expired_approval_todos' in src
    assert src.index('id="runner_todo_sync"') < src.index('id="expired_approval_todos"')
    block = src[src.index('scheduler.add_job(sync_expired_approval_todos'):]
    block = block[:block.index(')') + 1]
    assert 'minutes=5' in block and 'max_instances=1' in block and 'coalesce=True' in block


# --- i) 같은 작업이 다시 만료되면 이전 TODO 를 정리한다 ---------------------------------

def test_reexpiry_closes_previous_todo_and_final_decision_closes_all(db, sid):
    a = db.expire(sid, key='wk-same', ago=3 * HOUR)
    go()
    assert db.todo_of(a)['status'] == 'pending'
    b = db.expire(sid, key='wk-same', ago=1 * HOUR)
    result = go()
    assert result['superseded'] == 1 and result['created'] == 1
    todo_a, todo_b = db.todo_of(a), db.todo_of(b)
    assert todo_a['status'] == 'completed'
    assert todo_a['metadata']['reason'] == f'같은 작업이 다시 만료됨: {aid(b)[:8]}'
    assert todo_b['status'] == 'pending'
    approved = db.decide(b, 'approved')
    result = go()
    assert result['resolved'] == 1 and db.todo_of(b)['status'] == 'completed'
    assert db.todo_of(b)['metadata']['reason'] == f'만료 뒤 다시 결정됨: {aid(approved)[:8]}'
    assert db.open_todos(sid) == []
    writes = db.writes
    go()
    assert db.writes == writes


def test_resolution_closes_every_open_todo_of_the_group(db, sid):
    a = db.expire(sid, key='wk-same', ago=3 * HOUR)
    b = db.expire(sid, key='wk-same', ago=1 * HOUR)
    # 옛 사이클의 흔적: 대체된 a 와 대표 b 모두 열린 TODO 가 있다.
    for row, status in ((a, 'in_progress'), (b, 'pending')):
        db.todos.append(dict(id=uuid4(), session_id=UUID(sid), title='옛 TODO', status=status,
                             source='expired_approval', updated_at=NOW, created_at=NOW,
                             metadata={'approval_id': aid(row), 'kind': 'expired_approval'}))
    approved = db.decide(b, 'approved')
    result = go()
    assert result['resolved'] == 2 and result['superseded'] == 0 and result['created'] == 0
    assert db.open_todos(sid) == []
    for row in (a, b):
        assert db.todo_of(row)['metadata']['reason'] == f'만료 뒤 다시 결정됨: {aid(approved)[:8]}'


# --- j) 3회 만료 (운영 실측 형태) -------------------------------------------------

@pytest.mark.parametrize('incremental', [True, False])
def test_three_expiries_of_one_work_leave_exactly_one_open_todo(db, sid, incremental):
    rows = []
    for ago in (30 * HOUR, 20 * HOUR, 10 * HOUR):
        rows.append(db.expire(sid, key='09a11e39:next_step:3c554d4', ago=ago))
        if incremental:
            go()
    result = go()
    assert len(db.open_todos(sid)) == 1
    assert db.open_todos(sid)[0]['metadata']['approval_id'] == aid(rows[-1])
    if incremental:
        assert [db.todo_of(r)['status'] for r in rows] == ['completed', 'completed', 'pending']
    else:
        assert len(db.todos) == 1  # 처음부터 묶였으면 이전 만료의 TODO 는 아예 만들지 않는다
    writes = db.writes
    go()
    assert db.writes == writes and result['capped'] == 0


# --- k) 빈 작업키는 서로 합치지 않는다 -------------------------------------------------

@pytest.mark.parametrize('keys', [('', '  '), ('', None), (None, None)])
def test_blank_work_keys_stay_separate_and_never_resolve(db, sid, keys):
    first = db.expire(sid, key=keys[0], ago=3 * HOUR)
    second = db.expire(sid, key=keys[1], ago=1 * HOUR)
    result = go()
    assert result['created'] == 2 and result['superseded'] == 0
    assert db.todo_of(first)['status'] == 'pending' and db.todo_of(second)['status'] == 'pending'
    db.decide(second, 'approved', work_key='')
    db.decide(second, 'approved', work_key='  ')
    db.decide(second, 'approved', work_key=None)
    result = go()
    assert result['resolved'] == 0 and len(db.open_todos(sid)) == 2


# --- l) 후보 조회에 상한이 없다 --------------------------------------------------------

def test_candidate_query_has_no_limit_and_old_critical_is_processed(db, sid):
    assert not re.search(r'\bLIMIT\b', Path(mod.__file__).read_text(encoding='utf-8'), re.I)
    assert not re.search(r'\bLIMIT\b', mod._CANDIDATE_SQL, re.I)
    oldest = db.expire(sid, risk='critical', ago=timedelta(days=13))
    for n in range(6000):
        db.expire(sid, risk='high', ago=timedelta(minutes=1 + n))
    result = go()
    assert result['candidates'] == 6001 and db.queries['candidates'] == 1
    assert db.todo_of(oldest)['status'] == 'pending'
    assert len(db.open_todos(sid)) == 5 and result['capped'] == 5996


# --- m) 닫은 뒤에 상한을 센다 -------------------------------------------------------------

def test_superseded_todos_free_session_cap_slots(db, sid):
    firsts = [db.expire(sid, key=f'wk-{n}', ago=(10 + n) * HOUR) for n in range(5)]
    go()
    assert len(db.open_todos(sid)) == 5
    newer = db.expire(sid, key='wk-0', ago=HOUR)  # 한 작업이 다시 만료됐다
    result = go()
    assert result['superseded'] == 1 and result['created'] == 1 and result['capped'] == 0
    assert db.todo_of(firsts[0])['status'] == 'completed'
    assert db.todo_of(newer)['status'] == 'pending'
    assert len(db.open_todos(sid)) == 5


def test_resolved_todos_free_session_cap_slots(db, sid):
    firsts = [db.expire(sid, key=f'wk-{n}', ago=(10 + n) * HOUR) for n in range(5)]
    go()
    db.decide(firsts[0], 'approved')
    db.decide(firsts[1], 'approved', gap=-timedelta(minutes=5))  # 만료보다 앞선 결정은 해결이 아니다
    fresh = db.expire(sid, key='wk-new', ago=HOUR)
    result = go()
    assert result['resolved'] == 1 and result['created'] == 1 and result['capped'] == 0
    assert db.todo_of(firsts[1])['status'] == 'pending'
    assert db.todo_of(fresh)['status'] == 'pending' and len(db.open_todos(sid)) == 5


# --- n~s) lookback 밖 승인에 매달린 열린 TODO (이월 멤버) -----------------------------------
#
# lookback 은 '새로 TODO 를 만들 후보'의 범위일 뿐이다. 옛 승인에 열린 TODO 가 남아 있으면 그 승인도 그룹의
# 멤버다. 옛 TODO 는 go(lookback_days=30) 로 실제 경로를 따라 만든 뒤, 기본 lookback(14일)으로 다시 돌린다.

OLD = timedelta(days=20)


def old_open_todo(db, sid, *, key='wk-same', ago=OLD):
    """lookback(14일) 밖에서 만료돼 열린 TODO 를 가진 승인 — 넓은 lookback 으로 한 번 돌려 TODO 를 만든다."""
    row = db.expire(sid, key=key, ago=ago)
    go(lookback_days=30)
    assert db.todo_of(row)['status'] == 'pending'
    return row


def test_carried_member_is_superseded_by_a_new_expiry_of_the_same_work(db, sid):  # n
    a = old_open_todo(db, sid)
    assert 'carried' not in db.queries  # 첫 사이클은 전부 lookback 안 — 이월 조회가 없다
    b = db.expire(sid, key='wk-same', ago=HOUR)
    result = go()
    assert (result['candidates'], result['carried']) == (1, 1)
    assert (result['superseded'], result['created'], result['resolved'], result['capped']) == (1, 1, 0, 0)
    todo_a, todo_b = db.todo_of(a), db.todo_of(b)
    assert todo_a['status'] == 'completed'
    assert todo_a['metadata']['reason'] == f'같은 작업이 다시 만료됨: {aid(b)[:8]}'
    assert todo_b['status'] == 'pending'
    assert db.open_todos(sid) == [todo_b] and len(db.open_todos(sid)) == 1
    writes = db.writes
    again = go()
    assert db.writes == writes and again['carried'] == 0  # 닫힌 뒤에는 이월 대상이 아니다


def test_carried_member_is_resolved_by_a_later_decision_even_with_zero_lookback_candidates(db, sid):  # o
    a = old_open_todo(db, sid)
    approved = db.decide(a, 'approved')
    result = go()
    assert result['candidates'] == 0 and result['carried'] == 1  # 조기 반환 회귀 방지 — 후보 0건이어도 돈다
    assert (result['resolved'], result['superseded'], result['created']) == (1, 0, 0)
    todo_a = db.todo_of(a)
    assert todo_a['status'] == 'completed'
    assert todo_a['metadata']['reason'] == f'만료 뒤 다시 결정됨: {aid(approved)[:8]}'
    assert db.open_todos(sid) == []
    writes = db.writes
    go()
    assert db.writes == writes


def test_carried_member_alone_causes_no_write_and_no_recreation(db, sid):  # p
    a = old_open_todo(db, sid)
    todos_before = copy.deepcopy(db.todos)
    writes = db.writes
    result = go()
    assert result['candidates'] == 0 and result['carried'] == 1
    assert (result['created'], result['resolved'], result['superseded'], result['capped']) == (0, 0, 0, 0)
    assert db.writes == writes and db.todos == todos_before and db.todo_of(a)['status'] == 'pending'
    assert db.queries['carried'] == 1  # 이월 조회는 사이클당 1회 — 첫 사이클(넓은 lookback)에는 없었다


def test_carried_closing_frees_a_slot_in_a_full_session(db, sid):  # q
    a = old_open_todo(db, sid)
    for n in range(4):
        db.expire(sid, key=f'wk-{n}', ago=(2 + n) * HOUR)
    go(lookback_days=30)
    assert len(db.open_todos(sid)) == 5
    b = db.expire(sid, key='wk-same', ago=HOUR)
    result = go()
    assert result['carried'] == 1 and result['superseded'] == 1 and result['created'] == 1
    assert result['capped'] == 0
    assert db.todo_of(a)['status'] == 'completed' and db.todo_of(b)['status'] == 'pending'
    assert len(db.open_todos(sid)) == 5


def test_non_uuid_approval_ids_in_open_todos_do_not_break_the_cycle(db, sid):  # r
    a = old_open_todo(db, sid, key='wk-a')
    for junk in ('not-a-uuid', '----' + 'a' * 32, 'x' * 36):  # 건너뛴 TODO 도 세션 상한(5)을 차지한다 — 4건까지만
        db.todos.append(dict(id=uuid4(), session_id=UUID(sid), title='손으로 만든 TODO', status='pending',
                             source='expired_approval', updated_at=NOW, created_at=NOW,
                             metadata={'approval_id': junk, 'kind': 'expired_approval'}))
    db.todos.append(dict(id=uuid4(), session_id=UUID(sid), title='approval_id 없음', status='in_progress',
                         source='expired_approval', updated_at=NOW, created_at=NOW, metadata={}))
    fresh = db.expire(sid, key='wk-b', ago=HOUR)
    approved = db.decide(a, 'approved')
    result = go()  # ::uuid[] 캐스트가 한 번이라도 잘못된 값을 받으면 가짜 DB 가 ValueError 를 던진다
    assert result['carried'] == 1 and result['resolved'] == 1 and result['created'] == 1
    assert db.todo_of(a)['metadata']['reason'] == f'만료 뒤 다시 결정됨: {aid(approved)[:8]}'
    assert db.todo_of(fresh)['status'] == 'pending'
    junk_open = [t for t in db.open_todos(sid) if t['metadata'].get('approval_id') != aid(fresh)]
    assert len(junk_open) == 4 and all(t['status'] != 'completed' for t in junk_open)  # 건너뛴 TODO 는 건드리지 않는다
    assert db.queries['carried'] == 1


def test_carried_blank_work_key_is_never_merged_with_other_approvals(db, sid):  # s
    blank = [old_open_todo(db, sid, key='', ago=OLD), old_open_todo(db, sid, key=None, ago=OLD + 5 * HOUR)]
    fresh = db.expire(sid, key='', ago=HOUR)
    result = go()
    assert result['carried'] == 2 and result['created'] == 1
    assert (result['superseded'], result['resolved']) == (0, 0)
    for row in blank:
        assert db.todo_of(row)['status'] == 'pending'
    assert db.todo_of(fresh)['status'] == 'pending' and len(db.open_todos(sid)) == 3
    for row in (fresh, *blank):  # 빈 작업키의 결정은 어떤 승인도 해결하지 못한다
        for key in ('', '  ', None):
            db.decide(row, 'approved', work_key=key)
    result = go()
    assert result['resolved'] == 0 and len(db.open_todos(sid)) == 3


def test_carried_query_is_unbounded_and_only_loaded_for_open_todos(db, sid):
    assert not re.search(r'\bLIMIT\b', mod._CARRIED_SQL, re.I)
    assert 'decided_at >=' not in mod._CARRIED_SQL and 'decided_at >' not in mod._CARRIED_SQL
    assert 'gate_source' not in mod._CARRIED_SQL.split('WHERE')[1]
    # 이월 대상은 열린 TODO 뿐 — 닫힌(사람이 건너뜀 처리한) 옛 TODO 의 승인은 불러오지 않는다
    a = old_open_todo(db, sid)
    db.todo_of(a)['status'] = 'skipped'
    db.expire(sid, ago=HOUR)
    result = go()
    assert result['carried'] == 0 and 'carried' not in db.queries
    assert db.todo_of(a)['status'] == 'skipped'


def test_carried_member_whose_session_is_gone_is_ignored(db, sid):
    a = old_open_todo(db, sid)
    db.sessions.discard(sid)
    result = go()
    assert result['carried'] == 0 and db.todo_of(a)['status'] == 'pending'
