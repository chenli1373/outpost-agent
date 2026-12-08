"""独立预算入口复用共享计量，不隐含来源或模型任务授权。"""
from io import BytesIO
import json
import sys

import pytest
from fastapi.testclient import TestClient

from personal_ai import __main__ as cli
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store


def test_budget_can_be_set_without_workflow_skill_and_keeps_usage_and_authorization(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    state = tmp_path / 'state'
    state.mkdir()
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(create_app(state, inbox, 'test-token', None)) as client:
        assert client.get('/model-budget').status_code == 401
        assert client.put('/model-budget', json={'daily_model_limit': 4}).status_code == 401
        assert client.get('/model-budget', headers=auth).json()['limit'] is None
        result = client.put('/model-budget', headers=auth, json={'daily_model_limit': 4}).raise_for_status().json()
        assert result['limit'] == 4 and result['used'] == 0
        store = Store(state / 'tickets.sqlite3')
        assert store.reserve_automatic_call()
        assert store.reserve_automatic_call()
        before = client.get('/inbox', headers=auth).raise_for_status().json()
        assert before['authorized'] is False
        result = client.put('/model-budget', headers=auth, json={'daily_model_limit': 1}).raise_for_status().json()
        assert result['used'] == 2 and result['limit'] == 1
        assert not store.reserve_automatic_call()
        after = client.get('/inbox', headers=auth).raise_for_status().json()
        assert (after['authorized'], after['enabled'], after['paused']) == (before['authorized'], before['enabled'], before['paused'])
        result = client.put('/model-budget', headers=auth, json={'daily_model_limit': 3}).raise_for_status().json()
        assert result['used'] == 2
        assert store.reserve_automatic_call()
        assert not store.reserve_automatic_call()
        assert client.get('/model-budget', headers=auth).json()['used'] == 3
        with store.session() as db:
            assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0
    assert Store(state / 'tickets.sqlite3').automatic_usage()['used'] == 3


@pytest.mark.parametrize('value', [0, -1, True, 1.5, '4', None])
def test_budget_api_rejects_non_positive_or_non_integer_limits(tmp_path, value):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (tmp_path / 'state').mkdir()
    with TestClient(create_app(tmp_path / 'state', inbox, 'test-token', None)) as client:
        result = client.put('/model-budget', headers={'Authorization': 'Bearer test-token'}, json={'daily_model_limit': value})
        assert result.status_code == 422
        assert client.get('/model-budget', headers={'Authorization': 'Bearer test-token'}).json()['limit'] is None


@pytest.mark.parametrize('args,method,body', [([], 'GET', None), (['--daily-model-limit', '4'], 'PUT', {'daily_model_limit': 4})])
def test_budget_cli_uses_authenticated_formal_api(tmp_path, monkeypatch, args, method, body):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'model-budget', *args])
    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == 'http://127.0.0.1:8765/model-budget'
            assert request.get_method() == method
            assert request.get_header('Authorization') == 'Bearer test-token'
            assert (json.loads(request.data) if request.data else None) == body
            return BytesIO(b'{"limit":4,"used":0}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
