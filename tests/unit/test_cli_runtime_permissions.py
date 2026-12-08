from http.client import IncompleteRead
from io import BytesIO
from shlex import split as shell_split
from urllib.error import HTTPError
import json
import sys

import pytest

from personal_ai import __main__ as cli


@pytest.mark.parametrize(('arguments', 'route', 'payload'), [
    (['runtime-budget', '7', '--expected-total', '1', '--total-limit', '2'], 'budget',
     {'expected_total': 1, 'total_limit': 2}),
    (['runtime-propose-repair', '7', '--allow-model-repair'], 'repair-proposal',
     {'allow_model_repair': True}),
    (['runtime-propose-repair', '7', '--allow-model-repair', '--repair-source',
      'src/personal_ai/application/example.py'], 'repair-proposal',
     {'allow_model_repair': True, 'source_files': ['src/personal_ai/application/example.py']}),
    (['runtime-authorize', '7', '--capability', 'document.read', '--capability', 'artifact.write',
      '--expires-at', '2099-01-01T08:00:00+08:00', '--write-root', '/tmp/drafts'], 'authorize',
     {'capabilities': ['document.read', 'artifact.write'], 'expires_at': '2099-01-01T08:00:00+08:00',
      'write_roots': ['/tmp/drafts']}),
    (['runtime-authorize', '7', '--renew', '--capability', 'document.read',
      '--expires-at', '2099-01-01T08:00:00+08:00'], 'authorize',
     {'renew': True, 'capabilities': ['document.read'], 'expires_at': '2099-01-01T08:00:00+08:00'}),
    (['runtime-authorize', '7', '--capability', 'shell.command', '--skill-scripts',
      '--expires-at', '2099-01-01T08:00:00+08:00'], 'authorize',
     {'capabilities': ['shell.command'], 'skill_scripts': True, 'expires_at': '2099-01-01T08:00:00+08:00'}),
    (['revise-skill', '--installed', '--task-id', '7', '--artifact-id', '3', '--project-key', '项目甲',
      '按主题分点。'], 'skill-revisions',
     {'artifact_id': 3, 'project_key': '项目甲', 'feedback': '按主题分点。', 'editable_paths': ['SKILL.md']}),
    (['revise-skill', '--installed', '--task-id', '7', '--artifact-id', '3', '--project-key', '项目甲',
      '--include-file-review', '按主题分点。'], 'skill-revisions',
     {'artifact_id': 3, 'project_key': '项目甲', 'feedback': '按主题分点。', 'editable_paths': ['SKILL.md'],
      'include_file_review': True}),
    (['runtime-revoke', '7'], 'revoke', None),
    (['runtime-retry', '7'], 'retry', None),
    (['runtime-retry', '7', '--expected-attempt-id', '31'], 'retry?expected_attempt_id=31', None),
    (['runtime-accept', '7', '3'], 'artifacts/3/accept', None),
    (['runtime-review', '7', '3', '--allow-model-review', '--read-result', '5', '--read-result', '6'],
     'artifacts/3/review', {'allow_model_review': True, 'read_result_ids': [5, 6]}),
    (['runtime-review', '7', '3', '--allow-model-review', '--one-shot', '--file', '--read-result', '5'],
     'artifacts/3/review', {'allow_model_review': True, 'one_shot': True, 'file_review': True, 'read_result_ids': [5]}),
    (['runtime-review', '7', '3', '--allow-model-review', '--one-shot'], 'artifacts/3/review',
     {'allow_model_review': True, 'one_shot': True}),
    (['runtime-review', '7', '3', '--allow-model-review'], 'artifacts/3/review',
     {'allow_model_review': True}),
])
def test_runtime_permission_command_uses_task_control_api(tmp_path, monkeypatch, arguments, route, payload):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), *arguments])

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == f'http://127.0.0.1:8765/runtime/tasks/7/{route}'
            assert request.get_method() == 'POST'
            assert request.get_header('Authorization') == 'Bearer test-token'
            assert (json.loads(request.data) if request.data is not None else None) == payload
            return BytesIO(b'{"id": 7}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


@pytest.mark.parametrize(('flags', 'target'), [(['--resume'], ''), (['--resume', '测试 会话'], '测试 会话'),
                                               (['--resume', '11'], '11')])
def test_runtime_chat_passes_startup_resume_without_converting_session_to_task_id(tmp_path, monkeypatch, flags, target):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'runtime-chat', *flags])
    calls = []
    monkeypatch.setattr(cli, 'runtime_chat', lambda _, task_id, **options: calls.append((task_id, options)))

    cli.main()

    assert len(calls) == 1
    task_id, options = calls[0]
    assert task_id is None and options['resume'] == target


