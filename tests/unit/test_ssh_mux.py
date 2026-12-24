import asyncio
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import ssh_options
from app.services import health_checker, unified_healer


SSH_ARGS = ["-p", "2222", "root@example.test", "printf ok"]
DIRECT_OPTIONS = ["-o", "ControlMaster=no", "-o", "ControlPath=none"]
MUX_ERRORS = [
    b"mux_client_request_session: session request failed: Session open refused by peer",
    b"ControlSocket /tmp/aads-ssh-cm-dead already exists, disabling multiplexing",
    b"debug1: Control socket connect(/tmp/aads-ssh-cm-dead): Connection refused",
]


def fake_ssh(monkeypatch, *responses):
    calls = []
    pending = iter(responses)

    async def create(*argv, **kwargs):
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        calls.append(list(argv))
        code, stdout, stderr = next(pending)
        return SimpleNamespace(communicate=AsyncMock(return_value=(stdout, stderr)), returncode=code)

    monkeypatch.setattr(ssh_options.asyncio, "create_subprocess_exec", create)
    return calls


async def test_mux_options_default_and_disabled(monkeypatch):
    monkeypatch.delenv("AADS_SSH_MUX", raising=False)
    assert ssh_options.ssh_mux_opts() == [
        "-o", "ControlMaster=auto",
        "-o", "ControlPath=/tmp/aads-ssh-cm-%C",
        "-o", "ControlPersist=120",
    ]

    monkeypatch.setenv("AADS_SSH_MUX", "0")
    assert ssh_options.ssh_mux_opts() == []
    calls = fake_ssh(monkeypatch, (255, b"", MUX_ERRORS[0]))

    assert (await ssh_options.run_ssh(SSH_ARGS, timeout=1)).returncode == 255
    assert calls == [["ssh", "-n", *SSH_ARGS]]


@pytest.mark.parametrize("stderr", MUX_ERRORS)
async def test_mux_failure_retries_only_once(monkeypatch, stderr):
    monkeypatch.delenv("AADS_SSH_MUX", raising=False)
    calls = fake_ssh(monkeypatch, (255, b"first", stderr), (255, b"second", MUX_ERRORS[0]))

    result = await ssh_options.run_ssh(SSH_ARGS, timeout=1)

    assert calls == [
        ["ssh", "-n", *ssh_options.ssh_mux_opts(), *SSH_ARGS],
        ["ssh", "-n", *DIRECT_OPTIONS, *SSH_ARGS],
    ]
    assert (result.returncode, result.stdout, result.stderr) == (255, b"second", MUX_ERRORS[0])


@pytest.mark.parametrize(("code", "stderr"), [
    (255, b"Permission denied (publickey)."),
    (255, b"remote command mentioned ControlSocket in its output"),
    (1, MUX_ERRORS[0]),
    (3, b"inactive"),
    (0, MUX_ERRORS[1]),
])
async def test_other_exit_results_are_unchanged(monkeypatch, code, stderr):
    monkeypatch.delenv("AADS_SSH_MUX", raising=False)
    calls = fake_ssh(monkeypatch, (code, b"original", stderr))

    result = await ssh_options.run_ssh(SSH_ARGS, timeout=1)

    assert calls == [["ssh", "-n", *ssh_options.ssh_mux_opts(), *SSH_ARGS]]
    assert (result.returncode, result.stdout, result.stderr) == (code, b"original", stderr)


async def test_run_ssh_cleans_up_on_timeout(monkeypatch):
    proc = SimpleNamespace(returncode=None)

    async def communicate():
        if proc.returncode is None:
            await asyncio.Future()
        return b"", b""

    def stop():
        proc.returncode = -9

    proc.communicate = communicate
    proc.kill = stop
    launch = AsyncMock(return_value=proc)
    monkeypatch.setattr(ssh_options.asyncio, "create_subprocess_exec", launch)

    with pytest.raises(TimeoutError):
        await ssh_options.run_ssh(SSH_ARGS, timeout=0)

    assert proc.returncode == -9
    launch.assert_awaited_once()


@pytest.mark.parametrize("project", ["AADS", "GO100"])
async def test_run_remote_command_uses_shared_runner(monkeypatch, project):
    from app.api import ceo_chat_tools

    runner = AsyncMock(return_value=subprocess.CompletedProcess([], 3, b"inactive\n", b"probe warning"))
    monkeypatch.setattr(ceo_chat_tools, "run_ssh", runner)

    result = await ceo_chat_tools.run_remote_command_structured(project, "false")

    runner.assert_awaited_once()
    args = runner.await_args.args[0]
    assert runner.await_args.kwargs == {"timeout": ceo_chat_tools._SSH_CMD_TIMEOUT}
    assert args[:4] == ["-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no"]
    if project == "AADS":
        assert args[4] == "root@host.docker.internal"
        assert args[-1].endswith(" && false")
    else:
        assert args[4] == "-p"
        assert args[-1].endswith(" && timeout -k 10 900 bash -c false")
    assert result == {
        "exit_code": 3,
        "stdout": "inactive\n",
        "stderr": "probe warning",
        "text": f"[{project} 명령 실행 — exit=3]\n$ false\ninactive\n[STDERR] probe warning",
    }


