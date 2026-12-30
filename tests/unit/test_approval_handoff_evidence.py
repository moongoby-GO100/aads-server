import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.services import runner_todo_sync as sync
from app.services.approval_evidence import db_write_fingerprint
from app.services.document_refs import with_rdoc_block
from app.services.llmops_chat_hook import pair_tool_calls
from app.services.next_step_proposals import _card_policy_metadata

NOW = datetime.now(timezone.utc)
SID = uuid4()
TENANT = str(uuid4())
INPUT = {'sql': 'UPDATE widgets SET value=$1', 'params': [7], 'project': 'AADS'}


class EvidenceDB:
    def __init__(self, scope, *, decision='approved', expired=False, replacement=None, evidence=None,
                 jobs=(), archived=()):
        self.scope = scope
        self.row = {'id': str(uuid4()), 'tenant_id': TENANT, 'unique_prefix': True,
                    'action_summary': '', 'created_at': NOW - timedelta(minutes=3),
                    'decision': decision, 'decided_at': NOW - timedelta(minutes=2),
                    'expires_at': NOW + timedelta(minutes=-1 if expired else 2),
                    'approval_scope': scope, 'replacement': replacement,
                    'replacement_at': NOW - timedelta(seconds=30) if replacement else None}
        self.evidence = evidence
        self.jobs = jobs
        self.archived = archived
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if 'FROM agent_permission_requests a' in sql:
            return self.row
        if not self.evidence:
            return None
        ev = self.evidence
        if ev['session'] != args[0] or not args[1] < ev['created_at'] < args[2]:
            return None
        if 'llmops_tool_calls' in sql:
            if ev.get('fingerprint') == args[3] and (ev.get('success') or ev.get('failed')):
                return {'id': 'audit-1', 'status': 'error' if ev.get('failed') else 'success'}
            return None
        raise AssertionError(sql)

    async def fetchval(self, sql):
        assert 'to_regclass' in sql
        return bool(self.archived)

    async def fetch(self, sql, *args):
        if 'deploy_runs' in sql:
            self.calls.append((sql, args))
            assert args[5] == TENANT and 'j.tenant_id <> $6::uuid' in sql and args[7] == 'AADS'
            ev = self.evidence
            if not ev or ev['session'] != args[0] or not args[1] < ev['created_at'] < args[2]:
                return []
            if (args[3] and ev.get('job_id') != args[3]) or (args[4] and ev.get('sha') != args[4]):
                return []
            return [{'id': 42, 'runner_job_id': ev.get('job_id'), 'release_sha': ev.get('sha'),
                     'component': 'api', 'deploy_type': 'api_bluegreen',
                     'status': ev.get('status', 'success'), 'phase': ev.get('phase', 'completed'),
                     'image_digest': ev.get('image', 'digest'), 'standby_digest': ev.get('standby', 'digest')}]
        if len(args) == 4 and "~ 'RETRY_OF_LINK|REWORK_OF'" not in sql:
            return []
        self.calls.append((sql, args))
        session, tenant, start, end, *project = args
        assert session == str(SID) and tenant == TENANT
        if 'FROM pipeline_jobs_archive' in sql:
            assert "row_data->>'chat_session_id'=$1" in sql and "row_data->>'tenant_id'=$2" in sql
            jobs = self.archived
        else:
            assert 'FROM pipeline_jobs' in sql and 'chat_session_id=$1' in sql and 'tenant_id=$2::uuid' in sql
            jobs = self.jobs or ([self.evidence] if self.evidence else [])
        if "~ 'RETRY_OF_LINK|REWORK_OF'" in sql:
            assert 'created_at >= $3' in sql
            jobs = [ev for ev in jobs if start <= ev['created_at'] and sync.LINK.search(ev['instruction'])]
        else:
            assert 'created_at > $3' in sql
            jobs = [ev for ev in jobs if start < ev['created_at']]
        if project:
            assert 'project=$5' in sql
            jobs = [ev for ev in jobs if project[0] is None or ev['project'] == project[0]]
        return [{'status': 'done', 'phase': 'verify_only_passed', **ev} for ev in jobs
                if str(ev['session']) == session and ev.get('tenant', TENANT) == tenant and ev['created_at'] < end]


