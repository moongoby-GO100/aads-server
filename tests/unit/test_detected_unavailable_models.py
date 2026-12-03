from copy import deepcopy
from unittest.mock import AsyncMock, patch

import pytest

from app.api import llm_models, llm_report
from app.services import model_registry as registry
from tests.unit.test_openrouter_disabled import Pool


def candidate():
    return dict(provider='anthropic', model_id='claude-fable-5-2', retired_at=None,
                verification_status='review_required', discovery_source='anthropic_oauth_api',
                is_active=False, is_selectable=False, is_executable=False,
                metadata=dict(activation_candidate=True, activation_review_reason='http_429',
                              activation_probe=dict(status='failed', error='http_429',
                                                    next_retry_at='2026-12-09T00:00:00+00:00')))


@pytest.mark.asyncio
async def test_full_selector_and_active_only_show_blocked_without_enabling(monkeypatch):
    row = candidate()
    original = deepcopy(row)
    active = dict(provider='mistral', model_id='normal', is_active=True,
                  is_selectable=True, is_executable=True)
    monkeypatch.setattr(llm_models, 'list_registered_models', AsyncMock(return_value=[row, active]))
    for view in ('full', 'selector'):
        for active_only in (True, False):
            # active_only=True 는 include_unavailable=True 옵트인일 때만 detected_unavailable 을 포함한다.
            models = (await llm_models.list_llm_models(None, active_only, view, True))['models']
            assert len(models) == 2
            blocked = models[0]
            assert blocked['status'] == 'detected_unavailable'
            assert blocked['unavailable_reason'] == '사용 한도 초과(429)'
            assert blocked['next_retry_at'] == '2026-12-09T00:00:00+00:00'
            assert all(blocked[k] is False for k in ('is_active', 'is_selectable', 'is_executable'))
            assert models[1]['is_active'] is True
    assert row == original


@pytest.mark.asyncio
async def test_active_only_default_has_no_detected_unavailable(monkeypatch):
    active = dict(provider='mistral', model_id='normal', is_active=True,
                  is_selectable=True, is_executable=True)
    monkeypatch.setattr(llm_models, 'list_registered_models',
                        AsyncMock(return_value=[candidate(), active]))
    for view in ('full', 'selector'):
        # (a) 기본(include_unavailable=False): 활성 행만, detected_unavailable 0행
        models = (await llm_models.list_llm_models(None, True, view, False))['models']
        assert [m['model_id'] for m in models] == ['normal']
        assert all(m.get('status') != 'detected_unavailable' for m in models)
        # (b) 옵트인: 포함
        models = (await llm_models.list_llm_models(None, True, view, True))['models']
        assert [m['model_id'] for m in models] == ['claude-fable-5-2', 'normal']
        assert models[0]['status'] == 'detected_unavailable'


@pytest.mark.parametrize('model_id', ['codestral-embed', 'mistral-embed'])
@pytest.mark.parametrize('active_only,include_unavailable',
                         [(True, False), (True, True), (False, False), (False, True)])
@pytest.mark.asyncio
async def test_embed_models_never_detected_unavailable(monkeypatch, model_id, active_only,
                                                       include_unavailable):
    # (c) embed 류는 어느 경우에도 detected_unavailable 표시가 없다.
    row = {**candidate(), 'provider': 'mistral', 'model_id': model_id}
    assert not registry.detected_unavailable_fields(row)
    monkeypatch.setattr(llm_models, 'list_registered_models', AsyncMock(return_value=[row]))
    models = (await llm_models.list_llm_models(None, active_only, 'full', include_unavailable))['models']
    assert all(m.get('status') != 'detected_unavailable' for m in models)


@pytest.mark.parametrize('change', [
    {'provider': 'openrouter'}, {'retired_at': '2026-12-01'},
    {'model_id': 'claude-embedding'}, {'model_id': 'codestral-embed'}, {'model_id': 'mistral-embed'},
    {'model_id': 'claude-tts'}, {'model_id': 'claude-ocr'},
    {'discovery_source': 'template'},
    {'metadata': {'activation_candidate': True, 'activation_review_reason': 'not_text_model'}},
    {'metadata': {'activation_candidate': True, 'activation_review_reason': 'no_runtime_key'}},
])
@pytest.mark.asyncio
async def test_ineligible_review_rows_not_visible(monkeypatch, change):
    row = {**candidate(), **change}
    assert not registry.detected_unavailable_fields(row)
    monkeypatch.setattr(llm_models, 'list_registered_models', AsyncMock(return_value=[row]))
    models = (await llm_models.list_llm_models(None, False, 'full'))['models']
    assert all(m.get('status') != 'detected_unavailable' for m in models)
    assert all(m['provider'] != 'openrouter' for m in models)
    models = (await llm_models.list_llm_models(None, True, 'full'))['models']
    assert models == []


