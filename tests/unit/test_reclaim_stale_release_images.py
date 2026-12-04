"""Run the release-only cleanup with fake Docker, a fake ledger, and fake df."""

import fcntl
import json
import os
from pathlib import Path
import subprocess

import pytest


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

DOCKER = '''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
data = json.loads(Path(os.environ["INVENTORY"]).read_text())
with Path(os.environ["DOCKER_CALLS"]).open("a") as log:
    print(json.dumps(args), file=log)

if args[:3] == ["exec", "aads-postgres", "psql"]:
    assert "ON_ERROR_STOP=1" in args
    assert "WITH protected_releases AS" in args[-1] and "WITH recent_success AS" in args[-1]
    assert "'running','verifying','syncing_standby'" in args[-1]
    status = os.environ.get("LEDGER", "idle")
    if status == "failed":
        sys.exit(1)
    if status == "invalid":
        print("unexpected")
    else:
        print(f"deploy:{status}")
        if status == "idle":
            print("release:protected")
elif args == ["ps", "-aq"]:
    print(*data["containers"], sep="\\n")
elif args[:2] == ["inspect", "--format"]:
    if os.environ.get("INSPECT_FAIL"):
        sys.exit(1)
    for container in args[3:]:
        print(*data["containers"][container], sep="|")
elif args[:2] == ["image", "ls"]:
    assert "--no-trunc" in args
    for ref, image in data["images"].items():
        print(*ref.rsplit(":", 1), image[0], sep="|")
elif args[:3] == ["image", "inspect", "--format"]:
    if ".Created" in args[3]:
        _, created, digests = next(image for image in data["images"].values() if image[0] == args[4])
        print(created, digests, sep="|")
    else:
        image_id, _, digests = data["images"][args[4]]
        if os.environ.get("MOVED_TAG") == args[4]:
            image_id = "sha256:" + "f" * 64
        print(image_id, digests, sep="|")
elif args[:2] == ["rmi", "--no-prune"] and len(args) == 3:
    with Path(os.environ["DELETED"]).open("a") as log:
        print(args[2], file=log)
else:
    sys.exit(f"Unexpected Docker invocation: {args}")
'''

DF = '''#!/bin/bash
used="$DISK_USED"
[[ -s "$DELETED" ]] && used="$DISK_AFTER"
printf '%s\\n' 'Filesystem 1024-blocks Used Available Capacity Mounted on'
printf '/dev/root 1000 700 300 %s%% /\\n' "$used"
'''


@pytest.fixture
def host(tmp_path):
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DOCKER_CALLS": str(tmp_path / "docker-calls"),
        "INVENTORY": str(tmp_path / "inventory"),
        "DELETED": str(tmp_path / "deleted"),
        "AADS_DEPLOY_FLOCKFILE": str(tmp_path / "deploy.lock"),
        "DISK_USED": "74",
        "DISK_AFTER": "72",
    }
    binaries = {
        "docker": DOCKER,
        "df": DF,
        "pgrep": '#!/bin/bash\n[[ -n "$DEPLOY_COMMAND" && "$DEPLOY_COMMAND" =~ $2 ]]\n',
        "ps": "#!/bin/bash\nexit 0\n",
        "full-cleanup": '#!/bin/bash\nprintf "called\\n" > "${DELETED}.full"\n',
    }
    for name, body in binaries.items():
        binary = tmp_path / name
        binary.write_text(body)
        binary.chmod(0o755)

    images = {}

    def add_image(ref, day, digests=1):
        image_id = f"sha256:{len(images) + 1:064x}"
        images[ref] = [image_id, f"2026-11-{day:02d}T12:00:00Z", digests]
        return image_id

    add_image("aads-server:obsolete", 17)
    api = add_image("aads-server:active", 25)
    add_image("aads-server:rollback", 24)
    add_image("aads-server:older-pending", 29)
    add_image("aads-server:newest-pending", 30)
    stopped = add_image("aads-server:stopped", 20)
    add_image("aads-server:protected", 19)
    add_image("aads-server:local-only", 18, digests=0)
    for tag in ("active", "rollback", "newest-pending", "stopped", "protected", "local-only"):
        images[f"aads-server:{tag}-alias"] = images[f"aads-server:{tag}"]
    add_image("aads-dashboard:obsolete", 14)
    dashboard = add_image("aads-dashboard:active", 21)
    add_image("aads-dashboard:rollback", 20)
    add_image("aads-dashboard:newest-pending", 22)
    for repo in (
        "aads-server-deps", "aads-server-yeoljeong-finance", "aads-server-aads-x",
        "aads-dashboard-aads-x", "localhost:5000/aads-server", "postgres",
    ):
        add_image(f"{repo}:outside", 1)
    add_image("aads-server:<none>", 1)

    Path(env["INVENTORY"]).write_text(json.dumps({
        "images": images,
        "containers": {"api": [api, "true"], "stopped": [stopped, "false"], "dashboard": [dashboard, "true"]},
    }))
    return env


