"""Guards for the disposable PostgreSQL harness of the work-schedule tests.

No real database or Docker is used. Static checks pin the safety contract
(relay 7d9198f6 / c27b603d); behaviour checks run the real runner functions
against PATH stubs of `docker` and `timeout` and cover the normal, rm-failure,
query-failure, residue, test-failure, skip, interrupt and isolation paths.
The verdict must be PASS/0 only when both tests passed AND cleanup of the DB
and test containers was positively confirmed.
"""
import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PARALLEL = ROOT / "tests/unit/test_obys_schedule_replace_parallel.py"
RUN_UNIT = ROOT / "scripts/run_unit_tests.sh"
RUNNER = ROOT / "scripts/run_disposable_pg_schedule_tests.sh"
IMAGE_ID = "sha256:7f5681e45237acdf546cf7cdc0dfc0ed7752ede857fda6e54f6ea21b936f8742"
DB_ID = "ab" * 32
PG_DATA = "/var/lib/postgresql/data"


def _function_source(path: Path, name: str) -> str:
    text = path.read_text()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            src = ast.get_source_segment(text, node)
            doc = node.body[0] if node.body and isinstance(node.body[0], ast.Expr) else None
            if doc is not None and isinstance(doc.value, ast.Constant):
                # The docstring explains the no-DROP rule; check executable code only.
                src = src.replace(ast.get_source_segment(text, doc), "", 1)
            return src
    raise AssertionError(f"{name} not found in {path}")


def _runner_code() -> str:
    # Executable lines only: comments and plan/echo text may describe the contract.
    return "\n".join(line for line in RUNNER.read_text().splitlines()
                     if not line.lstrip().startswith(("#", "echo ", "printf ")))


def test_concurrent_pg_test_has_no_drop_and_requires_disposable_marker_first():
    src = _function_source(PARALLEL, "test_postgres_concurrent_pattern_replacement")
    code = "\n".join(line.split("#", 1)[0] for line in src.splitlines())
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    marker = code.index("AADS_TEST_POSTGRES_DISPOSABLE")
    assert marker < code.index("asyncpg.connect(")
    assert "!= '1'" in code[marker:marker + 80]
    assert "conn.close()" in code and "admin.close()" in code
    assert "asyncio.gather(*tasks, return_exceptions=True)" in code


def test_run_unit_tests_forwards_pg_env_by_name_only():
    text = RUN_UNIT.read_text()
    block = text[text.index("ut_docker_run \\\n"):]
    block = block[:block.index('"$IMAGE"')]
    assert "    -e AADS_TEST_POSTGRES_DSN \\\n" in block
    assert "    -e AADS_TEST_POSTGRES_DISPOSABLE \\\n" in block
    assert "AADS_TEST_POSTGRES_DSN=" not in block


def test_disposable_runner_static_contract():
    text = RUNNER.read_text()
    run = text[text.index("DOCKER_RUN=("):]
    run = run[:run.index('"$PG_IMAGE_ID")') + 1]
    for flag in ("--pull never", "--network none", "--memory 512m", "--cpus 1",
                 "--pids-limit 256", "--tmpfs /var/lib/postgresql/data:rw,size=256m"):
        assert flag in run, flag
    assert not re.search(r"(\s-p\s|--publish|\s-v\s|--volume|--mount|--privileged)", run)
    assert f'PG_IMAGE_ID="{IMAGE_ID}"' in text
    code = _runner_code()
    assert "docker pull" not in code
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    # Only ids this run owns are removed; no pattern/label bulk deletion.
    targets = re.findall(r"docker rm -f -v (\S+)", code)
    assert sorted(targets) == ['"$CID"', '"$id"']
    assert "xargs" not in code
    # No "|| true" / "wc -l" that could turn a failed rm or query into success.
    assert "|| true" not in code and "wc -l" not in code
    # The PASS verdict exists once and only inside on_exit (after cleanup).
    assert code.count("verdict: PASS") == 1
    on_exit = code[code.index("on_exit() {"):]
    on_exit = on_exit[:on_exit.index("\n}\n")]
    assert "verdict: PASS" in on_exit
    assert on_exit.index("cleanup_owned") < on_exit.index("verdict: PASS")
    assert "trap on_exit EXIT" in code


def test_disposable_runner_is_dry_run_by_default_without_docker():
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}
    done = subprocess.run(["bash", str(RUNNER)], capture_output=True, text=True,
                          timeout=30, env=env, cwd=ROOT)
    assert done.returncode == 0, done.stderr
    assert "dry-run" in done.stdout and "--network none" in done.stdout
    syntax = subprocess.run(["bash", "-n", str(RUNNER)], capture_output=True, text=True, timeout=30)
    assert syntax.returncode == 0, syntax.stderr


