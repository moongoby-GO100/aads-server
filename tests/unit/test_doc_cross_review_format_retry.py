"""AI 교차검토 응답 형식 오류 1회 재요청 — 형식 오류만, 같은 모델로, lease 연장 뒤."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import code_reviewer as code
from app.services import doc_cross_review as cross
from app.services import doc_review_rubric as rubric

CLAUDE = 'claude-sonnet-5-5'
CODEX = 'codex:gpt-6.1-sol'
ASTRA = 'codex:gpt-6-astra'
GOOD = '{"verdict":"pass","reason":"정합성 확인"}'
_BASE = {'verdict': 'pass', 'summary': '문제 없음', 'ceo_brief': '쉬운 설명입니다.',
         'scores': {k: 0.9 for k in rubric.SCORE_KEYS}, 'score': 0.9, 'issues': []}
STRUCTURED_GOOD = json.dumps(_BASE, ensure_ascii=False)
LONG_LOCATION = json.dumps(dict(_BASE, issues=[{'severity': 'minor', 'criterion': 'completeness', 'location': '위' * 121,
                                                'problem': '근거가 부족합니다', 'fix': '수치를 적으세요'}]),
                           ensure_ascii=False)
MISSING_KEY = '{"verdict":"pass"}'
BROKEN_JSON = '{"verdict": "pass", "reason": "끊김'


class ReviewDB:
    def __init__(self, models, *, lease_updates=()):
        self.models = models
        self.rows = []
        self.lease_updates = list(lease_updates)

    def acquire(self):
        return self

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetch(self, sql, *args):
        return self.rows

    async def fetchval(self, sql, *args):
        if sql.startswith('UPDATE document_cross_review_leases'):
            return self.lease_updates.pop(0) if self.lease_updates else True
        if 'document_cross_review_leases' in sql:
            return True
        if 'count(*)' in sql:
            return 0
        if 'runner_model_config' in sql:
            return self.models
        return None

    async def execute(self, sql, *args):
        if sql.startswith('INSERT INTO project_document_reviews'):
            self.rows.append({'reviewer_model': args[4], 'reviewer_provider': args[5], 'role': args[6],
                              'cross_company': args[7], 'verdict': args[8], 'reason': args[9], 'created_at': 'now'})


def run_review(monkeypatch, db, call, tier='D2'):
    monkeypatch.setattr(cross, 'get_pool', lambda: db)
    monkeypatch.setattr(code, '_call_review_model', call)
    monkeypatch.setattr(cross, 'notify_blocked', AsyncMock())
    return asyncio.run(cross.execute_review('tenant', 'AADS', {'id': 'head'}, {
        'id': 'revision', 'doc_tier': tier, 'author_model': CLAUDE, 'title': '검토 문서', 'content': '# 검토 문서'}))


def _models(call):
    return [c.kwargs['model'] for c in call.await_args_list]


def _prompts(call):
    return [c.kwargs['prompt'] for c in call.await_args_list]


def _verdicts(db):
    return [(r['reviewer_model'], r['verdict']) for r in db.rows]


@pytest.mark.parametrize('bad', [LONG_LOCATION, MISSING_KEY, BROKEN_JSON], ids=['location_121', 'missing_key', 'broken_json'])
def test_format_error_then_valid_records_once_with_note(monkeypatch, bad):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(side_effect=[bad, GOOD])
    result = run_review(monkeypatch, db, call)
    assert result['review_state'] == 'passed'
    assert _models(call) == [CODEX, CODEX]
    assert _verdicts(db) == [(CODEX, 'pass')]
    assert cross.FORMAT_RETRY_NOTE in db.rows[0]['reason']


def test_structured_reason_still_parses_after_note(monkeypatch):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(side_effect=[LONG_LOCATION, STRUCTURED_GOOD])
    run_review(monkeypatch, db, call)
    reason = db.rows[0]['reason']
    head, data = rubric.parse_review_reason(reason)
    assert data is not None
    assert cross.FORMAT_RETRY_NOTE in head
    assert reason.index(cross.FORMAT_RETRY_NOTE) < reason.index(rubric.REVIEW_MARKER)


def test_two_format_errors_fail_with_note_then_next_reviewer(monkeypatch):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(side_effect=[MISSING_KEY, BROKEN_JSON, GOOD])
    result = run_review(monkeypatch, db, call)
    assert result['review_state'] == 'passed'
    assert _models(call) == [CODEX, CODEX, ASTRA]
    assert _verdicts(db) == [(CODEX, 'attempt_failed'), (ASTRA, 'pass')]
    assert cross.FORMAT_RETRY_NOTE in db.rows[0]['reason']
    assert cross.FORMAT_RETRY_NOTE not in db.rows[1]['reason']
    assert _prompts(call)[2] == _prompts(call)[0]


@pytest.mark.parametrize('error', [asyncio.TimeoutError(), RuntimeError('auth failed'), ValueError('call failed')],
                         ids=['timeout', 'runtime', 'value_error_from_call'])
def test_call_failure_is_not_retried(monkeypatch, error):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(side_effect=[error, GOOD])
    run_review(monkeypatch, db, call)
    assert _models(call) == [CODEX, ASTRA]
    assert _verdicts(db) == [(CODEX, 'attempt_failed'), (ASTRA, 'pass')]
    assert cross.FORMAT_RETRY_NOTE not in db.rows[0]['reason']


def test_extract_value_error_is_not_retried(monkeypatch):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(return_value=GOOD)
    monkeypatch.setattr(code, '_extract_review_text', Mock(side_effect=[ValueError('extract failed'), (GOOD, None)]))
    run_review(monkeypatch, db, call)
    assert _models(call) == [CODEX, ASTRA]
    assert _verdicts(db) == [(CODEX, 'attempt_failed'), (ASTRA, 'pass')]


def test_first_valid_response_single_call(monkeypatch):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(return_value=GOOD)
    result = run_review(monkeypatch, db, call)
    assert result['review_state'] == 'passed'
    assert _models(call) == [CODEX]
    assert cross.FORMAT_RETRY_NOTE not in db.rows[0]['reason']


def test_retry_prompt_has_cause_not_previous_response(monkeypatch):
    db = ReviewDB([CLAUDE, CODEX, ASTRA])
    call = AsyncMock(side_effect=[LONG_LOCATION, GOOD])
    run_review(monkeypatch, db, call)
    first, second = _prompts(call)
    added = second[len(first):]
    assert second.startswith(first)
    assert '직전 응답이 형식 검사에서 거부됨' in added
    assert 'location' in added
    assert '위' * 121 not in second
    assert len(added) <= len(cross._FORMAT_RETRY_PROMPT) + 300


def test_lease_lost_before_retry_skips_second_call_and_record(monkeypatch):
    db = ReviewDB([CLAUDE, CODEX, ASTRA], lease_updates=[True, None])
    call = AsyncMock(side_effect=[MISSING_KEY, GOOD])
    result = run_review(monkeypatch, db, call)
    assert result['review_state'] == 'pending'
    assert _models(call) == [CODEX]
    assert db.rows == []


def test_mark_format_retry_without_marker_appends_line():
    assert cross._mark_format_retry('plain') == 'plain\n' + cross.FORMAT_RETRY_NOTE
