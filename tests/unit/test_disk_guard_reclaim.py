"""Exercise the guard with fake disk measurements, cleanup and notifications."""
import fcntl
import os
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[2] / "scripts/disk_guard.sh"


@pytest.fixture
def guard(tmp_path):
    script = tmp_path / GUARD.name
    source = GUARD.read_text().replace(
        "/root/aads/aads-server/scripts/disk_cleanup_v2.sh", str(tmp_path / "cleanup")
    ).replace("/tmp/.aads-disk-guard-last", str(tmp_path / "stamp"))
    script.write_text(source)
    files = {
        "df": """#!/bin/bash
free="$BEFORE"
used=99
if [[ -f "$CALLS.image" ]]; then
    free="$IMAGE_FREE"
    used="$IMAGE_USED"
fi
[[ -f "$CALLS" ]] && free="$AFTER"
printf 'Filesystem 1-blocks Used Available Capacity Mounted on\n'
printf '/dev/root 100000 99000 %s %s%% /\n' "$free" "$used"
""",
        "ps": "#!/bin/bash\nexit 0\n",
        "docker": "#!/bin/bash\nexit 1\n",
        "reclaim_stale_release_images.sh": """#!/bin/bash
echo "$IMAGE_OUTPUT"
touch "$CALLS.image"
""",
        "cleanup": """#!/bin/bash
echo cleanup >> "$CALLS"
echo "$CLEANUP_OUTPUT"
exit "$CLEANUP_RC"
""",
        "reclaim_idle_worktrees.sh": """#!/bin/bash
if flock -n "$AADS_DEPLOY_FLOCKFILE" true; then exit 1; fi
echo "idle $*" >> "$CALLS"
echo "$IDLE_OUTPUT"
exit "$IDLE_RC"
""",
        "alert": '#!/bin/bash\necho alert >> "$CALLS"\n',
    }
    for name, body in files.items():
        file = tmp_path / name
        file.write_text(body)
        file.chmod(0o755)

    def run(**changes):
        env = os.environ | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "AADS_STALE_IMAGE_RECLAIM_THRESHOLD": "100",
            "AADS_DISK_GUARD_STAMP": str(tmp_path / "stamp"),
            "AADS_DISK_GUARD_CLEANUP": str(tmp_path / "cleanup"),
            "AADS_DEPLOY_FLOCKFILE": str(tmp_path / "deploy"),
            "AADS_IDLE_LOCK": str(tmp_path / "idle.lock"),
            "AADS_ALERT_SCRIPT": str(tmp_path / "alert"),
            "CALLS": str(tmp_path / "calls"),
            "CLEANUP_OUTPUT": "cleanup diagnostic",
            "CLEANUP_RC": "0",
            "IDLE_OUTPUT": "[idle] eligible=1 removed=1",
            "IDLE_RC": "0",
            "IMAGE_FREE": "1000",
            "IMAGE_USED": "99",
            "IMAGE_OUTPUT": "",
            "BEFORE": "1000",
            "AFTER": "2000",
        }
        return subprocess.run(["bash", str(script)], env=env | changes,
                              capture_output=True, text=True, timeout=10, check=False)

    return run


@pytest.mark.parametrize("changes, outcome", [
    ({"CLEANUP_RC": "9"}, "정리 실패"),
    ({"IDLE_RC": "124"}, "정리 실패"),
    ({"CLEANUP_OUTPUT": "[CLEANUP] deployment/dependency build active; cleanup deferred"}, "정리 보류"),
    ({"IDLE_RC": "75"}, "정리 보류"),
    ({"AADS_STALE_IMAGE_RECLAIM_THRESHOLD": "74", "IMAGE_OUTPUT": "[RECLAIM] ledger unavailable; deferred"}, "정리 보류"),
    ({"IDLE_OUTPUT": "no summary"}, "정리 결과 확인 실패"),
    ({"BEFORE": "invalid"}, "정리 결과 확인 실패"),
    ({"AFTER": "invalid"}, "정리 결과 확인 실패"),
    ({"IDLE_OUTPUT": "[idle] eligible=0 removed=0"}, "정리 완료"),
    ({"IDLE_OUTPUT": "[idle] eligible=0 removed=0", "AFTER": "1000"}, "회수 0바이트"),
    ({"AFTER": "1000"}, "회수 0바이트"),
    ({"AFTER": "900"}, "회수 0바이트"),
    ({}, "정리 완료"),
])
def test_outcomes(guard, tmp_path, changes, outcome):
    result = guard(**changes)
    assert outcome in result.stdout, result
    assert ("정리 완료" in result.stdout) == (outcome == "정리 완료")
    assert f"cleanup_rc={changes.get('CLEANUP_RC', '0')}" in result.stdout
    assert f"idle_rc={changes.get('IDLE_RC', '0')}" in result.stdout
    if "removed=0" in changes.get("IDLE_OUTPUT", ""):
        assert f"{outcome} removed=0" in result.stdout
    assert f"before_bytes={changes.get('BEFORE', '1000')}" in result.stdout
    assert f"after_bytes={changes.get('AFTER', '2000')}" in result.stdout
    assert "idle --apply" in (tmp_path / "calls").read_text()
    assert changes.get("CLEANUP_OUTPUT", "cleanup diagnostic") in result.stdout
    assert (tmp_path / "calls").read_text().count("alert") == 1


def test_only_image_reclaim_increases_free_space(guard):
    result = guard(AADS_STALE_IMAGE_RECLAIM_THRESHOLD="74", IMAGE_FREE="2000", AFTER="2000",
                   IDLE_OUTPUT="[idle] eligible=0 removed=0 failures=0")
    assert "정리 완료 removed=0" in result.stdout, result
    assert "before_bytes=1000 after_bytes=2000" in result.stdout


def test_image_reclaim_below_threshold_skips_full_cleanup(guard, tmp_path):
    result = guard(AADS_STALE_IMAGE_RECLAIM_THRESHOLD="74", IMAGE_FREE="2000", IMAGE_USED="81")
    assert "정리 완료 removed=0" in result.stdout, result
    assert "before_bytes=1000 after_bytes=2000" in result.stdout
    assert not (tmp_path / "calls").exists()
    assert not (tmp_path / "stamp").exists()


def test_deploy_and_interval_skip_without_alert(guard, tmp_path):
    with (tmp_path / "deploy").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "배포 진행 중" in guard().stdout
        assert not (tmp_path / "calls").exists()
    assert "정리 완료" in guard().stdout
    calls = (tmp_path / "calls").read_text()
    assert "건너뜀" in guard().stdout
    assert (tmp_path / "calls").read_text() == calls
