"""M8 T1~T4: mockup gate verdict rows that used to go missing (chat_write / pre_execution / pre_push job_id).

No production database: a recording fake connection stands in for asyncpg.
- T2: the CLI reports a failed verdict upload instead of swallowing it, and the runner passes --api-url explicitly.
- T3: pre_push rows carry the pushing runner's job_id (hook -> CLI -> API -> row).
- T1: chat_write writes its verdict even when the session's tenant cannot be resolved.
- T4: one runner job flow (submit -> pre_execution -> pre_push) leaves 3 rows with the same job_id.

Fix R2: the CLI trusts the server's `recorded` (not HTTP 200), and T4 drives the real submit handler, the runner's
sourceable shell functions and the real pre-push hook against the real API handlers (in-memory connection, no production DB).
"""
import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from app.services import mockup_review_service as svc
from tests.unit.test_canonical_gate_entrypoints import (  # noqa: F401 - runner_env/_clean_env are fixtures
    _CTX as _BASE_CTX, _DECLARED, _SESSION, HandlerConn, HandlerPool, _clean_env, runner_env)

ROOT = Path(__file__).resolve().parents[2]
JOB = "runner-8d5dcc06"
_CTX = {**_BASE_CTX, "membership": {"role": "member"}}
UI_FILE = "aads-dashboard/src/components/Panel.tsx"


class FakeConn:
    def __init__(self):
        self.rows = []

    def transaction(self):
        @asynccontextmanager
        async def cm():
            yield
        return cm()

    async def execute(self, sql, *args):
        assert "INSERT INTO mockup_gate_decisions" in sql
        self.rows.append({"phase": args[0], "task_id": args[8], "job_id": args[9], "tenant": args[11]})


def _result(phase):
    return {"phase": phase, "mode": "shadow", "allowed": True, "shadow": True, "reasons": ["mockup_bundle_required"]}


def _record(conn, phase, task_id, **kw):
    return asyncio.run(svc.record_gate_decision(conn, result=_result(phase), tenant=None, project="AADS",
                                                task_id=task_id, actor="t", **kw))


