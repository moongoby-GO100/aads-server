"""RUNNER_HOST_REQUIRED 는 러너가 읽지 않으므로 제출 응답에서 효과가 없다고 알린다."""
from pathlib import Path

import pytest

from app.api import pipeline_runner as runner
from app.services.document_refs import with_rdoc_block
from app.services.tool_executor import ToolExecutor
from tests.unit import test_runner_instruction_worktree_lint as lint

CONTEXT, SESSION_ID = lint.CONTEXT, lint.SESSION_ID
inserts, submit = lint.inserts, lint.submit
queue = lint.queue  # 제출 경로 fixture 재사용

ROOT = Path(__file__).resolve().parents[2]
CODE = "runner.host_required_ignored"
PINNED = "TARGET: /root/aads/aads-server\nRUNNER_HOST_REQUIRED: contabo116\n작업 설명"
CLEAN = "RUNNER_HOST_REQUIRED 줄은 쓰지 않는다"


@pytest.mark.parametrize("line", [
    "RUNNER_HOST_REQUIRED: contabo116", "RUNNER_HOST_REQUIRED:contabo92", "  RUNNER_HOST_REQUIRED : contabo42",
    "- RUNNER_HOST_REQUIRED: contabo92", "RUNNER_HOST_REQUIRED:", "`RUNNER_HOST_REQUIRED: contabo92`",
])
def test_directive_line_warns(line):
    warning = runner._runner_host_warning(f"TITLE: 예시\n{line}\n본문")
    assert warning["code"] == CODE
    assert "효과가 없습니다" in warning["message"]


@pytest.mark.parametrize("instruction", [
    "", "설명만 있습니다", CLEAN, "지시서에 RUNNER_HOST_REQUIRED: contabo116 을 적은 작업 4건을 조사한다",
    "> RUNNER_HOST_REQUIRED: contabo116", "MY_RUNNER_HOST_REQUIRED: contabo116", "RUNNER_HOST: contabo116",
])
def test_mention_does_not_warn(instruction):
    assert runner._runner_host_warning(instruction) is None


def test_runner_still_ignores_the_directive():
    """러너가 이 줄을 처리하게 되면 경고가 거짓이 된다. 그때는 경고와 이 시험을 함께 고친다."""
    assert "RUNNER_HOST_REQUIRED" not in (ROOT / "scripts/pipeline-runner.sh").read_text(encoding="utf-8")


async def test_single_warning_preserves_instruction_and_hash(queue):
    result = await submit("AADS", PINNED)
    assert result["status"] == "queued"
    assert result["runner_host_warning"]["code"] == CODE
    [(job_id, project, stored, instruction_hash, *rest)] = inserts(queue)
    assert stored == with_rdoc_block(PINNED, job_id)
    assert instruction_hash == runner._compute_instruction_hash(project, PINNED)


async def test_single_omits_warning(queue):
    assert "runner_host_warning" not in await submit("AADS", CLEAN)


async def test_batch_warns_only_the_matching_job(queue):
    req = runner.BatchSubmitRequest(project="AADS", session_id=SESSION_ID, jobs=[
        {"key": "pinned", "instruction": PINNED + "\n`pytest tests/unit/test_example.py` 실행"},
        {"key": "clean", "instruction": CLEAN},
    ])
    pinned, clean = (await runner.submit_batch(req, CONTEXT))["jobs"]
    assert pinned["runner_host_warning"]["code"] == CODE
    assert pinned["self_verify_warning"]
    assert "runner_host_warning" not in clean


@pytest.mark.parametrize("instruction,has_warning", [(PINNED, True), (CLEAN, False)])
async def test_tool_fallback_warning_and_storage(queue, instruction, has_warning):
    result = await ToolExecutor()._pipeline_runner_submit_db_fallback({
        "project": "AADS", "session_id": SESSION_ID, "instruction": instruction,
        "_mockup_gate_checked": True,
    }, "http_401")
    assert ("runner_host_warning" in result) is has_warning
    [(job_id, project, stored, *rest)] = inserts(queue)
    assert stored == instruction
