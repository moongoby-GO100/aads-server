"""registry_retention_weekly.sh — 보호 목록 생성 → 42 반영 → apply 묶음과 배포 중 건너뜀."""
import fcntl
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/registry_retention_weekly.sh'

FAKES = {
    # 보호 목록 생성기 대역: FAKE_GEN_RC 로 실패를 흉내낸다.
    'gen.py': '''import sys
if len(sys.argv) != 3 or sys.argv[1] != "--output":
    sys.exit(9)
rc = int(__import__("os").environ.get("FAKE_GEN_RC", "0"))
if rc == 0:
    open(sys.argv[2], "w").write("# header\\naads-server@sha256:" + "1" * 64 + "  # slot\\n")
sys.exit(rc)
''',
    'ssh': '''#!/bin/bash
cmd="${@: -1}"
printf 'SSH %s\\n' "$cmd" >> "$CALLS"
if [[ "$cmd" == *'cat > '* ]]; then
    cat > "$REMOTE_FILE"
    if [[ -n "${FAKE_BAD_SHA:-}" ]]; then echo "deadbeef  /etc/aads/registry-protected.txt"
    else sha256sum "$REMOTE_FILE" | sed 's#  .*#  /etc/aads/registry-protected.txt#'; fi
    exit 0
fi
if [[ "$cmd" == *'--apply'* ]]; then
    echo '{"repository": "aads-server", "digest": "sha256:a", "action": "deleted"}'
    echo '{"repository": "aads-server", "digest": "sha256:b", "parent": "sha256:a", "action": "deleted-child"}'
    echo "remote stderr line" >&2
    exit "${FAKE_APPLY_RC:-0}"
fi
exit 0
''',
    # 두 번째 확인에서만 배포가 잡히게 하려면 FAKE_PGREP_BUSY_ON=N (N번째 deploy.sh 조회부터 busy)
    'pgrep': '''#!/bin/bash
printf 'PGREP %s\\n' "$*" >> "$CALLS"
if [[ "$*" == *deploy* ]]; then
    n=$(( $(cat "$PGREP_COUNT" 2>/dev/null || echo 0) + 1 )); echo $n > "$PGREP_COUNT"
    if [[ -n "${FAKE_PGREP_BUSY_ON:-}" ]] && (( n >= FAKE_PGREP_BUSY_ON )); then echo 123; exit 0; fi
fi
exit 1
''',
    'docker': '''#!/bin/bash
printf 'DOCKER %s\\n' "$*" >> "$CALLS"
[[ -n "${FAKE_DB_FAIL:-}" ]] && exit 2
echo "${FAKE_DB_ROWS:-0}"
''',
    'curl': '''#!/bin/bash
printf 'CURL %s\\n' "$*" >> "$CALLS"
exit "${FAKE_CURL_RC:-0}"
''',
}


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    for name, body in FAKES.items():
        target = (tmp_path / name) if name.endswith('.py') else (bindir / name)
        target.write_text(body)
        target.chmod(0o755)
    return {
        **os.environ,
        'PATH': f'{bindir}:{Path(sys.executable).parent}:/usr/bin:/bin',
        'CALLS': str(tmp_path / 'calls'),
        'PGREP_COUNT': str(tmp_path / 'pgrep_count'),
        'REMOTE_FILE': str(tmp_path / 'remote_protected.txt'),
        'AADS_REGISTRY_PROTECT_GEN': str(tmp_path / 'gen.py'),
        'AADS_REGISTRY_WEEKLY_LOCK': str(tmp_path / 'weekly.lock'),
        'AADS_DEPLOY_FLOCKFILE': str(tmp_path / 'deploy.flock'),
        'AADS_REGISTRY_LOG_DIR': str(tmp_path / 'logs'),
    }


def run(env, **extra):
    proc = subprocess.run(['timeout', '30', 'bash', str(SCRIPT)], env={**env, **extra},
                          capture_output=True, text=True, timeout=40)
    calls = Path(env['CALLS']).read_text() if Path(env['CALLS']).exists() else ''
    return proc, calls


def apply_calls(calls):
    return [line for line in calls.splitlines() if line.startswith('SSH') and '--apply' in line]