async def outcome(db):
    result = await sync._handoff_outcome(db, {'session_id': SID, 'status': 'pending'},
                                          {'card_id': db.row['id']}, NOW)
    return result or ('pending', '')


def step(tool, inputs):
    return {'tool': tool, 'tool_input': inputs, 'title': '배포 runner-1234abcd',
            'detail': '', 'reason': 'tool=' + tool}


@pytest.mark.asyncio
async def test_db_audit_requires_exact_write_session_and_time():
    scope = _card_policy_metadata(step('db_safe_write', INPUT))
    fingerprint = db_write_fingerprint(INPUT)
    evidence = {'session': SID, 'created_at': NOW - timedelta(minutes=1),
                'fingerprint': fingerprint, 'success': True}
    db = EvidenceDB(scope, evidence=evidence)
    assert await outcome(db) == ('completed', f'실행 근거 · db_safe_write 감사 audit-1 · 지문 {fingerprint}')
    for field, bad in [('session', uuid4()), ('created_at', NOW - timedelta(minutes=3)),
                       ('fingerprint', db_write_fingerprint({**INPUT, 'params': [8]})), ('success', False)]:
        assert (await outcome(EvidenceDB(scope, evidence={**evidence, field: bad})))[0] == 'pending'
    assert 'c.created_at > $2' in db.calls[1][0]
    assert "c.tool_name='db_safe_write'" in db.calls[1][0]
    failed = EvidenceDB(scope, evidence={**evidence, 'success': False, 'failed': True})
    assert await outcome(failed) == ('failed', f'실행 실패 · db_safe_write 감사 audit-1 · 지문 {fingerprint}')


@pytest.mark.asyncio
async def test_deploy_requires_bound_target_session_and_time():
    scope = _card_policy_metadata(step('deploy_safe', {'mode': 'bluegreen'}))
    ev = {'session': SID, 'created_at': NOW - timedelta(minutes=1),
          'job_id': 'runner-1234abcd', 'sha': 'a' * 40}
    status, reason = await outcome(EvidenceDB(scope, evidence=ev))
    assert status == 'completed' and '42' in reason and ev['job_id'] in reason and ev['sha'] in reason
    for field, bad in [('session', uuid4()), ('created_at', NOW - timedelta(minutes=3)),
                       ('job_id', 'runner-ffffffff')]:
        assert (await outcome(EvidenceDB(scope, evidence={**ev, field: bad})))[0] == 'pending'
    assert (await outcome(EvidenceDB({'policy_tool_raw': 'deploy_safe'}, evidence=ev)))[0] == 'pending'


@pytest.mark.asyncio
@pytest.mark.parametrize(('status', 'phase', 'standby', 'expected'), [
    ('queued', 'queued_for_deploy', None, 'in_progress'),
    ('awaiting_approval', 'awaiting_approval', None, 'in_progress'),
    ('running', 'switching', None, 'in_progress'),
    ('verifying', 'p0p1_monitoring', 'digest', 'in_progress'),
    ('success_partial', 'completed', 'digest', 'in_progress'),
    ('completed', 'completed', 'digest', 'in_progress'),
    ('success', 'completed', None, 'in_progress'),
    ('success', 'completed', 'other', 'in_progress'),
    ('failed', 'rolled_back', 'digest', 'failed'),
    ('success', 'rolling_back', 'digest', 'failed'),
    ('success', 'completed', 'digest', 'completed'),
])
async def test_deploy_requires_final_certification(status, phase, standby, expected):
    scope = _card_policy_metadata(step('deploy_safe', {'mode': 'bluegreen'}))
    ev = {'session': SID, 'created_at': NOW - timedelta(minutes=1),
          'job_id': 'runner-1234abcd', 'sha': 'a' * 40, 'status': status, 'phase': phase, 'standby': standby}
    assert (await outcome(EvidenceDB(scope, evidence=ev)))[0] == expected


