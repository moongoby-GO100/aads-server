import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

_spec = importlib.util.spec_from_file_location(
    "code_reviewer_verdict_test", Path(__file__).resolve().parents[2] / "app/services/code_reviewer.py"
)
reviewer = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = reviewer
_spec.loader.exec_module(reviewer)


DIFF = (
    "diff --git a/a.py b/a.py\nindex 1111111..2222222 100644\n"
    "--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n print('a')\n+print('b')\n"
)


def _response(verdict, score, needs_retry=True, issues=None):
    return json.dumps({
        "verdict": verdict,
        **{field: score for field in reviewer._REVIEW_SCORE_FIELDS},
        "needs_retry": needs_retry,
        "issues": issues or [],
        "summary": "reviewed",
    })


def _run(response, *, truncated=False):
    async def run():
        save = AsyncMock()
        with patch.object(reviewer, "_get_review_models", new=AsyncMock(return_value=["codex:gpt-5.6-luna"])), \
             patch.object(reviewer, "_job_review_context", new=AsyncMock(return_value={})), \
             patch.object(reviewer, "_call_review_model", new=AsyncMock(return_value=response)), \
             patch.object(reviewer, "_save_review_result", new=save):
            result = await reviewer.review_code_diff(
                project="AADS", job_id="runner-verdict-test", diff=DIFF,
                instruction="test", diff_truncated=truncated,
            )
        assert save.await_args.kwargs["verdict"] is result
        return result
    return asyncio.run(run())


@pytest.mark.parametrize(
    "model,score,expected,score_verdict,retry",
    [
        ("APPROVE", 0.85, "APPROVE", "APPROVE", False),
        ("REQUEST_CHANGES", 0.78, "REQUEST_CHANGES", "APPROVE", True),
        ("FLAG", 0.9, "FLAG", "APPROVE", True),
        ("APPROVE", 0.5, "REQUEST_CHANGES", "REQUEST_CHANGES", True),
        ("REQUEST_CHANGES", 0.2, "FLAG", "FLAG", True),
    ],
)
def test_stricter_verdict_is_saved(model, score, expected, score_verdict, retry):
    result = _run(_response(model, score))
    assert result.verdict == expected
    assert result.score == pytest.approx(score)
    assert result.needs_retry is retry
    assert result.feedback["needs_retry"] is retry
    if model != score_verdict:
        assert result.feedback["model_verdict"] == model
        assert result.feedback["score_verdict"] == score_verdict
    else:
        assert "model_verdict" not in result.feedback
        assert "score_verdict" not in result.feedback


@pytest.mark.parametrize("response,category", [
    ("", "REVIEW_MODEL_NO_RESPONSE"),
    ("not json", "REVIEW_PARSER_FAILURE"),
])
def test_failure_paths_keep_retry(response, category):
    result = _run(response)
    assert result.verdict == "FLAG"
    assert result.flag_category == category
    assert result.needs_retry is True


def test_truncation_only_rejection_after_strict_verdict_selection():
    result = _run(_response(
        "REQUEST_CHANGES", 0.9,
        issues=[{"basis": "omitted_region", "text": "Cannot inspect omitted code"}],
    ), truncated=True)
    assert result.verdict == "FLAG"
    assert result.flag_category == "REVIEW_DIFF_TRUNCATED"
    assert result.needs_retry is False
    assert result.feedback["model_verdict"] == "REQUEST_CHANGES"
    assert result.feedback["score_verdict"] == "APPROVE"
