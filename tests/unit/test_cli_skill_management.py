import pytest

from personal_ai.interfaces.cli.skill_management import authorize_skill_management
from personal_ai.interfaces.cli.chat import runtime_chat


@pytest.mark.parametrize(('action', 'answers', 'expected'), [
    ('local', ['/work/my skill', 'personal', 'my-skill', 'y'],
     {'operation': 'install_local', 'arguments': {'directory': '/work/my skill', 'personal': True, 'alias': 'my-skill'}, 'confirm': True}),
    ('local', ['/work/external', '', '', 'y'],
     {'operation': 'install_local', 'arguments': {'directory': '/work/external', 'personal': False}, 'confirm': True}),
    ('detail', ['installed-one', 'y'],
     {'operation': 'detail', 'arguments': {'version': 'installed-one'}, 'confirm': True}),
    ('list', ['y'], {'operation': 'list', 'arguments': {}, 'confirm': True}),
])
def test_guided_management_freezes_user_choices(monkeypatch, capsys, action, answers, expected):
    answers = iter(answers)
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    calls = []

    def api(path, *, method='GET', body=None):
        calls.append((path, method, body))
        return {'status': 'paused'} if method == 'GET' else {'request_id': 'request-one'}

    authorize_skill_management(api, '/runtime/tasks/7', action)
    assert calls == [('/runtime/tasks/7', 'GET', None),
                     ('/runtime/tasks/7/skill-management', 'POST', expected)]
    assert ('不自动启用' in capsys.readouterr().out) == (action == 'local')


@pytest.mark.parametrize('answers', [[''], ['/work/skill', 'builtin'], ['/work/skill', '', '', 'n']])
def test_cancel_or_invalid_category_never_authorizes(monkeypatch, answers):
    answers = iter(answers)
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    calls = []

    def api(path, **kwargs):
        calls.append((path, kwargs))
        return {'status': 'paused'}

    authorize_skill_management(api, '/runtime/tasks/7', 'local')
    assert calls == [('/runtime/tasks/7', {})]


def test_status_only_queries_original_requests(capsys):
    calls = []

    def api(path):
        calls.append(path)
        return {'items': [{'status': 'running', 'arguments': {'alias': 'bad\x1b[2J'}}]}

    authorize_skill_management(api, '/runtime/tasks/7', 'status')
    assert calls == ['/runtime/tasks/7/skill-management']
    assert '\x1b' not in capsys.readouterr().out


def test_nonpaused_task_cannot_authorize():
    calls = []

    def api(path):
        calls.append(path)
        return {'status': 'running'}

    authorize_skill_management(api, '/runtime/tasks/7', 'list')
    assert calls == ['/runtime/tasks/7']


def test_chat_unknown_submission_queries_without_replaying(monkeypatch, capsys):
    answers = iter(['/skill-manage list', 'y', '/skill-manage status', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    calls = []

    def api(path, *, method='GET', body=None):
        calls.append((path, method, body))
        if method == 'POST':
            raise TimeoutError('response lost')
        if path.endswith('/skill-management'):
            return {'items': [{'id': 'saved-request', 'status': 'authorized'}]}
        return {'id': 7, 'mode': 'interactive', 'status': 'paused'}

    runtime_chat(api, 7)
    assert len([call for call in calls if call[1] == 'POST']) == 1
    assert ('/runtime/tasks/7/skill-management', 'GET', None) in calls
    output = capsys.readouterr().out
    assert '不要重复提交' in output and 'saved-request' in output


@pytest.mark.parametrize(('statuses', 'answer', 'resumed'), [
    (['authorized'], 'y', True),
    (['authorized'], 'n', False),
    (['authorized', 'running'], None, False),
    (['succeeded'], None, False),
])
def test_run_requires_pending_request_and_confirmation(monkeypatch, statuses, answer, resumed):
    calls = []
    def read(_):
        assert answer is not None
        return answer
    monkeypatch.setattr('builtins.input', read)

    def api(path, *, method='GET'):
        calls.append((path, method))
        return {'status': 'paused', 'items': [{'status': status} for status in statuses]}

    result = authorize_skill_management(api, '/runtime/tasks/7', 'run')
    assert bool(result) is resumed
    assert calls == [('/runtime/tasks/7/skill-management', 'GET')] + (
        [('/runtime/tasks/7', 'GET'), ('/runtime/tasks/7/resume', 'POST')] if resumed else [])


def test_approve_submits_exact_selected_proposal(monkeypatch):
    answers = iter(['proposal-one', 'y'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    calls = []
    proposal = {'id': 'proposal-one', 'status': 'proposed', 'operation': 'install_local',
                'arguments': {'directory': '/work/mine', 'personal': True}}
    def api(path, *, method='GET', body=None):
        calls.append((path, method, body))
        return {'items': [proposal]}
    authorize_skill_management(api, '/runtime/tasks/7', 'approve')
    assert calls[-1] == ('/runtime/tasks/7/skill-management', 'POST', {
        'operation': proposal['operation'], 'arguments': proposal['arguments'],
        'proposal_id': 'proposal-one', 'confirm': True})


def test_completed_installation_consultation_continues_original_task(monkeypatch):
    monkeypatch.setattr('builtins.input', lambda _: 'y')
    calls = []
    def api(path, *, method='GET', body=None):
        calls.append((path, method, body))
        return {'items': [{'status': 'authorized'}]} if path.endswith('/skill-management') else {'status': 'completed'}
    assert authorize_skill_management(api, '/runtime/tasks/7', 'run')
    assert calls[-1][0:2] == ('/runtime/tasks/7/followup', 'POST')
    assert not any('/resume' in item[0] for item in calls)


@pytest.mark.parametrize('action', ['github', 'inspect'])
def test_retired_remote_skill_chat_commands_do_not_call_api(action, capsys):
    def api(*args, **kwargs):
        pytest.fail('不得发送远程 Skill 请求')
    authorize_skill_management(api, '/runtime/tasks/7', action)
    assert 'local、list、detail' in capsys.readouterr().out
