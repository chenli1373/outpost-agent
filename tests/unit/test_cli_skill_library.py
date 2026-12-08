from io import BytesIO
import json
import sys

import pytest

from personal_ai import __main__ as cli


@pytest.mark.parametrize('arguments,method,path,personal', [
    (['install-skill', 'reader'], 'POST', '/skill-library/local', False),
    (['install-skill', 'reader', '--personal', '--alias', 'my-reader', '--rules', 'rules.md'], 'POST', '/skill-library/local', True),
    (['installed-skills'], 'GET', '/skill-library', None),
    (['skill-identities'], 'GET', '/skill-identities', None),
    (['attach-skill-rules', 'installed-example', 'rules.md'], 'POST', '/skill-library/installed-example/acceptance-rules', None),
    (['installed-skill', 'installed-example'], 'GET', '/skill-library/installed-example', None),
])
def test_library_cli_uses_authenticated_api(tmp_path, monkeypatch, arguments, method, path, personal):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), *arguments])
    calls = []

    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"status":"pending"}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.get_method() == method
    assert call.full_url.endswith(path)
    assert call.get_header('Authorization') == 'Bearer test-token'
    if personal is not None:
        body = json.loads(call.data)
        assert body == {'directory': str(tmp_path / 'reader'), 'personal': personal,
                        'alias': 'my-reader' if personal else None} | (
                            {'rules_path': str(tmp_path / 'rules.md')} if personal else {})
    assert not (state / 'tickets.sqlite3').exists()


def test_personal_fork_cli_requires_alias_and_calls_api(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'fork-personal-skill',
                                     'installed-upstream', '--alias', 'my-reader'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"status":"pending"}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.full_url.endswith('/skill-library/installed-upstream/personal-fork')
    assert call.get_method() == 'POST'
    assert json.loads(call.data) == {'alias': 'my-reader'}


@pytest.mark.parametrize('arguments', [
    ['install-skill', 'reader'],
    ['fork-personal-skill', 'installed-upstream', '--alias', 'my-reader'],
])
@pytest.mark.parametrize('failure_kind', ['timeout', 'truncated', 'unavailable', 'conflict'])
def test_install_uncertain_result_is_queried_without_replay(tmp_path, monkeypatch, arguments, failure_kind):
    from http.client import IncompleteRead
    from urllib.error import HTTPError

    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), '--port', '8199', *arguments])
    calls = []

    class Opener:
        def open(self, request, *, timeout):
            calls.append((request, timeout))
            if failure_kind == 'timeout':
                raise TimeoutError('timeout')
            if failure_kind == 'truncated':
                raise IncompleteRead(b'{')
            code = 503 if failure_kind == 'unavailable' else 409
            raise HTTPError(request.full_url, code, 'failed', {}, BytesIO(b'{"detail":"source conflict"}'))

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as caught:
        cli.main()
    message = str(caught.value)
    assert len(calls) == 1
    if failure_kind == 'conflict':
        assert 'source conflict' in message and '结果未确认' not in message
    else:
        assert '结果未确认' in message and 'installed-skills' in message
        assert str(state) in message and '8199' in message


def test_installed_trial_cli_keeps_explicit_version_and_criteria(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'runtime-submit', '解释项目',
        '--skill-scope', 'installed', '--skill-version', 'installed-reader', '--skill-trial',
        '--skill-trial-criteria', '说明入口和调用链', '--model-call-limit', '2'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"task_id":1}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    body = json.loads(call.data)
    assert body['skill_scope'] == 'installed' and body['skill_version'] == 'installed-reader'
    assert body['skill_trial'] is True and body['skill_trial_criteria'] == '说明入口和调用链'
    assert body['model_call_limit'] == 2


def test_confirm_trial_cli_sends_explicit_evidence(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'confirm-skill-trial', 'installed-reader',
        '--task-id', '1', '--artifact-id', '2', '--note', '逐项核对通过', '--confirm'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"status":"verified"}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.full_url.endswith('/skill-library/installed-reader/confirm-trial')
    assert json.loads(call.data) == {'task_id': 1, 'artifact_id': 2, 'note': '逐项核对通过', 'confirm': True}


