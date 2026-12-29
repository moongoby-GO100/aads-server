import os
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api import pipeline_runner as runner
from app.core import db_pool


SESSION = "11111111-1111-1111-1111-111111111111"
SERVER = "/root/aads/aads-server"
DASHBOARD = "/root/aads/aads-dashboard"
CASES = [
    ("AADS", "no target; see /root/aads/aads-dashboard", True),
    ("AADS", f"TARGET: {SERVER}", True),
    ("AADS", f" \tTARGET \t:  {DASHBOARD} \t", True),
    ("AADS", f"TARGET_FILES: app/main.py\nTARGET: {SERVER}", True),
    ("AADS", f"TARGET: {SERVER}\nTARGET: {SERVER}", False),
    ("AADS", f"TARGET: {SERVER}\nTARGET: {DASHBOARD}", False),
    ("AADS", "TARGET: /root/aads/unknown", False),
    ("AADS", f"TARGET: {SERVER}-other", False),
    ("AADS", f"TARGET: {SERVER}, {DASHBOARD}", False),
    ("AADS", "TARGET:", False),
    ("AADS", f"# TARGET: {SERVER}\n본문 {DASHBOARD}", True),
    ("KIS", "TARGET: unknown\nTARGET: other", True),
]

# Each case is compared with the isolated production shell function.
for space in ("\u3000", "\u2003"):
    CASES.extend([
        ("AADS", f"{space}TARGET: /invalid-secret", False),
        ("AADS", f"TARGET: {SERVER}\n{space}TARGET: {SERVER}", False),
        ("AADS", f"TARGET{space}: /invalid-secret", False),
        ("AADS", f"TARGET:{space}{SERVER}{space}", True),
    ])
for nonspace in ("\u00a0", "\u2007", "\u202f"):
    CASES.extend([
        ("AADS", f"{nonspace}TARGET: /invalid-secret", True),
        ("AADS", f"TARGET{nonspace}: /invalid-secret", True),
        ("AADS", f"TARGET: {nonspace}{SERVER}", False),
    ])
CASES.extend([
    ("AADS", f"TARGET: {SERVER}\u2028TARGET: /invalid-secret", False),
    ("AADS", f"TARGET: {SERVER}\nTARGET: /invalid-secret", False),
    ("AADS", f"ignored\u2028TARGET: /invalid-secret", True),
    ("AADS", "ignored\nTARGET: /invalid-secret", False),
])


def shell_accepts(project, instruction):
    source = (Path(__file__).resolve().parents[2] / "scripts/pipeline-runner.sh").read_text()
    function = source.split("aads_instruction_target() {", 1)[1].split("\n}\n", 1)[0]
    result = subprocess.run(
        ["bash", "-c", "aads_instruction_target() {" + function + "\n}\naads_instruction_target \"$1\" \"$2\"", "test", project, instruction],
        capture_output=True, text=True, check=False, env={**os.environ, "LC_ALL": "C.UTF-8"},
    )
    return result.returncode == 0


@pytest.mark.parametrize("project,instruction,accepted", CASES)
def test_shell_rule_matches_precheck(project, instruction, accepted):
    assert shell_accepts(project, instruction) is accepted
    if accepted:
        runner._validate_aads_target(project, instruction)
    else:
        with pytest.raises(HTTPException) as exc:
            runner._validate_aads_target(project, instruction)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "invalid_aads_target"
        assert instruction not in str(exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("bad", [
    f"secret-marker\nTARGET: {SERVER}\nTARGET: {SERVER}",
    "secret-marker\n\u3000TARGET: /invalid-secret",
])
async def test_invalid_submission_has_no_db_access(monkeypatch, batch, bad):
    calls = []
    def unexpected_pool():
        calls.append("db")
        pytest.fail("get_pool called before target rejection")
    monkeypatch.setattr(db_pool, "get_pool", unexpected_pool)
    context = {"tenant": {"id": SESSION}}
    with pytest.raises(HTTPException) as exc:
        if batch:
            req = runner.BatchSubmitRequest(project="AADS", session_id=SESSION, jobs=[
                {"key": "valid", "instruction": "safe"},
                {"key": "bad-item", "instruction": bad},
            ])
            await runner.submit_batch(req, context)
        else:
            req = runner.JobSubmitRequest(project="AADS", session_id=SESSION, instruction=bad)
            await runner.submit_runner_job(req, context)
    assert calls == []
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "invalid_aads_target"
    assert "secret-marker" not in str(exc.value.detail)
    assert "/invalid-secret" not in str(exc.value.detail)
    if batch:
        assert exc.value.detail["key"] == "bad-item"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_valid_submission_reaches_existing_pool_path(monkeypatch, batch):
    class ReachedPool(Exception):
        pass

    def reached_pool():
        raise ReachedPool

    monkeypatch.setattr(db_pool, "get_pool", reached_pool)
    context = {"tenant": {"id": SESSION}}
    with pytest.raises(ReachedPool):
        if batch:
            req = runner.BatchSubmitRequest(project="AADS", session_id=SESSION, jobs=[
                {"key": "valid", "instruction": f"TARGET: {DASHBOARD}"},
            ])
            await runner.submit_batch(req, context)
        else:
            req = runner.JobSubmitRequest(project="AADS", session_id=SESSION, instruction=f"TARGET: {SERVER}")
            await runner.submit_runner_job(req, context)
