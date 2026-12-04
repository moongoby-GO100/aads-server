"""실매매 가드 스위치, 실행 호스트 검증 및 셸 우회 회귀 시험."""
import asyncio
import os
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.services import live_trading_guard as guard

FLAG = "APPROVAL_MIN_LIVETRADING_RELAX"
KST = ZoneInfo("Asia/Seoul")
TRADE_FILE = "/srv/go100/live_trading/params.py"
WORKTREE_FILE = "/tmp/aads-wt-runner-1234abcd/backend/app/live_trading/params.py"
RESTART = "sudo systemctl restart go100-frontend-blue.service"


def remote(command):
    return {"project": "GO100", "command": command}


@pytest.fixture(autouse=True)
def enable_relaxation(monkeypatch):
    monkeypatch.setattr(guard, "_ENABLED", True)
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.delenv("RUNNER_MARKET_HOLIDAY_FILE", raising=False)


@pytest.mark.parametrize("project", ["GO100", "KIS", "AADS"])
@pytest.mark.parametrize("command", [
    "journalctl -u go100-api -n 50 --no-pager",
    "journalctl -u kis-api -n 50 --no-pager",
    "journalctl -u go100-api -g 'systemctl restart go100-api' --no-pager",
    "ps aux | grep go100",
    "ps aux | grep kis-order",
    "docker ps --filter name=go100",
    "docker logs --tail 50 go100-x",
    "docker logs --tail 50 restart",
    "docker compose -f go100.yml logs up",
    "systemctl status go100-api --no-pager",
    "systemctl status restart",
    "systemctl is-active kis-order",
    "systemctl list-units go100-*",
    f"tail -n 50 {TRADE_FILE}",
    f"grep -n 'a > b' {TRADE_FILE}",
    f"cat {TRADE_FILE}",
    f"sed -n '1,15p' {TRADE_FILE}",
    "git log --oneline -10 -- backend/app/live_trading/params.py",
    "git show HEAD:backend/app/live_trading/params.py",
    "git log --oneline -- scripts/deploy.sh",
    "python3 scripts/go100_read_status.py",
    "python3 scripts/kis_account_report.py",
    "curl --fail http://go100-api/health",
    "curl --fail http://kis-api/health",
    "psql -c 'SELECT count(*) FROM positions'",
    "echo $HOME",
    "ls /tmp",
    "df -h",
    RESTART,
])
@pytest.mark.asyncio
async def test_relaxation_does_not_raise_read_or_restart_tier(monkeypatch, project, command):
    inp = {"project": project, "command": command}
    ranks = {guard.TIER_PASS: 0, guard.TIER_NOTIFY: 1, guard.TIER_APPROVE: 2}
    monkeypatch.setattr(guard, "_is_after_hours", lambda now: True)
    probe = AsyncMock()
    monkeypatch.setattr(guard, "_isolated_paths_confirmed", probe)

    monkeypatch.delenv(FLAG)
    legacy_tier, _, _ = guard.classify_tier("run_remote_command", inp)
    monkeypatch.setenv(FLAG, "on")
    relaxed_tier, _, _ = guard.classify_tier("run_remote_command", inp)
    assert ranks[relaxed_tier] <= ranks[legacy_tier]
    assert (await guard.classify_execution_tier("run_remote_command", inp))[0] == relaxed_tier
    probe.assert_not_awaited()


@pytest.mark.parametrize(("rule", "tool", "params"), [
    ("trading_deploy", "deploy_safe", {}),
    ("trading_write", "patch_remote_file", {"file_path": "app/positions.py"}),
    ("trading_write", "run_remote_command", {"command": "psql -c 'UPDATE positions SET qty=0'"}),
    ("maintenance", "run_remote_command", {"command": "bash deploy.sh bluegreen"}),
    ("scratch", "run_remote_command", {"command": f"cat {TRADE_FILE} > /tmp/guard.out"}),
    ("worktree", "run_remote_command", {
        "command": "sed -i 's/old/new/' /tmp/aads-wt-runner-1234abcd/backend/app/health.py",
    }),
    ("shell_write", "run_remote_command", {"command": f"sed -n '1w /tmp/guard.out' {TRADE_FILE}"}),
])
def test_intentional_tightening_is_explicit(monkeypatch, rule, tool, params):
    inp = {"project": "GO100", **params}
    monkeypatch.delenv(FLAG)
    assert guard.classify_tier(tool, inp)[0] == guard.TIER_PASS
    monkeypatch.setenv(FLAG, "on")
    assert guard.classify_tier(tool, inp) == guard._INTENDED_TIGHTENING[rule]


def test_nontrading_maintenance_keeps_legacy_tier(monkeypatch):
    inp = {"project": "AADS", "command": "bash deploy.sh bluegreen"}
    monkeypatch.delenv(FLAG)
    legacy = guard.classify_tier("run_remote_command", inp)
    monkeypatch.setenv(FLAG, "on")
    assert guard.classify_tier("run_remote_command", inp) == legacy