@pytest.mark.parametrize('flag', ['--name', '-n'])
def test_runtime_chat_passes_validated_startup_name(tmp_path, monkeypatch, flag):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'runtime-chat', flag, '  新会话  '])
    calls = []
    monkeypatch.setattr(cli, 'runtime_chat', lambda _, task_id, **options: calls.append((task_id, options)))

    cli.main()

    assert calls[0][0] is None
    assert calls[0][1]['session_name'] == '新会话'


@pytest.mark.parametrize('name', ['123', '   '])
def test_runtime_chat_rejects_invalid_startup_name(monkeypatch, capsys, name):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', 'runtime-chat', '--name', name])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 2
    assert '请输入可与会话 ID 和选项区分的名称' in capsys.readouterr().err


def test_runtime_chat_rejects_task_id_combined_with_resume(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', 'runtime-chat', '7', '--resume', '11'])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 2
    assert 'not allowed with argument TASK_ID' in capsys.readouterr().err


def test_runtime_chat_fork_session_requires_a_resume_option(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['personal-ai', 'runtime-chat', '--fork-session'])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 2
    assert '--fork-session 需要搭配 --resume 或 --continue' in capsys.readouterr().err


def test_runtime_chat_feedback_recovery_uses_current_state_and_port(tmp_path, monkeypatch, capsys):
    state = tmp_path / '周报 验收'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    options = ['--state', str(state), '--port', '8766']
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, 'runtime-chat', '7'])
    inputs = iter(['/learn 摘要使用列表', '项目 甲', '', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    posts = []

    class Opener:
        def open(self, request, *, timeout):
            if request.get_method() == 'POST':
                posts.append(request.full_url)
                raise IncompleteRead(b'{', 1)
            assert request.full_url == 'http://127.0.0.1:8766/runtime/tasks/7'
            return BytesIO(b'{"id":7,"status":"completed","mode":"interactive","skill_scope":"weekly","result":"report"}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    assert len(posts) == 1
    notice, = [line for line in capsys.readouterr().out.splitlines() if '反馈提交结果未确认' in line]
    command = notice.split('请用 ', 1)[1].split(' 核对修订。', 1)[0]
    assert shell_split(command) == [
        'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai',
        *options, '--source', 'weekly', 'skill-revisions', '--project-key', '项目 甲',
    ]


@pytest.mark.parametrize('failure', ['timeout', 'truncated', 'invalid_json', '429', '503', '409'])
@pytest.mark.parametrize('artifact_id', [None, 9])
def test_revise_skill_response_loss_points_to_same_project(tmp_path, monkeypatch, failure, artifact_id):
    state = tmp_path / '周报 验收'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    options = ['--state', str(state), '--port', '8766', '--source', 'weekly']
    project = '项目 甲'
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, 'revise-skill', '--project-key', project,
                                    '--ticket', '31', '--task-id', '7', '摘要使用列表',
                                    *(['--artifact-id', str(artifact_id)] if artifact_id is not None else [])])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            if failure == 'timeout':
                raise TimeoutError('private diagnostic')
            if failure == 'truncated':
                raise IncompleteRead(b'{', 1)
            if failure == 'invalid_json':
                return BytesIO(b'private response')
            raise HTTPError(request.full_url, int(failure), 'private diagnostic', {}, BytesIO(b'{"detail":"rejected"}'))

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as error:
        cli.main()
    request, = requests
    assert request.get_method() == 'POST'
    assert request.full_url == ('http://127.0.0.1:8766/skills/auto-revisions?'
                                'project_key=%E9%A1%B9%E7%9B%AE+%E7%94%B2&source=weekly')
    assert json.loads(request.data) == {'feedback': '摘要使用列表', 'task_id': 7, 'ticket': 31,
                                        **({'artifact_id': artifact_id} if artifact_id is not None else {})}
    message = str(error.value)
    if failure == '409':
        assert message == 'API error 409: rejected'
    else:
        assert '反馈提交结果未确认' in message
        assert 'private' not in message
        assert shell_split(message.splitlines()[-1]) == [
            'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai',
            *options, 'skill-revisions', '--project-key', project,
        ]


@pytest.mark.parametrize('failure', ['timeout', 'truncated', '504'])
def test_daily_chat_uncertain_reply_points_to_existing_history(tmp_path, monkeypatch, failure):
    (tmp_path / 'api.token').write_text('test-token')
    options = ['--state', str(tmp_path), '--port', '8766', '--source', 'weekly']
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, 'daily-chat', '--reply', '接着聊'])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request.get_method(), request.full_url))
            if failure == 'timeout':
                raise TimeoutError('fixture timeout')
            if failure == 'truncated':
                raise IncompleteRead(b'{', 1)
            body = json.dumps({'detail': '消息已保存。日常聊天回复失败。'}).encode()
            raise HTTPError(request.full_url, 504, 'fixture error', {}, BytesIO(body))

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert requests == [('POST', 'http://127.0.0.1:8766/daily-chat?source=weekly')]
    message = str(error.value)
    if failure == '504':
        assert message == 'API error 504: 消息已保存。日常聊天回复失败。'
    else:
        assert '日常聊天提交结果未确认' in message
        assert shell_split(message.splitlines()[-1]) == [
            'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', *options, 'daily-chat',
        ]


