import json

from fastapi.testclient import TestClient

from personal_ai.adapters.pi import model_discovery
from personal_ai.adapters.pi.profiles import ModelCatalog
from personal_ai.interfaces.http import api


AUTH = {'Authorization': 'Bearer fixture-token'}


def test_model_directory_reads_only_configured_endpoint_and_rejects_redirect(monkeypatch):
    signals = []

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, size):
            assert size == 2_000_001
            return json.dumps({'data': [{'id': 'new-model', 'limit': {'context': 100000}, 'supports_tools': True},
                                        {'id': 'new-model'}, {'id': 'bad\x1b'}]}).encode()

    class Opener:
        def open(self, request, timeout):
            signals.append((request.full_url, request.get_method(), request.get_header('X-api-key')))
            return Reply()

    def opener(handler):
        assert handler.redirect_request(None, None, 302, '', {}, 'https://other.invalid') is None
        return Opener()

    monkeypatch.setattr(model_discovery, 'build_opener', opener)
    models = model_discovery.fetch_models('https://relay.example/anthropic/v1/messages', 'anthropic-messages', 'key')
    assert signals == [('https://relay.example/anthropic/v1/models', 'GET', 'key')]
    assert models == {'new-model': {'context_window': 100000, 'max_output_tokens': None, 'supports_tools': True}}


def test_key_only_deepseek_bootstraps_from_directory(monkeypatch):
    for key in ('DEEPSEEK_BASE_URL', 'DEEPSEEK_MODEL', 'DEEPSEEK_PROTOCOL', 'PERSONAL_AI_DEFAULT_MODEL'):
        monkeypatch.delenv(key, raising=False)
    for alias in ('openai', 'anthropic', 'kimi', 'qwen', 'relay', 'relay_messages'):
        monkeypatch.delenv(alias.upper() + '_API_KEY', raising=False)
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'direct-key')

    def fetch(base_url, protocol, key):
        assert (base_url, protocol, key) == ('https://api.deepseek.com', 'openai-completions', 'direct-key')
        return {'deepseek-v4-pro': {}, 'deepseek-flash': {}}

    monkeypatch.setattr(model_discovery, 'fetch_models', fetch)
    catalog = ModelCatalog.from_environment(discover_default=model_discovery.discover_default)
    model = catalog.models[catalog.default]
    assert (model.model, model.context_window, model.max_output_tokens) == ('deepseek-flash', 1_000_000, 384_000)


def test_model_directory_preserves_local_config_and_frozen_versions_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv('RELAY_TEST_API_KEY', 'relay-fixture')
    monkeypatch.setenv('OTHER_TEST_API_KEY', 'other-fixture')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    endpoint = {'endpoint': 'relay', 'base_url': 'https://relay.example/v1', 'protocol': 'openai-responses',
                'credential_env': 'RELAY_TEST_API_KEY', 'context_window': 96000, 'max_output_tokens': 8192}
    base = {'default': 'relay', 'models': {'relay': endpoint | {'model': 'old'},
            'other': endpoint | {'endpoint': 'other', 'model': 'separate', 'base_url': 'https://other.example/v1',
                                 'credential_env': 'OTHER_TEST_API_KEY'}}}
    checks = []
    directory_items = {'old': {'context_window': 12345}, 'fresh': {'context_window': 96000}, 'unknown': {}}

    def fetch(url, protocol, key):
        checks.append((url, protocol, key))
        return directory_items

    monkeypatch.setattr(api, 'fetch_models', fetch)

    def app(configuration=base):
        catalog = ModelCatalog.model_validate(configuration)
        runner = catalog.runner(tmp_path, catalog.default, workspace=inbox)
        return api.create_app(tmp_path, inbox, 'fixture-token', runner, model_catalog=catalog, interval=60), catalog

    application, catalog = app()
    path = '/runtime/model-directory?alias=relay'
    with TestClient(application, headers=AUTH) as client:
        menu = client.get('/runtime/models').raise_for_status().json()
        assert [x['model'] for x in menu['models']] == ['old', 'separate']
        assert not checks
        assert client.get(path, headers={'Authorization': 'Bearer wrong'}).status_code == 401
        assert [x['model'] for x in client.get(path).raise_for_status().json()['models']] == ['fresh', 'unknown']
        existing = client.post(path, json={'model': 'old', 'max_output_tokens': 32000}).raise_for_status().json()
        assert existing['max_output_tokens'] == 8192
        unknown = client.post(path, json={'model': 'unknown'}).raise_for_status().json()
        assert unknown['output_target'] == 32000 and unknown['max_output_tokens'] == 23808
        fresh = client.post(path, json={'model': 'fresh'}).raise_for_status().json()
        assert fresh['max_output_tokens'] == 32000 and fresh['supports_tools'] is False
        assert fresh['limit_sources'] == {'context_window': 'api', 'max_output_tokens': 'temporary'}
        manual = client.post(path, json={'model': 'fresh', 'max_output_tokens': 18000,
                                         'supports_tools': True}).raise_for_status().json()
        assert manual['limit_sources']['max_output_tokens'] == 'manual'
        directory_items['fresh']['max_output_tokens'] = 25000
        directory_items['unknown'] = {'context_window': 96000, 'max_output_tokens': 40000}
        client.get(path).raise_for_status()
        assert client.post(path, json={'model': 'fresh'}).raise_for_status().json()['alias'] == manual['alias']
        refreshed = client.post(path, json={'model': 'unknown'}).raise_for_status().json()
        assert refreshed['max_output_tokens'] == 40000 and refreshed['alias'] != unknown['alias']
        assert catalog.selection(unknown['alias'])['max_output_tokens'] == 23808
        assert catalog.selection(fresh['alias'])['max_output_tokens'] == 32000
        frozen = catalog.runner(tmp_path, fresh['alias'], workspace=inbox)
        models = json.loads((frozen.agent_dir / 'models.json').read_text())['providers']['personal-relay']['models']
        assert [x['maxTokens'] for x in models if x['id'] == 'fresh'] == [32000]
    assert checks == [('https://relay.example/v1', 'openai-responses', 'relay-fixture')] * 2
    restarted, reloaded = app()
    with TestClient(restarted, headers=AUTH) as client:
        options = client.get('/runtime/models').raise_for_status().json()['models']
        aliases = {x['alias'] for x in options}
        assert {manual['alias'], refreshed['alias']} <= aliases
        assert not {fresh['alias'], unknown['alias']} & aliases
        assert reloaded.selection(fresh['alias'])['max_output_tokens'] == 32000
    changed, _ = app(base | {'models': base['models'] | {'relay': base['models']['relay'] | {'base_url': 'https://new.example/v1'}}})
    with TestClient(changed, headers=AUTH) as client:
        assert [x['alias'] for x in client.get('/runtime/models').raise_for_status().json()['models']] == ['relay', 'other']