def _cli():
    spec = importlib.util.spec_from_file_location("verify_mockup_approval", ROOT / "scripts/verify_mockup_approval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pre_push_row_gets_job_id_only_when_given():
    conn = FakeConn()
    assert _record(conn, "pre_push", "push-abc123", job_id=JOB)
    assert _record(conn, "pre_push", "push-def456")
    assert conn.rows[0]["job_id"] == JOB
    assert conn.rows[1]["job_id"] is None  # a push outside the runner has no job


def test_runner_task_id_is_still_its_own_job_id():
    conn = FakeConn()
    assert _record(conn, "pre_execution", JOB)
    assert conn.rows[0]["job_id"] == JOB


def test_gate_check_passes_job_id_to_the_row():
    conn = FakeConn()
    info = svc.rules.classify_paths([UI_FILE], "")
    result = asyncio.run(svc.gate_check(conn, phase="pre_push", tenant=None, project="AADS", task_id="push-abc123",
                                        instruction="", goal_id=None, actor="t", info=info, job_id=JOB))
    assert result["recorded"] is True
    assert conn.rows[0]["job_id"] == JOB


def test_cli_sends_runner_job_id_for_pre_push(tmp_path):
    cli = _cli()
    files = tmp_path / "files"
    files.write_text(UI_FILE + "\n")
    sent = {}

    def ask(api, job_id, phase, timeout, **extra):
        sent.update(extra, phase=phase)
        return {"allowed": True, "recorded": True}

    code, answer = cli.run(["--phase", "pre_push", "--task-id", "push-abc123", "--changed-files", str(files),
                            "--instruction-file", "-", "--runner-job-id", JOB], stdin_text="msg", ask=ask)
    assert sent["runner_job_id"] == JOB and answer["recorded"] is True and code == 0
    # a malformed id is dropped, never forwarded
    sent.clear()
    cli.run(["--phase", "pre_push", "--task-id", "push-abc123", "--changed-files", str(files),
             "--instruction-file", "-", "--runner-job-id", "x; rm -rf"], stdin_text="msg", ask=ask)
    assert sent["runner_job_id"] == ""
    payload = {}
    cli._post = lambda api, path, body, timeout: payload.update(body) or {}
    cli._ask("http://x", "push-abc123", "pre_push", 1, project="AADS", paths=[], message="", runner_job_id=JOB)
    assert payload["job_id"] == JOB


def test_cli_reports_a_failed_record_instead_of_swallowing_it(tmp_path):
    cli = _cli()

    def ask(*a, **k):
        raise OSError("connection refused")

    code, answer = cli.run(["--job-id", JOB, "--phase", "pre_execution", "--instruction-file", "-",
                            "--api-url", "http://127.0.0.1"],
                           stdin_text=f"TARGET: /root/aads/aads-dashboard\nTARGET_FILES: {UI_FILE}\n",
                           environ={"MOCKUP_GATE_MODE": "shadow"}, ask=ask)
    assert code == 0  # shadow still never blocks
    assert answer["recorded"] is False and "OSError" in answer["record_error"]
    assert answer["api_url"] == "http://127.0.0.1"


def test_runner_passes_api_url_and_job_id_and_local_copy_is_identical():
    sh = (ROOT / "scripts/pipeline-runner.sh").read_text()
    assert '--phase pre_execution --api-url "$AADS_API_URL"' in sh
    assert 'runner_push_release "$job_id" "$worktree_dir" "$current_sha" || push_exit=$?' in sh
    assert '_mockup_out=$(runner_mockup_pre_execution "$job_id" "$instruction" 2>&1)' in sh
    assert (ROOT / "scripts/pipeline-runner.sh").read_bytes() == (ROOT / "scripts/pipeline-runner.sh.local").read_bytes()
    assert '--runner-job-id "${AADS_RUNNER_JOB_ID:-}"' in (ROOT / "scripts/hooks/pre-push").read_text()


def test_chat_write_records_even_when_tenant_unresolvable(monkeypatch):
    from app.api import ceo_chat_tools as tools
    from app.core import db_pool
    from app.services import tool_executor

    conn = FakeConn()

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    async def no_tenant(*a, **k):
        return ""

    monkeypatch.setattr(db_pool, "get_pool", lambda: Pool())
    monkeypatch.setattr(tool_executor, "resolve_bound_tenant_id", no_tenant)
    blocked, warning = asyncio.run(tools._mockup_chat_gate("AADS", [UI_FILE]))
    assert blocked is None  # shadow: warn, never block
    assert [r["phase"] for r in conn.rows] == ["chat_write"]
    assert conn.rows[0]["tenant"] is None


# ---------------------------------------------------------------- R2 fix 1: the server's `recorded` decides

UI_INSTRUCTION = f"TARGET: /root/aads/aads-dashboard\nTARGET_FILES: {UI_FILE}\n"


def _pre_execution(answer):
    code, out = _cli().run(["--job-id", JOB, "--phase", "pre_execution", "--instruction-file", "-",
                            "--api-url", "http://stub"], stdin_text=UI_INSTRUCTION,
                           environ={"MOCKUP_GATE_MODE": "shadow"}, ask=lambda *a, **k: answer)
    assert code == 0  # shadow: never blocks, whatever the record said
    return out


def test_cli_trusts_the_server_recorded_true():
    assert _pre_execution({"allowed": True, "recorded": True})["recorded"] is True


def test_cli_reports_recorded_false_when_the_server_answers_200_with_recorded_false():
    out = _pre_execution({"allowed": True, "recorded": False, "reasons": ["gate_unavailable"]})
    assert out["recorded"] is False
    assert "gate_unavailable" in out["record_error"] and out["record_error"].startswith("server:")
    out = _pre_execution({"recorded": False, "record_error": "table missing"})
    assert out["recorded"] is False and "table missing" in out["record_error"]


@pytest.mark.parametrize("answer", [None, {}, [], "ok", {"allowed": True}, {"recorded": None},
                                    {"recorded": "true"}, {"recorded": 1}])
def test_cli_reports_recorded_false_for_a_missing_or_malformed_answer(answer):
    out = _pre_execution(answer)
    assert out["recorded"] is False and out["record_error"]


# ------------------------------------------------- R2 fix 2 / T4: real paths, one runner job, three rows, one job_id

class RecordingConn(HandlerConn):
    def __init__(self, pool):
        super().__init__(pool)

    async def execute(self, sql, *args):
        if "INSERT INTO mockup_gate_decisions" in sql:
            self.pool.rows.append({"phase": args[0], "task_id": args[8], "job_id": args[9], "tenant": args[11]})
            return "INSERT 0 1"
        return await super().execute(sql, *args)

    async def fetchrow(self, sql, *args):
        if "SELECT project, instruction FROM pipeline_jobs" in sql:
            return {"project": "AADS", "instruction": UI_INSTRUCTION}
        return await super().fetchrow(sql, *args)


class RecordingPool(HandlerPool):
    def __init__(self, base):
        super().__init__(judge_row=base.judge_row)
        self.rows = []

    def acquire(self):
        pool = self

        class _A:
            async def __aenter__(self):
                return RecordingConn(pool)

            async def __aexit__(self, *exc):
                return False

        return _A()


@pytest.fixture
def api_server(request, monkeypatch, tmp_path):
    """Real API handlers, in-memory DB and file IPC: no listening/network socket."""
    base = request.getfixturevalue("runner_env")
    import app.api.pipeline_runner as pr
    import app.core.db_pool as db_pool

    monkeypatch.setattr(pr, "_enforce_owner_resolved_gate", lambda *a, **k: None)
    pool = RecordingPool(base.pool)
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setenv("MOCKUP_GATE_MODE", "shadow")
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    stop = threading.Event()

    def serve():
        while not stop.wait(0.01):
            for req in mailbox.glob("*.request"):
                data = json.loads(req.read_text())
                body = json.loads(data["body"])
                try:
                    if data["path"] == "/api/v1/pipeline/mockup-gate/push":
                        result = asyncio.run(pr.mockup_gate_for_push(pr.MockupPushGateRequest(**body), context=_CTX))
                    else:
                        job_id = data["path"].split("/")[-2]
                        result = asyncio.run(pr.mockup_gate_for_job(job_id, pr.MockupGateRequest(**body), context=_CTX))
                    reply = {"status": 200, "body": json.dumps(result)}
                except Exception as exc:
                    reply = {"status": 500, "body": str(exc)}
                pending = req.with_suffix(".reply-tmp")
                pending.write_text(json.dumps(reply))
                pending.rename(req.with_suffix(".response"))
                req.unlink()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield type("Api", (), {"pool": pool, "pr": pr, "url": "http://mockup-test.invalid:18761",
                               "mailbox": mailbox, "mp": monkeypatch})
    finally:
        stop.set()
        thread.join(timeout=5)


def _tree(tmp_path):
    """A release tree holding the real CLI (+ its rules module) and the real pre-push hook, as a git repo."""
    tree = tmp_path / "tree"
    (tree / "scripts" / "hooks").mkdir(parents=True)
    (tree / "app" / "services").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/verify_mockup_approval.py", tree / "scripts")
    shutil.copy(ROOT / "app/services/mockup_gate_rules.py", tree / "app/services")
    shutil.copy(ROOT / "scripts/hooks/pre-push", tree / "scripts/hooks/pre-push")
    (tree / "scripts/hooks/pre-push").chmod(0o755)
    return tree


def _clean_env_for_shell(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AADS_", "MOCKUP_", "GIT_", "PG", "DATABASE_"))
           and k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
    return {**env, "MOCKUP_GATE_MODE": "shadow", **extra}


def _runner_copy(tree, tamper=None):
    text = (ROOT / "scripts/pipeline-runner.sh").read_text()
    if tamper:
        assert tamper in text
        text = text.replace(tamper, "")
    target = tree / "scripts/pipeline-runner.sh"
    target.write_text(text)
    return target


def _network_guard(tree, api_url):
    # urllib is intercepted before DNS/socket creation. Unexpected URLs fail closed.
    guard = tree / "guard"
    guard.mkdir(exist_ok=True)
    (guard / "sitecustomize.py").write_text(r'''import io, json, os, pathlib, socket, time, urllib.request, urllib.parse, uuid
api = os.environ['TEST_API_URL']
def blocked(address):
    with open(os.environ['TEST_BLOCKED'], 'a') as f: f.write(str(address) + '\n')
    raise OSError('test network isolation')
def connect(self, address):
    return blocked(address)
socket.socket.connect = connect
socket.socket.connect_ex = connect
socket.getaddrinfo = lambda *a, **k: blocked(a)
def urlopen(request, timeout=None):
    if not request.full_url.startswith(api + '/'):
        return blocked(request.full_url)
    with open(os.environ['TEST_CONNECTIONS'], 'a') as f: f.write(api + '\n')
    path = pathlib.Path(os.environ['TEST_MAILBOX']) / uuid.uuid4().hex
    staging = path.with_suffix('.tmp')
    staging.write_text(json.dumps({'path': urllib.parse.urlsplit(request.full_url).path,
                                  'body': request.data.decode()}))
    staging.rename(path.with_suffix('.request'))
    response = path.with_suffix('.response')
    deadline = time.monotonic() + (timeout or 10)
    while not response.exists():
        if time.monotonic() > deadline: raise OSError('IPC timeout')
        time.sleep(.01)
    reply = json.loads(response.read_text())
    if reply['status'] != 200: raise OSError('API status ' + str(reply['status']))
    return io.BytesIO(reply['body'].encode())
urllib.request.urlopen = urlopen
''')
    return dict(PYTHONPATH=str(guard), TEST_API_URL=api_url, TEST_BLOCKED=str(tree / "blocked"),
                TEST_CONNECTIONS=str(tree / "connections"), TEST_MAILBOX=str(tree.parent / "mailbox"))


def _run_pre_execution_from_runner(tree, api_url, job_id, tamper=None):
    runner = _runner_copy(tree, tamper)
    return subprocess.run(
        ["bash", "-c", 'source "$1"; AADS_API_URL="$2"; runner_mockup_pre_execution "$3" "$(cat)"',
         "test", str(runner), api_url, job_id], input=UI_INSTRUCTION,
        capture_output=True, text=True, timeout=30,
        env=_clean_env_for_shell(**_network_guard(tree, api_url)))


def _run_push_from_runner(tree, api_url, job_id, tamper=None):
    runner = _runner_copy(tree, tamper)
    # Git is a boundary stub. No git add/commit/push is executed, even in a temp repo.
    # The stub runs the actual installed hook with a realistic pre-push stdin contract.
    bindir = tree / "bin"
    bindir.mkdir(exist_ok=True)
    git = bindir / "git"
    git.write_text('''#!/bin/bash
if [[ "$1" == "-C" ]]; then shift 2; fi
case "$1 $2" in
  "push origin") printf 'refs/heads/main abc123 refs/heads/main %040d\n' 0 | bash "$TEST_TREE/scripts/hooks/pre-push" ;;
  "rev-parse --git-dir"|"rev-parse --git-common-dir") echo "$TEST_TREE/.git" ;;
  "rev-parse --show-toplevel") echo "$TEST_TREE" ;;
  "rev-list "*) echo abc123 ;;
  "diff-tree "*) echo aads-dashboard/src/components/Panel.tsx ;;
  "log "*) echo 'ui change without bundle' ;;
  *) echo "unexpected git boundary: $*" >&2; exit 90 ;;
esac
''')
    git.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", 'source "$1"; runner_push_release "$2" "$3" abc123',
         "test", str(runner), job_id, str(tree)], capture_output=True, text=True, timeout=30,
        env=_clean_env_for_shell(AADS_API_URL=api_url, TEST_TREE=str(tree),
                                PATH=str(bindir) + os.pathsep + os.environ["PATH"],
                                **_network_guard(tree, api_url)))


