"""Exercise the extended session policy against stored cards and HTTP handlers."""
import json
import sys
from types import ModuleType
from unittest.mock import AsyncMock

import pytest

from app.services import live_trading_guard
from app.services import next_step_proposals as proposals
from app.services import session_auto_approve_policy as policy
from tests.unit.test_session_auto_approve_policy import (
    DB,
    OTHER_SESSION,
    OTHER_TENANT,
    SESSION,
    TENANT,
    api_client,
    run,
)

URL = f'/api/v1/chat/sessions/{SESSION}/auto-approve-policy'
HUMAN = {'auth_type': 'human_session', 'user_id': 'ceo', 'is_admin': True}
MANUAL_LABELS = [
    ('critical_risk', '최고위험 작업'),
    ('live_trading_order', '실매매 주문·자금·규칙'),
    ('destructive_delete', '삭제·force push'),
    ('credentials', '비밀번호·자격증명'),
    ('approval_gate_change', '승인 게이트 자체 변경'),
]
MANUAL_KEYS = [key for key, _ in MANUAL_LABELS]


def grant(db, *, hours=1, max_count=20, **options):
    return run(policy.put_policy(
        db, TENANT, SESSION, 'ceo', enabled=True, hours=hours, max_count=max_count,
        excluded_categories=[], **options,
    ))


def legacy_grant(db, *, hours, max_count, **options):
    """Seed a stored grant from before both limits became mandatory."""
    active = grant(db, **options)
    db.db.execute('UPDATE session_auto_approve_policies SET expires_at=?, max_count=? WHERE id=?',
                  (None if hours is None else active['expires_at'].timestamp(), max_count, active['id']))
    return active


def next_step(*, risk='high', **scope):
    return {'action': 'next_step', 'gate': 'next_step', 'risk': risk, 'scope': scope}


@pytest.mark.parametrize('kind,fields', [
    ('critical_risk', {'risk': 'critical'}),
    ('live_trading_order', {'action': 'kis_order', 'gate': 'live_trading', 'risk': 'high'}),
    ('live_trading_order', next_step(policy_class_reason='live_trading:guarded_path')),
    ('destructive_delete', next_step(policy_class_reason='destructive_delete')),
    ('destructive_delete', next_step(policy_class_reason='force_push')),
    ('destructive_delete', next_step(policy_class_reason='destructive_or_db_write',
                                     policy_manual_kinds=['destructive_delete'])),
    ('credentials', next_step(policy_class_reason='credentials')),
    ('approval_gate_change', next_step(policy_manual_kinds=['approval_gate_change'])),
])
def test_manual_kind_requires_its_own_opt_in(kind, fields):
    db = DB()
    card = db.card(**fields)
    assert policy.excluded_category(db.state(card)) == 'unknown'
    for allow_any in (False, True):
        grant(db, allow_any=allow_any)
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
        assert db.state(card)['decision'] == 'pending'
    active = grant(db, allowed_always_manual=[kind])
    row = run(policy.apply_policy(db, card, TENANT, SESSION))
    assert row['decision'] == 'approved'
    assert row['decided_by'] == 'policy:' + active['id']
    assert json.loads(row['approval_scope'])['policy_review']['allowances'] == [kind]
    assert db.grant_state(active['id'])['used_count'] == 1


@pytest.mark.parametrize('selected', [
    ['critical_risk'], ['live_trading_order'], ['critical_risk', 'live_trading_order'],
])
def test_all_matching_manual_kinds_must_be_allowed(monkeypatch, selected):
    db = DB()
    card = db.card(**next_step(risk='critical', policy_class_reason='live_trading:guarded_path'))
    assert policy.excluded_category(db.state(card)) == 'unknown'
    queue = ModuleType('app.services.chat_service')
    queue._safe_reaction_message = lambda _, prompt: prompt
    monkeypatch.setitem(sys.modules, queue.__name__, queue)
    active = grant(db, allow_any=True, allowed_always_manual=selected)
    row = run(policy.apply_policy(db, card, TENANT, SESSION, retroactive_policy_id=active['id']))
    messages = db.db.execute('SELECT system_message FROM chat_deferred_reactions').fetchall()
    if len(selected) == 2:
        assert json.loads(row['approval_scope'])['policy_review']['allowances'] == selected
        assert messages[0][0].startswith(f'{policy.REACTION_MARKER}{card} {",".join(selected)}\n')
    else:
        assert row is None
        assert db.state(card)['decision'] == 'pending'
        assert messages == []


