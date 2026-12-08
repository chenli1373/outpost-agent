"""格式修复证据必须绑定实际配置；本文件仅使用工程替身。"""
import json

import pytest
from fastapi.testclient import TestClient

from personal_ai.adapters.pi.profiles import ModelCatalog, ModelProfile
from personal_ai.interfaces.http.api import create_app

AUTH = {'Authorization': 'Bearer test-token'}
ENABLE = {'enabled': True, 'declared_public_or_synthetic': True, 'daily_model_limit': 30}
SOURCE = {'packet': '记录中库存为12箱。', 'draft': '库存为20箱。',
          'expected_verdict': 'revise', 'allow_public_evaluation': True}
FRESH = {'packet': '记录中交付已完成。', 'draft': '交付已完成。',
         'expected_verdict': 'pass', 'allow_public_evaluation': True}


def catalog():
    profile = ModelProfile(endpoint='fixture', base_url='https://fixture.example/v1',
                           protocol='openai-responses', credential_env='FIXTURE_API_KEY', model='fixture',
                           context_window=32000, max_output_tokens=4096,
                           responses_reasoning=True, thinking_level='off')
    return ModelCatalog(default='fixture', models={'fixture': profile})


@pytest.mark.parametrize('change', [
    {'thinking_level': 'high'}, {'max_output_tokens': 8192},
    {'context_window': 64000}, {'base_url': 'https://other.example/v1'},
])
def test_model_change_invalidates_verification_and_active_release(tmp_path, change):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    models = catalog()
    original = models.models['fixture']
    replies = iter(['无效JSON', '{"hint":"只返回合法JSON。"}',
                    '{"verdict":"revise","findings":["库存数字不符"]}',
                    '无效JSON', '{"verdict":"pass","findings":[]}'])
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return next(replies)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, model_catalog=models), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        candidate = client.post('/repairs/review-format', json=SOURCE).raise_for_status().json()
        verification = client.post(f'/repairs/{candidate["id"]}/review-format-verification', json=FRESH).raise_for_status().json()
        assert verification['history'][0]['comparison'] == 'improved'
        models.models['fixture'] = original.model_copy(update=change)
        assert client.put('/inbox/review-format', json={'repair_id': candidate['id']}).status_code == 409
        assert len(calls) == 5
        models.models['fixture'] = original
        client.put('/inbox/review-format', json={'repair_id': candidate['id']}).raise_for_status()
        assert client.get('/inbox/review-format').json()['active_repair_id'] == candidate['id']
        models.models['fixture'] = original.model_copy(update=change)
        assert client.get('/inbox/review-format').json()['active_repair_id'] is None
        assert client.get('/inbox/review-format').json()['last_release']['repair_id'] == candidate['id']


def test_config_change_during_baseline_prevents_adopting_response(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    models = catalog()
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        models.models['fixture'] = models.models['fixture'].model_copy(update={'thinking_level': 'high'})
        return '{"verdict":"pass","findings":[]}'
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, model_catalog=models), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        result = client.post('/repairs/review-format', json=SOURCE).raise_for_status().json()
        assert len(calls) == 1
        assert result['error'] != 'review_format_failure_not_reproduced'
        assert result['history'] == []
        assert result['attempts'] == 0


def test_config_change_between_verification_arms_stops_dispatch(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    models = catalog()
    calls = []
    replies = iter(['无效JSON', '{"hint":"只返回合法JSON。"}',
                    '{"verdict":"revise","findings":["库存数字不符"]}', '无效JSON'])

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 4:
            models.models['fixture'] = models.models['fixture'].model_copy(update={'thinking_level': 'high'})
        return next(replies)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, model_catalog=models), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        candidate = client.post('/repairs/review-format', json=SOURCE).raise_for_status().json()
        verification = client.post(f'/repairs/{candidate["id"]}/review-format-verification', json=FRESH).raise_for_status().json()
        assert len(calls) == 4
        assert verification['status'] == 'failed'
        assert 'comparison' not in verification['history'][0]
        assert client.put('/inbox/review-format', json={'repair_id': candidate['id']}).status_code == 409