@pytest.mark.parametrize("command", [
    f'''sed -n '1,15p' {TRADE_FILE} > "/tmp/guard.out" 2>&1''',
    f'''grep -n 'a > b' {TRADE_FILE} | head -10 > "/tmp/guard.out"''',
    "git show HEAD:backend/app/live_trading/params.py | awk 'NR>20{exit}' > '/tmp/guard.out'",
])
@pytest.mark.asyncio
async def test_scratch_reads_pass_only_after_execution_host_confirmation(monkeypatch, command):
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(guard, "_isolated_paths_confirmed", probe)
    inp = remote(command)
    monkeypatch.delenv(FLAG)
    assert (await guard.classify_execution_tier("run_remote_command", inp))[0] == guard.TIER_APPROVE
    probe.assert_not_awaited()

    monkeypatch.setenv(FLAG, "on")
    assert (await guard.classify_execution_tier("run_remote_command", inp))[0] == guard.TIER_PASS
    probe.assert_awaited_once_with("GO100", {"/tmp/guard.out"}, "")
    probe.return_value = False
    assert (await guard.classify_execution_tier("run_remote_command", inp))[0] == guard.TIER_APPROVE


@pytest.mark.parametrize("command", [
    f"sed -i 's/old/new/g' {WORKTREE_FILE}",
    "cd /tmp/aads-wt-runner-1234abcd && sed -i 's/old/new/' backend/app/live_trading/params.py",
])
@pytest.mark.asyncio
async def test_worktree_edit_requires_actual_linked_worktree(monkeypatch, command):
    tool, inp = "run_remote_command", remote(command)
    probe = AsyncMock(return_value=False)
    monkeypatch.setattr(guard, "_isolated_paths_confirmed", probe)
    assert (await guard.classify_execution_tier(tool, inp))[0] == guard.TIER_APPROVE
    probe.assert_awaited_once_with("GO100", set(), WORKTREE_FILE)

    probe.return_value = True
    assert (await guard.classify_execution_tier(tool, inp))[0] == guard.TIER_PASS
    monkeypatch.setenv(FLAG, "false")
    probe.reset_mock()
    assert (await guard.classify_execution_tier(tool, inp))[0] == guard.TIER_APPROVE
    probe.assert_not_awaited()


@pytest.mark.parametrize("command", [
    f"sed -e p < /etc/hostname -e '1e echo x > {TRADE_FILE}'",
    f"sed 's/a/b/' file < /etc/hostname -e '1e echo x > {TRADE_FILE}'",
    f"test -v 'a[$(true > {TRADE_FILE})]' > /tmp/guard.out",
    "df; test -v 'a[$(echo x > /srv/go100/live_trading/f)]'",
    "sed -e p < /etc/hostname -e '1e echo x > /srv/go100/f'",
    f"sed -n '1e date' {TRADE_FILE} > /tmp/guard.out",
    f"sed -n '1w /tmp/guard.out' {TRADE_FILE}",
    f"sed -i 's/old/new/e' {WORKTREE_FILE}",
    f"sed -i 's/old/new/' {WORKTREE_FILE} --follow-symlinks",
    f"sed -i 's/old/new/' {WORKTREE_FILE} && git push origin main",
    "sed -i 's/old/new/' /tmp/aads-wt-runner-1234abcd/../live_trading/params.py",
    f'''cat "$(printf '%s' {TRADE_FILE})" > /tmp/guard.out''',
    f"cat {TRADE_FILE} > /tmp/$GUARD_OUT",
    f"cat {TRADE_FILE} | sh > /tmp/guard.out",
    f"cat {TRADE_FILE} > /etc/aads/guard.out",
    f"eval 'cat {TRADE_FILE} > /tmp/guard.out'",
    f"echo 'echo x > {TRADE_FILE}' | cat > /tmp/guard.sh",
    f"git grep --open-files='cat {TRADE_FILE}' x > /tmp/guard.out",
    f"awk '{{print > \"/tmp/guard.out\"}}' {TRADE_FILE}",
    f"cat {TRADE_FILE} > /tmp/aads-wt-runner-1234abcd/.git",
])
@pytest.mark.asyncio
async def test_ambiguous_or_mutating_commands_do_not_get_path_probe(monkeypatch, command):
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(guard, "_isolated_paths_confirmed", probe)
    assert (await guard.classify_execution_tier("run_remote_command", remote(command)))[0] == guard.TIER_APPROVE
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_execution_host_probe_reports_only_confirmed_paths(monkeypatch):
    remote_call = AsyncMock(side_effect=[{"exit_code": 0}, {"exit_code": 1}, TimeoutError()])
    monkeypatch.setitem(sys.modules, "app.api.ceo_chat_tools", SimpleNamespace(
        run_remote_command_structured=remote_call,
    ))
    assert await guard._isolated_paths_confirmed("GO100", frozenset(), WORKTREE_FILE)
    assert not await guard._isolated_paths_confirmed("GO100", frozenset({"/tmp/guard.out"}), "")
    assert not await guard._isolated_paths_confirmed("GO100", frozenset({"/tmp/guard.out"}), "")
    project, command = remote_call.call_args_list[0].args
    assert project == "GO100"
    assert f"realpath -m -- {WORKTREE_FILE}" in command
    assert f"stat -c %h -- {WORKTREE_FILE}" in command
    assert '"$common/worktrees/aads-wt-runner-1234abcd/gitdir"' in command


