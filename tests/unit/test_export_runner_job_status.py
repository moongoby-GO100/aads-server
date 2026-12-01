"""export_runner_job_status.sh: RUNNER_STATUS_EXPORT_COMPLETED 스위치.

실제 psql/docker/ssh/scp 는 호출하지 않는다 — PATH 를 가짜 실행 파일만 있는 디렉터리로 제한한다.
BASELINE 은 스위치 도입 전(origin/main 4153e5e7 계열) 스크립트 원문이다. 스위치 0 의 stdout·stderr·rc 와
원격 호출 기록이 이것과 바이트 단위로 같아야 한다.
"""
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/export_runner_job_status.sh'

BASELINE = r'''#!/usr/bin/env bash
# Export only job ids and statuses; install each remote snapshot atomically.
set -euo pipefail
umask 077
snapshot="$(mktemp)"
trap 'rm -f -- "$snapshot"' EXIT
sql="SELECT job_id || '|' || status FROM pipeline_jobs WHERE job_id LIKE 'runner-%'
UNION ALL
SELECT a.job_id || '|' || (a.row_data->>'status') FROM pipeline_jobs_archive a
WHERE a.job_id LIKE 'runner-%'
AND NOT EXISTS (SELECT 1 FROM pipeline_jobs p WHERE p.job_id = a.job_id)"
pg_container="${PG_CONTAINER-aads-postgres}"
psql_args=()
if [[ -n "${PGHOST:-}" ]]; then
    psql_args+=(-h "$PGHOST")
    [[ -z "${PGPORT:-}" ]] || psql_args+=(-p "$PGPORT")
    [[ -z "${PGUSER:-}" ]] || psql_args+=(-U "$PGUSER")
    [[ -z "${PGDATABASE:-}" ]] || psql_args+=(-d "$PGDATABASE")
fi
if [[ -n "$pg_container" ]] && command -v docker >/dev/null 2>&1 &&
    timeout 10 docker exec "$pg_container" psql -U "${PGUSER:-aads}" -d "${PGDATABASE:-aads}" -X -qAtc "$sql" > "$snapshot" 2>/dev/null; then
    :
elif ! timeout 10 psql "${psql_args[@]}" -X -qAtc "$sql" > "$snapshot" 2>/dev/null; then
    echo '[runner-status] query failed' >&2
    exit 1
fi
# Never distribute an empty or malformed snapshot.
if [[ ! -s "$snapshot" ]] || ! awk '!/^runner-[0-9a-zA-Z_-]+\|[a-z][a-z0-9_]*$/ {bad=1} END {exit bad}' "$snapshot"; then
    echo '[runner-status] empty or invalid query result' >&2
    exit 1
fi
read -r -a targets <<< "${RUNNER_STATUS_TARGETS:-root@5.104.86.14}"
(( ${#targets[@]} > 0 )) || exit 2
for target in "${targets[@]}"; do
    [[ "$target" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$ ]] || { echo '[runner-status] invalid target' >&2; exit 2; }
done
for target in "${targets[@]}"; do
    # Unique staging path prevents overlapping exports from mixing snapshots.
    remote_tmp="$(timeout 10 ssh -o BatchMode=yes -o ConnectTimeout=5 "$target" 'umask 077; mkdir -p /var/lib/aads-runner && mktemp /var/lib/aads-runner/.job_status.XXXXXXXXXX' 2>/dev/null)" || { echo '[runner-status] remote preparation failed' >&2; exit 1; }
    [[ "$remote_tmp" =~ ^/var/lib/aads-runner/\.job_status\.[a-zA-Z0-9]+$ ]] || exit 1
    if ! timeout 30 scp -q -o BatchMode=yes -o ConnectTimeout=5 "$snapshot" "$target:$remote_tmp" 2>/dev/null; then
        timeout 10 ssh -o BatchMode=yes -o ConnectTimeout=5 "$target" "rm -f -- '$remote_tmp'" >/dev/null 2>&1 || true
        echo '[runner-status] transfer failed' >&2
        exit 1
    fi
    if ! timeout 10 ssh -o BatchMode=yes -o ConnectTimeout=5 "$target" "mv -f -- '$remote_tmp' /var/lib/aads-runner/job_status.txt" 2>/dev/null; then
        echo '[runner-status] atomic replacement failed' >&2
        exit 1
    fi
done
'''