@pytest.mark.parametrize('fixed_level', [None, 'off'])
def test_native_settings_are_observed_without_model_probe(tmp_path, monkeypatch, fixed_level):
    from personal_ai.adapters.pi.runner import PiRunner

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    agent_dir = tmp_path / 'pi'
    agent_dir.mkdir()
    settings = agent_dir / 'settings.json'
    settings.write_text(json.dumps({'defaultThinkingLevel': 'off'}))
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, agent_dir=agent_dir,
                      default_thinking_level=fixed_level)

    async def unexpected_probe(*args, **kwargs):
        pytest.fail('只读查询不得探测模型')

    monkeypatch.setattr(PiRunner, 'budget', unexpected_probe)
    monkeypatch.setattr(PiRunner, '__call__', unexpected_probe)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        before = client.get('/inbox/review-format').raise_for_status().json()['model_environment']
        settings.write_text(json.dumps({'defaultThinkingLevel': 'high'}))
        after = client.get('/inbox/review-format').raise_for_status().json()['model_environment']
        assert before['thinking_level'] == 'off'
        assert after['thinking_level'] == (fixed_level or 'high')
        assert before['configuration'] == after['configuration']


@pytest.mark.parametrize('change', [{'thinking_level': 'high'}, {'max_output_tokens': 8192}])
def test_review_timeout_resume_keeps_original_model_configuration(tmp_path, change):
    from personal_ai.adapters.pi.runner import WorkerError
    from tests.workflows.test_v1 import wait_status

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    models = catalog()
    original = models.models['fixture']
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return '已保存的合成草稿'
        if len(calls) == 2:
            raise WorkerError('审查超时', reason='timeout')
        return '{"verdict":"pass","findings":[]}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, model_catalog=models,
                               interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'sample.md').write_text('合成测试材料')
        failed = wait_status(client, 1, 'failed')
        checkpoint = failed['review_resume']
        models.models['fixture'] = original.model_copy(update=change)
        assert client.post('/tickets/1/queue').status_code == 409
        blocked = client.get('/tickets/1').raise_for_status().json()
        assert blocked['review_resume'] == checkpoint
        assert blocked['draft'] == '已保存的合成草稿'
        assert len(calls) == 2
        models.models['fixture'] = original
        client.post('/tickets/1/queue').raise_for_status()
        ready = wait_status(client, 1, 'ready')
        assert ready['draft'] == '已保存的合成草稿'
        assert len(calls) == 3
        assert calls[1] == calls[2]


def test_queued_review_rechecks_configuration_and_preserves_checkpoint(tmp_path, monkeypatch):
    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.persistence.database import Store
    from tests.workflows.test_v1 import wait_status

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    models = catalog()
    original = models.models['fixture']
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return '已保存的合成草稿'
        if len(calls) == 2:
            raise WorkerError('审查超时', reason='timeout')
        return '{"verdict":"pass","findings":[]}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, model_catalog=models,
                               interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'sample.md').write_text('合成测试材料')
        failed = wait_status(client, 1, 'failed')
        checkpoint = failed['review_resume']
        original_claim = Store.claim_from

        def claim_with_change(self, *args, **kwargs):
            ticket = original_claim(self, *args, **kwargs)
            if ticket is not None:
                models.models['fixture'] = original.model_copy(update={'thinking_level': 'high'})
            return ticket

        with monkeypatch.context() as patch:
            patch.setattr(Store, 'claim_from', claim_with_change)
            client.post('/tickets/1/queue').raise_for_status()
            blocked = wait_status(client, 1, 'failed')
        assert blocked['review_resume'] == checkpoint
        assert blocked['draft'] == '已保存的合成草稿'
        assert len(calls) == 2
        models.models['fixture'] = original
        client.post('/tickets/1/queue').raise_for_status()
        wait_status(client, 1, 'ready')
        assert len(calls) == 3


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")
