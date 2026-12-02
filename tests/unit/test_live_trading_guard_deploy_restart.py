import pytest

from app.services.live_trading_guard import classify_tier, TIER_APPROVE, TIER_PASS


@pytest.mark.parametrize("command", [
    'cd /tmp/go100-rel-x && GO100_ALLOW_FORKED_DEPLOY_SCRIPT=1 GO100_RELEASE_SCOPE=card119_only GO100_RELEASE_TRADING_UNITS=card119 timeout 900 bash deploy-go100.sh deploy --release 8fd3abff38673f7695757fb2f2590e58788d1bbd',
    'bash /root/kis-autotrade-v4/deploy-go100.sh deploy --rollback /var/backups/go100/card119-60-release-code.x.conf',
    'systemctl restart go100-card119',
    'sudo systemctl restart go100-card310.service',
    'systemctl daemon-reload && systemctl restart go100-kiwoom-scalping',
    'bash deploy-go100.sh bluegreen',
    'bash deploy-go100.sh bootstrap',
    'bash deploy-go100.sh queue-release',
    'bash deploy-go100.sh rollback',
    'systemctl stop kis-engine.service',
    'systemctl start go100-card119',
    'systemctl reload go100-card119',
    'systemctl daemon-reload go100-card119',
])
def test_deploy_and_service_changes_require_critical_approval(command):
    assert classify_tier('run_remote_command', {'command': command})[:2] == (TIER_APPROVE, 'critical')


@pytest.mark.parametrize('command', [
    'systemctl show go100-card119 -p NRestarts',
    'cd /root/kis-autotrade-v4; git show e5281f738:backend/app/services/go100/live_trading/live_engine.py > /tmp/cto_le.py; grep -n X /tmp/cto_le.py',
    'journalctl -u go100-card119 --since "-5 min" | grep -c failed',
])
def test_read_only_commands_pass(command):
    assert classify_tier('run_remote_command', {'command': command})[:2] == (TIER_PASS, '')


@pytest.mark.parametrize('command', [
    'git show HEAD:live_trading/live_engine.py > /root/kis-autotrade-v4/x.py',
    'rm live_trading/live_engine.py',
    'cp live_trading/live_engine.py /opt/go100/x.py',
    'systemctl restart go100-kiwoom-scalping',
])
def test_existing_approvals_remain(command):
    assert classify_tier('run_remote_command', {'command': command})[0] == TIER_APPROVE
