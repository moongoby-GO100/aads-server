"""Docker 대신 인자를 기록하고, 컨테이너 진입 코드는 가짜 Playwright로 실행한다."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/run_unit_tests.sh"
TARGET = "tests/unit/test_example.py"
MODE = "--chromium-preflight"
CACHE = "/root/.cache/ms-playwright"
SHELL = "chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell"

FAKE_DOCKER = """#!/bin/bash
case "$1" in
    inspect) echo aads-server:official ;;
    run)
        printf '%s\\0' "$@" > "$LOG"
        echo run >> "$RUNS"
        exit "${MOCK_RC:-0}" ;;
    rm) echo "$3" >> "$REMOVED" ;;
esac
"""

FAKE_PLAYWRIGHT = """
const fs = require("node:fs");
const assert = require("node:assert/strict");
const log = step => fs.appendFileSync(process.env.EVENTS, step + "\\n");
const failure = process.env.FAILURE;
exports.chromium = {
    async launch(options) {
        log("launch");
        assert.equal(options.chromiumSandbox, true);
        assert.equal(options.headless, true);
        assert.equal(options.executablePath, process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE);
        assert.equal(process.env.HOME, process.cwd());
        assert.equal(fs.statSync(process.env.HOME).mode & 0o777, 0o700);
        if (failure === "sandbox") throw Error("No usable sandbox!");
        if (failure === "permission") throw Error("Operation not permitted");
        if (failure === "timeout") throw Error("Timeout 30000ms exceeded");
        if (failure === "hang") await new Promise(resolve => setTimeout(resolve, 30000));
        return {
            version: () => failure === "version" ? "other" : "151.0.7922.34",
            async newPage() {
                return {
                    async setContent(html) {
                        log("DOM");
                        assert.equal(html, '<main id="probe">aads-local</main>');
                        if (failure === "read") throw Error("page closed");
                    },
                    locator(selector) {
                        assert.equal(selector, "#probe");
                        return {textContent: async () => failure === "DOM" ? "wrong" : "aads-local"};
                    },
                };
            },
            async close() {
                log("close");
                if (failure === "close") throw Error("close failed");
            },
        };
    },
};
"""


def executable(path, content):
    path.write_text(content)
    path.chmod(0o755)


@pytest.fixture
def runner(tmp_path):
    root = tmp_path / "repo"
    script = root / "scripts/run_unit_tests.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    target = root / TARGET
    target.parent.mkdir(parents=True)
    target.write_text("def test_example(): pass\n")
    executable(tmp_path / "docker", FAKE_DOCKER)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "LOG": str(tmp_path / "args"),
        "RUNS": str(tmp_path / "runs"),
        "REMOVED": str(tmp_path / "removed"),
        "AADS_UT_LOCK_DIR": str(tmp_path / "slots"),
        "AADS_ACTIVE_CONTAINER_FILE": str(tmp_path / "absent"),
        "AADS_HEAVY_JOB_ID": "runner-mock",
        "UNIT_TEST_TIMEOUT": "20",
        "AADS_TEST_NODE_BIN": "/unsafe/node",
        "AADS_DASHBOARD_ROOT": "/unsafe/dashboard",
        "REVIEW_EVIDENCE_NETWORK": "host",
        "JWT_SECRET_KEY": "host-secret",
        "PLAYWRIGHT_BROWSERS_PATH": "/unsafe/browser",
    }

    def run(*args, **extra):
        return subprocess.run(
            ["bash", str(script), *args],
            env={**env, **extra},
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    return run


def docker_args(tmp_path):
    return (tmp_path / "args").read_text().split("\0")[:-1]


def test_browser_mode_uses_one_isolated_run(runner, tmp_path):
    result = runner(MODE, TARGET + "::test_example", TARGET)
    assert result.returncode == 0, result.stderr
    args = docker_args(tmp_path)
    assert (tmp_path / "runs").read_text().splitlines() == ["run"]
    assert {
        "--rm",
        "--init",
        "--read-only",
        "aads.unit_test=1",
        "aads.runner_job=runner-mock",
    } <= set(args)
    assert args[args.index("--user") + 1] == "65534:65534"
    assert args[args.index("--network") + 1] == "none"
    assert "--pull=never" in args and "--tmpfs" in args
    assert f"type=bind,src={tmp_path}/repo,dst=/app,readonly" in args
    assert args[args.index("aads-server:official") + 1 :][:6] == [
        "timeout",
        "-k",
        "10",
        "20",
        "bash",
        "-ec",
    ]
    assert args[-2:] == [TARGET + "::test_example", TARGET]
    assert not any(
        word in arg
        for arg in args[: args.index("aads-server:official")]
        for word in (
            CACHE,
            "/unsafe",
            "host-secret",
            "/root/.ssh",
            "pip install",
            "--privileged",
            "--cap-add",
        )
    )


def test_explicit_cache_is_fixed_read_only_and_rejects_unsafe_paths(runner, tmp_path):
    # 고정 경로만 임시 디렉터리로 치환하고 소유자 검사는 가짜 stat으로 모의한다.
    cache = tmp_path / "cache"
    script = tmp_path / "repo/scripts/run_unit_tests.sh"
    script.write_text(script.read_text().replace(CACHE, str(cache)))
    executable(
        tmp_path / "stat",
        """#!/bin/bash