@pytest.mark.asyncio
async def test_expiry_and_replacement_skip_without_evidence():
    scope = {'policy_tool_raw': 'db_safe_write'}
    assert await outcome(EvidenceDB(scope, expired=True)) == ('skipped', '승인 카드 만료')
    assert await outcome(EvidenceDB(scope, replacement='new-card')) == ('skipped', '새 카드로 대체됨: new-card')
    assert (await outcome(EvidenceDB(scope)))[0] == 'pending'


def test_audit_requires_paired_confirmed_non_dry_run_success():
    use = {'type': 'tool_use', 'tool_name': 'db_safe_write', 'tool_use_id': 'x', 'tool_input': INPUT,
           'at': NOW.timestamp()}
    def paired(result, **extra):
        return pair_tool_calls([use, {'type': 'tool_result', 'tool_use_id': 'x',
                                     'content': json.dumps(result), **extra}])[0]
    fingerprint = db_write_fingerprint(INPUT)
    assert paired({'success': True})['metadata']['confirmed_db_write'] == fingerprint
    for result in ({'success': False}, {'success': True, 'dry_run': True}, {'error': 'bad'}):
        assert 'confirmed_db_write' not in paired(result).get('metadata', {})
    failure = paired({'success': False}, is_error=True)
    assert failure['status'] == 'error' and failure['metadata'] == {'failed_db_write': fingerprint}
    assert 'confirmed_db_write' not in pair_tool_calls([use])[0].get('metadata', {})
    assert 'failed_db_write' not in pair_tool_calls([use])[0].get('metadata', {})
    assert db_write_fingerprint({**INPUT, 'dry_run': True}) is None


def test_audit_keeps_exact_fingerprint_after_chat_snapshot_redaction_and_clipping():
    from app.services.chat_service import _tool_result_event_snapshot, _tool_use_event_snapshot

    inputs = {**INPUT, 'params': [{'password': 'example-value'}]}
    event = {'tool_name': 'db_safe_write', 'tool_use_id': 'write-1'}
    use = _tool_use_event_snapshot({**event, 'tool_input': inputs})
    result = _tool_result_event_snapshot({**event, 'content': {'success': True, 'result': 'x' * 1000}})
    assert 'example-value' not in str(use)
    assert len(result['content']) == 500
    assert pair_tool_calls([use, result])[0]['metadata']['confirmed_db_write'] == db_write_fingerprint(inputs)


@pytest.mark.asyncio
async def test_expired_or_replaced_cards_without_direct_receipts_are_skipped():
    for tool in ('pipeline_runner_submit', 'pipeline_runner_approve', 'canonical_document_register'):
        assert (await outcome(EvidenceDB({'policy_tool_raw': tool}, expired=True, replacement='new')))[0] == 'skipped'


@pytest.mark.asyncio
async def test_pipeline_evidence_requires_exact_target_tool_session_and_time():
    instruction = 'TASK: run custom_handoff for target alpha\nVERIFY_ONLY: true'
    scope = _card_policy_metadata(step('custom_handoff', {'project': 'AADS', 'instruction': instruction}))
    ev = {'session': SID, 'created_at': NOW - timedelta(minutes=1), 'project': 'AADS',
          'instruction': instruction, 'job_id': 'runner-1234abcd'}
    assert await outcome(EvidenceDB(scope, evidence=ev)) == ('completed', '실행 확인 · 작업 runner-1234abcd · 검증 통과')
    for field, bad in [('session', uuid4()), ('created_at', NOW - timedelta(minutes=3)),
                       ('project', 'OTHER'), ('instruction', instruction + ' changed'), ('tenant', str(uuid4()))]:
        assert (await outcome(EvidenceDB(scope, evidence={**ev, field: bad})))[0] == 'pending'
    assert (await outcome(EvidenceDB(scope, evidence={**ev, 'status': 'queued', 'phase': 'queued'})))[0] == 'in_progress'
    assert (await outcome(EvidenceDB(scope, evidence={**ev, 'phase': 'review_failed'})))[0] == 'failed'
    assert 'handoff_pipeline_target' not in _card_policy_metadata(
        step('custom_handoff', {'project': 'AADS', 'instruction': 'unrelated target'}))


