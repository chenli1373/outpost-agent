from contextlib import nullcontext
from http.client import IncompleteRead
from hashlib import sha256
from json import JSONDecodeError
import os
from pathlib import Path
import subprocess

import pytest

from personal_ai.interfaces.cli.chat import _wechat_intent, _worktree_projects, runtime_chat


@pytest.mark.parametrize(('prompt', 'intent'), [
    ('请帮我连接一下微信', 'bind'),
    ('能不能把我的微信接入', 'bind'),
    ('查看一下微信现在的连接状态', 'status'),
    ('我想取消微信绑定', 'unbind'),
    ('把当前会话共享给微信', 'share'),
    ('撤回当前会话的微信共享', 'unshare'),
    ('把当前总会话共享给微信', 'share-main'),
    ('停止给微信共享总会话', 'unshare-main'),
    ('把定时简报自动发到微信', 'reports-on'),
    ('停止微信简报推送', 'reports-off'),
    ('查看微信简报投递', 'reports'),
    ('微信上有哪些可用会话', 'sessions'),
    ('让微信切回主会话', 'main'),
    ('解绑', 'unbind'),
    ('微信解绑', 'unbind'),
    ('连接微信后，帮我看看项目', None),
])
def test_wechat_natural_language_intent_uses_local_rules(prompt, intent):
    assert _wechat_intent(prompt) == intent