if [[ "$2" == %u ]]; then echo 0; else /usr/bin/stat "$@"; fi
""",
    )
    args = (MODE, "--use-browser-cache", TARGET)
    assert runner(*args).returncode == 2
    cache.mkdir(mode=0o777)
    cache.chmod(0o777)
    assert runner(*args).returncode == 2
    cache.rmdir()
    cache.symlink_to(tmp_path / "repo")
    assert runner(*args).returncode == 2
    assert not (tmp_path / "args").exists()
    cache.unlink()
    cache.mkdir(mode=0o755)
    assert runner(*args).returncode == 0
    assert f"type=bind,src={cache},dst=/ms-playwright,readonly" in docker_args(tmp_path)


@pytest.mark.parametrize(
    "args",
    [
        (MODE,),
        (MODE, "tests/unit"),
        (MODE, "../test_example.py"),
        (MODE, "--use-browser-cache", "/tmp/cache", TARGET),
        (MODE, TARGET, "-k", "foo"),
    ],
)
def test_invalid_selection_never_starts_container(runner, tmp_path, args):
    assert runner(*args).returncode == 2
    assert not (tmp_path / "args").exists()


def test_browser_rejects_untrusted_deps_disabled_node_and_symlink(runner, tmp_path):
    assert runner(MODE, TARGET, AADS_TESTDEPS_DIR="/tmp/other").returncode == 2
    assert runner(MODE, TARGET, AADS_TEST_NO_NODE="1").returncode == 2
    (tmp_path / "repo/tests/unit/test_link.py").symlink_to(tmp_path / "repo" / TARGET)
    assert runner(MODE, "tests/unit/test_link.py").returncode == 2
    assert not (tmp_path / "args").exists()


@pytest.mark.parametrize("rc, expected", [(1, 1), (5, 2), (124, 1), (137, 1)])
def test_exit_contract_and_reaping(runner, tmp_path, rc, expected):
    assert runner(MODE, TARGET, MOCK_RC=str(rc)).returncode == expected
    args = docker_args(tmp_path)
    if rc == 137:
        assert (tmp_path / "removed").read_text().strip() == args[args.index("--name") + 1]
    else:
        assert not (tmp_path / "removed").exists()


@pytest.fixture
def container(runner, tmp_path):
    """Simulate only the image's UID, filesystem and Python driver discovery."""
    assert runner(MODE, TARGET).returncode == 0
    args = docker_args(tmp_path)
    command = args[args.index("timeout") :]
    driver = tmp_path / "driver"
    pkg = driver / "package"
    pkg.mkdir(parents=True)
    (driver / "node").symlink_to(shutil.which("node"))
    (pkg / "package.json").write_text(json.dumps({"version": "1.62.0"}))
    (pkg / "browsers.json").write_text(
        json.dumps(
            {
                "browsers": [
                    {
                        "name": "chromium-headless-shell",
                        "revision": "1234",
                        "browserVersion": "151.0.7922.34",
                    }
                ]
            }
        )
    )
    (pkg / "index.js").write_text(FAKE_PLAYWRIGHT)
    binary = pkg / ".local-browsers" / SHELL
    binary.parent.mkdir(parents=True)
    executable(binary, "#!/bin/bash\nexit 99\n")
    executable(tmp_path / "id", '#!/bin/bash\necho "${MOCK_UID:-65534}"\n')
    executable(
        tmp_path / "python3",
        f'''#!/bin/bash
if [[ "$1" == -I ]]; then
    [[ "$FAILURE" != missing ]] || exit 1
    echo "{driver}"
else
    echo pytest >> "$EVENTS"
    exec "{sys.executable}" "$@"
fi
''',
    )
    executable(
        tmp_path / "mktemp", f'#!/bin/bash\nexec /usr/bin/mktemp -d "{tmp_path}/home.XXXXXXXX"\n'
    )
    (tmp_path / "repo" / TARGET).write_text("""
import os
from pathlib import Path

def test_example():
    assert Path(os.environ["HOME"], "browser-path").read_text() == os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE"]
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(Path(os.environ["PLAYWRIGHT_MODULE"]) / ".local-browsers")
    assert os.environ["NODE_OPTIONS"].startswith("--require=")
""")
    command[6] = command[6].replace("cd /app ", f"cd '{tmp_path}/repo' ")
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PYTHONPATH": os.pathsep.join(sys.path),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "EVENTS": str(tmp_path / "events"),
        "PLAYWRIGHT_BROWSERS_PATH": str(pkg / ".local-browsers"),
        "FAILURE": "",
    }

    def run(failure="", **extra):
        if failure == "hang":
            command[3] = "1"
        result = subprocess.run(
            command,
            env={**env, "FAILURE": failure, **extra},
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        events = tmp_path / "events"
        return result, events.read_text().splitlines() if events.exists() else []

    return run, binary


def test_probe_and_close_precede_real_pytest(container):
    run, _ = container
    result, events = run()
    assert result.returncode == 0, result.stderr + result.stdout
    assert events == ["launch", "DOM", "close", "pytest"]
    assert "1 passed" in result.stdout


def test_global_timeout_blocks_pytest(container):
    run, _ = container
    result, events = run("hang")
    assert result.returncode == 124
    assert events == ["launch"]


@pytest.mark.parametrize("violation", ["wrong-browser", "sandbox-disabled"])
def test_pytest_cannot_launch_a_different_or_unsandboxed_browser(container, tmp_path, violation):
    run, binary = container
    executable(binary, '#!/bin/bash\necho spawned >> "$EVENTS"\n')
    (tmp_path / "repo" / TARGET).write_text("""
import os
import subprocess

def test_example():
    subprocess.run(["node", "-e", '''
        const args = ["--remote-debugging-pipe"];
        let file = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
        if (process.env.FAILURE === "wrong-browser") file = "/bin/true";
        else args.push("--no-" + "sandbox");
        require("node:child_process").spawn(file, args);
    '''], check=True)
""")
    result, events = run(violation)
    assert result.returncode == 1
    assert "browser mismatch or sandbox disabled" in result.stdout
    assert events == ["launch", "DOM", "close", "pytest"]


@pytest.mark.parametrize(
    "failure, reason, events",
    [
        ("missing", "Playwright unavailable", []),
        ("sandbox", "sandbox: No usable sandbox!", ["launch"]),
        ("permission", "permission: Operation not permitted", ["launch"]),
        ("timeout", "timeout: Timeout", ["launch"]),
        ("version", "Chromium version mismatch", ["launch", "close"]),
        ("read", "DOM: page closed", ["launch", "DOM", "close"]),
        ("DOM", "DOM mismatch", ["launch", "DOM", "close"]),
        ("close", "close failed", ["launch", "DOM", "close"]),
    ],
)
def test_probe_failure_blocks_pytest(container, failure, reason, events):
    run, _ = container
    result, actual = run(failure)
    assert result.returncode != 0 and reason in result.stderr
    assert actual == events


@pytest.mark.parametrize(
    "failure, reason",
    [
        ("uid", "unexpected uid"),
        ("path", "untrusted browser path"),
        ("node", "missing Node"),
        ("missing", "ENOENT"),
        ("permission", "EACCES"),
        ("revision", "revision mismatch"),
        ("symlink", "untrusted browser executable"),
        ("module", "Playwright or Chromium revision mismatch"),
    ],
)
def test_invalid_installation_never_launches(container, tmp_path, failure, reason):
    run, binary = container
    env = {}
    if failure == "uid":
        env["MOCK_UID"] = "0"
    elif failure == "path":
        env["PLAYWRIGHT_BROWSERS_PATH"] = "/unsafe/path"
    elif failure == "node":
        (tmp_path / "driver/node").unlink()
    elif failure == "missing":
        binary.unlink()
    elif failure == "permission":
        binary.chmod(0o644)
    elif failure == "revision":
        binary.parents[1].rename(binary.parents[2] / "chromium_headless_shell-9999")
    elif failure == "symlink":
        binary.unlink()
        binary.symlink_to(tmp_path / "id")
    elif failure == "module":
        (tmp_path / "driver/package/package.json").write_text('{"version":"1.61.0"}')
    result, events = run(**env)
    assert result.returncode != 0 and reason in result.stderr
    assert events == []


@pytest.mark.parametrize(
    "source",
    [
        'def test_example():\n    import pytest\n    pytest.skip("not available")',
        'import pytest\npytest.skip("missing", allow_module_level=True)',
    ],
)
def test_pytest_skip_is_not_success(container, tmp_path, source):
    run, _ = container
    (tmp_path / "repo" / TARGET).write_text(source)
    result, events = run()
    assert result.returncode == 1 and "skipped tests" in result.stderr
    assert events[-1] == "pytest"
