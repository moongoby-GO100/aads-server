"""Transactional tests execute the backfill and restore paths against a rollback-capable adapter."""
import asyncio
import copy
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location('backfill_card_changeset_decisions',
    Path(__file__).resolve().parents[2] / 'scripts/backfill_card_changeset_decisions.py')
bf = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bf
spec.loader.exec_module(bf)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class Transaction:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        self.backup = copy.deepcopy((self.conn.sets, self.conn.routes, self.conn.decisions, self.conn.events))
        return self

    async def __aexit__(self, typ, value, tb):
        if typ:
            self.conn.sets, self.conn.routes, self.conn.decisions, self.conn.events = self.backup


class Conn:
    def __init__(self):
        self.sets, self.routes, self.decisions, self.events, self.cards = {}, {}, [], [], {}
        self.fail_route = None

    def add(self, name, count):
        self.sets[name] = {'id': name, 'state': 'pending', 'decided_by': None,
                           'decided_at': None, 'updated_at': NOW, 'requested_by': 'requester'}
        candidates = []
        for index in range(count):
            route = f'{name}-{index}'
            card = f'card-{route}'
            self.routes[route] = {'id': route, 'change_set_id': name, 'state': 'pending',
                                  'decided_at': None, 'approval_request_id': card}
            self.cards[card] = {'decision': 'approved', 'decided_by': route, 'decided_at': NOW,
                                'expires_at': NOW, 'gate_source': 'goal_workflow'}
            candidates.append({'tenant_id': 'tenant', 'change_set_id': name, 'project': 'AADS',
                'card_id': card, 'route_id': route, 'required_role': 'ceo',
                'card_decided_by': route, 'card_decided_at': NOW, 'card_expires_at': NOW,
                'card_decision': 'approved', 'route_state': 'pending'})
        return candidates

    def transaction(self, **kwargs):
        return Transaction(self)

    async def fetchrow(self, sql, *args):
        if sql == bf.CHANGE_SET_LOCK_SQL:
            return copy.deepcopy(self.sets.get(args[0]))
        if sql == bf.CARD_LOCK_SQL:
            return copy.deepcopy(self.cards.get(args[1]))
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if sql in (bf.ALL_ROUTES_SQL, bf.PREVIEW_ROUTES_SQL):
            return copy.deepcopy(sorted((v for v in self.routes.values() if v['change_set_id'] == args[1]), key=lambda x: x['id']))
        if sql == bf.ALL_DECISIONS_SQL:
            return copy.deepcopy(sorted((v for v in self.decisions if v['change_set_id'] == args[1]), key=lambda x: x['id']))
        if sql == bf.RUN_EVENTS_SQL:
            return copy.deepcopy([e for e in self.events if e['event_type'] in args[1]
                                  and e['payload']['backfill_run_id'] == args[2]])
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if 'set_config' in sql:
            return 'SELECT 1'
        if 'INSERT INTO work_item_events' in sql:
            self.events.append({'change_set_id': args[2], 'project': args[1],
                                'event_type': args[3], 'payload': json.loads(args[4])})
            return 'INSERT 0 1'
        if 'UPDATE work_item_change_set_approval_routes' in sql:
            row = self.routes[args[1]]
            row.update(state=args[2], decided_at=args[3])
            return 'UPDATE 1'
        if 'UPDATE work_item_change_sets' in sql:
            row = self.sets[args[1]]
            row.update(state=args[2], decided_by=args[3], decided_at=args[4], updated_at=args[5])
            return 'UPDATE 1'
        raise AssertionError(sql)


@pytest.fixture
def harness(monkeypatch):
    conn = Conn()
    candidates = []
    async def find(*args, **kwargs):
        return candidates, []
    async def resolve(conn, cand, cache, attestation):
        if cand['card_decided_by'] == 'bad-actor':
            raise RuntimeError('actor unavailable')
        return SimpleNamespace(user_id=cand['card_decided_by'],
                               session_id=cand.get('session_id', cand['route_id'])), None
    async def decide(conn, *, change_set_id, actor, approval_request_id, **kwargs):
        route = next(r for r in conn.routes.values() if r['approval_request_id'] == approval_request_id)
        if any(d['change_set_id'] == change_set_id and d['actor_session_id'] == actor.session_id
               for d in conn.decisions):
            raise ValueError('approval_route_not_found')
        if route['id'] == conn.fail_route:
            raise RuntimeError('decision failure')
        route.update(state='approved', decided_at=NOW)
        conn.decisions.append({'id': f'decision-{route["id"]}', 'route_id': route['id'],
                               'change_set_id': change_set_id, 'actor_session_id': actor.session_id})
        row = conn.sets[change_set_id]
        row.update(state='approved' if all(r['state'] == 'approved' for r in conn.routes.values()
                                          if r['change_set_id'] == change_set_id) else 'pending',
                   decided_by=actor.session_id, decided_at=NOW, updated_at=NOW)
        return row
    monkeypatch.setattr(bf, 'find_candidates', find)
    monkeypatch.setattr(bf, 'resolve_decider_actor', resolve)
    monkeypatch.setattr(bf, 'decide_change_set', decide)
    return conn, candidates


def run(coro):
    return asyncio.run(coro)


def apply(conn):
    return run(bf.run_backfill(conn, tenant_id='tenant', apply=True))


def restore(conn, run_id, **kw):
    return run(bf.restore_run(conn, tenant_id='tenant', run_id=run_id, **kw))


