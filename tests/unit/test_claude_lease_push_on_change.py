import json
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'


def test_path_watches_all_slots_and_unlimited_starts():
    path = (SCRIPTS / 'aads-claude-lease-push.path').read_text()
    watched = [line for line in path.splitlines() if line.startswith('PathChanged=')]
    assert watched == [f'PathChanged=/root/.claude-relay-slots/slot{i}/.claude/.credentials.json' for i in range(1, 6)]
    assert 'Unit=aads-claude-lease-push.service' in path
    assert 'StartLimitIntervalSec=0' in path
    assert 'StartLimitIntervalSec=0' in (SCRIPTS / 'aads-claude-lease-push.service').read_text()


@pytest.fixture
def rig(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    docker = bin_dir / 'docker'
    docker.write_text('#!/bin/bash\nif [ "$1" = exec ]; then cat >/dev/null; cat "$FAKE_ROWS"; exit 0; fi\nexit 1\n')
    docker.chmod(0o755)
    notify = tmp_path / 'notify.sh'
    notify.write_text('#!/bin/bash\nprintf "%s\\n" "$1" >> "$FAKE_SENT"\n')
    cred = tmp_path / 'slots/slot1/.claude/.credentials.json'
    cred.parent.mkdir(parents=True)
    rows = tmp_path / 'rows'
    rows.write_text('ANTHROPIC_AUTH_TOKEN=active\n')
    sent = tmp_path / 'sent'
    env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE_', 'AADS_'))}
    env.update(PATH=f'{bin_dir}:{env["PATH"]}', FAKE_ROWS=str(rows), FAKE_SENT=str(sent),
               CLAUDE_RELAY_SLOT_HOME_ROOT=str(tmp_path / 'slots'), CLAUDE_TOKEN_KEEPER_SLOTS='1',
               CLAUDE_TOKEN_KEEPER_LOCK=str(tmp_path / 'lock'),
               CLAUDE_TOKEN_ALERT_STATE_DIR=str(tmp_path / 'state'), AADS_ALERT_SCRIPT=str(notify))
    return tmp_path, cred, rows, sent, env


def write_credential(cred, expiry):
    oauth = {'accessToken': 'FAKE_ACCESS_SECRET', 'refreshToken': 'FAKE_REFRESH_SECRET',
             'expiresAt': int((time.time() + 8 * 3600) * 1000)}
    if expiry is not None:
        oauth['refreshTokenExpiresAt'] = expiry
    cred.write_text(json.dumps({'claudeAiOauth': oauth}))


def run_keeper(rig):
    _, _, _, sent, env = rig
    result = subprocess.run(['bash', str(SCRIPTS / 'claude_token_keeper.sh')], env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    messages = sent.read_text() if sent.exists() else ''
    for secret in ('FAKE_ACCESS_SECRET', 'FAKE_REFRESH_SECRET'):
        assert secret not in result.stdout + result.stderr + messages
    return result.stdout, messages


@pytest.mark.parametrize('hours,expected', [(71, 1), (73, 0), (None, 0)])
def test_expiry_warning_and_missing_value(rig, hours, expected):
    _, cred, _, _, _ = rig
    expiry = int((time.time() + hours * 3600) * 1000) if hours is not None else None
    write_credential(cred, expiry)
    output, messages = run_keeper(rig)
    assert messages.count('재로그인 필요 예정') == expected
    if expected:
        assert 'KST' in messages
        assert run_keeper(rig)[1] == messages
    if hours is None:
        assert '로그인 유효기간 판독 실패' in output


def test_inactive_slot_never_alerts_even_in_login_sync(rig):
    _, cred, rows, _, env = rig
    write_credential(cred, int((time.time() + 71 * 3600) * 1000))
    rows.write_text('ANTHROPIC_AUTH_TOKEN=inactive\n')
    assert run_keeper(rig)[1] == ''
    env['CLAUDE_TOKEN_KEEPER_LOGIN_SYNC'] = '1'
    result = subprocess.run(['bash', str(SCRIPTS / 'claude_token_keeper.sh')], env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 1  # fake DB sync fails, as it did before
    assert not rig[3].exists()


def test_expiry_key_and_twelve_hour_repeat(rig):
    tmp, cred, _, _, _ = rig
    expiry = int((time.time() + 71 * 3600) * 1000)
    write_credential(cred, expiry)
    assert run_keeper(rig)[1].count('재로그인 필요 예정') == 1
    state = tmp / 'state' / f'slot1.login-expiry-{expiry}.alerted'
    state.write_text(str(int(time.time()) - 12 * 3600 - 1))
    assert run_keeper(rig)[1].count('재로그인 필요 예정') == 2
    write_credential(cred, expiry + 1000)
    assert run_keeper(rig)[1].count('재로그인 필요 예정') == 3


def test_bad_expiry_and_failed_notification_do_not_stop_keeper(rig):
    _, cred, _, _, env = rig
    write_credential(cred, 'FAKE_REFRESH_SECRET')
    assert '로그인 유효기간 판독 실패' in run_keeper(rig)[0]
    write_credential(cred, int((time.time() + 71 * 3600) * 1000))
    env['AADS_ALERT_SCRIPT'] = str(rig[0] / 'missing')
    assert '알림 전송 실패' in run_keeper(rig)[0]
    assert not list((rig[0] / 'state').glob('*.login-expiry-*.alerted'))