@pytest.mark.asyncio
async def test_scratch_probe_rejects_symlink_and_hardlink(monkeypatch, tmp_path):
    async def local_probe(project, command):
        proc = await asyncio.create_subprocess_exec("bash", "-c", command)
        return {"exit_code": await proc.wait()}

    monkeypatch.setitem(sys.modules, "app.api.ceo_chat_tools", SimpleNamespace(
        run_remote_command_structured=local_probe,
    ))
    source = tmp_path / "source"
    source.touch()
    dest = tmp_path / "dest"
    targets = frozenset({str(dest)})
    assert await guard._isolated_paths_confirmed("GO100", targets, "")
    dest.symlink_to(source)
    assert not await guard._isolated_paths_confirmed("GO100", targets, "")
    dest.unlink()
    os.link(source, dest)
    assert not await guard._isolated_paths_confirmed("GO100", targets, "")


@pytest.mark.parametrize("now,tier", [
    (datetime(2026, 12, 4, 8, 29, 59, tzinfo=KST), guard.TIER_NOTIFY),
    (datetime(2026, 12, 4, 8, 30, tzinfo=KST), guard.TIER_APPROVE),
    (datetime(2026, 12, 4, 15, 29, 59, tzinfo=KST), guard.TIER_APPROVE),
    (datetime(2026, 12, 4, 6, 30, tzinfo=UTC), guard.TIER_NOTIFY),
    (datetime(2026, 12, 5, 11, tzinfo=KST), guard.TIER_NOTIFY),
    (datetime(2026, 12, 6, 13, tzinfo=KST), guard.TIER_NOTIFY),
    (datetime(2026, 12, 4, 18), guard.TIER_APPROVE),
])
def test_only_outside_trading_window_notifies(now, tier):
    verdict = guard.classify_tier("run_remote_command", remote(RESTART), now=now)
    assert verdict[0] == tier
    assert guard.classify("run_remote_command", remote(RESTART), now=now)[0] == (tier == guard.TIER_APPROVE)


def test_confirmed_holiday_uses_runner_calendar(monkeypatch, tmp_path):
    holidays = tmp_path / "holidays.txt"
    holidays.write_text("20261225 # KRX closed\n2026-01-01\n", encoding="utf-8")
    monkeypatch.setenv("RUNNER_MARKET_HOLIDAY_FILE", str(holidays))
    now = datetime(2026, 12, 25, 13, tzinfo=KST)
    assert guard.classify_tier("run_remote_command", remote(RESTART), now=now)[0] == guard.TIER_NOTIFY
    holidays.unlink()
    assert guard.classify_tier("run_remote_command", remote(RESTART), now=now)[0] == guard.TIER_APPROVE


@pytest.mark.parametrize("command", [
    "systemctl restart go100-kiwoom-scalping.service",
    "systemctl restart go100-card119.service",
    "systemctl restart go100-frontend-blue.service go100-order.service",
    "systemctl restart go100-unknown.service",
    "systemctl --no-block restart go100-frontend-blue.service",
    "systemctl restart go100-frontend-blue.service && systemctl restart go100-order.service",
    "systemctl restart go100-frontend-blue.service; echo done",
    "service go100-frontend-blue restart",
    "docker compose -f go100.yml up -d",
    "bash deploy-go100.sh bluegreen",
    "bash deploy.sh bluegreen",
    "psql -c 'UPDATE positions SET qty=0'",
])
def test_even_after_close_order_unknown_and_deploy_commands_require_approval(command):
    now = datetime(2026, 12, 4, 23, tzinfo=KST)
    assert guard.classify_tier("run_remote_command", remote(command), now=now)[0] == guard.TIER_APPROVE


def test_switch_unset_keeps_legacy_restart_and_read(monkeypatch):
    monkeypatch.delenv(FLAG)
    now = datetime(2026, 12, 4, 23, tzinfo=KST)
    for command in (RESTART, f"cat {TRADE_FILE} > /tmp/guard.out", "ls /tmp"):
        inp = remote(command)
        assert guard.classify_tier("run_remote_command", inp, now=now) == guard._classify_legacy(
            "run_remote_command", inp,
        )


@pytest.mark.asyncio
async def test_check_uses_existing_notification_route(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(guard, "notify_only", notify)
    monkeypatch.setattr(guard, "_is_after_hours", lambda now: True)
    assert await guard.check("run_remote_command", remote(RESTART)) is None
    notify.assert_awaited_once()
    assert notify.call_args.kwargs["risk_level"] == "medium"
