from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException
import pytest

from app.services import goal_workflow_approval as workflow
from app.services.goal_work_hierarchy import ActorScope

TENANT, ITEM, AUTHOR, VERIFIER = map(str, (uuid4(), uuid4(), uuid4(), uuid4()))
ACTOR = ActorScope(TENANT, AUTHOR, "lead", "AADS", "project")


def item(status):
    return {"id": ITEM, "status": status, "project": "AADS", "version": 2,
            "created_by": AUTHOR, "assignment_id": None, "acceptance_criteria": ["1", "2"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "in_progress", "review"])
async def test_draft_submission_and_auto_close_require_completed_milestone(status):
    conn = AsyncMock()
    conn.fetchval.return_value = status
    conn.fetchrow.return_value = item("draft")
    with pytest.raises(HTTPException) as exc:
        await workflow.submit_review(conn, tenant_id=TENANT, item_id=ITEM, actor=ACTOR)
    assert exc.value.detail["code"] == "invalid_review_transition"
    assert await workflow.auto_close_review(conn, tenant_id=TENANT, item=item("in_review"),
                                            milestone_status=status) is None
    assert conn.fetchrow.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_completed_milestone_allows_draft_submission_only_with_evidence(missing):
    conn = AsyncMock()
    conn.fetchval.side_effect = ["completed", missing, False]
    conn.fetchrow.side_effect = [item("draft"), item("in_review"), {"evidence_count": 1, "verifier": None}]
    if missing:
        with pytest.raises(HTTPException) as exc:
            await workflow.submit_review(conn, tenant_id=TENANT, item_id=ITEM, actor=ACTOR)
        assert exc.value.detail["code"] == "evidence_required"
    else:
        assert (await workflow.submit_review(conn, tenant_id=TENANT, item_id=ITEM, actor=ACTOR))["status"] == "in_review"


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "verifier", "closed"), [(2, None, False), (1, VERIFIER, False), (2, VERIFIER, True)])
async def test_auto_close_requires_enough_evidence_and_independent_session(monkeypatch, count, verifier, closed):
    conn = AsyncMock()
    conn.fetchrow.return_value = {"evidence_count": count, "verifier": verifier}
    conn.fetchval.return_value = False
    review = AsyncMock(return_value={"status": "completed"})
    monkeypatch.setattr(workflow, "review_item", review)
    result = await workflow.auto_close_review(conn, tenant_id=TENANT, item=item("in_review"),
                                              milestone_status="completed")
    assert (result is not None) == closed
    if closed:
        actor = review.await_args.kwargs["actor"]
        assert actor.session_id == VERIFIER and actor.user_id == "system:goal-workflow-verifier"
    else:
        review.assert_not_awaited()


@pytest.mark.asyncio
async def test_submission_authorship_alone_cannot_mark_evidence_verified(monkeypatch):
    monkeypatch.setattr(workflow, "workflow_approval_enabled", lambda: True)
    conn = AsyncMock()
    conn.fetchval.return_value = "completed"
    conn.fetchrow.side_effect = [item("draft"), None]
    with pytest.raises(HTTPException) as exc:
        await workflow.add_evidence(conn, tenant_id=TENANT, item_id=ITEM, actor=ACTOR, evidence_type="verify",
                                    criterion_key="1", payload={"evidence_id": ITEM})
    assert exc.value.detail["code"] == "independent_evidence_required"
    sql, *args = conn.fetchrow.await_args.args
    assert "e.created_by<>$5::uuid AND w.created_by<>$5::uuid" in sql and args[-1] == AUTHOR
