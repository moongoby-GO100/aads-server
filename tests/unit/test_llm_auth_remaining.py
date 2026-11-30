"""인증 실패 DB 기록과 기존 컬럼의 사용불가 사유 회귀 테스트."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.core.llm_key_provider import key_unavailable_reason
from app.services import slot_token_health


@pytest.mark.parametrize('row,expected', [
    ({'manual_disabled': True, 'rate_limited_until': datetime(2100, 1, 1, tzinfo=timezone.utc)}, 'disabled_by_operator'),
    ({'rate_limited_until': datetime(2099, 1, 1, tzinfo=timezone.utc)}, 'relogin_required'),
    ({'rate_limited_until': datetime.now(timezone.utc) + timedelta(hours=1)}, 'rate_limited'),
    ({'rate_limited_until': None}, None),
    ({'rate_limited_until': datetime.now(timezone.utc) - timedelta(hours=1)}, None),
])
def test_unavailable_reason(row, expected):
    assert key_unavailable_reason(row) == expected


@pytest.mark.parametrize('classification', ['refresh_failed', 'relogin_required'])
def test_failure_upserts_once_without_credentials(monkeypatch, classification):
    from app.core import db_pool
    conn = AsyncMock()
    conn.fetchval.return_value = '계정 sk-ant-oat01-secret refresh_token-secret'

    class Acquire:
        async def __aenter__(self):
            return conn

        async def __aexit__(self, *args):
            pass

    class Pool:
        def acquire(self):
            return Acquire()

    monkeypatch.setattr(db_pool, 'get_pool', lambda: Pool())
    asyncio.run(slot_token_health.record_refresh_failure('1', 12, 3, classification))
    conn.execute.assert_awaited_once()
    sql, *args = conn.execute.await_args.args
    assert 'ON CONFLICT (error_hash) DO UPDATE' in sql
    assert 'occurrence_count=error_log.occurrence_count+1' in sql
    assert 'sk-ant-oat01-secret' not in str(args)
    assert 'refresh_token-secret' not in str(args)
    context = json.loads(args[-1])
    assert context['expired_minutes'] == 12
    assert context['consecutive_failures'] == 3
    assert context['classification'] == classification


def test_keeper_records_before_alert_throttle():
    from pathlib import Path
    source = Path('scripts/claude_token_keeper.sh').read_text()
    body = source.split('refresh_failed() {', 1)[1].split('refresh_ok() {', 1)[0]
    assert body.count('await record_refresh_failure(') == 1
    assert body.index('await record_refresh_failure(') < body.index('"$n" -lt "$ALERT_AFTER_FAILS"')
