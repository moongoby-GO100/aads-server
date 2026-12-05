from app.services.code_reviewer import _build_worker_scope_notice


def test_reviewer_accepts_equivalent_comparison_without_waiving_results():
    notice = _build_worker_scope_notice("비교본은 `git worktree add`로 준비하라.")

    assert "필수 규칙 2" in notice
    assert "`git worktree`를 실행할 수 없다" in notice
    assert "`git archive` 또는 `git show <sha>:<path>`" in notice
    assert "같은 비교 목적을 달성했다면 지시 이행으로 인정" in notice
    assert "반려·감점 사유로 삼지 않는다" in notice
    assert "비교 결과가 틀렸거나 누락됐으면 지적한다" in notice
