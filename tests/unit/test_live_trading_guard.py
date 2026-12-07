"""실매매 승인 게이트 회귀 테스트.

2026-09-14 CEO 지시 — "실매매조건은 나의 승인후 진행해야지".

**이 테스트가 존재하는 이유는 프롬프트를 못 믿기 때문이다.** 역할 지침에
"승인 후" 라고 적어 뒀지만 같은 날 하루에 에이전트가 자기 규칙을 세 번
어겼고, 그중 하나는 오류 사전에 등록해 둔 항목을 **다섯 번** 밟은 것이다.

AGENTS.md: "에이전트는 자기가 쓴 규칙도 어긴다. 두 번 이상 어긴 규칙은
코드 차단으로 옮긴다."

지켜야 할 것 넷.
1. 실매매 경로를 **쓰는** 도구는 막힌다.
2. **읽는** 도구는 안 막힌다 — 담당들이 일을 못 하면 하네스가 무의미하고,
   정상 작업을 막으면 우회할 길을 찾는다.
3. 게이트가 고장 나면 **막는 쪽**으로 실패한다.
4. 승인은 **사람만** 할 수 있다. 에이전트 도구로 노출되면 게이트가 없는 것과 같다.
"""
import asyncio
import inspect

import pytest

from app.services import live_trading_guard
from app.services.live_trading_guard import classify


BLOCK = [
    ("patch_remote_file", {"file_path": "backend/app/services/go100/live_trading/live_engine.py"}),
    ("patch_remote_file", {"file_path": "backend/app/services/go100/live_trading/scalping_entry_engine.py"}),
    ("patch_remote_file", {"file_path": "backend/app/services/go100/strategy/card_service.py"}),
    ("write_remote_file", {"file_path": "backend/app/services/execution/order_executor.py"}),
    ("patch_remote_file", {"file_path": "backend/app/routers/go100/card_trades_router.py"}),
    ("db_safe_write", {"query": "UPDATE live_promotion_conditions SET threshold=0.05"}),
    ("run_remote_command", {"command": "sed -i 's/0.03/0.05/' backend/app/services/go100/live_trading/live_engine.py"}),
    ("run_remote_command", {"command": "echo 0.05 > backend/app/services/go100/live_trading/threshold.conf"}),
    ("run_remote_command", {"command": "systemctl restart go100-kiwoom-scalping"}),
]

PASS = [
    # 읽기 — 아무리 민감한 경로여도 막지 않는다
    ("read_remote_file", {"file_path": "backend/app/services/go100/live_trading/live_engine.py"}),
    ("run_remote_command", {"command": "cat backend/app/services/go100/live_trading/live_engine.py"}),
    ("run_remote_command", {"command": "grep -n threshold backend/app/services/go100/live_trading/live_engine.py"}),
    ("run_remote_command", {"command": "tail -100 /var/log/go100/scalping.log"}),
    ("query_project_database", {"query": "SELECT * FROM card_trades WHERE card_id=310"}),
    # 실매매 경로가 아닌 곳은 쓰기여도 통과
    ("patch_remote_file", {"file_path": "backend/app/services/go100/analysis/backtest.py"}),
    ("write_remote_file", {"file_path": "docs/go100/card310-report.md"}),
]


@pytest.mark.parametrize("tool,inp", BLOCK)
def test_write_to_live_trading_is_blocked(tool, inp):
    blocked, reason = classify(tool, inp)
    assert blocked, f"막혔어야 한다: {tool} {inp}"
    assert reason


@pytest.mark.parametrize("tool,inp", PASS)
def test_reads_and_non_trading_paths_pass(tool, inp):
    blocked, _ = classify(tool, inp)
    assert not blocked, f"통과했어야 한다 — 정상 작업을 막으면 우회한다: {tool} {inp}"


