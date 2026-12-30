"""Git 작업트리에서 관련 단위 시험을 골라 검수 전에 실행한다."""
import fcntl
import shlex
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tests.unit.test_runner_pre_review_self_verify import isolated_verify_path, run

FOO_TEST = "tests/unit/test_foo.py"


@pytest.fixture
def repo(tmp_path):
    worktree = tmp_path / "repo"
    worktree.mkdir()
    calls = tmp_path / "calls"
    interpreter = tmp_path / "python"
    interpreter.write_text(
        '#!/bin/bash\nprintf "%s\\t" "$@" >> "$CALLS"\n'
        'printf "\\n" >> "$CALLS"\nexec "$PYTHON" "$@"\n'
    )
    interpreter.chmod(0o755)

    def git(*args, input=None):
        result = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            cwd=worktree, input=input, text=True, capture_output=True, check=True,
        )
        return result.stdout.strip()

    def write(name, contents):
        path = worktree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)

    def stage(*names):
        entries = []
        for name in names:
            blob = git("hash-object", "-w", "--", name)
            entries.append(f"100644 {blob}\t{name}\n")
        git("update-index", "--index-info", input="".join(entries))

    head = None

    def snapshot(*names):
        nonlocal head
        stage(*names)
        parents = ["-p", head] if head else []
        head = git("commit-tree", git("write-tree"), *parents, "-m", "test fixture")
        git("update-ref", "HEAD", head)
        return head

    def gate(instruction="", base="", **env):
        calls.write_text("")
        result = run(
            'rc=0; pre_review_self_verify job session "$DIR" "$INST" "$BASE" || rc=$?; '
            'printf "RAN:%s BAD:%s\\nPREFIX:%s" "$SELF_VERIFY_RAN" "$SELF_VERIFY_BAD" "$SELF_VERIFY_PREFIX"; '
            'exit "$rc"',
            raw=True, DIR=str(worktree), INST=instruction, BASE=base,
            RUNNER_HEAVY_DIR=str(tmp_path / "lane"), CALLS=str(calls), PYTHON=sys.executable,
            **{"PIPELINE_SELF_VERIFY_PYTHON": str(interpreter), **env},
        )
        argv = [line.rstrip("\t").split("\t") for line in calls.read_text().splitlines()]
        return result, argv

    git("init", "--initial-branch=main")
    write("app/foo.py", "VALUE = 1\n")
    write(FOO_TEST, "from app.foo import VALUE\n\ndef test_foo():\n    assert VALUE == 2\n")
    base = snapshot("app/foo.py", FOO_TEST)
    git("update-ref", "refs/remotes/origin/main", base)
    return SimpleNamespace(path=worktree, write=write, gate=gate, git=git, stage=stage, snapshot=snapshot)


@pytest.mark.parametrize("value", [2, 3])
def test_changed_app_runs_related_test_without_section(repo, value):
    repo.write("app/foo.py", f"VALUE = {value}\n")

    result, calls = repo.gate("`pytest tests/unit/ignored.py`")

    assert calls == [["-m", "pytest", "-q", FOO_TEST]]
    assert "self_verify_skipped_no_section" not in result.stdout
    if value == 2:
        assert result.returncode == 0
        assert "RAN:1 BAD:0" in result.stdout
    else:
        assert result.returncode == 1
        assert "FAIL:self_verify_failed:related tests:" in result.stdout
        assert "assert 3 == 2" in result.stdout


@pytest.mark.parametrize("target", [FOO_TEST, f"./{FOO_TEST}::test_foo", '"tests/unit/test_f*.py"'])
def test_explicit_test_is_only_run_once(repo, target):
    repo.write("app/foo.py", "VALUE = 2\n")

    result, calls = repo.gate(f"## 검증\npython3 -m pytest -q {target}")

    assert result.returncode == 0
    assert len(calls) == 1
    assert "RAN:1 BAD:0" in result.stdout
    assert "related tests:" not in result.stdout