# ---------------------------------------------------------------- stub harness

DOCKER_STUB = r'''#!/bin/bash
S="$STUB_STATE"
echo "docker $*" >>"$S/calls"
case "$1" in
  info) exit 0 ;;
  image) echo "$STUB_IMAGE_ID"; exit 0 ;;
  run) [ "$STUB_RUN_RC" = 0 ] || exit "$STUB_RUN_RC"; touch "$S/c_$STUB_DB_ID"; echo "$STUB_DB_ID"; exit 0 ;;
  exec) exit 0 ;;
  inspect)
    fmt="$3"; id="${@: -1}"
    if [[ "$fmt" == *PortBindings* ]]; then
      [ "$STUB_ISO_RC" = 0 ] || exit "$STUB_ISO_RC"
      printf '%s\n' "$STUB_NET" "$STUB_PORTS" "$STUB_BINDS" "$STUB_HMOUNTS" "$STUB_TMPFS" \
        "$STUB_IMAGE_ID" "$STUB_PRIV" "$STUB_MOUNTS"
      exit 0
    fi
    [ -e "$S/c_$id" ] || exit 1
    echo "container:$STUB_DB_ID"; exit 0 ;;
  rm)
    id="${@: -1}"
    [ -n "$STUB_RM_FAIL" ] && [ "$id" = "$STUB_RM_FAIL" ] && exit 1
    [ -n "$STUB_RM_NOOP" ] || rm -f "$S/c_$id"
    exit 0 ;;
  ps)
    [ "$STUB_PS_RC" = 0 ] || exit "$STUB_PS_RC"
    args="$*"
    if [[ "$args" == *aads.unit_test=1* ]]; then
      for f in "$S"/c_tc*; do [ -e "$f" ] && echo "${f##*/c_}"; done; exit 0
    fi
    if [[ "$args" == *"--filter id="* ]]; then
      id="${args##*id=}"; [ -e "$S/c_$id" ] && echo "$id"; exit 0
    fi
    exit 0 ;;
esac
exit 0
'''

TIMEOUT_STUB = r'''#!/bin/bash
[ -n "$STUB_TIMEOUT_RC" ] && exit "$STUB_TIMEOUT_RC"
while [[ "$1" == -* ]]; do case "$1" in -k|-s) shift 2 ;; *) shift ;; esac; done
shift
exec "$@"
'''

DRIVER = r'''set -u
export DISPOSABLE_PG_SOURCE_ONLY=1
source "$RUNNER"
run_tests() {
  case "$SCEN_TEST" in
    pass) echo "2 passed in 0.10s" >"$TEST_OUT"; return 0 ;;
    fail) echo "1 failed, 1 passed in 0.10s" >"$TEST_OUT"; return 1 ;;
    skip) echo "1 passed, 1 skipped in 0.10s" >"$TEST_OUT"; return 0 ;;
    interrupt) echo "partial" >"$TEST_OUT"; kill -TERM $$; sleep 1; return 0 ;;
  esac
}
if [ "$MODE" = cleanup_only ]; then
  CID="$STUB_DB_ID"; mkdir -p "$EVD"; LOG="$EVD/run.log"
  cleanup_owned; echo "cleanup_rc=$?"; exit 0
fi
main --execute --evidence-dir "$EVD"
'''


def _run(tmp_path, mode="execute", test="pass", test_containers=(), **stub):
    bindir = tmp_path / "bin"
    state = tmp_path / "state"
    bindir.mkdir()
    state.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("timeout", TIMEOUT_STUB)):
        path = bindir / name
        path.write_text(body)
        path.chmod(0o755)
    for cid in test_containers:
        (state / f"c_{cid}").touch()
    driver = tmp_path / "driver.sh"
    driver.write_text(DRIVER)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "RUNNER": str(RUNNER),
        "MODE": mode, "SCEN_TEST": test, "EVD": str(tmp_path / "evidence"),
        "STUB_STATE": str(state), "STUB_IMAGE_ID": IMAGE_ID, "STUB_DB_ID": DB_ID,
        "STUB_RUN_RC": "0", "STUB_ISO_RC": "0", "STUB_PS_RC": "0", "STUB_RM_FAIL": "",
        "STUB_RM_NOOP": "", "STUB_TIMEOUT_RC": "",
        "STUB_NET": "none", "STUB_PORTS": "{}", "STUB_BINDS": "null", "STUB_HMOUNTS": "null",
        "STUB_TMPFS": '{"%s":"rw,size=256m"}' % PG_DATA, "STUB_PRIV": "false",
        "STUB_MOUNTS": f"tmpfs|{PG_DATA};",
    }
    env.update({k: str(v) for k, v in stub.items()})
    done = subprocess.run(["bash", str(driver)], capture_output=True, text=True,
                          timeout=60, env=env, cwd=ROOT)
    calls = (state / "calls").read_text() if (state / "calls").exists() else ""
    remaining = sorted(p.name[2:] for p in state.glob("c_*"))
    return done, calls, remaining