def _flow(api, tmp_path, *, break_link=None):
    """submit (real handler) -> runner pre_execution function -> runner push function -> real hook -> CLI -> API."""
    if break_link == "submit":
        real = api.pr._run_mockup_gate

        async def wrong_id(context, **kw):
            if kw.get("phase") == "submit":
                kw["task_id"] = "runner-00000000"
            return await real(context, **kw)

        api.mp.setattr(api.pr, "_run_mockup_gate", wrong_id)
    request = api.pr.JobSubmitRequest(project="AADS", instruction=f"{UI_INSTRUCTION}{_DECLARED}", session_id=_SESSION)
    submitted = asyncio.run(api.pr.submit_job(request, context=_CTX))
    job_id = submitted.job_id
    assert re.fullmatch(r"runner-[0-9a-f]{8}", job_id)
    tree = _tree(tmp_path)
    pre = _run_pre_execution_from_runner(
        tree, api.url, job_id, tamper=' --api-url "$AADS_API_URL"' if break_link == "api_url" else None)
    push = _run_push_from_runner(
        tree, api.url, job_id, tamper='AADS_RUNNER_JOB_ID="$job_id" ' if break_link == "push_env" else None)
    # The socket guard raises before any non-stub connect; only this in-memory API can receive writes.
    blocked = (tree / "blocked").read_text() if (tree / "blocked").exists() else ""
    assert bool(blocked) == (break_link == "api_url"), blocked
    if break_link == "api_url":
        assert blocked.splitlines() == [f"http://127.0.0.1/api/v1/pipeline/jobs/{job_id}/mockup-gate"]
    # No outside connection reaches the real socket implementation: guard rejects first.
    connections = (tree / "connections").read_text().splitlines()
    assert connections
    assert set(connections) == {api.url}, connections
    return job_id, pre, push, [(r["phase"], r["task_id"], r["job_id"]) for r in api.pool.rows]



