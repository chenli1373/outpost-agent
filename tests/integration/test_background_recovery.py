from pathlib import Path

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app


AUTH = {'Authorization': 'Bearer test-token'}


class RecoveryRuntime:
    def background_tasks(self):
        return [
            {'id': 12, 'status': 'paused', 'title': '整理收件箱',
             'pending_action': 'recover', 'recovered': True},
        ]


def test_background_recovery_is_read_only_and_user_facing(tmp_path: Path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=RecoveryRuntime())) as client:
        response = client.get('/runtime/background/recovery', headers=AUTH)
        assert response.status_code == 200
        body = response.json()
        assert body['summary'] == '有事项需要核对'
        assert body['items'][0] == {
            'kind': '后台任务', 'id': 12, 'status': 'recover',
            'title': '整理收件箱', 'message': '上次运行中断，请先核对后继续',
            'suggestion': '打开任务 #12 查看详情',
        }
        # A diagnostic read must never turn into a retry or mutation call.
        assert client.get('/runtime/background/recovery', headers=AUTH).json() == body
