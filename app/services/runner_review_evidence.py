"""Bind a runner's pre-send reservation to one durable async review."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ReviewBinding:
    job_id: str
    tenant_id: str
    session_id: str
    request_id: str
    review_id: str
    commit_sha: str
    diff_sha256: str
    instruction_sha256: str
    files: tuple[str, ...]


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def payload_digest(payload: dict) -> str:
    return _sha(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _matches_input(job, evidence, *, running: bool) -> bool:
    """Rebuild the exact wire payload from the durable, redacted request."""
    from app.services.code_reviewer import _REVIEW_INSTRUCTION_HEAD_CHARS

    e = evidence
    if not e or not job:
        return False
    try:
        if (e["job_id"] != job["job_id"] or e["project"] != job["project"]
                or str(e["tenant_id"]) != str(job["tenant_id"]) or not e["tenant_id"]
                or not e["session_id"] or e["session_id"] != str(job["chat_session_id"])
                or not e["runner_host"] or e["runner_host"] != job["runner_host"]
                or not e["started_at"] or e["started_at"] != job["started_at"]
                or not e["runner_pid"] or e["runner_pid"] <= 0
                or e["request_id"] != job["review_request_id"]
                or e["commit_sha"] != job["commit_hash"] or not re.fullmatch("[0-9a-f]{40}", e["commit_sha"])
                or e["base_sha"] == e["commit_sha"]
                or not re.fullmatch("[0-9a-f]{40}", e["base_sha"])
                or e["consumed_at"] is not None):
            return False
        if running:
            if (job["status"] != "running" or job["phase"] != "ai_review"
                    or job["runner_pid"] != e["runner_pid"] or e["review_id"] is not None):
                return False
        elif (job["status"] != "awaiting_approval" or job["phase"] != "awaiting_approval"
              or job["runner_pid"] is not None or job["review_verdict"] != "APPROVE"
              or job["review_needs_retry"] is not False or job["review_flag_category"] is not None
              or not e["completed_at"] or e["payload_sha256"] != e["request_payload"]):
            return False
        instruction = job["instruction"]
        if (instruction != e["request_instruction"] or _sha(instruction) != e["instruction_sha256"]
                or len(instruction) > _REVIEW_INSTRUCTION_HEAD_CHARS
                or re.search(r"(?im)^\s*DIFF_BODY\s*:\s*withhold\b", instruction)):
            return False
        # The reservation stores the job's file list. Only the request carries
        # the patch order used for the input and wire digests.
        files = _json(e["request_files"])
        reserved = _json(e["files_changed"])
        actual = _json(job["actual_changed_files"])
        if not all(isinstance(items, list) for items in (files, reserved, actual)):
            return False
        if not files or len(set(files)) != len(files):
            return False
        git_order = sorted(files)
        if git_order != sorted(reserved) or git_order != sorted(actual):
            return False
        diff = e["request_diff"]
        if (_sha(diff) != e["input_sha256"] or e["attempts"] != 1
                or e["request_status"] != "completed" or e["request_verdict"] != "APPROVE"
                or e["request_retry"] is not False or e["request_flag"] is not None
                or e["request_failure"] is not None or e["request_error"] is not None
                or _json(e["request_issues"]) != [] or not e["request_model"]
                or not 0.7 <= e["request_score"] <= 1
                or not e["request_completed"] or e["request_created"] < e["created_at"]):
            return False
        if re.search(r"(?m)^# \[(?:TRUNCATED|stat-only|untracked-fallback|withheld)\]|\[DIFF TRUNCATED\]", diff):
            return False
        if not re.search(r"(?m)^\[Runner commit\] " + re.escape(e["commit_sha"]) + r" \S", diff):
            return False
        start = diff.index("diff --git ")
        raw = diff[start:].split("\n\n", 1)[0]
        if not raw or _sha(raw) != e["diff_sha256"] or diff.count(raw) != 1:
            return False
        if not running and raw != job["git_diff"]:
            return False
        sections = re.split(r"(?m)(?=^diff --git )", raw)
        if (sections.pop(0) or len(sections) != len(files)
                or len(re.findall(r"(?m)^diff --git ", diff)) != len(files)):
            return False
        for name, section in zip(files, sections):
            if not section.startswith(f"diff --git a/{name} b/{name}\n") or "\n@@ " not in section:
                return False
        # The runner joins LF-less patches with one LF. Splitting before each
        # header leaves that LF on every section except the last in review order.
        sections[-1] += "\n"
        full = "".join(section for _, section in sorted(zip(files, sections)))
        if _sha(full) != e["full_diff_sha256"]:
            return False
        result = _json(e["result_evidence"])
        if (not isinstance(result, dict) or result["truncated"] is not False
                or result["body"] != e["result_output"] or not result["body"]
                or result["ingress_chars"] != len(result["body"])
                or result["delivered_chars"] != len(result["body"])):
            return False
        payload = dict(job_id=job["job_id"], project=job["project"], instruction=instruction,
                       diff=diff, files_changed=files)
        revert = _json(e["revert_of_verified"])
        if revert:
            payload["revert_of_verified"] = revert
        if payload_digest({**payload, "result_evidence": result}) != e["request_payload"]:
            return False
        wire = dict(payload, request_id=str(e["request_id"]), result_output=result["body"],
                    result_output_original_chars=result["original_chars"],
                    result_output_redacted_chars=result["redacted_chars"], result_output_truncated=False)
        if payload_digest(wire) == e["wire_sha256"]:
            return True
        # Script-only remotes lack the local redactor and omit this count.
        # A changed body still fails the wire digest comparison.
        del wire["result_output_redacted_chars"]
        return payload_digest(wire) == e["wire_sha256"]
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return False


_EVIDENCE_SQL = """
    SELECT e.*, q.status AS request_status, q.attempts, q.payload_sha256 AS request_payload,
           q.diff AS request_diff, q.instruction AS request_instruction, q.files_changed AS request_files,
           q.result_evidence, q.result_output, q.revert_of_verified,
           q.verdict AS request_verdict, q.needs_retry AS request_retry, q.score AS request_score,
           q.flag_category AS request_flag, q.failure_stage AS request_failure,
           q.error_detail AS request_error, q.issues AS request_issues, q.model_used AS request_model,
           q.created_at AS request_created, q.completed_at AS request_completed
    FROM runner_review_evidence e
    JOIN code_review_requests q ON q.request_id=e.request_id AND q.job_id=e.job_id AND q.project=e.project
    WHERE e.request_id=$1 AND e.job_id=$2 AND e.tenant_id=$3::uuid