def _non_text_rows():
    base = candidate()
    return [
        {**base, 'model_id': 'nt-flag',
         'metadata': {'activation_candidate': True, 'activation_review_reason': 'not_text_model'}},
        {**base, 'model_id': 'claude-embedding'},
        {**base, 'model_id': 'claude-tts'},
        {**base, 'model_id': 'claude-ocr'},
    ]


@pytest.mark.parametrize('view', ['full', 'selector'])
@pytest.mark.asyncio
async def test_non_text_rows_absent_when_active_only_present_when_not(monkeypatch, view):
    blocked = candidate()
    non_text = _non_text_rows()
    non_text_ids = {r['model_id'] for r in non_text}
    monkeypatch.setattr(llm_models, 'list_registered_models',
                        AsyncMock(return_value=[blocked, *non_text]))

    # (a)+(b) active_only=True+include_unavailable: non-text review rows are not rows at all; 429 text candidate is.
    models = (await llm_models.list_llm_models(None, True, view, True))['models']
    assert not non_text_ids & {m['model_id'] for m in models}
    assert [m['model_id'] for m in models] == ['claude-fable-5-2']
    assert models[0]['status'] == 'detected_unavailable'

    # (c) active_only=False keeps the pre-existing admin behaviour: inactive rows are all
    # returned, but non-text rows carry no 'status' and stay non-selectable.
    models = (await llm_models.list_llm_models(None, False, view))['models']
    by_id = {m['model_id']: m for m in models}
    assert by_id['claude-fable-5-2']['status'] == 'detected_unavailable'
    for mid in non_text_ids:
        assert mid in by_id
        assert 'status' not in by_id[mid]
        assert by_id[mid]['is_selectable'] is False


@pytest.mark.asyncio
async def test_runtime_active_only_keeps_candidate_out(monkeypatch):
    monkeypatch.setattr(registry, 'get_pool', lambda: Pool(None))
    monkeypatch.setattr(registry, '_fetch_key_rows', AsyncMock(return_value=[]))
    monkeypatch.setattr(registry, '_fetch_registry_rows', AsyncMock(return_value=[candidate()]))
    registry.invalidate_registry_cache()
    assert await registry.list_registered_models(active_only=True) == []
    # Isolate SDK client construction: these tests exercise registry gates only.
    with patch('anthropic.AsyncAnthropic'):
        from app.services import model_selector as selector
    assert not selector._is_runnable_registry_row(candidate())
    assert await registry.get_executable_model_ids() == set()
    registry.invalidate_registry_cache()


@pytest.mark.asyncio
async def test_report_filters_retired_and_inactive_and_labels_candidate(monkeypatch):
    conn = type('Conn', (), {})()
    conn.fetch = AsyncMock(return_value=[candidate(), {**candidate(), 'retired_at': 'yesterday'},
                                        dict(provider='mistral', model_id='inactive', is_active=False)])
    monkeypatch.setattr(llm_report, 'get_pool', lambda: Pool(conn))
    rows = await llm_report._fetch_registry_models()
    assert len(rows) == 1
    assert '감지됨·사용 불가' in llm_report._availability(rows[0])
    assert 'retired_at IS NULL' in conn.fetch.call_args.args[0]


@pytest.mark.asyncio
async def test_fallback_never_sees_detected_candidate(monkeypatch):
    with patch('anthropic.AsyncAnthropic'):
        from app.services import model_selector as selector
    monkeypatch.setattr(registry, 'get_pool', lambda: Pool(None))
    monkeypatch.setattr(registry, '_fetch_key_rows', AsyncMock(return_value=[]))
    monkeypatch.setattr(registry, '_fetch_registry_rows', AsyncMock(return_value=[candidate(),
        dict(provider='anthropic', model_id='claude-normal', is_active=True)]))
    monkeypatch.setattr(selector, '_configured_llm_fallback_candidates', AsyncMock(return_value=[]))
    registry.invalidate_registry_cache()
    try:
        result = await selector._fallback_for_unavailable_model(
            'unknown-model', {candidate()['model_id'], 'claude-normal'},
            requested_row={'model_id': 'unknown-model'})
        assert result == 'claude-normal'
    finally:
        registry.invalidate_registry_cache()


@pytest.mark.asyncio
async def test_gemini_discovery_reports_missing_key(monkeypatch):
    monkeypatch.setattr(registry, '_get_first_provider_key', AsyncMock(return_value=None))
    rows, run = await registry._fetch_gemini_models()
    assert rows == []
    assert run == {'status': 'skipped', 'error': 'missing_key'}