def test_unit_wrapper_target_is_only_run_once(repo):
    repo.write("app/foo.py", "VALUE = 2\n")
    repo.write("scripts/run_unit_tests.sh", '#!/bin/bash\nexec "$PIPELINE_SELF_VERIFY_PYTHON" -m pytest -q "$@"\n')

    result, calls = repo.gate(f"## 검증\nbash scripts/run_unit_tests.sh {FOO_TEST}")

    assert result.returncode == 0
    assert calls == [["-m", "pytest", "-q", FOO_TEST]]
    assert "RAN:1 BAD:0" in result.stdout


@pytest.mark.parametrize("limit", [None, "2"])
def test_related_tests_are_sorted_and_capped(repo, limit):
    test_files = [f"tests/unit/test_ref_{i:02}.py" for i in range(11)]
    for path in reversed(test_files):
        repo.write(path, "# foo reference\ndef test_related():\n    pass\n")
    full_match = "tests/unit/test_z_full.py"
    repo.write(full_match, "# app/foo.py\ndef test_full_reference():\n    pass\n")
    base = repo.snapshot(*test_files, full_match)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    repo.write("app/foo.py", "VALUE = 2\n")
    changed = "tests/unit/test_zz_changed.py"
    repo.write(changed, "def test_changed():\n    pass\n")

    env = {} if limit is None else {"PIPELINE_SELF_VERIFY_RELATED_MAX": limit}
    result, calls = repo.gate(**env)

    expected_limit = 10 if limit is None else int(limit)
    sorted_files = [changed, FOO_TEST, full_match, *sorted(test_files)]
    omitted = len(sorted_files) - expected_limit
    assert result.returncode == 0
    selected = sorted_files[:expected_limit]
    assert calls == [["-m", "pytest", "-q", changed], ["-m", "pytest", "-q", *selected[1:]]]
    assert f'EVENT:self_verify_related_limit:{{"omitted_count":{omitted}}}' in result.stdout


@pytest.mark.parametrize("switch", ["PIPELINE_SELF_VERIFY", "NO_SELF_VERIFY", "PIPELINE_SELF_VERIFY_RELATED_MAX"])
def test_opt_out(repo, switch):
    repo.write("app/foo.py", "VALUE = 2\n")
    unrelated = "tests/unit/test_explicit.py"
    repo.write(unrelated, "def test_explicit():\n    pass\n")
    instruction = f"## 검증\npytest -q {unrelated}"
    env = {} if switch == "NO_SELF_VERIFY" else {switch: "0"}
    if switch == "NO_SELF_VERIFY":
        instruction = "NO_SELF_VERIFY\n" + instruction

    result, calls = repo.gate(instruction, **env)

    assert result.returncode == 0
    expected = [["-m", "pytest", "-q", unrelated]] if switch == "PIPELINE_SELF_VERIFY_RELATED_MAX" else []
    assert calls == expected
    assert "related tests:" not in result.stdout


def test_collection_error_is_unavailable(repo):
    repo.write("app/foo.py", "VALUE = 2\n")
    repo.write(FOO_TEST, "import missing_runner_fixture_dependency\n")

    result, calls = repo.gate()

    assert result.returncode == 0
    assert calls == [["-m", "pytest", "-q", FOO_TEST]]
    assert "EVENT:self_verify_unavailable:" in result.stdout
    assert "self_verify_failed" not in result.stdout
    assert "RAN:0 BAD:1" in result.stdout
    assert "rc=2" in result.stdout.split("PREFIX:", 1)[1]
    assert "unavailable" in result.stdout.split("PREFIX:", 1)[1]


@pytest.mark.parametrize("use_start_sha", [True, False])
def test_diff_combines_committed_staged_and_untracked_changes(repo, use_start_sha):
    path_test = "tests/unit/test_path reference.py"
    repo.write(path_test, "# app/nested/staged.py\ndef test_file_path():\n    pass\n")
    base = repo.snapshot(path_test)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    repo.write("app/foo.py", "VALUE = 2\n")
    committed = repo.snapshot("app/foo.py")
    if use_start_sha:
        repo.git("update-ref", "refs/remotes/origin/main", committed)
    repo.write("app/nested/staged.py", "pass\n")
    repo.stage("app/nested/staged.py")
    changed_test = "tests/unit/test_new.py"
    repo.write(changed_test, "def test_new():\n    pass\n")

    result, calls = repo.gate(base=base if use_start_sha else "")

    assert result.returncode == 0
    assert calls == [["-m", "pytest", "-q", changed_test], ["-m", "pytest", "-q", FOO_TEST, path_test]]


