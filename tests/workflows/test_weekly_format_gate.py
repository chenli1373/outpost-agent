import json

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from test_v1 import AUTH, wait_status


VALID = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
         '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n核对记录。\n\n## 风险\n\n## 下一步\n')
INVALID = VALID.replace('### 完成核对', '**完成核对**')


@pytest.mark.parametrize('fixed', [True, False])
@pytest.mark.parametrize('pause_before_revision', [True, False])
def test_weekly_format_gate_preserves_model_verdict_and_revision_budget(tmp_path, fixed, pause_before_revision):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    stages = []

    async def runner(prompt):
        if '你是独立审查 Agent' in prompt:
            stages.append('review')
            return '{"verdict":"pass","findings":[]}'
        if '仅修订草稿一次' in prompt:
            stages.append('revision')
            assert '程序格式检查' in prompt
            assert '本周进展须按工作事项使用三级标题。' in prompt
            assert '"verdict": "pass"' in prompt
            return VALID if fixed else INVALID
        stages.append('execution')
        return INVALID

    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        policy = {'enabled': True, 'reviewed_and_authorized': True,
                  'daily_model_limit': 2 if pause_before_revision else 4}
        client.put('/inbox/policy?source=weekly', json=policy).raise_for_status()
        (weekly / 'source.md').write_text('本周完成核对记录。')
        if pause_before_revision:
            paused = wait_status(client, 1, 'budget_paused')
            assert json.loads(paused['review_resume'])['stage'] == 'Revision'
            assert json.loads(paused['review'])['verdict'] == 'pass'
            assert paused['usage']['attempted_dispatches'] == 2
            client.put('/inbox/policy?source=weekly', json={**policy, 'daily_model_limit': 4}).raise_for_status()
            client.post('/tickets/1/queue?source=weekly').raise_for_status()
        ticket = wait_status(client, 1, 'ready' if fixed else 'needs_review')
        assert ticket['usage']['attempted_dispatches'] == 4
        assert stages == ['execution', 'review', 'revision', 'review']
        assert json.loads(ticket['review']) == {'verdict': 'pass', 'findings': []}
        assert any('程序格式检查' in (event['detail'] or '') for event in ticket['events'])
        if not fixed:
            assert ticket['error'] == '周报格式检查未通过：本周进展须按工作事项使用三级标题。'
        assert ticket['revision'] == (VALID if fixed else INVALID)
