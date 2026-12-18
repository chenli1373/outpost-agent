import asyncio
import json

from fastapi.testclient import TestClient
import pytest

from personal_ai.adapters.pi.profiles import ENV_ENDPOINTS, ModelCatalog
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.runtime import ModelTurn, RuntimeStore


@pytest.fixture
def empty_model_environment(monkeypatch):
    import os

    prefixes = tuple(alias.upper().replace('-', '_') + '_' for alias in ENV_ENDPOINTS)
    for name in os.environ.copy():
        if name.startswith(prefixes) or name == 'PERSONAL_AI_DEFAULT_MODEL':
            monkeypatch.delenv(name)


def test_serve_infers_models_from_keys_and_generates_pi_configuration(tmp_path, monkeypatch, empty_model_environment):
    from personal_ai import __main__ as cli

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    state = tmp_path / 'state'
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture-deepseek')
    with pytest.raises(ValueError, match='DEEPSEEK_BASE_URL 和 DEEPSEEK_MODEL'):
        ModelCatalog.from_environment()
    monkeypatch.setenv('DEEPSEEK_BASE_URL', 'https://deepseek.example/v1')
    monkeypatch.setenv('DEEPSEEK_MODEL', 'configured-deepseek')
    monkeypatch.setenv('OPENAI_API_KEY', 'fixture-openai')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv('OPENAI_MODEL', 'custom-model')
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', 'openai')
    monkeypatch.setattr('sys.argv', ['personal-ai', '--state', str(state), 'serve', '--inbox', str(inbox)])
    options = []
    monkeypatch.setattr(cli.uvicorn, 'run', lambda app, **_: options.append(app))

    cli.main()
    app, = options
    token = (state / 'api.token').read_text()
    with TestClient(app, headers={'Authorization': f'Bearer {token}'}) as client:
        models = client.get('/runtime/models').raise_for_status().json()
    assert models['current']['alias'] == 'openai'
    assert [(model['alias'], model['model']) for model in models['models']] == [
        ('deepseek', 'configured-deepseek'), ('openai', 'custom-model'),
    ]
    file, = state.glob('configured-models/*/models.json')
    profile = json.loads(file.read_text())['providers']['personal-openai']
    assert (profile['baseUrl'], profile['api'], profile['apiKey']) == (
        'https://relay.example/v1', 'openai-responses', '$OPENAI_API_KEY',
    )

    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', 'deepseek')
    cli.main()
    with TestClient(options[-1], headers={'Authorization': f'Bearer {token}'}) as client:
        selected = client.get('/runtime/models').raise_for_status().json()['current']
        assert selected['alias'] == 'deepseek' and selected['model'] == 'configured-deepseek'
    profiles = [json.loads(path.read_text())['providers'] for path in state.glob('configured-models/*/models.json')]
    deepseek, = [profile['personal-deepseek'] for profile in profiles if 'personal-deepseek' in profile]
    assert deepseek['baseUrl'] == 'https://deepseek.example/v1'
    assert deepseek['models'][0]['id'] == 'configured-deepseek'


def test_relay_requires_explicit_address_and_model(monkeypatch, empty_model_environment):
    assert ModelCatalog.from_environment() is None
    monkeypatch.setenv('RELAY_MESSAGES_API_KEY', 'fixture-relay')
    with pytest.raises(ValueError, match='RELAY_MESSAGES_BASE_URL 和 RELAY_MESSAGES_MODEL'):
        ModelCatalog.from_environment()
    monkeypatch.setenv('RELAY_MESSAGES_BASE_URL', 'https://relay.example')
    monkeypatch.setenv('RELAY_MESSAGES_MODEL', 'fixture-model')
    monkeypatch.setenv('RELAY_MESSAGES_SUPPORTS_TOOLS', 'false')
    catalog = ModelCatalog.from_environment()
    assert catalog.default == 'relay-messages'
    assert catalog.models[catalog.default].protocol == 'anthropic-messages'
    assert not catalog.models[catalog.default].supports_tools


@pytest.mark.parametrize(('alias', 'key_name', 'model_id', 'endpoint', 'compatibility'), [
    ('kimi', 'KIMI_API_KEY', 'kimi-k2.6', 'https://api.moonshot.cn/v1',
     {'thinkingFormat': 'deepseek', 'supportsStrictMode': False}),
    ('qwen', 'QWEN_API_KEY', 'qwen-plus', 'https://dashscope.aliyuncs.com/compatible-mode/v1',
     {'supportsStore': False, 'supportsDeveloperRole': False, 'supportsStrictMode': False,
      'maxTokensField': 'max_tokens'}),
])
def test_kimi_and_qwen_load_generated_settings_in_pi(
        alias, key_name, model_id, endpoint, compatibility, tmp_path, monkeypatch, empty_model_environment):
    monkeypatch.setenv(key_name, 'fixture-key')
    catalog = ModelCatalog.from_environment()
    assert catalog.default == alias
    runner = catalog.runner(tmp_path, alias, workspace=tmp_path)
    provider = json.loads((runner.agent_dir / 'models.json').read_text())['providers'][runner.provider]
    assert (provider['baseUrl'], provider['api'], provider['apiKey']) == (endpoint, 'openai-completions', f'${key_name}')
    assert provider['models'][0]['id'] == model_id
    assert provider['models'][0]['compat'] == compatibility
    budget = asyncio.run(runner.budget())
    assert budget.context_window == catalog.models[alias].context_window


