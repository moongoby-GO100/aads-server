import re
import subprocess
from pathlib import Path

import pytest

from app.api import pipeline_runner as runner
from app.services.document_refs import with_rdoc_block
from app.services.tool_executor import ToolExecutor
from tests.unit import test_runner_instruction_worktree_lint as lint

CONTEXT, GUIDANCE, SESSION_ID = lint.CONTEXT, lint.GUIDANCE, lint.SESSION_ID
inserts, submit = lint.inserts, lint.submit
queue = lint.queue  # 제출 경로 fixture 재사용

ROOT = Path(__file__).resolve().parents[2]
CODE = "runner.self_verify_section_missing"
COMMAND = "작업 후 `pytest tests/unit/test_example.py` 실행"


@pytest.mark.parametrize("header,recognized", [
    ("## 검증", True), ("## 검증 명령 (필수)", True),
    ("### 검증 명령", True), ("검증 명령:", True),
    ("검증 명령 (목록):", True), ("[검증]", False),
    ("## 시험", False), ("## 자체 검증", False),
    # 러너는 제목 줄 앞에 목록 기호나 공백이 있으면 인식하지 않는다(목록은 제목 아래 명령 줄에만 쓴다).
    ("- 검증 명령:", False), (" ## 검증", False), ("#### 검증", False), ("## 검증 기준", False),
])
def test_headers_match_runner_extractor(header, recognized, tmp_path):
    script = (ROOT / "scripts/pipeline-runner.sh").read_text(encoding="utf-8")
    function = re.search(r"^self_verify_extract\(\) \{\n.*?^\}", script, re.M | re.S)[0]
    instruction = f"{header}\n- `pytest tests/unit/test_example.py`\n"
    result = subprocess.run(
        ["bash", "-c", function + "\nself_verify_extract \"$1\"", "bash", str(tmp_path)],
        input=instruction, text=True, capture_output=True, check=True,
    )
    no_section = result.stdout.startswith("no_section\t")
    assert no_section is (not recognized)
    assert (runner._self_verify_section_warning(instruction) is None) is not no_section


@pytest.mark.parametrize("command", [
    "bash scripts/run_unit_tests.sh", "scripts/run_unit_tests.sh", "pytest",
    "python -m pytest", "python3 -m pytest", "npx vitest run", "npm test",
    "npm run test", "npx tsc", "tsc", "ruff check",
])
def test_supported_commands_warn(command):
    assert runner._self_verify_section_warning(f"실행: `{command} tests/example`")["code"] == CODE


@pytest.mark.parametrize("instruction", ["설명만 있습니다", "NO_SELF_VERIFY\n`pytest tests/x`", "## 검증\n`pytest tests/x`"])
def test_no_warning(instruction):
    assert runner._self_verify_section_warning(instruction) is None


async def test_single_warning_preserves_instruction_and_hash(queue):
    result = await submit("AADS", COMMAND)
    assert result["self_verify_warning"]["code"] == CODE
    [(job_id, project, stored, instruction_hash, *rest)] = inserts(queue)
    assert stored == with_rdoc_block(COMMAND, job_id)
    assert instruction_hash == runner._compute_instruction_hash(project, COMMAND)


async def test_single_omits_warning(queue):
    assert "self_verify_warning" not in await submit("AADS", "시험 없음")


async def test_batch_warning_and_existing_warning(queue):
    instruction = COMMAND + "\n`git worktree add /tmp/base HEAD` 실행하세요."
    req = runner.BatchSubmitRequest(project="AADS", session_id=SESSION_ID, jobs=[
        {"key": "warning", "instruction": instruction},
        {"key": "clean", "instruction": "시험 없음"},
    ])
    result = await runner.submit_batch(req, CONTEXT)
    warning, clean = result["jobs"]
    assert warning["self_verify_warning"]["code"] == CODE
    assert warning["instruction_warning"]
    assert "self_verify_warning" not in clean
    rows = inserts(queue)
    assert rows[0][2] == GUIDANCE + with_rdoc_block(instruction, warning["job_id"])
    assert rows[0][3] == runner._compute_instruction_hash("AADS", instruction)


@pytest.mark.parametrize("instruction,has_warning", [(COMMAND, True), ("시험 없음", False)])
async def test_tool_fallback_warning_and_storage(queue, instruction, has_warning):
    result = await ToolExecutor()._pipeline_runner_submit_db_fallback({
        "project": "AADS", "session_id": SESSION_ID, "instruction": instruction,
        "_mockup_gate_checked": True,
    }, "http_401")
    assert ("self_verify_warning" in result) is has_warning
    if has_warning:
        assert result["self_verify_warning"]["code"] == CODE
    [(job_id, project, stored, instruction_hash, *rest)] = inserts(queue)
    assert stored == instruction
    assert instruction_hash == runner._compute_instruction_hash(project, instruction)
