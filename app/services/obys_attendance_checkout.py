"""급여와 월 마감이 사용하는 퇴근 근거. 원본 타각은 그대로 읽는다."""
import json
from datetime import datetime, time

from app.services.obys_attendance_default import KST, default_present_minutes


def checkout_evidence_sql(tenant_param: str) -> str:
    """근태 별칭 a에 대한 최신 승인 한 건. tenant_param은 호출부의 SQL 바인드 번호다."""
    # 개별 승인과 월 확정 모두 근태 갱신과 같은 트랜잭션에서 감사 기록을 남긴다.
    return f"""(
        SELECT jsonb_build_object(
            'business_id', c.business_id, 'record_id', c.record_id, 'employee_email', c.employee_email,
            'status', c.status, 'kind', c.kind, 'version', c.version, 'decided_by', c.decided_by,
            'decided_at', c.decided_at, 'applied', c.applied,
            'original', jsonb_build_object(
                'id', c.original->'id', 'business_id', c.original->'business_id',
                'employee_email', c.original->'employee_email', 'check_in_at', c.original->'check_in_at',
                'check_out_at', c.original->'check_out_at', 'deleted_at', c.original->'deleted_at'),
            'attendance_approved', a.status='approved' AND EXISTS (
                SELECT 1 FROM yeoljeong_audit_logs log
                WHERE log.business_id=a.business_id AND log.resource_type='attendance'
                  AND log.resource_id=a.id AND log.created_at=a.updated_at
                  AND log.action IN ('attendance.month_confirm_approve', 'attendance.update')
                  AND btrim(log.actor) NOT IN ('', 'unknown')
                  AND log.details @> jsonb_build_object(
                      'status', 'approved', 'work_date', a.work_date, 'start_at', a.start_at,
                      'end_at', a.end_at, 'break_minutes', a.break_minutes, 'worked_minutes', a.worked_minutes)
            )
        )
        FROM obys_attendance_corrections c
        WHERE c.tenant_id={tenant_param}::uuid AND c.business_id=a.business_id
          AND c.record_id=a.id AND c.kind='correction' AND c.status='approved'
          AND lower(btrim(c.employee_email))=lower(btrim(a.employee_email))
        ORDER BY c.decided_at DESC NULLS LAST, c.id DESC LIMIT 1
    )"""


def _current_approval(row, correction) -> bool:
    # 정정 신청은 버전 1에서 한 번만 승인되어 버전 2가 된다.
    if (correction["kind"] != "correction" or correction["status"] != "approved"
            or correction["version"] != 2 or not correction["decided_by"].strip()):
        return False
    decided = datetime.fromisoformat(str(correction["decided_at"]))
    updated = datetime.fromisoformat(str(row["updated_at"]))
    if decided > datetime.now(KST):
        return False
    return updated == decided or (updated > decided and row["status"] == "approved"
                                  and correction.get("attendance_approved") is True)


def _same_punch(row, correction) -> bool:
    original = correction["original"]
    employee = row["employee_email"].strip().lower()
    return bool(
        employee and row["id"] and row["business_id"]
        and correction["record_id"] == row["id"] == original["id"]
        and correction["business_id"] == row["business_id"] == original["business_id"]
        and correction["employee_email"].strip().lower() == employee == original["employee_email"].strip().lower()
        and original["deleted_at"] is None and original["check_out_at"] is None
        and datetime.fromisoformat(str(original["check_in_at"])) == datetime.fromisoformat(str(row["check_in_at"]))
    )


def _matches_applied_work(row, applied) -> bool:
    start, end = time.fromisoformat(applied["start_at"]), time.fromisoformat(applied["end_at"])
    pause = applied["break_minutes"]
    if (applied["work_date"] != str(row["work_date"]) or start != time.fromisoformat(str(row["start_at"]))
            or end != time.fromisoformat(str(row["end_at"])) or type(pause) is not int
            or pause != row["break_minutes"] or pause < 0 or start == end
            or start.second or end.second or start.microsecond or end.microsecond):
        return False
    minutes = default_present_minutes({"start_time": start, "end_time": end, "break_minutes": pause})
    return minutes > 0 and minutes == row["worked_minutes"]


def checkout_missing(row) -> bool:
    """불완전하거나 만료된 정정 근거는 퇴근 누락으로 남긴다."""
    if (not row.get("check_in_at") or row.get("check_out_at")
            or str(row.get("status") or "").strip().lower() == "rejected"):
        return False
    evidence = row.get("checkout_evidence")
    if not evidence:
        return True
    try:
        correction = json.loads(evidence) if isinstance(evidence, str) else evidence
        return not (_current_approval(row, correction) and _same_punch(row, correction)
                    and _matches_applied_work(row, correction["applied"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        return True