def test_outpost_dev_bootstraps_and_selects_discovered_model(tmp_path):
    import os
    from pathlib import Path
    import shutil
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    received = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            received.append((self.command, self.path))
            body = json.dumps({'data': [{'id': 'first-model', 'context_window': 96000},
                                        {'id': 'second-model', 'context_window': 96000}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            received.append((self.command, self.path, request['model'], request.get('max_tokens', request.get('max_completion_tokens'))))
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': request['model'],
                     'choices': [{'index': 0, 'finish_reason': 'stop',
                                  'delta': {'role': 'assistant', 'content': '候选模型调用成功'}}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
        Thread(target=provider.serve_forever, daemon=True).start()
        repo = Path(__file__).resolve().parents[2]
        for name in ('outpost.sh', 'outpost-dev.sh'):
            if (repo / name).is_file():
                shutil.copy2(repo / name, tmp_path)
        for name in ('src', 'node_modules'):
            (tmp_path / name).symlink_to(repo / name, target_is_directory=True)
        (tmp_path / '.venv').symlink_to(Path(sys.prefix), target_is_directory=True)
        (tmp_path / '.env').write_text(
            f'RELAY_API_KEY=fixture\nRELAY_BASE_URL=http://127.0.0.1:{provider.server_port}/v1\n'
            'RELAY_PROTOCOL=openai-completions\nPERSONAL_AI_DEFAULT_MODEL=relay\n')
        env = {k: v for k, v in os.environ.items() if not (k.endswith('_API_KEY') or k.startswith(('RELAY_', 'PERSONAL_AI_')))}
        env.update(UV_CACHE_DIR=str(tmp_path / 'uv-cache'), OUTPOST_LAUNCH_MODE='dev')
        launcher = tmp_path / 'outpost-dev.sh'
        if not launcher.is_file():
            launcher = tmp_path / 'outpost.sh'
        try:
            proc = subprocess.run([launcher, '--max-model-calls', '1'], cwd=tmp_path, env=env,
                                  input='/model\n2\n1\n你好\n/exit\n', text=True, capture_output=True, timeout=30)
        finally:
            provider.shutdown()
    log = proc.stdout + proc.stderr
    assert proc.returncode == 0, log
    assert '查看全部候选' in log and 'second-model' in log
    assert '你已切换到 second-model' in log and '候选模型调用成功' in log
    assert 'Token（临时值）' not in log
    assert received == [('GET', '/v1/models'), ('GET', '/v1/models'),
                        ('POST', '/v1/chat/completions', 'second-model', 32000)]


def test_relay_keeps_web_key_out_of_model_catalog(monkeypatch):
    monkeypatch.setenv('PERSONAL_AI_DEFAULT_MODEL','relay')
    monkeypatch.setenv('RELAY_API_KEY', 'fixture')
    monkeypatch.setenv('RELAY_MODEL', 'example')
    monkeypatch.setenv('RELAY_BASE_URL', 'https://relay.example/v1')
    monkeypatch.setenv('DEEPSEEK_API_KEY','web-only')
    catalog = ModelCatalog.from_environment(discover_default=lambda *args: (_ for _ in ()).throw(AssertionError()))
    assert catalog.default == 'relay' and 'deepseek' not in catalog.models