@pytest.mark.asyncio
async def test_pipeline_evidence_accepts_only_the_exact_generated_storage_suffix(monkeypatch):
    if not os.environ.get("JWT_SECRET_KEY"):
        monkeypatch.setenv("JWT_SECRET_KEY", "test-only-jwt-secret-key")
    from app.api.pipeline_runner import _compute_instruction_hash

    instruction = 'TASK: run custom_handoff for target alpha\nVERIFY_ONLY: true\n'
    scope = _card_policy_metadata(step('custom_handoff', {'project': 'AADS', 'instruction': instruction}))
    job_id = 'runner-1234abcd'
    stored = with_rdoc_block(instruction, job_id)
    ev = {'session': SID, 'created_at': (NOW - timedelta(minutes=1)).astimezone(timezone(timedelta(hours=9))),
          'project': 'AADS', 'instruction': stored, 'job_id': job_id,
          'instruction_hash': _compute_instruction_hash('AADS', instruction)}
    assert await outcome(EvidenceDB(scope, evidence=ev)) == ('completed', '실행 확인 · 작업 runner-1234abcd · 검증 통과')
    assert (await outcome(EvidenceDB(scope, evidence={**ev, 'instruction': stored + 'extra'})))[0] == 'pending'
    assert (await outcome(EvidenceDB({**scope, 'policy_tool_raw': 'other'}, evidence=ev)))[0] == 'pending'


@pytest.mark.parametrize(('directive', 'verified_phase'), [
    ('PUSH_ONLY: true', 'push_only_by_directive'), ('VERIFY_ONLY: true', 'verify_only_passed'),
])
@pytest.mark.parametrize('archived', [False, True])
@pytest.mark.asyncio
async def test_submit_handoff_rejects_links_across_projects(directive, verified_phase, archived):
    approved = f'TITLE: 승인된 작업\n{directive}'
    scope = _card_policy_metadata(step('pipeline_runner_submit', {'project': 'AADS', 'instruction': approved}))
    root = {'session': SID, 'project': 'AADS', 'job_id': 'runner-1234abcd', 'status': 'review_failed',
            'phase': 'review_failed', 'created_at': NOW - timedelta(seconds=100), 'instruction': approved}
    foreign = {**root, 'project': 'GO100', 'job_id': 'runner-aaaa1234', 'status': 'done',
               'phase': verified_phase, 'commit_hash': 'a' * 40, 'created_at': NOW - timedelta(seconds=90),
               'instruction': f"REWORK_OF: {root['job_id']}\n{directive}"}
    bridged = {**foreign, 'project': 'AADS', 'job_id': 'runner-aaaa1235',
               'created_at': NOW - timedelta(seconds=80),
               'instruction': f"REWORK_OF: {foreign['job_id']}\n{directive}"}
    local = {**bridged, 'job_id': 'runner-aaaa1236', 'created_at': NOW - timedelta(seconds=70),
             'instruction': foreign['instruction']}
    db = EvidenceDB(scope, jobs=[root], archived=[])
    link_rows = db.archived if archived else db.jobs

    for wrong in (foreign, bridged):
        link_rows.append(wrong)
        status, reason = await outcome(db)
        assert status == 'failed' and root['job_id'] in reason

    link_rows.append(local)
    status, reason = await outcome(db)
    assert status == 'completed' and local['job_id'] in reason


