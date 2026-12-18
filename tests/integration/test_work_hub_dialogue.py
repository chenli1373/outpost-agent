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
