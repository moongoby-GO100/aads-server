"""PWA 출퇴근 기록의 employee_name 이 이메일 앞부분인 행을 승인 직원 이름으로 보정한다.

기본은 dry-run(조회·출력만). --apply 일 때만 UPDATE 하며 바꾸기 전·후 값을 출력한다(되돌리기용).
이메일·마스킹 이메일·시각·위치 컬럼은 건드리지 않는다. 승인 직원 이름은 같은 business_id 의
yeoljeong_employee_join_requests(status='approved') 에서만 찾는다.

--business-id 는 필수(여러 번 지정 가능)이며 지정한 사업자의 행만 대상으로 한다.
라일론(차단 범위)은 지정해도 거부한다. 라일론 정의는 app.services.obys_collection_core 의
blocked_businesses()/blocked_tenants() 를 그대로 쓴다(사람이 확정한 제외 범위, 중복 정의 금지).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 지정 사업자 + 라일론 제외(사업자 id·테넌트 id 양쪽)를 SQL 조건으로도 건다.
def _scope_sql(ids: int, businesses: int, tenants: int) -> str:
    return (
        f" AND r.business_id::text = ANY(${ids}::text[])"
        f" AND r.business_id::text <> ALL(${businesses}::text[])"
        " AND EXISTS (SELECT 1 FROM yeoljeong_businesses b"
        " WHERE b.id::text=r.business_id::text AND b.tenant_id IS NOT NULL"
        f" AND b.tenant_id::text <> ALL(${tenants}::text[]))"
    )


SELECT_SQL = (
    "SELECT r.id,r.business_id,r.employee_email,r.employee_name"
    " FROM yeoljeong_attendance_records r"
    " WHERE r.source='pwa' AND r.deleted_at IS NULL"
    " AND lower(r.employee_name)=split_part(lower(r.employee_email),'@',1)"
    + _scope_sql(1, 2, 3)
    + " ORDER BY r.created_at"
)
ROSTER_SQL = (
    "SELECT employee_name FROM yeoljeong_employee_join_requests"
    " WHERE business_id=$1 AND lower(employee_email)=$2 AND status='approved' AND deleted_at IS NULL"
    " ORDER BY requested_at DESC LIMIT 1"
)
UPDATE_SQL = (
    "UPDATE yeoljeong_attendance_records r SET employee_name=$2,updated_at=now()"
    " WHERE r.id=$1 AND r.employee_name=$3"
    + _scope_sql(4, 5, 6)
)


def validate_business_ids(ids: list[str] | None) -> list[str]:
    from app.services.obys_collection_core import blocked_businesses  # 지연 import: --help 는 의존성 없이 동작
    cleaned = sorted({str(x).strip() for x in (ids or []) if str(x).strip()})
    if not cleaned:
        raise ValueError("--business-id 가 필요합니다(대상 사업자를 명시하십시오)")
    banned = sorted(set(cleaned) & set(blocked_businesses()))
    if banned:
        raise ValueError(f"라일론 등 제외 사업자는 대상이 될 수 없습니다: {', '.join(banned)}")
    return cleaned


async def validate_business_tenants(connection, ids: list[str], blocked: list[str]) -> None:
    rows = await connection.fetch(
        "SELECT id::text AS id, tenant_id::text AS tenant_id FROM yeoljeong_businesses WHERE id::text = ANY($1::text[])", ids
    )
    tenants = {row['id']: row['tenant_id'] for row in rows}
    if any(not tenants.get(bid) for bid in ids):
        raise ValueError("사업자 또는 테넌트를 확인할 수 없습니다")
    if any(tenants[bid] in blocked for bid in ids):
        raise ValueError("라일론 등 제외 테넌트의 사업자는 대상이 될 수 없습니다")


async def run(apply: bool, business_ids: list[str], connection=None) -> int:
    from app.services.obys_collection_core import blocked_businesses, blocked_tenants

    ids = validate_business_ids(business_ids)
    blocked_b = sorted(blocked_businesses())
    blocked_t = sorted(blocked_tenants())
    owns = connection is None
    if owns:
        import asyncpg
        dsn = os.getenv("YEOLJEONG_FINANCE_DATABASE_URL") or os.getenv("OBYS_DATABASE_URL")
        if not dsn:
            raise RuntimeError("OBYS database configuration required")
        connection = await asyncpg.connect(dsn)
    changed = 0
    try:
        async with connection.transaction():
            await validate_business_tenants(connection, ids, blocked_t)
            for row in await connection.fetch(SELECT_SQL, ids, blocked_b, blocked_t):
                found = await connection.fetchrow(ROSTER_SQL, row["business_id"], str(row["employee_email"]).lower())
                name = str((found["employee_name"] if found else "") or "").strip()[:100]
                if not name or name == row["employee_name"]:
                    print(f"SKIP id={row['id']} name={row['employee_name']!r} (승인 직원 이름 없음)")
                    continue
                print(f"{'APPLY' if apply else 'DRY'} id={row['id']} before={row['employee_name']!r} after={name!r}")
                if apply:
                    await connection.execute(UPDATE_SQL, row["id"], name, row["employee_name"], ids, blocked_b, blocked_t)
                changed += 1
    finally:
        if owns:
            await connection.close()
    print(f"{'applied' if apply else 'dry-run'}: {changed} rows")
    return changed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--business-id", action="append", default=[], help="대상 사업자 id(필수, 여러 번 지정 가능)")
    parser.add_argument("--apply", action="store_true", help="실제로 UPDATE (기본은 dry-run)")
    args = parser.parse_args(argv)
    try:
        ids = validate_business_ids(args.business_id)
    except ValueError as exc:
        parser.error(str(exc))
    asyncio.run(run(args.apply, ids))


if __name__ == "__main__":
    main()
