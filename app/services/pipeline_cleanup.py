"""
AADS-191: Pipeline Jobs 자동 정리 + 중복 병합.

1시간마다 실행:
- 보관 기준일이 지난 종료 작업(done/error/cancelled/rejected_done)을
  pipeline_jobs_archive 로 이관 (2026-09-15부터 삭제 아님, PIPELINE_ARCHIVE_ENABLED=1 일 때만)
- 보관 기간(180일) 지난 아카이브 행 삭제
- 동일 project+instruction_hash로 approved가 2개 이상이면 최신 1개만 남기고 나머지 취소
"""
from __future__ import annotations

import os

import structlog

logger = structlog.get_logger(__name__)


# 종료 상태 전부. 'rejected_done' 이 빠져 있어서 2026-04-02 부터 710건이
# 큐 테이블에 그대로 쌓여 있었다 (2026-09-15 실측). 하나라도 빠지면 다시 샌다.
_TERMINAL_STATUSES = ("done", "error", "cancelled", "rejected", "rejected_done")

# 아카이브 보관 기간. 이력 집계(성공률·소요시간)는 이 범위 안에서 낸다.
_ARCHIVE_RETENTION_DAYS = 180

# rejected 는 러너의 claim_rejected_job 이 큐에서 집어 원복해야 하므로 옮기지 않는다.
_ARCHIVE_STATUSES = tuple(s for s in _TERMINAL_STATUSES if s != "rejected")

_DEFAULT_ARCHIVE_AFTER_DAYS = 30
_DEFAULT_ARCHIVE_BATCH_LIMIT = 200

# $1=이동 대상 상태, $2=기준 일수, $3=종료 상태. 대상 세기와 이동이 같은 조건을 쓴다.
# 미종료 작업의 선행이 큐에서 빠지면 러너가 그 작업을 고아로 취소한다.
_ARCHIVE_ELIGIBLE_SQL = """
    WHERE p.status = ANY($1::text[])
      AND p.updated_at < NOW() - make_interval(days => $2::int)
      AND NOT EXISTS (
          SELECT 1 FROM pipeline_jobs child
          WHERE child.depends_on = p.job_id
            AND child.status <> ALL($3::text[])
      )
"""


def _archive_enabled() -> bool:
    return os.getenv("PIPELINE_ARCHIVE_ENABLED", "0").strip().lower() in {"1", "true", "on", "yes"}


def _positive_int_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