def test_runtime_cli_explicit_references_use_existing_api_without_copying(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'runtime-submit', '解释项目',
        '--reference', 'project', '--reference', 'workflow', '--reference', 'project',
        '--reference-configuration', 'a' * 64])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"task_id":1}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    body = json.loads(call.data)
    assert body['references'] == [str(tmp_path / 'project'), str(tmp_path / 'workflow')]
    assert body['reference_configuration'] == 'a' * 64
    assert not (tmp_path / 'project').exists()
    assert not (tmp_path / 'workflow').exists()


@pytest.mark.parametrize('command,method,path', [
    ('enable-installed-skill', 'PUT', '/installed-skill-bindings'),
    ('disable-installed-skill', 'POST', '/installed-skill-bindings/disable'),
    ('rollback-installed-skill', 'POST', '/installed-skill-bindings/rollback'),
])
def test_project_binding_cli_uses_shared_api(tmp_path, monkeypatch, command, method, path):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), command, '项目甲', 'installed-reader'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"changed":true}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.full_url.endswith(path) and call.get_method() == method
    assert json.loads(call.data)['project_key'] == '项目甲'
    assert json.loads(call.data)['version'] == 'installed-reader'


def test_restore_cli_requires_explicit_confirmation_and_calls_api(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'restore-installed-skill', 'installed-reader', '--confirm'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"changed":true}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.get_method() == 'POST'
    assert call.full_url.endswith('/skill-library/installed-reader/restore')


def test_rollback_cli_preserves_expected_current_version(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state),
        'rollback-installed-skill', '项目甲', 'installed-old', '--expected-version', 'installed-current'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"changed":true}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert json.loads(call.data) == {'project_key': '项目甲', 'version': 'installed-old',
                                    'expected_version': 'installed-current'}


@pytest.mark.parametrize('arguments', [
    ['install-skill', '--url', 'https://github.com/o/r/tree/main/skills/x'],
    ['install-skill', '--repo', 'o/r', '--path', 'x'],
    ['inspect-github-skill', '--repo', 'o/r', '--path', 'x'],
])
def test_retired_remote_skill_cli_rejects_before_api(tmp_path, monkeypatch, arguments):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), *arguments])
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: pytest.fail('不得发送安装请求'))
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 2


@pytest.mark.parametrize('arguments,method,path,body', [
    (['revise-skill', '--installed', '--project-key', '项目甲', '--task-id', '1', '--artifact-id', '2', '按主题分点。'],
     'POST', '/runtime/tasks/1/skill-revisions',
     {'project_key': '项目甲', 'artifact_id': 2, 'feedback': '按主题分点。', 'editable_paths': ['SKILL.md']}),
    (['revise-skill', '--installed', '--expected-revision', '3', '--project-key', '项目甲', '--task-id', '1', '--artifact-id', '2', '按主题分点。'],
     'POST', '/runtime/tasks/1/skill-revisions',
     {'project_key': '项目甲', 'artifact_id': 2, 'feedback': '按主题分点。', 'editable_paths': ['SKILL.md'], 'expected_revision': 3}),
    (['skill-revisions', '--task-id', '1'], 'GET', '/runtime/tasks/1/skill-revisions', None),
    (['revise-skill', '--installed', '--presentation-only', '--project-key', '项目甲', '--task-id', '1', '--artifact-id', '2', '按主题分点。'],
     'POST', '/runtime/tasks/1/skill-revisions',
     {'project_key': '项目甲', 'artifact_id': 2, 'feedback': '按主题分点。', 'editable_paths': ['SKILL.md'], 'presentation_only': True}),
    (['skill-revision', '2', '--installed'], 'GET', '/skill-library/revisions/2', None),
    (['compare-skill-revision-original', '2', '--allow-model-evaluation', '--call-limit', '16', '--include-holdouts'],
     'POST', '/skill-library/revisions/2/original-comparison',
     {'allow_model_evaluation': True, 'call_limit': 16, 'include_adjacent': True, 'include_holdouts': True}),
    (['preview-installed-skill-publication', '2', '--evaluation-id', '3'],
     'GET', '/skill-library/revisions/2/publication-approval/3', None),
    (['publish-installed-skill-revision', '2', '--evaluation-id', '3', '--approval-digest', 'a' * 64],
     'POST', '/skill-library/revisions/2/publish', {'evaluation_id': 3, 'approval_digest': 'a' * 64}),
    (['publish-installed-skill-revision', '2', '--evaluation-id', '3', '--expected-policy-revision', '1'],
     'POST', '/skill-library/revisions/2/publish', {'evaluation_id': 3, 'expected_policy_revision': 1}),
    (['installed-skill-auto-revision-policy', 'installed-v1', '--project-key', 'project'],
     'GET', '/skill-library/installed-v1/auto-revision-policy?project_key=project', None),
    (['installed-skill-auto-revision-policy', 'installed-v1', '--project-key', 'project', '--enabled', 'false', '--expected-revision', '2'],
     'PUT', '/skill-library/installed-v1/auto-revision-policy',
     {'project_key': 'project', 'enabled': False, 'expected_revision': 2}),
])
def test_personal_revision_cli_uses_formal_api(tmp_path, monkeypatch, arguments, method, path, body):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), *arguments])
    calls = []

    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"status":"prepared","published":false}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.get_method() == method
    assert call.full_url.endswith(path)
    assert (json.loads(call.data) if call.data else None) == body
    assert call.get_header('Authorization') == 'Bearer test-token'