def test_allow_any_uses_structured_classification_and_respects_existing_choices():
    db = DB()
    unknown = db.card(**next_step())
    db.db.execute("UPDATE agent_permission_requests SET action_summary='credentials', reason='force_push' WHERE id=?",
                  (unknown,))
    grant(db, allow_all=True)
    assert run(policy.apply_policy(db, unknown, TENANT, SESSION)) is None
    grant(db, allow_any=True)
    approved = run(policy.apply_policy(db, unknown, TENANT, SESSION))
    assert json.loads(approved['approval_scope'])['policy_review']['allowances'] == ['any']

    db_write = db.card(**next_step(policy_tool_raw='db_safe_write', policy_class_reason='db_write'))
    assert policy.excluded_category(db.state(db_write)) == 'db_write'
    assert run(policy.apply_policy(db, db_write, TENANT, SESSION)) is None


def test_unknown_legacy_db_reason_requires_structured_kind_for_delete_opt_in():
    db = DB()
    card = db.card(**next_step(policy_class_reason='destructive_or_db_write'))
    grant(db, allowed_always_manual=['destructive_delete'])
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
    grant(db, allow_any=True)
    row = run(policy.apply_policy(db, card, TENANT, SESSION))
    assert json.loads(row['approval_scope'])['policy_review']['allowances'] == ['any']


@pytest.mark.parametrize('category,fields', [
    ('live_trading', {'gate': 'live_trading', 'risk': 'medium', 'scope': {'scope': 'single_call'}}),
    ('db_write', next_step(policy_tool_raw='db_safe_write', policy_class_reason='destructive_or_db_write',
                          policy_manual_kinds=['destructive_delete'])),
])
def test_legacy_categories_use_only_legacy_policy(monkeypatch, category, fields):
    db = DB()
    client = api_client(monkeypatch, db, HUMAN)
    response = client.put(URL, json={'allowed_opt_in': [category]})
    assert response.status_code == 200
    card = db.card(**fields)
    assert policy.excluded_category(db.state(card)) == category
    row = run(policy.apply_policy(db, card, TENANT, SESSION))
    review = json.loads(row['approval_scope'])['policy_review']
    assert review['category'] == category
    assert 'allowances' not in review


@pytest.mark.parametrize('fields', [
    next_step(policy_tool_raw='run_remote_command'),
    next_step(policy_tool_raw='goal_update', policy_class_reason='goal_state_change', tool_input={}),
    next_step(policy_tool_raw='work_item_create', policy_class_reason='goal_state_change',
              goal_work_source_blocked=True),
    next_step(policy_tool_raw='work_item_create'),
    next_step(policy_class_reason='approval_gate'),
    {'action': 'kis_order', 'gate': 'live_trading', 'risk': 'high', 'scope': {'scope': 'single_call'}},
])
def test_allow_any_preserves_execution_checks_and_keeps_legacy_gate_cards_pending(fields):
    db = DB()
    card = db.card(**fields)
    for limits in ({'hours': 1, 'max_count': 20}, {'hours': None, 'max_count': None}):
        legacy_grant(db, allow_all=True, allow_any=True, allowed_always_manual=MANUAL_KEYS, **limits)
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
        assert db.state(card)['decision'] == 'pending'


def test_allow_any_ignores_notify_cards():
    db = DB()
    card = db.card(**next_step())
    db.db.execute("UPDATE agent_permission_requests SET tier='notify' WHERE id=?", (card,))
    grant(db, allow_any=True)
    assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None


@pytest.mark.parametrize('title,kind,category', [
    ('마이그레이션 적용', 'destructive_delete', 'db_write'),
    ('승인 게이트 설정 변경', 'approval_gate_change', 'unknown'),
])
def test_proposal_stores_manual_kind_with_existing_classification(title, kind, category):
    step = proposals._normalize({'title': title}, 0)
    metadata = proposals._card_policy_metadata(step)
    assert metadata['policy_manual_kinds'] == [kind]
    db = DB()
    card = db.card(**next_step(**metadata))
    assert policy.excluded_category(db.state(card)) == category
    grant(db, allow_all=True, allowed_always_manual=[kind])
    assert run(policy.apply_policy(db, card, TENANT, SESSION))['decision'] == 'approved'