def _run(tmp_path, script_text, rows, switch=None):
    """가짜 psql 이 rows 를 그대로 내보낸다. 반환: (rc, stdout, stderr, calls, uploaded, sql)."""
    work = Path(tempfile.mkdtemp(dir=tmp_path))
    bin_dir = work / 'bin'
    bin_dir.mkdir()
    for name in ('mktemp', 'rm', 'awk', 'timeout', 'cp', 'cat'):
        (bin_dir / name).symlink_to(shutil.which(name))
    rows_file = work / 'rows'
    rows_file.write_bytes(rows.encode())
    uploaded = work / 'uploaded'
    calls = work / 'calls'
    sqlfile = work / 'sql'
    fakes = {
        # psql -X -qAtc SQL  → SQL 은 마지막 인자
        'psql': f'for last; do :; done; printf %s "$last" > "{sqlfile}"; cat "{rows_file}"',
        'scp': f'echo "scp $*" | sed -e "s#{work}#W#g" -e "s#/tmp/tmp[.][A-Za-z0-9]*#SNAP#g" >> "{calls}"; cp "$6" "{uploaded}"',
        'ssh': f'''echo "ssh $*" | sed "s#{work}#W#g" >> "{calls}"
case "$*" in *mktemp*) echo /var/lib/aads-runner/.job_status.ABC123 ;; esac''',
        'sed': f'exec {shutil.which("sed")} "$@"',
    }
    for name, body in fakes.items():
        p = bin_dir / name
        p.write_text('#!/bin/sh\n' + body + '\n')
        p.chmod(0o755)
    script = work / 'export.sh'
    script.write_text(script_text)
    env = {'PATH': str(bin_dir), 'PG_CONTAINER': '', 'RUNNER_STATUS_TARGETS': 'root@test-host'}
    if switch is not None:
        env['RUNNER_STATUS_EXPORT_COMPLETED'] = switch
    r = subprocess.run(['/bin/bash', str(script)], env=env, capture_output=True, timeout=20)
    read = lambda p: p.read_bytes() if p.exists() else b''  # noqa: E731
    return r.returncode, r.stdout, r.stderr, read(calls), read(uploaded), read(sqlfile)


ROWS2 = 'runner-one|done\nrunner-two|error\n'
ROWS4 = 'runner-one|done|x|1700000000\nrunner-two|error|x|\nrunner-three|error|x|1700000001\n'


@pytest.mark.parametrize('switch', [None, '0', ''])
@pytest.mark.parametrize('rows', [ROWS2, 'invalid\n', ROWS4, '', 'runner-one|done|x|abc\n'])
def test_switch_off_identical_to_baseline(tmp_path, rows, switch):
    """스위치 0(기본·미설정·빈 값): SQL·검증·출력·stderr·원격 호출이 원본과 바이트 단위로 같다."""
    new = _run(tmp_path, SCRIPT.read_text(), rows, switch)
    old = _run(tmp_path, BASELINE, rows, None)
    assert new == old


def test_switch_off_rejects_four_columns(tmp_path):
    rc, _, err, calls, uploaded, _ = _run(tmp_path, SCRIPT.read_text(), ROWS4, '0')
    assert rc != 0
    assert b'empty or invalid query result' in err
    assert calls == b'' and uploaded == b''


def test_switch_on_exports_four_columns(tmp_path):
    rc, out, err, calls, uploaded, sql = _run(tmp_path, SCRIPT.read_text(), ROWS4, '1')
    assert rc == 0
    assert err == b'' and out == b''  # awk 경고 포함, stderr 비어 있다
    assert uploaded == ROWS4.encode()
    assert b'completed_epoch' not in sql and b"row_data->>'completed_at'" in sql
    assert b'EXTRACT(EPOCH FROM completed_at)' in sql
    assert b"COALESCE(phase, '')" in sql
    assert b"row_data->>'phase'" in sql
    assert b'mv -f' in calls


@pytest.mark.parametrize('rows', [
    'runner-one|done|x|abc\n',          # 반려 ① 회귀: 구분자가 OR 로 해석되면 통과했다
    'runner-one|done\n',               # 2열
    'x|done||1\n',                      # job id 접두 불일치
    'runner-one|done|x|123456789012\n',  # 12자리 epoch
    'runner-one|done|x|1|2\n',           # 4열
    'runner-one|Done|x|1\n',             # 대문자 상태
    'runner-one|done|x|1\nrunner-two|done\n',  # 4열 + 2열 혼합
    'runner-one|done|1\n',  # 3열
    '',
])
def test_switch_on_rejects_bad_snapshots(tmp_path, rows):
    rc, _, err, calls, uploaded, _ = _run(tmp_path, SCRIPT.read_text(), rows, '1')
    assert rc != 0
    assert b'empty or invalid query result' in err
    assert b'warning' not in err
    assert calls == b'' and uploaded == b''


def test_switch_on_accepts_11_digit_epoch(tmp_path):
    rc, _, err, _, uploaded, _ = _run(tmp_path, SCRIPT.read_text(), 'runner-one|done|x|12345678901\n', '1')
    assert rc == 0 and err == b'' and uploaded == b'runner-one|done|x|12345678901\n'


def test_no_awk_v_regex_in_switch_on_validation():
    """반려 ① 원인(awk -v 로 정규식 전달)이 검증 줄에 없다."""
    text = SCRIPT.read_text()
    assert 'awk -v re=' not in text
    assert not [ln for ln in text.splitlines() if 'awk' in ln and ' -v ' in ln and not ln.lstrip().startswith('#')]
