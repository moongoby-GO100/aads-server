"""scripts/runner_finalize_pushed_job.py 단위 시험. DB 는 대역, git 은 임시 bare 저장소.

실제 SQL 실행은 tests/integration/test_runner_finalize_pushed_job_postgres.py 가 맡는다.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts" / "runner_finalize_pushed_job.py"
RUNNER = (ROOT / "scripts" / "pipeline-runner.sh").read_text(encoding="utf-8")
JOB = "runner-target01"
CARD = "12345678-1234-1234-1234-123456789abc"
GOOD = "TARGET: /root/aads/aads-server\nPUSH_ONLY:true\nDEPLOY_POLICY:push_only\n본문\n"

_spec = importlib.util.spec_from_file_location("runner_finalize_pushed_job", TOOL)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


def _git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def _bash(script, *args):
    out = subprocess.run(["bash", "-c", script, "bash", *args], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout


def _shell_function(name):
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}$", RUNNER, re.M | re.S)
    assert match, name
    return match.group(0)


@pytest.fixture
def repos(tmp_path, monkeypatch):
    bare, work, canonical = tmp_path / "remote.git", tmp_path / "work", tmp_path / "canonical"
    _git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "clone", "--quiet", str(bare), str(work))
    _git(work, "checkout", "--quiet", "-B", "main")
    _git(work, "commit", "--quiet", "--allow-empty", "-m", "approved")
    sha = _git(work, "rev-parse", "HEAD")
    _git(work, "commit", "--quiet", "--allow-empty", "-m", "later")
    _git(work, "push", "--quiet", "origin", "main")
    _git(tmp_path, "clone", "--quiet", str(bare), str(canonical))
    _git(work, "commit", "--quiet", "--allow-empty", "-m", "unpushed")
    monkeypatch.setitem(tool.PROJECT_WORKDIR, "AADS", str(canonical))
    return {"bare": bare, "work": work, "sha": sha, "unpushed": _git(work, "rev-parse", "HEAD"), "tmp": tmp_path}


def _evaluate(sql: str, instruction: str) -> bool:
    """CONDITIONS 의 PostgreSQL 정규식을 Python 으로 옮겨 판정한다."""
    if sql.startswith("regexp_replace("):
        instruction = re.sub(
            r"^[ \t]*GO100_RELEASE_TRADING_UNITS: none[ \t]*\r?$", "", instruction, flags=re.M
        )
    pattern = re.search(r"(!~\*|~) '(.*)'\)?$", sql)
    operator, regex = pattern.group(1), pattern.group(2)
    for old, new in (("[[:blank:]]", r"[ \t]"), ("[[:space:]]", r"\s"), (r"\y", r"\b"), ("(?n)", "(?m)")):
        regex = regex.replace(old, new)
    if "[1:20]" in sql:
        instruction = "\n".join(instruction.split("\n")[:20])
    found = re.search(regex, instruction, re.I if operator == "!~*" else 0) is not None
    negated = operator == "!~*" or sql.startswith("NOT (")
    return found is not negated


class FakeDB:
    def __init__(self, sha, instruction=GOOD, **overrides):
        self.job = {"project": "AADS", "status": "approved", "phase": "approved", "commit_hash": sha,
                    "instruction": instruction, "terminal_events": 0, "handover_done": False, **overrides}
        self.writes = 0
        self.handovers = 0

    def run_psql(self, sql, variables):
        if sql == tool.READ_SQL:
            flags = {key: _evaluate(cond, self.job["instruction"]) for key, cond, _ in tool.CONDITIONS}
            return json.dumps({"deploy_stop": _evaluate(tool.DEPLOY_STOP_HEADER_SQL, self.job["instruction"]),
                               "push_approval_valid": bool(variables["push_approval"]), "queued_dependents": [],
                               **self.job, **flags, "instruction_md5": "x"}) + "\n"
        assert sql == tool.FINALIZE_SQL
        self.writes += 1
        self.job.update(status="done", phase=tool.FINAL_PHASE, terminal_events=1)
        return f"{JOB}\nFINALIZED\n"

    def write_handover(self, args):
        self.handovers += 1
        self.job["handover_done"] = True


def _install(monkeypatch, db):
    monkeypatch.setattr(tool, "run_psql", db.run_psql)
    monkeypatch.setattr(tool, "write_handover", db.write_handover)


def _argv(repos, *extra, **overrides):
    values = {"--project": "AADS", "--job-id": JOB, "--approved-sha": repos["sha"], "--repo": str(repos["work"])}
    values.update(overrides)
    return [item for pair in values.items() for item in pair] + list(extra)


# ── 인자 ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("overrides", [
    {"--project": "NOPE"}, {"--project": "KIS"}, {"--job-id": "runner-a,runner-b"}, {"--job-id": "runner-%"},
    {"--job-id": "runner-*"}, {"--job-id": "a b"}, {"--job-id": ""}, {"--approved-sha": "abc1234"},
    {"--approved-sha": "A" * 40}, {"--approved-sha": "g" * 40}, {"--repo": "/no/such/dir"}, {"--repo": ""},
])
def test_bad_argument_never_touches_db(repos, monkeypatch, overrides):
    monkeypatch.setattr(tool, "run_psql", lambda *a: pytest.fail("DB 를 건드리면 안 된다"))
    assert tool.main(_argv(repos, "--apply", **overrides)) == tool.EXIT_ARGS


@pytest.mark.parametrize("missing", ["--project", "--job-id", "--approved-sha", "--repo"])
def test_missing_argument(repos, monkeypatch, missing):
    monkeypatch.setattr(tool, "run_psql", lambda *a: pytest.fail("DB 를 건드리면 안 된다"))
    argv = _argv(repos)
    index = argv.index(missing)
    del argv[index:index + 2]
    assert tool.main(argv) == tool.EXIT_ARGS


@pytest.mark.parametrize("extra", [
    ["--job-id", "runner-second"], ["runner-second"], ["--all"], ["--app"],
])
def test_only_one_job_and_no_abbreviation(repos, monkeypatch, extra):
    monkeypatch.setattr(tool, "run_psql", lambda *a: pytest.fail("DB 를 건드리면 안 된다"))
    assert tool.main(_argv(repos, *extra)) == tool.EXIT_ARGS


# ── 재검증 ───────────────────────────────────────────────────────────────
def test_dry_run_is_default_and_writes_nothing(repos, monkeypatch, capsys):
    db = FakeDB(repos["sha"])
    _install(monkeypatch, db)
    assert tool.main(_argv(repos)) == tool.EXIT_OK
    assert "DRY-RUN" in capsys.readouterr().out
    assert (db.writes, db.handovers) == (0, 0)


def test_apply_writes_once_then_repeat_changes_nothing(repos, monkeypatch):
    db = FakeDB(repos["sha"])
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_OK
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_OK
    assert (db.writes, db.handovers) == (1, 1)


def test_done_without_handover_only_supplements(repos, monkeypatch):
    db = FakeDB(repos["sha"], status="done", phase=tool.FINAL_PHASE, terminal_events=1)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_OK
    assert (db.writes, db.handovers) == (0, 1)


@pytest.mark.parametrize("overrides", [
    {"project": "SF"}, {"commit_hash": "0" * 40}, {"status": "queued"}, {"status": "deploying"},
    {"status": "done", "phase": "done"},
])
def test_row_mismatch(repos, monkeypatch, overrides):
    db = FakeDB(repos["sha"])
    db.job.update(overrides)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_STATE
    assert (db.writes, db.handovers) == (0, 0)


@pytest.mark.parametrize("overrides", [
    {"status": "done", "phase": "push_only_by_directive", "terminal_events": 0},
    {"status": "done", "phase": "push_only_by_directive", "terminal_events": 2},
    {"terminal_events": 1},
])
def test_terminal_event_anomaly(repos, monkeypatch, overrides):
    db = FakeDB(repos["sha"], **overrides)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_TERMINAL_EVENTS
    assert (db.writes, db.handovers) == (0, 0)


@pytest.mark.parametrize("instruction", ["본문\n", "PUSH_ONLY 아님\n", "x\n" * 20 + "PUSH_ONLY:true\n"])
def test_push_only_declaration_required(repos, monkeypatch, instruction):
    db = FakeDB(repos["sha"], instruction)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_STATE
    assert db.writes == 0


@pytest.mark.parametrize("line", [
    "DEPLOY_ONLY: true", "DEPLOY: true", "BUILD_REQUIRED: yes", "RESTART: 1", "GO100_RELEASE_SCOPE: trading",
    "GO100_RELEASE_TRADING_UNITS: a", "PUSH_ONLY: false", "DEPLOY_POLICY: bluegreen", "RELEASE_POLICY: auto",
])
def test_conflicting_declaration(repos, monkeypatch, line):
    db = FakeDB(repos["sha"], f"{GOOD}{line}\n")
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_STATE
    assert db.writes == 0


@pytest.mark.parametrize("declaration, allowed", [
    ("GO100_RELEASE_TRADING_UNITS: none\n", True),
    (" \tGO100_RELEASE_TRADING_UNITS: none \t\r\nGO100_RELEASE_TRADING_UNITS: none\n", True),
    *[(f"GO100_RELEASE_TRADING_UNITS: {value}\n", False)
      for value in ("all", "card119", "", "non", "NONE", '"none"', "none extra")],
    ("GO100_RELEASE_TRADING_UNITS: none\nGO100_RELEASE_TRADING_UNITS: all\n", False),
    ("GO100_RELEASE_TRADING_UNITS: none\nGO100_RELEASE_SCOPE: none\n", False),
    ("go100_release_trading_units: none\n", False),
    ("GO100_RELEASE_TRADING_UNITS: none\rX\n", False),
])
def test_go100_none_declarations(declaration, allowed):
    assert _evaluate(tool.RELEASE_SCOPE_SQL, GOOD + declaration) is allowed


def test_go100_none_still_needs_push_only():
    assert not _evaluate(tool.PUSH_ONLY_HEADER_SQL, "GO100_RELEASE_TRADING_UNITS: none\n")


@pytest.mark.parametrize("declaration", ["NO_AUTO_DEPLOY", "STOP_AT_AWAITING_APPROVAL"])
@pytest.mark.parametrize("suffix", ["", ": true", " (사유)", ": true (사유)"])
def test_stop_declaration_accepted(repos, monkeypatch, declaration, suffix):
    db = FakeDB(repos["sha"], declaration + suffix + "\n")
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--push-approval", CARD, "--apply")) == tool.EXIT_OK
    assert db.writes == 1


@pytest.mark.parametrize("instruction", ["NO_AUTO_DEPLOY: false", "문장 NO_AUTO_DEPLOY",
                                         "x\n" * 20 + "NO_AUTO_DEPLOY", "no_auto_deploy",
                                         "STOP_AT_AWAITING_APPROVAL: true extra"])
def test_invalid_stop_declaration(repos, monkeypatch, instruction):
    db = FakeDB(repos["sha"], instruction)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--push-approval", CARD, "--apply")) == tool.EXIT_STATE
    assert db.writes == 0


def test_stop_card_requirements(repos, monkeypatch, capsys):
    db = FakeDB(repos["sha"], "NO_AUTO_DEPLOY\n", push_approval_valid=False)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos)) == tool.EXIT_STATE
    assert "main 반영 승인 카드(--push-approval)가 필요함" in capsys.readouterr().err
    assert tool.main(_argv(repos, "--push-approval", CARD)) == tool.EXIT_STATE
    assert db.writes == 0
    db.job["instruction"] = GOOD
    assert tool.main(_argv(repos, "--push-approval", CARD)) == tool.EXIT_ARGS
    assert tool.main(_argv(repos, "--push-approval", "invalid")) == tool.EXIT_ARGS


@pytest.mark.parametrize("conflict", ["DEPLOY: true", "GO100_RELEASE_TRADING_UNITS: all"])
def test_stop_with_conflict_is_refused(repos, monkeypatch, conflict):
    db = FakeDB(repos["sha"], "NO_AUTO_DEPLOY\n" + conflict)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--push-approval", CARD, "--apply")) == tool.EXIT_STATE
    assert db.writes == 0


def test_blob_report_and_dependents(repos, monkeypatch, capsys):
    monkeypatch.setattr(tool, "blob_report", lambda *args: 'blob same 1개, differs ["changed", "deleted"]')
    db = FakeDB(repos["sha"], queued_dependents=["runner-next"])
    _install(monkeypatch, db)
    for extra in ([], ["--apply"]):
        assert tool.main(_argv(repos, *extra)) == tool.EXIT_OK
        output = capsys.readouterr().out
        assert 'same 1개' in output and 'changed' in output and 'deleted' in output
        assert 'runner-next' in output and '종결하면 자동 시작될 수 있음' in output


def test_blob_comparison_with_renames_and_deletions(repos, monkeypatch):
    replies = {
        ("rev-list", "--parents", "-n", "1", "a"): "a parent\n",
        ("diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames", "parent", "a"): "same\0old\0new\0changed\0",
    }
    trees = {("a", "same"): "100644 blob 1\tsame\0", ("b", "same"): "100755 blob 1\tsame\0",
             ("a", "new"): "100644 blob 2\tnew\0", ("b", "new"): "100644 blob 2\tnew\0",
             ("a", "changed"): "100644 blob 3\tchanged\0", ("b", "changed"): "100644 blob 4\tchanged\0"}
    def fake_git(repo, *args):
        output = trees.get((args[3], args[5]), "") if args[0] == "--literal-pathspecs" else replies[args]
        return subprocess.CompletedProcess(args, 0, stdout=output)
    monkeypatch.setattr(tool, "_git", fake_git)
    assert tool.blob_report(str(repos["work"]), "a", "b") == 'blob same 3개, differs ["changed"]'


def test_blob_lookup_failure_is_advisory(repos, monkeypatch, capsys):
    db = FakeDB(repos["sha"])
    _install(monkeypatch, db)
    monkeypatch.setattr(tool, "_blob_report", lambda *args: (_ for _ in ()).throw(tool.Refused(tool.EXIT_REPO, "failed")))
    assert tool.main(_argv(repos)) == tool.EXIT_OK
    assert "blob 비교 불가" in capsys.readouterr().out


# ── 원격 확인 ────────────────────────────────────────────────────────────
def test_remote_lookup_failure(repos, monkeypatch):
    db = FakeDB(repos["sha"])
    _install(monkeypatch, db)
    repos["bare"].rename(repos["tmp"] / "gone.git")
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_REPO
    assert db.writes == 0


def test_sha_not_in_remote_main_even_if_local_tracking_ref_says_so(repos, monkeypatch):
    _git(repos["work"], "update-ref", "refs/remotes/origin/main", repos["unpushed"])
    db = FakeDB(repos["unpushed"], GOOD + "GO100_RELEASE_TRADING_UNITS: none\n")
    _install(monkeypatch, db)
    argv = _argv(repos, "--apply", **{"--approved-sha": repos["unpushed"]})
    assert tool.main(argv) == tool.EXIT_REPO
    assert db.writes == 0


def test_stale_clone_fetches_remote_main(repos, monkeypatch):
    stale = repos["tmp"] / "stale"
    _git(repos["tmp"], "clone", "--quiet", str(repos["bare"]), str(stale))
    _git(repos["work"], "push", "--quiet", "origin", "main")
    db = FakeDB(repos["unpushed"])
    _install(monkeypatch, db)
    argv = _argv(repos, "--apply", **{"--approved-sha": repos["unpushed"], "--repo": str(stale)})
    assert tool.main(argv) == tool.EXIT_OK
    assert db.writes == 1


def test_repo_of_another_project_is_rejected(repos, monkeypatch):
    fork, clone = repos["tmp"] / "fork.git", repos["tmp"] / "forkwork"
    _git(repos["tmp"], "clone", "--quiet", "--bare", str(repos["bare"]), str(fork))
    _git(repos["tmp"], "clone", "--quiet", str(fork), str(clone))
    db = FakeDB(repos["sha"])
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply", **{"--repo": str(clone)})) == tool.EXIT_REPO
    assert db.writes == 0


def test_dashboard_target_needs_dashboard_repo(repos, monkeypatch):
    monkeypatch.setattr(tool, "AADS_DASHBOARD_WORKDIR", str(repos["tmp"] / "no-dashboard"))
    db = FakeDB(repos["sha"], GOOD.replace("aads-server", "aads-dashboard"))
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_REPO
    assert db.writes == 0


# ── DB·핸드오버 실패와 비밀값 ───────────────────────────────────────────
def _fake_bin(tmp_path, monkeypatch, name, body):
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


def test_db_failure_is_one_line_without_connection_values(repos, monkeypatch, capsys):
    _fake_bin(repos["tmp"], monkeypatch, "psql",
              'echo "psql: error: connection to server at secret-host: $PGPASSWORD" >&2; exit 2')
    monkeypatch.setenv("DB_MODE", "psql")
    monkeypatch.setenv("PGPASSWORD", "dummy-pw-value")
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_DB
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "dummy-pw-value" not in captured.err + captured.out
    assert "secret-host" not in captured.err + captured.out


def test_values_are_bound_as_psql_variables_not_pasted_into_sql(repos, monkeypatch):
    log = repos["tmp"] / "psql.log"
    _fake_bin(repos["tmp"], monkeypatch, "psql", f'printf "%s\\n" "$@" > {log}; cat >> {log}')
    monkeypatch.setenv("DB_MODE", "psql")
    monkeypatch.setenv("PGPASSWORD", "dummy-pw-value")
    assert tool.main(_argv(repos)) == tool.EXIT_STATE  # 빈 응답 = 작업 행 없음
    logged = log.read_text(encoding="utf-8")
    assert f"job_id={JOB}" in logged and "ON_ERROR_STOP=1" in logged
    assert "WHERE p.job_id = :'job_id'" in logged
    assert "dummy-pw-value" not in logged


@pytest.mark.parametrize("reply, expected", [
    ('{"ok": true, "revision": 1}', 0),
    ('{"ok": false, "error": "ConnectionError: secret-host refused"}', 7),
    ("", 7),
])
def test_handover_result(repos, monkeypatch, capsys, reply, expected):
    db = FakeDB(repos["sha"])

    def run_psql(sql, variables):
        return '{"job_id": "x"}\n' if sql == tool.HANDOVER_PAYLOAD_SQL else db.run_psql(sql, variables)

    monkeypatch.setattr(tool, "run_psql", run_psql)
    fake = repos["tmp"] / "helper.sh"
    fake.write_text(f"cat >/dev/null; echo '{reply}'; {'exit 0' if expected == 0 else 'exit 1'}\n", encoding="utf-8")
    monkeypatch.setattr(tool, "_handover_command", lambda helper: (["bash", str(fake)], dict(os.environ), None))
    assert tool.main(_argv(repos, "--apply")) == expected
    captured = capsys.readouterr()
    assert db.writes == 1 and db.job["status"] == "done"
    if expected:
        assert "다시 실행" in captured.err
        assert "secret-host" not in captured.err


def test_handover_uses_existing_helper():
    assert (ROOT / "scripts" / "runner_handover_write.py").is_file()
    assert 'with_name("runner_handover_write.py")' in TOOL.read_text(encoding="utf-8")


# ── 러너 원본과의 동일성 ─────────────────────────────────────────────────
def _squash(text):
    return " ".join(text.split())


def _constant_lines():
    names = ("DEPLOY_ONLY_HEADER_SQL=", "PUSH_ONLY_VALUE_END_SQL=", "PUSH_ONLY_HEADER_SQL=")
    lines = [line for line in RUNNER.splitlines() if line.startswith(names)]
    assert len(lines) == 3
    return "\n".join(lines)


def test_header_constants_equal_runner():
    out = _bash(_constant_lines() + '\nprintf "%s\\0" "$DEPLOY_ONLY_HEADER_SQL" '
                '"$PUSH_ONLY_VALUE_END_SQL" "$PUSH_ONLY_HEADER_SQL"').split("\0")[:3]
    assert out == [tool.DEPLOY_ONLY_HEADER_SQL, tool.PUSH_ONLY_VALUE_END_SQL, tool.PUSH_ONLY_HEADER_SQL]


def test_eligibility_conditions_equal_runner():
    """claim_approved_job 의 인계 조건에서 호스트·승인시각 두 줄만 뺀 것이 도구의 조건이다."""
    block = re.search(r'^ +eligible="p\.status=\'approved\' AND p\.project <> \'KIS\'\n.*?"$', RUNNER, re.M | re.S)
    script = (_constant_lines() + "\nsql_escape() { printf \"'%s'\" \"$1\"; }\nRUNNER_HOST_NAME=h; enabled_at=1\n"
              + block.group(0).strip() + '\nprintf "%s" "$eligible"')
    expected = " AND ".join([
        "p.status='approved'", "p.project <> 'KIS'", "p.runner_host='h'",
        "EXTRACT(EPOCH FROM p.approved_at) > 1",
        f"({tool.PUSH_ONLY_HEADER_SQL})", f"NOT ({tool.DEPLOY_ONLY_HEADER_SQL})",
        tool.DEPLOY_REQUEST_SQL, tool.RELEASE_SCOPE_SQL, tool.PUSH_ONLY_CONFLICT_SQL, tool.POLICY_CONFLICT_SQL,
    ])
    assert _squash(_bash(script)) == _squash(expected)
    for _, condition, _ in tool.CONDITIONS:
        assert condition in tool.FINALIZE_SQL and condition in tool.READ_SQL


@pytest.mark.parametrize("instruction", [
    "본문", "TARGET: /root/aads/aads-server", "  TARGET :  /root/aads/aads-dashboard  \r\n본문",
    "TARGET: /root/aads/aads-server-other", "TARGET: /a\nTARGET: /root/aads/aads-server",
    "TARGET: /root/aads/aads-server\nTARGET: /root/aads/aads-server", "TARGET:", "target: /x",
])
def test_aads_target_equals_runner(instruction):
    script = _shell_function("aads_instruction_target") + '\naads_instruction_target AADS "$1" || echo REJECT'
    assert _bash(script, instruction).strip() == (tool.aads_target(instruction) or "REJECT")


def test_project_table_equals_runner():
    block = re.search(r"^declare -A PROJECT_WORKDIR=\(\n.*?^\)$", RUNNER, re.M | re.S).group(0)
    script = ("unset AADS_ACCT_REPO_DIR\n" + block
              + '\nfor k in "${!PROJECT_WORKDIR[@]}"; do echo "$k=${PROJECT_WORKDIR[$k]}"; done')
    runner = dict(line.split("=", 1) for line in _bash(script).splitlines())
    mine = dict(tool.PROJECT_WORKDIR, ACCT="")
    assert runner == mine
    assert f'VALID_PROJECTS="{" ".join(tool.PROJECTS)}"' in RUNNER
    assert 'AADS_DASHBOARD_WORKDIR="${AADS_DASHBOARD_WORKDIR:-/root/aads/aads-dashboard}"' in RUNNER


def test_remote_judgement_equals_classify_push_state(repos):
    script = _shell_function("classify_push_state") + '\nclassify_push_state "$1" "$2" main'
    for sha in (repos["sha"], _git(repos["bare"], "rev-parse", "main"), repos["unpushed"], "0" * 40):
        present = _bash(script, str(repos["work"]), sha).strip() == "already_present"
        try:
            tool.verify_remote_contains(str(repos["work"]), sha, "AADS", GOOD)
            accepted = True
        except tool.Refused:
            accepted = False
        assert accepted is present, sha


def test_handover_payload_equals_runner():
    start = RUNNER.index("payload=$(db_exec \"SELECT json_build_object('tenant_id'")
    runner = RUNNER[start:RUNNER.index("FROM pipeline_jobs", start)].split('db_exec "', 1)[1]
    runner = runner.replace('$(sql_escape "$stage")', "'done'")
    mine = tool.HANDOVER_PAYLOAD_SQL.split("FROM pipeline_jobs")[0]
    assert _squash(mine) == _squash(runner)


# ── 하지 않는 일 ─────────────────────────────────────────────────────────
def test_script_has_no_git_push_call():
    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    subcommands = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_git":
            if isinstance(node.args[1], ast.Constant):
                subcommands.add(node.args[1].value)
                if node.args[1].value == "--literal-pathspecs":
                    assert isinstance(node.args[2], ast.Constant) and node.args[2].value == "ls-tree"
            else:
                assert ast.unparse(node.args[1]) == "*present"
                subcommands.add("cat-file")
        if isinstance(node, ast.Constant):
            assert node.value not in ("push", "send-pack")
    assert subcommands == {"remote", "ls-remote", "cat-file", "fetch", "merge-base",
                           "rev-list", "diff-tree", "--literal-pathspecs"}


def test_apply_runs_no_push_and_leaves_remote_refs(repos, monkeypatch):
    db = FakeDB(repos["sha"])
    _install(monkeypatch, db)
    refs, real_run, seen = _git(repos["bare"], "for-each-ref"), subprocess.run, []

    def spy(cmd, *args, **kwargs):
        seen.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tool.subprocess, "run", spy)
    assert tool.main(_argv(repos, "--apply")) == tool.EXIT_OK
    monkeypatch.setattr(tool.subprocess, "run", real_run)
    assert seen and all(cmd[0] == "git" and "push" not in cmd for cmd in seen)
    assert _git(repos["bare"], "for-each-ref") == refs


@pytest.mark.parametrize("card,reason", [
    (None, "카드 없음 또는 다른 테넌트"),
    ({"decision": "rejected", "decided": True}, "승인되지 않음"),
    ({"decision": "approved", "decided": False}, "승인되지 않음"),
    ({"decision": "approved", "decided": True, "owner": False}, "대표 직접 승인 아님"),
    ({"decision": "approved", "decided": True, "owner": True, "action_type": "run_remote_command"}, "종류가 next_step 아님"),
    ({"decision": "approved", "decided": True, "owner": True, "action_type": "next_step", "reference": False}, "제목에 작업 번호와 SHA 가 함께 없음"),
    ({"decision": "approved", "decided": True, "owner": True, "action_type": "next_step", "reference": True, "verb": False}, "제목에 반영 동사 없음"),
    ({"decision": "approved", "decided": True, "owner": True, "action_type": "next_step", "reference": True, "verb": True, "negative": True}, "제목에 반영 부정 표현 있음"),
])
def test_card_refusal_reason(repos, monkeypatch, capsys, card, reason):
    db = FakeDB(repos["sha"], "NO_AUTO_DEPLOY\n", push_approval_valid=False, approval_card=card)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--push-approval", CARD)) == tool.EXIT_STATE
    assert reason in capsys.readouterr().err
    assert db.writes == 0


def test_card_report_sanitizes_and_limits_title(repos, monkeypatch, capsys):
    card = {"title": "승인\t" + "x" * 200, "decided_kst": "2026-12-31 12:00:00"}
    db = FakeDB(repos["sha"], "NO_AUTO_DEPLOY\n", approval_card=card)
    _install(monkeypatch, db)
    assert tool.main(_argv(repos, "--push-approval", CARD)) == tool.EXIT_OK
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("승인 근거 카드:"))
    assert line == f"승인 근거 카드: {CARD} 2026-12-31 12:00:00 KST 승인 " + "x" * 157


def test_approval_sql_shared_for_read_and_update():
    assert tool.APPROVAL_SQL in tool.READ_SQL and tool.APPROVAL_SQL in tool.FINALIZE_SQL