@pytest.mark.parametrize('title', [
    'platform', 'dropdown', 'perform cleanup', 'format 변경',
    '오탐 제거', '경고 제거', '중복 제거',
    '경고 제거 진행', '오탐 제거 후 실행',
])
def test_toolless_non_destructive_marker_proposals_stay_auto(title):
    step = proposals._normalize({'title': title}, 0)
    assert proposals.approval_class(step) == ('auto', 'auto_class')
    assert 'destructive_delete' not in proposals._card_policy_metadata(step).get('policy_manual_kinds', [])


@pytest.mark.parametrize('title,reason', [
    ('빌드 잔여물 삭제', 'destructive_delete'),
    ('잔여 캐시 삭제', 'destructive_delete'),
    ('p202608 DETACH→DROP', 'destructive_delete'),
    ('rm -rf /tmp/x', 'destructive_delete'),
    ('`rm -rf /tmp/x` 실행', 'destructive_delete'),
    ('(rm -rf build)', 'destructive_delete'),
    ('git push --force', 'force_push'),
    ('git push -f origin main', 'force_push'),
    ('main에 force push하기', 'force_push'),
    ('force pushed', 'force_push'),
    ('오래된 파티션 DROP하기', 'destructive_delete'),
    ('로그 테이블 TRUNCATE한다', 'destructive_delete'),
    ('old rows deleted', 'destructive_delete'),
    ('dropping legacy table', 'destructive_delete'),
    ('removing old index', 'destructive_delete'),
    ('DELETE FROM x', 'destructive_delete'),
    ('goal_task_links 중복 행 제거', 'destructive_delete'),
    ('`cleanup.delete_expired_rows()` 실행', 'destructive_delete'),
    ('drop_old_partitions 호출', 'destructive_delete'),
    ('p202608_detach 스크립트', 'destructive_delete'),
])
def test_toolless_destructive_markers_require_manual_card(title, reason):
    step = proposals._normalize({'title': title}, 0)
    assert proposals.approval_class(step) == ('ceo', reason)
    metadata = proposals._card_policy_metadata(step)
    assert 'destructive_delete' in metadata['policy_manual_kinds']
    assert metadata['policy_class_reason'] == reason


NULL_LIMITS = [
    {'hours': None, 'max_count': 20},
    {'hours': 1, 'max_count': None},
    {'hours': None, 'max_count': None},
]
EXTENDED_OPTIONS = [
    {'allow_any': True},
    *({'allowed_always_manual': [key]} for key in MANUAL_KEYS),
    {'allow_all': True, 'allow_any': True, 'allowed_always_manual': MANUAL_KEYS},
]
MANUAL_CARDS = {
    'critical_risk': {'risk': 'critical'},
    'live_trading_order': {'action': 'kis_order', 'gate': 'live_trading', 'risk': 'high'},
    'destructive_delete': next_step(policy_class_reason='destructive_delete'),
    'credentials': next_step(policy_class_reason='credentials'),
    'approval_gate_change': next_step(policy_manual_kinds=['approval_gate_change']),
}