@pytest.mark.parametrize(('command', 'flags', 'path', 'action', 'lookup'), [
    ('runtime-recover', [], 'runtime/tasks/9/recover', '接管任务', 'runtime-diagnose'),
    ('runtime-resume', [], 'runtime/tasks/9/resume', '恢复任务', 'runtime-diagnose'),
    ('runtime-resolve', ['succeeded', '--tool-record-id', '4'], 'runtime/tasks/9/resolve', '工具确认提交', 'runtime-trace'),
    ('runtime-retry', [], 'runtime/tasks/9/retry', '任务重试提交', 'runtime-show'),
    ('runtime-followup', ['核对材料'], 'runtime/tasks/9/followup', '追问提交', 'runtime-show'),
    ('runtime-accept', ['3'], 'runtime/tasks/9/artifacts/3/accept', '产物接受提交', 'runtime-show'),
    ('runtime-approve-write', ['4'], 'runtime/tasks/9/approve-write/4', '覆盖批准提交', 'runtime-show'),
    ('runtime-handoff', [], 'runtime/tasks/9/repair-handoff', 'Harness 交接提交', 'repair'),
    ('runtime-propose-repair', ['--allow-model-repair'], 'runtime/tasks/9/repair-proposal', 'Harness 候选提交', 'repair'),
    ('runtime-verify-repair', [], 'runtime/repairs/9/verify', '候选结构检查', 'repair'),
    ('runtime-replay-repair', [], 'runtime/repairs/9/replay', '执行隔离回放', 'repair'),
    ('runtime-apply-repair', ['--approve'], 'runtime/repairs/9/apply', '应用补丁', 'repair'),
    ('runtime-rollback-repair', [], 'runtime/repairs/9/rollback', '回滚补丁', 'repair'),
    ('runtime-replay-applied', ['--allow-cli-replay'], 'runtime/repairs/9/cli-replay', '提交原任务复验', 'repair'),
    ('resume-skill-revision', [], 'skills/auto-revisions/9/resume', '续跑', 'skill-revision'),
    ('recheck-skill-revision', [], 'skills/auto-revisions/9/recheck', '补核查', 'skill-revision'),
    ('rollback-skill-revision', [], 'skills/auto-revisions/9/rollback', '回滚', 'skill-revision'),
    ('acknowledge-skill-revision', [], 'skills/auto-revisions/9/acknowledge', '确认', 'skill-revision'),
])
@pytest.mark.parametrize('failure', ['timeout', 'truncated', '503', '409'])
def test_uncertain_action_points_to_original_record(tmp_path, monkeypatch, command, flags, path, action, lookup, failure):
    (tmp_path / 'api.token').write_text('test-token')
    options = ['--state', str(tmp_path), '--port', '8766', '--source', 'weekly']
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, command, '9', *flags])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request.get_method(), request.full_url))
            if failure == 'timeout':
                raise TimeoutError('fixture timeout')
            if failure == 'truncated':
                raise IncompleteRead(b'{', 1)
            raise HTTPError(request.full_url, int(failure), 'fixture error', {}, BytesIO(b'{"detail":"rejected"}'))

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert requests == [('POST', f'http://127.0.0.1:8766/{path}?source=weekly')]
    if failure == '409':
        assert str(error.value) == 'API error 409: rejected'
    else:
        message = str(error.value)
        assert f'{action}结果未确认' in message
        if command == 'runtime-accept':
            assert 'accepted_artifact_ids' in message and '产物 #3' in message
        lookup_args = [lookup, '9']
        if command in {'runtime-handoff', 'runtime-propose-repair'}:
            assert '任务 9 的修复状态和已用轮次' in message
            lookup_args = [lookup, '--task-id', '9']
        assert shell_split(message.splitlines()[-1]) == [
            'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', *options, *lookup_args,
        ]