def test_personal_revision_cli_rejects_missing_original_artifact(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', 'revise-skill', '--installed', '--project-key', '项目甲',
                                    '--task-id', '1', '按主题分点。'])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


@pytest.mark.parametrize('arguments,path,body', [
    (['run-installed-skill-revision', '2', '--allow-model-revision', '--call-limit', '6'],
     '/skill-library/revisions/2/run', {'allow_model_revision': True, 'call_limit': 6}),
    (['run-installed-skill-revision', '2', '--allow-model-revision', '--call-limit', '6', '--plan-only'],
     '/skill-library/revisions/2/run', {'allow_model_revision': True, 'call_limit': 6, 'plan_only': True}),
    (['revoke-installed-skill-revision', '2'], '/skill-library/revisions/2/revoke', None),
    (['prepare-skill-revision-trial', '2'], '/skill-library/revisions/2/trial-version', None),
    (['compare-skill-revision-original', '2', '--allow-model-evaluation', '--call-limit', '8', '--include-adjacent'],
     '/skill-library/revisions/2/original-comparison', {'allow_model_evaluation': True, 'call_limit': 8, 'include_adjacent': True}),
    (['compare-skill-revision-original', '2', '--allow-model-evaluation', '--call-limit', '4'],
     '/skill-library/revisions/2/original-comparison', {'allow_model_evaluation': True, 'call_limit': 4}),
])
def test_package_execution_cli_has_explicit_authorization_and_limit(tmp_path, monkeypatch, arguments, path, body):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), *arguments])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            return BytesIO(b'{"execution":{"state":"queued"}}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    request, = requests
    assert request.full_url.endswith(path)
    assert request.get_method() == 'POST'
    assert (json.loads(request.data) if request.data else None) == body


def test_package_holdouts_cli_sends_explicit_real_materials(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    payload = {'cases': [{'name': '留出一', 'packet': '独立材料', 'skill_arguments': '甲参数'},
                         {'name': '留出二', 'packet': '另一份材料', 'skill_arguments': '乙参数'}]}
    source = tmp_path / 'holdouts.json'
    source.write_text(json.dumps(payload))
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'freeze-skill-revision-holdouts',
                                    '2', str(source), '--real-holdouts'])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            return BytesIO(b'{"digest":"frozen","case_count":2}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    request, = requests
    assert request.full_url.endswith('/skill-library/revisions/2/holdouts')
    assert request.get_method() == 'POST'
    assert json.loads(request.data) == payload | {'real_holdouts': True}


def test_material_snapshot_cli_sends_explicit_source_hashes(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    payload = {'sources': {'project/main.py': {'path': '/project/main.py', 'sha256': 'a' * 64}},
               'adjacent_cases': [{'name': '关联问题', 'packet': '解释读取材料的边界。'}]}
    source = tmp_path / 'request.json'
    source.write_text(json.dumps(payload))
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'freeze-skill-revision-materials',
                                    '2', str(source), '--allow-material-snapshot'])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            return BytesIO(b'{"digest":"frozen","files":["project/main.py"]}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    request, = requests
    assert request.full_url.endswith('/skill-library/revisions/2/replay-materials')
    assert request.get_method() == 'POST'
    assert json.loads(request.data) == payload | {'allow_material_snapshot': True}


def test_presentation_scope_requires_installed_cli(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', 'revise-skill', '--presentation-only',
                                    '--project-key', '项目甲', '按主题分点。'])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