@pytest.mark.parametrize('boundary', ['expires_at', 'replacement_at'])
@pytest.mark.parametrize('archived_retry', [False, True])
@pytest.mark.asyncio
async def test_submit_handoff_requires_exact_root_and_follows_only_scoped_links(monkeypatch, boundary, archived_retry):
    if not os.environ.get("JWT_SECRET_KEY"):
        monkeypatch.setenv("JWT_SECRET_KEY", "test-only-jwt-secret-key")
    from app.api.pipeline_runner import _compute_instruction_hash
    from app.services.pipeline_auto_rework import build_rework_instruction

    approved = 'TITLE: 승인된 검증\nVERIFY_ONLY: true\n'
    scope = _card_policy_metadata(step('pipeline_runner_submit', {'project': 'AADS', 'instruction': approved}))
    assert set(scope['handoff_pipeline_target']) == {'project', 'instruction_fingerprint'}
    root_id = 'runner-1234abcd'
    stored = with_rdoc_block(approved, root_id)
    root = {'session': SID, 'project': 'AADS', 'job_id': root_id, 'status': 'review_failed',
            'phase': 'review_failed', 'created_at': NOW - timedelta(seconds=90), 'instruction': stored,
            'instruction_hash': _compute_instruction_hash('AADS', stored.rstrip('\n'))}
    retry = {**root, 'job_id': 'runner-aaaa1234', 'status': 'done', 'phase': 'verify_only_passed',
             'created_at': NOW - timedelta(seconds=20), 'instruction': build_rework_instruction(
                 original=approved, parent_job_id=root_id, round_no=1, rounds_max=2, issues=['승인 범위 검증'])}
    late_root = {**retry, 'job_id': 'runner-aaaa1235', 'instruction': approved}
    similar = {**late_root, 'job_id': 'runner-aaaa1236', 'created_at': NOW - timedelta(seconds=80),
               'instruction': approved.replace('승인된', '유사한'),
               'instruction_hash': _compute_instruction_hash('AADS', approved)}
    foreign_session = {**retry, 'job_id': 'runner-aaaa1237', 'session': uuid4()}
    foreign_tenant = {**retry, 'job_id': 'runner-aaaa1238', 'tenant': str(uuid4())}
    foreign_intermediate_retry = {**retry, 'job_id': 'runner-aaaa1239',
                                  'instruction': 'RETRY_OF_LINK: runner-aaaa1237\nVERIFY_ONLY: true'}
    inline_link = {**retry, 'job_id': 'runner-aaaa1240', 'instruction': f'참고: REWORK_OF: {root_id}'}
    db = EvidenceDB(scope, expired=boundary == 'expires_at', replacement='new' if boundary == 'replacement_at' else None,
                    jobs=[late_root, similar, foreign_session, foreign_tenant, foreign_intermediate_retry, inline_link])
    db.jobs.append({**late_root, 'job_id': 'runner-aaaa1241', 'created_at': db.row[boundary]})
    assert (await outcome(db))[0] == 'skipped'

    db.archived = [root]
    status, reason = await outcome(db)
    assert status == 'failed' and root_id in reason

    if archived_retry:
        db.archived.append(retry)
    else:
        db.jobs.append(retry)
    assert await outcome(db) == ('completed', f"실행 확인 · 작업 {retry['job_id']} · 검증 통과")