@pytest.mark.parametrize('option', EXTENDED_OPTIONS)
@pytest.mark.parametrize('limits', [{'hours': 1, 'max_count': 20}, *NULL_LIMITS])
def test_extended_put_get_apply_and_revoke(monkeypatch, option, limits):
    db = DB()
    client = api_client(monkeypatch, db, HUMAN)
    response = client.put(URL, json={**option, **limits})
    if None in limits.values():
        assert response.status_code == 422
        assert client.get(URL).json()['policy_id'] is None
        return
    assert response.status_code == 200, response.text
    manual = option.get('allowed_always_manual', [])
    allow_any, allow_all = option.get('allow_any', False), option.get('allow_all', False)
    for result in (response.json(), client.get(URL).json()):
        assert result['enabled'] and not result['supports_unlimited_extended']
        assert result['unlimited_time'] is (limits['hours'] is None)
        assert result['unlimited'] is (limits['max_count'] is None)
        assert result['max_count'] == limits['max_count']
        assert result['allow_any'] is allow_any and result['allow_all'] is allow_all
        assert result['allowed_always_manual'] == manual
        assert result['allowed_categories'] == (list(policy.SELECTABLE_CATEGORIES) if allow_all else [])

    policy_id = response.json()['id']
    expected = {kind: kind in manual for kind in MANUAL_KEYS}
    cards = {kind: db.card(**MANUAL_CARDS[kind]) for kind in MANUAL_KEYS}
    cards['any'] = db.card(**next_step())
    cards['db_write'] = db.card(**next_step(policy_tool_raw='db_safe_write', policy_class_reason='db_write'))
    expected.update(any=allow_any, db_write=allow_all)
    for kind, card in cards.items():
        row = run(policy.apply_policy(db, card, TENANT, SESSION))
        assert (row is not None) is expected[kind], kind
        if row is None:
            assert db.state(card)['decision'] == 'pending'
            continue
        assert row['decided_by'] == 'policy:' + policy_id
        review = json.loads(row['approval_scope'])['policy_review']
        assert review['policy_id'] == policy_id
        assert review.get('allowances') == (None if kind == 'db_write' else [kind])
    assert db.grant_state(policy_id)['used_count'] == sum(expected.values())

    revoked = client.delete(URL).json()
    assert not revoked['enabled'] and revoked['disabled_reason'] == 'manual'
    assert len(revoked['recent_auto_approvals']) == sum(expected.values())
    late = db.card(**MANUAL_CARDS[manual[0]] if manual else next_step())
    assert run(policy.apply_policy(db, late, TENANT, SESSION)) is None
    assert db.state(late)['decision'] == 'pending'
    assert revoked['policy_id'] != policy_id
    stored = db.grant_state(revoked['policy_id'])
    assert stored['created_by'] == 'ceo' and stored['used_count'] == sum(expected.values())


@pytest.mark.parametrize('limits', [{'hours': 1, 'max_count': 20}, *NULL_LIMITS])
def test_extended_renew_keeps_the_same_choices(monkeypatch, limits):
    db = DB()
    client = api_client(monkeypatch, db, HUMAN)
    first = legacy_grant(db, allow_any=True, allowed_always_manual=['credentials'], **limits)
    assert client.request('POST', URL + '/renew').json()['result'] == 'already_enabled'
    revoked = client.delete(URL).json()

    response = client.request('POST', URL + '/renew')
    if None in limits.values():
        assert response.status_code == 422
        assert client.get(URL).json() == revoked
        return
    assert response.status_code == 200, response.text
    assert response.json()['result'] == 'renewed'
    renewed = response.json()['policy']
    assert renewed['id'] != first['id'] and renewed['enabled']
    assert renewed['unlimited_time'] is (limits['hours'] is None)
    assert renewed['max_count'] == limits['max_count']
    assert renewed['allow_any'] and not renewed['allow_all']
    assert renewed['allowed_always_manual'] == ['credentials']
    assert renewed['allowed_categories'] == []


def test_legacy_unlimited_extended_count_has_no_hundred_card_cap():
    db = DB()
    active = legacy_grant(db, hours=None, max_count=None, allow_any=True)
    for _ in range(101):
        assert run(policy.apply_policy(db, db.card(**next_step()), TENANT, SESSION))['decision'] == 'approved'
    run(policy.disable_spent(db, TENANT, SESSION))
    assert db.grant_state(active['id'])['enabled']
    assert db.grant_state(active['id'])['used_count'] == 101


@pytest.mark.parametrize('limits,spend,reason', [
    ({'hours': None, 'max_count': 20}, 'used_count=20', 'count_exhausted'),
    ({'hours': 1, 'max_count': None}, 'expires_at=0', 'expired'),
])
def test_extended_finite_side_still_stops(limits, spend, reason):
    db = DB()
    active = legacy_grant(db, allow_any=True, allowed_always_manual=['critical_risk'], **limits)
    db.db.execute(f'UPDATE session_auto_approve_policies SET {spend} WHERE id=?', (active['id'],))
    for fields in (next_step(), {'risk': 'critical'}):
        card = db.card(**fields)
        assert run(policy.apply_policy(db, card, TENANT, SESSION)) is None
        assert db.state(card)['decision'] == 'pending'
    assert db.grant_state(active['id'])['disabled_reason'] == reason


