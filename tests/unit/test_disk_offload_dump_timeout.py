"""실제 DB 없이 전체 스크립트의 덤프 실패/정리 경로를 검증한다."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / 'scripts/disk_offload_cafe24.sh'


@pytest.mark.parametrize('mode', ['local', 'stream'])
@pytest.mark.parametrize('dry_run', [False, True])
def test_timeout_cleanup(tmp_path, mode, dry_run):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    calls = tmp_path / 'calls'
    bodies = {
        'docker': '''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
if [[ "$*" == *'pg_dump --lock-wait'* ]]; then printf partial; exit 124; fi
if [[ "$*" == *pg_terminate_backend* ]]; then echo 1; fi
''',
        'ssh': '''#!/bin/bash
printf 'SSH %s\\n' "${@: -1}" >> "$CALLS"
[[ "${@: -1}" == umask* ]] && cat >/dev/null
[[ "${@: -1}" == *'find '* ]] && echo /remote/20261124/postgres/aads_20261124.dump
exit 0
''',
        'df': '''#!/bin/bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\nfake 999999999 0 %s 0%% /\\n' "$FREE_KB"
''',
    }
    for name, body in bodies.items():
        f = bindir / name
        f.write_text(body)
        f.chmod(0o755)
    script = tmp_path / 'offload.sh'
    dumps = tmp_path / 'dumps'
    text = SCRIPT.read_text().replace('WORKTREES="/root/aads/.worktrees"', f'WORKTREES="{tmp_path}/absent"')
    text = text.replace('DUMPS="/root/aads/backups/disk_offload"', f'DUMPS="{dumps}"')
    text = text.replace('/tmp/aads-disk-offload.lock', str(tmp_path / 'offload.lock'))
    script.write_text(text)
    log = tmp_path / 'log'
    env = dict(os.environ, PATH=f'{bindir}:/usr/bin:/bin', CALLS=str(calls),
               AADS_OFFLOAD_LOG=str(log), AADS_OFFLOAD_PHASE_GAP_SEC='0',
               AADS_DEPLOY_FLOCKFILE=str(tmp_path / 'deploy.lock'),
               AADS_OFFLOAD_DUMP_TIMEOUT='42', FREE_KB='999999999' if mode == 'local' else '0')
    proc = subprocess.run(['timeout', '20', 'bash', str(script)] + (['--dry-run'] if dry_run else []),
                          env=env, capture_output=True, text=True, timeout=25)
    commands = calls.read_text() if calls.exists() else ''
    if dry_run:
        assert proc.returncode == 0
        assert 'pg_terminate_backend' not in commands
        assert 'pg_dump --lock-wait-timeout' not in commands
        return
    assert proc.returncode == 1, log.read_text()
    assert '-e PGAPPNAME=aads_disk_offload_' in commands
    assert 'timeout -s TERM -k 60 42 pg_dump --lock-wait-timeout=60s' in commands
    queries = [line for line in commands.splitlines() if 'pg_terminate_backend' in line]
    assert queries
    assert all("application_name = 'aads_disk_offload_" in q for q in queries)
    assert "application_name = 'pg_dump'" not in commands
    assert 'CLEANUP terminated_backends=1' in log.read_text()
    assert 'DUMP start elapsed=0s rc=0 mode=' + mode in log.read_text()
    assert 'rc=124 mode=' + mode in log.read_text()
    assert 'last_success=20261124' in commands and '일째 미백업' in commands
    assert not list(dumps.glob('*.partial*'))
    if mode == 'stream':
        assert "SSH rm -f -- '" in commands and '.partial.' in commands