def test_happy_path_generates_installs_verifies_and_applies(env):
    proc, calls = run(env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    remote = Path(env['REMOTE_FILE']).read_bytes()
    assert b'aads-server@sha256:' + b'1' * 64 in remote
    assert 'sha256 match' in proc.stdout
    applies = apply_calls(calls)
    assert len(applies) == 1
    assert ('python3 /opt/aads/registry_retention.py --apply --gc --gc-timeout 7200 '
            '--protect-file /etc/aads/registry-protected.txt') in applies[0]
    assert 'timeout -s TERM 10800' in applies[0]
    # 설치(cat) 가 apply 보다 먼저다.
    ssh_lines = [line for line in calls.splitlines() if line.startswith('SSH')]
    assert 'cat > ' in ssh_lines[0] and '--apply' in ssh_lines[1]
    assert 'DONE deleted=1 children=1' in proc.stdout
    assert 'CURL' in calls
    logs = list(Path(env['AADS_REGISTRY_LOG_DIR']).glob('*.out'))
    assert len(logs) == 1 and 'deleted' in logs[0].read_text()
    # 배포 확인을 두 번 한다(생성 전, apply 직전).
    assert calls.count("deploy_runs WHERE status IN ('queued','running','verifying','syncing_standby')") == 2


def test_skips_when_deploy_flock_held(env):
    with open(env['AADS_DEPLOY_FLOCKFILE'], 'w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        proc, calls = run(env)
    assert proc.returncode == 3
    assert 'SKIP deploy in progress (before): deploy flock held' in proc.stdout
    assert 'SSH' not in calls


@pytest.mark.parametrize('extra,reason', [
    ({'FAKE_PGREP_BUSY_ON': '1'}, 'deploy.sh process running'),
    ({'FAKE_DB_ROWS': '2'}, 'deploy_runs active=2'),
])
def test_skips_before_touching_42_when_deploying(env, extra, reason):
    proc, calls = run(env, **extra)
    assert proc.returncode == 3, proc.stdout
    assert reason in proc.stdout
    assert 'SSH' not in calls
    assert not Path(env['REMOTE_FILE']).exists()


def test_skips_apply_when_deploy_starts_after_install(env):
    proc, calls = run(env, FAKE_PGREP_BUSY_ON='2')
    assert proc.returncode == 3, proc.stdout
    assert 'SKIP deploy in progress (before-apply)' in proc.stdout
    assert apply_calls(calls) == []


@pytest.mark.parametrize('extra,message', [
    ({'FAKE_DB_FAIL': '1'}, 'cannot determine deploy state (before): deploy_runs query failed'),
    ({'FAKE_DB_ROWS': 'ERROR'}, 'deploy_runs unexpected output'),
    ({'FAKE_GEN_RC': '1'}, 'protect list generation failed'),
])
def test_fails_closed_without_touching_42(env, extra, message):
    proc, calls = run(env, **extra)
    assert proc.returncode == 1, proc.stdout
    assert message in proc.stdout
    assert 'SSH' not in calls


def test_sha_mismatch_blocks_apply(env):
    proc, calls = run(env, FAKE_BAD_SHA='1')
    assert proc.returncode == 1
    assert 'sha256 mismatch' in proc.stdout
    assert apply_calls(calls) == []


def test_apply_failure_reports_and_fails(env):
    proc, calls = run(env, FAKE_APPLY_RC='1')
    assert proc.returncode == 1
    assert 'FAIL apply rc=1 deleted=1 children=1' in proc.stdout
    assert 'stderr: remote stderr line' in proc.stdout
    assert 'CURL' not in calls


def test_probe_failure_after_apply_fails(env):
    proc, _ = run(env, FAKE_CURL_RC='7')
    assert proc.returncode == 1
    assert 'registry probe failed after apply' in proc.stdout


def test_second_instance_skips(env):
    with open(env['AADS_REGISTRY_WEEKLY_LOCK'], 'w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        proc, calls = run(env)
    assert proc.returncode == 3
    assert 'another registry-weekly run' in proc.stdout
    assert calls == ''


def test_missing_pgrep_fails_closed(env, tmp_path):
    (tmp_path / 'bin' / 'pgrep').unlink()
    bare = tmp_path / 'bare'
    bare.mkdir()
    for tool in ('bash', 'flock', 'cat', 'printf', 'date', 'timeout', 'mktemp', 'rm'):
        src = Path('/usr/bin') / tool
        if src.exists():
            (bare / tool).symlink_to(src)
    proc, calls = run(env, PATH=f'{tmp_path / "bin"}:{bare}')
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'pgrep missing' in proc.stdout
    assert 'SSH' not in calls


def test_installed_file_sha_matches_generated(env):
    proc, _ = run(env)
    assert proc.returncode == 0
    digest = hashlib.sha256(Path(env['REMOTE_FILE']).read_bytes()).hexdigest()
    assert f'sha256={digest}' in proc.stdout