async def cleanup_stale_jobs() -> dict:
    """보관 기준일이 지난 종료 작업을 아카이브로 옮긴다(삭제 아님).

    PIPELINE_ARCHIVE_ENABLED 가 꺼져 있으면(기본) 대상 건수만 센다.

    예전에는 그냥 DELETE 했다. 그래서 성공한 작업은 1시간 뒤 흔적이 없어졌고
    프로젝트별 성공률·소요시간을 pipeline_jobs 로 낼 수가 없었다(ACCT 는 전 기간 0건).
    큐 테이블을 작게 유지하려는 원래 목적은 그대로 두고, 행만 아카이브로 옮긴다.
    """
    from app.core.db_pool import get_pool
    from app.services.runner_repeat_guard import SELF_VERIFY_COMMAND_PATTERN, repeat_guard_enabled
    pool = get_pool()
    after_days = _positive_int_env("PIPELINE_ARCHIVE_AFTER_DAYS", _DEFAULT_ARCHIVE_AFTER_DAYS)

    if not _archive_enabled():
        async with pool.acquire() as conn:
            candidates = await conn.fetchval(
                "SELECT count(*) FROM pipeline_jobs p" + _ARCHIVE_ELIGIBLE_SQL,
                list(_ARCHIVE_STATUSES), after_days, list(_TERMINAL_STATUSES),
            )
        logger.info("pipeline_cleanup.stale_archive_disabled", candidates=candidates)
        return {"deleted": 0, "archived": 0, "candidates": candidates}

    batch_limit = _positive_int_env("PIPELINE_ARCHIVE_BATCH_LIMIT", _DEFAULT_ARCHIVE_BATCH_LIMIT)

    async with pool.acquire() as conn:
        # DELETE ... RETURNING 을 CTE 로 감싸 한 문장으로 옮긴다 — 중간에 끊겨도
        # 옮기지 않은 채 지워지는 일이 없다.
        # logs/result_output 은 용량이 커서 항상 뺀다.
        # git_diff 는 원래 'git 에서 복원된다'는 전제로 항상 뺐지만, 실측(2026-09-18)
        # 결과 pipeline_jobs_archive 1,137건 중 987건은 commit_hash 가 없는(실패·반려)
        # 잡이라 복원할 커밋 자체가 없다. commit_hash 가 없는 잡에 한해 git_diff 를
        # 남기되, 무한정 커지지 않도록 262144자(관측된 최대 44,752자의 여유 상한)에서
        # 자르고 잘렸다는 표시를 남긴다. commit_hash 가 있는 잡은 기존대로 git_diff 를 뺀다.
        result = await conn.execute(
            """
            WITH moved AS (
                DELETE FROM pipeline_jobs
                WHERE job_id = ANY(ARRAY(
                    SELECT p.job_id FROM pipeline_jobs p""" + _ARCHIVE_ELIGIBLE_SQL + """
                    ORDER BY p.updated_at
                    LIMIT $4
                    FOR UPDATE SKIP LOCKED
                ))
                RETURNING *
            )
            INSERT INTO pipeline_jobs_archive
                (job_id, project, status, runner_host, created_at, updated_at, row_data)
            SELECT job_id, project, status, runner_host, created_at, updated_at,
                   CASE
                       WHEN moved.commit_hash IS NULL OR moved.commit_hash = '' THEN
                           jsonb_set(
                               to_jsonb(moved) - 'logs' - 'result_output',
                               '{git_diff}',
                               -- jsonb_set 은 값이 SQL NULL 이면 row_data 전체를 NULL 로 만든다.
                               COALESCE(to_jsonb(
                                   CASE
                                       WHEN length(moved.git_diff) > 262144
                                       THEN left(moved.git_diff, 262144)
                                            || E'\\n…[truncated at 262144 chars]'
                                       ELSE moved.git_diff
                                   END
                               ), 'null'::jsonb)
                           )
                       ELSE
                           to_jsonb(moved) - 'git_diff' - 'logs' - 'result_output'
                   END || CASE WHEN $5::boolean AND moved.error_detail = 'self_verify_failed'
                           THEN jsonb_build_object('self_verify_command_key', md5(substring(moved.result_output from $6)))
                           ELSE '{}'::jsonb END
            FROM moved
            ON CONFLICT (job_id) DO UPDATE SET
                project     = EXCLUDED.project,
                status      = EXCLUDED.status,
                runner_host = EXCLUDED.runner_host,
                created_at  = EXCLUDED.created_at,
                updated_at  = EXCLUDED.updated_at,
                row_data    = EXCLUDED.row_data,
                archived_at = NOW()
            """,
            list(_ARCHIVE_STATUSES), after_days, list(_TERMINAL_STATUSES), batch_limit,
            repeat_guard_enabled(), SELF_VERIFY_COMMAND_PATTERN,
        )

    # DO NOTHING 이 아니라 DO UPDATE 다 (2026-09-21 수정).
    #
    # DELETE 는 이미 실행된 뒤에 INSERT 만 건너뛰므로, job_id 가 아카이브에 이미
    # 있으면 그 잡은 큐에서도 아카이브에서도 사라졌다 — 조용한 유실이다.
    # pipeline_jobs·pipeline_jobs_archive 둘 다 job_id 가 PK(각각
    # pipeline_jobs_pkey / pipeline_jobs_archive_pkey)라 moved 안에 같은 job_id 가
    # 두 번 들어올 수 없으므로 DO UPDATE 가 "cannot affect row a second time" 을
    # 내지 않는다.
    #
    # 카운트도 같이 고쳐진다. 이 CTE 의 최상위 문장은 INSERT 이므로 명령 태그가
    # 'INSERT 0 N' 이고 N 은 '삽입된 행 수'다. DO NOTHING 이던 때는 충돌한 만큼
    # N 이 줄어 실제로 큐에서 빠진 수보다 적게 보고됐다 — 유실이 나도 로그는
    # 정상으로 보였다. DO UPDATE 는 갱신된 행도 세므로 N == 큐에서 빠진 수가 된다.
    archived = int(result.split()[-1]) if result else 0
    if archived > 0:
        logger.info("pipeline_cleanup.stale_archived", count=archived)
    # 호출부 호환을 위해 키 이름은 유지한다 (큐에서 빠진 건수라는 뜻은 같다).
    return {"deleted": archived, "archived": archived}


