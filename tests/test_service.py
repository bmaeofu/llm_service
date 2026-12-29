import os

import httpx
import pytest
from fastapi.testclient import TestClient
from movie_metadata import llm_provider
from movie_metadata.llm_budget import budget_database
from movie_metadata.llm_provider import ConfiguredEndpoint, load_configured_endpoints

import service


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv('LLM_BUDGET_DB', str(tmp_path / 'ledger.sqlite'))
    for key in list(service.os.environ):
        if key.startswith(('LLM_CHAT_', 'LLM_DECISION_', 'OLLAMA_')):
            monkeypatch.delenv(key)
    for prefix, api in [('LLM_DECISION_', 'decisions'), ('LLM_DECISION_FALLBACK_', 'systemone')]:
        for name, value in {'BASE_URL': 'https://private.test/v1', 'API': api, 'MODEL': 'model-' + api,
                            'API_KEY': 'private-key', 'API_KEY_1': 'other-key'}.items():
            monkeypatch.setenv(prefix + name, value)
    monkeypatch.setenv('LLM_CHAT_MODEL', 'primary')
    monkeypatch.setenv('LLM_CHAT_BASE_URL', 'https://private.test/v1')
    monkeypatch.setenv('LLM_CHAT_API_KEY', 'private-key')
    with budget_database(tmp_path / 'ledger.sqlite'), TestClient(service.app) as client:
        yield client


def test_catalog_and_decision_routes(client, monkeypatch):
    response = client.get('/v1/config')
    assert 'private' not in response.text and 'other-key' not in response.text
    routes = response.json()['decision']
    assert [r['api'] for r in routes] == ['decisions', 'systemone']
    def respond(self, text, questions, **kwargs):
        assert self.api_key_1 == 'other-key'
        return {'q': {'noul': 0.9 if self.api == 'systemone' else 0.1}}
    monkeypatch.setattr(ConfiguredEndpoint, 'decisions_batch', respond)
    for route, expected in zip(routes, [0.1, 0.9]):
        body = {'id': route['id'], 'input_text': 'film', 'questions': {'q': {'type': 'noul'}}}
        assert client.post('/v1/decisions', json=body).json()['answers']['q']['noul'] == expected


def test_key_rotation_and_shared_usage_across_clients(client, monkeypatch):
    attempts = []

    def respond(url, headers, json, timeout):
        attempts.append(headers['Authorization'])
        assert url == 'https://private.test/v1/systemone'
        assert json['state'] == 'film'
        if len(attempts) == 1:
            return httpx.Response(429, headers={'Retry-After': '60'})
        return httpx.Response(200, json={'answers': {'q': {'noul': 0.9}}, 'usage': {'total_tokens': 9}})

    monkeypatch.setattr(llm_provider.requests, 'post', respond)
    key = client.get('/v1/config').json()['decision'][1]['id']
    body = {'id': key, 'input_text': 'film', 'questions': {'q': {'type': 'noul'}}}
    assert client.post('/v1/decisions', json=body).json()['answers']['q']['noul'] == 0.9
    assert attempts == ['Bearer private-key', 'Bearer other-key']
    sibling = load_configured_endpoints(dict(
        os.environ, LLM_DECISION_FALLBACK_RPD='1',
        LLM_DECISION_FALLBACK_API_KEY='other-key', LLM_DECISION_FALLBACK_API_KEY_1='',
    ))[1]
    with pytest.raises(RuntimeError, match='daily request limit'):
        sibling.reserve(1)
    budgets = client.get('/v1/budgets').json()['budgets']
    assert any(row['tokens_minute'] == 9 for row in budgets)


