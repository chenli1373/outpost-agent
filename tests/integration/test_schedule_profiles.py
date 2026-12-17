from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient

from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.application.scheduled_reports import WebResearch
from personal_ai.interfaces.http.api import create_app
from personal_ai.skills.scheduled.profiles import profile_for, packaged_prompt


def test_schedule_profiles_are_pinned_separately(tmp_path, monkeypatch):
    from personal_ai.application.calendar_tasks import CalendarTasks
    # No live data collection while checking creation and frozen bindings.
    monkeypatch.setattr(CalendarTasks, '_poll_sources', lambda *_: None)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = PiRunner(tmp_path, 'test', 'test', None, session_cwd=tmp_path)
    app = create_app(tmp_path, inbox, 'token', runner=runner, skill_install_root=tmp_path / 'skills')
    due = datetime.now(timezone.utc) + timedelta(days=1)
    with TestClient(app, headers={'Authorization': 'Bearer token'}) as client:
        from pathlib import Path
        for name in ('ai-technology-weekly', 'github-growth-weekly'):
            path = Path('src/personal_ai/skills/scheduled').resolve() / name
            result = client.post('/skill-library/local', json=dict(directory=str(path), personal=True,
                                 alias=name, rules_path=str(path/'acceptance.md')))
            assert result.is_success, result.text

        def create(text, source=None):
            body = dict(text=text, kind='task', due=due.isoformat(), window=3600,
                        expires=(due + timedelta(days=1)).isoformat(), confirmed=True,
                        creation_key=uuid4().hex, report_source=source, network=source == 'web',
                        tool_calls=8 if source == 'web' else 0)
            if source:
                choices = client.get('/runtime/schedules/suggestions', params={'text':text}).json()['choices']
                if choices:
                    body['skill'] = choices[0]['skill']
                    if source == 'github_stars':
                        body['processor'] = client.get('/runtime/schedules/skill',params=dict(
                            alias=body['skill']['alias'],script=True)).json()
            response = client.post('/runtime/schedules', json=body)
            assert response.status_code == 200, response.text
            return response.json()['spec']

        assert create('整理今日计划')['skill'] is None
        ordinary = create('联网查天文新闻', 'web')
        assert ordinary['skill'] is None
        assert profile_for(ordinary | {'text': '整理 AI 技术周报'}) is None
        assert create('离线整理 AI 技术周报')['skill'] is None
        ai = create('整理 AI 技术周报', 'web')
        assert ai['skill']['alias'] == 'ai-technology-weekly' and not ai['skill']['script']
        assert 'transform' not in ai and 'sampling' not in ai
        gh = create('GitHub 增长榜', 'github_stars')
        assert gh['skill']['alias'] == 'github-growth-weekly' and not gh['skill']['script']
        assert gh['sampling'] == gh['transform'] and gh['transform']['script']
        assert gh['sampling']['version'] == gh['skill']['version']


def test_generic_prompt_and_explicit_skill_are_independent_of_weekly_templates():
    spec = dict(text='整理 AI 技术周报', report_source='web', model_calls=2, tool_calls=2)
    prompt = WebResearch().prompt(spec, dict(first='2026-12-01', end='2026-12-08'))
    assert all(term not in prompt for term in ('Anthropic', '速览', '精讲', 'deep_dive', 'Star'))
    assert '技术精讲' in packaged_prompt(profile_for(spec))
    assert profile_for(spec | {'skill': {'alias': 'custom'}}) == 'custom'
    assert '两三句中文说明' in packaged_prompt(profile_for({'report_source': 'github_stars'}))
    assert 'news 和 deep_dive' in packaged_prompt('legacy-combined')