@pytest.mark.parametrize(("tool", "args", "output"), [
    ("tool_list_remote_dir", ("GO100",), b"test.txt\n"),
    ("tool_read_remote_file", ("GO100", "test.txt"), b"1\n---SEPARATOR---\ncontent\n"),
    ("_read_raw_file", ("GO100", "test.txt"), b"content\n"),
    ("_read_raw_file", ("AADS", "test.txt"), b"content\n"),
])
async def test_remote_file_reads_do_not_inherit_stdin(monkeypatch, tool, args, output):
    from app.api import ceo_chat_tools

    communicate = AsyncMock(return_value=(output, b""))
    launch = AsyncMock(return_value=SimpleNamespace(returncode=0, communicate=communicate))
    monkeypatch.setattr(ceo_chat_tools.asyncio, "create_subprocess_exec", launch)

    assert not (await getattr(ceo_chat_tools, tool)(*args)).startswith("[ERROR]")

    launch.assert_awaited_once()
    assert launch.await_args.args[:2] == ("ssh", "-n")
    assert launch.await_args.kwargs["stdin"] == asyncio.subprocess.DEVNULL
    communicate.assert_awaited_once_with()


async def test_remote_file_backup_is_noninteractive_but_upload_pipes_content(monkeypatch):
    from app.api import ceo_chat_tools

    backup = AsyncMock(return_value=(b"", b""))
    upload = AsyncMock(return_value=(b"", b""))
    launch = AsyncMock(side_effect=[
        SimpleNamespace(returncode=0, communicate=backup),
        SimpleNamespace(returncode=0, communicate=upload),
    ])
    monkeypatch.setattr(ceo_chat_tools.asyncio, "create_subprocess_exec", launch)

    result = await ceo_chat_tools._write_remote_file_impl("GO100", "test.txt", "파일\n")

    assert "파일 쓰기 완료" in result
    backup_call, upload_call = launch.await_args_list
    assert backup_call.args[:2] == ("ssh", "-n")
    assert backup_call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert upload_call.args[0] == "ssh" and "-n" not in upload_call.args
    assert upload_call.kwargs["stdin"] == asyncio.subprocess.PIPE
    backup.assert_awaited_once_with()
    upload.assert_awaited_once_with(input="파일\n".encode())


async def test_health_checker_only_adds_mux_options(monkeypatch):
    monkeypatch.delenv("AADS_SSH_MUX", raising=False)
    local = AsyncMock(return_value="inactive")
    monkeypatch.setattr(health_checker, "_run_local_cmd", local)
    original = "ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no root@example.test 'echo ok'"

    assert await health_checker._run_ssh_cmd("example.test", "echo ok", timeout=8) == "inactive"
    local.assert_awaited_once_with(
        f"{shlex.join(['ssh', *ssh_options.ssh_mux_opts()])}{original[3:]}", timeout=8,
    )

    monkeypatch.setenv("AADS_SSH_MUX", "0")
    local.reset_mock()
    await health_checker._run_ssh_cmd("example.test", "echo ok", timeout=8)
    local.assert_awaited_once_with(original, timeout=8)


@pytest.mark.parametrize("batch_failure", [None, "transport", "truncated"])
async def test_healer_batches_and_matches_individual_probes(monkeypatch, batch_failure):
    rows = [
        {
            "id": index, "server": server, "service_name": f"svc-{index}",
            "check_type": "ssh_command", "check_target": command, "timeout": 5,
            "auto_recovery_command": "recover", "consecutive_failures": 4, "enabled": True,
        }
        for index, (server, command) in enumerate([
            ("contabo14", "printf '%s' 'active'; exit 0"),
            ("211", "printf '%s' 'inactive' >&2; exit 3"),
            ("contabo14", "exit 124"),
        ], start=1)
    ]
    monkeypatch.delenv("AADS_SSH_MUX", raising=False)
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(unified_healer, "_resolve_server", AsyncMock(return_value={
        "ip": "example.test", "user": "root",
    }))

    calls = []

    async def individual_ssh(command, **kwargs):
        args = shlex.split(command)
        assert args[1:7] == ssh_options.ssh_mux_opts()
        assert args[-2] == "root@example.test"
        calls.append(args[-1])
        result = subprocess.run(["sh", "-c", args[-1]], capture_output=True, timeout=5)
        return SimpleNamespace(
            returncode=result.returncode, communicate=AsyncMock(return_value=(result.stdout, result.stderr)),
        )

    async def batch_ssh(args, *, timeout, multiplex):
        script = args[-1]
        calls.append("batch")
        assert args[-2] == "root@example.test" and multiplex
        assert script.count("timeout -k 1 120 ") == 3
        assert timeout >= 3 * 120
        if batch_failure == "transport":
            return subprocess.CompletedProcess(args, 255, b"", b"Connection refused")
        if batch_failure == "truncated":
            return subprocess.CompletedProcess(args, 0, b"AADS_HEALTH_STATUS 0 0\n", b"")
        return subprocess.run(["sh", "-c", script], capture_output=True, timeout=5)

    recovery = AsyncMock()
    monkeypatch.setattr(unified_healer.asyncio, "create_subprocess_shell", individual_ssh)
    monkeypatch.setattr(unified_healer, "run_ssh", batch_ssh)
    monkeypatch.setattr(unified_healer, "_try_service_recovery", recovery)
    conn = SimpleNamespace(fetch=AsyncMock(return_value=rows), execute=AsyncMock())

    individual_statuses = [await unified_healer._check_service(row) for row in rows]
    individual_calls = calls.copy()
    calls.clear()
    await unified_healer._phase1_service_check(conn)

    assert calls == (["batch", *individual_calls] if batch_failure else ["batch"])
    assert individual_statuses == ["ok", "fail", "fail"]
    updates = [
        ("ok" if "last_status='ok'" in call.args[0] else "fail", call.args[1:])
        for call in conn.execute.await_args_list
    ]
    assert updates == list(zip(individual_statuses, [(1,), (2, 5), (3, 5)]))
    assert [call.args[2:] for call in recovery.await_args_list] == [
        ("211:svc-2", 5), ("contabo14:svc-3", 5),
    ]
