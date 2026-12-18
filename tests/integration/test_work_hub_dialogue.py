from pathlib import Path

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


class Adapter:
    async def send(self, messages, tools):
        return ModelTurn(text='完成')


def test_work_hub_dialogue_routes_common_requests(tmp_path: Path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), Adapter)
    with TestClient(create_app(tmp_path, inbox, 'token', runtime_service=service)) as client:
        headers = {'Authorization': 'Bearer token'}
        assert client.post('/runtime/work-hub/dialogue', headers=headers,
                           json={'prompt': '当前工作有哪些？'}).json()['intent'] == 'inspect'
        created = client.post('/runtime/work-hub/dialogue', headers=headers,
                              json={'prompt': '请创建一份报告'}).json()
        assert created['intent'] == 'create'
        assert created['requires_confirmation'] is True
        assert client.post('/runtime/work-hub/dialogue', headers=headers,
                           json={'prompt': '继续昨天的任务'}).json()['intent'] == 'resume'


def test_work_hub_dialogue_rejects_unknown_task(tmp_path: Path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), Adapter)
    with TestClient(create_app(tmp_path, inbox, 'token', runtime_service=service)) as client:
        response = client.post('/runtime/work-hub/dialogue', headers={'Authorization': 'Bearer token'},
                               json={'prompt': '继续', 'task_id': 999})
        assert response.status_code == 404


def test_control_only_after_confirmation(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), Adapter)
    with TestClient(create_app(tmp_path, inbox, 'token', runtime_service=service), headers={'Authorization':'Bearer token'}) as c:
        def ask(text):
            return c.post('/runtime/work-hub/dialogue', json={'prompt':text}).raise_for_status().json()
        for title in ('整理旧照片', '整理植物档案'):
            c.post('/runtime/tasks', json=dict(prompt=title, mode='background', start_paused=True)).raise_for_status()
        assert ask('先别创建任务')['intent'] == 'discuss'
        assert ask('有哪些需要我确认')['intent'] == 'approve'
        assert len(ask('继续')['candidates']) == 2
        assert not ask('继续 #999')['candidates']
        recent = '取消最近的工作'
        assert [row['id'] for row in ask(recent)['candidates']] == [2]
        wrong = dict(prompt=recent, task_id=1, action='cancel', confirmed=True, revision=service.status(1)['updated_at'])
        assert c.post('/runtime/work-hub/confirm', json=wrong).status_code == 409
        assert not ask('取消不存在的任务')['candidates']
        rows = ask('取消植物档案')['candidates']
        assert len(rows) == 1 and rows[0]['id'] == 2
        data = dict(prompt='取消植物档案', task_id=2, action='cancel', confirmed=True, revision='outdated')
        path = '/runtime/work-hub/confirm'
        assert c.post(path, json=data).status_code == 409
        assert service.status(2)['status'] == 'paused'
        data.update(revision=rows[0]['updated_at'])
        assert c.post(path, json=data).raise_for_status().json()['status'] == 'cancelled'
        assert c.post(path, json=data).status_code == 409
        assert service.status(1)['status'] == 'paused'
        assert not ask('继续最近的工作')['candidates']


def test_hub_amends_existing_result_without_new_tools(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    import time
    service = RuntimeService(RuntimeStore(Store(tmp_path / 'db')), Adapter)
    with TestClient(create_app(tmp_path, inbox, 'token', runtime_service=service), headers={'Authorization':'Bearer token'}) as c:
        c.post('/runtime/tasks', json={'mode':'background', 'prompt':'草稿一'}).raise_for_status()
        for _ in range(100):
            if service.status(1)['status'] == 'completed':
                break
            time.sleep(.02)
        assert not c.post('/runtime/work-hub/dialogue', json={'prompt':'查看进度'}).json()['candidates']
        prompt = '把刚才的结果改短一点'
        row = c.post('/runtime/work-hub/dialogue',json={'prompt':prompt}).json()['candidates'][0]
        payload = dict(prompt=prompt, task_id=1, revision=row['updated_at'], action='update', confirmed=True)
        assert c.post('/runtime/work-hub/confirm',json=payload).raise_for_status().json()['task_id'] == 1
        assert c.post('/runtime/work-hub/confirm',json=payload).status_code == 409


def test_navigation_is_read_only_and_model_cannot_cancel(tmp_path):
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.runtime.context import ContextBudget
    seen = []

    class Runner(PiRunner):
        async def budget(self):
            return ContextBudget(8000, 500)

        async def run(self, prompt, dispatch, **options):
            dispatch()
            seen.append(prompt)
            return WorkerResult(text='cancel')

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner),
                    headers={'Authorization':'Bearer token'}) as c:
        before = c.get('/daily-chat/work-link').json()
        c.get('/navigation-summary').raise_for_status()
        assert c.get('/daily-chat/work-link').json() == before
        result = c.post('/runtime/work-hub/dialogue', json={'prompt':'手头的事情呢'}).raise_for_status().json()
        assert result['intent'] == 'route' and len(seen) == 1