def test_native_readiness_prefers_loaded_model_and_reuses_probe(client, monkeypatch):
    monkeypatch.setenv('LLM_CHAT_API', 'ollama')
    monkeypatch.setenv('LLM_CHAT_FALLBACK_API', 'ollama')
    monkeypatch.setenv('LLM_CHAT_FALLBACK_MODEL', 'backup')
    monkeypatch.setenv('LLM_CHAT_FALLBACK_BASE_URL', 'http://local-fallback')
    monkeypatch.setenv('LLM_CHAT_ORDER', 'fastest')
    monkeypatch.setattr(service.app.state, 'routes', service.Routes())
    seen = []

    async def ready(client, settings, seconds):
        seen.append(settings.model)
        return 'empty' if settings.model == 'primary' else 0.1

    monkeypatch.setattr(service, 'readiness', ready)
    fallback = client.get('/v1/config').json()['chat'][1]
    for _ in range(2):
        assert client.get('/v1/chat/order').json()['first'] == fallback['id']
    assert seen == ['primary', 'backup']


def test_invalid_decision_role_does_not_opt_in_to_chat(client, monkeypatch):
    monkeypatch.setenv('LLM_DECISION_API', 'unknown')
    monkeypatch.setenv('LLM_DECISION_FALLBACK_API', 'unknown')
    routes = service.Routes().config()
    assert routes['chat'] and routes['decision_configured'] and not routes['decision']


def test_same_model_in_two_roles_keeps_distinct_accounts(client, monkeypatch):
    monkeypatch.setenv('LLM_DECISION_FALLBACK_MODEL', 'model-decisions')
    monkeypatch.setenv('LLM_DECISION_FALLBACK_API', 'decisions')
    monkeypatch.setenv('LLM_DECISION_FALLBACK_API_KEY', 'secondary')
    routes = service.Routes()
    primary, fallback = routes.decision
    assert routes.decisions[primary['id']].api_key == 'private-key'
    assert routes.decisions[fallback['id']].api_key == 'secondary'


def test_epg_fallback_uses_its_own_host_without_primary_secret(client, monkeypatch):
    monkeypatch.setenv('LLM_ENABLED', 'true')
    monkeypatch.setenv('LLM_API_KEY', 'epg-only')
    monkeypatch.setenv('OLLAMA_BASE_URL', 'http://primary')
    monkeypatch.setenv('OLLAMA_BASE_URL_FALLBACK', 'http://backup')
    monkeypatch.setenv('OLLAMA_MODEL', 'epg-model')
    monkeypatch.setattr(service.app.state, 'routes', service.Routes())
    seen = []

    async def complete(body, settings):
        seen.append((settings.base_url, settings.api_key))
        return service.Response(status_code=503 if len(seen) == 1 else 200)

    monkeypatch.setattr(service.chat_transport, 'complete', complete)
    body = {'model': 'epg', 'messages': [{'role': 'user', 'content': 'classify'}]}
    assert client.post('/v1/chat/completions', json=body).status_code == 200
    assert seen == [('http://primary', 'epg-only'), ('http://backup', '')]


def test_no_unconfigured_hosts_or_secret_leaks(client, monkeypatch):
    body = {'model': 'https://untrusted.test', 'messages': [{'role': 'user', 'content': 'text'}]}
    assert client.post('/v1/chat/completions', json=body).status_code == 404
    body['model'] = client.get('/v1/config').json()['chat'][0]['id']
    assert client.post('/v1/chat/completions', json=dict(body, base_url='https://untrusted.test')).status_code == 422
    def fail(operation, payload):
        raise RuntimeError('private-key')
    monkeypatch.setattr(service.llm_service, 'handle', fail)
    response = client.post('/v1/plot', json={})
    assert response.status_code == 503 and 'private-key' not in response.text


@pytest.mark.parametrize('operation', ['classify', 'plot', 'preflight', 'models', 'budgets'])
def test_shared_operations(client, monkeypatch, operation):
    monkeypatch.setattr(service.llm_service, 'handle', lambda op, data: {'op': op, 'data': data})
    if operation in ('models', 'budgets'):
        response = client.get('/v1/' + operation)
    else:
        response = client.post('/v1/' + operation, json={'text': 'A'})
    assert response.json() == {'op': operation, 'data': {} if operation in ('models', 'budgets') else {'text': 'A'}}
