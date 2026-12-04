"""Static guards for the disposable PostgreSQL harness of the work-schedule tests.

These never touch a database or Docker. They pin the safety contract agreed for
relay 7d9198f6: no SQL DROP in the committed-schema test, an explicit disposable
marker before any connection, name-only env forwarding, and an isolated,
self-cleaning, pull-free disposable database runner that is dry-run by default.
"""
import ast
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PARALLEL = ROOT / "tests/unit/test_obys_schedule_replace_parallel.py"
RUN_UNIT = ROOT / "scripts/run_unit_tests.sh"
RUNNER = ROOT / "scripts/run_disposable_pg_schedule_tests.sh"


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


def test_concurrent_pg_test_has_no_drop_and_requires_disposable_marker_first():
    src = _function_source(PARALLEL, "test_postgres_concurrent_pattern_replacement")
    code = "\n".join(line.split("#", 1)[0] for line in src.splitlines())
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    marker = code.index("AADS_TEST_POSTGRES_DISPOSABLE")
    assert marker < code.index("asyncpg.connect(")
    assert "!= '1'" in code[marker:marker + 80]
    # Connection and task cleanup is kept.
    assert "conn.close()" in code and "admin.close()" in code
    assert "asyncio.gather(*tasks, return_exceptions=True)" in code


def test_run_unit_tests_forwards_pg_env_by_name_only():
    text = RUN_UNIT.read_text()
    block = text[text.index("ut_docker_run \\\n"):]
    block = block[:block.index('"$IMAGE"')]
    assert "    -e AADS_TEST_POSTGRES_DSN \\\n" in block
    assert "    -e AADS_TEST_POSTGRES_DISPOSABLE \\\n" in block
    assert "AADS_TEST_POSTGRES_DSN=" not in block


def test_disposable_runner_contract():
    text = RUNNER.read_text()
    run = text[text.index("DOCKER_RUN=("):]
    run = run[:run.index('"$PG_IMAGE_ID")') + 1]
    for flag in ("--pull never", "--network none", "--memory 512m", "--cpus 1",
                 "--pids-limit 256", "--tmpfs /var/lib/postgresql/data:rw,size=256m"):
        assert flag in run, flag
    assert not re.search(r"(\s-p\s|--publish|\s-v\s|--volume|--mount|--privileged)", run)
    assert re.search(r'^PG_IMAGE_ID="sha256:[0-9a-f]{64}"$', text, re.M)
    # Executable lines only: comments and plan/echo text may describe the contract.
    code = "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith(("#", "echo ", "printf ")))
    assert "docker pull" not in code
    assert "trap cleanup EXIT" in code
    assert re.findall(r"docker rm\b[^\n]*", code) == ['docker rm -f -v "$CID" >/dev/null 2>&1 || true']
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert "export AADS_TEST_POSTGRES_DISPOSABLE=1" in text
    assert "timeout 900 bash" in text


def test_disposable_runner_is_dry_run_by_default_without_docker():
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}
    done = subprocess.run(["bash", str(RUNNER)], capture_output=True, text=True,
                          timeout=30, env=env, cwd=ROOT)
    assert done.returncode == 0, done.stderr
    assert "dry-run" in done.stdout and "--network none" in done.stdout
    syntax = subprocess.run(["bash", "-n", str(RUNNER)], capture_output=True, text=True, timeout=30)
    assert syntax.returncode == 0, syntax.stderr
