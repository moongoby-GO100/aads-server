"""Runner/관리 스크립트 회귀 및 disposable PostgreSQL 원자 소비 검증."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('grant_retry_cap_exception', ROOT / 'scripts/grant_retry_cap_exception.py')
grant = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(grant)


def test_grant_is_dry_run_without_database(capsys):
    args = grant.parser().parse_args([
        '--tenant', '00000000-0000-0000-0000-00000000000a',
        '--milestone', '11111111-1111-1111-1111-111111111111',
        '--lineage', 'root', '--approval-ref', 'session/time', '--reason', 'CEO 승인',
    ])
    assert asyncio.run(grant.grant(args)) == 0
    assert json.loads(capsys.readouterr().out)['dry_run'] is True


@pytest.mark.parametrize('value', [None, '', '  '])
def test_approval_ref_required(value):
    argv = ['--tenant', '00000000-0000-0000-0000-00000000000a',
            '--milestone', '11111111-1111-1111-1111-111111111111',
            '--lineage', 'root', '--reason', 'approved']
    if value is not None:
        argv += ['--approval-ref', value]
    with pytest.raises(SystemExit):
        grant.parser().parse_args(argv)


@pytest.mark.parametrize(('outcome', 'allowed'), [
    ('cap_exceeded', False), ('exception_charged', True),
    ('already_charged', True), ('', False),
])
def test_runner_gate_with_cap_exception_text(outcome, allowed):
    source = (ROOT / 'scripts/pipeline-runner.sh').read_text()
    start = source.index('retry_execution_charge_or_abort() {')
    function = source[start:source.index('\n}\n', start) + 3]
    harness = '''
log() { :; }
record_runner_event() { :; }
db_update() { :; }
post_to_chat() { :; }
_abort_job_terminal_before_work() { :; }
db_exec() { printf '%s\\0362\\036root\\n' "$OUTCOME"; }
'''
    result = subprocess.run(['bash', '-c', harness + function + '''
OUTCOME="$1"
retry_execution_charge_or_abort runner-test session project '' $'RETRY_OF_LINK: root\nCAP_EXCEPTION: CEO approved' model
''', 'test', outcome], capture_output=True, text=True)
    assert (result.returncode == 0) == allowed
    assert 'charge_goal_retry_execution_with_exception' in function


def test_postgres_exception_one_shot_and_concurrency():
    # 기존 장부 통합시험의 안전장치(*_test DB)와 격리 schema 를 재사용한다.
    from tests.integration.test_goal_retry_execution_ledger_postgres import (
        _run, _connect, _retry_instruction, TENANT_A, MS_A, MS_B,
    )

    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        other = None
        try:
            await conn.execute('''
                ALTER TABLE pipeline_jobs ADD COLUMN project text DEFAULT 'test',
                    ADD COLUMN status text DEFAULT 'running', ADD COLUMN phase text DEFAULT 'work';
                CREATE TABLE pipeline_runner_events(job_id text, tenant_id uuid, project text,
                    event_type text, status text, phase text, metadata jsonb);
            ''')
            await conn.execute((ROOT / 'migrations/20261130_goal_retry_cap_exceptions.sql').read_text())
            async def job(name):
                # _job uses positional INSERT, so use explicit columns after fixture extension.
                await conn.execute('INSERT INTO pipeline_jobs(job_id,tenant_id,instruction) VALUES($1,$2,$3)',
                                   name, TENANT_A, _retry_instruction('root') + 'CAP_EXCEPTION: CEO\n')
            async def charge(c, name):
                return json.loads(await c.fetchval(
                    'SELECT charge_goal_retry_execution_with_exception($1)::text', name))['outcome']
            async def add(lineage='root', milestone=MS_A, ref='session/time'):
                return await conn.fetchval('''INSERT INTO goal_retry_cap_exceptions
                    (tenant_id,milestone_id,lineage,approved_by,approval_ref,reason)
                    VALUES($1,$2,$3,'CEO',$4,'approved') RETURNING id''',
                    TENANT_A, milestone, lineage, ref)
            for name in ('one', 'two', 'three', 'four', 'five', 'six'):
                await job(name)
            assert await charge(conn, 'one') == 'charged'
            assert await charge(conn, 'two') == 'charged'
            assert await charge(conn, 'three') == 'cap_exceeded'
            await add(lineage='other')
            await add(milestone=MS_B)
            assert await charge(conn, 'three') == 'cap_exceeded'
            import asyncpg
            for ref in (None, '', ' '):
                with pytest.raises((asyncpg.NotNullViolationError, asyncpg.CheckViolationError)):
                    await add(ref=ref)
            exception_id = await add()
            with pytest.raises(asyncpg.UniqueViolationError):
                await add()
            assert await charge(conn, 'three') == 'exception_charged'
            assert await conn.fetchval('SELECT consumed_by_job_id FROM goal_retry_cap_exceptions WHERE id=$1', exception_id) == 'three'
            assert await conn.fetchval('SELECT consumed_at IS NOT NULL FROM goal_retry_cap_exceptions WHERE id=$1', exception_id)
            assert await conn.fetchval("SELECT metadata->>'approval_ref' FROM pipeline_runner_events WHERE job_id='three'") == 'session/time'
            assert await charge(conn, 'three') == 'already_charged'
            assert await conn.fetchval('SELECT count(*) FROM pipeline_runner_events') == 1
            assert await charge(conn, 'four') == 'cap_exceeded'
            assert await conn.fetchval('SELECT count(*) FROM goal_retry_executions') == 2
            # 새 승인 한 건을 두 연결이 경쟁한다. winner 트랜잭션을 열어 SKIP LOCKED 를 강제한다.
            await add()
            other = await _connect(dsn, schema)
            async with conn.transaction():
                assert await charge(conn, 'five') == 'exception_charged'
                assert await asyncio.wait_for(charge(other, 'six'), 3) == 'cap_exceeded'
            assert await charge(other, 'six') == 'cap_exceeded'
            assert await conn.fetchval('SELECT count(*) FROM goal_retry_cap_exceptions WHERE consumed_at IS NOT NULL') == 2
        finally:
            if other:
                await other.close()
            await conn.close()
    _run(scenario)


@pytest.mark.parametrize('signature', [None, '(text, integer)', '(other_job text, other_cap integer)'])
def test_postgres_migration_reapply_and_unmarked_guard(signature):
    from tests.integration.test_goal_retry_execution_ledger_postgres import _run, _connect

    async def scenario(dsn, schema):
        conn = await _connect(dsn, schema)
        try:
            # 격리 schema 만 사용하여 public 동명 함수를 참조하지 않는다.
            await conn.execute(f'SET search_path TO {schema}')
            sql = (ROOT / 'migrations/20261130_goal_retry_cap_exceptions.sql').read_text()
            if signature is not None:
                await conn.execute('CREATE FUNCTION charge_goal_retry_execution_with_exception'
                                   + signature + " RETURNS jsonb LANGUAGE sql AS $$ SELECT '{}'::jsonb $$")
                import asyncpg
                async with conn.transaction():
                    with pytest.raises(asyncpg.RaiseError, match='unmarked retry cap function already exists'):
                        async with conn.transaction():
                            await conn.execute(sql)
                assert await conn.fetchval("SELECT to_regclass('goal_retry_cap_exceptions')") is None
                assert await conn.fetchval("SELECT prosrc FROM pg_proc WHERE oid = "
                                           "to_regprocedure('charge_goal_retry_execution_with_exception(text,integer)')") == " SELECT '{}'::jsonb "
            else:
                async with conn.transaction():
                    await conn.execute(sql)
                async with conn.transaction():
                    await conn.execute(sql)
                assert await conn.fetchval("SELECT to_regclass('goal_retry_cap_exceptions')") is not None
                assert await conn.fetchval("SELECT position('AADS-RETRY-CAP-CEO-ONE-SHOT' in prosrc) > 0 "
                                           "FROM pg_proc WHERE oid = "
                                           "to_regprocedure('charge_goal_retry_execution_with_exception(text,integer)')")
        finally:
            await conn.close()
    _run(scenario)
