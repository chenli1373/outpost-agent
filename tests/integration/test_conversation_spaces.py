from pathlib import Path

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.runtime.context import ContextBudget


def test_daily_handoff_is_structured_and_requires_explicit_confirmation(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()

    async def runner(prompt):
        return '收到'

    app = create_app(tmp_path, inbox, 'token', runner=runner,
                     context_budget=ContextBudget(4000, 500))
    with TestClient(app, headers={'Authorization': 'Bearer token'}) as client:
        response = client.post('/daily-chat', json={'prompt': '先讨论一个方案，不执行。'})
        assert response.status_code == 200

        created = client.post('/daily-chat/handoffs', json={
            'handoff_type': 'confirmed_candidate',
            'goal': '整理方案',
            'confirmed_requirements': ['只写需求文档'],
            'open_questions': ['写入哪个版本'],
            'context_refs': ['daily_message:1'],
            'excluded_content': ['未确认的候选方案'],
        })
        assert created.status_code == 201
        item = created.json()
        assert item['status'] == 'draft'
        assert item['target_task_id'] is None
        assert item['confirmed_requirements'] == ['只写需求文档']

        listed = client.get('/daily-chat/handoffs').json()['items']
        assert listed[0]['id'] == item['id']

        confirmed = client.post(f"/daily-chat/handoffs/{item['id']}",
                                json={'status': 'confirmed'})
        assert confirmed.status_code == 200
        assert confirmed.json()['status'] == 'confirmed'