@pytest.mark.parametrize("deleted", ["app/foo.py", FOO_TEST])
def test_deleted_file_is_not_selected(repo, deleted):
    (repo.path / deleted).unlink()

    result, calls = repo.gate()

    assert result.returncode == 0
    assert calls == []
    assert "self_verify_skipped_no_section" in result.stdout


def test_related_batch_is_separate_from_three_instruction_commands(repo):
    explicit = [f"tests/unit/test_explicit_{i}.py" for i in range(3)]
    for path in explicit:
        repo.write(path, "def test_explicit():\n    pass\n")
    base = repo.snapshot(*explicit)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    repo.write("app/foo.py", "VALUE = 2\n")

    result, calls = repo.gate("## 검증 명령\n" + "\n".join(f"pytest -q {path}" for path in explicit))

    assert result.returncode == 0
    assert calls == [["-m", "pytest", "-q", path] for path in [*explicit, FOO_TEST]]
    assert "RAN:4 BAD:0" in result.stdout


@pytest.mark.parametrize("missing_pytest", [True, False])
def test_unavailable_interpreter_and_failure_feedback_tail(repo, tmp_path, missing_pytest):
    repo.write("app/foo.py", "VALUE = 2\n")
    stub = tmp_path / "custom-python"
    output = (
        'echo "$0: No module named pytest"'
        if missing_pytest else 'for i in {01..30}; do echo "test-line-$i"; done'
    )
    stub.write_text(f"#!/bin/bash\n{output}\nexit 1\n")
    stub.chmod(0o755)

    env = {"PATH": str(isolated_verify_path(tmp_path))} if missing_pytest else {}
    result, _ = repo.gate(PIPELINE_SELF_VERIFY_PYTHON=str(stub), **env)

    if missing_pytest:
        assert result.returncode == 0
        assert "EVENT:self_verify_unavailable:" in result.stdout
        assert "RAN:0 BAD:1" in result.stdout
    else:
        assert result.returncode == 1
        assert "FAIL:self_verify_failed:" in result.stdout
        assert "test-line-10" not in result.stdout
        assert "test-line-11" in result.stdout
        assert "test-line-30" in result.stdout


def test_module_priority_and_common_stem(repo):
    repo.write("app/main.py", "VALUE = 1\n")
    paths = [f"tests/unit/test_a_path_{i:02}.py" for i in range(10)]
    modules = [f"tests/unit/test_z_module_{i:02}.py" for i in range(10)]
    for path in paths:
        repo.write(path, "# app/main.py\n")
    for path in modules:
        repo.write(path, "# app.main\n")
    repo.write("tests/unit/test_stem_only.py", "# main\n")
    repo.write("tests/unit/test_import.py", "from app import main\n")
    repo.write("tests/unit/test_extra.py", "# app.main_extra\n")
    base = repo.snapshot("app/main.py", *paths, *modules, "tests/unit/test_stem_only.py", "tests/unit/test_import.py", "tests/unit/test_extra.py")
    repo.git("update-ref", "refs/remotes/origin/main", base)
    repo.write("app/main.py", "VALUE = 2\n")
    result, calls = repo.gate()
    assert result.returncode == 0
    assert calls == [["-m", "pytest", "-q", "tests/unit/test_import.py", *modules[:9]]]
    assert "test_stem_only" not in result.stdout
    assert "test_extra" not in result.stdout


def test_normal_stem_still_selected(repo):
    path = "tests/unit/test_stem.py"
    repo.write(path, "# foo\n")
    base = repo.snapshot(path)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    repo.write("app/foo.py", "VALUE = 2\n")
    result, calls = repo.gate()
    assert result.returncode == 0
    assert calls[0][-2:] == [FOO_TEST, path]


