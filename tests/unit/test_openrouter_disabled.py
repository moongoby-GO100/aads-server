from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api import llm_models, llm_report
from app.services import model_registry as registry
from tests.unit.test_model_registry import _SyncConn, _discovered


class Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return self

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_sync_preserves_disabled_history_and_inserts_no_openrouter(monkeypatch):
    conn = _SyncConn()
    key = ('openrouter', 'existing')
    prior = {'is_active': False, 'is_selectable': False, 'is_executable': False,
             'activation_source': 'manual', 'metadata': {'manual_disabled': True},
             'verification_status': 'manual_disabled', 'discovery_source': 'openrouter_api'}
    conn.models[key] = deepcopy(prior)
    monkeypatch.setattr(registry, 'get_pool', lambda: Pool(conn))
    monkeypatch.setattr(registry, '_fetch_key_rows', AsyncMock(return_value=[]))
    monkeypatch.setattr(registry, 'build_registry_snapshots', lambda _: (
        [_discovered('openrouter', 'template-new')], []))
    monkeypatch.setattr(registry, 'discover_provider_model_rows', AsyncMock(return_value=(
        [_discovered('openrouter', 'discovered-new'), _discovered('openrouter', 'existing'),
         _discovered('mistral', 'other-model')], [])))
    monkeypatch.setattr(registry, 'apply_activation_probes', AsyncMock(return_value={}))
    monkeypatch.setattr(registry, 'refresh_model_freshness_cache', AsyncMock())
    monkeypatch.setattr(registry.cli_model_autoreg, 'autoregister_after_sync', AsyncMock(return_value={}))
    assert (await registry._sync_model_registry_locked())['ok']
    assert conn.models[key] == prior
    assert [k for k in conn.models if k[0] == 'openrouter'] == [key]
    assert ('mistral', 'other-model') in conn.models


@pytest.mark.asyncio
async def test_discovery_never_calls_openrouter(monkeypatch):
    blocked = AsyncMock(side_effect=AssertionError('disabled provider fetched'))
    monkeypatch.setattr(registry, '_fetch_openai_compatible_models', blocked)
    # Keep a real discovery loop with just the disabled compatible provider.
    monkeypatch.setattr(registry, '_OPENAI_COMPAT_DISCOVERY_BASE_URLS', {'openrouter': 'unused'})
    for name in ('openai', 'anthropic', 'gemini', 'litellm', 'kimi', 'deepseek', 'codex_cli', 'antigravity'):
        monkeypatch.setattr(registry, f'_fetch_{name}_models', AsyncMock(return_value=([], {'status': 'skipped'})))
    rows, runs = await registry.discover_provider_model_rows([], enabled=True)
    assert not rows
    blocked.assert_not_awaited()
    assert next(r for r in runs if r['provider'] == 'openrouter')['error'] == 'disabled'


@pytest.mark.asyncio
async def test_list_filters_full_and_selector_without_other_provider_regression(monkeypatch):
    other = {'provider': 'mistral', 'model_id': 'other-model'}
    monkeypatch.setattr(llm_models, 'list_registered_models', AsyncMock(return_value=[
        {'provider': 'openrouter', 'model_id': 'hidden'}, other]))
    for view in ('full', 'selector'):
        result = await llm_models.list_llm_models(provider=None, active_only=False, view=view)
        assert result['total'] == 1
        assert result['models'][0]['provider'] == 'mistral'
    full_row = (await llm_models.list_llm_models(provider=None, active_only=False, view='full'))['models'][0]
    assert {key: full_row[key] for key in other} == other


@pytest.mark.asyncio
async def test_report_uses_db_without_http_and_renders(monkeypatch):
    request = AsyncMock(side_effect=AssertionError('report attempted HTTP'))
    monkeypatch.setattr(httpx.AsyncClient, 'request', request)
    conn = type('Conn', (), {})()
    conn.fetch = AsyncMock(return_value=[
        {'provider': 'openrouter', 'model_id': 'hidden'},
        {'provider': 'mistral', 'model_id': 'other-model', 'display_name': 'Other',
         'input_cost': 2, 'output_cost': 4, 'supports_tools': True}])
    monkeypatch.setattr(llm_report, 'get_pool', lambda: Pool(conn))
    models, error, loaded = await llm_report._load_models(refresh=True)
    assert error is None
    assert [m['id'] for m in models] == ['mistral/other-model']
    assert llm_report._money_per_million(models[0]['pricing']['prompt']) == 2
    rendered = llm_report._render_report(models, error=error, loaded_at=loaded)
    assert 'Other' in rendered
    assert 'openrouter' not in rendered.lower()
    assert 'panel-summary' in llm_report._render_report([], error=None, loaded_at=loaded)
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_and_runner_preferences_exclude_openrouter(monkeypatch):
    conn = type('Conn', (), {})()
    conn.fetch = AsyncMock(return_value=[
        {'provider': 'openrouter', 'model_id': 'hidden'},
        {'preference_key': 'mistral:other', 'provider': 'mistral', 'model_id': 'other',
         'display_order': 0, 'is_hidden': False, 'is_favorite': False, 'is_pinned': False,
         'updated_at': None, 'updated_by': 'test'}])
    monkeypatch.setattr(llm_models, 'get_pool', lambda: Pool(conn))
    monkeypatch.setattr(llm_models, '_ensure_chat_model_preferences_table', AsyncMock())
    assert (await llm_models.get_chat_model_preferences())['total'] == 1
    monkeypatch.setattr(llm_models, '_ensure_model_routing_preferences_table', AsyncMock())
    monkeypatch.setattr(llm_models.cli_model_autoreg, 'register_chat_llm_candidates', AsyncMock())
    rows = [{'provider': p, 'model_id': p, 'route_key': route, 'is_default': True,
             'is_enabled': True, 'availability': 'available', 'display_name': p}
            for p in ('openrouter', 'mistral') for route in ('llm', 'runner_llm')]
    conn.fetch = AsyncMock(side_effect=[rows, []])
    monkeypatch.setattr(llm_models, '_routing_preference_payload', lambda row: row)
    result = await llm_models.get_model_routing_preferences()
    assert result['total'] == 2
    assert all(row['provider'] == 'mistral' for row in result['preferences'])
    assert result['runner_fallback_chain'][0]['provider'] == 'mistral'