@pytest.mark.asyncio
async def test_submit_handoff_keeps_first_exact_root_and_ignores_later_rejected_duplicate():
    approved = 'TITLE: 승인된 검증\nVERIFY_ONLY: true'
    scope = _card_policy_metadata(step('pipeline_runner_submit', {'project': 'AADS', 'instruction': approved}))
    root = {'session': SID, 'project': 'AADS', 'job_id': 'runner-1234abcd', 'status': 'review_failed',
            'phase': 'review_failed', 'created_at': NOW - timedelta(seconds=100), 'instruction': approved}
    # Both attempts can be inserted in a transaction with the same created_at.
    middle = {**root, 'job_id': 'runner-aaaa1239', 'created_at': NOW - timedelta(seconds=90),
              'instruction': f"REWORK_OF: {root['job_id']}"}
    retry = {**middle, 'job_id': 'runner-aaaa1234', 'status': 'done', 'phase': 'verify_only_passed',
             'instruction': f"RETRY_OF_LINK: {middle['job_id']}"}
    duplicate = {**root, 'job_id': 'runner-aaaa1235', 'status': 'done', 'phase': 'rejected_done',
                 'created_at': NOW - timedelta(seconds=80), 'instruction': f"RETRY_OF_LINK: {retry['job_id']}"}
    second_root = {**root, 'job_id': 'runner-aaaa1236', 'created_at': NOW - timedelta(seconds=70)}
    db = EvidenceDB(scope, jobs=[second_root, duplicate, retry, middle, root])
    assert await outcome(db) == ('completed', f"실행 확인 · 작업 {retry['job_id']} · 검증 통과")


@pytest.mark.parametrize('phase', ['cancelled', 'rejected_done'])
@pytest.mark.parametrize('boundary', ['expires_at', 'replacement_at'])
@pytest.mark.asyncio
async def test_submit_handoff_uses_first_eligible_resubmission_before_boundary(phase, boundary):
    approved = 'TITLE: 승인된 검증\nVERIFY_ONLY: true\n'
    scope = _card_policy_metadata(step('pipeline_runner_submit', {'project': 'AADS', 'instruction': approved}))
    db = EvidenceDB(scope, expired=boundary == 'expires_at', replacement='new' if boundary == 'replacement_at' else None,
                    jobs=[], archived=[])
    root_id = 'runner-1234abcd'
    root = {'session': SID, 'project': 'AADS', 'job_id': root_id, 'status': 'done', 'phase': phase,
            'created_at': NOW - timedelta(seconds=110), 'instruction': with_rdoc_block(approved, root_id)}
    db.jobs.append(root)

    exact = {**root, 'status': 'done', 'phase': 'verify_only_passed', 'instruction': approved,
             'created_at': NOW - timedelta(seconds=105)}
    for job_id, mismatch in [
        ('runner-aaaa1234', {'project': 'GO100'}),
        ('runner-aaaa1235', {'session': uuid4()}),
        ('runner-aaaa1236', {'tenant': str(uuid4())}),
        ('runner-aaaa1237', {'instruction': approved + '추가 범위'}),
        ('runner-aaaa1238', {'created_at': db.row[boundary]}),
        ('runner-aaaa1239', {'created_at': db.row[boundary] + timedelta(seconds=1)}),
    ]:
        db.jobs.append({**exact, 'job_id': job_id, **mismatch})
    db.jobs.append({**exact, 'job_id': 'runner-aaaa1240', 'phase': phase})
    status, reason = await outcome(db)
    assert status == 'skipped' and root_id in reason

    resubmission = {**exact, 'job_id': 'runner-aaaa1241', 'status': 'queued', 'phase': 'queued',
                    'created_at': NOW - timedelta(seconds=100)}
    db.jobs.append({**exact, 'job_id': 'runner-aaaa1242', 'created_at': NOW - timedelta(seconds=90)})
    db.archived.append(resubmission)
    status, reason = await outcome(db)
    assert status == 'in_progress' and resubmission['job_id'] in reason

    resubmission.update(status='done', phase='verify_only_passed')
    assert await outcome(db) == ('completed', f"실행 확인 · 작업 {resubmission['job_id']} · 검증 통과")