@pytest.mark.parametrize(("output", "success"), [
    ("tests/unit/test_foo.py .... [ 50%]", True),
    ("tests/unit/test_foo.py ..F. [ 50%]", False),
    ("no progress", False),
    ("tests/unit/test_foo.py .... [ 50%]\ntests/unit/test_bar.py ..F", False),
    ("tests/unit/test_foo.py .... [ 50%]\nERROR broken", False),
])
def test_reference_timeout_classification(repo, tmp_path, output, success):
    repo.write("app/foo.py", "VALUE = 2\n")
    stub = tmp_path / "timeout-python"
    stub.write_text(f"#!/bin/bash\nprintf '%s\\n' {shlex.quote(output)}\nexit 124\n")
    stub.chmod(0o755)
    result, _ = repo.gate(PIPELINE_SELF_VERIFY_PYTHON=str(stub))
    assert result.returncode == (0 if success else 1), result.stdout
    if success:
        assert "RAN:0 BAD:1" in result.stdout
        assert "EVENT:self_verify_timeout_inconclusive:" in result.stdout
        assert "관련 시험 시간 초과 — 완료되지 않음, 그때까지 실패 0건" in result.stdout
        assert "DB:" in result.stdout and FOO_TEST in result.stdout
    else:
        assert "FAIL:self_verify_failed:" in result.stdout
        assert "시간 초과" in result.stdout


@pytest.mark.parametrize("changed", [True, False])
def test_changed_test_and_explicit_timeout_fail(repo, tmp_path, changed):
    repo.write(FOO_TEST, "def test_changed(): pass\n")
    stub = tmp_path / "timeout-python"
    stub.write_text("#!/bin/bash\necho 'tests/unit/test_foo.py .... [ 50%]'\nexit 124\n")
    stub.chmod(0o755)
    instruction = "" if changed else f"## 검증\npytest -q {FOO_TEST}"
    result, _ = repo.gate(instruction, PIPELINE_SELF_VERIFY_PYTHON=str(stub))
    assert result.returncode == 1
    assert "시간 초과" in result.stdout
    assert "self_verify_timeout_inconclusive" not in result.stdout


def test_combined_budget_and_file_limit(repo, tmp_path):
    repo.write("app/foo.py", "VALUE = 2\n")
    changed = "tests/unit/test_changed.py"
    repo.write(changed, "def test_changed(): pass\n")
    extra = "tests/unit/test_more.py"
    repo.write(extra, "# app.foo\n")
    base = repo.snapshot(extra)
    repo.git("update-ref", "refs/remotes/origin/main", base)
    stub = tmp_path / "slow-python"
    stub.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALLS"\nif [[ "$*" == *test_changed.py* ]]; then sleep 1; else echo "tests/unit/test_foo.py .... [ 50%]"; sleep 4; fi\nexit 0\n')
    stub.chmod(0o755)
    start = time.monotonic()
    result, calls = repo.gate(PIPELINE_SELF_VERIFY_PYTHON=str(stub), PIPELINE_SELF_VERIFY_TIMEOUT_SEC="4", PIPELINE_SELF_VERIFY_RELATED_MAX="2")
    elapsed = time.monotonic() - start
    assert result.returncode == 0, result.stdout
    assert len(calls) == 2
    assert changed in calls[0][0]
    assert FOO_TEST in calls[1][0]
    assert elapsed < 6
    assert "EVENT:self_verify_timeout_inconclusive:" in result.stdout
    assert extra not in result.stdout


def test_related_budget_excludes_lock_wait(repo, tmp_path):
    lane = tmp_path / "lane"
    lane.mkdir()
    repo.write("app/foo.py", "VALUE = 2\n")
    changed = "tests/unit/test_changed.py"
    repo.write(changed, "def test_changed(): pass\n")
    stub = tmp_path / "quick-python"
    stub.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALLS"\nexit 0\n')
    stub.chmod(0o755)
    with (lane / "slot-0").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        timer = threading.Timer(4, lambda: fcntl.flock(held, fcntl.LOCK_UN))
        timer.start()
        try:
            result, calls = repo.gate(PIPELINE_SELF_VERIFY_PYTHON=str(stub), PIPELINE_SELF_VERIFY_TIMEOUT_SEC="2",
                                      PIPELINE_SELF_VERIFY_LOCK_WAIT_SEC="10")
        finally:
            timer.join()
    assert result.returncode == 0, result.stdout
    assert len(calls) == 2
    assert "RAN:2 BAD:0" in result.stdout