def test_serve_loads_catalog_file_and_generates_pi_configuration(tmp_path, monkeypatch):
    from personal_ai import __main__ as cli

    state = tmp_path / 'state'
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    profile = {
        'endpoint': 'relay', 'base_url': 'https://relay.example/v1', 'protocol': 'openai-responses',
        'credential_env': 'FIXTURE_API_KEY', 'model': 'model-id',
        'context_window': 128000, 'max_output_tokens': 8192,
    }
    catalog = json.dumps({'default': 'relay-a', 'models': {'relay-a': profile}}, indent=2)
    monkeypatch.setenv('FIXTURE_API_KEY', 'fixture-secret-never-in-output')
    path = tmp_path / 'models.json'
    path.write_text(catalog)
    monkeypatch.setattr('sys.argv', ['personal-ai', '--state', str(state), 'serve', '--inbox', str(inbox),
                                    '--model-config', str(path)])
    started = []
    monkeypatch.setattr(cli.uvicorn, 'run', lambda app, **_: started.append(app))

    cli.main()
    assert len(started) == 1
    file, = state.glob('configured-models/*/models.json')
    generated = json.loads(file.read_text())['providers']['personal-relay']
    assert generated['apiKey'] == '$FIXTURE_API_KEY'
    assert generated['api'] == profile['protocol']
    assert generated['baseUrl'] == profile['base_url']
    assert generated['models'][0]['id'] == profile['model']


def test_model_switch_preserves_transcript_and_records_the_selected_profile(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    state = tmp_path / 'state'
    workspace = state / 'runtime-workspace'
    workspace.mkdir(parents=True)
    monkeypatch.setenv('FIXTURE_API_KEY', 'fixture-secret')
    options = {
        'endpoint': 'relay', 'base_url': 'http://127.0.0.1:1/v1', 'protocol': 'openai-responses',
        'credential_env': 'FIXTURE_API_KEY', 'context_window': 128000, 'max_output_tokens': 8192,
    }
    catalog = ModelCatalog.model_validate({'default': 'first', 'models': {
        'first': options | {'model': 'first-id'},
        'second': options | {'model': 'second-id', 'context_window': 32000},
        'elsewhere': options | {'endpoint': 'another', 'protocol': 'anthropic-messages', 'model': 'third-id'},
    }})
    runner = catalog.runner(state, catalog.default, workspace=workspace)
    assert 'fixture-secret' not in (runner.agent_dir / 'models.json').read_text()
    assert asyncio.run(runner.budget(switch_to='second-id')).context_window == 32000
    received = []

    class Adapter:
        def __init__(self, selected, **_):
            self.model = selected.model

        async def send(self, messages, tools):
            received.append((self.model, [message.content for message in messages if message.role != 'system']))
            return ModelTurn(text='完成')

    monkeypatch.setattr('personal_ai.interfaces.http.api.PiModelAdapter', Adapter)
    headers = {'Authorization': 'Bearer test-token'}

    def app():
        return create_app(state, inbox, 'test-token', runner, model_catalog=catalog)

    def wait_until_completed(client, path):
        async def wait_for_state():
            runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
            for _ in range(100):
                if runtime.task(handle['task_id'])['status'] == 'completed':
                    return
                await asyncio.sleep(0.01)
            raise AssertionError('交互轮未完成')

        client.portal.call(wait_for_state)
        assert client.get(path).raise_for_status().json()['status'] == 'completed'

    with TestClient(app(), headers=headers) as client:
        handle = client.post('/runtime/tasks', json={'prompt': '第一轮'}).raise_for_status().json()
        path = f"/runtime/tasks/{handle['task_id']}"
        wait_until_completed(client, path)
        assert [item['alias'] for item in client.get(f'{path}/models').json()['models']] == ['first', 'second']
        assert client.put(f'{path}/model', json={'alias': 'elsewhere'}).status_code == 409
        assert client.put(f'{path}/model', json={'alias': 'second'}).raise_for_status().json()['alias'] == 'second'

    from personal_ai.adapters.pi.profiles import ModelProfile

    original_definition = ModelProfile.pi_model

    def changed_definition(profile):
        return original_definition(profile) | {'compat': {'supportsDeveloperRole': False}}

    monkeypatch.setattr(ModelProfile, 'pi_model', changed_definition)
    with TestClient(app(), headers=headers) as client:
        frozen = client.get(path).json()['model_selection']
        response = client.post(f'{path}/followup', json={'prompt': '接续'})
        assert response.status_code == 409
        assert '冻结的模型配置已变化' in response.json()['detail']
        assert client.get(path).json()['model_selection'] == frozen
        assert received == [('first-id', ['第一轮'])]
    monkeypatch.setattr(ModelProfile, 'pi_model', original_definition)

    with TestClient(app(), headers=headers) as client:
        assert client.get(path).json()['model_selection']['alias'] == 'second'
        client.post(f'{path}/followup', json={'prompt': '接续'}).raise_for_status()
        wait_until_completed(client, path)
        trace = client.get(f'{path}/trace').json()
        assert [call['model_selection']['model'] for call in trace['model_calls']] == ['first-id', 'second-id']
        assert 'fixture-secret' not in json.dumps(trace)

    assert received == [('first-id', ['第一轮']), ('second-id', ['第一轮', '完成', '接续'])]

    changed_catalog = ModelCatalog.model_validate({'default': 'first', 'models': {
        'first': options | {'base_url': 'http://127.0.0.1:2/v1', 'model': 'configured-default'},
    }})
    changed_runner = changed_catalog.runner(state, 'first', workspace=workspace)
    queries = []

    def directory(url, protocol, credential):
        queries.append(url)
        return {'z-first-from-api': {}, 'a-second-from-api': {}}

    monkeypatch.setattr('personal_ai.interfaces.http.api.fetch_models', directory)
    with TestClient(create_app(state, inbox, 'test-token', changed_runner, model_catalog=changed_catalog),
                    headers=headers) as client:
        assert client.get(path).json()['restore_model'] is True
        assert queries == []
        restored = client.post(f'{path}/restore-model').raise_for_status().json()
        assert restored['api_changed'] is True
        assert restored['model_selection']['model'] == 'z-first-from-api'
        assert not client.get(path).json().get('restore_model')
        assert len(received) == 2
        client.post(f'{path}/followup', json={'prompt': '换 API 后继续'}).raise_for_status()
        wait_until_completed(client, path)
        trace = client.get(f'{path}/trace').json()
        assert [call['model_selection']['model'] for call in trace['model_calls']] == [
            'first-id', 'second-id', 'z-first-from-api']
    assert queries == ['http://127.0.0.1:2/v1']
    assert received[-1] == ('z-first-from-api', ['第一轮', '完成', '接续', '完成', '换 API 后继续'])


@pytest.mark.parametrize('action', ['followup', 'retry', 'recover', 'endpoint'])
def test_direct_pi_task_keeps_its_model_across_restart(tmp_path, monkeypatch, action):
    from personal_ai.adapters.pi.runner import PiRunner

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    state = tmp_path / 'state'
    state.mkdir()
    received = []

    class Adapter:
        def __init__(self, selected, **_):
            self.model = selected.model

        async def send(self, messages, tools):
            received.append(self.model)
            if action == 'retry' and len(received) == 1:
                raise RuntimeError('模型调用测试失败')
            return ModelTurn(text='完成')

    monkeypatch.setattr('personal_ai.interfaces.http.api.PiModelAdapter', Adapter)

    def client_for(model):
        runner = PiRunner(state, 'fixture', model, None)
        return TestClient(create_app(state, inbox, 'test-token', runner, model_id=f'fixture/{model}'),
                          headers={'Authorization': 'Bearer test-token'})

    def trace_at(client, status):
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))

        async def wait():
            for _ in range(100):
                if runtime.task(task_id)['status'] == status:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f'任务没有进入 {status}')

        client.portal.call(wait)
        return client.get(f'{path}/trace').raise_for_status().json()

    def set_endpoint(port, key):
        registry = state / 'pi/models.json'
        registry.parent.mkdir(exist_ok=True)
        registry.write_text(json.dumps({'providers': {'fixture': {
            'baseUrl': f'http://127.0.0.1:{port}/v1', 'api': 'openai-completions', 'apiKey': key,
            'models': [{'id': 'original'}],
        }}}))

    if action == 'endpoint':
        set_endpoint(1, 'initial-fixture-key')
    with client_for('original') as client:
        if action == 'recover':
            # Simulate the persisted state left when a service exits before dispatch.
            selection = client.get('/runtime/models').raise_for_status().json()['current']
            runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
            task_id, _ = runtime.create_submission('第一轮', '第一轮', system_messages=lambda _: (),
                                                   model_selection=selection)
        else:
            task_id = client.post('/runtime/tasks', json={'prompt': '第一轮'}).raise_for_status().json()['task_id']
        path = f'/runtime/tasks/{task_id}'
        start_status = {'recover': 'running', 'followup': 'completed', 'retry': 'failed', 'endpoint': 'completed'}[action]
        original_trace = trace_at(client, start_status)
        route = 'followup' if action == 'endpoint' else action
        body = {'prompt': '继续'} if route == 'followup' else {}
        original_calls = list(received)

    if action == 'endpoint':
        set_endpoint(2, 'initial-fixture-key')
    with client_for('original' if action == 'endpoint' else 'replacement') as client:
        refusal = client.post(f'{path}/{route}', json=body)
        assert refusal.status_code == 409
        assert client.get(f'{path}/trace').raise_for_status().json() == original_trace
        assert received == original_calls

    if action == 'endpoint':
        set_endpoint(1, 'rotated-fixture-key')
    with client_for('original') as client:
        client.post(f'{path}/{route}', json=body).raise_for_status()
        recovered = trace_at(client, 'completed')
        assert received == original_calls + ['original']
        assert [call['model_selection']['model'] for call in recovered['model_calls']] == received