def test_stub_normal_path_passes_only_after_cleanup_confirmed(tmp_path):
    done, calls, remaining = _run(tmp_path, test_containers=("tc1",))
    out = done.stdout
    assert done.returncode == 0, out + done.stderr
    assert f"docker rm -f -v tc1" in calls and f"docker rm -f -v {DB_ID}" in calls
    assert remaining == []
    assert out.index("cleanup: db container gone") < out.index("verdict: PASS")
    assert "cleanup: test containers gone" in out


@pytest.mark.parametrize("label,stub,needle", [
    ("db_rm_fails", {"STUB_RM_FAIL": DB_ID}, "db container rm failed"),
    ("query_fails", {"STUB_PS_RC": "1"}, "unknown"),
    ("residue_after_rm", {"STUB_RM_NOOP": "1"}, "db container remains"),
])
def test_stub_cleanup_failures_are_nonzero_even_when_tests_passed(tmp_path, label, stub, needle):
    done, _calls, _remaining = _run(tmp_path, **stub)
    assert done.returncode != 0, label
    assert needle in done.stdout, done.stdout
    assert "verdict: PASS" not in done.stdout
    assert "cleanup_confirmed=no" in done.stdout


def test_stub_test_container_residue_is_nonzero(tmp_path):
    done, _calls, remaining = _run(tmp_path, test_containers=("tc1",), STUB_RM_FAIL="tc1")
    assert done.returncode != 0
    assert "test containers remain" in done.stdout
    assert "verdict: PASS" not in done.stdout
    assert remaining == ["tc1"]


def test_stub_timeout_failure_never_reports_zero_remaining(tmp_path):
    # HRPayrollLead repro: every timeout-wrapped docker call fails.
    done, _calls, _remaining = _run(tmp_path, mode="cleanup_only", STUB_TIMEOUT_RC="124")
    assert "cleanup_rc=1" in done.stdout, done.stdout
    assert "unknown" in done.stdout
    assert "remaining=0" not in done.stdout


@pytest.mark.parametrize("test,rc", [("fail", 1), ("skip", 1), ("interrupt", 143)])
def test_stub_test_failure_or_interrupt_still_cleans_and_fails(tmp_path, test, rc):
    done, calls, remaining = _run(tmp_path, test=test)
    assert done.returncode == rc, done.stdout + done.stderr
    assert f"docker rm -f -v {DB_ID}" in calls
    assert remaining == []
    assert "cleanup: db container gone" in done.stdout
    assert "verdict: PASS" not in done.stdout


@pytest.mark.parametrize("mounts", [f"tmpfs|{PG_DATA};", ""])
def test_stub_isolation_accepts_tmpfs_with_or_without_mounts_entry(tmp_path, mounts):
    done, _calls, _remaining = _run(tmp_path, STUB_MOUNTS=mounts)
    assert done.returncode == 0, done.stdout
    assert "isolation: ok" in done.stdout


@pytest.mark.parametrize("stub,needle", [
    ({"STUB_MOUNTS": f"volume|{PG_DATA};"}, "mount volume"),
    ({"STUB_MOUNTS": f"tmpfs|{PG_DATA};bind|/root;"}, "mount bind"),
    ({"STUB_BINDS": '["/root:/x"]'}, "Binds="),
    ({"STUB_HMOUNTS": '[{"Type":"bind"}]'}, "HostConfig.Mounts="),
    ({"STUB_PORTS": '{"5432/tcp":[{"HostPort":"5432"}]}'}, "PortBindings="),
    ({"STUB_NET": "bridge"}, "NetworkMode=bridge"),
    ({"STUB_TMPFS": "null"}, "Tmpfs="),
    ({"STUB_PRIV": "true"}, "Privileged="),
    ({"STUB_ISO_RC": "1"}, "inspect failed"),
])
def test_stub_isolation_violations_stop_before_tests_and_clean_up(tmp_path, stub, needle):
    done, calls, remaining = _run(tmp_path, **stub)
    assert done.returncode != 0
    assert needle in done.stdout, done.stdout
    assert "tests:" not in done.stdout
    assert f"docker rm -f -v {DB_ID}" in calls and remaining == []
    assert "verdict: PASS" not in done.stdout
