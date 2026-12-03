#!/usr/bin/env python3
"""영속 사용자 예약의 실매매 게이트를 감사한다. DB는 읽기 전용이며 잡을 복원/실행하지 않는다."""
from __future__ import annotations

import argparse
import asyncio
import io
import os
import pickle
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.live_trading_guard import classify_tier

TITLE = "예약 작업 승인 게이트 감사 결과"
DOCUMENT_KEY = "scheduled-guard-audit"


class _IgnoredPickleObject:
    """trigger/datetime 등 args 조회에 불필요한 모든 전역 객체의 무해한 대체물."""

    def __init__(self, *args, **kwargs):
        pass

    def __setstate__(self, state):
        pass

    def __call__(self, *args, **kwargs):
        # ZoneInfo의 getattr(..., '_unpickle')처럼 중첩 REDUCE도 무해하게 흡수.
        return _IgnoredPickleObject()


class _JobStateReader(pickle.Unpickler):
    def find_class(self, module, name):
        # pickle 전역을 import/호출하지 않는다. Job.__setstate__/잡 복원은
        # 부작용(누락 잡 삭제 포함)이 가능하므로 jobstore.get_jobs도 쓰지 않는다.
        return _IgnoredPickleObject


def classify_rows(rows):
    results = []
    for row in rows:
        job_id = str(row["id"])
        if not job_id.startswith("user_"):
            continue
        try:
            state = _JobStateReader(io.BytesIO(bytes(row["job_state"]))).load()
            args = state.get("args") or ()
            if len(args) < 3 or args[1] != "remote_command":
                continue
            config = args[2]
            project = config.get("project", "GO100")
            tier, _risk, reason = classify_tier("run_remote_command", {
                "project": project, "command": config.get("command", ""),
            })
            results.append((job_id, project, tier or "PASS", reason or "조회/비승인 대상"))
        except Exception as exc:
            results.append((job_id, "UNKNOWN", "ERROR", type(exc).__name__))
    return results


async def read_persisted_jobs():
    import asyncpg

    dsn = os.getenv("DATABASE_URL", "")
    if not dsn and not os.getenv("PGHOST"):
        raise RuntimeError("database_unconfigured")
    kwargs = {"timeout": 5, "command_timeout": 30}
    if dsn:
        kwargs["dsn"] = dsn.replace("postgresql+asyncpg://", "postgresql://")
    else:
        kwargs.update(host=os.environ["PGHOST"], port=int(os.getenv("PGPORT", "5432")),
                      user=os.getenv("PGUSER"), password=os.getenv("PGPASSWORD"),
                      database=os.getenv("PGDATABASE"))
    conn = await asyncpg.connect(**kwargs)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            return await conn.fetch(
                "SELECT id, job_state FROM apscheduler_jobs WHERE left(id, 5) = 'user_' ORDER BY id"
            )
    finally:
        await conn.close()


def _cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def main():
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--output", type=Path, help="감사 보고서를 남길 Markdown 파일")
    args = parser.parse_args()
    lines = [f"# {TITLE}", "", f"document_key: {DOCUMENT_KEY}",
             "source_task_id: runner-c2791b55",
             "change_summary: 기존 영속 예약 작업의 실매매 승인 누락 여부를 읽기 전용으로 조사합니다.",
             f"감사 시각: {datetime.now(timezone.utc).isoformat()}",
             "기본 정책: SCHEDULE_GUARD_ENFORCE=0 (감사 모드)",
             "정본 미등록(미완료) / 열람 링크 미제공", "",
             "| job_id | project | tier | reason |", "|---|---|---|---|"]
    rc = 0
    try:
        rows = asyncio.run(read_persisted_jobs())
        results = classify_rows(rows)
        lines.extend("| " + " | ".join(map(_cell, row)) + " |" for row in results)
        lines.extend(["", f"persisted 사용자 작업 {len(rows)}건, remote_command/해석 오류 {len(results)}건."])
        if any(row[2] == "ERROR" for row in results):
            rc = 1
    except Exception as exc:
        # 예외 전문에는 DSN/인증 정보가 포함될 수 있다. 유형만 출력한다.
        lines.extend(["", f"감사 미완료: DB 조회 불가 ({type(exc).__name__}). 실제 작업 수/판정 결과 미확인."])
        rc = 2
    output = "\n".join(lines) + "\n"
    print(output, end="")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