@pytest.mark.parametrize(('arguments', 'method', 'url', 'payload'), [
    (['--source', 'weekly', 'skill-revision', '9'], 'GET', '/skills/auto-revisions/9?source=weekly', None),
    (['daily-chat-memory', 'on'], 'PUT', '/daily-chat/memories/sharing', {'enabled': True}),
    (['daily-chat-memory', 'off'], 'PUT', '/daily-chat/memories/sharing', {'enabled': False}),
    (['--source', 'weekly', 'project-skill', 'a/b'], 'GET',
     '/skills/project-binding?project_key=a%2Fb&source=weekly', None),
    (['--source', 'weekly', 'bind-project-skill', 'a/b', 'weekly-v1'], 'PUT',
     '/skills/project-binding?source=weekly', {'project_key': 'a/b', 'skill_version': 'weekly-v1'}),
    (['--source', 'weekly', 'unbind-project-skill', 'a/b'], 'DELETE',
     '/skills/project-binding?project_key=a%2Fb&source=weekly', None),
    (['runtime-trace', '7', '--attempt-id', '31'], 'GET', '/runtime/tasks/7/trace?attempt_id=31', None),
    (['--source', 'weekly', 'repair', '--task-id', '9'], 'GET', '/repairs?task_id=9&source=weekly', None),
    (['runtime-submit', '任务', '--model-call-limit', '7'], 'POST',
     '/runtime/tasks', {'prompt': '任务', 'mode': 'interactive', 'model_call_limit': 7}),
    (['runtime-submit', '任务', '--model-call-limit', '0'], 'POST',
     '/runtime/tasks', {'prompt': '任务', 'mode': 'interactive', 'model_call_limit': 0}),
    (['runtime-submit', '任务', '--tool-call-limit', '8'], 'POST',
     '/runtime/tasks', {'prompt': '任务', 'mode': 'interactive', 'tool_call_limit': 8}),
    (['runtime-submit', '任务', '--tool-call-limit', '0'], 'POST',
     '/runtime/tasks', {'prompt': '任务', 'mode': 'interactive', 'tool_call_limit': 0}),
    (['runtime-submit', '周报', '--skill-scope', 'weekly', '--project-key', 'a/b'], 'POST',
     '/runtime/tasks', {'prompt': '周报', 'mode': 'interactive', 'skill_scope': 'weekly', 'project_key': 'a/b'}),
])
def test_project_skill_commands_use_runtime_api(tmp_path, monkeypatch, arguments, method, url, payload):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), *arguments])

    if arguments[0] == 'runtime-submit' and '--project-key' not in arguments:
        monkeypatch.chdir(tmp_path)
        payload = payload | {'project_key': str(tmp_path)}

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == f'http://127.0.0.1:8765{url}'
            assert request.get_method() == method
            assert (json.loads(request.data) if request.data is not None else None) == payload
            return BytesIO(b'{"task_id": 1}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


@pytest.mark.parametrize('arguments,expected', [
    ([], {}),
    (['--query', '周报 & 摘要', '--kind', 'feedback', '--status', 'confirmed', '--scope', 'global'],
     {'q': ['周报 & 摘要'], 'kind': ['feedback'], 'status': ['confirmed'], 'scope': ['global']}),
    (['--scope', 'local-project'], {'scope': ['local-project']}),
])
def test_memory_management_command_encodes_filters(tmp_path, monkeypatch, arguments, expected):
    from urllib.parse import parse_qs, urlsplit

    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.chdir(tmp_path)
    if expected.get('scope') == ['local-project']:
        expected = expected | {'scope': [str(tmp_path / 'local-project')]}
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'memories', *arguments])

    class Opener:
        def open(self, request, *, timeout):
            url = urlsplit(request.full_url)
            assert url.path == '/memories'
            assert parse_qs(url.query) == expected
            assert request.get_method() == 'GET'
            assert request.get_header('Authorization') == 'Bearer test-token'
            return BytesIO(b'{"items": []}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


def test_runtime_search_uses_scoped_read_only_api(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), '--source', 'weekly',
                                     'runtime-search', 'Python & 架构', '--project-key', '项目甲', '--limit', '3'])

    class Opener:
        def open(self, request, *, timeout):
            url = urlsplit(request.full_url)
            assert request.get_method() == 'GET'
            assert url.path == '/runtime/sessions/search'
            assert parse_qs(url.query) == {'q': ['Python & 架构'], 'project_key': ['项目甲'],
                                           'limit': ['3'], 'source': ['weekly']}
            return BytesIO(b'[]')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