@pytest.mark.parametrize('phase', ['cancelled', 'rejected_done'])
@pytest.mark.parametrize('boundary', ['expires_at', 'replacement_at'])
@pytest.mark.asyncio
async def test_submit_handoff_skips_cancelled_link_before_exact_resubmission(phase, boundary):
    approved = 'TITLE: 승인된 검증\nVERIFY_ONLY: true'
    scope = _card_policy_metadata(step('pipeline_runner_submit', {'project': 'AADS', 'instruction': approved}))
    root = {'session': SID, 'project': 'AADS', 'job_id': 'runner-1234abcd', 'status': 'done',
            'phase': phase, 'created_at': NOW - timedelta(seconds=110), 'instruction': approved}
    linked = {**root, 'job_id': 'runner-aaaa1234', 'created_at': NOW - timedelta(seconds=100),
              'instruction': f"REWORK_OF: {root['job_id']}"}
    db = EvidenceDB(scope, expired=boundary == 'expires_at', replacement='new' if boundary == 'replacement_at' else None,
                    jobs=[root], archived=[linked])
    # With no valid exact resubmission, retain the original cancelled root outcome.
    assert (await outcome(db))[0:1] == ('skipped',)
    assert root['job_id'] in (await outcome(db))[1]
    resubmission = {**root, 'job_id': 'runner-aaaa1235', 'phase': 'verify_only_passed',
                    'created_at': db.row[boundary], 'instruction': approved}
    db.jobs.append(resubmission)
    assert root['job_id'] in (await outcome(db))[1]
    resubmission['created_at'] = NOW - timedelta(seconds=90)
    assert await outcome(db) == ('completed', f"실행 확인 · 작업 {resubmission['job_id']} · 검증 통과")
    linked.update(phase='verify_only_passed')
    assert await outcome(db) == ('completed', f"실행 확인 · 작업 {linked['job_id']} · 검증 통과")


@pytest.mark.parametrize('root_phase', ['cancelled', 'rejected_done', 'review_failed', 'running'])
@pytest.mark.asyncio
async def test_submit_handoff_prefers_explicit_lineage_over_exact_resubmission(root_phase):
    approved = 'TITLE: 승인된 검증\nVERIFY_ONLY: true'
    scope = _card_policy_metadata(step('pipeline_runner_submit', {'project': 'AADS', 'instruction': approved}))
    root = {'session': SID, 'project': 'AADS', 'job_id': 'runner-1234abcd',
            'status': 'done' if root_phase in ('cancelled', 'rejected_done') else root_phase, 'phase': root_phase,
            'created_at': NOW - timedelta(seconds=100), 'instruction': approved}
    resubmission = {**root, 'job_id': 'runner-aaaa1234', 'status': 'done', 'phase': 'verify_only_passed',
                    'created_at': NOW - timedelta(seconds=90)}
    db = EvidenceDB(scope, expired=True, jobs=[resubmission, root], archived=[])
    linked = {**root, 'job_id': 'runner-aaaa1235', 'status': 'review_failed', 'phase': 'review_failed',
              'created_at': NOW - timedelta(seconds=50), 'instruction': f"REWORK_OF: {root['job_id']}"}
    db.archived.append(linked)

    status, reason = await outcome(db)
    assert status == 'failed' and linked['job_id'] in reason
    linked.update(status='done', phase='verify_only_passed')
    assert await outcome(db) == ('completed', f"실행 확인 · 작업 {linked['job_id']} · 검증 통과")


@pytest.mark.asyncio
async def test_execution_before_expiry_or_replacement_preserves_evidence():
    scope = _card_policy_metadata(step('db_safe_write', INPUT))
    ev = {'session': SID, 'created_at': NOW - timedelta(seconds=90),
          'fingerprint': db_write_fingerprint(INPUT), 'success': True}
    assert (await outcome(EvidenceDB(scope, expired=True, replacement='new-card', evidence=ev)))[0] == 'completed'
    assert (await outcome(EvidenceDB(scope, replacement='new-card', evidence={
        **ev, 'created_at': NOW - timedelta(seconds=15),
    })))[0] == 'skipped'