@pytest.mark.parametrize('model_id', ['deepseek-flash', 'deepseek-v4-pro'])
@pytest.mark.parametrize('thinking_level', ['off', 'high', 'max'])
@pytest.mark.parametrize('output_limit', [2048, 131072])
def test_official_deepseek_metadata_controls_real_pi_request(tmp_path, model_id, thinking_level, output_limit):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from personal_ai.adapters.pi.profiles import ModelProfile
    from personal_ai.adapters.pi.runner import PI_SETTINGS, PiRunner

    profile = ModelProfile(endpoint='deepseek', base_url='https://api.deepseek.com',
                           protocol='openai-completions', credential_env='FIXTURE_API_KEY', model=model_id,
                           context_window=1000000, max_output_tokens=output_limit, thinking_level=thinking_level)
    requests = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': model_id,
                     'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': '通过'},
                                  'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    agent_dir = tmp_path / 'pi'
    agent_dir.mkdir()
    (agent_dir / 'settings.json').write_text(json.dumps(PI_SETTINGS | {'defaultThinkingLevel': thinking_level}))
    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as endpoint:
        # 将官方模型元数据送入真实 Pi，仅把网络目标换成本地记录端点。
        (agent_dir / 'models.json').write_text(json.dumps({'providers': {'fixture': {
            'baseUrl': f'http://127.0.0.1:{endpoint.server_port}/v1', 'api': 'openai-completions',
            'apiKey': 'fixture-key', 'models': [profile.pi_model()],
        }}}))
        thread = Thread(target=endpoint.serve_forever, daemon=True)
        thread.start()
        try:
            runner = PiRunner(tmp_path, 'fixture', model_id, None, agent_dir=agent_dir)
            budget = asyncio.run(runner.budget())
            assert budget.thinking_level == thinking_level
            assert budget.output_reserve == profile.effective_output_tokens
            assert asyncio.run(runner('只回复通过。')) == '通过'
        finally:
            endpoint.shutdown()
            thread.join()
    request, = requests
    assert request['max_tokens'] == profile.effective_output_tokens
    assert request['thinking'] == {'type': 'disabled' if thinking_level == 'off' else 'enabled'}
    assert request.get('reasoning_effort') == (None if thinking_level == 'off' else thinking_level)


