from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import context_builder, unified_healer

STOPPED_RUNNER = (
    b'{"__MONOTONIC_TIMESTAMP":"200","MESSAGE":"STOP_REASSERT"}\n'
    b"LoadState=loaded\nActiveState=inactive\nResult=success\n"
    b"ExecMainCode=1\nExecMainStatus=0\nExecMainStartTimestampMonotonic=100\n"
)


@pytest.fixture
def ssh_probe(monkeypatch):
    run_ssh = AsyncMock(return_value=SimpleNamespace(returncode=0, stdout=STOPPED_RUNNER))
    monkeypatch.setattr(unified_healer, "run_ssh", run_ssh)
    monkeypatch.setattr(
        unified_healer, "_resolve_server", AsyncMock(return_value={"ip": "192.0.2.14"}),
    )
    return run_ssh


async def test_probe_requires_guard_journal_and_current_unit_state(ssh_probe):
    assert await unified_healer._runner_stopped_by_disk_guard("contabo14")
    args = ssh_probe.await_args.args[0]
    assert "root@192.0.2.14" in args
    command = args[-1]
    assert "journalctl --boot" in command
    assert "_SYSTEMD_UNIT=go100-disk-guard.service" in command
    assert "--grep='\\bSTOP_REASSERT\\b'" in command
    assert "systemctl show aads-pipeline-runner.service" in command


@pytest.mark.parametrize("old,new", [
    (STOPPED_RUNNER.splitlines(keepends=True)[0], b""),
    (b'"200"', b'"99"'),
    (b"Monotonic=100", b"Monotonic=0"),
    (b"ActiveState=inactive", b"ActiveState=active"),
    (b"LoadState=loaded", b"LoadState=not-found"),
    (b"Result=success", b"Result=signal"),
    (b"ExecMainCode=1", b"ExecMainCode=2"),
    (b"ExecMainStatus=0", b"ExecMainStatus=1"),
])
async def test_unconfirmed_guard_stop_remains_a_failure(ssh_probe, old, new):
    ssh_probe.return_value.stdout = STOPPED_RUNNER.replace(old, new)
    assert not await unified_healer._runner_stopped_by_disk_guard("contabo14")


async def test_guard_probe_timeout_remains_a_failure(ssh_probe):
    ssh_probe.side_effect = TimeoutError
    assert not await unified_healer._runner_stopped_by_disk_guard("contabo14")


@pytest.mark.parametrize("status,confirmed,stored,count,recover", [
    ("fail", True, "disk_guard_stop", 0, False),
    ("fail", False, "fail", 18, True),
    ("ok", False, "ok", 0, False),
])
async def test_monitor_updates_guard_stop_without_recovery(
    monkeypatch, status, confirmed, stored, count, recover,
):
    runner = {
        "id": 1, "server": "contabo14", "service_name": "aads-pipeline-runner",
        "check_type": "ssh_command", "check_target": "systemctl is-active aads-pipeline-runner",
        "consecutive_failures": 17, "auto_recovery_command": "recover",
    }
    peer = dict(runner, id=2, service_name="nginx", check_target="systemctl is-active nginx")
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[runner, peer]), execute=AsyncMock())
    batch = AsyncMock(return_value={1: status, 2: "fail"})
    guard_probe = AsyncMock(return_value=confirmed)
    recovery = AsyncMock()
    monkeypatch.setattr(unified_healer, "_check_ssh_batch", batch)
    monkeypatch.setattr(unified_healer, "_runner_stopped_by_disk_guard", guard_probe)
    monkeypatch.setattr(unified_healer, "_try_service_recovery", recovery)

    await unified_healer._phase1_service_check(conn)

    assert guard_probe.await_count == int(status == "fail")
    query, service_id, *parameters = conn.execute.await_args_list[0].args
    assert service_id == 1
    assert f"last_status='{stored}'" in query
    assert "last_check=NOW()" in query
    if parameters:
        assert parameters == [count]
    else:
        assert "consecutive_failures=0" in query and count == 0
    recovered_ids = [call.args[1]["id"] for call in recovery.await_args_list]
    assert recovered_ids == ([1, 2] if recover else [2])


@pytest.mark.parametrize("include_failures", [False, True])
async def test_prompt_displays_intentional_stop_separately(include_failures):
    rows = [
        {"server": "contabo14", "service_name": "aads-pipeline-runner",
         "last_status": "disk_guard_stop", "consecutive_failures": 0},
    ]
    if include_failures:
        rows.extend([
            {"server": "contabo14", "service_name": "nginx",
             "last_status": "fail", "consecutive_failures": 3},
            {"server": "contabo14", "service_name": "relay",
             "last_status": "fail", "consecutive_failures": 1000},
        ])
    conn = SimpleNamespace(
        fetch=AsyncMock(side_effect=[[], rows]), fetchrow=AsyncMock(return_value=None),
        fetchval=AsyncMock(return_value="09:17"),
    )

    prompt = await context_builder._build_layer2_dynamic("AADS", db_conn=conn)

    service_blocks, separation, intentional = prompt.partition("## 의도 정지 서비스 (09:17 검사)")
    assert separation
    assert "aads-pipeline-runner" not in service_blocks
    assert "전부 정상" not in prompt
    assert "contabo14:aads-pipeline-runner — 의도 정지(go100-disk-guard STOP_REASSERT, 정상 종료)" in intentional
    assert ("## 지금 죽어 있는 서비스" in service_blocks) == include_failures
    if include_failures:
        assert "contabo14:nginx(3회)" in service_blocks
        assert "장기 실패로 기록된 것 1건" in service_blocks