"""


async def _load_evidence(conn, job, *, lock: bool):
    if not await conn.fetchval("SELECT to_regclass('public.runner_review_evidence') IS NOT NULL"):
        return None
    return await conn.fetchrow(
        _EVIDENCE_SQL + (" FOR UPDATE OF e, q" if lock else ""),
        job["review_request_id"], job["job_id"], job["tenant_id"],
    )


async def bind_completed_review(conn, job, request_id: UUID, review_id: UUID, payload_hash: str) -> None:
    """Called after the attempt-fenced UPDATE and INSERT, under the job lock."""
    if not job or not review_id or job["review_request_id"] != request_id:
        return
    row = await _load_evidence(conn, job, lock=True)
    if not _matches_input(job, row, running=True) or row["request_payload"] != payload_hash:
        return
    changed = await conn.execute(
        """UPDATE runner_review_evidence SET review_id=$2, payload_sha256=$3,
                  completed_at=clock_timestamp()
           WHERE request_id=$1 AND review_id IS NULL AND consumed_at IS NULL""",
        request_id, review_id, row["request_payload"],
    )
    if changed != "UPDATE 1":
        raise RuntimeError("review evidence already completed")


async def latest_review(conn, job, *, bound: bool, lock: bool = False):
    """Manual approvals use the legacy verdict. Bound approvals require the exact ledger edge."""
    review = await conn.fetchrow(
        """SELECT id::text AS id, verdict, score, flag_category, needs_retry, feedback,
                  failure_stage, model_used, project, job_id, created_at
           FROM code_reviews WHERE job_id=$1
           ORDER BY created_at DESC, id DESC LIMIT 1""" + (" FOR UPDATE" if lock else ""),
        job["job_id"],
    )
    if not bound or not review:
        return review
    review = dict(review)
    if not dict(job).get("review_request_id"):
        return review
    row = await _load_evidence(conn, job, lock=lock)
    if not _matches_input(job, row, running=False):
        return review
    if (str(row["review_id"]) != review["id"] or review["project"] != row["project"]
            or review["job_id"] != row["job_id"] or review["model_used"] != row["request_model"]
            or not review["created_at"] or not row["request_created"]
            or not row["request_created"] <= review["created_at"] <= row["completed_at"]
            or review["score"] is None
            or not abs(float(review["score"]) - float(row["request_score"])) <= 0.00051):
        return review
    review["binding"] = ReviewBinding(
        job_id=row["job_id"], tenant_id=str(row["tenant_id"]), session_id=row["session_id"],
        request_id=str(row["request_id"]), review_id=str(row["review_id"]),
        commit_sha=row["commit_sha"], diff_sha256=row["diff_sha256"],
        instruction_sha256=row["instruction_sha256"], files=tuple(_json(row["request_files"])),
    )
    return review