def test_deepseek_metadata_is_not_assumed_for_custom_models_or_relays():
    from personal_ai.adapters.pi.profiles import ModelProfile

    profile = ModelProfile(endpoint='deepseek', base_url='https://api.deepseek.com',
                           protocol='openai-completions', credential_env='FIXTURE_API_KEY', model='unknown-model',
                           context_window=64000, max_output_tokens=2048)
    assert 'reasoning' not in profile.pi_model()
    relay = profile.model_copy(update={'base_url': 'https://relay.example/v1', 'model': 'deepseek-flash'})
    assert 'reasoning' not in relay.pi_model()


def test_basic_profile_keeps_legacy_fingerprint_and_effective_options_change_it(monkeypatch):
    from hashlib import sha256

    from personal_ai.adapters.pi.profiles import ModelProfile

    profile = ModelProfile(endpoint='relay', base_url='https://relay.example/v1',
                           protocol='openai-completions', credential_env='FIXTURE_API_KEY', model='fixture',
                           context_window=64000, max_output_tokens=2048)
    legacy = sha256(profile.model_dump_json(exclude_defaults=True).encode()).hexdigest()
    definition = profile.pi_model()
    # 当前模型声明了图片输入，能力变化应进入指纹。仅基础字段沿用原指纹。
    assert definition['input'] == ['text', 'image']
    assert profile.fingerprint != legacy
    monkeypatch.setattr(ModelProfile, 'pi_model', lambda _: {k: v for k, v in definition.items() if k != 'input'})
    assert profile.fingerprint == legacy
    monkeypatch.setattr(ModelProfile, 'pi_model', lambda _: definition | {
        'reasoning': True, 'compat': {'thinkingFormat': 'deepseek', 'supportsStore': False},
    })
    explicit_options = profile.fingerprint
    assert explicit_options != legacy
    monkeypatch.setattr(ModelProfile, 'pi_model', lambda _: {
        'compat': {'supportsStore': False, 'thinkingFormat': 'deepseek'}, 'reasoning': True, **definition,
    })
    assert profile.fingerprint == explicit_options
    monkeypatch.setattr(ModelProfile, 'pi_model', lambda _: definition | {
        'reasoning': True, 'compat': {'thinkingFormat': 'deepseek', 'supportsStore': True},
    })
    assert profile.fingerprint != explicit_options