def test_resume_worktree_projects_preserve_newlines(tmp_path):
    main = tmp_path / '主\n\ncheckout '
    linked = tmp_path / '子\n\nworktree checkout '
    subprocess.run(['git', 'init', '-q', str(main)], check=True)
    subprocess.run(['git', '-C', str(main), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-q', '--allow-empty', '-m', 'fixture'], check=True)
    subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', '--detach', str(linked)], check=True)
    (linked / 'frontend').mkdir()

    assert _worktree_projects(str(linked / 'frontend')) == [
        str(main), str(main / 'frontend'), str(linked), str(linked / 'frontend'),
    ]


@pytest.mark.parametrize('search', ['none', 'success', 'retry'])
def test_text_resume_lists_the_current_worktree_from_a_subdirectory(monkeypatch, capsys, search):
    from urllib.parse import parse_qs, urlsplit

    main, linked = Path('/repo/main'), Path('/repo/linked')
    inputs = {'none': [], 'success': ['/2026', '17'], 'retry': ['/2026', '/2026', '17']}
    prompts = iter(['/resume', *inputs[search], '', '/exit', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.worktree_roots', lambda _: [main, linked])

    queries = []

    def call_api(path, **kwargs):
        url = urlsplit(path)
        assert url.path == '/runtime/sessions'
        query = parse_qs(url.query)
        queries.append(query.pop('title_contains', None))
        assert query == {
            'project_key': ['/repo/main/frontend', '/repo/main'],
            'worktree_digest': [sha256(b'/repo/main').hexdigest()],
        }
        if search == 'retry' and len(queries) == 2:
            raise IncompleteRead(b'{')
        return [{'session_id': 21, 'status': 'completed',
                 'title': '2026 较早会话' if queries[-1] else '同工作树历史'}]

    runtime_chat(call_api, directory_project='/repo/main/frontend')

    output = capsys.readouterr().out
    assert '同工作树历史' in output
    assert queries == [None] + [['2026']] * {'none': 0, 'success': 1, 'retry': 2}[search]
    if search != 'none':
        assert '2026 较早会话' in output
        assert '请从当前列表选择会话 ID' in output
    if search == 'retry':
        assert '暂时无法刷新会话列表' in output
        assert output.count('#21  completed  同工作树历史') == 2


@pytest.mark.parametrize(('command', 'body'), [
    ('/branch', {'source_session_id': 11}),
    ('/branch 核对 分支', {'name': '核对 分支', 'source_session_id': 11}),
    ('/fork 42', {'artifact_id': 42}),
    ('/fork', {'background': True, 'source_session_id': 11}),
    ('/fork 继续核对', {'background': True, 'source_session_id': 11, 'prompt': '继续核对'}),
])
def test_branch_lookup_after_truncated_response_keeps_original_session(monkeypatch, capsys, command, body):
    commands = iter([command, '/status', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    submissions = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            submissions.append((path, body))
            raise IncompleteRead(b'')
        if path == '/runtime/sessions/11':
            return {'task_id': 7, 'session_id': 11, 'messages': []}
        assert path in {'/runtime/tasks/7', '/runtime/tasks/7?refresh_balance=true'}
        return {'id': 7, 'session_id': 11, 'mode': 'interactive', 'status': 'completed', 'result': '原回复'}

    runtime_chat(call_api, 7)
    assert submissions == [('/runtime/tasks/7/fork', body)]
    output = capsys.readouterr().out
    if body.get('background'):
        assert '请先用 /tasks 核对' in output
    else:
        assert '请先用 /resume 核对会话记录' in output


def test_startup_fork_does_not_repeat_an_unconfirmed_post(monkeypatch, capsys):
    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('未确认分支时不能读取后续输入'))
    posts = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append((path, body))
            raise IncompleteRead(b'{', 1)
        if path == '/runtime/sessions/11':
            return {'task_id': 7, 'session_id': 11, 'messages': []}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    with pytest.raises(SystemExit) as failure:
        runtime_chat(call_api, resume='11', fork_session=True)

    assert failure.value.code == 1
    assert posts == [('/runtime/tasks/7/fork', {'source_session_id': 11})]
    assert '分支结果未确认，请先用 /resume 核对会话记录' in capsys.readouterr().out


def test_missing_explicit_startup_resume_id_exits_before_reading_input(monkeypatch, capsys):
    from urllib.error import HTTPError

    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('恢复失败后进入了空白聊天'))

    def call_api(path):
        assert path == '/runtime/sessions/11'
        raise HTTPError(path, 404, 'not found', {}, None)

    with pytest.raises(SystemExit) as error:
        runtime_chat(call_api, project_key='fixture', resume='11')

    assert error.value.code == 1
    assert '未找到该交互会话' in capsys.readouterr().out


@pytest.mark.parametrize('refresh_fails', [False, True])
def test_missing_startup_resume_name_keeps_scoped_picker_during_search(monkeypatch, capsys, refresh_fails):
    from urllib.parse import parse_qs, urlsplit

    inputs = iter(['91', *(['临时失败'] if refresh_fails else []), '完整核对', '21', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    queries = []

    def call_api(path, **kwargs):
        route = urlsplit(path)
        if route.path == '/runtime/sessions':
            query = parse_qs(route.query)
            queries.append(query)
            if query.get('title_contains') == ['临时失败']:
                raise IncompleteRead(b'{', 1)
            if query.get('title_contains') == ['核对草稿']:
                return [{'session_id': 10, 'status': 'paused', 'title': '核对草稿初版'}]
            if query.get('title_contains') == ['完整核对']:
                return [{'session_id': 21, 'status': 'paused', 'title': '完整核对会话'}]
            return []
        if path == '/runtime/sessions/21':
            return {'session_id': 21, 'task_id': 7, 'messages': [{'role': 'user', 'content': '核对历史'}]}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    runtime_chat(call_api, project_key='fixture', resume='核对草稿')

    assert queries == [
        {'name': ['核对草稿'], 'project_key': ['fixture']},
        {'title_contains': ['核对草稿'], 'project_key': ['fixture']},
        *([{'title_contains': ['临时失败'], 'project_key': ['fixture']}] if refresh_fails else []),
        {'title_contains': ['完整核对'], 'project_key': ['fixture']},
    ]
    output = capsys.readouterr().out
    assert '搜索会话：核对草稿' in output
    assert '请从当前列表选择会话 ID。' in output
    assert output.count('#10  paused  核对草稿初版') == (2 if refresh_fails else 1)
    assert ('暂时无法刷新会话列表' in output) == refresh_fails
    assert '你 > 核对历史' in output


@pytest.mark.parametrize('failed_route', ['/runtime/sessions/23', '/runtime/tasks/8'])
def test_startup_fork_reports_created_session_when_readback_fails(monkeypatch, capsys, failed_route):
    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('未打开分支时不能读取后续输入'))
    calls = []

    def call_api(path, *, method='GET', body=None):
        calls.append((method, path))
        if path == failed_route and calls.count(('GET', path)) == 1:
            raise IncompleteRead(b'{', 1)
        if path == '/runtime/sessions/11':
            return {'task_id': 7, 'session_id': 11, 'messages': []}
        if path == '/runtime/tasks/7/fork':
            return {'task_id': 8, 'session_id': 23}
        if path == '/runtime/sessions/23':
            return {'task_id': 8, 'session_id': 23, 'messages': [{'role': 'user', 'content': '分支历史'}]}
        assert path == '/runtime/tasks/8'
        return {'id': 8, 'mode': 'interactive', 'status': 'paused'}

    with pytest.raises(SystemExit) as failure:
        runtime_chat(call_api, resume='11', fork_session=True)

    assert failure.value.code == 1
    assert [path for method, path in calls if method == 'POST'] == ['/runtime/tasks/7/fork']
    output = capsys.readouterr().out
    assert '已创建分支会话 #23，请用 /resume 23 打开' in output
    assert '已打开分支会话' not in output

    monkeypatch.setattr('builtins.input', lambda _: '/exit')
    runtime_chat(call_api, resume='23')

    assert '你 > 分支历史' in capsys.readouterr().out


def test_startup_name_survives_rejected_first_submission(monkeypatch):
    from urllib.error import HTTPError

    commands = iter(['第一次提交', '第二次提交', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    submissions = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            assert path == '/runtime/tasks'
            submissions.append(body)
            if len(submissions) == 1:
                raise HTTPError(path, 422, 'validation error', {}, None)
            return {'task_id': 7}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    runtime_chat(call_api, session_name='启动时命名')

    assert submissions == [{'prompt': prompt, 'session_name': '启动时命名'}
                           for prompt in ('第一次提交', '第二次提交')]


@pytest.mark.parametrize(('command', 'prompt'), [
    ('/clear', '新问题'), ('/clear 旧会话归档', '新问题'), ('/clear', '$reader 新问题'),
])
def test_clear_preserves_old_session_and_starts_a_fresh_one(monkeypatch, command, prompt):
    prompts = iter([command, prompt, '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    mutations = []

    def call_api(path, *, method='GET', body=None):
        if method != 'GET':
            mutations.append((path, method, body))
        if path == '/runtime/tasks/7':
            return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '旧回复',
                    'session_name': '工作记录'}
        if path == '/runtime/tasks/7/session-name':
            return {'name': body['name']}
        if path == '/runtime/skills':
            return [{'alias': 'reader', 'scope': 'installed', 'version': 'frozen-reader'}]
        if path == '/runtime/tasks':
            return {'task_id': 8}
        assert path == '/runtime/tasks/8'
        return {'id': 8, 'mode': 'interactive', 'status': 'completed', 'result': '新回复'}

    runtime_chat(call_api, 7)

    if prompt.startswith('$'):
        assert mutations == [('/runtime/tasks', 'POST', {'prompt': '新问题', 'session_name': '工作记录',
                                                         'skill_scope': 'installed', 'skill_version': 'frozen-reader'})]
    elif command == '/clear':
        assert mutations == [('/runtime/tasks', 'POST', {'prompt': '新问题', 'session_name': '工作记录'})]
    else:
        assert mutations == [('/runtime/tasks/7/session-name', 'PUT', {'name': '旧会话归档'}),
                             ('/runtime/tasks', 'POST', {'prompt': '新问题'})]


def test_clear_with_invalid_name_keeps_current_session(monkeypatch, capsys):
    from urllib.error import HTTPError

    prompts = iter(['/clear 123', '继续原会话', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    followups = []

    def call_api(path, *, method='GET', body=None):
        if method == 'PUT':
            assert path == '/runtime/tasks/7/session-name'
            raise HTTPError(path, 422, 'invalid', {}, None)
        if method == 'POST':
            assert path == '/runtime/tasks/7/followup'
            followups.append(body)
            return {}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '原会话回复'}

    runtime_chat(call_api, 7)

    assert followups == [{'prompt': '继续原会话'}]
    assert '已打开空白对话' not in capsys.readouterr().out


def test_resume_by_name_keeps_current_session_when_name_is_ambiguous(monkeypatch, capsys):
    from urllib.parse import parse_qs, urlsplit

    commands = iter(['/resume 核对 分支', '/status', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))

    def call_api(path, **kwargs):
        route = urlsplit(path)
        if route.path == '/runtime/sessions':
            assert parse_qs(route.query) == {'project_key': ['项目'], 'name': ['核对 分支']}
            return [{'session_id': 21}, {'session_id': 20}]
        assert route.path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '原回复'}

    runtime_chat(call_api, 7, project_key='项目')
    assert '会话 ID 为 21、20' in capsys.readouterr().out


@pytest.mark.parametrize('preview_key', [('text', ' '), 'preview'])
@pytest.mark.parametrize('missing', [False, True])
def test_session_picker_preview_is_bounded_and_keeps_selection(monkeypatch, capsys, preview_key, missing):
    from contextlib import nullcontext
    from urllib.error import HTTPError

    from personal_ai.interfaces.cli.terminal import Composer

    keys = iter(['down', preview_key, *([] if missing else ['escape']), 'escape'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))
    monkeypatch.setattr(Composer, 'read', lambda *_: '/exit')
    paths = []

    def call_api(path):
        if path == '/runtime/models':
            return {}
        if path.split('?', 1)[0] == '/runtime/skills/diagnostics':
            return {'skill_directories_with_invalid_names': []}
        if path.startswith('/runtime/model-balance'):
            return {}
        paths.append(path)
        if path == '/runtime/sessions?project_key=fixture':
            return [{'session_id': 3, 'status': 'paused', 'title': '首项'},
                    {'session_id': 5, 'status': 'completed', 'title': '预览项'}]
        assert path == '/runtime/sessions/5'
        if missing:
            raise HTTPError(path, 404, 'missing', {}, None)
        messages = [{'role': 'user', 'content': '过早消息'}] * 2
        messages += [{'role': 'assistant', 'content': '历史回复'}] * 5
        messages[-1] = {'role': 'assistant', 'content': '已中断的回复', 'interrupted': True}
        messages.append({'role': 'user', 'content': '章' * 310 + '\x1b[2J'})
        return {'messages': messages}

    runtime_chat(call_api, project_key='fixture', resume='')

    assert paths == ['/runtime/sessions?project_key=fixture', '/runtime/sessions/5']
    output = capsys.readouterr().out
    assert output.count('> #5  completed  预览项') >= 2
    if missing:
        assert '暂时无法预览会话' in output
    else:
        assert output.count('历史回复') == 4
        assert 'Agent' not in output
        assert '已中断的回复（未完成）' in output
        assert '你 > ' + '章' * 300 + '…' in output
        assert '过早消息' not in output
        assert '\x1b[2J' not in output


@pytest.mark.parametrize('action', [('text', '/'), 'all_projects'])
def test_session_picker_keeps_the_previous_list_after_a_failed_refresh(monkeypatch, capsys, action):
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    keys = iter([action, action, *(['escape'] if isinstance(action, tuple) else []), 'escape'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))

    def read(_self, label, _draft, _candidates, **_options):
        return '候选' if label == '搜索会话 > ' else '/exit'

    monkeypatch.setattr(Composer, 'read', read)
    queries = []

    def call_api(path):
        if path == '/runtime/models':
            return {}
        if path.startswith('/runtime/sessions'):
            queries.append(path)
            if len(queries) == 2:
                raise IncompleteRead(b'{')
            return [{'task_id': 2, 'session_id': 5, 'status': 'completed',
                     'title': '原会话' if len(queries) != 3 else '候选会话'}]
        if path.startswith('/runtime/skills/diagnostics'):
            return {'skill_directories_with_invalid_names': []}
        assert path.startswith('/runtime/model-balance')
        return {}

    runtime_chat(call_api, project_key='fixture', resume='')

    assert queries[1] == queries[2]
    output = capsys.readouterr().out
    assert output.count('> #5  completed  原会话') >= 2
    assert '暂时无法刷新会话列表' in output
    assert '> #5  completed  候选会话' in output


@pytest.mark.parametrize('clear_key', ['escape', ('text', '/')])
def test_session_picker_switches_scope_with_search_even_when_results_are_empty(monkeypatch, capsys, clear_key):
    from contextlib import nullcontext
    from urllib.parse import parse_qs, urlsplit

    from personal_ai.interfaces.cli.terminal import Composer

    keys = iter([('text', '/'), 'current_branch', 'all_worktrees', 'all_worktrees', 'all_projects', clear_key,
                 'current_branch', 'all_projects', 'escape'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))

    def read(_self, label, draft, _candidates, **_options):
        if label == '搜索会话 > ':
            return '' if draft else '目标'
        return '/exit'

    monkeypatch.setattr(Composer, 'read', read)
    roots = [Path('/repo/main'), Path('/repo/linked')]
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.worktree_roots', lambda _: roots)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.git_branch_digest', lambda _: 'c' * 64)
    queries = []

    def call_api(path):
        if path == '/runtime/models':
            return {}
        if path.split('?', 1)[0] == '/runtime/skills/diagnostics':
            return {'skill_directories_with_invalid_names': []}
        route = urlsplit(path)
        if route.path == '/runtime/sessions':
            queries.append(parse_qs(route.query))
            return []
        assert path.startswith('/runtime/model-balance')
        return {}

    runtime_chat(call_api, directory_project='/repo/main/frontend', resume='')

    digests = [sha256(str(root).encode()).hexdigest() for root in roots]
    current = {'project_key': ['/repo/main/frontend', '/repo/main'], 'worktree_digest': digests[:1]}
    all_worktrees = {'project_key': ['/repo/main', '/repo/main/frontend', '/repo/linked', '/repo/linked/frontend'],
                     'worktree_digest': digests}
    search = {'title_contains': ['目标']}
    branch = {'branch_digest': ['c' * 64]}
    assert queries == [
        current,
        current | search,
        current | search | branch,
        all_worktrees | search | branch,
        current | search | branch,
        search | branch,
        branch,
        {},
        current,
    ]
    assert '已返回默认范围' in capsys.readouterr().out


@pytest.mark.parametrize(('initial_keys', 'initial_search', 'term'), [
    ([('text', '/')], '', '旧会话'),
    ([('text', '旧')], '旧', '旧会话'),
    (['paste_start'], '', '旧会话'),
    ([('text', '2'), ('text', '0'), ('text', '2'), ('text', '6'), 'enter'], None, '2026'),
])
def test_terminal_session_picker_searches_outside_recent_rows_within_scope(monkeypatch, capsys, initial_keys,
                                                                         initial_search, term):
    from contextlib import nullcontext
    from urllib.parse import parse_qs, urlsplit

    from personal_ai.interfaces.cli.terminal import Composer

    keys = iter([*initial_keys, 'enter'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))

    def read(_self, label, draft, _candidates, **_options):
        if label == '搜索会话 > ':
            assert draft == initial_search
            assert _self.pasting is (initial_keys == ['paste_start'])
            return term
        return '/exit'

    monkeypatch.setattr(Composer, 'read', read)
    queries = []

    def call_api(path):
        if path.split('?', 1)[0] == '/runtime/skills/diagnostics':
            return {'skill_directories_with_invalid_names': []}
        route = urlsplit(path)
        if route.path == '/runtime/sessions':
            query = parse_qs(route.query)
            queries.append(query)
            if 'title_contains' in query:
                return [{'session_id': 9, 'task_id': 7, 'status': 'paused', 'title': '旧会话'}]
            return [{'session_id': 21, 'task_id': 20, 'status': 'paused', 'title': '近期会话'}]
        if path == '/runtime/sessions/9':
            return {'session_id': 9, 'task_id': 7, 'messages': [{'role': 'user', 'content': '旧会话历史'}]}
        if path == '/runtime/tasks/7':
            return {'id': 7, 'mode': 'interactive', 'status': 'paused'}
        assert path.startswith('/runtime/model-balance')
        return {}

    runtime_chat(call_api, project_key='fixture', resume='')

    assert queries == [{'project_key': ['fixture']}, {'project_key': ['fixture'], 'title_contains': [term]}]
    assert '旧会话历史' in capsys.readouterr().out


def test_session_picker_previews_the_same_compacted_history_it_opens(monkeypatch, capsys):
    monkeypatch.setenv('TERM', 'xterm-256color')
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    keys = iter(['preview', 'enter', 'enter'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))
    monkeypatch.setattr(Composer, 'read', lambda *_: '/exit')

    def call_api(path, *, method='GET'):
        assert method == 'GET'
        if path.startswith('/runtime/sessions?'):
            return [{'session_id': 5, 'task_id': 2, 'status': 'completed', 'title': '摘要会话'}]
        if path == '/runtime/sessions/5':
            return {'session_id': 5, 'task_id': 2, 'current_session_id': 5,
                    'messages': [{'role': 'assistant', 'content': '压缩前正文'}],
                    'resume_messages': [{'role': 'assistant', 'content': '已保存的摘要'},
                                        {'role': 'assistant', 'content': '未完成的新正文', 'interrupted': True}]}
        if path == '/runtime/tasks/2':
            return {'id': 2, 'mode': 'interactive', 'status': 'completed'}
        if path.startswith('/runtime/skills/diagnostics'):
            return {'skill_directories_with_invalid_names': []}
        assert path.startswith('/runtime/model-balance')
        return {}

    runtime_chat(call_api, project_key='fixture', resume='')
    output = capsys.readouterr().out
    assert '压缩前正文' not in output
    assert output.count('对话已压缩。') == 2
    assert '  已保存的摘要' in output
    assert '• 已保存的摘要' in output
    assert '未完成的新正文（未完成）' in output
    assert '以上为未完成的输出。' in output
    assert 'Agent' not in output


@pytest.mark.parametrize('startup_target', ['', '模糊查询', '同名会话'])
def test_terminal_session_picker_renames_selected_row_without_opening_it(monkeypatch, capsys, startup_target):
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    keys = iter(['down', 'rename', 'escape', *(['escape'] if startup_target else [])])
    entries = iter(['改后的名称', '/exit'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))
    monkeypatch.setattr(Composer, 'read', lambda *_: next(entries))
    renamed = []

    def call_api(path, *, method='GET', body=None):
        if path == '/runtime/models':
            return {}
        if path.split('?', 1)[0] == '/runtime/skills/diagnostics':
            return {'skill_directories_with_invalid_names': []}
        if path.startswith('/runtime/model-balance'):
            return {}
        if path.startswith('/runtime/sessions?name='):
            if startup_target == '同名会话':
                return [{'session_id': number, 'task_id': number, 'status': 'paused', 'title': startup_target}
                        for number in (21, 24)]
            return []
        if path == '/runtime/sessions?project_key=fixture' or '&title_contains=' in path:
            return [{'session_id': 21, 'task_id': 7, 'status': 'paused', 'title': '第一条'},
                    {'session_id': 24, 'task_id': 9, 'status': 'paused', 'title': '第二条'}]
        assert path == '/runtime/tasks/9/session-name' and method == 'PUT'
        renamed.append(body)
        return {'name': body['name']}

    runtime_chat(call_api, project_key='fixture', resume=startup_target)

    assert renamed == [{'name': '改后的名称'}]
    assert '> #24  paused  改后的名称' in capsys.readouterr().out


@pytest.mark.parametrize(('startup', 'fail_prefill'), [
    ({'resume': '12'}, False),
    ({'resume': '项目周报'}, False),
    ({'resume': '项目周报'}, True),
    ({'continue_latest': True}, False),
])
def test_startup_resume_lookup_failure_leaves_stdin_unread(monkeypatch, capsys, startup, fail_prefill):
    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('未恢复目标时不能读取后续输入'))
    calls = []

    def call_api(path):
        calls.append(path)
        assert path.startswith('/runtime/sessions')
        if fail_prefill and '?name=' in path:
            return []
        raise IncompleteRead(b'{')

    with pytest.raises(SystemExit) as failure:
        runtime_chat(call_api, **startup)

    assert failure.value.code == 1
    assert len(calls) == (2 if fail_prefill else 1)
    if fail_prefill:
        assert '?title_contains=' in calls[-1]
    assert '暂时无法查询会话' in capsys.readouterr().out


@pytest.mark.parametrize('missing_path', ['/runtime/sessions/21', '/runtime/tasks/7'])
def test_continue_exits_before_reading_input_when_selected_session_disappears(monkeypatch, capsys, missing_path):
    from urllib.error import HTTPError

    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('最近会话不可用时不能读取后续输入'))

    def call_api(path):
        if path == missing_path:
            raise HTTPError(path, 404, 'missing', {}, None)
        if path == '/runtime/sessions':
            return [{'session_id': 21}]
        assert path == '/runtime/sessions/21'
        return {'task_id': 7, 'session_id': 21, 'messages': []}

    with pytest.raises(SystemExit) as failure:
        runtime_chat(call_api, continue_latest=True)

    assert failure.value.code == 1
    assert '未找到该交互会话' in capsys.readouterr().out


@pytest.mark.parametrize('startup_target', ['', '同名会话'])
def test_text_session_picker_only_opens_a_listed_id(monkeypatch, capsys, startup_target):
    inputs = iter(['91', '21', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    opened = []

    def call_api(path):
        if path.startswith('/runtime/sessions?'):
            return [{'session_id': number, 'status': 'paused', 'title': '同名会话'} for number in (21, 20)]
        if path.startswith('/runtime/sessions/'):
            opened.append(path)
            assert path == '/runtime/sessions/21'
            return {'session_id': 21, 'task_id': 7, 'messages': [{'role': 'user', 'content': '选中会话'}]}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    runtime_chat(call_api, project_key='fixture', resume=startup_target)

    assert opened == ['/runtime/sessions/21']
    assert '请从当前列表选择会话 ID' in capsys.readouterr().out


@pytest.mark.parametrize(('target', 'message'), [
    ('9' * 20, '请输入有效的会话 ID'),
    ('长' * 201, '会话名称最多 200 个字符'),
    ('   ', '请输入会话名称或 ID'),
])
def test_invalid_startup_resume_stops_before_reading_input(monkeypatch, capsys, target, message):
    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('恢复参数无效时不能读取输入'))

    with pytest.raises(SystemExit) as failure:
        runtime_chat(lambda path: pytest.fail(f'不应请求 {path}'), resume=target)

    assert failure.value.code == 1
    assert message in capsys.readouterr().out


@pytest.mark.parametrize('status', [404, 503])
def test_startup_picker_lookup_failure_stops_after_selection(monkeypatch, capsys, status):
    from urllib.error import HTTPError

    def read_selection(_):
        monkeypatch.setattr('builtins.input', lambda _: pytest.fail('选中会话打开失败后不能读取输入'))
        return '21'

    monkeypatch.setattr('builtins.input', read_selection)

    def call_api(path):
        if path == '/runtime/sessions':
            return [{'session_id': 21, 'status': 'paused', 'title': '会话'}]
        assert path == '/runtime/sessions/21'
        raise HTTPError(path, status, 'fixture', {}, None)

    with pytest.raises(SystemExit) as failure:
        runtime_chat(call_api, resume='')

    assert failure.value.code == 1
    assert ('未找到该交互会话' if status == 404 else '暂时无法查询会话') in capsys.readouterr().out


def test_startup_resume_shows_exact_and_partial_matches_and_cancel_keeps_blank_chat(monkeypatch, capsys):
    commands = iter(['', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    calls = []

    def call_api(path):
        calls.append(path)
        rows = [{'session_id': number, 'status': 'paused', 'title': '核对'} for number in (21, 20)]
        if 'title_contains=' in path:
            rows.append({'session_id': 22, 'status': 'paused', 'title': '核对报告'})
        return rows

    runtime_chat(call_api, project_key='fixture', resume='核对')

    assert calls == ['/runtime/sessions?name=%E6%A0%B8%E5%AF%B9&project_key=fixture',
                     '/runtime/sessions?project_key=fixture&title_contains=%E6%A0%B8%E5%AF%B9']
    output = capsys.readouterr().out
    assert '#22  paused  核对报告' in output
    assert '#21  paused  核对' in output and '#20  paused  核对' in output


def test_continue_with_fork_and_no_sessions_exits_before_reading_input(monkeypatch, capsys):
    monkeypatch.setattr('builtins.input', lambda _: pytest.fail('没有分支起点时不能读取后续输入'))

    def call_api(path):
        assert path == '/runtime/sessions?project_key=empty'
        return []

    with pytest.raises(SystemExit) as failure:
        runtime_chat(call_api, project_key='empty', continue_latest=True, fork_session=True)

    assert failure.value.code == 1
    assert '暂无可恢复的交互会话' in capsys.readouterr().out


@pytest.mark.parametrize('sessions', [[{'session_id': 21}, {'session_id': 20}], []])
def test_continue_opens_only_the_most_recent_session_in_current_project(monkeypatch, capsys, sessions):
    commands = iter(['/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    calls = []

    def call_api(path):
        calls.append(path)
        if path == '/runtime/sessions?project_key=%2Frepo%2Fcheckout':
            return sessions
        if path == '/runtime/sessions/21':
            return {'task_id': 7, 'messages': [{'role': 'user', 'content': '最近会话的提问'}]}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    runtime_chat(call_api, directory_project='/repo/checkout', continue_latest=True)

    expected = ['/runtime/sessions?project_key=%2Frepo%2Fcheckout']
    if sessions:
        expected += ['/runtime/sessions/21', '/runtime/tasks/7']
    assert calls == expected
    assert ('最近会话的提问' if sessions else '暂无可恢复的交互会话') in capsys.readouterr().out


@pytest.mark.parametrize(('startup', 'terminal', 'model_alias'), [
    (True, True, None), (False, True, None), (True, False, None), (False, False, None), (True, True, 'fixture'),
])
def test_explicit_resume_attaches_to_running_background_session(monkeypatch, capsys, startup, terminal, model_alias):
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    inputs = iter(['/exit'] if startup else ['/resume 21', '/exit'])
    monkeypatch.setattr(Composer, 'available', property(lambda _: terminal))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: None)
    monkeypatch.setattr(Composer, 'clear', lambda _: None)
    monkeypatch.setattr(Composer, 'read', lambda *_: next(inputs))
    running = {'id': 7, 'mode': 'interactive', 'status': 'running', 'chat_detached': True}
    calls = []

    def call_api(path):
        if path == '/runtime/models':
            return {}
        if path.split('?', 1)[0] == '/runtime/skills/diagnostics':
            return {'skill_directories_with_invalid_names': []}
        if path.startswith('/runtime/model-balance?'):
            return {}
        calls.append(path)
        if path == '/runtime/sessions/21':
            return {'session_id': 21, 'task_id': 7, 'messages': [{'role': 'user', 'content': '原问题'}]}
        if path == '/runtime/tasks/7':
            return running
        assert path == '/runtime/tasks/7?progress_after=0'
        return running | {'status': 'completed', 'result': '实时回复', 'progress': []}

    attached = terminal and not model_alias
    if startup and not attached:
        with pytest.raises(SystemExit) as error:
            runtime_chat(call_api, resume='21', model_alias=model_alias)
        assert error.value.code == 1
    else:
        runtime_chat(call_api, resume='21' if startup else None)

    output = capsys.readouterr().out
    assert ('实时回复' in output) == attached
    assert ('/tasks 7' in output) == (not attached)
    assert calls == ['/runtime/sessions/21', '/runtime/tasks/7'] + (['/runtime/tasks/7?progress_after=0'] if attached else [])


@pytest.mark.parametrize(('status', 'fork'), [('running', False), ('running', True), ('completed', False)])
def test_continue_checks_if_latest_detached_session_is_still_running(monkeypatch, capsys, status, fork):
    monkeypatch.setattr('builtins.input', lambda _: '/exit')

    def call_api(path, *, method='GET', body=None):
        assert method == 'GET'
        if path == '/runtime/sessions?project_key=fixture':
            return [{'session_id': 21, 'task_id': 7}, {'session_id': 20, 'task_id': 6}]
        if path == '/runtime/sessions/21':
            return {'task_id': 7, 'session_id': 21, 'messages': [{'role': 'user', 'content': '后台会话历史'}]}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': status, 'chat_detached': True}

    if status == 'running':
        with pytest.raises(SystemExit) as error:
            runtime_chat(call_api, project_key='fixture', continue_latest=True, fork_session=fork)
        assert error.value.code == 1
    else:
        runtime_chat(call_api, project_key='fixture', continue_latest=True, fork_session=fork)

    output = capsys.readouterr().out
    assert ('正在后台运行' in output and '/tasks 7' in output) == (status == 'running')
    assert ('后台会话历史' in output) == (status == 'completed')


@pytest.mark.parametrize('ambiguous', [False, True])
def test_resume_by_exact_name_searches_all_current_worktrees(monkeypatch, capsys, ambiguous):
    from urllib.parse import parse_qs, urlsplit

    startup, linked = '/repo/main', '/repo/linked'
    commands = iter(['/resume 核对 分支', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat._worktree_projects', lambda _, **kwargs: [startup, linked])
    opened = []

    def call_api(path):
        route = urlsplit(path)
        if route.path == '/runtime/sessions':
            assert parse_qs(route.query) == {'project_key': [startup, linked], 'name': ['核对 分支']}
            return [{'session_id': 21}, {'session_id': 20}] if ambiguous else [{'session_id': 21}]
        if route.path == '/runtime/sessions/21':
            opened.append(21)
            return {'task_id': 7, 'messages': [{'role': 'user', 'content': '关联检出的旧问题'}]}
        assert route.path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    runtime_chat(call_api, directory_project=startup)
    output = capsys.readouterr().out
    assert opened == ([] if ambiguous else [21])
    assert ('会话 ID 为 21、20' if ambiguous else '关联检出的旧问题') in output


def test_rename_without_argument_preserves_current_session_after_truncated_reply(monkeypatch, capsys):
    commands = iter(['/rename', '/status', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    requests = []

    def call_api(path, *, method='GET', body=None):
        if method == 'PUT':
            requests.append((path, body))
            raise IncompleteRead(b'')
        assert path in {'/runtime/tasks/7', '/runtime/tasks/7?refresh_balance=true'}
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '原回复'}

    runtime_chat(call_api, 7)
    assert requests == [('/runtime/tasks/7/session-name', {'name': None})]
    assert '重命名结果未确认，请用 /resume 核对会话标题' in capsys.readouterr().out


def test_chat_prints_status_before_input_and_waits_for_followup(monkeypatch, capsys):
    base = {'id': 7, 'mode': 'interactive'}
    replies = iter([
        base | {'status': 'completed', 'result': '第一轮\x1b'},
        base | {'status': 'running'},
        base | {'status': 'completed', 'result': '第二轮'},
    ])
    inputs = iter(['', '继续解释', '/exit'])
    calls = []

    def call_api(path, *, method='GET', body=None):
        calls.append((path, method, body))
        if method == 'GET':
            return next(replies)

    def read(prompt):
        print(prompt)
        return next(inputs)

    monkeypatch.setattr('builtins.input', read)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.sleep', lambda _: None)
    runtime_chat(call_api, 7)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == '第一轮' and lines[1].startswith('任务#7 | 状态：completed')
    assert lines[2] == '你 > '
    assert lines[-3] == '第二轮' and lines[-2].startswith('任务#7 | 状态：completed')
    assert [call for call in calls if call[1] != 'GET'] == [
        ('/runtime/tasks/7/followup', 'POST', {'prompt': '继续解释'}),
    ]


@pytest.mark.parametrize('status', ['running', 'awaiting_user'])
def test_chat_returns_control_without_cancelling(status, monkeypatch, capsys):
    calls = []

    def call_api(path):
        calls.append(path)
        return {'id': 7, 'mode': 'interactive', 'status': status}

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.sleep', interrupt)
    monkeypatch.setattr('builtins.input', lambda _: '/exit')
    runtime_chat(call_api, 7)
    assert calls == ['/runtime/tasks/7']
    assert f'状态：{status}' in capsys.readouterr().out


@pytest.mark.parametrize(('during_poll', 'reopen'), [(False, False), (True, False), (True, True)])
def test_chat_returns_to_input_when_task_needs_recovery(monkeypatch, capsys, during_poll, reopen):
    running = {'id': 7, 'mode': 'interactive', 'status': 'running'}
    recovery = running | {'recovery_required': True}
    calls, drafts = [], []
    inputs = iter(['/tasks 7', '/exit'] if reopen else ['/exit'])

    def call_api(path, *, method='GET', body=None):
        assert method == 'GET'
        calls.append(path)
        if reopen and len(calls) > 2:
            return running | {'status': 'completed', 'result': '已接管并完成'}
        return running if during_poll and len(calls) == 1 else recovery

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    keys = iter([('text', '待发送的追问')] if during_poll else [])
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.key', lambda *_: next(keys))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', read)
    runtime_chat(call_api, 7, service_options=('--state', '/state dir', '--port', '9021'))

    expected_calls = ['/runtime/tasks/7']
    if during_poll:
        expected_calls.append('/runtime/tasks/7?progress_after=0')
    if reopen:
        expected_calls.extend(['/runtime/tasks/7', '/runtime/tasks/7'])
    assert calls == expected_calls
    assert drafts == ['待发送的追问' if during_poll else ''] * (2 if reopen else 1)
    output = capsys.readouterr().out
    assert '用 /recover 接管原任务。' in output
    assert ('已接管并完成' in output) is reopen


def test_chat_opens_paused_history_then_creates_a_task_on_first_message(monkeypatch, capsys):
    inputs = iter(['/help', '/resume', '11', '提前追问', '', '/new', '/status', '新任务', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    writes = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            return {'task_id': 8}
        return {
            '/runtime/model-balance': {'status': 'unavailable', 'reason': 'not_checked'},
            '/runtime/sessions': [{'session_id': 11, 'status': 'paused', 'title': '旧任务'}],
            '/runtime/sessions/11': {'task_id': 7, 'messages': [{'role': 'user', 'content': '旧问题'}]},
            '/runtime/tasks/7': {'id': 7, 'mode': 'interactive', 'status': 'paused'},
            '/runtime/tasks/8': {'id': 8, 'mode': 'interactive', 'status': 'completed', 'result': '新回复'},
        }[path]

    runtime_chat(call_api)
    output = capsys.readouterr().out
    assert all(value in output for value in ('#11', '旧问题', '状态：paused', '恢复任务，排队发送这条消息', '尚未提交任务', '新回复'))
    assert writes == [('/runtime/tasks', {'prompt': '新任务'})]


@pytest.mark.parametrize('lookup', ['/runtime/sessions', '/runtime/sessions/11', '/runtime/tasks/7'])
@pytest.mark.parametrize('failure', ['transport', 'truncated', 'invalid_json'])
def test_resume_can_retry_after_a_session_lookup_fails(monkeypatch, capsys, lookup, failure):
    from http.client import IncompleteRead
    from json import JSONDecodeError
    from urllib.error import HTTPError

    first_command = '/resume' if lookup == '/runtime/sessions' else '/resume 11'
    inputs = iter([first_command, '/resume 11', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []
    failed = False

    def call_api(path):
        nonlocal failed
        calls.append(path)
        if path == lookup and not failed:
            failed = True
            if failure == 'truncated':
                raise IncompleteRead(b'{', 1)
            if failure == 'invalid_json':
                raise JSONDecodeError('invalid response', '<html>', 0)
            if path == '/runtime/sessions':
                raise TimeoutError()
            raise HTTPError(path, 503, 'unavailable', {}, None)
        if path == '/runtime/sessions/11':
            return {'task_id': 7, 'messages': [{'role': 'user', 'content': '旧问题'}]}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    runtime_chat(call_api)
    first_attempt = ['/runtime/sessions/11', lookup] if lookup == '/runtime/tasks/7' else [lookup]
    assert calls == first_attempt + ['/runtime/sessions/11', '/runtime/tasks/7']
    output = capsys.readouterr().out
    assert '可再次输入 /resume' in output and '旧问题' in output
    assert output.count('旧问题') == 1


@pytest.mark.parametrize(('body', 'message'), [
    (b'{"detail":"task conflict"}', 'task conflict'),
    (b'private upstream response', '无法提交消息。'),
])
def test_chat_keeps_draft_after_submission_conflict(monkeypatch, capsys, body, message):
    from io import BytesIO
    from urllib.error import HTTPError

    calls = []
    inputs = iter(['待提交内容', '/exit'])

    def read(_self, _label, draft, _candidates):
        calls.append(draft)
        return next(inputs)

    error_body = body

    def call_api(path, *, method='GET', body=None):
        assert (path, method, body) == ('/runtime/tasks', 'POST', {'prompt': '待提交内容'})
        raise HTTPError(path, 409, 'conflict', {}, BytesIO(error_body))

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    assert calls == ['', '待提交内容']
    output = capsys.readouterr().out
    assert message in output
    assert 'private upstream response' not in output


@pytest.mark.parametrize('response_lost', [False, True])
def test_chat_lists_previews_exports_accepts_and_revises_artifact(tmp_path, monkeypatch, capsys, response_lost):
    from http.client import IncompleteRead

    route = '/runtime/tasks/7'
    artifact = {'id': 3, 'task_id': 7, 'kind': 'runtime_response', 'format': 'text/markdown',
                'content_ref': 'runtime-message://12', 'content': '正文\x1b'}
    task = {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '回复', 'artifacts': [artifact]}
    inputs = iter(['/artifacts 3', '/export 3', '/export 3', '/accept 3', '/artifacts', '/revise 精简摘要', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Path.home', lambda: tmp_path)
    mutations = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            mutations.append((path, body))
            if path.endswith('/accept'):
                task['accepted_artifact_ids'] = [3]
                if response_lost:
                    raise IncompleteRead(b'{', 1)
            return {}
        return {route: task, f'{route}/artifacts/3': artifact}[path]

    runtime_chat(call_api, 7)
    output = capsys.readouterr().out
    assert '#3  对话回复 · 可预览  ·  已接受' in output
    assert all(text in output for text in ('来源 runtime-message://12', '正文', '已导出到', '原文件保持原样'))
    assert ('已接受产物 #3' in output) is not response_lost
    if response_lost:
        assert '产物 #3 的接受结果未确认，请用 /artifacts 核对' in output
    assert '\x1b' not in output
    exported = tmp_path / 'personal-ai-data/outputs/runtime/runtime-7-artifact-3.md'
    assert exported.read_text() == artifact['content']
    assert mutations == [(f'{route}/artifacts/3/accept', None),
                         (f'{route}/followup', {'prompt': '请按这次反馈修订当前产物并给出完整版本：\n精简摘要'})]


@pytest.mark.parametrize('failure', ['unavailable', 'truncated'])
def test_chat_export_can_retry_after_lookup_failure_and_preserves_existing_file(tmp_path, monkeypatch, capsys, failure):
    from urllib.error import HTTPError

    route = '/runtime/tasks/7'
    task = {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '回复'}
    artifact = {'id': 3, 'task_id': 7, 'format': 'text/plain', 'content': '产物正文'}
    inputs = iter(['/export 3', '/export 3', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Path.home', lambda: tmp_path)
    output = tmp_path / 'personal-ai-data/outputs/runtime/runtime-7-artifact-3.txt'
    output.parent.mkdir(parents=True)
    output.write_text('用户原文件', encoding='utf-8')
    attempts = 0

    def call_api(path):
        nonlocal attempts
        if path == route:
            return task
        assert path == f'{route}/artifacts/3'
        attempts += 1
        if attempts == 1:
            if failure == 'unavailable':
                raise HTTPError(path, 503, 'unavailable', {}, None)
            raise IncompleteRead(b'{', 1)
        return artifact

    runtime_chat(call_api, 7)

    log = capsys.readouterr().out
    assert '暂时无法读取产物' in log
    assert '目标文件已存在，原文件保持原样' in log
    assert '已导出到' not in log
    assert attempts == 2
    assert output.read_text(encoding='utf-8') == '用户原文件'


def test_chat_resolves_only_the_tool_record_shown_to_user(monkeypatch, capsys):
    route = '/runtime/tasks/7'
    inputs = iter(['/resolve', 'succeeded', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    task = {'id': 7, 'mode': 'interactive', 'status': 'awaiting_user',
            'pending_confirmation': {'id': 29, 'tool': 'write', 'call_id': 'call-1'}}
    mutations = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            mutations.append((path, body))
            task.update(status='completed', pending_confirmation=None, result='已继续')
        return task.copy()

    runtime_chat(call_api, 7)
    assert mutations == [(f'{route}/resolve', {'resolution': 'succeeded', 'tool_record_id': 29})]
    assert 'call-1' in capsys.readouterr().out


@pytest.mark.parametrize('applied', [False, True])
@pytest.mark.parametrize('http_failure', [False, True])
def test_resolve_lost_response_only_rechecks_current_tool_record(monkeypatch, capsys, applied, http_failure):
    from urllib.error import HTTPError

    route = '/runtime/tasks/7'
    inputs = iter(['/resolve', 'succeeded', '/resolve', *([] if applied else ['']), '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    task = {'id': 7, 'mode': 'interactive', 'status': 'awaiting_user',
            'pending_confirmation': {'id': 29, 'tool': 'write', 'call_id': 'call-1'}}
    calls = []

    def call_api(path, *, method='GET', body=None):
        calls.append((method, path, body))
        if method == 'POST':
            if applied:
                task.update(status='completed', pending_confirmation=None, result='已继续')
            if http_failure:
                raise HTTPError(path, 503, 'unavailable', {}, None)
            raise ConnectionResetError()
        return task.copy()

    runtime_chat(call_api, 7)
    assert calls == [
        ('GET', route, None), ('GET', route, None),
        ('POST', f'{route}/resolve', {'resolution': 'succeeded', 'tool_record_id': 29}),
        ('GET', route, None),
    ]
    output = capsys.readouterr().out
    assert '确认结果未收到' in output
    assert output.count('"call_id": "call-1"') == (1 if applied else 2)
    assert ('当前没有待确认的工具结果' in output) is applied


def test_ctrl_g_detaches_and_tasks_opens_result_without_cancelling(monkeypatch, capsys):
    route = '/runtime/tasks/7'
    running = {'id': 7, 'mode': 'interactive', 'status': 'running'}
    completed = running | {'status': 'completed', 'result': '后台结果'}
    mutations, skill_queries = [], []
    project_skills = '/runtime/skills?project_key=%2Fproject'
    task_skills = project_skills + '&task_id=7'

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            mutations.append(path)
            return {'task_id': 7}
        if path in {project_skills, task_skills}:
            skill_queries.append(path)
            if path == task_skills:
                return [{'alias': 'nested-reader', 'scope': 'project-source', 'directory': '/project/nested/reader'}]
            return []
        assert path == route
        return completed if mutations else running

    def read(_self, _label, _draft, candidates):
        if not skill_queries:
            assert candidates('$nested') == []
            return '/tasks 7'
        assert candidates('$nested') == [('$nested-reader ', 15, '项目技能 · 待导入')]
        return '/exit'

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: 10)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.key', lambda *_: 'detach')
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', read)
    runtime_chat(call_api, 7, project_key='/project')
    assert mutations == [f'{route}/detach']
    assert skill_queries == [project_skills, task_skills]
    output = capsys.readouterr().out
    assert '后台任务 #7 已完成' in output
    assert '后台结果' in output


def test_tasks_lists_actionable_background_work_first(monkeypatch, capsys):
    inputs = iter(['/tasks', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))

    def call_api(path):
        if path == '/runtime/tasks/2':
            return {'status': 'running'}
        assert path == '/runtime/tasks'
        return [
            {'id': 1, 'status': 'completed', 'title': '已交付', 'has_artifacts': True},
            {'id': 2, 'status': 'running', 'title': '后台跟进', 'recovered': True},
            {'id': 3, 'status': 'blocked', 'title': '需要审批', 'pending_action': 'approve_write'},
            {'id': 4, 'status': 'running', 'title': '后台简报', 'pending_action': 'recover',
             'recovery_block_message': '原目录授权已失效'},
            {'id': 5, 'status': 'paused', 'title': '手动暂停'},
        ]

    runtime_chat(call_api)
    output = capsys.readouterr().out
    assert output.index('需要处理') < output.index('已从上次进度接续') < output.index('已结束')
    assert '#3  审批文件覆盖' in output and '/approve 查看改动' in output
    assert '#4  等待接管  后台简报 · /recover 接管任务 · 原目录授权已失效' in output
    assert '#5  已暂停' in output and '打开任务后可继续' in output
    assert '打开后用 /artifacts 查看产物' in output


@pytest.mark.parametrize('mode', ['interactive', 'background'])
def test_recover_command_only_recovers_the_open_task(monkeypatch, capsys, mode):
    from collections import deque

    inputs = iter(['/recover', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    task = {'id': 7, 'status': 'paused', 'mode': mode}
    reads = deque([task | {'recovery_required': True}, task])
    posts = []

    def api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append(path)
            return task
        assert path == '/runtime/tasks/7'
        return reads.popleft()

    runtime_chat(api, 7)

    assert posts == ['/runtime/tasks/7/recover']
    assert '已接回原任务，仍保持暂停。' in capsys.readouterr().out


@pytest.mark.parametrize(('decision', 'action'), [('y', 'approve-write'), ('n', 'reject-write')])
def test_tasks_opens_background_approval_and_requires_confirmation(monkeypatch, capsys, decision, action):
    route = '/runtime/tasks/7'
    pending = {'id': 7, 'mode': 'background', 'status': 'blocked', 'pending_write_approval': {
        'tool_record_id': 29, 'path': '/workspace/weekly.md', 'diff': '-旧版本\n+新版本',
    }}
    inputs = iter(['/tasks 7', '/approve', '', '/approve', decision, '/new', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    mutations = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            mutations.append(path)
            return {'task_id': 7, 'status': 'running'}
        assert path == route
        return (pending | {'status': 'running', 'pending_write_approval': None}) if mutations else pending

    runtime_chat(call_api)
    assert mutations == [f'{route}/{action}/29']
    output = capsys.readouterr().out
    assert '/workspace/weekly.md' in output and '+新版本' in output
    assert '已打开空白对话' in output


@pytest.mark.parametrize(('decision', 'action'), [('y', 'approve-write'), ('n', 'reject-write')])
@pytest.mark.parametrize('applied', [False, True])
def test_overwrite_decision_with_lost_response_can_be_checked(monkeypatch, capsys, decision, action, applied):
    from urllib.error import HTTPError

    route = '/runtime/tasks/7'
    pending = {'id': 7, 'mode': 'background', 'status': 'blocked', 'pending_write_approval': {
        'tool_record_id': 29, 'path': '/workspace/weekly.md', 'diff': '-旧版本\n+新版本',
    }}
    inputs = iter(['/approve', decision, '/approve', *([] if applied else ['']), '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path, *, method='GET', body=None):
        calls.append((method, path))
        if method == 'POST':
            if applied:
                pending['pending_write_approval'] = None
            if decision == 'y':
                raise ConnectionResetError()
            raise HTTPError(path, 503, 'unavailable', {}, None)
        return pending.copy()

    runtime_chat(call_api, 7)
    assert calls == [('GET', route), ('GET', route), ('POST', f'{route}/{action}/29'), ('GET', route)]
    output = capsys.readouterr().out
    assert '覆盖审批结果未收到' in output
    assert ('当前没有待审批的覆盖操作' in output) is applied
    assert output.count('+新版本') == (1 if applied else 2)


def test_chat_recalls_only_the_current_sessions_submitted_messages(monkeypatch):
    from personal_ai.interfaces.cli.terminal import Composer

    inputs = iter([
        ('旧问题', '继续追问'),
        ('继续追问', '/new'),
        ('', '独立会话的问题'),
        ('独立会话的问题', '/resume 11'),
        ('继续追问', '/exit'),
    ])
    messages = {
        11: [{'role': 'user', 'content': '旧问题'}, {'role': 'assistant', 'content': '旧回复'}],
        12: [{'role': 'user', 'content': '独立会话的问题'}],
    }

    def read(self, _label, draft, _candidates):
        expected, submitted = next(inputs)
        self.reset(draft)
        self.edit('up')
        assert self.text == expected
        self.edit('down')
        assert self.text == draft
        return submitted

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            if path.endswith('/followup'):
                messages[11].append({'role': 'user', 'content': body['prompt']})
                return {}
            assert path == '/runtime/tasks' and body == {'prompt': '独立会话的问题'}
            return {'task_id': 8}
        number = int(path.rsplit('/', 1)[-1])
        if path.startswith('/runtime/sessions/'):
            return {'task_id': number - 4, 'session_id': number, 'messages': messages[number]}
        return {'id': number, 'session_id': number + 4, 'mode': 'interactive',
                'status': 'completed', 'result': '回复'}

    monkeypatch.setattr(Composer, 'read', read)
    runtime_chat(call_api, 7)
    assert next(inputs, None) is None


@pytest.mark.parametrize('confirmed', [False, True])
def test_chat_previews_initial_grant_and_requires_separate_retry_confirmation(tmp_path, monkeypatch, capsys, confirmed):
    material = tmp_path / 'first grant.md'
    material.write_text('内容')
    status_path = '/runtime/tasks/7'
    inputs = iter([f'/authorize read {material}', 'y' if confirmed else '', '/retry', '', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    writes = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            return {}
        if path == status_path:
            return {'id': 7, 'mode': 'interactive', 'status': 'blocked', 'permission': {'state': 'declared'},
                    'pending_initial_authorization': {'tool': 'read', 'tool_record_id': 23}}
        raise AssertionError(path)

    runtime_chat(call_api, 7)
    output = capsys.readouterr().out
    assert all(text in output for text in ('read', str(material), '有效至'))
    if confirmed:
        (path, grant), = writes
        assert path == f'{status_path}/authorize'
        assert grant == {'initial': True, 'capabilities': ['document.read'], 'read_files': [str(material)],
                         'expires_at': grant['expires_at']}
    else:
        assert writes == []


def test_chat_submits_explicit_long_term_weekly_feedback_to_rsi(monkeypatch, capsys):
    inputs = iter(['/learn 今后摘要使用列表', '实习/周报', '31', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            calls.append((path, body))
            return {'id': 12, 'status': 'queued'}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'status': 'completed', 'mode': 'interactive',
                'skill_scope': 'weekly', 'result': '周报正文'}

    runtime_chat(call_api, 7)
    assert calls == [('/skills/auto-revisions?source=weekly&project_key=%E5%AE%9E%E4%B9%A0%2F%E5%91%A8%E6%8A%A5',
                      {'feedback': '今后摘要使用列表', 'task_id': 7, 'ticket': 31})]
    assert 'Skill 修订 #12，状态 queued' in capsys.readouterr().out


@pytest.mark.parametrize('failure', ['timeout', 'http_503', 'truncated', 'invalid_json'])
def test_chat_preserves_weekly_feedback_after_uncertain_revision_submission(monkeypatch, capsys, failure):
    from http.client import IncompleteRead
    from io import BytesIO
    from json import JSONDecodeError
    from urllib.error import HTTPError

    prompt = '/learn 今后摘要使用列表'
    inputs = iter([prompt, '/exit'])
    replies = iter(['项目甲', '31'])
    drafts = []
    submissions = []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            submissions.append(body)
            if failure == 'http_503':
                raise HTTPError(path, 503, '服务不可用', {}, BytesIO(b'private error body'))
            if failure == 'truncated':
                raise IncompleteRead(b'{', 1)
            if failure == 'invalid_json':
                raise JSONDecodeError('private invalid response', '<html>', 0)
            raise TimeoutError('private transport details')
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'status': 'completed', 'mode': 'interactive',
                'skill_scope': 'weekly', 'result': '周报正文'}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    monkeypatch.setattr('builtins.input', lambda _: next(replies))
    runtime_chat(call_api, 7)
    assert drafts[:2] == ['', prompt]
    assert submissions == [{'feedback': '今后摘要使用列表', 'task_id': 7, 'ticket': 31}]
    output = capsys.readouterr().out
    assert '反馈提交结果未确认' in output and "skill-revisions --project-key '项目甲'" in output
    assert 'private' not in output


@pytest.mark.parametrize('mode', ['new', 'followup', 'skill'])
@pytest.mark.parametrize('failure', ['http', 'connection', 'timeout', 'reset', 'truncated', 'invalid_json'])
def test_chat_keeps_draft_and_allows_task_lookup_after_uncertain_submission(monkeypatch, capsys, mode, failure):
    from http.client import IncompleteRead
    from io import BytesIO
    from json import JSONDecodeError
    from urllib.error import HTTPError, URLError

    prompt = '$weekly 整理本周进展' if mode == 'skill' else '整理本周进展'
    reads = []
    inputs = iter([prompt, '/resume', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: '11')
    writes = []
    lookups = []

    def read(_self, _label, draft, _candidates):
        reads.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            if failure == 'http':
                raise HTTPError(path, 500, 'server error', {}, BytesIO(b'private response body'))
            if failure == 'connection':
                raise URLError('private connection diagnostic')
            if failure == 'timeout':
                raise TimeoutError('private timeout diagnostic')
            if failure == 'truncated':
                raise IncompleteRead(b'private truncated response', 5)
            if failure == 'invalid_json':
                raise JSONDecodeError('private invalid response', '<html>', 0)
            raise ConnectionResetError('private reset diagnostic')
        if path == '/runtime/skills':
            return [{'alias': 'weekly', 'version': 'bound-weekly-version'}]
        if path == '/runtime/sessions':
            lookups.append(path)
            return [{'session_id': 11, 'status': 'completed', 'title': '已接收的任务'}]
        recovered_id = 7 if mode == 'followup' else 8
        if path == '/runtime/sessions/11':
            lookups.append(path)
            return {'task_id': recovered_id, 'messages': [{'role': 'assistant', 'content': '会话已保存'}]}
        assert path == f'/runtime/tasks/{recovered_id}'
        return {'id': recovered_id, 'mode': 'interactive', 'status': 'completed', 'result': '上一轮回复'}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api, 7 if mode == 'followup' else None)
    assert reads[:2] == ['', prompt]
    if mode == 'followup':
        assert reads[-1] == prompt
    expected_path = '/runtime/tasks/7/followup' if mode == 'followup' else '/runtime/tasks'
    expected_body = {'prompt': '整理本周进展'}
    if mode == 'skill':
        expected_body.update(skill_scope='weekly', skill_version='bound-weekly-version')
    assert writes == [(expected_path, expected_body)]
    assert lookups == ['/runtime/sessions', '/runtime/sessions/11']
    output = capsys.readouterr().out
    assert '用 /resume 核对会话记录' in output and '已接收的任务' in output and '会话已保存' in output
    assert 'private' not in output


def test_chat_keeps_followup_draft_when_opened_session_is_still_paused(monkeypatch, capsys):
    inputs = iter(['/resume 11', '尚未发送的追问', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: '')
    drafts = []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        assert method == 'GET', '暂停会话不能发起追问'
        if path == '/runtime/sessions/11':
            return {'task_id': 7, 'messages': []}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    assert drafts == ['', '', '尚未发送的追问']
    assert '恢复任务，排队发送这条消息' in capsys.readouterr().out


@pytest.mark.parametrize('prompt', ['继续，给你权限', '帮我看看这个网页', '继续'])
def test_chat_followup_after_declined_web_approval(monkeypatch, capsys, prompt):
    inputs = iter([prompt, '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(inputs))
    task = {'id': 7, 'mode': 'interactive', 'status': 'blocked',
            'attempts': [{'id': 9, 'reason': 'web_approval_not_granted'}]}
    posts = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append((path, body))
            task.update(status='completed', result='已处理')
        return task.copy()

    runtime_chat(call_api, 7)
    assert posts == [('/runtime/tasks/7/followup', {'prompt': prompt})]
    assert '需要联网时会重新弹出授权' not in capsys.readouterr().out


@pytest.mark.parametrize(('state', 'detail', 'next_step'), [
    ('blocked', {'pending_write_approval': True}, '查看文件覆盖审批'),
    ('blocked', {'pending_initial_authorization': {'tool': 'read'}}, '查看工具授权'),
    ('awaiting_user', {'pending_confirmation': {'id': 3}}, '核实上一步操作结果'),
    ('completed', {'usage': {'model_turns_remaining': 0}}, '模型调用额度已用完'),
    ('context_limit', {'context_compaction_available': False}, '上下文已达上限'),
    ('iteration_limit', {}, '上一轮已达到执行回合上限'),
    ('completed', {'mode': 'background'}, '在新对话中发送这条消息'),
    ('output_limit', {}, '把这条消息作为续写要求'),
    ('failed', {'attempts': [{'reason': 'provider_connection'}]}, '用原会话已有资料处理这条消息'),
    ('blocked', {'attempts': [{'reason': 'tool_budget_exhausted'}]}, '工具额度已用完'),
    ('failed', {'attempts': [{'reason': 'local_failure'}]}, '在新对话中发送这条消息'),
])
def test_chat_keeps_draft_and_explains_why_followup_is_blocked(monkeypatch, capsys, state, detail, next_step):
    inputs = iter(['新的补充', '/exit'])
    drafts = []
    monkeypatch.setattr('builtins.input', lambda _: '')

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        assert path == '/runtime/tasks/7' and method == 'GET'
        return {'id': 7, 'mode': 'interactive', 'status': state, 'result': '前一轮回复'} | detail

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api, 7)
    assert drafts == ['', '新的补充']
    assert next_step in capsys.readouterr().out


@pytest.mark.parametrize('after', ['paused', 'deleted', 'budget', 'unchanged'])
def test_chat_handles_followup_rejected_after_state_changes(monkeypatch, capsys, after):
    from urllib.error import HTTPError

    inputs = iter(['改成只给结论', '/exit'])
    drafts, sends = [], []
    previous = {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '前一轮结果'}

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        assert path == '/runtime/tasks/7' or path == '/runtime/tasks/7/followup'
        if method == 'POST':
            sends.append(body)
            raise HTTPError(path, 409, 'conflict', {}, None)
        if sends:
            if after == 'deleted':
                raise HTTPError(path, 404, 'missing', {}, None)
            if after == 'paused':
                return previous | {'status': 'paused'}
            if after == 'budget':
                return previous | {'usage': {'model_turns_remaining': 0}}
        return previous.copy()

    monkeypatch.setattr('builtins.input', lambda _: '')
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api, 7)
    assert sends == [{'prompt': '改成只给结论'}]
    assert drafts == ['', '改成只给结论']
    assert {'paused': '恢复任务，排队发送', 'deleted': '原会话已删除',
            'budget': '原会话的模型调用额度已用完', 'unchanged': '输入已保留'}[after] in capsys.readouterr().out


@pytest.mark.parametrize(('state', 'detail', 'selection', 'expected'), [
    ('completed', {'usage': {'model_turns_remaining': 0}}, '1',
     ('/runtime/tasks', {'prompt': '改为只列关键结论'})),
    ('completed', {'mode': 'background'}, '1',
     ('/runtime/tasks', {'prompt': '改为只列关键结论'})),
    ('output_limit', {}, '1',
     ('/runtime/tasks/7/continue-output?expected_model_call_id=23', {'instruction': '改为只列关键结论'})),
    ('blocked', {'attempts': [{'reason': 'tool_budget_exhausted'}]}, '1',
     ('/runtime/tasks/7/followup', {'prompt': '改为只列关键结论', 'existing_material_only': True})),
    ('paused', {}, '1', ('/runtime/tasks/7/resume', None)),
])
def test_followup_action_uses_original_message(monkeypatch, state, detail, selection, expected):
    writes = []
    inputs = iter(['改为只列关键结论', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: selection)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(inputs))

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            return {'task_id': 8 if path == '/runtime/tasks' else 7}
        if path.endswith('/partial-response?latest_only=true'):
            return {'available': True, 'model_call_id': 23}
        task = {'id': 8 if path.endswith('/8') else 7, 'mode': 'interactive', 'result': '完成'}
        return task | ({'status': 'completed'} if writes else {'status': state} | detail)

    runtime_chat(call_api, 7)
    assert writes[0] == expected
    if state == 'paused':
        assert writes[1:] == [('/runtime/tasks/7/followup', {'prompt': '改为只列关键结论'})]
    else:
        assert len(writes) == 1


def test_followup_opens_confirmation_and_preserves_message(monkeypatch):
    inputs = iter(['还有一个要求', '/exit'])
    answers = iter(['1', 'cancelled'])
    drafts, writes = [], []
    monkeypatch.setattr('builtins.input', lambda _: next(answers))

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
        task = {'id': 7, 'mode': 'interactive'}
        if writes:
            return task | {'status': 'cancelled'}
        return task | {'status': 'awaiting_user', 'pending_confirmation': {'id': 14}}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api, 7)
    assert writes == [('/runtime/tasks/7/resolve', {'resolution': 'cancelled', 'tool_record_id': 14})]
    assert drafts == ['', '还有一个要求']


@pytest.mark.parametrize('allowed', [True, False])
def test_chat_lets_server_decide_followup_after_context_limit(monkeypatch, capsys, allowed):
    from io import BytesIO
    from urllib.error import HTTPError

    inputs = iter(['/resume 11', '继续核对第一份材料', '/exit'])
    drafts, submissions = [], []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        if path == '/runtime/sessions/11':
            return {'task_id': 7, 'messages': []}
        if method == 'POST':
            assert path == '/runtime/tasks/7/followup'
            submissions.append(body)
            if not allowed:
                raise HTTPError(path, 409, 'conflict', {}, BytesIO(b'{"detail":"context gate"}'))
            return {'task_id': 7, 'session_id': 11, 'status': 'running'}
        assert path == '/runtime/tasks/7'
        task = {'id': 7, 'mode': 'interactive'}
        if allowed and submissions:
            return task | {'status': 'completed', 'result': '已继续核对'}
        return task | {'status': 'context_limit'}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    assert submissions == [{'prompt': '继续核对第一份材料'}]
    assert drafts == ['', '', '' if allowed else '继续核对第一份材料']
    assert ('已继续核对' if allowed else 'context gate') in capsys.readouterr().out


@pytest.mark.parametrize(('prompt', 'case', 'notice'), [
    ('continue', 'completed', '已拼接全文'),
    ('继续', 'completed', '已拼接全文'),
    ('继续写，后面只保留结论', 'completed', '已拼接全文'),
    ('继续', 'missing', '没有已保存的截断正文'),
    ('继续', 'stale', '调用编号已变化'),
    ('continue', 'timeout', '续写请求结果未确认'),
])
def test_chat_continues_saved_output_after_explicit_request(monkeypatch, capsys, prompt, case, notice):
    from io import BytesIO
    from urllib.error import HTTPError

    inputs = iter([prompt, '/exit'])
    posts = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append(path)
            assert body == ({'instruction': prompt} if prompt.startswith('继续写') else None)
            if case == 'timeout':
                raise TimeoutError
            if case == 'stale':
                response = BytesIO('{"detail":"调用编号已变化"}'.encode())
                raise HTTPError(path, 409, 'conflict', {}, response)
            return {'task_id': 7, 'session_id': 11, 'status': 'running'}
        if path == '/runtime/tasks/7/partial-response?latest_only=true':
            return {'available': False} if case == 'missing' else {'available': True, 'model_call_id': 19}
        assert path == '/runtime/tasks/7'
        task = {'id': 7, 'mode': 'interactive', 'status': 'output_limit'}
        if posts and case == 'completed':
            return task | {'status': 'completed', 'result': '已拼接全文'}
        return task

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(inputs))
    runtime_chat(call_api, 7)
    assert posts == ([] if case == 'missing' else ['/runtime/tasks/7/continue-output?expected_model_call_id=19'])
    assert notice in capsys.readouterr().out


@pytest.mark.parametrize('failure', ['connection', 'timeout', 'reset', 'truncated'])
@pytest.mark.parametrize('recovering', [False, True])
def test_idle_task_watch_keeps_composer_and_recovers_after_network_failure(monkeypatch, capsys, failure, recovering):
    from urllib.error import URLError

    clock = {'now': -1}
    reads = 0
    polls = []

    def read(self, _label, _draft, _candidates):
        nonlocal reads
        reads += 1
        if reads == 1:
            return '/tasks'
        self.reset('编辑中的草稿')
        for now in (10, 20, 30):
            clock['now'] = now
            self.on_idle()
            assert self.text == '编辑中的草稿'
        return '/exit'

    def call_api(path, *, method='GET', body=None):
        assert method == 'GET', '轮询失败不能重发或取消任务'
        if path == '/runtime/tasks':
            return [{'id': 7, 'status': 'running', 'title': '后台任务'}]
        assert path == '/runtime/tasks/7'
        polls.append(path)
        if len(polls) == 1:
            if failure == 'connection':
                raise URLError('private connection diagnostic')
            if failure == 'timeout':
                raise TimeoutError('private timeout diagnostic')
            if failure == 'truncated':
                raise IncompleteRead(b'')
            raise ConnectionResetError('private reset diagnostic')
        if recovering:
            return {'id': 7, 'status': 'running', 'recovery_required': True}
        return {'id': 7, 'status': 'completed'}

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: clock['now'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    assert reads == 2 and len(polls) == 2
    output = capsys.readouterr().out
    outcome = '等待接管' if recovering else '已完成'
    assert output.count(f'后台任务 #7 {outcome}') == 1
    assert 'private' not in output


@pytest.mark.parametrize('failure', ['not_found', 'unavailable', 'truncated'])
def test_idle_task_watch_reports_other_completion_when_first_lookup_fails(monkeypatch, capsys, failure):
    from urllib.error import HTTPError

    now = -1
    inputs = iter(('/tasks', '/exit'))
    polls = []
    ids = (7, 8)

    def read(self, _label, _draft, _candidates):
        nonlocal now
        command = next(inputs)
        if command == '/tasks':
            return command
        self.reset('编辑中的草稿')
        now = 10
        self.on_idle()
        first, = polls[:1]
        other, = set(ids) - {first}
        assert polls == [first, other]
        assert f'后台任务 #{other} 已完成' in capsys.readouterr().out

        now = 14
        self.on_idle()
        assert polls == [first, other]
        now = 15
        self.on_idle()
        assert polls == ([first, other] if failure == 'not_found' else [first, other, first])
        output = capsys.readouterr().out
        assert f'后台任务 #{other} 已完成' not in output
        assert output.count(f'后台任务 #{first} 已完成') == (failure != 'not_found')
        assert self.text == '编辑中的草稿'
        return command

    def call_api(path, *, method='GET', body=None):
        assert (method, body) == ('GET', None)
        if path == '/runtime/tasks':
            return [{'id': number, 'status': 'running', 'title': '后台任务'} for number in ids]
        number = int(path.rsplit('/', 1)[1])
        assert path == f'/runtime/tasks/{number}' and number in ids
        polls.append(number)
        if len(polls) == 1:
            if failure == 'truncated':
                raise IncompleteRead(b'')
            if failure == 'unavailable':
                raise HTTPError(path, 503, '', None, None)
        if failure == 'not_found' and number == polls[0]:
            raise HTTPError(path, 404, '', None, None)
        return {'id': number, 'status': 'completed'}

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: now)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)


@pytest.mark.parametrize('failure', ['connection', 'timeout', 'reset', 'http', 'truncated', 'invalid_json'])
def test_skill_completion_keeps_input_and_recovers_without_repeated_requests(monkeypatch, capsys, failure):
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    clock = {'now': 0}
    requests = []

    def call_api(path, *, method='GET', body=None):
        assert (path, method, body) == ('/runtime/skills', 'GET', None)
        requests.append(path)
        if len(requests) == 1:
            if failure == 'connection':
                raise URLError('private connection diagnostic')
            if failure == 'timeout':
                raise TimeoutError('private timeout diagnostic')
            if failure == 'reset':
                raise ConnectionResetError('private reset diagnostic')
            if failure == 'truncated':
                raise IncompleteRead(b'private response')
            if failure == 'invalid_json':
                raise JSONDecodeError('private response diagnostic', '', 0)
            raise HTTPError(path, 503, 'private provider diagnostic', {}, BytesIO(b'private response'))
        return [{'alias': 'weekly'}]

    def read(self, _label, _draft, candidates):
        self.reset('$we')
        assert candidates(self.text) == []
        assert self.text == '$we'
        clock['now'] = 4
        assert candidates(self.text) == []
        assert len(requests) == 1
        clock['now'] = 5
        assert candidates(self.text) == [('$weekly ', 8)]
        assert candidates(self.text) == [('$weekly ', 8)]
        assert self.text == '$we'
        return '/exit'

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: clock['now'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    assert len(requests) == 2
    assert 'private' not in capsys.readouterr().out


@pytest.mark.parametrize('refresh', ['/skills', '/reload-skills'])
def test_skill_completion_refreshes_after_install_and_uninstall_in_same_chat(monkeypatch, capsys, refresh):
    now = 0
    requests = []
    alias = 'old'

    def call_api(path):
        expected = '/runtime/skills?check_source_updates=true' if len(requests) == 2 and refresh == '/reload-skills' else '/runtime/skills'
        assert path == expected
        requests.append(now)
        return [
            {'alias': alias, 'version': 'installed-version',
             'description': '说明 <入口>\n和用途', 'argument-hint': '<文件>\n[格式]\x1b'},
            {'alias': 'model-only', 'scope': 'local-source', 'directory': '/skills/model-only-folder',
             'alternate_alias': 'model-only-folder', 'qualified_alias': 'frontend:model-only-folder',
             'user_invocable': False},
        ]

    def read(self, _label, _draft, candidates):
        nonlocal now, alias
        if now == 0:
            assert candidates('$') == [('$old ', 5, '说明 <入口> 和用途 · <文件> [格式]')]
            assert candidates('/ol') == []
            slash_options = {option[0].strip() for option in candidates('/')}
            assert '/skills' in slash_options and '/old' not in slash_options
            alias = 'new'
            now = 4
            assert candidates('$') == [('$old ', 5, '说明 <入口> 和用途 · <文件> [格式]')]
            now = 5
            assert candidates('$') == [('$new ', 5, '说明 <入口> 和用途 · <文件> [格式]')]
            alias = 'latest'
            return refresh
        assert candidates('$') == [('$latest ', 8, '说明 <入口> 和用途 · <文件> [格式]')]
        return '/exit'

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: now)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    assert requests == [0, 5, 5]
    output = capsys.readouterr().out
    assert '$latest <文件> [格式]  installed-version  说明 &lt;入口&gt; 和用途' in output
    assert 'model-only' not in output


def test_skill_completion_refreshes_immediately_after_first_import_conflict(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError

    alias = 'before'
    command = '$before  核对入口  '

    def call_api(path, *, method='GET', body=None):
        nonlocal alias
        if path == '/runtime/skills':
            return [{'alias': alias, 'scope': 'local-source', 'directory': '/skills/reader', 'entry_sha256': 'a' * 64}]
        assert path == '/skill-library/local' and method == 'POST'
        assert body['expected_entry_sha256'] == 'a' * 64
        alias = 'after'
        raise HTTPError(path, 409, 'conflict', {}, BytesIO(b'{"detail":"changed"}'))

    def read(_self, _label, draft, candidates):
        if not draft:
            assert candidates('$') == [('$before ', 8, '外部技能 · 待导入')]
            return command
        assert draft == command
        assert candidates('$') == [('$after ', 7, '外部技能 · 待导入')]
        return '/exit'

    monkeypatch.setattr('builtins.input', lambda _: 'y')
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: 10)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)


def test_skill_completion_refreshes_after_a_followup_in_the_same_task(monkeypatch):
    completed_followup = False
    reads = 0
    lookups = []

    def call_api(path, *, method='GET', body=None):
        nonlocal completed_followup
        if path.startswith('/runtime/skills?'):
            lookups.append(path)
            if completed_followup:
                return [{'alias': 'nested-reader', 'scope': 'project-source', 'directory': '/project/nested/reader'}]
            return []
        if path == '/runtime/tasks/7/followup':
            assert method == 'POST' and body == {'prompt': '核对子目录材料'}
            completed_followup = True
            return {}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '核对完成'}

    def read(_self, _label, _draft, candidates):
        nonlocal reads
        reads += 1
        if reads == 1:
            assert candidates('$nested') == []
            return '核对子目录材料'
        assert candidates('$nested') == [('$nested-reader ', 15, '项目技能 · 待导入')]
        return '/exit'

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: 10)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api, 7, project_key='/project')
    assert lookups == ['/runtime/skills?project_key=%2Fproject&task_id=7'] * 2


@pytest.mark.parametrize('command', ['/skills', '/reload-skills'])
def test_skill_list_uses_the_same_resolved_names_as_completion(monkeypatch, capsys, command):
    skills = [
        {'alias': 'reader', 'version': 'frozen-reader', 'scope': 'installed'},
        {'alias': 'reader', 'scope': 'local-source', 'directory': '/skills/reader-folder',
         'alternate_alias': 'reader-folder'},
        {'alias': 'reader', 'scope': 'local-source', 'directory': '/skills/shadowed-reader'},
        {'alias': 'staging-reader', 'scope': 'project-source', 'directory': '/skills/staging-reader',
         'install_alias': 'staging-reader'},
    ]
    commands = iter([command, '/exit'])

    def read(_self, _label, _draft, candidates):
        assert candidates('$reader') == [('$reader ', 8), ('$reader-folder ', 15, '外部技能 · 待导入')]
        return next(commands)

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(lambda path: skills if path in {'/runtime/skills', '/runtime/skills?check_source_updates=true'}
                 else pytest.fail(path))
    output = capsys.readouterr().out
    assert '$reader  frozen-reader' in output
    assert 'reader-folder  待导入（install-skill /skills/reader-folder --alias reader-folder）' in output
    assert 'staging-reader  待导入（install-skill /skills/staging-reader --alias staging-reader）' in output
    assert '\nreader  待导入' not in output
    assert '/skills/shadowed-reader' not in output


@pytest.mark.parametrize('has_project_name', [False, True])
def test_skill_menu_prefers_project_name_when_the_same_version_has_a_storage_alias(
        monkeypatch, capsys, has_project_name):
    alias = 'project-storage-alias'
    choice = {'alias': alias, 'version': 'frozen-reader', 'scope': 'installed', 'storage_alias': alias}
    choices = [choice]
    if has_project_name:
        choices.append(choice | {'alias': 'frontend:reader'})
    commands = iter(['/skills', '/exit'])

    def read(_self, _label, _draft, candidates):
        expected = [] if has_project_name else [(f'${alias} ', len(alias) + 2)]
        assert candidates('$project-storage') == expected
        return next(commands)

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(lambda path: choices if path == '/runtime/skills' else pytest.fail(path))

    output = capsys.readouterr().out
    assert (f'${alias}  frozen-reader' in output) is not has_project_name
    assert ('$frontend:reader  frozen-reader' in output) is has_project_name


@pytest.mark.parametrize('with_state_source', [False, True])
def test_personal_skill_has_priority_over_project_source(monkeypatch, capsys, with_state_source):
    skills = [
        {'alias': 'reader', 'scope': 'project-source', 'directory': '/repo/.claude/skills/reader'},
        {'alias': 'reader', 'scope': 'local-source', 'directory': '/user/.personal-ai/skills/reader',
         'personal_source': True, 'category': 'personal'},
    ]
    if with_state_source:
        skills.append({'alias': 'reader', 'scope': 'local-source', 'directory': '/state/skill-sources/reader'})
    commands = iter(['/skills', '/exit'])

    def read(_self, _label, _draft, candidates):
        assert candidates('$reader') == ([] if with_state_source else [('$reader ', 8, '个人技能 · 待导入')])
        return next(commands)

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(lambda path: skills if path == '/runtime/skills' else pytest.fail(path))
    output = capsys.readouterr().out
    assert ('/user/.personal-ai/skills/reader' in output) is not with_state_source
    assert '/repo/.claude/skills/reader' not in output


def test_same_declared_name_for_two_personal_storage_aliases_requires_directory_name(monkeypatch, capsys):
    skills = [{'alias': f'personal-{name}', 'storage_alias': f'personal-{name}', 'scope': 'installed',
               'version': f'frozen-{name}', 'invocation_alias': 'reader', 'alternate_alias': name,
               'personal_source': True} for name in ('north-reader', 'south-reader')]
    skills.append({'alias': 'reader', 'scope': 'installed', 'version': 'frozen-project', 'project_source': True})
    commands = iter(['/skills', '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(commands))

    runtime_chat(lambda path: skills if path == '/runtime/skills' else pytest.fail(path))

    output = capsys.readouterr().out
    assert '$reader  ' not in output
    assert '$north-reader  frozen-north-reader' in output
    assert '$south-reader  frozen-south-reader' in output


@pytest.mark.parametrize('installed', [False, True])
@pytest.mark.parametrize('project_installed', [False, True])
def test_personal_directory_alias_takes_priority_over_project_declared_name(
        monkeypatch, capsys, installed, project_installed):
    personal = {'alias': 'personal-reader', 'alternate_alias': 'reader', 'personal_source': True}
    if installed:
        personal.update(scope='installed', version='frozen-personal')
    else:
        personal.update(scope='local-source', directory='/user/.personal-ai/skills/reader')
    project = {'alias': 'reader', 'alternate_alias': 'project-reader', 'scope': 'project-source',
               'directory': '/repo/.claude/skills/project-reader'}
    if project_installed:
        project.update(scope='installed', version='frozen-project', project_source=True)
    commands = iter(['/skills', '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(commands))

    runtime_chat(lambda path: [personal, project] if path == '/runtime/skills' else pytest.fail(path))

    output = capsys.readouterr().out
    assert ('project-reader  frozen-project' if project_installed else 'project-reader  待导入') in output
    assert ('reader  frozen-personal' if installed else 'personal-reader  待导入') in output
    assert '\n$reader  frozen-project' not in output


@pytest.mark.parametrize('error', [TimeoutError(), IncompleteRead(b''), JSONDecodeError('无效响应', '', 0)])
def test_reload_skills_allows_retry_in_same_chat_after_failed_lookup(monkeypatch, capsys, error):
    responses = iter([error, [{'alias': 'reader', 'version': 'frozen-reader'}]])
    commands = iter(['/reload-skills', '/reload-skills', '/exit'])

    def call_api(path):
        assert path == '/runtime/skills?check_source_updates=true'
        response = next(responses)
        if response is error:
            raise error
        return response

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(commands))
    runtime_chat(call_api)
    output = capsys.readouterr().out
    assert 'Skill 列表刷新失败，请稍后重试 /reload-skills。' in output
    assert '$reader  frozen-reader' in output


@pytest.mark.parametrize('failure', ['connection', 'timeout', 'reset', 'http'])
@pytest.mark.parametrize('queued', [False, True])
@pytest.mark.parametrize('failure_count', [1, 2])
def test_stream_poll_recovers_without_replaying_output_or_losing_composer(monkeypatch, capsys, failure, queued, failure_count):
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    clock = {'now': 0}
    keys = iter([(0, ('text', '继续解释')), (0.25, 'enter'),
                 (1, None if queued else ('text', '补充'))]
                + [(0.25 + 5 * retry, None) for retry in range(1, failure_count + 1)])
    polls, writes, drafts, renders = [], [], [], []
    base = {'id': 7, 'mode': 'interactive'}

    def key(_self, _timeout):
        clock['now'], value = next(keys)
        return value

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return '/exit'

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            assert len(polls) == failure_count + 2, '状态尚未恢复时不得重新提交消息'
            writes.append((path, body))
            return {}
        if path == '/runtime/tasks/7':
            return base | ({'status': 'completed', 'result': '追问已完成'} if writes else {'status': 'running'})
        polls.append(path)
        if len(polls) == 1:
            assert path == '/runtime/tasks/7?progress_after=0'
            return base | {'status': 'running', 'progress': [{'sequence': 1, 'type': 'text', 'text': '片段甲'}]}
        assert path == '/runtime/tasks/7?progress_after=1'
        if len(polls) <= failure_count + 1:
            if failure == 'connection':
                raise URLError('private connection diagnostic')
            if failure == 'timeout':
                raise TimeoutError('private timeout diagnostic')
            if failure == 'reset':
                raise ConnectionResetError('private reset diagnostic')
            raise HTTPError(path, 503, 'private response diagnostic', {}, BytesIO(b'private response'))
        return base | {'status': 'completed', 'result': '片段甲片段乙',
                       'progress': [{'sequence': 2, 'type': 'text', 'text': '片段乙'}]}

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: clock['now'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', key)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.render', lambda self, _: renders.append(self.text))
    runtime_chat(call_api, 7)
    assert len(polls) == failure_count + 2
    if queued:
        assert writes == [('/runtime/tasks/7/followup', {'prompt': '继续解释'})]
        assert drafts == ['']
    else:
        assert writes == []
        assert drafts == ['继续解释补充']
        assert '继续解释补充' in renders
    output = capsys.readouterr().out
    assert output.count('片段甲') == output.count('片段乙') == 1
    assert output.count('状态连接暂时中断') == output.count('状态连接已恢复') == 1
    assert 'private' not in output


@pytest.mark.parametrize('restore_key', ['up', 'edit_queued'])
def test_stream_restores_queued_message_as_unsent_draft(monkeypatch, restore_key):
    keys = iter([('text', '继续解释'), 'enter', restore_key, None])
    now = iter(range(4))
    renders = []
    finished = False

    def call_api(path, *, method='GET', body=None):
        assert method == 'GET', '撤回的消息不得自动发送'
        task = {'id': 7, 'mode': 'interactive', 'status': 'running'}
        if finished:
            return task | {'status': 'completed', 'result': '当前轮结束'}
        return task

    def key(_self, _timeout):
        nonlocal finished
        value = next(keys)
        finished = value is None
        return value

    def read(_self, _label, draft, _candidates):
        assert draft == '继续解释'
        return '/exit'

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: next(now, 3))
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', key)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.render', lambda self, label: renders.append((label, self.text)))
    runtime_chat(call_api, 7)
    assert renders == [('待发送 > ', '继续解释'), ('排队中 > ', '继续解释'), ('待发送 > ', '继续解释')]


@pytest.mark.parametrize('action', ['detach', 'interrupt'])
@pytest.mark.parametrize('failure', ['connection', 'timeout', 'reset', 'http'])
@pytest.mark.parametrize('server_received', [False, True])
def test_stream_control_uncertain_response_keeps_draft_without_replaying_request(
        monkeypatch, capsys, action, failure, server_received):
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    keys = iter([('text', '排队内容'), 'enter', 'detach' if action == 'detach' else 'escape']
                + ([('text', '补充')] if action == 'interrupt' else []))
    drafts, writes = [], []
    inputs = iter(['/tasks 7', '/exit'] if action == 'detach' else ['/exit'])
    base = {'id': 7, 'mode': 'interactive'}

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            assert path == f'/runtime/tasks/7/{action}', '不能重发排队消息或其他控制操作'
            writes.append(path)
            if failure == 'connection':
                raise URLError('private connection diagnostic')
            if failure == 'timeout':
                raise TimeoutError('private timeout diagnostic')
            if failure == 'reset':
                raise ConnectionResetError('private reset diagnostic')
            raise HTTPError(path, 503, 'private response diagnostic', {}, BytesIO(b'private response'))
        assert path == '/runtime/tasks/7' or path.startswith('/runtime/tasks/7?progress_after=')
        if not writes:
            return base | {'status': 'running'}
        if action == 'interrupt' and server_received:
            return base | {'status': 'interrupted'}
        return base | {'status': 'completed', 'result': '服务端完成当前轮'}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', lambda *_: next(keys))
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.render', lambda *_: None)
    runtime_chat(call_api, 7)
    assert writes == [f'/runtime/tasks/7/{action}']
    assert drafts == (['', '排队内容'] if action == 'detach' else ['排队内容补充'])
    assert next(inputs, None) is None
    output = capsys.readouterr().out
    assert ('后台标记未确认' if action == 'detach' else '停止请求结果未确认') in output
    assert 'private' not in output


@pytest.mark.parametrize('server_received', [False, True])
def test_interrupt_and_confirmation_poll_failures_preserve_latest_edits(monkeypatch, capsys, server_received):
    clock = {'now': 0}
    keys = iter([(0, ('text', '排队内容')), (0.25, 'enter'), (0.5, 'escape'),
                 (0.75, ('text', '补充')), (1, ('text', '继续')), (5.75, None)])
    drafts, writes, polls = [], [], []
    base = {'id': 7, 'mode': 'interactive'}

    def key(*_):
        clock['now'], value = next(keys)
        return value

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return '/exit'

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            assert path == '/runtime/tasks/7/interrupt'
            writes.append(path)
            raise TimeoutError('private stop diagnostic')
        if path == '/runtime/tasks/7':
            return base | {'status': 'running'}
        assert path.startswith('/runtime/tasks/7?progress_after=')
        polls.append(path)
        if len(polls) <= 2:
            return base | {'status': 'running'}
        if len(polls) == 3:
            raise TimeoutError('private status diagnostic')
        assert clock['now'] == 5.75
        return base | ({'status': 'interrupted'} if server_received else
                       {'status': 'completed', 'result': '原任务完成'})

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: clock['now'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', key)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.render', lambda *_: None)
    runtime_chat(call_api, 7)
    assert writes == ['/runtime/tasks/7/interrupt']
    assert len(polls) == 4 and drafts == ['排队内容补充继续']
    output = capsys.readouterr().out
    assert '停止请求结果未确认' in output and '状态连接已恢复' in output
    assert 'private' not in output


@pytest.mark.parametrize('menu', [False, True])
@pytest.mark.parametrize('stage', ['new_query', 'task_query', 'switch_before', 'switch_after'])
@pytest.mark.parametrize('failure', ['connection', 'timeout', 'reset', 'http429', 'http503'])
def test_model_command_preserves_input_and_queries_selection_after_transport_failure(
        monkeypatch, capsys, stage, failure, menu):
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    prompt = '/model' if menu else '/model second'
    inputs = iter([prompt, '/model', '/exit'])
    selections = iter(['2', ''] if menu and stage.startswith('switch') else [''])
    drafts, mutations = [], []
    models = [{'alias': 'first', 'endpoint': 'relay', 'model': 'm1'},
              {'alias': 'second', 'endpoint': 'relay', 'model': 'm2'}]
    current = 'first'
    failed = False
    queries = 0
    task = {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '已完成',
            'model_selection': models[0].copy()}

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def raise_transport_error(path):
        if failure.startswith('http'):
            raise HTTPError(path, int(failure[4:]), 'private diagnostic', {}, BytesIO(b'private response body'))
        if failure == 'connection':
            raise URLError('private diagnostic')
        if failure == 'timeout':
            raise TimeoutError('private diagnostic')
        raise ConnectionResetError('private diagnostic')

    def call_api(path, *, method='GET', body=None):
        nonlocal current, failed, queries
        if path == '/runtime/tasks/7':
            return task
        if method == 'PUT':
            mutations.append((path, body))
            assert not failed
            failed = True
            if stage == 'switch_after':
                current = 'second'
            raise_transport_error(path)
        assert path in ('/runtime/models', '/runtime/tasks/7/models')
        queries += 1
        if stage.endswith('query') and not failed:
            failed = True
            raise_transport_error(path)
        return {'models': models, 'current': next(item for item in models if item['alias'] == current)}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    monkeypatch.setattr('builtins.input', lambda _: next(selections))
    runtime_chat(call_api, None if stage == 'new_query' else 7)
    expected_draft = '/model second' if stage.startswith('switch') else prompt
    assert drafts == ['', expected_draft, '']
    assert queries == 2
    assert mutations == ([('/runtime/tasks/7/model', {'alias': 'second'})] if stage.startswith('switch') else [])
    assert current == ('second' if stage == 'switch_after' else 'first')
    assert task['model_selection']['alias'] == 'first'
    output = capsys.readouterr().out
    assert '输入已保留' in output and '/model 核对' in output
    assert ('m2  ·  relay（当前）' if current == 'second' else 'm1  ·  relay（当前）') in output
    assert '你已切换到' not in output and 'private' not in output


def test_chat_can_retry_failed_provider_task_after_explicit_confirmation(monkeypatch, capsys):
    inputs = iter(['/retry', 'y', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path, *, method='GET', body=None):
        calls.append((path, method))
        if method == 'POST':
            assert path == '/runtime/tasks/7/retry?expected_attempt_id=9'
            return {}
        if path == '/runtime/tasks/7':
            return {'id': 7, 'mode': 'interactive', 'status': 'failed',
                    'attempts': [{'id': 9, 'reason': 'provider_connection'}]}
        raise AssertionError(path)

    runtime_chat(call_api, 7)
    assert ('/runtime/tasks/7/retry?expected_attempt_id=9', 'POST') in calls
    assert '当前任务无法用 /retry' not in capsys.readouterr().out


@pytest.mark.parametrize('confirmed', [True, False])
def test_natural_continue_explains_and_confirms_restart(monkeypatch, capsys, confirmed):
    inputs = iter(['继续', 'y' if confirmed else 'n', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    posts = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append(path)
        return {'id': 7, 'mode': 'interactive', 'status': 'failed',
                'attempts': [{'id': 9, 'reason': 'local_failure'}]}

    runtime_chat(call_api, 7)
    assert posts == (['/runtime/tasks/7/retry?expected_attempt_id=9'] if confirmed else [])
    assert '用原始任务要求重新执行' in capsys.readouterr().out


@pytest.mark.parametrize(('status', 'reason'), [('failed', 'provider_connection'),
                                                 ('blocked', 'tool_budget_exhausted'),
                                                 ('blocked', 'tool_proposal_limit')])
@pytest.mark.parametrize('prompt', ['继续，GitHub 连不上就用已有资料', '接着做'])
def test_natural_continue_uses_existing_material(monkeypatch, prompt, status, reason):
    inputs = iter([prompt, '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(inputs))
    posts = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append((path, body))
        return {'id': 7, 'mode': 'interactive', 'status': status,
                'attempts': [{'id': 9, 'reason': reason}]}

    runtime_chat(call_api, 7)
    assert posts == [('/runtime/tasks/7/followup', {'prompt': prompt, 'existing_material_only': True})]


@pytest.mark.parametrize('failure', ['timeout', 'reset', 'http_503', 'truncated', 'invalid_json'])
@pytest.mark.parametrize('applied', [False, True])
@pytest.mark.parametrize('status_read_fails', [False, True])
def test_retry_response_loss_keeps_chat_open_and_allows_status_check(
        monkeypatch, capsys, failure, applied, status_read_fails):
    from http.client import IncompleteRead
    from json import JSONDecodeError
    from urllib.error import HTTPError

    def raise_payload_error():
        if failure == 'truncated':
            raise IncompleteRead(b'{', 1)
        if failure == 'invalid_json':
            raise JSONDecodeError('private diagnostic', '<html>', 0)

    inputs = iter(['/retry', 'y', '/status', *(['/status'] if status_read_fails else []), '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    status = 'failed'
    posts = []
    status_reads = 0

    def call_api(path, *, method='GET', body=None):
        nonlocal status, status_reads
        if method == 'POST':
            assert path == '/runtime/tasks/7/retry?expected_attempt_id=9'
            posts.append(path)
            if applied:
                status = 'completed'
            if failure == 'http_503':
                raise HTTPError(path, 503, 'private diagnostic', None, None)
            raise_payload_error()
            error_type = TimeoutError if failure == 'timeout' else ConnectionResetError
            raise error_type('private diagnostic')
        assert path in ('/runtime/tasks/7', '/runtime/tasks/7?refresh_balance=true')
        if posts:
            assert path.endswith('?refresh_balance=true')
            status_reads += 1
            if status_read_fails and status_reads == 1:
                if failure == 'http_503':
                    raise HTTPError(path, 429, 'private diagnostic', None, None)
                raise_payload_error()
                raise TimeoutError('private diagnostic')
        return {'id': 7, 'mode': 'interactive', 'status': status,
                'attempts': [{'id': 9, 'reason': 'provider_connection'}]}

    runtime_chat(call_api, 7)
    assert len(posts) == 1
    assert status_reads == (2 if status_read_fails else 1)
    output = capsys.readouterr().out
    assert '重试结果未确认' in output and '/status 核对' in output
    assert f'状态：{status}' in output
    assert ('暂时无法查询任务状态' in output) is status_read_fails
    assert 'private diagnostic' not in output


def test_memory_command_queries_current_task_and_formats_provenance(monkeypatch, capsys):
    inputs = iter(['/memory 周报 摘要 --kind feedback', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    seen = []

    def call_api(path, *, method='GET', body=None):
        seen.append(path)
        if path.startswith('/memories?'):
            return {'scope': 'global', 'status': {'total': 2, 'by_status': {'candidate': 1, 'confirmed': 1, 'disabled': 0, 'deleted': 0}},
                    'task_memory_ids': [4], 'items': [{
                        'id': 4, 'key': 'format', 'value': '摘要用列表', 'category': 'feedback', 'status': 'confirmed',
                        'source': 'ticket', 'source_ticket': 9, 'source_batch': None, 'expires_at': None,
                        'replaced_id': None, 'match_terms': ['摘要'],
                    }]}
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成', 'session_id': None}

    runtime_chat(call_api, 7)
    output = capsys.readouterr().out
    assert seen[0].startswith('/runtime/tasks/7')
    from urllib.parse import parse_qs, urlsplit
    assert parse_qs(urlsplit(seen[1]).query) == {'q': ['周报 摘要'], 'kind': ['feedback'], 'task_id': ['7']}
    assert '工单 #9' in output and '当前任务冻结的记忆编号：#4' in output


def test_memory_command_invalid_options_keeps_chat_open(monkeypatch, capsys):
    inputs = iter(['/memory --unknown', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    runtime_chat(lambda path, **kwargs: {'id': 7, 'mode': 'interactive', 'status': 'completed'})
    assert '/memory' in capsys.readouterr().out


@pytest.mark.parametrize('failure', [TimeoutError(), ConnectionResetError()])
def test_memory_query_connection_failure_does_not_exit_chat(monkeypatch, capsys, failure):
    inputs = iter(['/memory', '/status', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))

    def call_api(path, **kwargs):
        if path == '/runtime/model-balance':
            return {'status': 'unavailable', 'reason': 'missing_key'}
        assert path.startswith('/memories?')
        raise failure

    runtime_chat(call_api)
    output = capsys.readouterr().out
    assert '记忆查询连接中断或超时' in output and '尚未提交任务' in output


@pytest.mark.parametrize('command', ['/tasks', '/tasks 7'])
@pytest.mark.parametrize('status', [None, 429, 503, 'truncated', 'invalid_json'])
def test_tasks_lookup_after_unknown_submission_keeps_draft(monkeypatch, capsys, command, status):
    from http.client import IncompleteRead
    from json import JSONDecodeError
    from urllib.error import HTTPError

    inputs = iter(['待确认的任务', command, '/tasks', '/exit'])
    drafts = []
    calls = []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    def call_api(path, *, method='GET', body=None):
        calls.append((method, path))
        if method == 'POST':
            assert body == {'prompt': '待确认的任务'}
            raise TimeoutError()
        if len(calls) == 2:
            if status is None:
                raise ConnectionResetError()
            if status == 'truncated':
                raise IncompleteRead(b'{', 1)
            if status == 'invalid_json':
                raise JSONDecodeError('invalid response', '<html>', 0)
            raise HTTPError(path, status, 'unavailable', {}, None)
        return [{'id': 7, 'status': 'completed', 'title': '已找到原任务'}]

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call_api)
    lookup_path = '/runtime/tasks/7' if command.endswith(' 7') else '/runtime/tasks'
    assert calls == [('POST', '/runtime/tasks'), ('GET', lookup_path), ('GET', '/runtime/tasks')]
    assert drafts == ['', '待确认的任务', '待确认的任务', '待确认的任务']
    output = capsys.readouterr().out
    assert '可再次输入 /tasks' in output and '已找到原任务' in output


def test_doctor_escapes_invisible_characters_in_skill_paths(monkeypatch, capsys):
    inputs = iter(['/doctor', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))

    def call_api(path):
        assert path == '/runtime/doctor?project_key=%2Fproject'
        return {'skill_directories_with_invalid_names': ['/project/skill\u200bname', '/project/skill\x1bname'],
                'next_action': '诊断建议'}

    runtime_chat(call_api, project_key='/project')
    output = capsys.readouterr().out
    assert r'/project/skill\u200bname' in output
    assert r'/project/skill\u001bname' in output
    assert '\u200b' not in output and '\x1b' not in output
    assert '诊断建议' in output


@pytest.mark.parametrize('failure', [None, IncompleteRead(b'{'), 503])
def test_chat_lists_checkpoint_metadata_without_mutating_task(monkeypatch, capsys, failure):
    from urllib.error import HTTPError

    commands = ['/checkpoints', '/exit'] if failure is None else ['/checkpoints', '/checkpoints', '/exit']
    inputs = iter(commands)
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    queries = []

    def call_api(path, **kwargs):
        assert not kwargs
        if path.endswith('/checkpoints'):
            queries.append(path)
            if len(queries) == 1 and failure is not None:
                if isinstance(failure, int):
                    raise HTTPError(path, failure, 'fixture', {}, None)
                raise failure
            return [{'id': 3, 'manual': True, 'chars': 200, 'message_count': 4,
                     'through_message_id': 12, 'created_at': '2026-11-27T00:00:00+00:00'}]
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    runtime_chat(call_api, 7)

    output = capsys.readouterr().out
    assert queries == ['/runtime/tasks/7/checkpoints'] * commands.count('/checkpoints')
    assert ('暂时无法查询压缩检查点' in output) == (failure is not None)
    assert '#3 手动' in output and '200字符' in output and '到消息#12' in output


@pytest.mark.parametrize('failure', [401, 429, 503, IncompleteRead(b'')])
def test_trace_lookup_retries_only_temporary_errors(monkeypatch, capsys, failure):
    from urllib.error import HTTPError

    commands = iter(['/trace', '/trace', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    queries = []

    def call_api(path, **kwargs):
        assert not kwargs
        if path == '/runtime/tasks/7/trace':
            queries.append(path)
            if len(queries) == 1:
                if isinstance(failure, int):
                    raise HTTPError(path, failure, 'fixture', {}, None)
                raise failure
            return {'tool_calls': [{'id': 5, 'tool': 'read', 'status': 'completed', 'reason': None}]}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    if failure == 401:
        with pytest.raises(HTTPError, match='HTTP Error 401'):
            runtime_chat(call_api, 7)
        assert queries == ['/runtime/tasks/7/trace']
        return

    runtime_chat(call_api, 7)

    output = capsys.readouterr().out
    assert queries == ['/runtime/tasks/7/trace'] * 2
    assert '暂时无法查询工具调用，请再次输入 /trace。' in output
    assert '#5 read completed' in output


@pytest.mark.parametrize('initial_alias', [None, 'relay'])
@pytest.mark.parametrize('term', ['dumb', 'xterm-256color'])
def test_status_uses_empty_session_model_override(monkeypatch, capsys, initial_alias, term):
    monkeypatch.setenv('TERM', term)
    inputs = iter(['/status', '/model kimi', '/status', '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.available', True)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', lambda *_: next(inputs))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.active', lambda _: nullcontext())
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.key', lambda *_: 'escape')
    calls = []

    def call_api(path):
        if path.split('?', 1)[0] == '/runtime/skills/diagnostics':
            return {'skill_directories_with_invalid_names': []}
        calls.append(path)
        if path == '/runtime/models':
            return {'current': {'alias': 'relay'}, 'models': [{'alias': 'relay'}, {'alias': 'kimi'}]}
        return {'status': 'available', 'value': '0', 'currency': 'CNY',
                'checked_at': '2026-11-30T00:00:00+00:00', 'api_key': {'status': 'unlimited'}}

    runtime_chat(call_api, model_alias=initial_alias)
    initial_path = '/runtime/model-balance'
    if initial_alias:
        initial_path += '?alias=relay'
    # The styled footer loads model metadata before the first command.
    startup_calls = ['/runtime/models'] if term == 'xterm-256color' else []
    assert calls == [*startup_calls, initial_path, '/runtime/models', '/runtime/model-balance?alias=kimi']
    output = capsys.readouterr().out
    if term == 'dumb':
        assert '账户余额：0 CNY' in output
        assert 'API Key 额度：不限额' in output
        assert '余额查询时间：2026-11-30T00:00:00+00:00' in output
    else:
        assert '账户余额: 0 CNY' in ' '.join(output.split())
        assert 'API Key 额度: 不限额' in ' '.join(output.split())
        assert '余额查询时间: 2026-11-30T00:00:00+00:00' in ' '.join(output.split())


def test_status_uses_resumed_task_instead_of_startup_model(monkeypatch, capsys):
    inputs = iter(['/status', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path):
        calls.append(path)
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成',
                'usage': {'account_balance': {'status': 'available', 'value': '4', 'currency': 'CNY'}}}

    runtime_chat(call_api, 7, model_alias='relay')
    assert calls == ['/runtime/tasks/7', '/runtime/tasks/7?refresh_balance=true']
    assert '账户余额：4 CNY' in capsys.readouterr().out


@pytest.mark.parametrize('state', ['authorized', 'expired', 'revoked', 'declared'])
@pytest.mark.parametrize('confirmed', [False, True])
def test_chat_renewal_previews_original_scope_and_never_restarts(monkeypatch, capsys, state, confirmed):
    permission = {'state': state, 'expires_at': '2026-01-01T00:00:00+00:00',
                  'capabilities': ['document.read', 'artifact.write'],
                  'read_files': ['/allowed/input.md'], 'read_roots': [], 'write_roots': ['/allowed/reports']}
    available = state in {'authorized', 'expired'}
    inputs = iter(['/authorize renew', *(['y' if confirmed else ''] if available else []), '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    writes = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            return {}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '旧回复', 'permission': permission}

    runtime_chat(call_api, 7)
    output = capsys.readouterr().out
    if available:
        assert '能力和范围不变' in output and '/allowed/input.md' in output and '/allowed/reports' in output
    if available and confirmed:
        (path, body), = writes
        assert path == '/runtime/tasks/7/authorize'
        assert body == {'renew': True, 'capabilities': permission['capabilities'],
                        'read_files': permission['read_files'], 'write_roots': permission['write_roots'],
                        'expires_at': body['expires_at']}
        assert '任务尚未重新执行' in output
    else:
        assert writes == []


@pytest.mark.parametrize('failure', ['timeout', 'http503'])
def test_chat_renewal_unknown_result_does_not_retry_or_exit(monkeypatch, capsys, failure):
    from urllib.error import HTTPError

    permission = {'state': 'expired', 'expires_at': '2026-01-01T00:00:00+00:00',
                  'capabilities': ['document.read'], 'read_files': ['/allowed/input.md'], 'write_roots': None}
    inputs = iter(['/authorize renew', 'y', '/permissions', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    writes = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            if failure == 'timeout':
                raise TimeoutError()
            raise HTTPError(path, 503, 'unavailable', {}, None)
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '旧回复', 'permission': permission}

    runtime_chat(call_api, 7)
    assert len(writes) == 1
    assert '授权结果未确认，请先用 /permissions' in capsys.readouterr().out
    assert next(inputs, None) is None


@pytest.mark.parametrize('choice', ['y', '', 'already_revoked'])
def test_chat_revocation_requires_confirmation_and_never_resumes(monkeypatch, capsys, choice):
    permission = {'state': 'revoked' if choice == 'already_revoked' else 'authorized',
                  'capabilities': ['document.read'], 'read_files': ['/allowed/input.md'], 'write_roots': None}
    inputs = iter(['/authorize revoke', *([] if choice == 'already_revoked' else [choice]), '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    posts = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            posts.append((path, body))
            return {}
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '旧回复', 'permission': permission}

    runtime_chat(call_api, 7)
    assert posts == ([('/runtime/tasks/7/revoke', None)] if choice == 'y' else [])
    output = capsys.readouterr().out
    if choice == 'already_revoked':
        assert '当前任务授权已撤销' in output
    else:
        assert '/allowed/input.md' in output


def test_chat_explicitly_selects_runtime_reply_for_skill_diagnosis(monkeypatch):
    inputs = iter(['/learn 摘要分点', '项目甲', '', '9', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            calls.append(body)
            return {'id': 12, 'status': 'waiting'}
        return {'id': 7, 'status': 'completed', 'mode': 'interactive', 'skill_scope': 'weekly',
                'result': '回复', 'artifacts': [{'id': 8, 'kind': 'runtime_edit_snapshot'},
                                              {'id': 9, 'kind': 'runtime_response'}]}

    runtime_chat(call_api, 7)
    assert calls == [{'feedback': '摘要分点', 'task_id': 7, 'artifact_id': 9}]


@pytest.mark.parametrize('prefix', ['$', '/'])
@pytest.mark.parametrize('qualified', [False, True])
@pytest.mark.parametrize('arguments', ['解释入口', '"项目 A"  汇总  ', ''])
def test_first_skill_call_imports_source_and_submits_frozen_version(monkeypatch, capsys, qualified, prefix, arguments):
    alias = 'packages/front:reader' if qualified else 'reader'
    source = {'alias': 'reader', 'scope': 'local-source', 'directory': '/state/skill-sources/reader'}
    if qualified:
        source.update(scope='project-source', directory='/repo/packages/front/.claude/skills/reader',
                      invocation_alias=alias, install_alias='project-separate-reader')
    command = f'{prefix}{alias}'
    prompts = iter([f'{command} {arguments}' if arguments else f'{command}  ', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _prompt: 'y')
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *args: next(prompts))
    calls = []

    def call_api(path, *, method='GET', body=None):
        calls.append((path, method, body))
        if path == '/runtime/skills':
            return [source, {'alias': 'reader', 'scope': 'installed', 'version': 'installed-root'}] if qualified else [source]
        if path == '/skill-library/local':
            assert method == 'POST'
            return {'alias': 'reader', 'version': 'installed-reader'}
        if path == '/runtime/tasks':
            expected = {'prompt': arguments or command, 'skill_scope': 'installed', 'skill_version': 'installed-reader'}
            if not arguments:
                expected['skill_no_arguments'] = True
            assert body == expected
            return {'task_id': 3}
        if path == '/runtime/tasks/3':
            return {'id': 3, 'status': 'completed', 'result': '完成'}
        raise AssertionError((path, method, body))

    runtime_chat(call_api)
    assert ('/skill-library/local', 'POST', {
        'directory': source['directory'], 'alias': source.get('install_alias', 'reader'), 'for_invocation': True,
    }) in calls
    output = capsys.readouterr().out
    assert '首次调用将导入外部 Skill' in output


@pytest.mark.parametrize('typed,collision,selected,install_alias', [
    ('read-plan', None, 'installed-imported', 'read-plan'),
    ('folder-reader', None, 'installed-imported', 'read-plan'),
    ('folder-reader', 'folder-reader', 'installed-other', None),
    ('folder-reader', 'read-plan', 'installed-imported', 'folder-reader'),
])
def test_skill_name_resolves_to_primary_before_directory_fallback(monkeypatch, typed, collision, selected, install_alias):
    source = {'alias': 'read-plan', 'alternate_alias': 'folder-reader', 'scope': 'local-source',
              'directory': '/state/skill-sources/folder-reader'}
    prompts = iter([f'${typed} 解释入口', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _prompt: 'y')
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *args: next(prompts))
    imports = []

    def call_api(path, *, method='GET', body=None):
        if path == '/runtime/skills':
            return [source, {'alias': collision, 'scope': 'installed',
                             'version': 'installed-other'}] if collision else [source]
        if path == '/skill-library/local':
            imports.append(body)
            return {'version': 'installed-imported'}
        if path == '/runtime/tasks':
            assert body['skill_version'] == selected
            return {'task_id': 3}
        if path == '/runtime/tasks/3':
            return {'id': 3, 'status': 'completed', 'result': '完成'}
        raise AssertionError((path, method, body))

    runtime_chat(call_api)
    expected_install = {'directory': source['directory'], 'alias': install_alias, 'for_invocation': True}
    assert imports == ([expected_install] if install_alias else [])


def test_first_skill_call_declined_preserves_draft_without_installing(monkeypatch):
    drafts = []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return '$reader 解释入口  ' if len(drafts) == 1 else '/exit'

    monkeypatch.setattr('builtins.input', lambda _prompt: '')
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)

    def call_api(path):
        assert path == '/runtime/skills'
        return [{'alias': 'reader', 'scope': 'local-source', 'directory': '/state/skill-sources/reader'}]

    runtime_chat(call_api)
    assert drafts == ['', '$reader 解释入口  ']


def test_unknown_qualified_slash_skill_preserves_draft_and_never_submits(monkeypatch, capsys):
    drafts = []
    typo = '/packages/front:typo 解释入口'
    inputs = iter([typo, '/tmp/project/readme.md 核对路径', '/exit'])

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(inputs)

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    submissions = []

    def call_api(path, *, method='GET', body=None):
        if path == '/runtime/skills':
            return []
        if (path, method) == ('/runtime/tasks', 'POST'):
            submissions.append(body)
            return {'task_id': 1}
        if path == '/runtime/tasks/1':
            return {'id': 1, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}
        raise AssertionError(path)

    runtime_chat(call_api)
    assert drafts[:2] == ['', typo]
    assert submissions == [{'prompt': '/tmp/project/readme.md 核对路径'}]
    assert '输入 /skills 查看列表' in capsys.readouterr().out


@pytest.mark.parametrize('prefix', ['$', '/'])
def test_explicit_installed_alias_submits_frozen_version(monkeypatch, prefix):
    inputs = iter(['/help', f'{prefix}help 解释入口' if prefix == '$' else '/reader 解释入口', '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *args: next(inputs))
    submitted = []
    def call_api(path, *, method='GET', body=None):
        if path.startswith('/runtime/skills'):
            return [{'alias': alias, 'scope': 'installed', 'version': 'installed-frozen'} for alias in ('reader', 'help')]
        if path == '/runtime/tasks' and method == 'POST':
            submitted.append(body)
            return {'task_id': 1}
        if path == '/runtime/tasks/1':
            return {'id': 1, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}
        raise AssertionError(path)
    runtime_chat(call_api, project_key='项目甲')
    assert submitted == [{'prompt': '解释入口', 'skill_scope': 'installed',
                          'skill_version': 'installed-frozen', 'project_key': '项目甲'}]


@pytest.mark.parametrize('selected', ['9', ''])
def test_learn_installed_skill_freezes_explicit_feedback_only(monkeypatch, capsys, selected):
    inputs = iter(['/learn 按主题分点', '项目甲', selected, '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            calls.append((path, body))
            return {'id': 12, 'status': 'prepared'}
        return {'id': 7, 'status': 'completed', 'mode': 'interactive', 'skill_scope': 'installed',
                'result': '回复', 'artifacts': [{'id': 9, 'kind': 'runtime_response'}]}

    runtime_chat(call_api, 7)
    if selected:
        assert calls == [('/runtime/tasks/7/skill-revisions', {
            'feedback': '按主题分点', 'artifact_id': 9, 'project_key': '项目甲', 'editable_paths': ['SKILL.md']})]
        assert '尚不调用模型或发布' in capsys.readouterr().out
    else:
        assert calls == []
        assert '必须明确关联' in capsys.readouterr().out


def test_learn_asks_for_target_when_artifact_loaded_multiple_skills(monkeypatch):
    inputs = iter(['/learn 按主题分点', '项目甲', '9', 'installed-second', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            calls.append((path, body))
            return {'id': 12, 'status': 'prepared'}
        return {'id': 7, 'status': 'completed', 'mode': 'interactive', 'skill_scope': None,
                'result': '回复', 'artifacts': [{'id': 9, 'kind': 'runtime_response', 'loaded_skills': [
                    {'version': 'installed-first'}, {'version': 'installed-second'}]}]}

    runtime_chat(call_api, 7)
    assert calls == [('/runtime/tasks/7/skill-revisions', {
        'feedback': '按主题分点', 'artifact_id': 9, 'project_key': '项目甲',
        'editable_paths': ['SKILL.md'], 'skill_version': 'installed-second'})]


@pytest.mark.parametrize('replaced', [False, True])
@pytest.mark.parametrize('explicit_project', [False, True])
def test_resuming_unavailable_worktree_keeps_history_and_reports_missing_skill_scope(
        tmp_path, monkeypatch, capsys, replaced, explicit_project):
    from hashlib import sha256

    root = tmp_path / 'worktree'
    root.mkdir()
    original = root / 'backend'
    if replaced:
        replacement = root / 'replacement'
        replacement.mkdir()
        original.symlink_to(replacement, target_is_directory=True)
    project_key = str(original) if explicit_project else None
    prompts = iter(['/skills', '$reader 解释入口', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.worktree_roots', lambda _: [root])

    def call_api(path, **kwargs):
        if path == '/runtime/sessions/21':
            return {'task_id': 7, 'session_id': 21, 'messages': []}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '原回复',
                'project_digest': sha256(str(original).encode()).hexdigest(), 'session_id': 21,
                'worktree_location': {'root_digest': sha256(str(root).encode()).hexdigest(),
                                      'relative_directory': 'backend'}}

    runtime_chat(call_api, 7, project_key=project_key, directory_project=str(original))

    output = capsys.readouterr().out
    assert '原回复' in output
    assert '原工作树目录不可用' in output
    assert '从原项目目录运行 runtime-chat --resume 21' in output


@pytest.mark.parametrize('during_confirmation', [False, True])
def test_skill_rechecks_original_worktree_after_opening_history(tmp_path, monkeypatch, capsys, during_confirmation):
    from hashlib import sha256

    root = tmp_path / 'worktree'
    original = root / 'backend'
    original.mkdir(parents=True)
    moved = tmp_path / 'moved'
    prompts = iter(['/reader 核对入口', 'y', '/exit'] if during_confirmation
                   else ['/skills', '/reader 核对入口', '/exit'])
    lookups = []

    def read_input(_):
        prompt = next(prompts)
        if prompt in ('y', '/skills'):
            root.rename(moved)
        return prompt

    monkeypatch.setattr('builtins.input', read_input)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.worktree_roots', lambda _: [root] if root.exists() else [])

    def call_api(path, **kwargs):
        if path == '/runtime/sessions/21':
            return {'task_id': 7, 'session_id': 21, 'messages': []}
        if path == '/runtime/tasks/7':
            return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '原回复',
                    'project_digest': sha256(str(original).encode()).hexdigest(), 'session_id': 21,
                    'worktree_location': {'root_digest': sha256(str(root).encode()).hexdigest(),
                                          'relative_directory': 'backend'}}
        assert path.startswith('/runtime/skills?') and not kwargs
        lookups.append(path)
        return [{'alias': 'reader', 'scope': 'project-source', 'directory': str(original / 'reader')}]

    runtime_chat(call_api, 7, directory_project=str(original))

    output = capsys.readouterr().out
    assert '原回复' in output and '原工作树目录不可用' in output
    assert len(lookups) == int(during_confirmation)


@pytest.mark.parametrize('matches_worktree', [True, False])
def test_resumed_skill_uses_original_worktree_scope(monkeypatch, capsys, matches_worktree):
    from hashlib import sha256

    original = '/repo/original'
    startup = '/repo/other'
    prompts = iter(['/reload-skills', '$reader 解释入口', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    monkeypatch.setattr('personal_ai.interfaces.cli.chat._worktree_projects',
                        lambda _, **kwargs: [original] if matches_worktree else [])
    posts, lookups = [], []

    def call_api(path, *, method='GET', body=None):
        if path == '/runtime/tasks/7':
            return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '原回复',
                    'project_digest': sha256(original.encode()).hexdigest()}
        if path.startswith('/runtime/skills'):
            lookups.append(path)
            if path in {
                '/runtime/skills?project_key=%2Frepo%2Foriginal&task_id=7',
                '/runtime/skills?check_source_updates=true&project_key=%2Frepo%2Foriginal&task_id=7',
            }:
                return [{'alias': 'reader', 'scope': 'installed', 'version': 'installed-reader'}]
            assert path == '/runtime/skills?check_source_updates=true'
            return []
        if path == '/runtime/tasks' and method == 'POST':
            posts.append(body)
            return {'task_id': 8}
        if path == '/runtime/tasks/8':
            return {'id': 8, 'mode': 'interactive', 'status': 'completed', 'result': '续接回复'}
        raise AssertionError(path)

    runtime_chat(call_api, 7, directory_project=startup)
    if matches_worktree:
        assert lookups == [
            '/runtime/skills?check_source_updates=true&project_key=%2Frepo%2Foriginal&task_id=7',
            '/runtime/skills?project_key=%2Frepo%2Foriginal&task_id=7',
        ]
        assert posts == [{'prompt': '解释入口', 'skill_scope': 'installed', 'skill_version': 'installed-reader',
                          'previous_task_id': 7, 'project_key': original}]
    else:
        assert lookups == ['/runtime/skills?check_source_updates=true']
        assert posts == []
        assert '指定原会话的 --project-key' in capsys.readouterr().out


@pytest.mark.parametrize('components', [True, False])
@pytest.mark.parametrize('blocked', [True, False])
def test_context_displays_local_request_size(monkeypatch, capsys, components, blocked):
    prompts = iter(['/context', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    view = {'json_chars': 270, 'utf8_bytes': 300}
    if blocked:
        view['blocked_reason'] = 'context_compaction_blocked'
    if components:
        view['skill_listing'] = {'chars': 21, 'utf8_bytes': 38}
        view['components'] = dict(system_bytes=120, user_bytes=40, assistant_text_bytes=0,
                                  assistant_thinking_bytes=0, assistant_tool_calls_bytes=0,
                                  tool_result_bytes=120, other_bytes=0, framing_bytes=20)

    def call_api(path):
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'status': 'completed', 'mode': 'interactive', 'result': '',
                'model_selection': {'alias': 'fixture', 'endpoint': 'fixture', 'context_window': 8192,
                                    'max_output_tokens': 1024},
                'usage': {'context_chars_used': 190, 'context_chars_limit': 5000, 'pi_context_view': view}}

    runtime_chat(call_api, 7)
    output = capsys.readouterr().out
    assert 'Runtime 投影 190/5000 字符' in output
    assert '最近 Pi 请求视图 270 字符，300 字节' in output
    assert ('（该请求未派发）' in output) is blocked
    assert ('工具结果 120 字节' in output) is components
    assert ('Skill 目录 21 字符，38 字节' in output) is components


@pytest.mark.parametrize(('command', 'params', 'message'), [
    ('/compact', {'body': {}, 'timeout': 90}, '本次摘要未生效'),
    ('/compact 保留回滚标识', {'body': {'focus': '保留回滚标识'}, 'timeout': 90}, '本次摘要未生效'),
    ('/compact --local', {}, '无需压缩'),
])
def test_chat_compact_selects_summary_or_local_projection(monkeypatch, capsys, command, params, message):
    prompts = iter([command, '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    calls = []

    def call_api(path, **kwargs):
        if path == '/runtime/tasks/7/compact':
            calls.append(kwargs)
            return {'changed': False}
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    runtime_chat(call_api, 7)
    assert calls == [{'method': 'POST', **params}]
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(('reason', 'message'), [
    ('summary_byte_limit', '摘要超过字节上限。可缩小摘要重点后重试。'),
    ('length', '摘要达到模型输出上限。可缩小摘要重点后重试。'),
    ('empty_summary', '模型返回空摘要。'),
    ('summary_tool_calls', '模型提出了工具调用，摘要未生效。'),
    ('incomplete_summary', '模型未正常结束摘要，继续使用原上下文。'),
    ('unknown provider details', '本次摘要未生效。'),
])
def test_chat_compact_explains_an_unusable_summary(monkeypatch, capsys, reason, message):
    prompts = iter(['/compact', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))

    def call_api(path, **kwargs):
        if path == '/runtime/tasks/7/compact':
            return {'changed': False, 'summary_status': 'unusable', 'summary_reason': reason}
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    runtime_chat(call_api, 7)
    output = capsys.readouterr().out
    assert message in output
    assert 'unknown provider details' not in output


def test_terminal_escape_requests_compaction_interrupt(capsys):
    from contextlib import nullcontext
    from threading import Event

    from personal_ai.interfaces.cli.chat import _request_summary

    started = Event()
    stopped = Event()

    class Terminal:
        available = True

        def active(self):
            return nullcontext()

        def key(self, timeout):
            assert started.wait(2)
            return 'escape'

    def call_api(path, *, method, **kwargs):
        assert method == 'POST'
        if path == '/runtime/tasks/7/compact':
            assert kwargs['body'] == {}
            started.set()
            assert stopped.wait(2)
            return {'changed': False, 'summary_status': 'interrupted'}
        assert path == '/runtime/tasks/7/interrupt?compaction=true'
        stopped.set()
        return {'interrupt_requested': True}

    result = _request_summary(Terminal(), call_api, '/runtime/tasks/7', {})
    assert result['summary_status'] == 'interrupted'
    assert '按 Esc 中断' in capsys.readouterr().out


@pytest.mark.parametrize('owner_state', ['discovered', 'installed', 'ambiguous'])
def test_directory_alias_is_callable_after_installing_a_conflicting_declared_name(monkeypatch, capsys, owner_state):
    owner = {'alias': 'main-reader', 'scope': 'project-source', 'directory': '/repo/.claude/skills/reader',
             'alternate_alias': 'reader', 'directory_alias': 'reader'}
    choices = [{'alias': 'staging-reader', 'scope': 'installed', 'version': 'frozen-staging',
                'alternate_alias': 'reader', 'project_source': True}, owner]
    if owner_state == 'installed':
        owner.update(scope='installed', version='frozen-main', project_source=True)
    elif owner_state == 'ambiguous':
        choices.append(owner | {'alias': 'other-reader', 'directory': '/other/.claude/skills/reader'})
    commands = iter(['/reader 核对材料', '/exit'])
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(commands))
    monkeypatch.setattr('builtins.input', lambda _: 'n')
    versions = []

    def call_api(path, *, method='GET', body=None):
        if path == '/runtime/skills':
            return choices
        if path == '/runtime/tasks' and method == 'POST':
            versions.append(body['skill_version'])
            return {'task_id': 3}
        if path == '/runtime/tasks/3':
            return {'id': 3, 'status': 'completed', 'result': '完成'}
        pytest.fail(path)

    runtime_chat(call_api)

    output = capsys.readouterr().out
    assert ('首次调用将导入外部 Skill /repo/.claude/skills/reader。' in output) == (owner_state == 'discovered')
    assert ('请输入可用的 Skill' in output) == (owner_state == 'ambiguous')
    assert versions == (['frozen-main'] if owner_state == 'installed' else [])


@pytest.mark.parametrize('status', [429, 503])
def test_compact_uncertain_http_response_keeps_chat_open_for_checkpoint_lookup(monkeypatch, capsys, status):
    from urllib.error import HTTPError

    prompts = iter(['/compact 保留回滚标识', '/checkpoints', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    calls = []

    def call_api(path, *, method='GET', **kwargs):
        calls.append((method, path))
        if path == '/runtime/tasks/7/compact':
            raise HTTPError(path, status, 'fixture', {}, None)
        if path == '/runtime/tasks/7/checkpoints':
            return []
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    runtime_chat(call_api, 7)

    assert calls == [('GET', '/runtime/tasks/7'), ('POST', '/runtime/tasks/7/compact'),
                     ('GET', '/runtime/tasks/7/checkpoints')]
    output = capsys.readouterr().out
    assert '压缩结果待确认，请用 /checkpoints 核对。' in output
    assert '暂无上下文压缩检查点。' in output


def test_model_directory_selection_keeps_terminal_autocomplete(monkeypatch, capsys):
    from personal_ai.interfaces.cli.terminal import Composer

    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    inputs = iter(['/model', '/exit'])
    selections = iter([1, 0])

    def read(_self, _label, _draft, complete, **_options):
        assert any(value.strip() == '/model' and description for value, _, description in complete('/m'))
        return next(inputs)

    monkeypatch.setattr(Composer, 'read', read)
    monkeypatch.setattr(Composer, 'choose', lambda *_: next(selections))
    current = {'alias': 'relay', 'endpoint': 'relay', 'model': 'old', 'official_directory': False}

    def call_api(path, *, method='GET', body=None):
        if path.startswith('/runtime/skills/diagnostics'):
            return {'skill_directories_with_invalid_names': []}
        if path == '/runtime/skills':
            return []
        if path == '/runtime/models':
            return {'current': current, 'models': [current], 'model_directory': True}
        if path.startswith('/runtime/model-directory?'):
            if method == 'POST':
                assert body == {'model': 'new'}
                return {'alias': 'auto-new', 'model': 'new',
                        'limit_sources': {'context_window': 'temporary', 'max_output_tokens': 'temporary'},
                        'context_window': 32000, 'max_output_tokens': 23808, 'output_target': 32000}
            return {'models': [{'model': 'new'}]}
        assert path.startswith('/runtime/model-balance')
        return {}

    runtime_chat(call_api)
    assert capsys.readouterr().out == '  你已切换到 new\n\n'


@pytest.mark.parametrize('answer', ['', 'y'])
def test_delete_current_workspace_chat_requires_confirmation(monkeypatch, capsys, answer):
    from personal_ai.interfaces.cli.terminal import Composer

    entries = iter(['/delete', answer, '/exit'])
    labels = []
    calls = []

    def read(_self, label, *_):
        labels.append(label)
        return next(entries)

    monkeypatch.setattr(Composer, 'read', read)

    def call_api(path, *, method='GET'):
        if method == 'DELETE':
            calls.append(path)
            return {'deleted': True}
        return {'skill_directories_with_invalid_names': []}

    runtime_chat(call_api, workspace_chat=True)
    assert '当前日常聊天记录' in labels[1]
    assert calls == (['/daily-chat'] if answer == 'y' else [])
    assert ('已打开空白对话' in capsys.readouterr().out) is (answer == 'y')


def test_resume_fullscreen_groups_directories_and_opens_highlighted_session(monkeypatch, capsys):
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'size', staticmethod(lambda: os.terminal_size((80, 8))))
    commands = iter(['/resume', '/exit'])
    keys = iter(['down', 'down', 'down', 'enter'])
    monkeypatch.setattr(Composer, 'read', lambda *_: next(commands))
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))
    paths = []

    def call_api(path, **_):
        if path in {'/navigation-summary', '/runtime/models', '/integrations/wechat', '/daily-chat?limit=1'}:
            return {}
        paths.append(path)
        if path.startswith('/runtime/skills/diagnostics'):
            return {'skill_directories_with_invalid_names': []}
        if path == '/runtime/sessions?picker=true&include_daily_chat=true':
            work_sessions = [{'session_id': number, 'task_id': number, 'directory': directory,
                     'title': '同名会话', 'status': 'completed', 'updated_at': f'2026-12-09T15:0{hour}:00+08:00'}
                    for number, directory, hour in ((8, '/repo/a', 4), (7, '/repo/b', 3), (6, '/repo/a', 2))]
            return [*work_sessions, {'session_id': 'daily-chat:1', 'title': '闲聊记录', 'status': '闲聊'}]
        if path == '/runtime/sessions/7':
            return {'session_id': 7, 'task_id': 7, 'messages': [{'role': 'user', 'content': '选中的聊天'}]}
        if path == '/runtime/tasks/7':
            return {'id': 7, 'mode': 'interactive', 'status': 'completed'}
        assert path.startswith('/runtime/model-balance')
        return {}

    runtime_chat(call_api, directory_project='/repo/a', workspace_chat=True)

    output = capsys.readouterr().out
    page = output.split('\x1b[?1049h')[1].split('\x1b[?1049l')[0]
    assert '/repo/a' in page and '/repo/b' in page
    assert page.index('日常聊天') < page.index('闲聊记录') < page.index('/repo/a')
    assert page.index('#8') < page.index('#6') < page.index('#7')
    assert any('› 同名会话' in row and '#7' in row and '12-09' in row for row in page.splitlines())
    assert '选中的聊天' in output.split('\x1b[?1049l')[1]


@pytest.mark.parametrize(('command', 'chosen', 'expected_draft'), [('/help', 1, '/new '), ('/skills', 0, '$reader ')])
def test_command_and_skill_picker_prefill_without_submitting(monkeypatch, command, chosen, expected_draft):
    from personal_ai.interfaces.cli.terminal import Composer

    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    drafts = []

    def read(_self, _label, draft, _complete):
        drafts.append(draft)
        return command if len(drafts) == 1 else '/exit'

    def choose(_self, label, options, _selected):
        assert '回车填入' in label
        assert options[chosen].startswith(expected_draft)
        return chosen

    def choose_skill(_self, skills):
        assert skills == [('reader', '阅读材料')]
        return '$reader '

    monkeypatch.setattr(Composer, 'choose_skill', choose_skill)
    monkeypatch.setattr(Composer, 'read', read)
    monkeypatch.setattr(Composer, 'choose', choose)

    def api(path):
        if path == '/runtime/models':
            return {}
        if path.startswith('/runtime/skills/diagnostics'):
            return {'skill_directories_with_invalid_names': []}
        if path == '/runtime/skills':
            return [{'alias': 'reader', 'version': 'v1', 'scope': 'installed', 'description': '阅读材料'}]
        pytest.fail(path)

    runtime_chat(api)
    assert drafts == ['', expected_draft]


def test_task_picker_prioritizes_pending_and_cancel_avoids_opening(monkeypatch):
    from personal_ai.interfaces.cli.terminal import Composer

    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', property(lambda _: True))
    commands = iter(['/tasks', '/exit'])
    monkeypatch.setattr(Composer, 'read', lambda *_: next(commands))

    def panel(_composer, load_page, *, start):
        assert start == 3
        assert load_page(start) == [
            (None, '需要处理', None), (4, '#4  授权工具  待授权任务', '/authorize 查看授权'),
            (None, '已结束', None), (3, '#3  已完成  已结束任务', ''),
        ]
        return None

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.show_status_panel', panel)

    def api(path):
        if path == '/runtime/models':
            return {}
        if path.startswith('/runtime/skills/diagnostics'):
            return {'skill_directories_with_invalid_names': []}
        if path == '/runtime/tasks':
            return [{'id': 3, 'status': 'completed', 'title': '已结束任务'},
                    {'id': 4, 'status': 'awaiting_user', 'pending_action': 'authorize_tool', 'title': '待授权任务'}]
        pytest.fail(path)

    runtime_chat(api)


@pytest.mark.parametrize('action', ['enter', 'tab', 'escape', 'escape_after_applied', 'steer_conflict', 'steer_rejected'])
def test_working_chat_steers_or_queues_and_only_replays_unused_steering(monkeypatch, capsys, action):
    from urllib.error import HTTPError

    text = '最后只给我结论'
    keys = [('text', text), 'tab' if action == 'tab' else 'enter',
            'escape' if action.startswith('escape') else None]
    keys = iter(keys)
    now = iter(range(20))
    task = {'id': 7, 'mode': 'interactive', 'status': 'running', 'steering_ready': True}
    writes = []
    steer_id = None
    finished = False

    def key(_self, _timeout):
        nonlocal finished
        value = next(keys)
        finished = value is None
        return value

    def call_api(path, *, method='GET', body=None):
        nonlocal steer_id
        if path.endswith('/steer'):
            assert method == 'POST' and body['prompt'] == text
            assert steer_id is None
            steer_id = body['id']
            writes.append('steer')
            if action == 'steer_conflict':
                raise HTTPError(path, 409, 'conflict', {}, None)
            return {'queued': True}
        if '/interrupt?' in path:
            assert path.endswith(f'steer_id={steer_id}')
            writes.append('interrupt')
            return task | {'status': 'interrupted', 'steering_applied': action == 'escape_after_applied'}
        if path.endswith('/followup'):
            assert body == {'prompt': text}
            writes.append('followup')
            raise EOFError
        if finished:
            progress = []
            if steer_id and action != 'steer_conflict':
                event = 'steering_rejected' if action == 'steer_rejected' else 'steering_applied'
                progress.append({'type': event, 'id': steer_id, 'sequence': 1})
            return task | {'status': 'completed', 'result': '当前轮结束', 'progress': progress}
        return task

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: next(now))
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', key)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: '/exit')
    runtime_chat(call_api, 7)
    assert writes == {
        'enter': ['steer'], 'tab': ['followup'], 'escape': ['steer', 'interrupt', 'followup'],
        'escape_after_applied': ['steer', 'interrupt'], 'steer_conflict': ['steer', 'followup'],
        'steer_rejected': ['steer', 'followup'],
    }[action]
    if finished:
        assert '当前轮结束' in capsys.readouterr().out


@pytest.mark.parametrize('key', ['tab', 'enter'])
def test_multiple_pending_inputs_keep_their_order_when_a_turn_ends(monkeypatch, key):
    prompts = ['第一条消息', '第二条消息']
    keys = iter([('text', prompts[0]), key, ('text', prompts[1]), key, None])
    running = {'id': 7, 'mode': 'interactive', 'status': 'running', 'steering_ready': True}
    completed = running | {'status': 'completed', 'result': '结束', 'steering_applied': False, 'progress': []}
    turn_finished = False
    clock = 0
    delivered = []
    submitted = []

    def read_key(_self, _timeout):
        nonlocal clock, turn_finished
        clock += 1
        value = next(keys)
        turn_finished = value is None
        return value

    def call_api(path, *, method='GET', body=None):
        if path.endswith('/steer'):
            submitted.append(body['prompt'])
            return {'queued': True}
        if path.endswith('/followup'):
            delivered.append(body['prompt'])
            return {}
        return completed if turn_finished else running

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: clock)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.key', read_key)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', lambda *_: '/exit')
    runtime_chat(call_api, 7)

    assert submitted == (prompts if key == 'enter' else [])
    assert delivered == prompts


@pytest.mark.parametrize('pause', [True, False])
def test_pause_order_recognized_only_as_standalone_request(monkeypatch, capsys, pause):
    text = '先暂停一下' if pause else '把「先暂停一下」翻译成英文'
    keys = iter([('text', text), 'enter', None])
    inputs = iter(['接着做。', '/exit'] if pause else ['/exit'])
    state = {'id': 7, 'mode': 'interactive', 'status': 'running', 'steering_ready': True}
    writes = []
    finished = False
    clock = iter(range(30))

    def key(_self, _timeout):
        nonlocal finished
        value = next(keys)
        finished = value is None
        return value

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path.rsplit('/', 1)[-1], body))
            if path.endswith('/pause'):
                state['status'] = 'paused'
            elif path.endswith('/resume'):
                state['status'] = 'completed'
                state['result'] = '原任务完成'
        if finished:
            return state | {'status': 'completed', 'result': '原任务完成', 'steering_applied': True}
        return state.copy()

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: next(clock))
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', key)
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: next(inputs))
    runtime_chat(call_api, 7)
    assert [action for action, _ in writes] == (['pause', 'resume'] if pause else ['steer'])
    if pause:
        assert '任务 #7 已暂停' in capsys.readouterr().out
    else:
        assert writes[0][1]['prompt'] == text


@pytest.mark.parametrize('scenario', ['fallback_enter', 'same_text', 'detach_running', 'detach_completed'])
def test_runtime_chat_preserves_queued_message_and_separate_draft(monkeypatch, capsys, scenario):
    route = '/runtime/tasks/7'
    queued = '先给结论'
    draft = queued if scenario == 'same_text' else '另一条草稿'
    running = {'id': 7, 'mode': 'interactive', 'status': 'running'}
    completed = running | {'status': 'completed', 'result': '当前轮结束'}
    detaching = scenario.startswith('detach')
    keys = [('text', queued), 'tab', ('text', draft)]
    keys += ['detach'] if detaching else ['enter']
    if scenario != 'detach_completed':
        keys.append(None)
    keys = iter(keys)
    writes = []
    drafts = []
    finished = False
    clock = 0

    def key(_self, _timeout):
        nonlocal finished, clock
        clock += 1
        value = next(keys)
        finished = value is None
        return value

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            return {}
        assert path == route or path.startswith(f'{route}?progress_after=')
        if finished or (scenario == 'detach_completed' and writes):
            return completed
        return running

    def read(_self, _label, current_draft, _candidates):
        drafts.append(current_draft)
        if detaching and len(drafts) == 1:
            assert writes == [(f'{route}/detach', None)]
            return '/tasks 7'
        return '/exit'

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: clock)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.key', key)
    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', read)
    runtime_chat(call_api, 7)

    expected = [(f'{route}/detach', None)] if detaching else []
    assert writes == expected + [(f'{route}/followup', {'prompt': queued})]
    assert drafts == (['', draft] if detaching else [draft])
    if not detaching:
        assert '当前输入已保留' in capsys.readouterr().out


@pytest.mark.parametrize('command', ['/model', '/model remote'])
def test_daily_model_switch_rejects_other_endpoint_and_keeps_original(monkeypatch, capsys, command):
    current = {'alias': 'local', 'endpoint': 'main', 'model': 'Local Model'}
    remote = {'alias': 'remote', 'endpoint': 'other', 'model': 'Remote Model'}
    inputs = iter([command, *(['2'] if command == '/model' else []), '你好 呀', '/exit'])
    replies = []

    def api(path, *, method='GET', body=None, timeout=None):
        if path == '/runtime/models':
            return {'current': current, 'models': [current, remote]}
        assert path == '/daily-chat' and method == 'POST'
        replies.append(body)
        return {'message_id': 2, 'messages': [{'id': 2, 'content': '你好'}]}

    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    runtime_chat(api, model_alias='local', workspace_chat=True)

    assert replies == [{'prompt': '你好 呀', 'model_alias': 'local', 'workspace_routing': True}]
    output = capsys.readouterr().out
    assert '日常聊天只能切换同一端点的模型' in output
    assert '你已切换到' not in output
    if command == '/model':
        assert 'Remote Model  ·  other（仅新任务）' in output


def test_daily_status_distinguishes_current_model_from_last_reply(monkeypatch, capsys):
    current = {'alias': 'default', 'endpoint': 'main', 'model': 'First Model'}
    second = {'alias': 'second', 'endpoint': 'main', 'model': 'Second Model'}
    commands = iter(['你好 呀', '/model second', '/status', '/new', '/status', '/exit'])

    def api(path, *, method='GET', body=None, timeout=None):
        if path == '/runtime/models':
            return {'current': current, 'models': [current, second]}
        if path == '/daily-chat/model':
            assert method == 'PUT' and body == {'alias': 'second'}
            return second
        if path == '/daily-chat' and method == 'POST':
            return {'message_id': 2, 'messages': [{'id': 2, 'content': '你好'}], 'model_alias': 'default',
                    'usage': {'reported_tokens': 1234, 'token_status': 'partial',
                              'token_breakdown': {'input': {'tokens': 1000}}}}
        if path == '/daily-chat/session' and method == 'PUT':
            assert body == {'action': 'new'}
            return {'updated': True}
        assert path in ('/runtime/model-balance?alias=second', '/runtime/model-balance?alias=default')
        return {'status': 'unavailable', 'reason': 'unsupported'}

    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    runtime_chat(api, workspace_chat=True)

    output = capsys.readouterr().out
    first_status, new_status = output.split('已打开空白对话。')
    assert '你已切换到 Second Model' in first_status
    assert '当前会话：日常聊天' in first_status
    assert '当前模型：Second Model' in first_status
    assert '上一轮用量：闲聊上轮  ·  First Model  ·  Token 1,234（部分）  ·  输入 1,000' in first_status
    assert '账户余额：不可查询' in first_status
    assert '上一轮用量：未知' in new_status
    assert '当前模型：First Model' in new_status
    assert '尚未提交任务' not in output


def test_resume_daily_session_reports_new_api_and_uses_returned_model(monkeypatch, capsys):
    commands = iter(['/resume 总会话', '你好 呀', '/exit'])
    selection = {'alias': 'auto-new', 'model': 'first-model'}
    requests = []

    def api(path, *, method='GET', body=None, timeout=None):
        if path == '/runtime/sessions?picker=true&include_daily_chat=true':
            return [{'session_id': 'daily-chat:7'}]
        if path == '/daily-chat/session':
            assert method == 'PUT' and body == {'action': 'open', 'session_id': 7}
            return {'updated': True, 'model_selection': selection, 'api_changed': True}
        assert path == '/daily-chat'
        if method == 'GET':
            return {'messages': [{'id': 1, 'role': 'user', 'content': '上一轮'}]}
        requests.append(body)
        return {'message_id': 2, 'messages': [{'id': 2, 'content': '你好'}]}

    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    runtime_chat(api, model_alias='previous-model', workspace_chat=True)
    assert requests == [{'prompt': '你好 呀', 'model_alias': 'auto-new', 'workspace_routing': True}]
    assert '检测到 API 已更换，已切换到 first-model。' in capsys.readouterr().out


@pytest.mark.parametrize('case', ['discussion', 'handoff', 'unmentioned', 'ambiguous', 'choose_second', 'resume', 'paused_resume'])
def test_workspace_model_routes_work_with_directory_and_session_checks(monkeypatch, capsys, case):
    from urllib.parse import parse_qs, urlsplit

    prompt = '如果去 ~/project 查看进度，你会怎么做？' if case == 'discussion' else '去 ~/project 看一下进度'
    commands = iter([prompt, *(['2'] if case in ('choose_second', 'paused_resume') else [''] if case == 'ambiguous' else []), '继续聊点 别的', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    drafts = []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(commands)

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', read)
    requests = []
    submitted = []

    def api(path, *, method='GET', body=None, timeout=None):
        requests.append((path, method, body))
        if path == '/daily-chat':
            assert method == 'POST' and body['workspace_routing'] is True
            result = {'message_id': 7, 'messages': [{'id': 7, 'content': '可以先看记录。'}]}
            if body['prompt'] == prompt and case != 'discussion':
                result['work_route'] = {'action': 'resume' if case in ('ambiguous', 'choose_second', 'resume', 'paused_resume') else 'project',
                                        'target': '~/unmentioned' if case == 'unmentioned' else '~/project'}
            return result
        if path.startswith('/runtime/project-sessions?'):
            target = parse_qs(urlsplit(path).query)['project_path'][0]
            assert target in ('当前目录', '~/project')
            sessions = [{'task_id': 41, 'session_id': 13, 'title': '旧任务', 'status': 'completed'}]
            if case in ('ambiguous', 'choose_second'):
                sessions.append({'task_id': 42, 'session_id': 14, 'title': '另一个旧任务', 'status': 'completed',
                                 'updated_at': '2026-12-11T06:30:00+00:00'})
            return {'directory': '/workspace/current' if target == '当前目录' else '/home/user/project',
                    'sessions': sessions}
        if path.startswith('/runtime/project-permissions?'):
            return {'trusted': True}
        number = 42 if case == 'choose_second' else 41
        if path in ('/runtime/tasks', f'/runtime/tasks/{number}/followup'):
            assert method == 'POST'
            submitted.append((path, body))
            return {'task_id': number}
        if path == f'/runtime/tasks/{number}/detach?work_route_reply_id=7':
            assert method == 'POST'
            return {'task_id': number}
        assert path == f'/runtime/tasks/{number}' and method == 'GET'
        status = 'running'
        if case == 'paused_resume':
            status = 'paused'
        elif case in ('resume', 'choose_second') and not submitted:
            status = 'completed'
        return {'id': number, 'mode': 'interactive', 'status': status}

    runtime_chat(api, workspace_chat=True)

    output = capsys.readouterr().out
    assert ('已交办后台任务 #41' in output) == (case in ('handoff', 'resume'))
    assert ('已交办后台任务 #42' in output) == (case == 'choose_second')
    assert sum(path == '/daily-chat' for path, _, _ in requests) == 2
    if case == 'handoff':
        assert submitted == [('/runtime/tasks', {'prompt': prompt, 'project_path': '/home/user/project', 'directory_trust': 'saved'})]
    elif case == 'resume':
        assert submitted == [('/runtime/tasks/41/followup', {'prompt': prompt, 'directory_trust': 'saved'})]
    elif case == 'choose_second':
        assert submitted == [('/runtime/tasks/42/followup', {'prompt': prompt, 'directory_trust': 'saved'})]
    else:
        assert submitted == []
    if case in ('ambiguous', 'choose_second'):
        assert '选择要续办的项目会话' in output
        assert '#13 · 已完成 · 旧任务' in output and '#14 · 已完成' in output
    if case == 'ambiguous':
        assert drafts[1] == prompt
        assert not any(path.startswith('/runtime/project-permissions?') for path, _, _ in requests)
    if case == 'paused_resume':
        assert '打开项目会话并带上这条消息' in output
    if case == 'unmentioned':
        assert '请告诉我目标项目' in output
        assert not any(path.startswith('/runtime/project-sessions?') for path, _, _ in requests)


@pytest.mark.parametrize(('action', 'target', 'prompt', 'accepted'), [
    ('web', 'https://github.com/gkd-kit/gkd', 'https://github.com/gkd-kit/gkd 帮我分析一下这个项目是干什么的', True),
    ('project', 'https://github.com/gkd-kit/gkd', 'https://github.com/gkd-kit/gkd 帮我分析一下这个项目是干什么的', True),
    ('web', 'https://example.com/guide', '能用大白话讲讲这篇指南吗？（https://example.com/guide）', True),
    ('web', 'https://example.com/other', '总结一下 https://example.com/guide', False),
    ('web', 'http://127.0.0.1/guide', '总结一下 http://127.0.0.1/guide', False),
])
def test_workspace_routes_public_link_without_binding_a_project(monkeypatch, capsys, action, target, prompt, accepted):
    commands = iter([prompt, '/exit'])
    drafts = []
    submissions = []

    def read(_self, _label, draft, _candidates):
        drafts.append(draft)
        return next(commands)

    def api(path, *, method='GET', body=None, timeout=None):
        if path == '/daily-chat' and method == 'POST':
            assert body == {'prompt': prompt, 'workspace_routing': True}
            return {'work_route': {'action': action, 'target': target}}
        if path == '/runtime/tasks' and method == 'POST':
            submissions.append(body)
            return {'task_id': 7}
        assert path == '/runtime/tasks/7' and method == 'GET'
        return {'id': 7, 'status': 'completed', 'result': '网页分析结果', 'artifacts': []}

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.Composer.read', read)
    runtime_chat(api, workspace_chat=True)

    captured = capsys.readouterr()
    assert submissions == ([{'prompt': prompt}] if accepted else [])
    if accepted:
        assert '网页分析结果' in captured.out
    else:
        assert drafts[-1] == prompt
        assert '请在消息里附上要读取的公开网页链接' in captured.out + captured.err


def test_workspace_model_routes_current_directory_into_runtime(monkeypatch, capsys):
    prompt = '麻烦把 README 过一遍，顺手理顺结构。'
    commands = iter([prompt, '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))

    def api(path, *, method='GET', body=None, timeout=None):
        if path == '/daily-chat' and method == 'POST':
            assert body == {'prompt': prompt, 'workspace_routing': True}
            return {'work_route': {'action': 'current', 'target': ''}}
        if path.startswith('/runtime/project-sessions?'):
            return {'directory': '/workspace/current', 'sessions': []}
        if path.startswith('/runtime/project-permissions?'):
            return {'trusted': True}
        if path == '/runtime/tasks' and method == 'POST':
            assert body == {'prompt': prompt, 'project_path': '/workspace/current', 'directory_trust': 'saved'}
            return {'task_id': 7}
        assert path == '/runtime/tasks/7' and method == 'GET'
        return {'id': 7, 'status': 'completed', 'result': '已经整理。', 'artifacts': []}

    runtime_chat(api, workspace_chat=True)

    output = capsys.readouterr().out
    assert f'开始：{prompt}' in output
    assert '已经整理。' in output


@pytest.mark.parametrize('via', ['shortcut', 'picker', 'notification'])
def test_proactive_chat_routes_replies_and_returns_to_original_draft(monkeypatch, capsys, via):
    from personal_ai.interfaces.cli.terminal import Composer

    history = [{'id': 8, 'role': 'assistant', 'source': 'proactive', 'content': '主动会话中的问候'}]
    commands = iter(['/delete', 'n', '主动聊天中的回复', '/back'])
    drafts = []
    requests = []

    def read_prompt(self, _label, draft, _candidates):
        drafts.append(draft)
        if via == 'shortcut' and len(drafts) == 1:
            self.open_proactive_draft = '总会话的草稿'
            return '/proactive'
        if via == 'picker' and len(drafts) == 1:
            return '/resume'
        return '/exit'

    def api(path, *, method='GET', body=None, timeout=None):
        requests.append((path, method))
        if path.startswith('/runtime/sessions?'):
            assert 'include_daily_chat=true' in path
            return [{'session_id': 'proactive-chat:3', 'status': '未读', 'title': '主动聊天'}]
        if path == '/proactive-chat/session':
            return {'id': 3, 'unread': True}
        if path == '/proactive-chat/session/3/read/8':
            assert method == 'PUT'
            assert '主动会话中的问候' in capsys.readouterr().out
            return {'read': True}
        assert path == '/proactive-chat/session/3'
        if method == 'GET':
            return {'messages': history}
        assert method == 'POST' and body == {'prompt': '主动聊天中的回复'}
        return {'message_id': 9, 'messages': [{'id': 9, 'role': 'assistant', 'content': '接着聊吧'}]}

    monkeypatch.setattr(Composer, 'read_prompt', read_prompt)
    monkeypatch.setattr(Composer, 'read', lambda *args, **kwargs: next(commands))
    monkeypatch.setattr('builtins.input', lambda _: 'proactive-chat:3')
    runtime_chat(api, workspace_chat=True, resume='proactive-chat:3' if via == 'notification' else None)
    assert not any(method == 'DELETE' for _, method in requests)
    assert drafts[-1] == ('总会话的草稿' if via == 'shortcut' else '')


def test_styled_progress_keeps_commentary_tools_and_final_reply_in_order(monkeypatch, capsys):
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', True)
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(Composer, 'key', lambda *_: None)
    monkeypatch.setattr(Composer, 'read', lambda *_: '/exit')
    active_calls = []
    activity = []

    def render(self, _):
        active_calls.append(dict(self.active_tools))
        activity.append(self.activity)

    monkeypatch.setattr(Composer, 'render', render)
    task = {'id': 7, 'mode': 'interactive', 'status': 'running'}

    def call_api(path):
        if path == '/runtime/tasks/7':
            return task
        if path == '/runtime/tasks/7?progress_after=0':
            return task | {'progress': [
                {'sequence': 1, 'type': 'text', 'text': '先查文件。'},
                {'sequence': 2, 'type': 'tool', 'call_id': 'a', 'name': 'bash', 'status': '检查中', 'detail': 'git status --short'},
                {'sequence': 3, 'type': 'tool', 'call_id': 'b', 'name': 'read', 'status': '检查中'},
            ]}
        if path == '/runtime/tasks/7?progress_after=3':
            return task | {'progress': [
                {'sequence': 4, 'type': 'tool', 'call_id': 'a', 'name': 'bash', 'status': '完成', 'summary': '已返回'},
            ]}
        if path == '/runtime/tasks/7?progress_after=4':
            return task | {'status': 'completed', 'result': '检查结束。', 'progress': [
                {'sequence': 5, 'type': 'tool', 'call_id': 'b', 'name': 'read', 'status': '未完成'},
                {'sequence': 6, 'type': 'text', 'text': '检查结束。'},
            ]}
        if path.startswith(('/runtime/models', '/runtime/skills/diagnostics')):
            return {'skill_directories_with_invalid_names': []}
        raise AssertionError(path)

    runtime_chat(call_api, 7)
    assert {'a': ('bash', 'git status --short'), 'b': ('read', '')} in active_calls
    assert {'b': ('read', '')} in active_calls
    assert any(line.startswith('工作中') and 'Esc 中断' in line for line in activity)
    output = capsys.readouterr().out
    expected = ('• 先查文件。', '已运行 git status --short · 已返回', 'read 运行失败', '• 检查结束。')
    assert all(output.count(text) == 1 for text in expected)
    assert [output.index(text) for text in expected] == sorted(output.index(text) for text in expected)


@pytest.mark.parametrize('confirmed', [False, True])
def test_web_fetch_authorization_is_confirmed_and_scoped_to_one_task(monkeypatch, capsys, confirmed):
    status_path = '/runtime/tasks/7'
    inputs = iter(['/authorize web_fetch https://example.com', '/authorize web_fetch', 'y' if confirmed else '', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    writes = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body))
            return {}
        assert path == status_path
        return {'id': 7, 'mode': 'interactive', 'status': 'blocked', 'permission': {'state': 'declared'}}

    runtime_chat(call_api, 7)
    assert '此任务可读取公开 HTTP(S) 网页' in capsys.readouterr().out
    if confirmed:
        (path, grant), = writes
        assert path == status_path + '/authorize'
        assert grant == {'capabilities': ['network.read'], 'initial': True, 'expires_at': grant['expires_at']}
    else:
        assert not writes


@pytest.mark.parametrize('keys, approved', [
    ([('text', 'y')], True),
    ([('text', 'n')], False),
    (['enter'], False),
    (['up', 'enter'], True),
    (['up', 'down', 'enter'], False),
    ([('text', '1')], True),
    ([('text', '2')], False),
    (['up', 'escape'], False),
    ([('text', 'o')], 'once'),
    (['paste_start', ('text', 'y'), 'paste_end', 'escape'], False),
])
def test_chat_prompts_when_web_fetch_is_proposed(monkeypatch, capsys, keys, approved):
    from contextlib import nullcontext

    from personal_ai.interfaces.cli.terminal import Composer

    path = '/runtime/tasks/7'
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', True)
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    keys = iter([None, *keys])
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))

    def exit_chat(composer, *_):
        assert composer.approval_url == ''
        return '/exit'

    monkeypatch.setattr(Composer, 'read', exit_chat)
    writes = []
    frames = []
    monkeypatch.setattr(Composer, 'render', lambda composer, _: frames.append(composer.approval_url))

    task = {'id': 7, 'mode': 'interactive', 'status': 'running'}
    request = {'id': 'a' * 32, 'tool': 'web_fetch', 'url': 'https://example.com/'}

    def call_api(target, *, method='GET', body=None):
        if method == 'POST':
            assert frames[-1] == request['url']
            writes.append((target, body))
            return {}
        if target == path:
            return task
        if target == f'{path}?progress_after=0':
            if writes:
                return task | {'status': 'completed', 'result': '已结束。'}
            return task | {'pending_web_approval': request}
        if target.startswith(('/runtime/models', '/runtime/skills/diagnostics')):
            return {'skill_directories_with_invalid_names': []}
        raise AssertionError(target)

    runtime_chat(call_api, 7)
    payload = {'request_id': request['id'], 'approved': bool(approved)}
    if approved == 'once':
        payload['once'] = True
    assert writes == [(f'{path}/web-approval', payload)]
    assert request['url'] not in capsys.readouterr().out


def test_chat_can_continue_legacy_web_interrupt_in_same_task(monkeypatch, capsys):
    inputs = iter(['继续', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    task = {'id': 7, 'mode': 'interactive', 'status': 'awaiting_user', 'interrupted_web_resume_available': True,
            'pending_confirmation': {'id': 29, 'tool': 'web_fetch', 'call_id': 'call-1'}}
    mutations = []

    def call_api(path, *, method='GET', body=None):
        if method == 'POST':
            mutations.append((path, body))
            task.update(status='completed', pending_confirmation=None, interrupted_web_resume_available=False, result='已续接')
        return task.copy()

    runtime_chat(call_api, 7)
    assert mutations == [('/runtime/tasks/7/followup', {'prompt': '继续'})]
    assert '网页读取已中断。输入「继续」可以接着做。' in capsys.readouterr().out


@pytest.mark.parametrize('conflict', [True, False])
def test_delivery_failure_points_to_the_relevant_next_step(monkeypatch, capsys, conflict):
    task = {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '回复',
            'delivery_failures': [{'artifact_id': 3, 'conflict': conflict, 'reason': '保存未完成'}]}
    inputs = iter(['/artifacts', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    runtime_chat(lambda path: task, 7)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert ('原文件和草稿都已保留' in output) is conflict
    assert ('用 /artifacts 查看差异' in output) is conflict
    assert ('/artifacts retry' in output) is not conflict


def test_wechat_bind_cli_renders_qr_and_completes_poll(monkeypatch, capsys):
    commands = iter(['/wechat bind', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    calls = []

    def api(path, **kwargs):
        calls.append((path, kwargs))
        if path == '/integrations/wechat/binding':
            return {'qr_content': 'synthetic-qr-content'}
        assert path == '/integrations/wechat/binding/poll'
        return {'status': 'confirmed'}

    runtime_chat(api)
    assert [kwargs['method'] for _, kwargs in calls] == ['POST', 'POST']
    output = capsys.readouterr().out
    assert '微信已绑定。' in output
    assert 'synthetic-qr-content' not in output


def test_wechat_subcommand_completion_needs_explicit_confirmation(monkeypatch):
    from contextlib import nullcontext
    from personal_ai.interfaces.cli.chat import _wechat_candidates
    from personal_ai.interfaces.cli.terminal import Composer

    composer = Composer()
    monkeypatch.setattr(Composer, 'available', True)
    monkeypatch.setattr(composer, 'active', nullcontext)
    keys = iter(['enter', 'enter'])
    seen = []

    def key(_):
        seen.append(composer.text)
        return next(keys)

    monkeypatch.setattr(composer, 'key', key)
    assert composer.read_prompt('› ', '/wechat unb', _wechat_candidates) == '/wechat unbind'
    assert seen == ['/wechat unb', '/wechat unbind']
    assert len(_wechat_candidates('/wechat ')) > 8


def test_wechat_status_explains_recovery_and_issue_type(monkeypatch, capsys):
    commands = iter(['查看微信状态', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))

    def api(path, **kwargs):
        assert path == '/integrations/wechat'
        return {'bound': True, 'connection': 'poll_error', 'summary': '微信排队 2 条',
                'delivery_issues': [{'task_id': 5, 'kind': 'approval', 'status': 'unknown'}]}

    runtime_chat(api)
    output = capsys.readouterr().out
    assert '自动重连' in output and '微信排队 2 条' in output
    assert '任务 #5 · 审批提醒 · 发送结果待核对' in output


@pytest.mark.parametrize('prompt,extra,save', [
    ('刚才的方法很好，以后也这样。',['先写结论','2'],True),
    ('以后这类概览都先写结论。',['2'],True),
    ('以后这类概览都先写结论。',['1'],False),
    ('以后也这样做。',[''],False)])
def test_learn_natural_language_freezes_only_after_selection(monkeypatch, capsys, prompt, extra, save):
    inputs=iter([prompt,*extra,'/exit'])
    monkeypatch.setattr('builtins.input',lambda _:next(inputs))
    calls=[]
    def api(path,*,method='GET',body=None):
        if method=='POST':
            calls.append((path,body));return {'id':12,'status':'prepared'}
        return {'id':7,'status':'completed','mode':'interactive','skill_scope':'installed','result':'回复',
                'artifacts':[{'id':9,'kind':'runtime_response'}]}
    runtime_chat(api,7,project_key='项目甲')
    assert len(calls)==int(save)
    if save:
        path,body=calls[0]
        assert path=='/runtime/tasks/7/skill-revisions' and body['artifact_id']==9
        assert body['feedback']==('先写结论' if len(extra)>1 else prompt)
        assert '当前做法未改变' in capsys.readouterr().out


@pytest.mark.parametrize('matched',[True,False])
def test_scoped_rsi_project_chat(monkeypatch,capsys,matched):
    from urllib.parse import parse_qs,urlsplit
    commands=iter(['这个项目积累了什么经验？','这周哪些问题反复出现？','/exit'])
    monkeypatch.setattr('builtins.input',lambda _:next(commands))
    queries=[]
    def api(path,**kwargs):
        if path=='/runtime/tasks/7':
            return dict(id=7,mode='interactive',status='completed',result='好',project_directory='/work/B',
                        project_digest=sha256(b'/work/B' if matched else b'/work/A').hexdigest())
        if path.startswith('/skills/learning-status?'):
            assert parse_qs(urlsplit(path).query)['project_key']==['/work/B']
            queries.append(urlsplit(path).path)
            return dict(sources=[],classification_stop='authorization_changed')
        if path.startswith('/rsi/'):
            assert parse_qs(urlsplit(path).query)['project_key']==['/work/B']
            queries.append(urlsplit(path).path)
            return [] if 'experience' in path else dict(start='2026-12-14',end='2026-12-16',total=0,groups=0,releases=0,repeats=0,items=[])
        raise AssertionError(path)
    runtime_chat(api,7,directory_project='/work/A',workspace_chat=True)
    assert queries==(['/rsi/experience','/skills/learning-status','/rsi/week'] if matched else [])
    if matched:assert '分类时授权发生了变化' in capsys.readouterr().out
    if not matched:assert '无法核对' in capsys.readouterr().out


def test_active_experience_only_lists_bound_versions(monkeypatch,capsys):
    commands=iter(['哪些改进还在用？','/exit'])
    monkeypatch.setattr('builtins.input',lambda _:next(commands))
    def api(path,**kwargs):
        if path=='/runtime/tasks/7':
            return dict(id=7,mode='interactive',status='completed',result='好',project_directory='/work/B',
                        project_digest=sha256(b'/work/B').hexdigest())
        assert path.startswith('/rsi/experience?')
        return [dict(version=dict(state=state,completed_tasks=1),revision=n,previous=[],superseded=False,
                    evaluation=None,published_at='a') for n,state in enumerate(['active','trial','rolled_back'],1)]
    runtime_chat(api,7,directory_project='/work/B',workspace_chat=True)
    text=capsys.readouterr().out
    assert '技能修订 #1' in text and '技能修订 #2' not in text and '技能修订 #3' not in text