@pytest.mark.parametrize('invalid', [
    {'hours': 0}, {'hours': 25}, {'max_count': 0}, {'max_count': 1000},
    {'allowed_always_manual': ['everything']},
])
def test_unlimited_extended_still_rejects_invalid_input(monkeypatch, invalid):
    db = DB()
    client = api_client(monkeypatch, db, HUMAN)
    payload = {'allow_any': True, 'hours': None, 'max_count': None, **invalid}
    assert client.put(URL, json=payload).status_code == 422
    assert db.db.execute('SELECT count(*) FROM session_auto_approve_policies').fetchone()[0] == 0


@pytest.mark.parametrize('user', [
    {'auth_type': 'agent', 'user_id': 'agent:1', 'is_admin': True},
    {'auth_type': 'human_session', 'user_id': 'member', 'is_admin': False},
])
def test_unlimited_extended_rejects_non_owner(monkeypatch, user):
    db = DB()
    card = db.card(risk='critical')
    client = api_client(monkeypatch, db, user)
    payload = {'allow_any': True, 'allowed_always_manual': MANUAL_KEYS, 'hours': None, 'max_count': None}
    assert client.put(URL, json=payload).status_code == 403
    assert client.request('POST', URL + '/renew').status_code == 403
    assert db.db.execute('SELECT count(*) FROM session_auto_approve_policies').fetchone()[0] == 0
    assert db.state(card)['decision'] == 'pending'


def test_get_put_contract_and_legacy_request(monkeypatch):
    db = DB()
    client = api_client(monkeypatch, db, HUMAN)
    initial = client.get(URL).json()
    assert initial['supports_allow_any'] and not initial['allow_any']
    assert initial['allowed_always_manual'] == []
    assert initial['always_manual_categories'] == [
        {'key': key, 'label': label} for key, label in MANUAL_LABELS
    ]
    response = client.put(URL, json={'allow_any': True, 'allowed_always_manual': ['credentials', 'critical_risk']})
    assert response.status_code == 200, response.text
    for result in [response.json(), client.get(URL).json()]:
        assert result['allow_any'] and result['supports_allow_any']
        assert result['allowed_always_manual'] == ['critical_risk', 'credentials']
        assert result['always_manual_categories'] == initial['always_manual_categories']
        assert set(result['excluded_categories']) == set(policy.SELECTABLE_CATEGORIES)
        stored = json.loads(db.grant_state(result['id'])['excluded_categories'])
        assert set(stored) == set(policy.SELECTABLE_CATEGORIES) | {
            'opt_in:v2', 'opt_in:any', 'opt_in:manual:critical_risk', 'opt_in:manual:credentials',
        }

    old = client.put(URL, json={'hours': 1, 'max_count': 20, 'allowed_opt_in': ['external_send']})
    assert old.status_code == 200, old.text
    old_grant = old.json()
    assert not old_grant['unlimited'] and not old_grant['unlimited_time']
    assert not old_grant['allow_any'] and old_grant['allowed_always_manual'] == []
    assert not old_grant['allow_all'] and old_grant['allowed_categories'] == ['external_send']
    assert old_grant['selectable_categories'] == initial['selectable_categories']
    assert old_grant['recent_auto_approvals'] == []
    expected_exclusions = set(policy.SELECTABLE_CATEGORIES) - {'external_send'}
    assert set(old_grant['excluded_categories']) == expected_exclusions
    assert set(json.loads(db.grant_state(old_grant['id'])['excluded_categories'])) == (
        expected_exclusions | {'opt_in:v2'}
    )


def test_extended_permissions_require_human_and_stay_tenant_and_session_scoped(monkeypatch):
    db = DB()
    agent = api_client(monkeypatch, db, {'auth_type': 'agent', 'user_id': 'agent:1', 'is_admin': True})
    payload = {'allow_any': True, 'allowed_always_manual': ['critical_risk']}
    assert agent.put(URL, json=payload).status_code == 403
    db.grant(tenant=OTHER_TENANT, excluded=['opt_in:v2', 'opt_in:any', 'opt_in:manual:critical_risk'])
    own = db.card(risk='critical')
    assert run(policy.apply_policy(db, own, TENANT, SESSION)) is None
    human = api_client(monkeypatch, db, HUMAN)
    foreign = db.card(tenant=OTHER_TENANT, risk='critical')
    other_session = db.card(session=OTHER_SESSION, risk='critical')
    assert human.put(URL, json=payload).status_code == 200
    assert db.state(own)['decision'] == 'approved'
    assert db.state(foreign)['decision'] == db.state(other_session)['decision'] == 'pending'