async def purge_old_archive() -> dict:
    """보관 기간이 지난 아카이브 행 삭제 — 아카이브가 무한히 크지 않게."""
    from app.core.db_pool import get_pool
    pool = get_pool()

    async with pool.acquire() as conn:
        result = await conn.execute(
            f"""
            DELETE FROM pipeline_jobs_archive
            WHERE archived_at < NOW() - INTERVAL '{_ARCHIVE_RETENTION_DAYS} days'
            """
        )

    purged = int(result.split()[-1]) if result else 0
    if purged > 0:
        logger.info("pipeline_cleanup.archive_purged", count=purged)
    return {"purged": purged}


async def merge_duplicate_approved() -> dict:
    """동일 project+instruction_hash로 approved가 2개 이상이면 최신 1개만 남기고 나머지 cancelled."""
    from app.core.db_pool import get_pool
    pool = get_pool()

    cancelled = 0
    async with pool.acquire() as conn:
        # 중복 approved 그룹 찾기
        dups = await conn.fetch(
            """
            SELECT project, instruction_hash, count(*) as cnt
            FROM pipeline_jobs
            WHERE status = 'approved'
              AND instruction_hash IS NOT NULL
            GROUP BY project, instruction_hash
            HAVING count(*) > 1
            """
        )

        for dup in dups:
            # 최신 1개만 남기고 나머지 cancelled 처리
            result = await conn.execute(
                """
                UPDATE pipeline_jobs
                SET status = 'cancelled', updated_at = NOW()
                WHERE project = $1
                  AND instruction_hash = $2
                  AND status = 'approved'
                  AND job_id NOT IN (
                    SELECT job_id FROM pipeline_jobs
                    WHERE project = $1
                      AND instruction_hash = $2
                      AND status = 'approved'
                    ORDER BY created_at DESC
                    LIMIT 1
                  )
                """,
                dup["project"], dup["instruction_hash"],
            )
            affected = int(result.split()[-1]) if result else 0
            cancelled += affected

    if cancelled > 0:
        logger.info("pipeline_cleanup.duplicates_merged", cancelled=cancelled)
    return {"cancelled": cancelled}


async def run_pipeline_cleanup() -> dict:
    """전체 정리 실행 (스케줄러에서 호출)."""
    try:
        stale = await cleanup_stale_jobs()
        merged = await merge_duplicate_approved()
        purged = await purge_old_archive()
        total = stale["deleted"] + merged["cancelled"]
        if total > 0:
            logger.info("pipeline_cleanup.done",
                         archived=stale["deleted"], merged=merged["cancelled"],
                         purged=purged["purged"])
        return {
            "deleted": stale["deleted"],
            "archived": stale["deleted"],
            "merged": merged["cancelled"],
            "purged": purged["purged"],
        }
    except Exception as e:
        logger.warning("pipeline_cleanup.error", error=str(e))
        return {"error": str(e)}