def test_runtime_index_uses_project_scoped_metadata_api(tmp_path, monkeypatch, capsys):
    from urllib.parse import parse_qs, urlsplit

    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'runtime-index',
                                     'Python 架构', '--project-key', '项目甲', '--limit', '3'])

    class Opener:
        def open(self, request, *, timeout):
            url = urlsplit(request.full_url)
            assert url.path == '/runtime/sessions/index'
            assert parse_qs(url.query) == {'q': ['Python 架构'], 'project_key': ['项目甲'], 'limit': ['3']}
            assert request.get_method() == 'GET'
            return BytesIO(b'[{"task_id": 8, "message_count": 2}]')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    assert 'task_id' in capsys.readouterr().out


def test_runtime_index_status_uses_read_only_status_endpoint(tmp_path, monkeypatch, capsys):
    from urllib.parse import parse_qs, urlsplit

    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'runtime-index',
                                     '--project-key', '项目甲', '--status'])

    class Opener:
        def open(self, request, *, timeout):
            url = urlsplit(request.full_url)
            assert url.path == '/runtime/sessions/index/status'
            assert parse_qs(url.query) == {'project_key': ['项目甲']}
            return BytesIO(b'{"counts":{"pending":1,"ready":0,"excluded":0,"stale":0}}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    assert 'pending' in capsys.readouterr().out


@pytest.mark.parametrize(('flags', 'query'), [([], '/resume'), (['--background'], '/tasks')])
@pytest.mark.parametrize('failure_kind', ['timeout', 'truncated', '503', '409'])
def test_uncertain_runtime_submit_points_to_mode_specific_lookup(tmp_path, monkeypatch, flags, query, failure_kind):
    (tmp_path / 'api.token').write_text('test-token')
    options = ['--state', str(tmp_path), '--port', '8766', '--source', 'weekly']
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, 'runtime-submit', '验收任务', *flags])
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request.get_method(), request.full_url))
            if failure_kind == 'timeout':
                raise TimeoutError()
            if failure_kind == 'truncated':
                raise IncompleteRead(b'{', 1)
            raise HTTPError(request.full_url, int(failure_kind), 'fixture error', {}, BytesIO(b'{"detail":"rejected"}'))

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert requests == [('POST', 'http://127.0.0.1:8766/runtime/tasks?source=weekly')]
    message = str(error.value)
    if failure_kind == '409':
        assert message == 'API error 409: rejected'
    else:
        assert f'用 {query} 核对原任务' in message
        assert shell_split(message.splitlines()[-1]) == [
            'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', *options, 'runtime-chat',
        ]