@pytest.mark.parametrize("command,expected", [
    ("awk 'NR>=4082 && NR<=4220 && /foo/ {print NR\": \"$0}' /opt/go100/backend-releases/x/backend/app/services/go100/live_trading/live_engine.py", ""),
    ("git show c3649931a:backend/app/services/go100/live_trading/live_engine.py | awk 'NR>=10 && NR<=20'", ""),
    ('grep -n "a|sed -i|b" backend/app/services/go100/live_trading/live_engine.py', ""),
    ('''awk '{print > "/root/x"}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk 'BEGIN{system("rm x")}' backend/app/services/go100/live_trading/x.py''', "approve"),
    ("sed -i s/a/b/ backend/app/services/go100/live_trading/live_engine.py", "approve"),
    ("cat backend/app/services/go100/live_trading/x.py > /root/y", "approve"),
    ("systemctl restart go100-kiwoom-scalping", "approve"),
    ("echo x > backend/app/services/execution/order_executor.py", "approve"),
])
def test_live_trading_command_execution_tier(command, expected):
    tier, _, _ = asyncio.run(live_trading_guard.classify_execution_tier(
        "run_remote_command", {"command": command},
    ))
    assert tier == expected


@pytest.mark.parametrize("command,expected", [
    ('''awk '(NR>=3838&&NR<=3872)||(NR>=6015&&NR<=6036){print NR": "$0}' backend/app/services/go100/live_trading/live_engine.py''', ""),
    ('''awk '(NR>=3838&&NR<=3872)||(NR>=6015&&NR<=6036){print NR": "$0}' backend/app/services/go100/live_trading/live_engine.py | wc -l''', ""),
    ('''grep latency /var/log/go100/live_trading/kiwoom.log | awk '{g=$1; if(g>mx)mx=g; if(g>420)o++} END{printf "%s %s\\n", mx, o}' ''', ""),
    ("awk 'NR>=10&&NR<=20' backend/app/services/go100/live_trading/live_engine.py", ""),
    ("awk '$3>100{print $1}' backend/app/services/go100/live_trading/live_engine.py", ""),
    ('''awk '{print > "/tmp/x"}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk '{print >> "f"}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk '{print | "sh"}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''gawk -i inplace '{print}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk -i inplace '{print}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''gawk -iinplace '{print}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk -f /tmp/x.awk backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk '{print |& "sh"}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk -v cmd=sh '{print | cmd}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk 'BEGIN{system("rm x")}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk 'BEGIN{"date"|getline d}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk '{print (a>b)}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ('''awk '{getline x < "file"}' backend/app/services/go100/live_trading/live_engine.py''', "approve"),
    ("sed -i s/a/b/ backend/app/services/go100/live_trading/live_engine.py", "approve"),
    ("echo x > backend/app/services/go100/live_trading/live_engine.py", "approve"),
])
@pytest.mark.parametrize("relaxed", [False, True])
def test_awk_comparisons_and_output_redirects(command, expected, relaxed, monkeypatch):
    monkeypatch.setattr(live_trading_guard, "approval_relax_enabled", lambda: relaxed)
    tier, _, _ = asyncio.run(live_trading_guard.classify_execution_tier(
        "run_remote_command", {"command": command, "project": "GO100"},
    ))
    assert tier == expected


@pytest.mark.parametrize("command", [
    r'''bash -c 'awk "{print}" f > backend/app/services/go100/live_trading/live_engine.py' ''',
    r'''sh -c "echo x > backend/app/services/go100/live_trading/live_engine.py"''',
    r'''ssh mesh-92 'echo x > backend/app/services/go100/live_trading/live_engine.py' ''',
    r'''eval "echo x > backend/app/services/go100/live_trading/live_engine.py"''',
    "awk --file /tmp/x.awk backend/app/services/go100/live_trading/live_engine.py",
    "awk -E /tmp/x.awk backend/app/services/go100/live_trading/live_engine.py",
])
@pytest.mark.parametrize("relaxed", [False, True])
def test_shell_code_and_awk_script_redirects_stay_blocked(command, relaxed, monkeypatch):
    monkeypatch.setattr(live_trading_guard, "approval_relax_enabled", lambda: relaxed)
    tier, risk, _ = asyncio.run(live_trading_guard.classify_execution_tier(
        "run_remote_command", {"command": command, "project": "GO100"},
    ))
    assert tier == "approve"
    assert risk in {"high", "critical"}


@pytest.mark.parametrize("project,command", [
    ("GO100", r'''cd /opt/go100/backend-releases/c3649931a/backend/app/services/go100/live_trading && awk 'NR>=4082 && NR<=4220 && /executor\.place_buy_order|account_integrity_order_gate\(|memquote\.enabled|^    (async )?def /{print NR": "$0}' live_engine.py | cut -c1-140'''),
    ("GO100", r'''cd /root/kis-autotrade-v4 && git show c3649931a:backend/app/services/go100/live_trading/live_engine.py | awk 'NR>=4082 && NR<=4320 && /async def |place_buy_order|account_integrity_order_gate\(|memquote\.enabled|return |_submit_at|_ack_at|datetime\.now/ {print NR": "$0}' '''.rstrip()),
    ("GO100", r'''cd /root/kis-autotrade-v4 && git show c3649931a:backend/app/services/go100/live_trading/live_engine.py | awk 'NR>=9880 && NR<=9960 && /_order_submit_at|handoff_stage|result *=|datetime\.now|_ack|broker_accepted|BROKER_ACCEPTED|order_no|time\./ {print NR": "$0}' '''.rstrip()),
    ("GO100", r'''cd /opt/go100/backend-releases/c3649931a/backend/app/services/go100/live_trading && awk 'NR>=18100 && NR<=18320 && /def |bars_1m *=|bars_1m:|_c310_bars|read_lane|bars2/ {print NR": "$0}' live_engine.py | cut -c1-200 | head -20'''),
    ("AADS", r'''cd /root/aads/aads-server && grep -nE "re\.compile|_WRITE|_MUTAT|redirect|>>|'>'|\">\"|awk|sed -i|def _is_|def classify|READ_ONLY|read_only" app/services/live_trading_guard.py | head -60'''),
], ids=["13a911e7", "40ed0f37", "b3b4b597", "db962972", "ae7806db"])
@pytest.mark.parametrize("relaxed", [False, True])
def test_project_real_read_commands_pass(project, command, relaxed, monkeypatch):
    from app.services import runner_repeat_guard

    monkeypatch.setattr(live_trading_guard, "approval_relax_enabled", lambda: relaxed)
    monkeypatch.setattr(runner_repeat_guard, "schedule_automatic_tier", lambda *args: None)
    tool_input = {"command": command, "project": project}
    assert asyncio.run(live_trading_guard.classify_execution_tier("run_remote_command", tool_input)) == ("", "", "")
    assert asyncio.run(live_trading_guard.check("run_remote_command", tool_input)) is None


@pytest.mark.parametrize("command", [
    '''awk '{print > "/root/x"}' backend/app/services/go100/live_trading/live_engine.py''',
    '''awk 'BEGIN{system("rm x")}' backend/app/services/go100/live_trading/x.py''',
    "sed -i s/a/b/ backend/app/services/go100/live_trading/live_engine.py",
    "cat backend/app/services/go100/live_trading/x.py > /root/y",
    "systemctl restart go100-kiwoom-scalping",
    "echo x > backend/app/services/execution/order_executor.py",
])
@pytest.mark.parametrize("relaxed", [False, True])
def test_project_mutations_require_approval(command, relaxed, monkeypatch):
    monkeypatch.setattr(live_trading_guard, "approval_relax_enabled", lambda: relaxed)
    tier, risk, _ = asyncio.run(live_trading_guard.classify_execution_tier(
        "run_remote_command", {"command": command, "project": "GO100"},
    ))
    assert tier == "approve"
    assert risk in {"high", "critical"}
    if "systemctl" in command or "order_executor" in command:
        assert risk == "critical"


@pytest.mark.parametrize("program,expected", [
    ('''BEGIN{system("rm x")}''', "approve"),
    ("{print NR}", ""),
])
@pytest.mark.parametrize("relaxed", [False, True])
def test_approval_path_awk(program, expected, relaxed, monkeypatch):
    monkeypatch.setattr(live_trading_guard, "approval_relax_enabled", lambda: relaxed)
    command = f"awk '{program}' app/services/next_step_proposals.py"
    tier, _, _ = asyncio.run(live_trading_guard.classify_execution_tier(
        "run_remote_command", {"command": command, "project": "AADS"},
    ))
    assert tier == expected


def test_gate_fails_closed():
    """게이트가 고장 나도 실매매 변경은 막혀야 한다.

    돈이 걸린 경로에서 "검사를 못 했으니 통과" 는 안 된다.
    """
    from app.services import tool_executor

    src = inspect.getsource(tool_executor.ToolExecutor.execute)
    assert "live_trading_guard" in src, "게이트가 도구 실행 경로에 연결돼 있지 않다"
    assert "failclosed" in src or "fail-closed" in src or "_should_block" in src, (
        "게이트 예외 시 통과시키고 있다"
    )
    # 예외 처리 블록 안에서 다시 classify 로 판정하는지
    idx = src.find("except Exception as _lt_err")
    assert idx > 0
    assert "classify" in src[idx: idx + 900]


def test_approval_is_not_an_agent_tool():
    """에이전트가 자기 요청을 스스로 승인할 수 없어야 한다."""
    from app.services import tool_executor

    src = inspect.getsource(tool_executor)
    for name in ("approvals_decide", "approve_request", "decide_approval"):
        assert f'"{name}"' not in src, f"승인이 도구로 노출돼 있다: {name}"


def test_gate_can_be_switched_off_without_deploy():
    """게이트가 정상 작업을 막을 때 배포 없이 풀 수 있어야 한다."""
    from app.services import live_trading_guard

    src = inspect.getsource(live_trading_guard)
    assert "LIVE_TRADING_GATE_ENABLED" in src


def test_승인_게이트_경로_patch는_목표_자동승인보다_카드를_우선한다(monkeypatch):
    import asyncio
    import json

    tool_input = {"file_path": "app/services/live_trading_guard.py", "project": "AADS", "session_id": "session-1"}
    assert classify("patch_remote_file", tool_input)[0]

    async def no_explicit_approval(*args, **kwargs):
        return False

    async def goal_policy_allows(*args, **kwargs):
        return "goal-high-critical"

    async def request_approval(*args, **kwargs):
        return "approval-1"

    monkeypatch.setattr(live_trading_guard, "is_approved", no_explicit_approval)
    monkeypatch.setattr(live_trading_guard, "goal_policy_allows", goal_policy_allows)
    monkeypatch.setattr(live_trading_guard, "request_approval", request_approval)
    result = asyncio.run(live_trading_guard.check("patch_remote_file", tool_input))
    assert json.loads(result)["error"] == "live_trading_approval_required"


def test_일반_경로는_목표_자동승인_기존_동작을_유지한다(monkeypatch):
    import asyncio

    async def no_explicit_approval(*args, **kwargs):
        return False

    async def goal_policy_allows(*args, **kwargs):
        return "goal-high"

    monkeypatch.setattr(live_trading_guard, "is_approved", no_explicit_approval)
    monkeypatch.setattr(live_trading_guard, "goal_policy_allows", goal_policy_allows)
    result = asyncio.run(live_trading_guard.check(
        "patch_remote_file", {"file_path": "app/services/reporting.py", "session_id": "s"}
    ))
    assert result is None


def test_pending_uses_pending_not_null():
    """`decision` 은 NOT NULL 이고 기본값이 'pending' 이다.

    2026-09-14 첫 구현에서 `WHERE decision IS NULL` 로 찾아 **대기 목록이
    항상 비어 있었다.** 차단은 되는데 승인할 대상이 안 보이니 담당은
    막히기만 하고 풀릴 길이 없었다 — 게이트가 막다른 길이 된다.
    """
    import inspect

    from app.services import live_trading_guard
    from app.api import project_docs

    for mod in (live_trading_guard, project_docs):
        src = inspect.getsource(mod)
        assert "decision IS NULL" not in src, f"{mod.__name__} 이 NULL 로 대기를 찾고 있다"

    src = inspect.getsource(live_trading_guard.request_approval)
    # 2026-09-15: 알림 등급이 생기면서 대기 판정이 `decision = ANY($2)` 로
    # 바뀌었다. 지키려는 것은 문자열이 아니라 **NULL 로 찾지 않는다** 는 것과
    # 대기 상태를 명시적으로 나열한다는 것이다.
    assert "decision = ANY($2::text[])" in src
    assert '"pending"' in src


def test_request_outlives_default_expiry():
    """기본 만료가 10분이다. CEO 가 그 안에 못 보면 요청이 사라진다."""
    import inspect

    from app.services import live_trading_guard

    src = inspect.getsource(live_trading_guard.request_approval)
    assert "expires_at" in src and "24 hours" in src, (
        "요청이 기본 10분 만료를 그대로 쓰고 있다"
    )


def test_tenant_is_resolved_not_null():
    """tenant_id 는 NOT NULL 이다. 없으면 요청 자체가 안 남는다."""
    import inspect

    from app.services import live_trading_guard

    src = inspect.getsource(live_trading_guard.request_approval)
    assert "FROM chat_sessions" in src, "세션에서 tenant 를 못 가져오고 있다"