def _linked(job_id, rows):
    phases = {(phase, linked) for phase, _task, linked in rows}
    return phases == {("submit", job_id), ("pre_execution", job_id), ("pre_push", job_id)} and len(rows) == 3


def _assert_linked(job_id, rows):
    assert _linked(job_id, rows), f"three linked phases missing: {rows}"


def test_one_runner_job_flow_leaves_three_rows_with_the_same_job_id(api_server, tmp_path):
    job_id, pre, push, rows = _flow(api_server, tmp_path)
    assert pre.returncode == 0, pre.stdout + pre.stderr
    assert '"recorded": true' in pre.stdout
    assert push.returncode == 0, push.stdout + push.stderr
    _assert_linked(job_id, rows)
    assert [t for p, t, _ in rows if p == "submit"] == [job_id]  # the id the submit API issued
    assert [t for p, t, _ in rows if p == "pre_push"][0].startswith("push-")  # pre_push's own id is not the job's


def test_negative_submit_issuing_a_different_job_id_breaks_the_link(api_server, tmp_path):
    job_id, _pre, _push, rows = _flow(api_server, tmp_path, break_link="submit")
    with pytest.raises(AssertionError, match="three linked phases"):
        _assert_linked(job_id, rows)
    print("DISCONNECTED: linked-row assertion failed as expected")


def test_negative_runner_without_api_url_leaves_no_pre_execution_row(api_server, tmp_path):
    job_id, pre, _push, rows = _flow(api_server, tmp_path, break_link="api_url")
    assert '"recorded": false' in pre.stdout  # reported, not swallowed
    with pytest.raises(AssertionError, match="three linked phases"):
        _assert_linked(job_id, rows)
    print("DISCONNECTED: linked-row assertion failed as expected")
    assert "pre_execution" not in [p for p, _t, _j in rows]


def test_negative_push_without_runner_job_id_env_leaves_the_pre_push_row_unlinked(api_server, tmp_path):
    job_id, _pre, _push, rows = _flow(api_server, tmp_path, break_link="push_env")
    with pytest.raises(AssertionError, match="three linked phases"):
        _assert_linked(job_id, rows)
    print("DISCONNECTED: linked-row assertion failed as expected")
    assert [j for p, _t, j in rows if p == "pre_push"] == [None]