@pytest.mark.parametrize('count', [1, 2], ids=['a-single-route', 'b-two-routes'])
def test_restore_all_routes_and_change_set(harness, count):
    conn, candidates = harness
    candidates.extend(conn.add('cs', count))
    before = copy.deepcopy((conn.sets, conn.routes))
    applied = apply(conn)
    assert applied['applied'] == 1 and applied['failed'] == 0
    result = restore(conn, applied['backfill_run_id'])
    assert result['restored'] == 1 and result['skipped_count'] == result['failed'] == 0
    assert (conn.sets, conn.routes) == before
    assert len(conn.decisions) == count  # append-only audit rows remain


def test_c_second_route_failure_rolls_back_entire_change_set(harness):
    conn, candidates = harness
    candidates.extend(conn.add('cs', 2))
    before = copy.deepcopy((conn.sets, conn.routes))
    conn.fail_route = 'cs-1'
    result = apply(conn)
    assert result['failed'] == 1 and result['applied'] == 0
    assert (conn.sets, conn.routes) == before
    assert not conn.events and not conn.decisions


@pytest.mark.parametrize('mutation', ['executed', 'extra-decision'], ids=['d-executed', 'e-extra-decision'])
def test_restore_skips_changed_state_without_modification(harness, mutation):
    conn, candidates = harness
    candidates.extend(conn.add('cs', 1))
    result = apply(conn)
    if mutation == 'executed':
        conn.sets['cs']['state'] = 'executed'
    else:
        conn.decisions.append({'id': 'other', 'change_set_id': 'cs', 'route_id': 'cs-0'})
    state = copy.deepcopy((conn.sets, conn.routes, conn.decisions, conn.events))
    restored = restore(conn, result['backfill_run_id'])
    assert restored['restored'] == 0 and restored['skipped_count'] == 1
    assert restored['skipped'][0]['reason'] == 'state_or_decisions_changed'
    assert (conn.sets, conn.routes, conn.decisions, conn.events) == state


def test_f_actor_error_isolated_per_change_set(harness):
    conn, candidates = harness
    one, two = conn.add('one', 1), conn.add('two', 1)
    one[0]['card_decided_by'] = 'bad-actor'
    conn.cards[one[0]['card_id']]['decided_by'] = 'bad-actor'
    candidates.extend(one + two)
    result = apply(conn)
    assert result['failed'] == 1 and result['applied'] == 1
    assert conn.sets['one']['state'] == 'pending' and conn.sets['two']['state'] == 'approved'


def test_g_other_run_is_not_restored(harness):
    conn, candidates = harness
    candidates.extend(conn.add('one', 1))
    first = apply(conn)
    candidates[:] = conn.add('two', 1)
    second = apply(conn)
    assert restore(conn, first['backfill_run_id'])['restored'] == 1
    assert conn.sets['one']['state'] == 'pending' and conn.sets['two']['state'] == 'approved'
    assert restore(conn, second['backfill_run_id'])['restored'] == 1


def test_h_same_session_excluded_in_dry_run_and_apply(harness):
    conn, candidates = harness
    conflicting = conn.add('one', 2)
    for candidate in conflicting:
        candidate['session_id'] = 'shared-session'
    candidates.extend(conflicting + conn.add('two', 1))
    before = copy.deepcopy((conn.sets, conn.routes, conn.decisions, conn.events))
    dry = run(bf.run_backfill(conn, tenant_id='tenant'))
    expected = {'change_set_id': 'one', 'reason': 'same_session_multi_route',
                'route_ids': ['one-0', 'one-1']}
    assert dry['failed'] == 1 and dry['failures'] == [expected]
    assert next(c for c in dry['candidates'] if c['change_set_id'] == 'two')['expected_change_set_state'] == 'approved'
    assert (conn.sets, conn.routes, conn.decisions, conn.events) == before
    result = apply(conn)
    assert result['failed'] == 1 and result['applied'] == 1 and result['failures'] == [expected]
    assert conn.sets['one'] == before[0]['one']
    assert all(conn.routes[r] == before[1][r] for r in ('one-0', 'one-1'))
    assert not any(d['change_set_id'] == 'one' for d in conn.decisions)
    assert not any(e['change_set_id'] == 'one' for e in conn.events)
    assert conn.sets['two']['state'] == 'approved'


def test_dry_run_and_restore_dry_run_do_not_write(harness):
    conn, candidates = harness
    candidates.extend(conn.add('cs', 1))
    assert run(bf.run_backfill(conn, tenant_id='tenant'))['candidate_routes'] == 1
    assert not conn.events and not conn.decisions
    result = apply(conn)
    state = copy.deepcopy((conn.sets, conn.routes, conn.decisions, conn.events))
    assert restore(conn, result['backfill_run_id'], dry_run=True)['restored'] == 1
    assert (conn.sets, conn.routes, conn.decisions, conn.events) == state


def test_restore_partial_update_failure_rolls_back(harness, monkeypatch):
    conn, candidates = harness
    candidates.extend(conn.add('cs', 2))
    applied = apply(conn)
    state = copy.deepcopy((conn.sets, conn.routes, conn.decisions, conn.events))
    original = conn.execute
    async def fail_second(sql, *args):
        if 'UPDATE work_item_change_set_approval_routes' in sql and args[1] == 'cs-1':
            raise RuntimeError('update failed')
        return await original(sql, *args)
    monkeypatch.setattr(conn, 'execute', fail_second)
    result = restore(conn, applied['backfill_run_id'])
    assert result['failed'] == 1 and result['restored'] == 0
    assert (conn.sets, conn.routes, conn.decisions, conn.events) == state