def test_presentation_scope_api_requires_explicit_boolean():
    from pydantic import ValidationError
    from personal_ai.interfaces.http.api import InstalledSkillFeedback
    data = dict(artifact_id=1, project_key='项目甲', feedback='按主题分点。')
    assert InstalledSkillFeedback(**data).presentation_only is False
    assert InstalledSkillFeedback(**data, presentation_only=True).model_dump()['presentation_only'] is True
    for value in ('true', 1, None):
        with pytest.raises(ValidationError):
            InstalledSkillFeedback(**data, presentation_only=value)


@pytest.mark.parametrize('options', [['--enabled', 'true'], ['--expected-revision', '0'],
                                    ['--enabled', 'false', '--expected-revision', '-1']])
def test_installed_policy_cli_rejects_incomplete_updates(monkeypatch, options):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', 'installed-skill-auto-revision-policy',
                                    'installed-v1', '--project-key', '项目甲', *options])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


@pytest.mark.parametrize('content,diagnostic', [
    (None, '无法读取'), (b'\xff', 'UTF-8'), (b'{', 'JSON 格式有误'),
    (b'[]', '必须是 JSON 对象'), (b'null', '必须是 JSON 对象'),
    (b'{"sources":{},"sources":{}}', 'JSON 字段重复'),
    (b'{"sources":{"a":{"path":"first","path":"second"}}}', 'JSON 字段重复'),
])
def test_invalid_replay_manifest_stops_before_api_call(tmp_path, monkeypatch, capsys, content, diagnostic):
    manifest = tmp_path / 'materials.json'
    if content is not None:
        manifest.write_bytes(content)
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path),
        'freeze-skill-revision-materials', '1', str(manifest), '--allow-material-snapshot'])
    def unexpected_request(*args, **kwargs):
        pytest.fail('无效材料清单不能发起网络请求')
    monkeypatch.setattr(cli.request, 'build_opener', unexpected_request)
    with pytest.raises(SystemExit) as failure:
        cli.main()
    assert failure.value.code != 0
    message = str(failure.value) + capsys.readouterr().err
    assert diagnostic in message
    assert not (tmp_path / 'tickets.sqlite3').exists()


def test_package_budget_cli_uses_idempotent_total_request(tmp_path, monkeypatch):
    state = tmp_path / 'state'; state.mkdir()
    (state / 'api.token').write_text('test-token')
    calls = []
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"total_limit":6}'
    class Opener:
        def open(self, req, *, timeout): calls.append(req); return Response()
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'installed-skill-revision-budget',
                                    '2', '--expected-total', '4', '--total-limit', '6'])
    cli.main()
    assert len(calls) == 1
    assert calls[0].get_method() == 'PUT' and calls[0].full_url.endswith('/skill-library/revisions/2/budget')
    assert json.loads(calls[0].data) == {'expected_total': 4, 'total_limit': 6}


def test_history_recovery_cli_submits_only_explicit_evidence(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    sources = {'report.md': {'message_id': 16, 'path': '/authorized/report.md', 'sha256': 'a' * 64}}
    manifest = tmp_path / 'history.json'
    manifest.write_text(json.dumps({'sources': sources}))
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'recover-skill-revision-history',
                                     '1', str(manifest), '--allow-historical-recovery'])
    calls = []
    class Opener:
        def open(self, request, *, timeout):
            calls.append(request)
            return BytesIO(b'{"original":1,"recovered":2}')
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    call, = calls
    assert call.get_method() == 'POST'
    assert call.full_url.endswith('/skill-library/revisions/1/historical-recovery')
    assert call.get_header('Authorization') == 'Bearer test-token'
    assert json.loads(call.data) == {'sources': sources, 'allow_historical_recovery': True}
    assert not (state / 'tickets.sqlite3').exists()
