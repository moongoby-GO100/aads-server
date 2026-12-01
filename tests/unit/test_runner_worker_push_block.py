"""Worker Git settings and the independent pre-push guard."""
import os
from pathlib import Path
import subprocess

REPO = Path(__file__).resolve().parents[2]


def run(*args, cwd=None, env=None, input=None):
    return subprocess.run(args, cwd=cwd, env=env, input=input, text=True, capture_output=True)


def worker_env():
    script = (REPO / "scripts/pipeline-runner.sh").read_text()
    start = script.index("runner_worker_git_env() {")
    end = script.index("\n}\n", start) + 2
    result = run("bash", "-c", script[start:end] + '\nrunner_worker_git_env\nprintf "%s\\n" "${RUNNER_WORKER_GIT_ENV[@]}"', env={**os.environ, "GIT_CONFIG_COUNT": "0"})
    assert result.returncode == 0
    return {**os.environ, **dict(line.split("=", 1) for line in result.stdout.splitlines())}


def test_worker_push_block_and_normal_push(tmp_path):
    remote, local = tmp_path / "remote.git", tmp_path / "local"
    assert run("git", "init", "--bare", str(remote)).returncode == 0
    assert run("git", "init", str(local)).returncode == 0
    assert run("git", "remote", "add", "origin", str(remote), cwd=local).returncode == 0
    tree = run("git", "mktree", cwd=local, input="").stdout.strip()
    identity = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
    sha = run("git", "commit-tree", tree, "-m", "test", cwd=local, env=identity).stdout.strip()
    assert run("git", "update-ref", "refs/heads/main", sha, cwd=local).returncode == 0
    assert run("git", "push", "origin", "refs/heads/main", cwd=local, env=worker_env()).returncode != 0
    assert run("git", "push", "origin", "refs/heads/main", cwd=local).returncode == 0


def test_pre_push_rejects_worker_even_with_override():
    result = run("bash", str(REPO / "scripts/hooks/pre-push"), env={**os.environ, "AADS_RUNNER_PHASE": "worker", "ALLOW_FORCE_PUSH": "1"})
    assert result.returncode != 0
    assert "러너 워커 단계 push 금지 — 승인 후 러너가 push 합니다" in result.stderr
