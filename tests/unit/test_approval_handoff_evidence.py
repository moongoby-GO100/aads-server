import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from app.services import runner_todo_sync as sync
from app.services.approval_evidence import db_write_fingerprint
from app.services.document_refs import with_rdoc_block
from app.services.llmops_chat_hook import pair_tool_calls
from app.services.next_step_proposals import _card_policy_metadata

NOW = datetime.now(timezone.utc)
SID = uuid4()
INPUT = {'sql': 'UPDATE widgets SET value=$1', 'params': [7], 'project': 'AADS'}


class EvidenceDB:
    def __init__(self, scope, *, decision='approved', expired=False, replacement=None, evidence=None):
        self.scope = scope
        self.row = {'decision': decision, 'decided_at': NOW - timedelta(minutes=2),
                    'expires_at': NOW + timedelta(minutes=-1 if expired else 2),
                    'approval_scope': scope, 'replacement': replacement,
                    'replacement_at': NOW - timedelta(seconds=30) if replacement else None}
        self.evidence = evidence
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
            return {'id': 'audit-1'} if ev.get('fingerprint') == args[3] and ev.get('success') else None
        if 'deploy_runs' in sql:
            if (args[3] and ev.get('job_id') != args[3]) or (args[4] and ev.get('sha') != args[4]):
                return None
            return {'id': 42, 'runner_job_id': ev.get('job_id'), 'release_sha': ev.get('sha')}
        raise AssertionError(sql)

    async def fetch(self, sql, session, decided, end, project, instruction, instruction_hash):
        self.calls.append((sql, (session, decided, end, project, instruction, instruction_hash)))
        assert 'FROM pipeline_jobs' in sql and 'chat_session_id=$1::uuid::text' in sql
        assert isinstance(session, UUID)
        ev = self.evidence
        if not ev or ev['session'] != session or not decided < ev['created_at'] < end:
            return []
        if ev['project'] != project or (ev['instruction'] != instruction
                                        and ev.get('instruction_hash') != instruction_hash):
            return []
        return [{'job_id': ev['job_id'], 'instruction': ev['instruction']}]


async def outcome(db):
    return await sync._handoff_outcome(db, {'session_id': SID, 'status': 'pending'},
                                       {'card_id': str(uuid4())}, NOW)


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
    assert 'confirmed_db_write' not in paired({'success': True}, is_error=True).get('metadata', {})
    assert 'confirmed_db_write' not in pair_tool_calls([use])[0].get('metadata', {})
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
async def test_direct_cards_keep_existing_successor_path_after_expiry_or_replacement():
    for tool in ('pipeline_runner_submit', 'pipeline_runner_approve', 'canonical_document_register'):
        assert await outcome(EvidenceDB({'policy_tool_raw': tool}, expired=True, replacement='new')) is None


@pytest.mark.asyncio
async def test_pipeline_evidence_requires_exact_target_tool_session_and_time():
    instruction = 'TASK: run custom_handoff for target alpha'
    scope = _card_policy_metadata(step('custom_handoff', {'project': 'AADS', 'instruction': instruction}))
    ev = {'session': SID, 'created_at': NOW - timedelta(minutes=1), 'project': 'AADS',
          'instruction': instruction, 'job_id': 'runner-1234abcd'}
    assert await outcome(EvidenceDB(scope, evidence=ev)) == ('completed', '실행 근거 · 작업 runner-1234abcd')
    for field, bad in [('session', uuid4()), ('created_at', NOW - timedelta(minutes=3)),
                       ('project', 'OTHER'), ('instruction', instruction + ' changed')]:
        assert (await outcome(EvidenceDB(scope, evidence={**ev, field: bad})))[0] == 'pending'
    assert 'handoff_pipeline_target' not in _card_policy_metadata(
        step('custom_handoff', {'project': 'AADS', 'instruction': 'unrelated target'}))


@pytest.mark.asyncio
async def test_pipeline_evidence_accepts_only_the_exact_generated_storage_suffix():
    from app.api.pipeline_runner import _compute_instruction_hash

    instruction = 'TASK: run custom_handoff for target alpha\n'
    scope = _card_policy_metadata(step('custom_handoff', {'project': 'AADS', 'instruction': instruction}))
    job_id = 'runner-1234abcd'
    stored = with_rdoc_block(instruction, job_id)
    ev = {'session': SID, 'created_at': (NOW - timedelta(minutes=1)).astimezone(timezone(timedelta(hours=9))),
          'project': 'AADS', 'instruction': stored, 'job_id': job_id,
          'instruction_hash': _compute_instruction_hash('AADS', instruction)}
    assert await outcome(EvidenceDB(scope, evidence=ev)) == ('completed', '실행 근거 · 작업 runner-1234abcd')
    assert (await outcome(EvidenceDB(scope, evidence={**ev, 'instruction': stored + 'extra'})))[0] == 'pending'
    assert (await outcome(EvidenceDB({**scope, 'policy_tool_raw': 'other'}, evidence=ev)))[0] == 'pending'


@pytest.mark.asyncio
async def test_execution_before_expiry_or_replacement_preserves_evidence():
    scope = _card_policy_metadata(step('db_safe_write', INPUT))
    ev = {'session': SID, 'created_at': NOW - timedelta(seconds=90),
          'fingerprint': db_write_fingerprint(INPUT), 'success': True}
    assert (await outcome(EvidenceDB(scope, expired=True, replacement='new-card', evidence=ev)))[0] == 'completed'
    assert (await outcome(EvidenceDB(scope, replacement='new-card', evidence={
        **ev, 'created_at': NOW - timedelta(seconds=15),
    })))[0] == 'skipped'
