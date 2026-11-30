#!/usr/bin/env python3
"""CEO 승인 재작업 예외 장부 등록. 기본 dry-run, --apply 에서만 INSERT."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid


def nonempty(value: str) -> str:
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError('빈 승인 근거/사유/계보는 허용하지 않습니다')
    return value


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--tenant', type=uuid.UUID, required=True)
    result.add_argument('--milestone', type=uuid.UUID, required=True)
    for name in ('lineage', 'approval-ref', 'reason'):
        result.add_argument('--' + name, type=nonempty, required=True)
    result.add_argument('--apply', action='store_true')
    return result


async def grant(args) -> int:
    if not args.apply:
        print(json.dumps({'dry_run': True, 'tenant': str(args.tenant),
                          'milestone': str(args.milestone), 'lineage': args.lineage,
                          'approved_by': 'CEO', 'approval_ref': args.approval_ref,
                          'reason': args.reason}, ensure_ascii=False))
        return 0
    import asyncpg

    conn = await asyncpg.connect(os.environ['DATABASE_URL'], timeout=10)
    try:
        # 같은 tenant 소속 마일스톤만. 기존 장부 및 기존 행은 수정하지 않는다.
        row_id = await conn.fetchval('''
            INSERT INTO goal_retry_cap_exceptions
                (tenant_id, milestone_id, lineage, approved_by, approval_ref, reason)
            SELECT $1, m.id, $3, 'CEO', $4, $5 FROM milestones m
             WHERE m.id = $2 AND m.tenant_id = $1
            RETURNING id
        ''', args.tenant, args.milestone, args.lineage, args.approval_ref, args.reason)
        if row_id is None:
            raise ValueError('milestone/tenant 범위 불일치: 등록하지 않았습니다')
        print(json.dumps({'inserted_id': row_id}))
        return 0
    finally:
        await conn.close()


if __name__ == '__main__':
    raise SystemExit(asyncio.run(grant(parser().parse_args())))