@pytest.mark.parametrize('endpoint', ['deepseek', 'relay', 'relay-messages'])
def test_flat_environment_loads_multiple_models_with_shared_endpoint_and_per_model_limits(
        tmp_path, monkeypatch, empty_model_environment, endpoint):
    prefix = endpoint.upper().replace('-', '_')
    monkeypatch.setenv(f'{prefix}_API_KEY', 'fixture-private-key')
    monkeypatch.setenv(f'{prefix}_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv(f'{prefix}_MODEL', 'model-primary')
    monkeypatch.setenv(f'{prefix}_CONTEXT_WINDOW', '8192')
    monkeypatch.setenv(f'{prefix}_MAX_OUTPUT_TOKENS', '1024')
    # 稀疏编号、环境变量插入顺序不影响别名或排序。
    monkeypatch.setenv(f'{prefix}_MODEL_10', 'model-tenth')
    monkeypatch.setenv(f'{prefix}_MODEL_2', 'model-second')
    monkeypatch.setenv(f'{prefix}_CONTEXT_WINDOW_2', '4096')
    monkeypatch.setenv(f'{prefix}_MAX_OUTPUT_TOKENS_2', '512')
    monkeypatch.setenv(f'{prefix}_SUPPORTS_TOOLS_2', 'false')
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', f'{endpoint}-2')
    catalog = ModelCatalog.from_environment()
    assert list(catalog.models) == [endpoint, f'{endpoint}-2', f'{endpoint}-10']
    assert catalog.default == f'{endpoint}-2'
    first, second, tenth = catalog.models.values()
    assert first.endpoint_config == second.endpoint_config == tenth.endpoint_config
    assert first.endpoint == second.endpoint == tenth.endpoint == endpoint
    assert second.credential_env == f'{prefix}_API_KEY'
    assert (first.context_window, first.max_output_tokens, first.supports_tools) == (8192, 1024, True)
    assert (second.context_window, second.max_output_tokens, second.supports_tools) == (4096, 512, False)
    assert (tenth.context_window, tenth.max_output_tokens, tenth.supports_tools) == (8192, 1024, True)
    runner = catalog.runner(tmp_path, catalog.default, workspace=tmp_path)
    text = (runner.agent_dir / 'models.json').read_text()
    assert 'fixture-private-key' not in text
    definition = json.loads(text)['providers'][f'personal-{endpoint}']
    assert definition['apiKey'] == f'${prefix}_API_KEY'
    assert [model['id'] for model in definition['models']] == ['model-primary', 'model-second', 'model-tenth']
    assert asyncio.run(runner.budget()).context_window == 4096


@pytest.mark.parametrize(('name', 'value'), [
    ('RELAY_MODEL_1', 'bad-slot'), ('RELAY_MODEL_02', 'bad-slot'),
    ('RELAY_MODEL_2', 'model primary'), ('RELAY_MODEL_2', 'model-primary'),
    ('RELAY_CONTEXT_WINDOW_2', '0'), ('RELAY_CONTEXT_WINDOW_2', 'abc'),
    ('RELAY_MAX_OUTPUT_TOKENS_2', '32000'), ('RELAY_SUPPORTS_TOOLS_2', 'yes'),
])
def test_extra_environment_model_rejects_invalid_slot_or_profile(
        monkeypatch, empty_model_environment, name, value):
    monkeypatch.setenv('RELAY_API_KEY', 'fixture-private-key')
    monkeypatch.setenv('RELAY_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv('RELAY_MODEL', 'model-primary')
    monkeypatch.setenv('RELAY_MODEL_2', 'model-second')
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError) as raised:
        ModelCatalog.from_environment()
    assert 'fixture-private-key' not in str(raised.value)


@pytest.mark.parametrize(('endpoint', 'prefix'), [('relay', 'RELAY'), ('relay-messages', 'RELAY_MESSAGES')])
def test_relay_inherits_direct_output_without_direct_credentials(
        monkeypatch, empty_model_environment, endpoint, prefix):
    monkeypatch.setenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')
    monkeypatch.setenv('DEEPSEEK_MODEL', 'deepseek-flash')
    monkeypatch.setenv(f'{prefix}_API_KEY', 'fixture-key')
    monkeypatch.setenv(f'{prefix}_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv(f'{prefix}_MODEL', 'relay-flash-id')
    monkeypatch.setenv(f'{prefix}_MODEL_2', 'relay-secondary-id')
    monkeypatch.setenv(f'{prefix}_OUTPUT_PROFILE', 'deepseek')
    monkeypatch.setenv(f'{prefix}_MAX_OUTPUT_TOKENS', '4096')
    monkeypatch.setenv(f'{prefix}_MAX_OUTPUT_TOKENS_2', '4096')
    catalog = ModelCatalog.from_environment()
    assert 'deepseek' not in catalog.models
    assert catalog.models[endpoint].pi_model()['maxTokens'] == 8192
    assert catalog.models[f'{endpoint}-2'].pi_model()['maxTokens'] == 8192
    assert catalog.models[endpoint].context_window == 32000

    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture-direct-key')
    monkeypatch.setenv('DEEPSEEK_THINKING_LEVEL', 'high')
    monkeypatch.setenv('DEEPSEEK_MAX_OUTPUT_TOKENS', '12000')
    catalog = ModelCatalog.from_environment()
    assert catalog.selection(endpoint)['max_output_tokens'] == catalog.selection('deepseek')['max_output_tokens'] == 12000
    assert catalog.models[endpoint].effective_thinking_level is None

    monkeypatch.setenv(f'{prefix}_CONTEXT_WINDOW', '10000')
    with pytest.raises(ValueError, match=f'{prefix} 模型配置有误'):
        ModelCatalog.from_environment()


def test_serve_exposes_extra_environment_model_without_catalog_file(
        tmp_path, monkeypatch, empty_model_environment):
    from personal_ai import __main__ as cli

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    state = tmp_path / 'state'
    monkeypatch.setenv('RELAY_API_KEY', 'fixture-private-key')
    monkeypatch.setenv('RELAY_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv('RELAY_MODEL', 'model-primary')
    monkeypatch.setenv('RELAY_MODEL_2', 'model-second')
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', 'relay-2')
    monkeypatch.setattr('sys.argv', ['personal-ai', '--state', str(state), 'serve', '--inbox', str(inbox)])
    apps = []
    monkeypatch.setattr(cli.uvicorn, 'run', lambda app, **_: apps.append(app))
    cli.main()
    token = (state / 'api.token').read_text()
    with TestClient(apps[0], headers={'Authorization': f'Bearer {token}'}) as client:
        models = client.get('/runtime/models').raise_for_status().json()
        assert models['current']['alias'] == 'relay-2'
        assert [(model['alias'], model['endpoint'], model['model']) for model in models['models']] == [
            ('relay', 'relay', 'model-primary'), ('relay-2', 'relay', 'model-second'),
        ]
    path, = state.glob('configured-models/*/models.json')
    assert 'fixture-private-key' not in path.read_text()
    definition = json.loads(path.read_text())['providers']['personal-relay']
    assert [model['id'] for model in definition['models']] == ['model-primary', 'model-second']


@pytest.mark.parametrize('blocker', [
    'none', 'sharing', 'source', 'disabled', 'deleted', 'purged', 'recall_initial', 'recall_frozen',
])
def test_runtime_memory_selection_and_frozen_memory_recheck(tmp_path, monkeypatch, caplog, blocker):
    from hashlib import sha256
    from sqlite3 import OperationalError
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.runtime.context import ContextBudget

    inbox, state = tmp_path / 'inbox', tmp_path / 'state'
    inbox.mkdir()
    state.mkdir()
    monkeypatch.setenv('FIXTURE_API_KEY', 'fixture-secret')
    options = {'endpoint': 'relay', 'base_url': 'http://127.0.0.1:1/v1', 'protocol': 'openai-responses',
               'credential_env': 'FIXTURE_API_KEY', 'context_window': 32000, 'max_output_tokens': 1024}
    catalog = ModelCatalog.model_validate({'default': 'first', 'models': {
        'first': options | {'model': 'first-id'}, 'second': options | {'model': 'second-id'},
    }})
    runner = catalog.runner(state, 'first', workspace=state / 'runtime-workspace')
    store = Store(state / 'tickets.sqlite3')
    memory = Memory(store)
    scope = memory.project_scope(inbox, sha256('甲'.encode()).hexdigest())
    memory_id = memory.remember(MemoryValue(key='stack', text='项目使用 Python', scope=scope, kind='project'))
    received = []
    dispatch_guards = []

    class Adapter:
        def __init__(self, _runner, *, authorize_dispatch, **_kwargs):
            dispatch_guards.append(authorize_dispatch)

        async def send(self, messages, tools):
            received.append(messages)
            return ModelTurn(text='完成')

    async def budget(self, **_kwargs):
        return ContextBudget(32000, 1024)

    monkeypatch.setattr('personal_ai.interfaces.http.api.PiModelAdapter', Adapter)
    monkeypatch.setattr(PiRunner, 'budget', budget)
    headers = {'Authorization': 'Bearer test-token'}
    with TestClient(create_app(state, inbox, 'test-token', runner, model_catalog=catalog), headers=headers) as client:
        def authorize(alias):
            selection = catalog.selection(alias)
            identity = f"{selection['provider']}/{selection['model']}"
            store.set_auto(inbox, True, identity)
            memory.set_sharing(inbox, identity, True)
            return identity

        def unavailable(*_args, **_kwargs):
            raise OperationalError('private database failure detail')

        authorize('first')
        if blocker == 'recall_initial':
            monkeypatch.setattr(Memory, 'active_for', unavailable)
        handle = client.post('/runtime/tasks', json={
            'prompt': '解释 Python 实现', 'goal': '普通事项', 'project_key': '甲',
            'skill_scope': 'research', 'use_default_workflow': True,
        }).raise_for_status().json()
        runtime = RuntimeStore(store)

        async def wait():
            async with asyncio.timeout(3):
                while runtime.task(handle['task_id'])['status'] == 'running':
                    await asyncio.sleep(0.01)

        client.portal.call(wait)
        before = runtime.task(handle['task_id'])
        assert before['status'] == 'completed'
        if blocker == 'recall_initial':
            assert json.loads(before['preference_ids']) == []
            assert len(received) == 1
            assert all('项目使用 Python' not in m.content for m in received[0])
            assert '项目记忆读取失败' in caplog.text
            assert 'private database failure detail' not in caplog.text
            return
        assert json.loads(before['preference_ids']) == [memory_id]
        assert any('项目使用 Python' in m.content for m in received[0] if m.role == 'system')
        identity = authorize('second')
        if blocker == 'sharing':
            memory.set_sharing(inbox, identity, False)
        elif blocker == 'source':
            store.set_auto(inbox, False, identity)
        elif blocker == 'disabled':
            memory.disable(memory_id)
        elif blocker in {'deleted', 'purged'}:
            client.post(f'/memories/{memory_id}/delete').raise_for_status()
            if blocker == 'purged':
                client.request('DELETE', f'/memories/{memory_id}',
                               json={'confirmation': f'DELETE MEMORY {memory_id}'}).raise_for_status()
            diagnostics = client.get('/memories', params={'task_id': handle['task_id']}).raise_for_status().json()
            assert diagnostics['items'] == []
            assert diagnostics['task_memory_ids'] == [memory_id]
            assert diagnostics['diagnostics']['currently_eligible_ids'] == []
            reason = '记忆已逻辑删除' if blocker == 'deleted' else '冻结记录已不存在或不在当前范围中'
            assert diagnostics['diagnostics']['filtered'] == [{'id': memory_id, 'reason': reason}]
        elif blocker == 'recall_frozen':
            monkeypatch.setattr(Memory, 'active_for', unavailable)
        if blocker in {'deleted', 'purged', 'recall_frozen'}:
            from personal_ai.domain.calls import ModelDispatchBlocked

            with pytest.raises(ModelDispatchBlocked) as blocked:
                dispatch_guards[0](handle['task_id'])
            assert blocked.value.reason == 'memory_not_authorized'
        response = client.put(f"/runtime/tasks/{handle['task_id']}/model", json={'alias': 'second'})
        assert response.status_code == (200 if blocker == 'none' else 409)
        after = runtime.task(handle['task_id'])
        assert after['model_selection']['alias'] == ('second' if blocker == 'none' else 'first')
        assert after['preference_ids'] == before['preference_ids']
        assert len(received) == 1


def test_responses_reasoning_is_opt_in_and_part_of_configuration(monkeypatch, empty_model_environment):
    from personal_ai.adapters.pi.profiles import ModelCatalog

    monkeypatch.setenv('RELAY_API_KEY', 'fixture-key')
    monkeypatch.setenv('RELAY_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv('RELAY_MODEL', 'fixture')
    monkeypatch.setenv('RELAY_MODEL_2', 'fixture-secondary')
    before = ModelCatalog.from_environment()
    assert 'reasoning' not in before.models['relay'].pi_model()

    monkeypatch.setenv('RELAY_RESPONSES_REASONING', 'true')
    monkeypatch.setenv('RELAY_RESPONSES_REASONING_2', 'false')
    after = ModelCatalog.from_environment()
    assert after.models['relay'].pi_model()['reasoning'] is True
    assert after.selection('relay')['configuration'] != before.selection('relay')['configuration']
    assert after.selection('relay-2') == before.selection('relay-2')

    monkeypatch.setenv('RELAY_PROTOCOL', 'openai-completions')
    with pytest.raises(ValueError, match='RELAY 模型配置有误'):
        ModelCatalog.from_environment()


def test_status_routes_balance_by_default_or_frozen_task_model(tmp_path, monkeypatch, empty_model_environment):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    state = tmp_path / 'state'
    workspace = state / 'runtime-workspace'
    workspace.mkdir(parents=True)
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fake-deepseek')
    monkeypatch.setenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com/v1')
    monkeypatch.setenv('DEEPSEEK_MODEL', 'configured-deepseek')
    monkeypatch.setenv('RELAY_API_KEY', 'fake-deepseek')
    monkeypatch.setenv('RELAY_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv('RELAY_MODEL', 'configured-deepseek')
    monkeypatch.setenv('KIMI_API_KEY', 'fake-kimi')
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', 'kimi')
    catalog = ModelCatalog.from_environment()
    runner = catalog.runner(state, catalog.default, workspace=workspace)
    calls = []

    def query(route, key):
        calls.append((route, key))
        if len(calls) == 3:
            return {'status': 'unavailable', 'reason': 'query_failed'}
        if len(calls) == 4:
            return {'status': 'unavailable', 'reason': 'auth'}
        return {'status': 'available', 'value': '0', 'currency': 'CNY',
                'checked_at': '2026-11-30T00:00:00+00:00'}

    monkeypatch.setattr('personal_ai.interfaces.http.api.query_balance', query)
    with TestClient(create_app(state, inbox, 'test-token', runner, model_catalog=catalog)) as client:
        assert client.get('/runtime/model-balance').status_code in (401, 403)
        client.headers['Authorization'] = 'Bearer test-token'
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        task_id = runtime.create_task('测试状态', model_selection=catalog.selection('deepseek'))
        runtime.create_session(task_id)
        path = f'/runtime/tasks/{task_id}'
        assert client.get(path).raise_for_status().json()['usage']['account_balance']['reason'] == 'not_checked'
        assert calls == []
        assert client.get('/runtime/model-balance?refresh=false').json()['reason'] == 'not_checked'
        assert client.get('/runtime/model-balance').json()['value'] == '0'
        assert client.get('/runtime/model-balance?refresh=false').json()['value'] == '0'
        checked = client.get('/runtime/model-balance?alias=deepseek').json()
        # The same model ID and credential cannot share a cache across origins.
        relay_path = '/runtime/model-balance?alias=relay'
        assert client.get(relay_path + '&refresh=false').json()['reason'] == 'not_checked'
        assert client.get(path).json()['usage']['account_balance'] == checked
        assert client.get(path + '?refresh_balance=true').json()['usage']['account_balance'] == checked | {'stale': True}
        assert client.get(path + '?refresh_balance=true').json()['usage']['account_balance']['reason'] == 'auth'
        assert client.get(path).json()['usage']['account_balance']['reason'] == 'auth'
        monkeypatch.setenv('KIMI_API_KEY', 'rotated-kimi')
        assert client.get('/runtime/model-balance?refresh=false').json()['reason'] == 'not_checked'
        monkeypatch.delenv('KIMI_API_KEY')
        assert client.get('/runtime/model-balance').json()['reason'] == 'missing_key'
        assert client.get(relay_path).json()['value'] == '0'
        assert client.get(path).json()['usage']['account_balance']['reason'] == 'auth'
    assert calls == [(('kimi', 'https://api.moonshot.cn'), 'fake-kimi'),
                     *[(('deepseek', 'https://api.deepseek.com'), 'fake-deepseek')] * 3,
                     (('new_api', 'https://relay.example'), 'fake-deepseek')]


def test_slow_balance_refresh_cannot_restore_balance_after_newer_auth_denial(
    tmp_path, monkeypatch, empty_model_environment,
):
    from threading import Event

    from httpx import ASGITransport, AsyncClient

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    monkeypatch.setenv('KIMI_API_KEY', 'fake-kimi')
    catalog = ModelCatalog.from_environment()
    state = tmp_path / 'state'
    workspace = state / 'runtime-workspace'
    workspace.mkdir(parents=True)
    runner = catalog.runner(state, catalog.default, workspace=workspace)
    first_started = Event()
    first_can_finish = Event()
    denied = {'status': 'unavailable', 'reason': 'auth'}

    def query(route, key):
        if first_started.is_set():
            return denied
        first_started.set()
        assert first_can_finish.wait(5)
        return {'status': 'available', 'value': '5', 'currency': 'CNY',
                'checked_at': '2026-11-30T00:00:00+00:00'}

    monkeypatch.setattr('personal_ai.interfaces.http.api.query_balance', query)
    app = create_app(state, inbox, 'test-token', runner, model_catalog=catalog)

    async def run():
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                               headers={'Authorization': 'Bearer test-token'}) as client:
            path = '/runtime/model-balance'
            first = asyncio.create_task(client.get(path))
            try:
                assert await asyncio.to_thread(first_started.wait, 5)
                assert (await client.get(path)).raise_for_status().json() == denied
            finally:
                first_can_finish.set()
                response = await first
            assert (await client.get(path + '?refresh=false')).raise_for_status().json() == denied
            assert response.raise_for_status().json() == denied

    asyncio.run(run())

@pytest.mark.parametrize('level,expected', [('off', 8192), ('low', 65536), ('high', 65536), ('max', 131072)])
def test_deepseek_mode_output_budget_is_capped_and_stable(level, expected):
    from personal_ai.adapters.pi.profiles import ModelProfile
    base = dict(endpoint='deepseek', base_url='https://api.deepseek.com', protocol='openai-completions',
                credential_env='FIXTURE_API_KEY', model='deepseek-flash', context_window=1000000,
                max_output_tokens=384000, thinking_level=level)
    profile = ModelProfile(**base)
    assert profile.pi_model()['maxTokens'] == expected
    assert profile.pi_model()['maxTokens'] == expected
    assert ModelProfile(**(base | {'max_output_tokens': 4096})).pi_model()['maxTokens'] == 4096
    off = ModelProfile(**(base | {'thinking_level': 'off'}))
    if level != 'off':
        assert off.fingerprint != profile.fingerprint
    relay = ModelProfile(**(base | {'base_url': 'https://relay.example', 'protocol': 'openai-responses',
                                   'responses_reasoning': True}))
    assert relay.pi_model()['maxTokens'] == 384000


def test_thinking_environment_and_model_override(tmp_path, monkeypatch, empty_model_environment):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture')
    monkeypatch.setenv('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')
    monkeypatch.setenv('DEEPSEEK_MODEL', 'deepseek-flash')
    monkeypatch.setenv('DEEPSEEK_THINKING_LEVEL', 'high')
    monkeypatch.setenv('DEEPSEEK_MODEL_2', 'deepseek-v4-pro')
    monkeypatch.setenv('DEEPSEEK_THINKING_LEVEL_2', 'max')
    catalog = ModelCatalog.from_environment()
    assert catalog.selection('deepseek')['max_output_tokens'] == 65536
    assert catalog.selection('deepseek-2')['max_output_tokens'] == 131072
    first = catalog.runner(tmp_path, 'deepseek', workspace=tmp_path)
    second = catalog.runner(tmp_path, 'deepseek-2', workspace=tmp_path)
    assert first.agent_dir != second.agent_dir
    assert first._prepare_environment()['PERSONAL_AI_THINKING_LEVEL'] == 'high'
    assert second._prepare_environment()['PERSONAL_AI_THINKING_LEVEL'] == 'max'
    monkeypatch.setenv('DEEPSEEK_THINKING_LEVEL_2', 'low')
    with pytest.raises(ValueError):
        ModelCatalog.from_environment()


@pytest.mark.parametrize(('enabled', 'level', 'expected', 'output_tokens'), [
    (False, None, None, 8192), (False, 'off', None, 4096),
    (True, 'off', 'none', 4096), (True, 'high', 'high', 4096),
])
def test_responses_thinking_control_reaches_real_pi_http_request(tmp_path, enabled, level, expected, output_tokens):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from personal_ai.adapters.pi.profiles import ModelProfile
    from personal_ai.adapters.pi.runner import PI_SETTINGS, PiRunner, WorkerError

    requests = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"local request capture","type":"invalid_request_error"}}')

    agent_dir = tmp_path / 'pi'
    agent_dir.mkdir()
    settings = PI_SETTINGS if level is None else PI_SETTINGS | {'defaultThinkingLevel': level}
    (agent_dir / 'settings.json').write_text(json.dumps(settings))
    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as endpoint:
        profile = ModelProfile(endpoint='relay', base_url=f'http://127.0.0.1:{endpoint.server_port}/v1',
                               protocol='openai-responses', credential_env='FIXTURE_API_KEY', model='fixture',
                               context_window=32000, max_output_tokens=output_tokens,
                               responses_reasoning=enabled, thinking_level=level)
        (agent_dir / 'models.json').write_text(json.dumps({'providers': {'fixture': {
            'baseUrl': profile.base_url, 'api': profile.protocol,
            'apiKey': 'synthetic-test-key', 'models': [profile.pi_model()],
        }}}))
        thread = Thread(target=endpoint.serve_forever, daemon=True)
        thread.start()
        try:
            runner = PiRunner(tmp_path, 'fixture', 'fixture', None, agent_dir=agent_dir,
                              default_thinking_level=level)
            budget = asyncio.run(runner.budget())
            assert (budget.context_window, budget.output_reserve, budget.thinking_level) == (32000, output_tokens, level or 'off')
            with pytest.raises(WorkerError):
                asyncio.run(runner.for_evaluation(budget.thinking_level)('只用于本地请求参数核对。'))
        finally:
            endpoint.shutdown()
            thread.join()
    request, = requests
    assert request['max_output_tokens'] == output_tokens
    if expected is None:
        assert 'reasoning' not in request
    else:
        assert request['reasoning']['effort'] == expected


def test_launcher_relay_ids_override_file_without_rewriting_profiles(tmp_path, monkeypatch, empty_model_environment):
    profile = dict(endpoint='relay', base_url='https://relay.example/v1', protocol='openai-responses',
                   credential_env='RELAY_API_KEY', model='original', context_window=64000, max_output_tokens=4096)
    catalog = ModelCatalog(default='relay-2', models={'relay': profile, 'relay-2': profile | {'model': 'backup'}})
    monkeypatch.setenv('RELAY_MODEL', '   ')
    assert catalog.with_launcher_overrides() == catalog
    monkeypatch.setenv('RELAY_MODEL', 'new-id')
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', 'relay')
    effective = catalog.with_launcher_overrides()
    assert effective.default == 'relay'
    assert effective.models['relay'].model_dump() == catalog.models['relay'].model_dump() | {'model': 'new-id'}
    assert effective.models['relay-2'] == catalog.models['relay-2']
    assert catalog.models['relay'].model == 'original'
    assert effective.models['relay'].fingerprint != catalog.models['relay'].fingerprint
    runner = effective.runner(tmp_path, 'relay', workspace=tmp_path, require_credential=False)
    provider = json.loads((runner.agent_dir / 'models.json').read_text())['providers']['personal-relay']
    assert {item['id'] for item in provider['models']} == {'new-id', 'backup'}
    monkeypatch.setenv('RELAY_MODEL_2', 'new-id')
    with pytest.raises(ValueError, match='重复'):
        catalog.with_launcher_overrides()
    monkeypatch.setenv('RELAY_MODEL_2', 'other')
    assert catalog.with_launcher_overrides().models['relay-2'].model == 'other'
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL', 'missing')
    with pytest.raises(ValueError, match='PERSONAL_AI_DEFAULT_MODEL'):
        catalog.with_launcher_overrides()
