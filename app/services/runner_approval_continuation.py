"""Push-only auto-continuation eligibility, candidate binding, and card builder.

Enforces fail-closed binding between:
1. The structured approval card input (`expected_commit_sha`, `expected_diff_sha256`, `review_id`),
2. The persisted runner reservation and exact completed review,
3. The live `pipeline_jobs` row locked `FOR UPDATE` inside `decide_runner_job`.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_JOB_ID_RE = re.compile(r"^runner-[0-9a-zA-Z_-]+$")

_DIRECTIVE_LINE_RE = re.compile(
    r"(?im)^[ \t]*(PUSH_ONLY|DEPLOY_POLICY|AUTO_CONTINUE_PUSH_ONLY|STOP_AT_AWAITING_APPROVAL)[ \t]*:[ \t]*([^\r\n]*)"
)
_FALSEY_VALUES = frozenset({"false", "0", "no"})

_EXTRA_PROTECTED_PATHS = frozenset({
    "app/services/approval_card_execution.py",
    "app/services/runner_approval_precheck.py",
    "app/services/runner_approval_continuation.py",
    "app/services/runner_review_evidence.py",
    "app/services/code_reviewer.py",
    "app/services/tool_executor.py",
    "app/services/tool_registry.py",
    "app/api/code_review.py",
    "scripts/pipeline-runner.sh",
    "app/services/session_auto_approve_policy.py",
    "app/api/pipeline_runner.py",
    "app/auth.py",
    "scripts/deploy",
    "deploy.sh",
    "docker-compose",
    "migrations/",
    ".env",
})

_HIGH_RISK_PATTERNS = (
    re.compile(r"(?i)\b(?:alter\s+table|drop\s+table|truncate\s+table|delete\s+from)\b"),
    re.compile(r"(?i)\b(?:deploy_safe|systemctl|docker\s+compose|bluegreen)\b"),
    re.compile(r"(?i)\b(?:live_trading|auto_trade|credential_vault|vault_secure_input)\b"),
    re.compile(r"(?i)(?:자격증명|비밀번호|실거래|승인\s*게이트|마이그레이션|스키마\s*변경)"),
)


def compute_diff_sha256(git_diff: str) -> str:
    """Compute the canonical SHA-256 hex digest of the full git diff."""
    return hashlib.sha256((git_diff or "").encode("utf-8")).hexdigest()


def normalize_commit_sha(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if _FULL_SHA_RE.match(normalized) else None


def normalize_diff_sha256(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if _SHA256_RE.match(normalized) else None


def normalize_review_id(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized if _UUID_RE.match(normalized) else None


def parse_changed_files(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def extract_review_evidence(review: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Only the verified database projection supplies binding fields."""
    from app.services.runner_review_evidence import ReviewBinding

    if not isinstance(review, Mapping):
        import asyncpg
        if not isinstance(review, asyncpg.Record):
            return None
        review = dict(review)
    binding = review.get("binding")
    if not isinstance(binding, ReviewBinding):
        return None
    if (review.get("verdict") != "APPROVE" or review.get("needs_retry") is not False
            or "flag_category" not in review or review["flag_category"] is not None
            or "failure_stage" not in review or review["failure_stage"] is not None
            or not review.get("feedback") or normalize_review_id(review.get("id")) != binding.review_id
            or not normalize_review_id(binding.review_id) or not normalize_commit_sha(binding.commit_sha)
            or not normalize_diff_sha256(binding.diff_sha256)):
        return None
    return {
        "review_id": binding.review_id,
        "commit_sha": binding.commit_sha,
        "diff_sha256": binding.diff_sha256,
    }


