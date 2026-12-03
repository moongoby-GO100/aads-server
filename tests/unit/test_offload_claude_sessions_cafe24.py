"""offload_claude_sessions_cafe24.sh — 7일 넘은 세션 기록을 이관·검증한 뒤에만 지운다."""
import fcntl
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/offload_claude_sessions_cafe24.sh'

# ssh 대역: 마지막 인자를 로컬 bash 로 실행해 원격(카페24)을 tmp 디렉터리로 흉내낸다.
FAKE_SSH = r'''#!/bin/bash
cmd="${@: -1}"
printf 'SSH %s\n' "$cmd" >> "$CALLS"
if [[ -n "${FAKE_FAIL_UPLOAD:-}" && "$cmd" == *'cat >'* ]]; then cat >/dev/null; exit 255; fi
if [[ -n "${FAKE_COUNT_SHORT:-}" && "$cmd" == *'tar -tzf'* ]]; then echo 1; exit 0; fi
bash -c "$cmd"; rc=$?
if [[ "$cmd" == *'cat >'* ]]; then
    [[ -n "${FAKE_CORRUPT:-}" ]] && printf x >> "$(ls "$FAKE_RDIR"/*.partial)"
    [[ -n "${FAKE_TOUCH:-}" ]] && touch "$FAKE_TOUCH"
fi
exit $rc
'''

OLD = time.time() - 10 * 86400


def make(src, rel, old):
    path = src / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'{{"rel": "{rel}"}}\n' * 50)
    if old:
        os.utime(path, (OLD, OLD))
    return path


@pytest.fixture
def setup(tmp_path):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    (bindir / 'ssh').write_text(FAKE_SSH)
    (bindir / 'ssh').chmod(0o755)
    src = tmp_path / 'projects'
    files = {
        'old_a': make(src, '-app/a.jsonl', True),
        'old_b': make(src, '-app/b.jsonl', True),
        'old_sub': make(src, '-app/s1/subagents/c.jsonl', True),
        'new': make(src, '-app/new.jsonl', False),
        'other': make(src, '-app/notes.txt', True),
    }
    rdir = tmp_path / 'remote'
    env = {
        **os.environ,
        'PATH': f'{bindir}:{Path(sys.executable).parent}:/usr/bin:/bin',
        'CALLS': str(tmp_path / 'calls'),
        'FAKE_RDIR': str(rdir),
        'CLAUDE_SESSION_OFFLOAD_SRC': str(src),
        'CLAUDE_SESSION_OFFLOAD_RDIR': str(rdir),
        'CLAUDE_SESSION_OFFLOAD_WORK': str(tmp_path / 'work'),
        'CLAUDE_SESSION_OFFLOAD_LOCK': str(tmp_path / 'offload.lock'),
    }
    return env, src, rdir, files, tmp_path


def run(env, **extra):
    return subprocess.run(['timeout', '60', 'bash', str(SCRIPT)], env={**env, **extra},
                          capture_output=True, text=True, timeout=70)


def test_archives_verifies_then_deletes_only_old_jsonl(setup):
    env, src, rdir, files, tmp = setup
    proc = run(env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    archives = list(rdir.glob('claude-sessions-older7d-*.tar.gz'))
    assert len(archives) == 1 and not list(rdir.glob('*.partial'))
    with tarfile.open(archives[0]) as tar:
        names = sorted(n for n in tar.getnames() if n.endswith('.jsonl'))
    assert names == ['./-app/a.jsonl', './-app/b.jsonl', './-app/s1/subagents/c.jsonl']
    for key in ('old_a', 'old_b', 'old_sub'):
        assert not files[key].exists()
    assert files['new'].exists() and files['other'].exists()
    assert not (src / '-app/s1').exists()          # 빈 하위 폴더 정리
    assert (src / '-app').is_dir()                 # 프로젝트 폴더는 유지
    assert 'verified' in proc.stdout and 'DONE archived=3 deleted=3 remaining=1' in proc.stdout
    assert list((tmp / 'work').iterdir()) == []    # 로컬 tar·목록 정리


def test_nothing_old_is_noop(setup):
    env, src, rdir, files, tmp = setup
    for key in ('old_a', 'old_b', 'old_sub'):
        files[key].unlink()
    proc = run(env)
    assert proc.returncode == 0
    assert 'nothing older than 7d' in proc.stdout
    assert not Path(env['CALLS']).exists()


@pytest.mark.parametrize('extra,message', [
    ({'FAKE_FAIL_UPLOAD': '1'}, 'upload failed'),
    ({'FAKE_CORRUPT': '1'}, 'sha256 mismatch'),
    ({'FAKE_COUNT_SHORT': '1'}, 'count mismatch local=3 remote=1'),
])
def test_verification_failure_keeps_local_files(setup, extra, message):
    env, src, rdir, files, tmp = setup
    proc = run(env, **extra)
    assert proc.returncode == 1, proc.stdout
    assert message in proc.stdout and 'local files kept' in proc.stdout
    for path in files.values():
        assert path.exists()
    assert not list(rdir.glob('*.tar.gz'))         # 확정된 이름의 아카이브 없음
    assert list((tmp / 'work').iterdir()) == []


def test_file_written_during_transfer_is_kept(setup):
    env, src, rdir, files, tmp = setup
    proc = run(env, FAKE_TOUCH=str(files['old_b']))
    assert proc.returncode == 0, proc.stdout
    assert files['old_b'].exists()
    assert not files['old_a'].exists()
    assert 'DONE archived=3 deleted=2' in proc.stdout


def test_lock_held_skips(setup):
    env, *_ = setup
    with open(env['CLAUDE_SESSION_OFFLOAD_LOCK'], 'w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        proc = run(env)
    assert proc.returncode == 3
    assert 'SKIP already running' in proc.stdout


def test_invalid_days_fails(setup):
    env, src, rdir, files, tmp = setup
    proc = run(env, CLAUDE_SESSION_OFFLOAD_DAYS='0')
    assert proc.returncode == 1
    assert files['old_a'].exists()


def test_custom_days_window(setup):
    env, src, rdir, files, tmp = setup
    proc = run(env, CLAUDE_SESSION_OFFLOAD_DAYS='30')
    assert proc.returncode == 0
    assert 'nothing older than 30d' in proc.stdout
    assert files['old_a'].exists()