@pytest.mark.parametrize('title,option,allowance', [
    ('이전 서비스 프로세스 종료', {'allow_any': True}, 'any'),
    ('자격증명 교체', {'allowed_always_manual': ['credentials']}, 'credentials'),
])
def test_queued_approval_records_allowance_and_preserves_revalidation(monkeypatch, title, option, allowance):
    db = DB()
    queue = ModuleType('app.services.chat_service')
    queue._safe_reaction_message = lambda _, prompt: prompt
    monkeypatch.setitem(sys.modules, queue.__name__, queue)
    client = api_client(monkeypatch, db, HUMAN)
    step = proposals._normalize({'title': title}, 0)
    assert step['approval_class'] == 'ceo'
    card = db.card(**next_step(**proposals._card_policy_metadata(step)))
    db.db.execute("UPDATE agent_permission_requests SET action_summary=? WHERE id=?",
                  (proposals._summary_of(step, ''), card))
    response = client.put(URL, json=option)
    assert response.status_code == 200, response.text
    message = db.db.execute('SELECT system_message FROM chat_deferred_reactions').fetchone()[0]
    assert message.startswith(f'{policy.REACTION_MARKER}{card} {allowance}\n')
    reason = proposals.reinjected_message_reason(message)
    assert reason == step['reason']
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason=reason)) is None
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason='approval_gate')) == 'approval_gate'
    changed_marker = message.replace(f'{card} {allowance}', f'{card} critical_risk', 1)
    assert run(policy.reaction_reason(db, SESSION, changed_marker, next_step_reason=reason)) == 'invalid_policy_approval'
    missing_allowance = message.replace(f'{card} {allowance}', card, 1)
    assert run(policy.reaction_reason(db, SESSION, missing_allowance, next_step_reason=reason)) == 'invalid_policy_approval'
    db.db.execute("UPDATE agent_permission_requests SET decision='revoked' WHERE id=?", (card,))
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason=reason)) == 'policy_approval_revoked'


def test_new_proposal_carries_policy_allowance_to_reaction(monkeypatch):
    from app.core import db_pool

    db = DB()
    card = db.card(**next_step(policy_class_reason='credentials'))
    grant(db, allowed_always_manual=['credentials'])

    async def reuse_fixture_for_insert(sql, *args):
        if 'INSERT INTO agent_permission_requests' in sql:
            return card
        return None

    monkeypatch.setattr(db, 'fetchval', reuse_fixture_for_insert)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: db)
    queue = ModuleType('app.services.chat_service')
    queue.enqueue_next_step_reaction = AsyncMock(return_value={
        'queue_id': 'queued', 'queue_status': 'pending', 'created': True,
    })
    monkeypatch.setitem(sys.modules, queue.__name__, queue)

    result = run(proposals.propose(SESSION, [{'title': '자격증명 교체'}], tenant_id=TENANT))
    assert result['auto_fired'] == 1
    _, message = queue.enqueue_next_step_reaction.await_args.args
    assert message.startswith(f'{policy.REACTION_MARKER}{card} credentials\n')
    reason = proposals.reinjected_message_reason(message)
    assert reason == 'credentials'
    assert run(policy.reaction_reason(db, SESSION, message, next_step_reason=reason)) is None


@pytest.mark.parametrize('path,kinds', [
    ('app/services/live_trading_guard.py', ['approval_gate_change']),
    ('app/services/trading/order_executor.py', []),
])
def test_guard_card_records_approval_path_before_summary_truncation(monkeypatch, path, kinds):
    from app.core import db_pool

    pool = DB()
    pool.fetchval = AsyncMock(side_effect=lambda sql, *_: 'guard-card' if 'INSERT INTO' in sql else None)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: pool)
    monkeypatch.setattr(policy, 'try_apply_policy', AsyncMock())
    tool_input = {'command': f'printf "%s" "{400 * "x"}" >> {path}'}
    assert run(live_trading_guard.request_approval(
        'run_remote_command', tool_input, '요청 사유', session_id=SESSION, tenant_id=TENANT,
    )) == 'guard-card'
    insert = next(call.args for call in pool.fetchval.await_args_list if 'INSERT INTO' in call.args[0])
    assert path not in insert[4]
    assert json.loads(insert[6])['policy_manual_kinds'] == kinds
