"""실거래 가드 — 승인 게이트 경로를 읽기만 하는 명령의 오탐 제거(2026-12-02 실측 2건)."""
import pytest

from app.services import live_trading_guard as guard

# 2026-12-02 14:5x KST 에 승인 카드 df685672·9c1b2014 를 만든 실제 명령(읽기 전용)
OBSERVED = [
    "cd /root/aads/aads-server && git show origin/main:app/services/next_step_proposals.py > /tmp/ceo-nsp.py"
    " && grep -n -e 'def _requires_explicit_card' -e '_EXPLICIT' -e 'risk =' -e \"risk ==\" -e 'def _risk'"
    " -e 'auto_approve_' /tmp/ceo-nsp.py | head -20; awk '/def _requires_explicit_card/,/^def |^async def /'"
    " /tmp/ceo-nsp.py | head -30; rm -f /tmp/ceo-nsp.py",
    "cd /root/aads/aads-server && git show origin/main:app/services/next_step_proposals.py"
    " | awk '/def _requires_explicit_card/{p=1} p{print NR\": \"$0; n++} n>28{exit}'",
]

STILL_APPROVE = [
    "sed -i 's/a/b/' app/services/next_step_proposals.py",
    "cat /tmp/x > app/services/next_step_proposals.py",
    "git show origin/main:app/services/next_step_proposals.py > app/services/next_step_proposals.py",
    "git show origin/main:app/services/next_step_proposals.py | tee app/services/next_step_proposals.py",
    "cp /tmp/x app/services/next_step_proposals.py",
    "mv /tmp/x app/services/next_step_proposals.py",
    "rm -f app/services/next_step_proposals.py",
    "rm -f /tmp/app/services/next_step_proposals.py",
    "rm -rf /tmp/../root/aads/aads-server/app/services/next_step_proposals.py",
    "cat app/services/next_step_proposals.py; rm -f /tmp/$X",
    "git show origin/main:app/services/next_step_proposals.py > /tmp/../app/services/next_step_proposals.py",
    "awk '{print > \"app/services/next_step_proposals.py\"}' /tmp/x",
    "sh -c 'cat /tmp/x > app/services/next_step_proposals.py'",
    "awk 'BEGIN {c=\"cat /tmp/x > app/services/next_step_proposals.py\"; print \"x\" | c}'",
    "awk '{print > c}' c=app/services/next_step_proposals.py /tmp/x",
]

# 7c264d99(2026-12-07)가 읽기 전용 판정을 실매매 경로에도 적용했다. 두 명령은 실매매 파일을 읽기만 한다.
TRADING_READ_ONLY = [
    "git show origin/main:backend/app/services/go100/live_trading.py | awk 'n>28{exit}'",
    "cat backend/app/services/go100/live_trading.py; rm -f /tmp/x",
]

# 실매매 경로를 바꾸거나 대상을 확정할 수 없는 명령은 계속 카드가 필요하다.
TRADING_UNCHANGED = [
    "sed -i 's/a/b/' backend/app/services/go100/live_trading.py",
    "cat /tmp/x > backend/app/services/go100/live_trading.py",
    "rm -f backend/app/services/go100/live_trading.py",
    "cat backend/app/services/go100/live_trading.py; rm -f /tmp/$X",
    "cat backend/app/services/go100/live_trading.py; rm -f /root/x",
    "awk '{print > \"backend/app/services/go100/live_trading.py\"}' /tmp/x",
]

PLAIN_READS = [
    "grep -n TIER_ app/services/next_step_proposals.py",
    "git log -3 --oneline -- app/services/next_step_proposals.py",
]

AWK_SAFE = [
    "/def _requires_explicit_card/,/^def |^async def /",
    "/def _requires_explicit_card/{p=1} p{print NR\": \"$0; n++} n>28{exit}",
    "{print $1}",
    "NR>5{print}",
    "$1 ~ /a|b/ {print \"x>y\"}",
]

AWK_UNSAFE = [
    "BEGIN {c=\"cat /tmp/x > app/services/next_step_proposals.py\"; print \"x\" | c}",
    "{print | \"sh\"}",
    "BEGIN {while ((c | getline line) > 0) print line}",
    "BEGIN {system(\"id\")}",
    "{print > c}",
    "{printf(\"%s\", $0) >> \"/tmp/x\"}",
    "@include \"/tmp/x.awk\"",
    "BEGIN {print \"unterminated}",
    "BEGIN {c=\"sh\"} {print |& c}",
]


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.setattr(guard, '_ENABLED', True)


def _tier(cmd, project='AADS'):
    return guard.classify_tier('run_remote_command', {'project': project, 'command': cmd})[0]


@pytest.mark.parametrize('cmd', OBSERVED, ids=['df685672', '9c1b2014'])
def test_observed_read_only_commands_pass(cmd):
    assert _tier(cmd) == guard.TIER_PASS


@pytest.mark.parametrize('cmd', STILL_APPROVE)
def test_writes_to_approval_path_still_need_card(cmd):
    assert _tier(cmd) == guard.TIER_APPROVE


@pytest.mark.parametrize('cmd', TRADING_READ_ONLY)
def test_live_trading_read_only_commands_pass(cmd):
    assert _tier(cmd, 'GO100') == guard.TIER_PASS


@pytest.mark.parametrize('cmd', TRADING_UNCHANGED)
def test_live_trading_paths_unchanged(cmd):
    assert _tier(cmd, 'GO100') == guard.TIER_APPROVE


@pytest.mark.parametrize('cmd', PLAIN_READS)
def test_plain_reads_pass(cmd):
    assert _tier(cmd) == guard.TIER_PASS


def test_patch_to_approval_path_unchanged():
    tier, risk, _ = guard.classify_tier('patch_remote_file', {
        'file_path': 'app/services/next_step_proposals.py', 'old_string': 'a', 'new_string': 'b'})
    assert (tier, risk) == (guard.TIER_APPROVE, 'critical')


@pytest.mark.parametrize('prog', AWK_SAFE)
def test_awk_program_safe(prog):
    assert guard._awk_program_is_safe(prog) is True


@pytest.mark.parametrize('prog', AWK_UNSAFE)
def test_awk_program_unsafe(prog):
    assert guard._awk_program_is_safe(prog) is False
