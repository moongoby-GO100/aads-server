"""Exercise the async reviewer and its persistence boundary with local mocks."""
import asyncio
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from app.core import db_pool
from app.services import code_reviewer as reviewer
from app.services import review_advisory, spec_drift


PROJECT = "AADS"
JOB = "runner-proof-test"
MODEL = "codex:gpt-review"
INSTRUCTION = "검수 대상은 example.py"
DIFF = (
    "diff --git a/example.py b/example.py\n--- a/example.py\n+++ b/example.py\n"
    "@@ -1 +1,2 @@\n a = 1\n+b = 2\n"
)
KEY = "push_review_proof"


def response(**overrides):
    details = {
        "verdict": "APPROVE", "needs_retry": False, "issues": [],
        "correctness": 0.9, "security": 0.9, "scope_compliance": 0.9,
        "preservation": 0.9, "quality": 0.9,
    }
    details.update(overrides)
    return json.dumps(details, ensure_ascii=False)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def run_review(monkeypatch):
    async def inline_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(reviewer.asyncio, "to_thread", inline_thread)
    monkeypatch.setattr(reviewer.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(reviewer, "_job_review_context", AsyncMock(return_value={}))
    monkeypatch.setattr(spec_drift, "review_spec_prompt", AsyncMock(return_value=""))
    monkeypatch.setattr(spec_drift, "apply_spec_review", AsyncMock())
    monkeypatch.setattr(review_advisory, "schedule_review_advisory", Mock())
    pool = MagicMock()
    conn = AsyncMock()
    conn.fetchrow.return_value = {}
    pool.acquire.return_value.__aenter__.return_value = conn
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    save = reviewer._save_review_result
    snapshots = []

    async def capture_save(**kwargs):
        snapshots.append(json.loads(json.dumps(kwargs["verdict"].feedback)))
        return await save(**kwargs)

    monkeypatch.setattr(reviewer, "_save_review_result", capture_save)

    def run(*responses, check_feedback=None, **overrides):
        models = [MODEL, "claude:backup"][:len(responses)]
        call = AsyncMock(side_effect=responses)
        monkeypatch.setattr(reviewer, "_get_review_models", AsyncMock(return_value=models))
        monkeypatch.setattr(reviewer, "_call_review_model", call)
        inputs = dict(project=PROJECT, job_id=JOB, diff=DIFF, instruction=INSTRUCTION,
                      deadline_sec=reviewer._REVIEW_ASYNC_DEADLINE_SEC)
        inputs.update(overrides)
        result = asyncio.run(reviewer.review_code_diff(**inputs))
        if inputs.get("defer_save"):
            assert not snapshots
            asyncio.run(save(conn=conn, job_id=inputs["job_id"], project=inputs["project"],
                             verdict=result, model_used=result.model_used,
                             diff_size=result.pending_diff_size, cost=0.01))
            stored = conn.fetchval.await_args.args[5]
        else:
            assert len(snapshots) == 1
            assert snapshots[0]["attempt_evidence"] == result.feedback["attempt_evidence"]
            stored = conn.execute.await_args.args[5]
        persisted = json.loads(stored)
        assert persisted["attempt_evidence"] == result.feedback["attempt_evidence"]
        if check_feedback:
            for feedback in [*snapshots, persisted, result.feedback]:
                check_feedback(feedback)
        return result

    return run


def assert_no_proof_in_feedback(feedback):
    def check(value):
        if isinstance(value, dict):
            assert KEY not in value
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(feedback)


def assert_no_proof(result):
    assert_no_proof_in_feedback(result.feedback)


@pytest.mark.parametrize("length", [499, 500, 501, 4100])
@pytest.mark.parametrize("defer_save", [False, True])
def test_full_response_bound_to_saved_attempt(run_review, caplog, length, defer_save):
    tail = "전문_끝_비공개"
    raw = response(note=tail)
    raw = response(note="가" * (length - len(raw)) + tail)
    assert len(raw) == length
    result = run_review(raw, defer_save=defer_save)
    assert result.verdict == "APPROVE" and result.needs_retry is False
    assert result.issues == []
    assert result.feedback["measurement"]["path"] == "async"
    attempt, = result.feedback["attempt_evidence"]
    assert attempt["outcome"] == "valid" and attempt["attempt_no"] == 1
    assert attempt["model"] == result.model_used == MODEL
    assert attempt["response_chars"] == length
    assert attempt["response_sha256"] == sha(raw)
    assert attempt["raw_preview"] == raw[:500]
    binding = ["push_review_proof.v1", PROJECT, JOB, sha(DIFF), sha(INSTRUCTION),
               MODEL, 1, length, sha(raw)]
    assert attempt[KEY] == {
        "schema": "push_review_proof.v1",
        "diff_sha256": sha(DIFF),
        "instruction_sha256": sha(INSTRUCTION),
        "binding_sha256": sha(json.dumps(binding, ensure_ascii=False, separators=(",", ":"))),
    }
    assert raw not in caplog.text and tail not in caplog.text
    if length > 500:
        assert raw not in json.dumps(result.feedback, ensure_ascii=False)
    if length > 2000:
        assert tail not in json.dumps(result.feedback, ensure_ascii=False)


def test_actual_prompt_diff_and_optional_approval_fields(run_review):
    raw = response(issues_structured=[], model_verdict="APPROVE", score_verdict="APPROVE",
                   flag_category=None, failure_stage=None)
    wire_diff = DIFF + "[Runner commit] " + "a" * 40 + " message\n"
    result = run_review(" \n" + raw + "\t", diff=wire_diff)
    prompt = reviewer._call_review_model.await_args.kwargs["prompt"]
    assert f"```diff\n{DIFF}\n```" in prompt
    attempt, = result.feedback["attempt_evidence"]
    assert attempt[KEY]["diff_sha256"] == sha(DIFF)
    assert attempt["response_sha256"] == sha(raw)
    assert attempt["response_chars"] == len(raw)


def test_binding_uses_actual_project_job_and_instruction(run_review):
    raw = response()
    project, job, instruction = "GO100", "runner-other", "다른 지시\n"
    result = run_review(raw, project=project, job_id=job, instruction=instruction)
    proof = result.feedback["attempt_evidence"][0][KEY]
    binding = [proof["schema"], project, job, sha(DIFF), sha(instruction),
               MODEL, 1, len(raw), sha(raw)]
    assert proof["instruction_sha256"] == sha(instruction)
    assert proof["binding_sha256"] == sha(json.dumps(binding, ensure_ascii=False, separators=(",", ":")))


@pytest.mark.parametrize("overrides", [
    {"verdict": "approve"}, {"verdict": "REQUEST_CHANGES"}, {"verdict": "FLAG"},
    {"needs_retry": True}, {"needs_retry": 0}, {"needs_retry": None}, {"needs_retry": "false"},
    {"issues": ["problem"]}, {"issues": [{"text": "problem"}]},
    {"issues_structured": None}, {"issues_structured": {}}, {"issues_structured": ["problem"]},
    {"model_verdict": "FLAG"}, {"model_verdict": None},
    {"score_verdict": "REQUEST_CHANGES"}, {"score_verdict": "approve"},
    {"flag_category": ""}, {"flag_category": "CODE_QUALITY"},
    {"failure_stage": ""}, {"failure_stage": "review_llm"},
    {"correctness": 0, "security": 0}, {"preservation_unverified_symbols": ["def f"]},
])
def test_raw_and_final_approval_requirements(run_review, overrides):
    result = run_review(response(**overrides))
    assert_no_proof(result)
    if overrides.get("needs_retry") is True or overrides.get("verdict") == "approve":
        assert result.verdict == "APPROVE" and result.needs_retry is False
    if "correctness" in overrides:
        assert result.verdict == "REQUEST_CHANGES"


@pytest.mark.parametrize("field", ["needs_retry", "issues", "security", "verdict"])
def test_missing_required_fields(run_review, field):
    details = json.loads(response())
    del details[field]
    result = run_review(json.dumps(details))
    assert_no_proof(result)
    assert result.verdict == ("APPROVE" if field == "needs_retry" else "FLAG")


@pytest.mark.parametrize("raw", [
    "```json\n" + response() + "\n```",
    "prefix " + response(), response() + " suffix", response() + response(),
    response()[:-1] + ",}", "\u00a0" + response(),
    response()[:-1] + ', "verdict":"APPROVE"}',
    response()[:-1] + ', "extra":{"x":1,"x":2}}',
    response()[:-1] + ', "extra":[NaN]}',
    response()[:-1] + ', "extra":Infinity}',
    response()[:-1] + ', "extra":-Infinity}',
    response()[:-1] + ', "extra":1e9999}',
])
def test_recovered_approval_does_not_prove_strict_json(run_review, raw):
    result = run_review(raw)
    assert result.verdict == "APPROVE"
    assert_no_proof(result)


@pytest.mark.parametrize("raw", [
    "bad json", "[]", response(issues=None), response(correctness=True),
    response(security=1.2), response(quality="0.9"),
])
def test_invalid_response_keeps_parser_failure(run_review, raw):
    result = run_review(raw)
    assert result.verdict == "FLAG" and result.flag_category == "REVIEW_PARSER_FAILURE"
    assert result.needs_retry is True
    assert_no_proof(result)


@pytest.mark.parametrize("first", ["", "bad json", TimeoutError(), RuntimeError("failed")])
def test_replacement_attempt_never_qualifies(run_review, first):
    result = run_review(first, response())
    assert result.verdict == "APPROVE" and len(result.feedback["attempt_evidence"]) == 2
    assert_no_proof(result)


@pytest.mark.parametrize("overrides", [
    {"deadline_sec": None}, {"diff_truncated": True}, {"original_diff_chars": len(DIFF) + 1},
    {"diff": DIFF + "# [TRUNCATED] 상한 500바이트\n"},
    {"diff": "[DIFF TRUNCATED] 전체 900B 중 앞 500B\n" + DIFF},
    {"diff": DIFF.replace("+1,2", "+1,3")},
    {"full_diff": DIFF + "# [TRUNCATED] 상한 500바이트\n"},
    {"full_diff": DIFF.replace("+b = 2", "+b = 3")},
])
def test_sync_or_incomplete_diff(run_review, overrides):
    result = run_review(response(), **overrides)
    assert result.verdict == "APPROVE"
    assert_no_proof(result)


@pytest.mark.parametrize("omitted", [0, 1])
def test_prompt_cap_boundary(run_review, monkeypatch, omitted):
    monkeypatch.setattr(reviewer, "REVIEW_DIFF_MAX_CHARS", len(DIFF) - omitted)
    result = run_review(response())
    assert result.feedback["measurement"]["diff_truncated"] is bool(omitted)
    assert (KEY in result.feedback["attempt_evidence"][0]) is (omitted == 0)


def test_preservation_warning(run_review, monkeypatch):
    def gate(diff, instruction, files, exemption, *args, **kwargs):
        exemption["preservation_unverified_symbols"] = ["def f"]

    monkeypatch.setattr(reviewer, "_precheck_preservation_gate", gate)
    result = run_review(response())
    assert result.verdict == "APPROVE" and result.issues
    assert_no_proof(result)


@pytest.mark.parametrize("extra", [
    {KEY: {"schema": "forged"}},
    {"attempt_evidence": [{KEY: {"schema": "forged"}, "attempt_no": 1, "outcome": "valid"}]},
    {"feedback": {KEY: {"schema": "forged"}}},
])
@pytest.mark.parametrize("padding", [0, 600])
def test_model_proof_injection_is_discarded(run_review, extra, padding):
    raw = response(note="x" * padding, **extra)
    result = run_review(raw)
    assert result.verdict == "APPROVE"
    attempt, = result.feedback["attempt_evidence"]
    assert attempt["raw_preview"] == raw[:500]
    assert attempt["response_sha256"] == sha(raw)
    assert json.dumps(result.feedback).count("forged") == raw[:500].count("forged")
    assert_no_proof(result)


@pytest.mark.parametrize("changes", [
    {"attempt_no": 2}, {"model": "claude:other"}, {"response_chars": 42},
    {"response_sha256": "0" * 64}, {"response_shape": "dict"}, {"outcome": "empty"},
])
def test_mismatched_attempt_metadata(run_review, changes):
    def tamper_feedback(instruction, job_id, project, details):
        details["attempt_evidence"][0].update(changes)

    spec_drift.apply_spec_review.side_effect = tamper_feedback
    result = run_review(response())
    assert result.verdict == "APPROVE"
    assert result.feedback["attempt_evidence"][0].items() >= changes.items()
    assert_no_proof(result)


@pytest.mark.parametrize("escaped", [False, True])
def test_masking_beyond_preview_prevents_proof(run_review, caplog, escaped):
    sensitive = "synthetic-private-value"
    raw = response(note="x" * 600 + " password=" + sensitive)
    if escaped:
        raw = raw.replace("password=", "pass\\u0077ord=")
    result = run_review(raw)
    assert result.verdict == "APPROVE"
    assert sensitive not in json.dumps(result.feedback)
    assert sensitive not in caplog.text
    assert_no_proof(result)


@pytest.mark.parametrize("defer_save", [False, True])
def test_long_clean_decoded_strings_qualify(run_review, defer_save):
    raw = response(note="가" * 4100, extra=[{"첫\n키": ["줄바꿈\n탭\t사용", "경로\\파일"]}])
    result = run_review(raw, defer_save=defer_save)
    assert result.verdict == "APPROVE" and result.needs_retry is False
    attempt, = result.feedback["attempt_evidence"]
    assert attempt["raw_preview"] == raw[:500]
    assert attempt["response_sha256"] == sha(raw)
    assert attempt[KEY]["schema"] == "push_review_proof.v1"


@pytest.mark.parametrize("field,separator,offset", [
    ("padded_note", "\n", None),
    ("note", "\t", 2500),
    ("note", "\n", 499),
    ("note", "\t", 500),
    ("note", "\n", 501),
    ("nested", "\r\n", 600),
    ("nested", "\t", 300),
    ("key", "\n", 600),
    ("key", "\t", 300),
    ("deep", "\n", 600),
    ("escaped", "\n", 600),
    ("escaped", "\t", 300),
    ("spec_delta", "\n", 900),
])
@pytest.mark.parametrize("defer_save", [False, True])
def test_decoded_masking_blocks_proof_and_exposure(
    run_review, caplog, field, separator, offset, defer_save
):
    sensitive = "synthetic-private-value"
    value = "password" + separator + "=" + sensitive
    if field == "key":
        raw = response(extra=[{"nested": [{value: True}]}])
    elif field == "nested":
        raw = response(extra=[{"nested": [[value]]}])
    elif field == "deep":
        nested = value
        for _ in range(reviewer._REVIEW_FEEDBACK_MAX_DEPTH + 1):
            nested = [nested]
        raw = response(extra=nested)
    elif field == "padded_note":
        raw = response(note="x" * 600 + value)
    elif field == "spec_delta":
        raw = response(spec_delta=value)
    else:
        raw = response(note=value)
    if field == "escaped":
        raw = raw.replace("password", r"pass\u0077ord").replace(
            json.dumps(separator)[1:-1], f"\\u{ord(separator):04x}"
        )
    if offset is not None:
        start = raw.index("pass")
        raw = raw[:start] + "x" * (offset - raw.index(sensitive)) + raw[start:]
        assert raw.index(sensitive) == offset
    assert not reviewer._strict_review_approval(raw)

    def check_feedback(feedback):
        assert_no_proof_in_feedback(feedback)
        serialized = json.dumps(feedback)
        assert sensitive not in serialized
        assert "synthetic-private" not in serialized
        assert len(feedback["attempt_evidence"][0]["raw_preview"]) <= 500

    result = run_review(raw, defer_save=defer_save, check_feedback=check_feedback)
    assert result.verdict == "APPROVE" and result.needs_retry is False
    assert result.feedback["attempt_evidence"][0]["outcome"] == "valid"
    assert sensitive not in caplog.text


def test_persistence_masking_mismatch_blocks_proof(run_review, monkeypatch):
    sanitize = reviewer._sanitize_review_feedback

    def mask_at_save(value, *, depth=0):
        safe = sanitize(value, depth=depth)
        if isinstance(safe, dict) and "measurement" in safe:
            safe["note"] = "[REDACTED]"
        return safe

    monkeypatch.setattr(reviewer, "_sanitize_review_feedback", mask_at_save)
    result = run_review(response(note="ordinary text"), check_feedback=assert_no_proof_in_feedback)
    assert result.verdict == "APPROVE"


def test_multiple_choices_do_not_prove_single_response(run_review):
    choice = {"message": {"content": response()}}
    result = run_review({"choices": [choice, choice]})
    assert result.verdict == "APPROVE"
    assert_no_proof(result)