def test_focus_persists_across_restart_and_ignores_unrelated_activity(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    services = []
    def connect():
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'db')), Adapter)
        services.append(service)
        return TestClient(create_app(tmp_path, inbox, 'token', runtime_service=service), headers={'Authorization':'Bearer token'})
    path = '/runtime/work-hub/'
    with connect() as c:
        for title in ('整理照片', '设计海报'):
            c.post('/runtime/tasks', json=dict(prompt=title, mode='background', start_paused=True, from_work_hub=True)).raise_for_status()
        def ask(text):
            return c.post(path+'dialogue',json={'prompt':text}).raise_for_status().json()['candidates']
        assert [r['id'] for r in ask('继续')] == [2]
        first, = ask('回到之前的工作')
        assert first['id'] == 1
        c.post(path+'confirm',json=dict(prompt='回到之前的工作', task_id=1, revision=first['updated_at'],
                                      action='focus', confirmed=True)).raise_for_status()
        assert ask('继续')[0]['id'] == 1
        c.portal.call(services[-1].shutdown)
    with connect() as c:
        assert ask('继续')[0]['id'] == 1
        assert [r['focused'] for r in ask('当前工作有哪些')] == [True,False]
        assert not ask('继续 #999')


def test_named_project_groups_work_without_directory_access_and_pins_artifact(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = RuntimeService(RuntimeStore(Store(tmp_path / 'db')), Adapter)
    with TestClient(create_app(tmp_path, inbox, 'token', runtime_service=service), headers={'Authorization':'Bearer token'}) as c:
        for prompt in ['给新芽项目写一份说明', '为新芽项目准备一份邀请']:
            plan = c.post('/runtime/work-hub/dialogue', json={'prompt':prompt}).raise_for_status().json()
            assert plan['intent'] == 'create' and '新芽' in plan['message']
            task = c.post('/runtime/tasks', json=dict(prompt=prompt, mode='background', from_work_hub=True)).raise_for_status().json()
            c.portal.call(service.wait, task['task_id'])
        project, = c.get('/runtime/work-hub').raise_for_status().json()['projects']
        assert project['title'] == '新芽' and sorted(project['task_ids']) == [1,2]
        assert not service.runtime.project_directory(1)
        artifact = service.runtime.artifacts(1)[0]['id']
        data = dict(text='缩短一半')
        assert c.post(f'/runtime/tasks/2/artifacts/{artifact}/revise',json=data).status_code == 404
        assert c.post(f'/runtime/tasks/1/artifacts/{artifact}/revise',json=data).status_code == 202
        c.portal.call(service.wait, 1)
        assert sorted(a['version'] for a in service.runtime.artifacts(1)) == [1, 2]
        assert [a['version'] for a in service.runtime.artifacts(2)] == [1]
        assert c.post(f'/runtime/tasks/1/artifacts/{artifact}/revise',json=data).status_code == 202
        c.portal.call(service.wait, 1)
        assert sorted(a['version'] for a in service.runtime.artifacts(1)) == [1, 2, 3]


def test_text_in_place_and_follow_up(tmp_path):
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.runtime.context import ContextBudget
    from personal_ai.application.work_hub import inline_prompt
    seen = []
    class Runner(PiRunner):
        async def budget(self):
            return ContextBudget(8000, 500)

        async def run(self, prompt, dispatch, **options):
            assert not self.session_cwd and not self.replay_shell
            dispatch()
            seen.append(prompt)
            return WorkerResult(text='欢迎参加！')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'token', runner=Runner(tmp_path, 'fixture', 'fixture', None)),
                    headers={'Authorization':'Bearer token'}) as c:
        url = '/runtime/work-hub/dialogue'
        prompt = '帮我写一份活动邀请，限三十字，不调用工具，直接回复。'
        first = c.post(url, json={'prompt':prompt}).raise_for_status().json()
        assert first['intent'] == 'reply' and not first['requires_confirmation']
        previous = dict(original=first['original'], draft=first['message'])
        c.post(url, json=dict(prompt='再活泼一点', previous=previous)).raise_for_status()
        assert len(seen) == 2 and prompt in seen[-1] and first['message'] in seen[-1]
        assert not c.get('/runtime/tasks').json()
        for action in ['再发给客户', '读取文件直接回答', '解释项目任务', '暂停 #3', '给青云项目写一段话']:
            assert not inline_prompt(action, previous)