@pytest.mark.parametrize('command,failure_kind,expected', [
    ('runtime-handoff', 'http', 'API error 409: 只有运行时失败可以提交 Harness 修复交接'),
    ('runtime-handoff', 'connection', 'Harness 交接提交结果未确认'),
    ('runtime-diagnose', 'connection', 'Cannot contact local service:'),
])
def test_runtime_cli_reports_http_and_connection_errors(tmp_path, monkeypatch, command, failure_kind, expected):
    from urllib.error import HTTPError, URLError

    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), command, '1'])

    class Opener:
        def open(self, request, *, timeout):
            if failure_kind == 'http':
                body = json.dumps({'detail': '只有运行时失败可以提交 Harness 修复交接'}).encode()
                raise HTTPError(request.full_url, 409, 'Conflict', {}, BytesIO(body))
            raise URLError('service unavailable')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as failure:
        cli.main()
    assert expected in str(failure.value)


@pytest.mark.parametrize('body', [b'private response', b'{"message":"private response"}', b'[]', b'\xff', None])
def test_cli_reports_http_status_when_error_detail_is_unavailable(tmp_path, monkeypatch, body):
    from http.client import IncompleteRead
    from urllib.error import HTTPError

    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'attention'])

    class TruncatedResponse(BytesIO):
        def read(self, *args):
            raise IncompleteRead(b'private partial response')

    class Opener:
        def open(self, request, *, timeout):
            response = TruncatedResponse() if body is None else BytesIO(body)
            raise HTTPError(request.full_url, 503, 'unavailable', {}, response)

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit, match='^API error 503$'):
        cli.main()


def test_one_shot_review_cannot_be_combined_with_saved(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path),
                                    'runtime-review', '7', '3', '--saved', '--one-shot'])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 2


def test_enable_model_only_explicitly_keeps_intake_off(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('test-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'enable',
                                    '--model-only', '--trusted-public-or-synthetic', '--daily-model-limit', '3'])

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == 'http://127.0.0.1:8765/inbox/policy'
            assert request.get_method() == 'PUT'
            assert json.loads(request.data) == {
                'enabled': True, 'model_only': True, 'declared_public_or_synthetic': True,
                'reviewed_and_authorized': False, 'daily_model_limit': 3,
            }
            return BytesIO(b'{"authorized":true,"enabled":false,"model_only":true}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