def run_reclaim(host, *, script=SCRIPTS / "reclaim_stale_release_images.sh", **overrides):
    result = subprocess.run(
        ["bash", str(script)], env={**host, **overrides}, capture_output=True, text=True, timeout=15, check=True,
    )
    calls_path = Path(host["DOCKER_CALLS"])
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
    return result.stdout, calls


def test_reclaims_only_unprotected_tags_from_the_two_release_repositories(host):
    output, calls = run_reclaim(host)
    removed = {tuple(call) for call in calls if call[0] == "rmi"}
    assert removed == {
        ("rmi", "--no-prune", "aads-server:older-pending"),
        ("rmi", "--no-prune", "aads-server:obsolete"),
        ("rmi", "--no-prune", "aads-dashboard:obsolete"),
    }
    assert ["ps", "-aq"] in calls
    for _, _, ref in removed:
        assert f"reclaimed release image tag: {ref}" in output
    assert "before (df -P /)" in output and "74% /" in output
    assert "after (df -P /)" in output and "72% /" in output


@pytest.mark.parametrize("command", ["/bin/bash /work/api/deploy.sh bluegreen", "./deploy.sh warm-deps"])
def test_skips_deploy_processes(host, command):
    output, calls = run_reclaim(host, DEPLOY_COMMAND=command)
    assert "deploy.sh process running" in output
    assert not calls


def test_skips_when_deployment_holds_the_lock(host):
    with Path(host["AADS_DEPLOY_FLOCKFILE"]).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output, calls = run_reclaim(host)
    assert "deployment/dependency build active" in output
    assert not calls


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"LEDGER": "busy"}, "deploy_runs has active deployments"),
        ({"LEDGER": "failed"}, "release ledger unavailable"),
        ({"LEDGER": "invalid"}, "unexpected release ledger response"),
        ({"INSPECT_FAIL": "1"}, "container images unavailable"),
    ],
)
def test_skips_when_protections_cannot_be_confirmed(host, overrides, reason):
    output, calls = run_reclaim(host, **overrides)
    assert reason in output
    assert not any(call[0] == "rmi" for call in calls)


def test_skips_tag_whose_image_changed_after_inventory(host):
    ref = "aads-server:obsolete"
    _, calls = run_reclaim(host, MOVED_TAG=ref)
    assert ["rmi", "--no-prune", ref] not in calls
    assert ["rmi", "--no-prune", "aads-dashboard:obsolete"] in calls


@pytest.mark.parametrize("overrides", [{"DISK_USED": "73"}, {"AADS_STALE_IMAGE_RECLAIM_THRESHOLD": "75"}])
def test_no_activity_below_threshold(host, overrides):
    output, calls = run_reclaim(host, **overrides)
    assert not output
    assert not calls


@pytest.mark.parametrize("after", ["81", "82"])
def test_guard_uses_post_reclaim_disk_usage_for_full_cleanup(host, tmp_path, after):
    source = (SCRIPTS / "disk_guard.sh").read_text()
    guard = tmp_path / "disk_guard.sh"
    guard.write_text(source.replace(
        "/root/aads/aads-server/scripts/disk_cleanup_v2.sh", str(tmp_path / "full-cleanup"),
    ).replace("/tmp/.aads-disk-guard-last", str(tmp_path / "guard-stamp")))
    (tmp_path / "reclaim_stale_release_images.sh").symlink_to(SCRIPTS / "reclaim_stale_release_images.sh")
    output, _ = run_reclaim(host, script=guard, DISK_USED="84", DISK_AFTER=after, AADS_ALERT_SCRIPT="/dev/null")
    assert "reclaimed release image tag" in output
    assert Path(host["DELETED"] + ".full").exists() == (after == "82")