def _strip_parenthetical_comment(value: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", value.strip()).strip().lower()


def continuation_instruction_check(instruction: str) -> tuple[bool, str]:
    """Require explicit PUSH_ONLY + DEPLOY_POLICY: push_only + AUTO_CONTINUE_PUSH_ONLY: true.

    Explicitly excludes STOP_AT_AWAITING_APPROVAL and any conflicting deploy directives.
    """
    from app.services.approval_card_execution import push_only_instruction

    text = instruction or ""
    if not push_only_instruction(text) or re.search(r"(?im)^\s*DIFF_BODY\s*:\s*withhold\b", text):
        return False, "not_push_only"

    seen: dict[str, list[str]] = {}
    for raw_key, raw_val in _DIRECTIVE_LINE_RE.findall(text):
        key = raw_key.upper()
        val = _strip_parenthetical_comment(raw_val)
        seen.setdefault(key, []).append(val)

    stop_vals = seen.get("STOP_AT_AWAITING_APPROVAL", [])
    if any(val not in _FALSEY_VALUES for val in stop_vals):
        return False, "stop_at_awaiting_approval"

    push_vals = seen.get("PUSH_ONLY", [])
    if not push_vals or any(val != "true" for val in push_vals):
        return False, "missing_push_only_true"

    policy_vals = seen.get("DEPLOY_POLICY", [])
    if not policy_vals or any(val != "push_only" for val in policy_vals):
        return False, "missing_deploy_policy_push_only"

    auto_vals = seen.get("AUTO_CONTINUE_PUSH_ONLY", [])
    if not auto_vals or any(val != "true" for val in auto_vals):
        return False, "missing_auto_continue_push_only"

    return True, "ok"


def is_continuation_protected_path(path_or_blob: str) -> bool:
    from app.services import live_trading_guard

    normalized = (path_or_blob or "").replace("\\", "/").lower()
    if not normalized:
        return False
    if live_trading_guard.is_approval_protected_path(normalized):
        return True
    if live_trading_guard._GUARDED_PATH.search(normalized):
        return True
    return any(marker in normalized for marker in _EXTRA_PROTECTED_PATHS)


def continuation_risk_check(
    instruction: str,
    changed_files: Sequence[str],
    git_diff: str = "",
) -> tuple[bool, str]:
    """Exclude protected paths and high-risk instructions from auto-continuation."""
    from app.services import live_trading_guard

    files = parse_changed_files(changed_files)
    if not files:
        return False, "missing_changed_files"

    for path in files:
        if is_continuation_protected_path(path):
            return False, f"protected_path:{path}"

    text = instruction or ""
    if is_continuation_protected_path(text):
        return False, "protected_path_in_instruction"

    if live_trading_guard._CRITICAL.search(text) or live_trading_guard._CRITICAL.search(git_diff):
        return False, "high_risk_critical"

    for pattern in _HIGH_RISK_PATTERNS:
        if pattern.search(text) or pattern.search(git_diff):
            return False, "high_risk_instruction"

    if git_diff:
        for line in git_diff.splitlines():
            if line.startswith("diff --git ") and is_continuation_protected_path(line):
                return False, "protected_path_in_diff"

    return True, "ok"


def evaluate_auto_continuation_eligibility(
    *,
    job: Mapping[str, Any],
    review: Mapping[str, Any] | None,
) -> tuple[bool, str, dict[str, str] | None]:
    """Evaluate whether a runner job is eligible for bound push-only auto-continuation."""
    job = dict(job)
    job_id = str(job.get("job_id") or "").strip()
    if not _JOB_ID_RE.match(job_id):
        return False, "invalid_job_id", None

    if job.get("status") != "awaiting_approval" or job.get("phase") != "awaiting_approval":
        return False, "not_awaiting_approval", None

    instruction = str(job.get("instruction") or "")
    ok_inst, inst_reason = continuation_instruction_check(instruction)
    if not ok_inst:
        return False, inst_reason, None

    commit_sha = normalize_commit_sha(job.get("commit_hash"))
    if not commit_sha:
        return False, "missing_full_commit_sha", None

    git_diff = str(job.get("git_diff") or "")
    if "diff --git " not in git_diff:
        return False, "missing_git_diff", None
    actual_diff_sha256 = compute_diff_sha256(git_diff)

    changed_files = parse_changed_files(job.get("actual_changed_files"))
    ok_risk, risk_reason = continuation_risk_check(instruction, changed_files, git_diff)
    if not ok_risk:
        return False, risk_reason, None

    evidence = extract_review_evidence(review)
    if not evidence:
        return False, "missing_review_evidence", None

    if evidence["commit_sha"] != commit_sha:
        return False, "review_commit_sha_mismatch", None
    if evidence["diff_sha256"] != actual_diff_sha256:
        return False, "review_diff_sha256_mismatch", None

    binding = review["binding"]
    if (not job.get("tenant_id") or not job.get("chat_session_id") or not job.get("review_request_id")
            or binding.job_id != job_id or binding.tenant_id != str(job.get("tenant_id"))
            or binding.session_id != str(job.get("chat_session_id"))
            or binding.request_id != str(job.get("review_request_id"))
            or binding.instruction_sha256 != compute_diff_sha256(instruction)
            or sorted(binding.files) != sorted(changed_files)):
        return False, "review_scope_mismatch", None

    return True, "eligible", {
        "job_id": job_id,
        "expected_commit_sha": commit_sha,
        "expected_diff_sha256": actual_diff_sha256,
        "review_id": evidence["review_id"],
    }


def build_continuation_card_candidate(
    *,
    job: Mapping[str, Any],
    review: Mapping[str, Any] | None,
    title: str | None = None,
    detail: str | None = None,
) -> dict[str, Any] | None:
    """Build a structured approval-card candidate for the central card path.

    Returns None when the job fails any push-only, risk, protected-path, or
    review-evidence binding check.
    """
    eligible, _reason, bound = evaluate_auto_continuation_eligibility(job=job, review=review)
    if not eligible or not bound:
        return None

    job_id = bound["job_id"]
    commit_sha = bound["expected_commit_sha"]
    diff_hash = bound["expected_diff_sha256"]
    review_id = bound["review_id"]
    return {
        "title": title or f"Push-only 후속 승인: {job_id}",
        "detail": detail or f"{job_id} 검수 통과 후보({commit_sha[:12]}) push-only 승인",
        "tool": "pipeline_runner_approve",
        "risk": "low",
        "tool_input": {
            "job_id": job_id,
            "action": "approve",
            "expected_commit_sha": commit_sha,
            "expected_diff_sha256": diff_hash,
            "review_id": review_id,
        },
        "runner_approval": {
            "job_id": job_id,
            "push_only": True,
            "auto_continue": True,
            "expected_commit_sha": commit_sha,
            "expected_diff_sha256": diff_hash,
            "review_id": review_id,
        },
    }
