"""재시도 링크 제출 시 지시서와 인자의 마일스톤을 함께 판정한다."""
import asyncio

import pytest

from app.services import goal_submit_gate as gate

GOAL = "11111111-1111-4111-8111-111111111111"
MILESTONE = "55555555-5555-4555-8555-555555555551"


def evaluate(instruction, milestone_id=None):
    return asyncio.run(gate.evaluate_submit_goal_pair(
        instruction=instruction, goal_id=None, milestone_id=milestone_id,
        tenant_id=GOAL, session_id=None, project="AADS",
    ))


@pytest.fixture
def milestone_lookup(monkeypatch):
    async def fetch(milestone_id, tenant_id):
        assert milestone_id == MILESTONE
        return {"milestone_id": milestone_id, "goal_id": GOAL, "paused_at": None}

    monkeypatch.setattr(gate, "_fetch_milestone", fetch)


@pytest.mark.parametrize("instruction", [
    "RETRY_OF_LINK: runner-12345678",
    "RETRY_OF_LINK: runner-12345678\nMILESTONE_ID:   ",
])
def test_retry_without_milestone_is_rejected(instruction):
    verdict = evaluate(instruction)
    assert not verdict.allowed
    assert verdict.code == "runner.retry_of_link_without_milestone"
    assert "REWORK_OF" in verdict.message


def test_retry_with_milestone_argument_passes(milestone_lookup):
    verdict = evaluate("RETRY_OF_LINK: runner-12345678", milestone_id=MILESTONE)
    assert verdict.allowed and verdict.milestone_id == MILESTONE


def test_retry_with_milestone_line_passes(milestone_lookup):
    verdict = evaluate(f"RETRY_OF_LINK: runner-12345678\nMILESTONE_ID: {MILESTONE}")
    assert verdict.allowed and verdict.milestone_id == MILESTONE


@pytest.mark.parametrize("instruction", [
    "REWORK_OF: runner-12345678",
    "본문에서 RETRY_OF_LINK: runner-12345678 언급",
    "RETRY_OF_LINK: runner-12345678 추가 텍스트",
])
def test_non_retry_marker_passes(instruction):
    assert evaluate(instruction).allowed


def test_conflicting_goal_retains_existing_conflict_error():
    verdict = asyncio.run(gate.evaluate_submit_goal_pair(
        instruction=f"RETRY_OF_LINK: runner-12345678\nGOAL_ID: {GOAL}\nMILESTONE_ID: {MILESTONE}",
        goal_id="22222222-2222-4222-8222-222222222222", milestone_id=None,
        tenant_id=GOAL, session_id=None, project="AADS",
    ))
    assert verdict.code == "goal.id_conflict_on_submit"
