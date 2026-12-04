#!/usr/bin/env python3
"""현재 대기 카드의 자동 회수 기준별 건수를 읽기 전용으로 집계한다."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.approval_card_withdraw import PENDING_CARD_COLUMNS, evaluate_pending_card

WITHDRAWALS = {
    'runner_retry': '대상 러너 재작업',
    'proposal_key': '대상 제안 처리 또는 대체',
    'document': '대상 문서 처리',
    'goal_terminal': '목표 워크플로 업무 종료',
    'goal_version': '목표 워크플로 업무 버전 증가',
    'goal_processed': '목표 워크플로 변경안 처리 완료',
    'work_key': '같은 작업의 새 카드 또는 승인 완료',
    'runner_finished': '작업 요약에 명시된 러너 종료',
}
EXCLUSIONS = {
    'excluded_live_trading': '실매매',
    'excluded_critical': '위험도 critical',
    'excluded_remote_command': '승인 등급 원격 명령',
}


async def count_candidates(conn):
    counts = Counter()
    tenants = await conn.fetch('SELECT id AS tenant_id FROM tenants ORDER BY id')
    for tenant in tenants:
        tenant_id = tenant['tenant_id']
        rows = await conn.fetch(
            f"""SELECT {PENDING_CARD_COLUMNS} FROM agent_permission_requests
                WHERE tenant_id=$1::uuid AND decision='pending'""", tenant_id,
        )
        for row in rows:
            criterion, _ = await evaluate_pending_card(conn, row, tenant_id)
            counts[criterion or 'kept'] += 1
    return counts


async def read_counts():
    import asyncpg

    dsn = os.getenv('DATABASE_URL')
    if not dsn and not os.getenv('PGHOST'):
        raise RuntimeError('database_unconfigured')
    # asyncpg는 DSN이 없으면 PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE를 사용한다.
    if dsn:
        dsn = dsn.replace('postgresql+asyncpg://', 'postgresql://', 1)
    conn = await asyncpg.connect(dsn, timeout=5, command_timeout=30)
    try:
        async with conn.transaction(isolation='repeatable_read', readonly=True):
            return await count_candidates(conn)
    finally:
        await conn.close()


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        counts = asyncio.run(read_counts())
    except Exception as exc:
        print(f'자동 회수 감사 미완료 ({type(exc).__name__})', file=sys.stderr)
        return 2

    print(f"대기 카드 {sum(counts.values())}건, 유지 {counts['kept']}건")
    for label, criteria in [('회수 예정', WITHDRAWALS), ('회수 제외', EXCLUSIONS)]:
        print(f'{label} 합계 {sum(counts[key] for key in criteria)}건')
        for key, description in criteria.items():
            print(f'  {description} {counts[key]}건')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
