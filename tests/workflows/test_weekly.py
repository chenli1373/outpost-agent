import asyncio
from hashlib import sha256

import pytest

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.skills.registry import BASELINE, WEEKLY
from personal_ai.workflows.weekly import CHECKS
from personal_ai.workflows.weekly.revision import validation_contract
from test_v1 import AUTH, ENABLE, wait_status


AUTHORIZE_WEEKLY = {'enabled': True, 'reviewed_and_authorized': True}
REVIEW_PASS = '{"verdict":"pass","findings":[]}'
VALID_WEEKLY_DRAFT = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
                      '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')


def freeze_validation_state(state, baseline, feedback):
    """构造已完成规划和候选审查的恢复夹具，不代替生产状态迁移。"""
    from copy import deepcopy
    from personal_ai.workflows.weekly.validation_plan import compile_validation_plan, validation_input_digest

    if 'validation_cases' not in state:
        return state
    assertions = [dict(case, condition=case.get('condition', '核对反馈'),
                       delivery=case.get('delivery', '草稿')) for case in deepcopy(state['validation_cases'])]
    for case in assertions:
        case['sources'] = [{'source': 'feedback', 'feedback_index': index, 'quote': text.strip()[:200]}
                           for index, text in enumerate(feedback)]
    state['validation_plan'] = {'inputs_sha256': validation_input_digest(baseline, feedback, CHECKS),
                                'assertions': assertions}
    state['validation_cases'] = compile_validation_plan(assertions)
    if 'candidate' in state:
        state['reviewed_candidate_digest'] = sha256(state['candidate'].encode()).hexdigest()
    return state


def validation_reply(prompt, response, **kwargs):
    """给规划流程夹具关联输入引用，不测试引用的语义适用性。"""
    import json
    from copy import deepcopy

    if '验收规划 Agent' in prompt and isinstance(response, dict) and response.get('verdict') == 'pass':
        response = deepcopy(response)
        payload = json.loads(prompt.splitlines()[-1])
        for case in response.get('validation_cases', ()):
            case['sources'] = [key for key, item in payload['reference_catalog'].items()
                               if item['source'] == 'feedback']
    return json.dumps(response, **kwargs)


def coverage_or_no_change(prompt):
    """仅供状态机工程测试，不评价真实覆盖关系。"""
    import json

    if '验收规划 Agent' in prompt:
        return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
            {'name': '草稿', 'condition': '核对用户明确反馈', 'delivery': '草稿'}]})
    if '独立的 Skill 覆盖核查 Agent' not in prompt:
        return '{"no_change":"covered_by_baseline"}'
    data = json.loads(prompt.splitlines()[-1])
    return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'coverage': [
        {'feedback_index': index, 'quote': data['baseline'].splitlines()[0], 'explanation': '测试引用'}
        for index in range(len(data['feedback']))]})


def review_evidence_reply(prompt, response):
    """为流程测试的响应提供当前输入引用；不用于真实模型验收。"""
    import json

    if response.get('findings'):
        documents = json.loads(prompt.strip().splitlines()[-1])['evidence_sources']
        def citation(source):
            rows = documents[source]['lines']
            if isinstance(rows, str):
                rows = [{'line': int(number), 'text': text}
                        for number, text in (line.split('\t', 1) for line in rows.split('\n'))]
            row = next(row for row in rows if row['text'].strip())
            line, text = row['line'], row['text']
            return {'source': source, 'sha256': documents[source]['sha256'],
                    'start_line': line, 'end_line': line, 'quote': text}
        response = dict(response, evidence=[
            {'finding_index': index, 'kind': 'statement', 'draft': citation('draft'), 'basis': citation('rules')}
            for index, _ in enumerate(response['findings'])])
    return validation_reply(prompt, response, ensure_ascii=False)


def test_weekly_priority_rule_covers_risk_and_next_step_in_execution_and_fact_checks():
    from personal_ai.workflows.weekly.revision import FACT_CHECKS

    scope = '风险表和下一步均采用以下优先级规则'
    for checks in (CHECKS, FACT_CHECKS):
        assert scope in checks
        assert '原记录明确给出优先级时保留原值' in checks
        assert '这是报告排序建议' in checks
        assert '比较各项已记录的紧迫性、受阻依赖及后果后再分级' in checks
        assert '可以有多个事项同档' in checks


def test_recent_weekly_revisions_include_active_status_and_only_project_metadata(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.skills.auto_revision import AutoRevisions

    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    AutoRevisions(store)
    with TestClient(create_app(tmp_path, research, 'test-token', weekly_inbox=weekly), headers=AUTH) as client:
        with store.session() as db:
            db.executemany("""INSERT INTO skill_auto_revisions
                (id,scope,project,skill,parent,model,feedback,status,checkpoint) VALUES (?,?,?,?,?,?,?,?,?)""", [
                (1, str(weekly), '项目甲', WEEKLY, WEEKLY, 'test', '["私有反馈"]', 'running',
                 '{"stage":"Skill candidate","samples":{"草稿":"私有正文"}}'),
                (2, str(weekly), '项目乙', WEEKLY, WEEKLY, 'test', '["其他项目"]', 'queued', '{}'),
                (3, str(research), '项目甲', WEEKLY, WEEKLY, 'test', '["其他来源"]', 'queued', '{}'),
                (4, str(weekly), '项目甲', WEEKLY, WEEKLY, 'test', '["历史反馈"]', 'failed',
                 '{"repairs":3,"validation_cases":[{"name":"草稿"},{"name":"正式稿"}],'
                 '"verified":["草稿"],"samples":{"草稿":"私有样稿"}}'),
            ])
        call = store.start_call('skill_auto_revision', 1, 1, '', 'test', 'Skill candidate')
        store.finish_call(call, 'completed', 37, 0)
        route = '/skills/auto-revisions'
        response = client.get(route, params={'source': 'weekly', 'project_key': '项目甲'}).raise_for_status()
        history, running = response.json()
        assert (history['id'], history['status']) == (4, 'failed')
        assert (running['id'], running['status'], running['stage']) == (1, 'running', 'Skill candidate')
        assert running['usage']['reported_tokens'] == 37
        assert '私有' not in response.text and 'calls' not in running['usage']
        queued, = client.get(route, params={'source': 'weekly', 'project_key': '项目乙'}).raise_for_status().json()
        assert (queued['id'], queued['status']) == (2, 'queued')
        assert client.get(route, params={'source': 'weekly', 'project_key': '项目丙'}).raise_for_status().json() == []
        with store.session() as db:
            store.add_dispatch_budget(db, 'skill_auto_revision', 1, 2)
        detail_route = f'{route}/1'
        detail = client.get(detail_route, params={'source': 'weekly'}).raise_for_status().json()
        assert (detail['id'], detail['status'], detail['active_version'], detail['extra_calls']) == (1, 'running', WEEKLY, 2)
        assert detail['usage'] == running['usage']
        assert {'feedback', 'checkpoint', 'model_plan', 'scope'}.isdisjoint(detail)
        assert detail['repair_rounds'] == {'used': 0, 'limit': 3}
        assert detail['validation_progress'] == {'verified': 0, 'total': 0}
        failed = client.get(f'{route}/4', params={'source': 'weekly'}).raise_for_status()
        assert failed.json()['repair_rounds'] == {'used': 3, 'limit': 3}
        assert failed.json()['validation_progress'] == {'verified': 1, 'total': 2}
        assert '私有样稿' not in failed.text
        exported = client.get(f'{route}/4/artifacts', params={'source': 'weekly'}).raise_for_status().json()
        assert exported['artifacts']['samples'] == {'草稿': '私有样稿'}
        assert exported['artifacts']['feedback'] == ['历史反馈']
        assert exported['artifacts']['candidate'] is None
        assert 'completed_call' not in exported['artifacts']
        assert client.get(f'{route}/4/artifacts').status_code == 404
        attention = client.get('/attention?source=weekly').raise_for_status().json()
        notice, = [item for item in attention if item.get('revision_id') == 4]
        assert notice['repair_rounds'] == failed.json()['repair_rounds']
        assert notice['validation_progress'] == failed.json()['validation_progress']
        assert client.get(detail_route).status_code == 404
        assert client.get(f'{route}/300', params={'source': 'weekly'}).status_code == 404
        with store.session() as db:
            assert db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0] == 1


def test_weekly_uses_separate_authorization_skill_and_review(tmp_path):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    calls = []
    unblock = asyncio.Event()

    async def runner(prompt):
        calls.append(prompt)
        if '你是独立审查 Agent' in prompt:
            return REVIEW_PASS
        if 'Withdraw before review' in prompt:
            await unblock.wait()
        return VALID_WEEKLY_DRAFT

    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        assert client.put('/inbox/policy?source=weekly', json=ENABLE).status_code == 409
        original = weekly / 'observed.md'
        original.write_text('Approved weekly sample; owner unknown')
        wait_status(client, 1, 'observed')
        assert client.post('/tickets/1/queue').status_code == 409
        assert calls == []
        status = client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY).raise_for_status().json()
        assert status['enabled'] and status['backlog'] == [1]
        assert client.get('/skills?source=weekly').json()['active'] == WEEKLY
        assert client.get('/skills').json()['active'] == BASELINE
        assert client.post(f'/skills/{BASELINE}/rollback?source=weekly').status_code == 409

        client.post('/tickets/1/queue').raise_for_status()
        ticket = wait_status(client, 1, 'ready')
        assert ticket['skill_version'] == WEEKLY
        assert '合成周报流程' in calls[0]
        frozen_skill = client.get(f'/skills/{WEEKLY}?source=weekly').raise_for_status().json()['markdown']
        assert frozen_skill in calls[0]
        assert 'evidence_sources' in calls[1]
        assert sha256(original.read_text().encode()).hexdigest() in calls[1]
        assert '严格按以下顺序写作' in calls[1]
        assert '项目状态' in calls[1]
        assert '风险、优先级、影响' in calls[1]
        assert '摘要使用 Markdown 短横线列表' in calls[1]
        for prompt in calls[:2]:
            assert '（P0）' in prompt and '括号内只写优先级值' in prompt
            assert '缺少依据时省略该行动或验收细节' in prompt
            assert '原文没有任何计划或待办时，「下一步」只保留标题' in prompt
            assert '不同操作的触发条件、结果和副作用分别核对' in prompt
            assert '原文仅提出排查方向、候选修复或条件性验证时，保持相应限定' in prompt
            assert '按原始记录中的项目名称或编号逐项核对状态和风险' in prompt
            assert '缺少优先级、负责人等管理信息本身不构成风险或影响' in prompt
        assert '防御性说明' in calls[1]
        assert original.read_text() == 'Approved weekly sample; owner unknown'
        client.post('/tickets/1/feedback', json={'decision': 'accept', 'reason': 'Checked the records'}).raise_for_status()

        (weekly / 'flight.md').write_text('Withdraw before review')
        wait_status(client, 2, 'running')
        assert client.post('/inbox/pause?source=weekly').json()['authorized']
        (weekly / 'paused.md').write_text('Backlog while paused')
        wait_status(client, 3, 'observed')
        assert client.put('/inbox/policy?source=weekly', json={'enabled': False}).json()['authorized'] is False
        resumed = client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY).raise_for_status().json()
        assert resumed['backlog'] == [3]
        client.portal.call(unblock.set)
        interrupted = wait_status(client, 2, 'failed')
        assert interrupted['draft'] and 'authorization was withdrawn' in interrupted['error']
        assert not any('独立审查 Agent' in call and 'Withdraw before review' in call for call in calls)
        assert client.get('/inbox').json()['authorized']
        assert not any('Backlog while paused' in call for call in calls)


def test_weekly_scans_nested_markdown_without_touching_source(tmp_path):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    nested = weekly / '02-Qube-Next' / '01-工作记录'
    nested.mkdir(parents=True)
    source = nested / '2026-11-11-progress.md'
    source.write_text('Nested project progress')
    hidden = nested / '.archive'
    hidden.mkdir()
    (hidden / 'progress.md').write_text('Hidden archive must stay out of the inbox')

    async def runner(prompt):
        return REVIEW_PASS if '独立审查 Agent' in prompt else VALID_WEEKLY_DRAFT

    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        client.put('/inbox/policy?source=weekly',
                   json=AUTHORIZE_WEEKLY | {'daily_model_limit': 30}).raise_for_status()
        wait_status(client, 1, 'observed')
        client.post('/tickets/1/queue').raise_for_status()
        ticket = wait_status(client, 1, 'ready')
        assert ticket['source'] == str(source)
        assert ticket['input'] == 'Nested project progress'
        assert source.read_text() == 'Nested project progress'
        tickets = client.get('/tickets').raise_for_status().json()
        assert [item['source'] for item in tickets] == [str(source)]


def test_automatic_daily_limit_is_shared_and_manual_queue_remains_available(tmp_path):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return REVIEW_PASS if '独立审查 Agent' in prompt else (
            'A draft' if 'Automatic research packet' in prompt else VALID_WEEKLY_DRAFT)

    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        assert client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY).status_code == 409
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 1}).raise_for_status()
        client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY).raise_for_status()
        client.post('/inbox/pause?source=weekly').raise_for_status()
        (weekly / 'manual.md').write_text('Packet to queue explicitly')
        wait_status(client, 1, 'observed')
        client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY).raise_for_status()
        (research / 'auto.md').write_text('Automatic research packet')
        assert wait_status(client, 2, 'budget_paused')['draft'] == 'A draft'
        (weekly / 'auto.md').write_text('Automatic weekly packet')
        wait_status(client, 3, 'queued')
        assert len(calls) == 1
        client.post('/tickets/1/queue').raise_for_status()
        wait_status(client, 1, 'ready')
        assert wait_status(client, 3, 'queued')['attempts'] == 0
        assert len(calls) == 3
        usage = client.get('/inbox?source=weekly').json()['automatic_usage']
        assert usage['used'] == usage['limit'] == 1


@pytest.mark.parametrize('review_outcome', ['published', 'failed', 'waiting', 'no_change', 'unclear_feedback'])
def test_weekly_skill_feedback_respects_review_gate(tmp_path, review_outcome):
    import json
    from time import monotonic, sleep

    from personal_ai.persistence.database import Store
    from personal_ai.skills.registry import SkillVersions

    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    packet = '本周完成材料核对。资料不齐可能影响交付。'
    store = Store(tmp_path / 'tickets.sqlite3')
    store.configure_inbox(weekly, "weekly")
    store.ingest(str(weekly / 'sample.md'), 'weekly-source', packet, WEEKLY)
    store.change(1, 'observed', 'running', draft='已审的周报')
    store.change(1, 'running', 'ready')
    store.change(1, 'ready', 'accepted', feedback='确认原始记录')
    calls = []
    sample = ('## 摘要\n\n- 完成材料核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n| 风险 | 优先级 | 影响 |\n'
              '| --- | --- | --- |\n| 资料不齐 | P1 | 影响交付 |\n\n## 下一步\n')

    async def runner(prompt):
        calls.append(prompt)
        if '独立的 Skill 覆盖核查 Agent' in prompt:
            return coverage_or_no_change(prompt)
        if '独立的经验 Agent' in prompt:
            if review_outcome == 'no_change':
                return coverage_or_no_change(prompt)
            if review_outcome == 'unclear_feedback':
                return '{"no_change":"insufficient_skill_evidence"}'
            return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写工作结果。'})
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要优先写工作结果', 'delivery': '草稿'},
            ]})
        if '独立审查 Agent' in prompt:
            if review_outcome == 'waiting':
                return review_evidence_reply(prompt, {'verdict': 'missing_evidence', 'findings': ['材料缺少可验证记录。']})
            if review_outcome == 'failed' or sum('独立审查 Agent' in item for item in calls) == 1:
                return review_evidence_reply(prompt, {'verdict': 'revise', 'repair_target': 'sample', 'findings': ['复核材料核对结果。']})
            return REVIEW_PASS
        return sample

    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY | {'daily_model_limit': 30}).raise_for_status()
        params = {'source': 'weekly', 'project_key': '测试项目'}
        policy, revisions = '/skills/auto-revision-policy', '/skills/auto-revisions'
        feedback = {'feedback': '以后摘要优先写工作结果。', 'ticket': 1}
        assert client.post(revisions, params=params, json=feedback).status_code == 409
        client.put(policy, params=params, json={'enabled': True}).raise_for_status()
        job = client.post(revisions, params=params, json=feedback).raise_for_status().json()
        notices = []
        deadline = monotonic() + 5
        while monotonic() < deadline:
            notices = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                       if item['type'] == 'skill_auto_revision']
            if notices:
                break
            sleep(0.02)
        published, = notices
        assert published['status'] == ('waiting' if review_outcome == 'unclear_feedback' else review_outcome), published
        if review_outcome in ('waiting', 'unclear_feedback'):
            used = store.automatic_usage()['used']
            repeated = client.post(revisions, params=params, json=feedback).raise_for_status().json()
            assert repeated == {'id': job['id'], 'status': 'waiting', 'generation': job['generation']}
            assert store.automatic_usage()['used'] == used
        if review_outcome in ('no_change', 'unclear_feedback'):
            assert published['stage'] == ('Skill coverage review' if review_outcome == 'no_change' else 'Skill candidate')
            assert len(calls) == (3 if review_outcome == 'no_change' else 2)
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] is None
            action = f'{revisions}/{job["id"]}/'
            if review_outcome == 'no_change':
                assert published['reason'] == 'covered_by_baseline'
                client.post(action + 'acknowledge?source=weekly').raise_for_status()
                assert not any(item.get('revision_id') == job['id'] for item in client.get('/attention?source=weekly').json())
            else:
                assert '请补充具体规则' in published['reason']
                assert client.post(action + 'resume?source=weekly').status_code == 409
            return
        if review_outcome != 'published':
            expected = '材料缺少可验证记录。' if review_outcome == 'waiting' else '复核材料核对结果。'
            assert published['reason'] == expected
            assert published['stage'] == 'Weekly validation review'
            assert len(calls) == (5 if review_outcome == 'waiting' else 11)
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] is None
            return
        assert published['samples'] == {'草稿': sample}
        with store.session() as db:
            checkpoint = json.loads(db.execute('SELECT checkpoint FROM skill_auto_revisions WHERE id=?',
                                               (job['id'],)).fetchone()[0])
        assert checkpoint['history'][0]['stage'] == 'Weekly validation review'
        assert checkpoint['history'][0]['case'] == '草稿'
        assert checkpoint['history'][0]['repair_target'] == 'sample'
        assert checkpoint['sample_reviews']['草稿'] == {'verdict': 'pass', 'findings': []}
        assert '优先写工作结果' in published['diff']
        assert len(calls) == 7 and packet not in calls[0] and packet in calls[3]
        assert '上一轮诊断' in calls[5] and '复核材料核对结果' in calls[5]
        saved = SkillVersions(store, WEEKLY)
        with store.session() as db:
            saved.require_approved(db, str(weekly), published['version'], sha256('测试项目'.encode()).hexdigest())
        assert client.get('/skills/project-binding', params=params).json()['skill_version'] == published['version']
        assert client.get('/skills/project-binding', params=params | {'project_key': '其他项目'}).json()['skill_version'] is None
        detail_url = f'{revisions}/{job["id"]}?source=weekly'
        before = client.get(detail_url).raise_for_status().json()
        assert before['active_version'] == before['published_version'] == published['version']
        assert not before['acknowledged']
        for repeated in (feedback, {'feedback': feedback['feedback']}):
            receipt = client.post(revisions, params=params, json=repeated).raise_for_status().json()
            assert receipt == {'id': job['id'], 'status': 'published', 'generation': job['generation']}
        assert len(calls) == 7
        binding_url = '/skills/project-binding?source=weekly'
        rollback_url = f'{revisions}/{job["id"]}/rollback?source=weekly'
        binding = {'project_key': params['project_key'], 'skill_version': WEEKLY}
        client.put(binding_url, json=binding).raise_for_status()
        historical, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                       if item.get('revision_id') == job['id']]
        assert 'rollback' not in historical
        assert all(historical[key] == published[key] for key in ('version', 'diff', 'samples'))
        rejected = client.post(rollback_url)
        assert rejected.status_code == 409
        assert historical['rollback_blocker'] == rejected.json()['detail']
        diagnosis = client.get(f'{revisions}/{job["id"]}/diagnose?source=weekly').raise_for_status().json()
        assert 'last_rollback' not in diagnosis
        client.put(binding_url, json=binding | {'skill_version': published['version']}).raise_for_status()
        active, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                   if item.get('revision_id') == job['id']]
        assert active['rollback'] == f'--source weekly rollback-skill-revision {job["id"]}'
        result = client.post(rollback_url).raise_for_status().json()
        assert result['version'] == WEEKLY
        after = client.get(detail_url).raise_for_status().json()
        assert after['active_version'] == WEEKLY and after['published_version'] == published['version']
        assert after['acknowledged'] and after['usage'] == before['usage']
        assert client.get('/skills/project-binding', params=params).json()['skill_version'] == WEEKLY
        assert store.get(1)['skill_version'] == WEEKLY
        reapplied = client.post(revisions, params=params, json=feedback).raise_for_status().json()
        assert reapplied['id'] != job['id'] and reapplied['status'] == 'queued'


def test_weekly_attention_hides_rollback_when_previous_version_loses_memory_dependency(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.skills.auto_revision import AutoRevisions
    from personal_ai.skills.registry import SkillVersions

    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    scope, project = str(weekly), '测试项目'
    store = Store(tmp_path / 'tickets.sqlite3')
    with TestClient(create_app(tmp_path, research, 'test-token', weekly_inbox=weekly), headers=AUTH) as client:
        skills, revisions, memory = SkillVersions(store, WEEKLY), AutoRevisions(store), Memory(store)
        store.set_auto(scope, True, daily_limit=30)
        store.ingest(str(weekly / 'sample.md'), 'weekly-source', '已验收材料', WEEKLY)
        store.change(1, 'observed', 'running', draft='周报')
        store.change(1, 'running', 'ready')
        store.change(1, 'ready', 'accepted', feedback='通过')
        revisions.configure(scope, project, WEEKLY, True)
        verified = {'verified': ['草稿'], 'validation_cases': [{'name': '草稿'}], 'samples': {'草稿': '一份样稿'},
                    'sample_reviews': {'草稿': {'verdict': 'pass', 'findings': []}}}
        revisions.enqueue(skills, scope, project, 'test', '以后摘要分点。', 1)
        original_job = revisions.claim(scope, 'test')
        parent = revisions.publish(skills, original_job,
                                   freeze_validation_state(verified | {'candidate': '# 周报\n\n摘要分点。'}, skills.get(original_job['parent'])['markdown'], original_job['feedback']), '已验收材料')
        memory_id = memory.remember(MemoryValue(key='weekly-summary', text='优先写结果', scope=scope, kind='user'))
        with store.session() as db:
            db.execute('INSERT INTO skill_memory_dependencies VALUES (?,?)', (parent, memory_id))
        revisions.enqueue(skills, scope, project, 'test', '以后摘要最多三点。', 1)
        job = revisions.claim(scope, 'test')
        published = revisions.publish(skills, job, freeze_validation_state(verified | {'candidate': '# 周报\n\n摘要最多三点。'}, skills.get(job['parent'])['markdown'], job['feedback']), '已验收材料')
        notice, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                   if item.get('revision_id') == job['id']]
        assert 'rollback' in notice

        client.post(f'/memories/{memory_id}/disable').raise_for_status()
        blocked, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                    if item.get('revision_id') == job['id']]
        assert 'rollback' not in blocked
        assert blocked['version'] == published and blocked['samples'] == notice['samples']
        response = client.post(f'/skills/auto-revisions/{job["id"]}/rollback?source=weekly')
        assert response.status_code == 409
        assert blocked['rollback_blocker'] == response.json()['detail']
        assert skills.project_binding(scope, project) == published


def test_weekly_revision_invalidates_inflight_feedback_and_authorization(tmp_path):
    import pytest

    from personal_ai.persistence.database import StateConflict, Store
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.auto_revision import AutoRevisions
    from personal_ai.skills.registry import SkillVersions

    scope, project = str(tmp_path / 'weekly'), '甲项目'
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    store.configure_inbox(scope, 'weekly')
    store.set_auto(scope, True, daily_limit=30)
    skills = SkillVersions(store, WEEKLY)
    revisions = AutoRevisions(store)
    store.ingest(f'{scope}/a.md', 'weekly-source', '真实材料占位', WEEKLY)
    store.change(1, 'observed', 'running', draft='周报')
    store.change(1, 'running', 'ready')
    store.change(1, 'ready', 'accepted', feedback='通过')
    revisions.configure(scope, project, WEEKLY, True)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要使用三点', 1)
    first = revisions.claim(scope, 'test')
    latest = revisions.enqueue(skills, scope, project, 'test', '以后摘要最多两点', None)
    assert queued['id'] == latest['id'] and latest['generation'] == first['generation'] + 1
    assert latest['feedback'] == ['以后摘要使用三点', '以后摘要最多两点']
    revisions.save(first, {'candidate': '已失效的旧候选'})
    with store.session() as db:
        assert revisions.read(db, first['id'])['checkpoint'] == latest['checkpoint']
    with pytest.raises(StateConflict, match='反馈或修订状态已变化'):
        revisions.publish(skills, first, freeze_validation_state({'candidate': '旧候选'}, skills.get(first['parent'])['markdown'], first['feedback']), '真实材料占位')
    second = revisions.claim(scope, 'test')
    with pytest.raises(StateConflict, match='全部样稿条件'):
        revisions.publish(skills, second, freeze_validation_state({
            'candidate': '候选', 'validation_cases': [{'name': '草稿'}, {'name': '正式稿'}], 'verified': ['草稿'],
        }, skills.get(second['parent'])['markdown'], second['feedback']), '真实材料占位')
    revisions.save(second, {'clarification_required': True}, status='waiting', diagnostic='需要确认摘要的适用条件')
    with pytest.raises(StateConflict, match='澄清后的长期反馈'):
        revisions.resume(skills, scope, second['id'])
    clarified = revisions.enqueue(skills, scope, project, 'test', '汇报版最多两点，组内版可以三点', 1)
    assert clarified['id'] == second['id'] and clarified['feedback'][-1].startswith('汇报版')
    assert {k: v for k, v in clarified['checkpoint'].items() if k != 'decision_history'} == queued['checkpoint']
    assert clarified['checkpoint']['decision_history'][-1]['checkpoint']['clarification_required'] is True
    second = revisions.claim(scope, 'test')
    revisions.configure(scope, project, WEEKLY, False)
    with pytest.raises(StateConflict, match='反馈或修订状态已变化'):
        revisions.publish(skills, second, freeze_validation_state({'candidate': '候选'}, skills.get(second['parent'])['markdown'], second['feedback']), '真实材料占位')
    assert skills.project_binding(scope, project) is None
    assert revisions.attention(skills, scope)[0]['diagnostic'] == 'authorization_changed'
    revisions.configure(scope, project, WEEKLY, True)
    revisions.resume(skills, scope, second['id'])
    resumed = revisions.claim(scope, 'test')
    revisions.save(resumed, {'candidate': '恢复后的候选'})
    revisions.save(second, {'candidate': '撤权前的候选'}, status='failed')
    with store.session() as db:
        saved = revisions.read(db, resumed['id'])
    assert saved['status'] == 'running' and saved['checkpoint'] == {'candidate': '恢复后的候选'}


@pytest.mark.parametrize('outer_pipes', [False, True])
def test_weekly_revision_verifies_draft_and_final_conditions_separately(outer_pipes):
    import json

    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    baseline = '# 周报\n\n草稿与正式稿均标注依据。'
    sample = ('## 摘要\n\n- 完成材料核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')
    final_sample = sample.replace('### 完成核对', '### 完成核对\n\n```text\n来源：应用日志字段\n```')
    state, prompts = {}, []

    async def call(stage, prompt):
        prompts.append((stage, prompt))
        if stage == 'Skill candidate':
            return validation_reply(prompt, {'original': '草稿与正式稿均标注依据。', 'replacement': '草稿可标注依据，正式稿移除核验标注。'})
        if stage in ('Skill consistency review', 'Skill validation plan'):
            if '上一轮返回未通过格式校验' not in prompt and '上一轮计划响应无效' not in prompt:
                return REVIEW_PASS
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '生成草稿，可写核验标注。', 'delivery': '草稿'},
                {'name': '交付版', 'condition': '生成正式稿，移除核验标注。', 'delivery': '正式稿'},
            ]})
        if stage == 'Weekly validation draft':
            return (final_sample if json.loads(prompt.splitlines()[-1])['交付阶段'] == '正式稿'
                    else sample.replace('### 完成核对', '### 完成核对\n\n（依据：原始记录）'))
        return REVIEW_PASS

    result = asyncio.run(validate_weekly_revision(call, baseline, ['正式稿移除核验标注。'], '样稿材料', state,
                                                  lambda _: None, candidate_budget=None, review_budget=None))
    assert result == ('pass', [])
    assert state['verified'] == ['草稿', '交付版']
    assert '依据：原始记录' in state['samples']['草稿']
    assert state['samples']['交付版'] == final_sample
    reviews = [prompt for stage, prompt in prompts if stage == 'Weekly validation review']
    assert len(reviews) == 2
    assert all('Skill 候选' in prompt and '样稿材料' in prompt for prompt in reviews)
    assert all('原记录未写验收标准时，省略该细节即符合要求' in prompt for prompt in reviews)
    assert all('`### 工作事项`' not in prompt for stage, prompt in prompts if stage == 'Weekly validation draft')
    for stage, prompt in prompts:
        if stage == 'Weekly validation review':
            assert '原记录明确给出优先级时保留原值' in prompt
            assert '允许根据材料中的紧迫性、阻塞关系和影响判断建议优先级' in prompt
    assert all('不得仅因原文没有 P0/P1/P2 就判定缺少证据' in prompt
               for prompt in reviews)
    assert '草稿可以增加依据列' in reviews[0]
    assert '草稿可以增加依据列' not in reviews[1]
    # The deterministic check must also catch a source column in a formal report.
    state['verified'] = ['草稿']
    source_table = '| 项目 | 状态 | 依据 |\n| --- | --- | --- |\n| 核对 | 完成 | 原始记录 |'
    if not outer_pipes:
        source_table = '\n'.join(row.strip('| ') for row in source_table.splitlines())
    invalid_samples = (
        final_sample.replace('| 项目 | 状态 |\n| --- | --- |\n| 核对 | 完成 |', source_table),
        final_sample.replace('### 完成核对', '### 完成核对\n\n（依据：原始记录）'),
        final_sample.replace('### 完成核对', '### 完成核对\n\n**依据**：原始记录'),
    )
    for invalid in invalid_samples:
        state['samples']['交付版'] = invalid
        result = asyncio.run(validate_weekly_revision(call, baseline, ['正式稿移除核验标注。'], '样稿材料', state,
                                                      lambda _: None, candidate_budget=None, review_budget=None))
        assert result == ('redraft', ['正式稿移除面向核验的来源标注。'])
        assert state['redraft_case'] == '交付版' and state['verified'] == ['草稿']
    assert sum(stage == 'Weekly validation review' for stage, _ in prompts) == 2



def test_weekly_revision_checks_confirmed_changed_heading_and_table_columns():
    from personal_ai.agents.experience import SkillSampleSection
    from personal_ai.workflows.weekly.revision import format_findings

    layout = [section.model_dump() for section in (
        SkillSampleSection(heading='项目概况', structure='表格', columns=['事项', '结果']),
        SkillSampleSection(heading='行动安排', structure='编号列表'),
    )]
    sample = '## 项目概况\n\n| 事项 | 结果 |\n| --- | --- |\n| 核对 | 完成 |\n\n## 行动安排\n\n1. 补齐记录\n'
    assert format_findings(sample, layout) == []
    assert format_findings(sample.replace('项目概况', '项目状态'), layout)
    assert format_findings(sample.replace('| 事项 | 结果 |', '| 结果 | 事项 |'), layout)
    assert format_findings(sample.replace('1. 补齐记录', '- 补齐记录'), layout)


@pytest.mark.parametrize('with_origin', [False, True])
def test_weekly_revision_freezes_task_model_and_dispatches_each_role(tmp_path, monkeypatch, with_origin):
    from time import monotonic, sleep

    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.persistence.database import Store
    from personal_ai.runtime import RuntimeStore
    from personal_ai.runtime.context.limits import ContextBudget
    from personal_ai.skills.auto_revision import AutoRevisions

    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    monkeypatch.setenv('FIXTURE_API_KEY', 'fixture-key')
    defaults = {'endpoint': 'fixture', 'base_url': 'http://127.0.0.1:1/v1', 'protocol': 'openai-completions',
                'credential_env': 'FIXTURE_API_KEY', 'context_window': 8000, 'max_output_tokens': 1000}
    catalog = ModelCatalog.model_validate({'default': 'default', 'models': {
        name: defaults | {'model': name} for name in ('default', 'task', 'candidate', 'review')
    }})
    runner = catalog.runner(tmp_path, 'default', workspace=None)
    store = Store(tmp_path / 'tickets.sqlite3')
    store.configure_inbox(weekly, 'weekly')
    store.ingest(str(weekly / 'sample.md'), 'sample-digest', '验证材料', WEEKLY)
    store.change(1, 'observed', 'running', draft='周报')
    store.change(1, 'running', 'ready')
    store.change(1, 'ready', 'accepted', feedback='通过')
    runtime = RuntimeStore(store)
    task = runtime.create_task('周报', project_key='项目甲', skill_scope='weekly',
                               model_selection=catalog.selection('task'), observation_scope=str(weekly) if with_origin else None)
    session = runtime.create_session(task)
    from personal_ai.domain.session import Message
    runtime.append_message(session, Message(role='user', content='原任务私密输入'))
    runtime.complete_reply(task, session, '稿件', turn_detail={})
    calls = []
    review_thinking = 'low'

    async def budget(self):
        thinking = review_thinking if self.model == 'review' else 'low'
        return ContextBudget({'candidate': 8000, 'review': 9000, 'task': 16000}[self.model], 1000, thinking)

    async def run(self, prompt, on_dispatch=None):
        assert self.expected_thinking_level == 'low'
        on_dispatch()
        calls.append((self.model, prompt))
        return WorkerResult(text='结果')

    sample_prompt = '验证材料' * 600

    async def validate(call, _baseline, _feedback, _packet, checkpoint, _save, *, candidate_budget, review_budget, runtime_origin=None):
        assert bool(runtime_origin) == with_origin
        if with_origin:
            assert runtime_origin['content'] == '稿件'
            assert runtime_origin['artifact_id'] == runtime.artifacts(task)[0]['id']
        assert candidate_budget == ContextBudget(8000, 1000, 'low')
        assert review_budget == ContextBudget(9000, 1000, 'low')
        await call('Skill candidate', 'Skill candidate')
        await call('Skill consistency review', 'Skill consistency review')
        checkpoint['validation_cases'] = [{'name': '样稿'}]
        await call('Weekly validation draft', sample_prompt)
        checkpoint['sample_review_case'] = '样稿'
        await call('Weekly validation review', 'Weekly validation review')
        return 'missing_evidence', ['fixture']

    monkeypatch.setattr(PiRunner, 'budget', budget)
    monkeypatch.setattr(PiRunner, 'run', run)
    monkeypatch.setattr('personal_ai.application.skill_revision_service.validate_weekly_revision', validate)
    identity = f'{runner.provider}/{runner.model}'
    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.02, model_id=identity,
                               weekly_inbox=weekly, model_catalog=catalog), headers=AUTH) as client:
        client.put('/inbox/policy?source=weekly', json=AUTHORIZE_WEEKLY | {'daily_model_limit': 20}).raise_for_status()
        params = {'source': 'weekly', 'project_key': '项目甲'}
        policy = '/skills/auto-revision-policy'
        revisions = '/skills/auto-revisions'
        models = {'candidate': 'candidate', 'review': 'review'}
        client.put(policy, params=params, json={'enabled': True, 'models': models}).raise_for_status()
        feedback = {'feedback': '以后摘要优先写工作结果。', 'ticket': 1, 'task_id': task}
        if with_origin:
            feedback['artifact_id'] = runtime.artifacts(task)[0]['id']
            with monkeypatch.context() as patch:
                original_read = RuntimeStore.read_artifact
                patch.setattr(RuntimeStore, 'read_artifact', lambda self, task_id, artifact_id:
                              original_read(self, task_id, artifact_id) | {'kind': 'runtime_edit_snapshot'})
                assert client.post(revisions, params=params, json=feedback).status_code == 409
            assert client.post(revisions, params=params, json={'feedback': '要求', 'artifact_id': feedback['artifact_id']}).status_code == 409
            assert client.post(revisions, params=params, json=feedback | {'artifact_id': 99999}).status_code == 404
            with store.session() as db:
                db.execute('UPDATE runtime_tasks SET observation_scope=? WHERE id=?', (str(research), task))
            assert client.post(revisions, params=params, json=feedback).status_code == 409
            with store.session() as db:
                db.execute('UPDATE runtime_tasks SET observation_scope=? WHERE id=?', (str(weekly), task))
        assert client.post(revisions, params=params | {'project_key': '项目乙'}, json=feedback).status_code == 409
        number = client.post(revisions, params=params, json=feedback).raise_for_status().json()['id']
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with store.session() as db:
                job = AutoRevisions.read(db, number)
            if job['status'] == 'waiting':
                break
            sleep(0.02)
        assert job['status'] == 'waiting'
        assert calls == [('candidate', 'Skill candidate'), ('review', 'Skill consistency review'),
                         ('task', sample_prompt), ('review', 'Weekly validation review')]
        assert job['model_plan']['roles']['sample'] == catalog.selection('task')
        assert job['checkpoint']['model_budgets'] == {
            'candidate': [8000, 1000, 'low'], 'review': [9000, 1000, 'low'], 'sample': [16000, 1000, 'low'],
        }
        review_thinking = 'high'
        client.post(f'{revisions}/{number}/resume', params=params).raise_for_status()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with store.session() as db:
                job = AutoRevisions.read(db, number)
            if job['status'] == 'waiting':
                break
            sleep(0.02)
        assert job['diagnostic'] == '冻结的修订模型预算或推理级别已变化'
        assert job['checkpoint']['model_budgets']['review'] == [9000, 1000, 'low']
        assert len(calls) == 4
        review_thinking = 'low'
        client.post(f'{revisions}/{number}/resume', params=params).raise_for_status()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with store.session() as db:
                job = AutoRevisions.read(db, number)
            if job['status'] == 'waiting':
                break
            sleep(0.02)
        assert job['status'] == 'waiting' and job['diagnostic'] == 'dispatch_budget_exhausted'
        assert len(calls) == 5
        notice, = [item for item in client.get('/attention', params={'source': 'weekly'}).raise_for_status().json()
                   if item.get('revision_id') == number]
        assert notice['usage']['attempted_dispatches'] == 5
        assert notice['usage']['unreported_dispatches'] == 5
        assert notice['daily_budget']['used'] == 5
        assert notice['daily_budget']['limit'] == 20
        assert '--source weekly resume-skill-revision' in notice['action']
        assert '--extra-calls' in notice['action']
        assert 'calls' not in notice['usage']
        assert client.post(f'{revisions}/{number}/resume', params=params).status_code == 409
        client.post(f'{revisions}/{number}/resume', params=params | {'extra_calls': 4}).raise_for_status()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with store.session() as db:
                job = AutoRevisions.read(db, number)
            if job['status'] == 'waiting':
                break
            sleep(0.02)
        assert job['status'] == 'waiting' and job['diagnostic'] == 'fixture'
        assert len(calls) == 9
        client.put(policy, params=params, json={'models': {}}).raise_for_status()
        assert client.post(f'{revisions}/{number}/resume', params=params).status_code == 409


@pytest.fixture
def weekly_revision_context(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.auto_revision import AutoRevisions
    from personal_ai.skills.registry import SkillVersions

    scope, project = str(tmp_path / 'weekly'), '甲项目'
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    store.configure_inbox(scope, 'weekly')
    store.set_auto(scope, True, daily_limit=30)
    skills, revisions = SkillVersions(store, WEEKLY), AutoRevisions(store)
    for number in (1, 2):
        store.ingest(f'{scope}/{number}.md', f'weekly-{number}', f'已验收材料 {number}', WEEKLY)
        store.change(number, 'observed', 'running', draft='周报')
        store.change(number, 'running', 'ready')
        store.change(number, 'ready', 'accepted', feedback='通过')
    revisions.configure(scope, project, WEEKLY, True)
    return store, skills, revisions, scope, project


@pytest.mark.parametrize(('reason', 'output_status', 'reasoning_tokens'), [
    ('样稿审查结果格式无效（json_invalid）', None, None), ('output_limit', 'known', 0),
    ('output_limit', 'known', 4), ('output_limit', 'partial', 4), ('output_limit', 'unknown', None),
    ('timeout', None, None), ('provider_timeout', None, None), ('service_interrupted', None, None),
    ('provider_authentication', None, None), ('provider_connection', None, None),
    ('authorization_required_after_restore', None, None),
    ('provider_http_429', None, None), ('provider_http_503', None, None),
    ('provider_quota_exhausted', None, None),
    ('ContextLimit', None, None),
])
@pytest.mark.parametrize(('used', 'daily_limit', 'extra_calls', 'expected_error'), [
    (4, 10, 0, None),
    (4, 10, 1, '仅可为因预算等待的候选修订追加额度'),
    (5, 10, 0, '请先为本次候选修订追加模型派发额度'),
    (5, 10, 1, None),
    (5, 5, 1, '当日共享模型额度已用完'),
])
def test_failed_revision_call_wait_shows_budget_and_enforces_resume_conditions(
        weekly_revision_context, tmp_path, reason, output_status, reasoning_tokens, used, daily_limit, extra_calls,
        expected_error):
    from personal_ai.domain.usage import TokenUsage
    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=daily_limit)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'stage': 'Weekly validation review', 'validation_cases': [{'name': '草稿'}],
                  'sample_review_errors': {'草稿': 'missing'}}
    if reason == 'ContextLimit':
        checkpoint['context_limit'] = {'stage': 'Weekly validation review', 'prompt_bytes': 28128,
                                       'input_budget_bytes': 26880, 'context_window': 32000,
                                       'output_reserve': 4096, 'estimate': 'utf8_byte_upper_bound'}
    for index in range(used):
        call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation review',
                                budget=(job['id'], 'validation', 5), automatic=True)
        if index < used - 1:
            store.finish_call(call, 'completed', 10, 0, token_usage=TokenUsage(output=8))
        else:
            stop = reason if reason in ('output_limit', 'timeout', 'provider_timeout',
                                        'provider_authentication', 'provider_connection',
                                        'provider_http_429', 'provider_http_503', 'provider_quota_exhausted') else 'completed'
            token_usage = (TokenUsage(output=4, reasoning=reasoning_tokens,
                                      partial_fields=['output', 'reasoning'] if output_status == 'partial' else [])
                           if output_status in ('known', 'partial') else None)
            if reason != 'service_interrupted':
                store.finish_call(call, stop, 10, 0, token_usage=token_usage)
    if reason == 'service_interrupted':
        revisions.save(job, checkpoint)
    else:
        revisions.save(job, checkpoint, status='waiting', diagnostic=reason)

    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    with TestClient(create_app(tmp_path, research, 'test-token', weekly_inbox=weekly), headers=AUTH) as client:
        item, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                 if item['type'] == 'skill_auto_revision']
        assert item['reason'] == reason and item['stage'] == 'Weekly validation review'
        if reason == 'ContextLimit':
            assert item['context_limit'] == checkpoint['context_limit']
            assert '28128 字节' in item['action'] and '26880 字节' in item['action']
            assert '不是供应商实测Token' in item['action']
        assert item['validation_progress'] == {'verified': 0, 'total': 1}
        assert item['validation_budget'] == {'used': used, 'limit': 5}
        assert item['daily_budget']['limit'] == daily_limit
        assert ('--extra-calls' in item['action']) == (used == 5)
        assert ('恢复每日额度' in item['action']) == (used == daily_limit)
        if reason == 'service_interrupted':
            assert '上次调用结果未保存' in item['action']
            assert item['usage']['unreported_dispatches'] == 1
            diagnosis = client.get(f'/skills/auto-revisions/{job["id"]}/diagnose',
                                   params={'source': 'weekly'}).raise_for_status().json()
            assert diagnosis['reason'] == 'service_interrupted'
            assert diagnosis['usage']['unreported_dispatches'] == 1
            action = diagnosis['next_action']
            assert '上次调用结果未保存' in action
            assert f'--source weekly resume-skill-revision {job["id"]}' in action
            assert ('--extra-calls' in action) == (used == 5)
            assert ('恢复每日额度' in action) == (used == daily_limit)
        if reason == 'authorization_required_after_restore':
            assert '重新授权收件箱和项目自动发布' in item['action']
        if reason in ('output_limit', 'timeout', 'provider_timeout'):
            assert ('输出上限' if reason == 'output_limit' else '超时') in item['action']
        if reason == 'provider_authentication':
            assert 'HTTP 401' in item['action']
            assert '检查对应模型供应商的凭据' in item['action']
            assert item['action'].index('修复鉴权后') < item['action'].index('resume-skill-revision')
        if reason == 'provider_connection':
            assert '连接失败或响应流中断' in item['action']
        if reason == 'provider_quota_exhausted' and used < daily_limit:
            assert item['action'].index('先恢复供应商额度') < item['action'].index('resume-skill-revision')
        if reason in ('provider_http_429', 'provider_http_503'):
            assert f'HTTP {reason.removeprefix("provider_http_")}' in item['action']
        if output_status is not None:
            tokens = None if output_status == 'unknown' else 4
            assert item['last_call_output'] == {'tokens': tokens, 'status': output_status}
            assert item['last_call_reasoning'] == {'tokens': reasoning_tokens, 'status': output_status}
            if reasoning_tokens is not None:
                assert f'已报告推理 {reasoning_tokens} Token' in item['action']
            all_reasoning = output_status == 'known' and reasoning_tokens == 4
            assert ('全部用于推理' in item['action']) == all_reasoning
            assert ('续跑沿用原修订的模型设置' in item['action']) == all_reasoning
            assert ('已报告 4 个输出 Token' in item['action']) == (tokens is not None)
            assert ('用量不完整' in item['action']) == (output_status == 'partial')
        else:
            assert 'last_call_output' not in item
        assert 'sample_review_errors' not in item and 'calls' not in item['usage']
        result = client.post(f'/skills/auto-revisions/{job["id"]}/resume',
                             params={'source': 'weekly', 'extra_calls': extra_calls})
        if expected_error:
            assert result.status_code == 409 and result.json()['detail'] == expected_error
        else:
            assert result.raise_for_status().json()['status'] == 'queued'
    with service_db.session() as db:
        saved = revisions.read(db, job['id'])
        budget = service_db.dispatch_budget(db, 'skill_auto_revision', job['id'], 'validation', 5)
    assert saved['checkpoint'] == checkpoint
    assert budget == {'used': used, 'limit': 5 + (extra_calls if expected_error is None else 0)}
    assert saved['diagnostic'] == (reason if expected_error else None)


@pytest.mark.parametrize('status', ['queued', 'running', 'waiting', 'failed', 'no_change'])
@pytest.mark.parametrize('ticket', [None, 1])
@pytest.mark.parametrize('suffix', ['', '\n', '\r\n'])
def test_duplicate_weekly_feedback_preserves_progress_and_budget(weekly_revision_context, status, ticket, suffix):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要使用三点'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'candidate': '已生成候选', 'samples': {'正式稿': '已有样稿'},
                  'stage': 'Weekly validation review'}
    revisions.save(job, checkpoint, status=status,
                   diagnostic='dispatch_budget_exhausted' if status == 'waiting' else None)
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Skill candidate',
                            budget=(job['id'], 'validation', 1), automatic=True)
    store.finish_call(call, 'completed', 80, 1)
    with store.session() as db:
        before = revisions.read(db, job['id'])
    repeated = revisions.enqueue(skills, scope, project, 'test', feedback + suffix, ticket)
    assert repeated == before
    if status != 'running':
        from personal_ai.skills.auto_revision import AutoRevisions
        restarted = AutoRevisions(store)
        assert restarted.enqueue(skills, scope, project, 'test', feedback + suffix, ticket) == before
    assert store.automatic_usage()['used'] == 1
    with store.session() as db:
        assert store.usage(db, 'skill_auto_revision', job['id'], reveal=False)['attempted_dispatches'] == 1
    if status == 'running':
        revisions.save(job, checkpoint | {'verified': ['正式稿']})
        with store.session() as db:
            assert revisions.read(db, job['id'])['checkpoint']['verified'] == ['正式稿']


@pytest.mark.parametrize('change', ['feedback', 'sample', 'model'])
def test_changed_weekly_feedback_inputs_still_invalidate_checkpoint(weekly_revision_context, change):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要使用三点'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    revisions.save(job, {'candidate': '旧候选', 'samples': {'正式稿': '旧样稿'}})
    replacement = revisions.enqueue(
        skills, scope, project, 'test', '以后摘要最多两点' if change == 'feedback' else feedback,
        2 if change == 'sample' else 1,
        model_plan={'configured': {}, 'roles': {'sample': {'model': 'changed'}}} if change == 'model' else None,
    )
    assert replacement['id'] == job['id']
    assert replacement['generation'] == job['generation'] + 1
    expected = {'sample_digest': sha256(f'已验收材料 {replacement["ticket"]}'.encode()).hexdigest()}
    checkpoint = replacement['checkpoint']
    assert {key: value for key, value in checkpoint.items() if key != 'decision_history'} == expected
    assert replacement['status'] == 'queued'
    archived = checkpoint['decision_history'][-1]
    assert archived['checkpoint']['candidate'] == '旧候选'
    assert archived['checkpoint']['samples'] == {'正式稿': '旧样稿'}
    assert archived['reason'] == ('feedback_updated' if change == 'feedback' else 'validation_inputs_updated')
    revisions.save(job, {'candidate': '失效结果不得覆盖新请求'})
    with store.session() as db:
        assert revisions.read(db, job['id'])['checkpoint'] == checkpoint


def test_refreezing_model_for_same_feedback_preserves_repair_rounds_and_dispatches(weekly_revision_context):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要使用三点'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    history = [{'error': '摘要遗漏第三点', 'stage': 'Weekly validation review'}]
    revisions.save(job, job['checkpoint'] | {'candidate': '旧候选', 'repairs': 2, 'history': history},
                   status='waiting', diagnostic='output_limit')
    call = store.start_call('skill_auto_revision', job['id'], 3, '', 'test', 'Skill candidate',
                            budget=(job['id'], 'validation', 3), automatic=True)
    store.finish_call(call, 'output_limit', 80, 1)

    plan = {'configured': {}, 'roles': {'candidate': {'model': 'test', 'configuration': 'new'}}}
    replacement = revisions.enqueue(skills, scope, project, 'test', feedback, 1, model_plan=plan)

    assert replacement['id'] == job['id']
    assert replacement['generation'] == job['generation'] + 1
    assert replacement['model_plan'] == plan
    assert {k: v for k, v in replacement['checkpoint'].items() if k != 'decision_history'} == job['checkpoint'] | {'repairs': 2, 'history': history}
    assert replacement['checkpoint']['decision_history'][-1]['checkpoint']['candidate'] == '旧候选'
    with store.session() as db:
        assert store.usage(db, 'skill_auto_revision', job['id'], reveal=False)['attempted_dispatches'] == 1


@pytest.mark.parametrize('replacement', ['different_ticket', 'updated_body'])
def test_supplementing_sample_keeps_repair_rounds_for_pending_feedback(weekly_revision_context, replacement):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后下一步只写优先级值'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    history = [{'error': '正式稿的下一步缺少优先级', 'stage': 'Weekly validation format'}]
    progress = {'repairs': 2, 'history': history, 'previous_planned_calls': 7}
    revisions.save(job, job['checkpoint'] | progress | {'candidate': '旧候选'}, status='waiting')
    call = store.start_call('skill_auto_revision', job['id'], 3, '', 'test', 'Skill candidate',
                            budget=(job['id'], 'validation', 10), automatic=True)
    store.finish_call(call, 'completed', 80, 1)
    ticket = 2 if replacement == 'different_ticket' else 1
    with store.session() as db:
        if ticket == 1:
            db.execute('UPDATE tickets SET input=? WHERE id=1', ('补充优先级依据后的材料',))
        packet = revisions.sample(db, scope, ticket)
    submitted = revisions.enqueue(skills, scope, project, 'test', feedback, ticket)
    assert (submitted['id'], submitted['generation'], submitted['status']) == (
        job['id'], job['generation'] + 1, 'queued')
    assert {k: v for k, v in submitted['checkpoint'].items() if k != 'decision_history'} == {'sample_digest': sha256(packet.encode()).hexdigest()} | progress
    assert submitted['checkpoint']['decision_history'][-1]['checkpoint']['candidate'] == '旧候选'
    with store.session() as db:
        assert store.usage(db, 'skill_auto_revision', job['id'], reveal=False)['attempted_dispatches'] == 1


@pytest.mark.parametrize('status', ['failed', 'no_change'])
def test_terminal_weekly_feedback_deduplicates_identical_material_under_another_ticket(
        weekly_revision_context, status):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后下一步只写优先级值'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    revisions.save(job, job['checkpoint'] | {'repairs': 3}, status=status)
    call = store.start_call('skill_auto_revision', job['id'], 4, '', 'test', 'Skill candidate',
                            budget=(job['id'], 'validation', 3), automatic=True)
    store.finish_call(call, 'completed', 80, 1)
    with store.session() as db:
        packet = revisions.sample(db, scope, 1)
        db.execute('UPDATE tickets SET input=? WHERE id=2', (packet,))
        before = revisions.read(db, job['id'])
    assert revisions.enqueue(skills, scope, project, 'test', feedback, 2) == before
    assert revisions.claim(scope, 'test') is None
    assert store.automatic_usage()['used'] == 1


@pytest.mark.parametrize('status', ['waiting', 'failed', 'no_change'])
def test_explicit_resubmission_with_changed_body_refreezes_sample(weekly_revision_context, status):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要使用三点'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    with store.session() as db:
        original = revisions.sample(db, scope, 1)
    checkpoint = {'candidate': '旧候选', 'sample_digest': sha256(original.encode()).hexdigest()}
    revisions.save(job, checkpoint, status=status)
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Skill candidate',
                            budget=(job['id'], 'validation', 3), automatic=True)
    store.finish_call(call, 'completed', 80, 1)
    with store.session() as db:
        db.execute('UPDATE tickets SET input=? WHERE id=1', ('更新后的材料',))

    repeated = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    assert repeated['status'] == 'queued'
    assert {k: v for k, v in repeated['checkpoint'].items() if k != 'decision_history'} == {'sample_digest': sha256('更新后的材料'.encode()).hexdigest()}
    if status == 'waiting':
        assert repeated['checkpoint']['decision_history'][-1]['checkpoint'] == checkpoint
    with store.session() as db:
        if status == 'waiting':
            assert repeated['id'] == job['id'] and repeated['generation'] == job['generation'] + 1
            assert store.dispatch_budget(db, 'skill_auto_revision', job['id'], 'validation', 3)['used'] == 1
        else:
            assert repeated['id'] != job['id']
            assert revisions.read(db, job['id'])['checkpoint'] == checkpoint
    assert store.automatic_usage()['used'] == 1


def test_revision_stops_before_dispatch_if_queued_sample_changes(weekly_revision_context, tmp_path):
    from pathlib import Path

    from personal_ai.application.skill_revision_service import run_skill_revision
    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要使用三点'
    initial = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    with store.session() as db:
        db.execute("UPDATE tickets SET input='更新后的材料' WHERE id=1")

    def unexpected_runner(_):
        pytest.fail('材料变化时应在解析模型配置之前停止')

    claim = revisions.claim(scope, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, claim, resolve_runner=unexpected_runner))
    with store.session() as db:
        waiting = revisions.read(db, initial['id'])
    assert waiting['status'] == 'waiting' and '样稿原始材料已变化' in waiting['diagnostic']
    assert store.automatic_usage()['used'] == 0
    assert waiting['checkpoint'] == initial['checkpoint'] | {'failure_kind': 'state'}

    weekly, research = Path(scope), tmp_path / 'research'
    weekly.mkdir()
    research.mkdir()
    with store.session() as source, Store(tmp_path / 'tickets.sqlite3').session() as target:
        source.backup(target)
    with TestClient(create_app(tmp_path, research, 'test-token', weekly_inbox=weekly), headers=AUTH) as client:
        notice, = client.get('/attention?source=weekly').raise_for_status().json()
        assert notice['revision_id'] == initial['id']
        assert notice['action'] == "确认更新后的正文后，用 --source weekly revise-skill --project-key '甲项目' --ticket 1 并附上原反馈。"

    refreshed = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    assert refreshed['id'] == initial['id'] and refreshed['generation'] == initial['generation'] + 1
    assert refreshed['status'] == 'queued' and refreshed['checkpoint'] != initial['checkpoint']


@pytest.mark.parametrize('change', ['authorization', 'sample'])
def test_revision_rechecks_inputs_in_dispatch_transaction(weekly_revision_context, monkeypatch, change):
    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    start_call = store.start_call

    def change_before_reservation(*args, **kwargs):
        if change == 'authorization':
            store.set_auto(scope, False)
            store.set_auto(scope, True)
        else:
            with store.session() as db:
                db.execute("UPDATE tickets SET input='更新后的材料' WHERE id=1")
        return start_call(*args, **kwargs)

    monkeypatch.setattr(store, 'start_call', change_before_reservation)

    async def runner(_):
        pytest.fail('授权代次或材料变化后不应派发模型')

    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        saved = revisions.read(db, job['id'])
        assert store.usage(db, 'skill_auto_revision', job['id'], reveal=False)['attempted_dispatches'] == 0
    expected = '模型或自动发布授权已变化' if change == 'authorization' else '样稿原始材料已变化，请重新提交验证材料'
    assert (saved['status'], saved['diagnostic']) == ('waiting', expected)
    assert store.automatic_usage()['used'] == 0


@pytest.mark.parametrize('diagnostic', ['authorization_changed', '模型或自动发布授权已变化'])
def test_attention_guides_weekly_resume_after_authorization(weekly_revision_context, tmp_path, diagnostic):
    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = job['checkpoint'] | {'stage': 'Skill candidate'}
    revisions.save(job, checkpoint, status='waiting', diagnostic=diagnostic)
    revisions.configure(scope, project, WEEKLY, False)
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Skill candidate',
                            automatic=True, budget=(job['id'], 'validation', 3))
    store.finish_call(call, 'completed', 10, 0)
    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()

    async def runner(prompt):
        return coverage_or_no_change(prompt)

    resume_url = f'/skills/auto-revisions/{job["id"]}/resume?source=weekly'
    with TestClient(create_app(tmp_path, research, 'test-token', runner, weekly_inbox=weekly), headers=AUTH) as client:
        blocked, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                    if item.get('revision_id') == job['id']]
        assert '恢复项目自动发布授权' in blocked['action']
        assert client.post(resume_url).status_code == 409
        client.put('/skills/auto-revision-policy', params={'source': 'weekly', 'project_key': project},
                   json={'enabled': True}).raise_for_status()
        ready, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                  if item.get('revision_id') == job['id']]
        assert f'--source weekly resume-skill-revision {job["id"]}' in ready['action']
        assert ready['usage']['attempted_dispatches'] == blocked['usage']['attempted_dispatches'] == 1
        resumed = client.post(resume_url).raise_for_status().json()
        assert resumed == {'id': job['id'], 'status': 'queued'}


def test_missing_sample_evidence_requires_resubmitting_material(weekly_revision_context, tmp_path):
    from pathlib import Path

    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后保留必需行动的触发条件。'
    initial = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    finding = '材料缺少必需行动的优先级。'
    checkpoint = job['checkpoint'] | {
        'stage': 'Weekly validation review', 'sample_review_case': '正式稿',
        'sample_reviews': {'正式稿': {'verdict': 'missing_evidence', 'findings': [finding]}},
    }
    revisions.save(job, checkpoint, status='waiting', diagnostic=finding)
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation review',
                            budget=(job['id'], 'validation', 5), automatic=True)
    store.finish_call(call, 'completed', 80, 1)

    weekly, research = Path(scope), tmp_path / 'research'
    weekly.mkdir()
    research.mkdir()
    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    with TestClient(create_app(tmp_path, research, 'test-token', weekly_inbox=weekly), headers=AUTH) as client:
        response = client.post(f'/skills/auto-revisions/{initial["id"]}/resume', params={'source': 'weekly'})
        assert response.status_code == 409
        assert finding in response.json()['detail']
        notice, = client.get('/attention?source=weekly').raise_for_status().json()
        assert notice['reason'] == finding
        assert 'revise-skill' in notice['action'] and '已验收' in notice['action']
    with service_db.session() as db:
        saved = revisions.read(db, initial['id'])
        assert (saved['status'], saved['generation'], saved['checkpoint']) == ('waiting', job['generation'], checkpoint)
        assert service_db.dispatch_budget(db, 'skill_auto_revision', job['id'], 'validation', 5) == {'used': 1, 'limit': 5}
    refreshed = revisions.enqueue(skills, scope, project, 'test', feedback, 2)
    assert refreshed['id'] == initial['id'] and refreshed['generation'] == job['generation'] + 1
    assert refreshed['status'] == 'queued' and refreshed['ticket'] == 2


def test_inflight_review_cannot_publish_after_sample_is_replaced(weekly_revision_context):
    import json

    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要优先写工作结果。'
    initial = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    sample = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')

    async def exercise():
        entered_review = asyncio.Event()
        release_review = asyncio.Event()
        packets = []

        async def runner(prompt):
            if '独立的经验 Agent' in prompt:
                return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
            if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
                return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                    {'name': '草稿', 'condition': '摘要优先写结果。', 'delivery': '草稿'},
                ]})
            if '独立审查 Agent' in prompt:
                packets.append(prompt)
                if len(packets) == 1:
                    entered_review.set()
                    await release_review.wait()
                return REVIEW_PASS
            return sample

        def execute(job):
            return run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test'))

        original_run = asyncio.create_task(execute(revisions.claim(scope, 'test')))
        try:
            await asyncio.wait_for(entered_review.wait(), 2)
            with store.session() as db:
                db.execute("UPDATE tickets SET input='重新验收的材料' WHERE id=1")
            updated = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
            assert updated['id'] == initial['id'] and updated['generation'] == initial['generation'] + 1
        finally:
            release_review.set()
            await original_run
        with store.session() as db:
            saved = revisions.read(db, initial['id'])
        assert saved['status'] == 'queued' and saved['checkpoint'] == updated['checkpoint']
        assert saved['published_version'] is None
        assert skills.project_binding(scope, project) is None
        assert store.automatic_usage()['used'] == 5

        # Five dispatches from the superseded generation still count against the original revision budget.
        await execute(revisions.claim(scope, 'test'))
        with store.session() as db:
            paused = revisions.read(db, initial['id'])
        assert paused['diagnostic'] == 'dispatch_budget_exhausted'
        assert store.automatic_usage()['used'] == 5
        revisions.resume(skills, scope, initial['id'], extra_calls=5)
        await execute(revisions.claim(scope, 'test'))
        with store.session() as db:
            final = revisions.read(db, initial['id'])
        assert final['status'] == 'published' and store.automatic_usage()['used'] == 10
        assert skills.project_binding(scope, project) == final['published_version']
        assert len(packets) == 2
        assert '已验收材料 1' in packets[0] and '重新验收的材料' in packets[1]
        assert '已验收材料 1' not in packets[1]

    asyncio.run(exercise())


@pytest.mark.parametrize(('condition', 'message'), [
    ('paused', '收件箱模型授权'),
    ('revoked', '收件箱模型授权'),
    ('material_changed', '样稿原始材料已变化'),
    ('parent_changed', '项目当前生效 Skill 已变化'),
])
def test_budget_resume_keeps_checkpoint_when_frozen_conditions_are_invalid(weekly_revision_context, condition, message):
    from personal_ai.persistence.database import StateConflict

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要使用三点', 1)
    job = revisions.claim(scope, 'test')
    with store.session() as db:
        original = revisions.sample(db, scope, 1)
    checkpoint = {'candidate': '已生成候选', 'sample_digest': sha256(original.encode()).hexdigest()}
    revisions.save(job, checkpoint, status='waiting', diagnostic='dispatch_budget_exhausted')
    call = store.start_call('skill_auto_revision', queued['id'], 1, '', 'test', 'Skill candidate',
                            budget=(queued['id'], 'validation', 1), automatic=True)
    store.finish_call(call, 'completed', 80, 1)
    if condition == 'paused':
        store.pause(scope)
    elif condition == 'revoked':
        store.set_auto(scope, False)
    elif condition == 'material_changed':
        with store.session() as db:
            db.execute('UPDATE tickets SET input=? WHERE id=1', ('材料已变化',))
    elif condition == 'parent_changed':
        with store.session() as db:
            skills.select(db, scope, '较新的 Skill 版本')
    with pytest.raises(StateConflict, match=message):
        revisions.resume(skills, scope, queued['id'], extra_calls=1)
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
        assert saved['status'] == 'waiting'
        assert saved['generation'] == job['generation']
        assert saved['checkpoint'] == checkpoint
        assert db.execute('SELECT COUNT(*) FROM dispatch_budget_additions').fetchone()[0] == 0
    store.set_auto(scope, True)
    with store.session() as db:
        db.execute('UPDATE tickets SET input=? WHERE id=1', (original,))
        skills.select(db, scope, WEEKLY)
    resumed = revisions.resume(skills, scope, queued['id'], extra_calls=1)
    assert resumed['status'] == 'queued'
    assert resumed['generation'] == job['generation'] + 1
    assert resumed['checkpoint'] == checkpoint
    assert store.automatic_usage()['used'] == 1


@pytest.mark.parametrize('interruption', ['daily_budget', 'timeout', 'cancel'])
def test_revision_application_service_resumes_saved_sample_without_http(weekly_revision_context, interruption):
    import json

    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.application.skill_revision_service import run_skill_revision
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    sample = ('## 摘要\n\n- 完成材料核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')
    stages = []
    interrupted = False

    async def runner(prompt):
        nonlocal interrupted
        expected_stage = next((stage for marker, stage in (
            ('独立的经验 Agent', 'Skill candidate'),
            ('验收规划 Agent', 'Skill validation plan'),
            ('一致性审查 Agent', 'Skill consistency review'),
            ('独立审查 Agent', 'Weekly validation review'),
        ) if marker in prompt), 'Weekly validation draft')
        with store.session() as db:
            assert AutoRevisions.read(db, queued['id'])['checkpoint']['stage'] == expected_stage
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写工作结果。'})
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            stages.append('plan' if '验收规划 Agent' in prompt else 'consistency')
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要优先写工作结果', 'delivery': '草稿'},
            ]})
        if '独立审查 Agent' in prompt:
            stages.append('review')
            if not interrupted:
                interrupted = True
                if interruption == 'timeout':
                    raise WorkerError('测试审查超时', reason='timeout')
                if interruption == 'cancel':
                    raise asyncio.CancelledError
            return REVIEW_PASS
        stages.append('draft')
        return sample

    resolver = lambda _: (runner, 'test')
    store.set_auto(scope, True, daily_limit=4 if interruption == 'daily_budget' else 30)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写工作结果。', 1)
    job = revisions.claim(scope, 'test')
    run = run_skill_revision(store, revisions, skills, job, resolve_runner=resolver)
    if interruption == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run)
    else:
        asyncio.run(run)
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
    assert saved['status'] == 'waiting'
    if interruption == 'cancel':
        assert saved['diagnostic'] == 'service_interrupted'
    assert saved['checkpoint']['samples'] == {'草稿': sample}
    assert saved['checkpoint']['stage'] == 'Weekly validation review'
    assert skills.project_binding(scope, project) is None

    restarted = AutoRevisions(store)
    if interruption == 'daily_budget':
        store.set_auto(scope, True, daily_limit=6)
    assert restarted.claim(scope, 'test') is None
    restarted.resume(skills, scope, queued['id'], extra_calls=0 if interruption == 'daily_budget' else 1)
    resumed = restarted.claim(scope, 'test')
    asyncio.run(run_skill_revision(store, restarted, skills, resumed, resolve_runner=resolver))
    with store.session() as db:
        published = restarted.read(db, queued['id'])
        usage = store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)
    assert published['status'] == 'published'
    assert published['checkpoint']['samples'] == {'草稿': sample}
    assert stages == ['plan', 'candidate', 'consistency', 'draft', 'review'] + ([] if interruption == 'daily_budget' else ['review'])
    assert usage['attempted_dispatches'] == (5 if interruption == 'daily_budget' else 6)
    assert published['published_version'] == skills.project_binding(scope, project)


@pytest.mark.parametrize('authorization', ['active', 'revoked', 'paused'])
def test_interrupted_weekly_revision_diagnosis_shows_required_source_authorization(
        weekly_revision_context, authorization):
    from personal_ai.persistence.database import StateConflict

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    revisions.save(job, {'stage': 'Weekly validation review'}, status='waiting', diagnostic='service_interrupted')
    if authorization == 'revoked':
        store.set_auto(scope, False)
    elif authorization == 'paused':
        store.pause(scope)

    diagnosis = revisions.diagnose(skills, scope, queued['id'])
    assert diagnosis['authorization']['source_enabled'] == (authorization == 'active')
    action = diagnosis['next_action']
    assert f'resume-skill-revision {queued["id"]}' in action
    if authorization == 'active':
        assert '恢复周报收件箱模型授权' not in action
    else:
        assert action.index('恢复周报收件箱模型授权') < action.index('resume-skill-revision')
        with pytest.raises(StateConflict, match='恢复周报收件箱模型授权'):
            revisions.resume(skills, scope, queued['id'])


@pytest.mark.parametrize('transition', ['running', 'revoked', 'superseded', 'legacy_cancelled'])
def test_unfinished_model_call_requires_explicit_revision_resume_after_restart(weekly_revision_context, transition):
    from personal_ai.persistence.database import StateConflict, Store
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'candidate': '已保存候选', 'stage': 'Weekly validation review'}
    revisions.save(job, checkpoint)
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation review',
                            budget=(job['id'], 'validation', 5), automatic=True)
    unrelated = store.start_call('ticket', job['id'], 1, '', 'test', 'Review')
    generation = job['generation']
    diagnostic = 'service_interrupted'
    if transition == 'revoked':
        revisions.configure(scope, project, WEEKLY, False)
        diagnostic = 'authorization_changed'
    elif transition == 'superseded':
        latest = revisions.enqueue(skills, scope, project, 'test', '以后摘要改用两点。', 1)
        assert latest['id'] == job['id'] and latest['status'] == 'queued'
        generation = latest['generation']
        checkpoint = latest['checkpoint']
    elif transition == 'legacy_cancelled':
        store.finish_call(call, 'cancelled', None, 0.1)
        revisions.save(job, checkpoint, status='queued', diagnostic='service_stopped')
    for _ in range(2):
        restarted = AutoRevisions(Store(store.path))
        assert restarted.claim(scope, 'test') is None
        saved, = restarted.attention(skills, scope)
        assert saved['status'] == 'waiting' and saved['diagnostic'] == diagnostic
        assert saved['checkpoint'] == checkpoint and saved['generation'] == generation
        assert saved['usage']['attempted_dispatches'] == saved['usage']['unreported_dispatches'] == 1
    if transition == 'revoked':
        with pytest.raises(StateConflict, match='当前发布授权'):
            restarted.resume(skills, scope, queued['id'])
        restarted.configure(scope, project, WEEKLY, True)
    resumed = restarted.resume(skills, scope, queued['id'])
    assert resumed['status'] == 'queued' and resumed['checkpoint'] == checkpoint
    assert restarted.claim(scope, 'test')['generation'] == generation + 1
    assert store.automatic_usage()['used'] == 1
    with store.session() as db:
        found = db.execute('SELECT stop_reason FROM model_calls WHERE id IN (?,?) ORDER BY id',
                           (call, unrelated)).fetchall()
        expected = 'cancelled' if transition == 'legacy_cancelled' else 'service_interrupted'
        assert [row[0] for row in found] == [expected, 'pending']


@pytest.mark.parametrize('next_day', [False, True])
def test_legacy_revision_calls_keep_budget_on_upgrade_and_repeated_restart(weekly_revision_context, next_day):
    from personal_ai.persistence.database import DispatchBudgetReached, Store
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写工作结果。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'candidate': '已有候选', 'samples': {'草稿': '已保存样稿'}}
    revisions.save(job, checkpoint)
    for reason in ('completed', 'timeout'):
        call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation review',
                                automatic=True)
        store.finish_call(call, reason, 12, 1)
    current = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation review',
                               budget=(job['id'], 'validation', 3), automatic=True)
    store.finish_call(current, 'completed', 15, 1)
    unrelated = store.start_call('ticket', job['id'], 1, '', 'test', 'Review')
    store.finish_call(unrelated, 'completed', 10, 1)

    if next_day:
        # Move the usage bucket to yesterday without changing SQLite's system clock.
        with store.session() as db:
            db.execute("UPDATE automatic_usage SET day=date(day,'-1 day')")

    for _ in range(2):
        reopened = Store(store.path)
        recovered = AutoRevisions(reopened)
        with pytest.raises(DispatchBudgetReached, match='dispatch_budget_exhausted'):
            reopened.start_call('skill_auto_revision', job['id'], 2, '', 'test', 'Weekly validation review',
                                budget=(job['id'], 'validation', 3), automatic=True)
        assert reopened.automatic_usage()['used'] == (0 if next_day else 3)
        with reopened.session() as db:
            saved = recovered.read(db, queued['id'])
            calls = db.execute("SELECT budget_owner,budget_bucket,stop_reason FROM model_calls "
                               "WHERE kind='skill_auto_revision' ORDER BY id").fetchall()
            assert [tuple(row) for row in calls] == [
                (job['id'], 'validation', 'completed'), (job['id'], 'validation', 'timeout'),
                (job['id'], 'validation', 'completed'),
            ]
            assert db.execute('SELECT budget_owner FROM model_calls WHERE id=?', (unrelated,)).fetchone()[0] is None
        assert saved['status'] == 'queued' and saved['checkpoint'] == checkpoint


@pytest.mark.parametrize(('recovers', 'fenced_replies', 'interruption'), [
    (True, False, None), (False, False, None), (True, True, None), (False, True, None),
    (True, False, 'daily_budget'), (True, False, 'timeout'), (True, False, 'cancel'),
    (True, False, 'fenced_table'),
])
def test_revision_format_repair_preserves_candidate_and_verified_sample(
        weekly_revision_context, recovers, fenced_replies, interruption):
    import json

    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.application.skill_revision_service import run_skill_revision
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    sample = ('## 摘要\n\n- 完成材料核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')
    stages, final_prompts = [], []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            result = validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写工作结果。'})
            return f'```json\n{result}\n```' if fenced_replies else result
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            stages.append('plan' if '验收规划 Agent' in prompt else 'consistency')
            result = validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '生成草稿，摘要优先写工作结果。', 'delivery': '草稿'},
                {'name': '正式稿', 'condition': '生成正式稿，摘要优先写工作结果。', 'delivery': '正式稿'},
            ]})
            return f'```json\n{result}\n```' if fenced_replies else result
        if '独立审查 Agent' in prompt:
            stages.append('review')
            return f'```json\n{REVIEW_PASS}\n```' if fenced_replies else REVIEW_PASS
        if '"交付阶段": "正式稿"' in prompt:
            stages.append('final')
            final_prompts.append(prompt)
            if len(final_prompts) == 2:
                if interruption == 'timeout':
                    raise WorkerError('测试重写超时', reason='timeout')
                if interruption == 'cancel':
                    raise asyncio.CancelledError
            if not recovers or len(final_prompts) == 1:
                if interruption == 'fenced_table':
                    table = '| 项目 | 状态 |\n| --- | --- |\n| 核对 | 完成 |'
                    return sample.replace(table, f'```markdown\n{table}\n```')
                if not recovers and len(final_prompts) == 2:
                    return sample.replace('### 完成核对', '完成核对')
                return sample.replace('## 摘要', '## 摘要（Summary）')
        else:
            stages.append('draft')
        return sample

    if interruption == 'daily_budget':
        store.set_auto(scope, True, daily_limit=7)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写工作结果。', 1)
    job = revisions.claim(scope, 'test')
    resolver = lambda _: (runner, 'test')
    execution = run_skill_revision(store, revisions, skills, job, resolve_runner=resolver)
    if interruption == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(execution)
    else:
        asyncio.run(execution)
    if interruption in ('daily_budget', 'timeout', 'cancel'):
        with store.session() as db:
            paused = revisions.read(db, queued['id'])
        assert paused['status'] == 'waiting'
        if interruption == 'cancel':
            assert paused['diagnostic'] == 'service_interrupted'
        assert paused['checkpoint']['samples'] == {'草稿': sample}
        assert paused['checkpoint']['verified'] == ['草稿']
        assert paused['checkpoint']['repairs'] == 1
        assert paused['checkpoint']['stage'] == 'Weekly validation draft'
        assert skills.project_binding(scope, project) is None
        revisions = AutoRevisions(store)
        if interruption == 'daily_budget':
            store.set_auto(scope, True, daily_limit=30)
        assert revisions.claim(scope, 'test') is None
        revisions.resume(skills, scope, queued['id'])
        job = revisions.claim(scope, 'test')
        asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=resolver))
    if interruption in ('timeout', 'cancel'):
        with store.session() as db:
            exhausted = revisions.read(db, queued['id'])
        assert exhausted['status'] == 'waiting'
        assert exhausted['diagnostic'] == 'dispatch_budget_exhausted'
        assert len(stages) == 9
        assert exhausted['checkpoint']['repairs'] == 1
        # 新增格式归因审查也计入原额度；故障派发不能悄悄补回。
        revisions.resume(skills, scope, queued['id'], extra_calls=1)
        job = revisions.claim(scope, 'test')
        asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=resolver))
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
        usage = store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)
    assert saved['status'] == ('published' if recovers else 'failed'), saved
    assert saved['checkpoint']['repairs'] == (1 if recovers else 3)
    interrupted_call = ['final'] if interruption in ('timeout', 'cancel') else []
    assert stages == ['plan', 'candidate', 'consistency', 'draft', 'review', 'final', 'review'] + interrupted_call + (
        ['final', 'review'] if recovers else ['final', 'review', 'final', 'review', 'final', 'review'])
    assert usage['attempted_dispatches'] == len(stages)
    assert saved['checkpoint']['samples']['草稿'] == sample
    assert '优先写工作结果' in saved['checkpoint']['candidate']
    expected_finding = ('项目状态须使用包含项目和状态的表格。' if interruption == 'fenced_table'
                        else '五个中文二级标题须保持规定顺序。')
    assert expected_finding in final_prompts[1]
    assert '正式稿的表格和正文均移除' not in final_prompts[0]
    assert json.loads(final_prompts[0].splitlines()[-1])['交付阶段'] == '正式稿'
    if not recovers:
        assert '五个中文二级标题' in final_prompts[-1]
        assert '本周进展须按工作事项使用三级标题' in final_prompts[-1]
    assert all(entry['case'] == '正式稿' and entry['repair_target'] == 'sample'
               for entry in saved['checkpoint']['history'])
    assert saved['checkpoint']['verified'] == (['草稿', '正式稿'] if recovers else ['草稿'])
    if recovers:
        assert saved['published_version'] == skills.project_binding(scope, project)
        assert saved['checkpoint']['samples']['正式稿'] == sample
    else:
        assert saved['checkpoint']['stage'] == 'Weekly validation format'
        assert '五个中文二级标题' in saved['diagnostic']
        assert skills.project_binding(scope, project) is None
        assert saved['published_version'] is None


@pytest.mark.parametrize('raw', [
    '```json\n{"verdict":"pass"}\n```',
    '审查结果如下：\n```json\n{"verdict":"pass","findings":[]}\n```',
])
@pytest.mark.parametrize('stage', ['consistency', 'sample'])
def test_revision_fence_handling_keeps_schema_and_complete_response_checks(raw, stage):
    from personal_ai.agents.experience import review_skill_revision
    from personal_ai.persistence.database import StateConflict
    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return raw

    if stage == 'consistency':
        with pytest.raises(StateConflict, match='一致性审查结果格式无效'):
            asyncio.run(review_skill_revision(runner, '# 原版', '# 候选', {}))
        assert len(calls) == 2
    else:
        state = {
            'candidate': '# 候选',
            'validation_cases': [{'name': '草稿', 'condition': '摘要分点。', 'delivery': '草稿',
                                  'sections': [{'heading': '摘要', 'structure': '列表', 'allow_empty': False}]}],
            'samples': {'草稿': '## 摘要\n\n- 完成核对。\n'},
        }
        freeze_validation_state(state, '# 原版', ['摘要分点。'])
        with pytest.raises(StateConflict, match='样稿审查结果格式无效'):
            asyncio.run(validate_weekly_revision(lambda _, prompt: runner(prompt), '# 原版', ['摘要分点。'],
                                                  '已验收材料', state, lambda _: None,
                                                  candidate_budget=None, review_budget=None))
        assert len(calls) == 2
        assert state['verified'] == []


@pytest.mark.parametrize(('first_review', 'format_error'), [
    ('{"verdict":"revise","findings":["调整这份样稿的事实表述。"]}', 'repair_target 必须是 sample 或 skill'),
    ('{"verdict":"pass","findings":["仍需调整。"]}', 'findings 必须是空数组'),
    ('{"verdict":"revise","findings":[],"repair_target":"skill"}', 'findings 必须包含具体问题或缺少的证据'),
    ('{"verdict":"missing_evidence","findings":[]}', 'findings 必须包含具体问题或缺少的证据'),
])
@pytest.mark.parametrize('daily_limit', [4, 30])
def test_sample_review_reformats_ambiguous_result_without_rewriting_skill(
        weekly_revision_context, first_review, format_error, daily_limit):
    import json
    from hashlib import sha256

    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    stages, review_prompts = [], []
    sample = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            stages.append('plan' if '验收规划 Agent' in prompt else 'consistency')
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要优先写结果。', 'delivery': '草稿'},
            ]})
        if '独立审查 Agent' in prompt:
            stages.append('review')
            review_prompts.append(prompt)
            return review_evidence_reply(prompt, json.loads(first_review)) if len(review_prompts) == 1 else REVIEW_PASS
        stages.append('draft')
        return sample

    store.set_auto(scope, True, daily_limit=daily_limit + 1)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    with store.session() as db:
        store.add_dispatch_budget(db, 'skill_auto_revision', queued['id'], 1)
    job = revisions.claim(scope, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    if daily_limit == 4:
        with store.session() as db:
            paused = revisions.read(db, queued['id'])
        assert paused['status'] == 'waiting' and paused['diagnostic'] == 'daily_dispatch_budget_exhausted'
        assert paused['checkpoint']['samples'] == {'草稿': sample}
        assert paused['checkpoint']['sample_review_errors']['草稿']
        assert paused['checkpoint']['sample_review_requests']['草稿'] == [sha256(review_prompts[0].encode()).hexdigest()]
        assert stages == ['plan', 'candidate', 'consistency', 'draft', 'review']
        store.set_auto(scope, True, daily_limit=7)
        revisions.resume(skills, scope, queued['id'])
        resumed = revisions.claim(scope, 'test')
        asyncio.run(run_skill_revision(store, revisions, skills, resumed, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
        usage = store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)
    assert saved['status'] == 'published', saved
    assert stages == ['plan', 'candidate', 'consistency', 'draft', 'review', 'review']
    assert usage['attempted_dispatches'] == 6
    assert saved['checkpoint'].get('repairs', 0) == 0
    assert saved['checkpoint']['samples'] == {'草稿': sample}
    assert saved['checkpoint']['sample_reviews']['草稿'] == {'verdict': 'pass', 'findings': []}
    assert saved['checkpoint']['sample_review_requests']['草稿'] == [
        sha256(prompt.encode()).hexdigest() for prompt in review_prompts
    ]
    assert '上一轮样稿审查未通过格式校验' in review_prompts[1]
    assert format_error in review_prompts[1]
    for prompt in review_prompts:
        assert 'repair_target 只接受 sample 或 skill' in prompt
        schema = json.loads(prompt.split('响应 JSON Schema：\n', 1)[1].split('\n', 1)[0])
        assert {'verdict', 'findings', 'evidence', 'repair_target'} <= schema['properties'].keys()
        assert schema['allOf'][1]['then']['required'] == ['repair_target']
        assert '重写样稿示例：' not in prompt
        assert '对象包含 verdict（可选值' not in prompt
    assert not saved['checkpoint']['sample_review_errors']


@pytest.mark.parametrize('review_stage', ['consistency', 'sample'])
def test_formal_revision_resume_uses_latest_review_protocol_failure(weekly_revision_context, review_stage):
    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    review_prompts = []

    async def runner(prompt):
        if '验收规划 Agent' in prompt:
            return coverage_or_no_change(prompt)
        if '独立的经验 Agent' in prompt:
            return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
        if '一致性审查 Agent' in prompt:
            stage = 'consistency'
        elif '独立审查 Agent' in prompt:
            stage = 'sample'
        else:
            return VALID_WEEKLY_DRAFT
        if stage == review_stage:
            review_prompts.append(prompt)
            if len(review_prompts) == 1:
                return '不是 JSON'
            if len(review_prompts) == 2:
                return '{"verdict":"pass"}'
        return REVIEW_PASS

    store.set_auto(scope, True, daily_limit=30)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    with store.session() as db:
        store.add_dispatch_budget(db, 'skill_auto_revision', queued['id'], 2)

    def run():
        job = revisions.claim(scope, 'test')
        asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
        with store.session() as db:
            return revisions.read(db, queued['id']), store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)

    stopped, usage = run()
    assert stopped['status'] == 'waiting'
    assert stopped['diagnostic'].endswith('（missing）')
    assert len(review_prompts) == 2 and 'json_invalid' in review_prompts[1]
    assert stopped['published_version'] is None
    revisions.resume(skills, scope, queued['id'])
    resumed, final_usage = run()
    assert resumed['status'] == 'published'
    assert len(review_prompts) == 3 and '（missing）' in review_prompts[2]
    assert 'json_invalid' not in review_prompts[2]
    assert final_usage['attempted_dispatches'] - usage['attempted_dispatches'] == (3 if review_stage == 'consistency' else 1)
    old_stop = resumed['checkpoint']['decision_history'][-1]
    assert old_stop['diagnostic'] == stopped['diagnostic']
    assert old_stop['previous_format_error'] == 'json_invalid'


def test_revision_resumes_with_rejected_diff_and_original_user_feedback(weekly_revision_context):
    import json

    from personal_ai.application.skill_revision_service import run_skill_revision
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要优先写工作结果。'
    old_rule = '每点单独成行。'
    rejected_rule = '每点单独成行，优先写工作结果，并加入核验说明。'
    repaired_rule = '每点单独成行，优先写工作结果。'
    finding = '删除用户未要求加入的核验说明。'
    requests = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            payload = json.loads(prompt[prompt.index('{"baseline":'):])
            requests.append(payload)
            if len(requests) == 1:
                return validation_reply(prompt, {'original': old_rule, 'replacement': rejected_rule})
            return validation_reply(prompt, {'original': old_rule, 'replacement': repaired_rule})
        if '一致性审查 Agent' in prompt:
            if len(requests) == 1:
                return validation_reply(prompt, {'verdict': 'revise', 'findings': [finding]})
            return REVIEW_PASS
        if '验收规划 Agent' in prompt:
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': feedback, 'delivery': '草稿', 'execution_group': '草稿'},
            ], 'group_layouts': {'草稿': [{'heading': '摘要', 'structure': '列表'}]}})
        if '独立审查 Agent' in prompt:
            return REVIEW_PASS
        return '## 摘要\n\n- 完成核对。\n'

    store.set_auto(scope, True, daily_limit=3)
    queued = revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    resolver = lambda _: (runner, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'), resolve_runner=resolver))
    with store.session() as db:
        waiting = revisions.read(db, queued['id'])
    assert waiting['status'] == 'waiting'
    assert waiting['checkpoint']['repairs'] == 1
    diff = waiting['checkpoint']['rejected_candidate_diff'].splitlines()
    assert any(line.startswith('-') and line.endswith(old_rule) for line in diff)
    assert any(line.startswith('+') and line.endswith(rejected_rule) for line in diff)
    assert skills.project_binding(scope, project) is None

    store.set_auto(scope, True, daily_limit=7)
    restarted = AutoRevisions(store)
    restarted.resume(skills, scope, queued['id'])
    asyncio.run(run_skill_revision(store, restarted, skills, restarted.claim(scope, 'test'), resolve_runner=resolver))
    initial, retry = requests
    assert initial['baseline'] == retry['baseline']
    assert initial['evidence'] == retry['evidence'] == {
        'explicit_user_change': feedback, 'feedback': [], 'approved_workflow_requirements': CHECKS}
    assert retry['repair_history'][0]['error'] == finding
    assert retry['rejected_candidate_diff'] == waiting['checkpoint']['rejected_candidate_diff']
    with store.session() as db:
        result = restarted.read(db, queued['id'])
        usage = store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)
    assert result['status'] == 'published'
    assert 'rejected_candidate_diff' not in result['checkpoint']
    assert usage['attempted_dispatches'] == 7


def test_skill_repair_diagnostics_do_not_become_explicit_user_feedback():
    import json

    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    feedback = ['以后摘要优先写结果。']
    skill_diagnostic = {'stage': 'Skill consistency review', 'error': '统一正文和示例。'}
    draft_diagnostic = {'stage': 'Weekly validation format', 'case': '草稿',
                        'repair_target': 'sample', 'error': '草稿摘要列表格式有误。'}
    final_diagnostic = {'stage': 'Weekly validation review', 'case': '正式稿',
                        'repair_target': 'sample', 'error': '正式稿用了无依据的状态。'}
    state = {'history': [draft_diagnostic, skill_diagnostic, final_diagnostic]}
    candidate_requests = []
    sample_requests = []

    async def call(stage, prompt):
        if stage == 'Skill candidate':
            candidate_requests.append(prompt)
            return validation_reply(prompt, {'original': '分点写摘要。', 'replacement': '分点写摘要，优先写结果。'})
        if stage == 'Skill validation plan':
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要优先写结果。', 'delivery': '草稿', 'execution_group': '草稿'},
                {'name': '正式稿', 'condition': '摘要优先写结果。', 'delivery': '正式稿', 'execution_group': '正式稿'},
            ], 'group_layouts': {name: [{'heading': '摘要', 'structure': '列表'}] for name in ('草稿', '正式稿')}})
        if stage == 'Weekly validation draft':
            sample_requests.append(prompt)
            return '## 摘要\n\n- 完成核对。\n'
        return REVIEW_PASS

    assert asyncio.run(validate_weekly_revision(call, '# 周报\n\n分点写摘要。', feedback, '完成核对。', state,
                                                lambda _: None, candidate_budget=None,
                                                review_budget=None)) == ('pass', [])
    prompt, = candidate_requests
    payload = json.loads(prompt[prompt.index('{"baseline":'):])
    assert payload['evidence']['explicit_user_change'] == '\n'.join(feedback)
    from personal_ai.workflows.weekly import CHECKS
    assert payload['evidence']['approved_workflow_requirements'] == CHECKS
    assert payload['repair_history'] == [skill_diagnostic]
    assert draft_diagnostic['error'] in sample_requests[0]
    assert final_diagnostic['error'] not in sample_requests[0]
    assert final_diagnostic['error'] in sample_requests[1]
    assert draft_diagnostic['error'] not in sample_requests[1]
    assert state['history'] == [draft_diagnostic, skill_diagnostic, final_diagnostic]
    assert '修复历史只是诊断，不是新的用户长期要求' in prompt
    assert '只以 payload.baseline 的实际正文为覆盖依据' in prompt
    assert '不是已经写入 baseline 的内容' in prompt
    assert 'baseline 缺少其中一项，或仍有冲突的旧表述时，生成修订' in prompt


@pytest.mark.parametrize('first_review', [
    '{"verdict":"pass","findings":["仍需修改。"]}',
    '{"verdict":"revise","findings":[]}',
    '{"verdict":"clarify","findings":[" "]}',
])
@pytest.mark.parametrize('daily_limit', [2, 30])
def test_consistency_review_reformats_ambiguous_result_with_original_budget(
        weekly_revision_context, first_review, daily_limit):
    import json

    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    stages, review_prompts = [], []
    sample = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')

    async def runner(prompt):
        if '验收规划 Agent' in prompt:
            stages.append('plan')
            return coverage_or_no_change(prompt)
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            stages.append('plan' if '验收规划 Agent' in prompt else 'consistency')
            review_prompts.append(prompt)
            return first_review if len(review_prompts) == 1 else validation_reply(prompt, {
                'verdict': 'pass', 'findings': [], 'validation_cases': [
                    {'name': '草稿', 'condition': '摘要优先写结果。', 'delivery': '草稿'},
                ],
            })
        if '独立审查 Agent' in prompt:
            stages.append('review')
            return REVIEW_PASS
        stages.append('draft')
        return sample

    store.set_auto(scope, True, daily_limit=daily_limit + 1)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    with store.session() as db:
        store.add_dispatch_budget(db, 'skill_auto_revision', queued['id'], 1)
    job = revisions.claim(scope, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    if daily_limit == 2:
        with store.session() as db:
            paused = revisions.read(db, queued['id'])
        assert paused['status'] == 'waiting' and paused['diagnostic'] == 'daily_dispatch_budget_exhausted'
        assert paused['checkpoint']['candidate']
        assert paused['checkpoint']['consistency_review_error']
        assert 'samples' not in paused['checkpoint']
        assert stages == ['plan', 'candidate', 'consistency']
        store.set_auto(scope, True, daily_limit=6)
        revisions.resume(skills, scope, queued['id'])
        resumed = revisions.claim(scope, 'test')
        asyncio.run(run_skill_revision(store, revisions, skills, resumed, resolve_runner=lambda _: (runner, 'test')))
    assert '上一轮返回未通过格式校验' in review_prompts[1]
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
        usage = store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)
    assert saved['status'] == 'published', saved
    assert saved['checkpoint'].get('repairs', 0) == 0
    assert 'consistency_review_error' not in saved['checkpoint']
    assert stages == ['plan', 'candidate', 'consistency', 'consistency', 'draft', 'review']
    assert usage['attempted_dispatches'] == 6


@pytest.mark.parametrize('review', [
    '{"verdict":"pass","findings":["仍需修改。"]}',
    '{"verdict":"revise","findings":[]}',
    '{"verdict":"clarify","findings":[" "]}',
])
def test_consistency_review_stops_after_two_ambiguous_results(review):
    from personal_ai.agents.experience import review_skill_revision
    from personal_ai.persistence.database import StateConflict

    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return review

    with pytest.raises(StateConflict, match='一致性审查结果格式无效'):
        asyncio.run(review_skill_revision(runner, '# 原版', '# 候选', {}))
    assert len(calls) == 2


@pytest.mark.parametrize('interruption', ['timeout', 'cancel'])
def test_consistency_format_diagnostic_survives_interrupted_retry(interruption):
    import json

    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    state = {'candidate': '# 已生成候选'}
    persisted, prompts = [], []
    sample = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')

    def save(checkpoint):
        persisted.append(json.loads(json.dumps(checkpoint)))

    async def call(stage, prompt):
        if stage == 'Skill validation plan':
            return coverage_or_no_change(prompt)
        if stage in ('Skill consistency review', 'Skill validation plan'):
            prompts.append(prompt)
            if len(prompts) == 1:
                return '{"verdict":"pass","findings":["仍需修改。"]}'
            if len(prompts) == 2:
                if interruption == 'timeout':
                    raise WorkerError('测试超时', reason='timeout')
                raise asyncio.CancelledError
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要分点。', 'delivery': '草稿'},
            ]})
        if stage == 'Weekly validation draft':
            return sample
        assert stage == 'Weekly validation review'
        return REVIEW_PASS

    async def validate(checkpoint):
        return await validate_weekly_revision(call, '# 基线', ['摘要分点。'], '已验收材料', checkpoint, save,
                                              candidate_budget=None, review_budget=None)

    with pytest.raises(WorkerError if interruption == 'timeout' else asyncio.CancelledError):
        asyncio.run(validate(state))
    resumed = persisted[-1]
    assert resumed['candidate'] == '# 已生成候选'
    assert resumed['consistency_review_error']
    assert asyncio.run(validate(resumed)) == ('pass', [])
    assert '上一轮返回未通过格式校验' in prompts[-1]
    assert 'consistency_review_error' not in resumed
    assert resumed['verified'] == ['草稿']


@pytest.mark.parametrize('status', ['failed', 'no_change'])
@pytest.mark.parametrize('change', ['feedback', 'sample', 'model'])
def test_changed_feedback_after_terminal_revision_creates_new_record(weekly_revision_context, status, change):
    store, skills, revisions, scope, project = weekly_revision_context
    feedback = '以后摘要使用三点'
    revisions.enqueue(skills, scope, project, 'test', feedback, 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'candidate': '旧候选', 'repairs': 3, 'history': [{'error': '已保存诊断'}]}
    revisions.save(job, checkpoint, status=status)
    changed = revisions.enqueue(
        skills, scope, project, 'test', '以后摘要最多两点' if change == 'feedback' else feedback,
        2 if change == 'sample' else 1,
        model_plan={'configured': {}, 'roles': {'sample': {'model': 'changed'}}} if change == 'model' else None,
    )
    assert changed['id'] != job['id']
    assert changed['status'] == 'queued'
    assert changed['checkpoint'] == {'sample_digest': sha256(f'已验收材料 {changed["ticket"]}'.encode()).hexdigest()}
    with store.session() as db:
        old = revisions.read(db, job['id'])
    assert old['status'] == status and old['checkpoint'] == checkpoint


@pytest.mark.parametrize(('review', 'expected'), [
    ({'verdict': 'pass', 'findings': []}, ('pass', [])),
    ({'verdict': 'revise', 'findings': ['修正样稿措辞。'], 'repair_target': 'sample'},
     ('redraft', ['修正样稿措辞。'])),
    ({'verdict': 'revise', 'findings': ['规则没有落实用户反馈。'], 'repair_target': 'skill'},
     ('revise', ['规则没有落实用户反馈。'])),
    ({'verdict': 'missing_evidence', 'findings': ['材料不足。']}, ('missing_evidence', ['材料不足。'])),
])
def test_sample_review_checkpoint_resumes_saved_decision_without_model_dispatch(review, expected):
    import json

    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    state = {'candidate': '# 候选', 'validation_cases': [
        {'name': '草稿', 'condition': '摘要分点。', 'delivery': '草稿',
         'sections': [{'heading': '摘要', 'structure': '列表'}]},
    ], 'samples': {'草稿': '## 摘要\n\n- 完成核对。\n'}}
    freeze_validation_state(state, '# 原版', ['以后摘要分点。'])
    calls = []

    async def call(stage, prompt):
        calls.append(stage)
        reply = review_evidence_reply(prompt, review)
        review.update(json.loads(reply))
        return reply

    def stop_after_review(checkpoint):
        if checkpoint.get('sample_reviews'):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(validate_weekly_revision(call, '# 原版', ['以后摘要分点。'], '完成核对。',
                                            state, stop_after_review,
                                            candidate_budget=None, review_budget=None))
    assert state['sample_reviews']['草稿'] == review
    assert state['verified'] == []
    assert calls == ['Weekly validation review']
    calls.clear()
    result = asyncio.run(validate_weekly_revision(call, '# 原版', ['以后摘要分点。'], '完成核对。',
                                                 state, lambda _: None,
                                                 candidate_budget=None, review_budget=None))
    assert result == expected
    assert calls == []
    assert state['verified'] == (['草稿'] if review['verdict'] == 'pass' else [])


def test_regenerated_sample_drops_previous_review_and_requires_fresh_review():
    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    state = {'candidate': '# 候选', 'validation_cases': [
        {'name': '草稿', 'condition': '摘要分点。', 'delivery': '草稿',
         'sections': [{'heading': '摘要', 'structure': '列表'}]},
    ], 'samples': {}, 'sample_reviews': {
        '草稿': {'verdict': 'revise', 'findings': ['修正旧样稿。'], 'repair_target': 'sample'},
    }, 'sample_review_errors': {'草稿': 'json_invalid'}}
    freeze_validation_state(state, '# 原版', ['以后摘要分点。'])
    calls = []

    async def call(stage, prompt):
        calls.append(stage)
        if stage == 'Weekly validation draft':
            assert '草稿' not in state['sample_reviews']
            return '## 摘要\n\n- 完成核对。\n'
        if calls.count('Weekly validation review') == 1:
            assert '上一轮样稿审查未通过格式校验' not in prompt
            return '无效的首次审查响应'
        assert '上一轮样稿审查未通过格式校验' in prompt
        return REVIEW_PASS

    result = asyncio.run(validate_weekly_revision(call, '# 原版', ['以后摘要分点。'], '完成核对。',
                                                 state, lambda _: None,
                                                 candidate_budget=None, review_budget=None))
    assert result == ('pass', [])
    assert calls == ['Weekly validation draft', 'Weekly validation review', 'Weekly validation review']
    assert state['sample_reviews']['草稿'] == {'verdict': 'pass', 'findings': []}


@pytest.mark.parametrize('saved_sample', ['valid', 'invalid', 'missing', 'missing_review'])
def test_revision_rechecks_previously_verified_sample_before_publish(weekly_revision_context, saved_sample):
    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    sample = '## 摘要\n\n- 完成核对。\n'
    saved = '## 摘要\n\n完成核对。\n' if saved_sample == 'invalid' else sample
    revisions.save(job, freeze_validation_state(job['checkpoint'] | {
        'candidate': '# 周报\n\n摘要分点。', 'validation_contract': validation_contract(),
        'validation_cases': [{'name': '草稿', 'condition': '摘要分点。', 'delivery': '草稿',
                              'sections': [{'heading': '摘要', 'structure': '列表'}]}],
        'samples': {} if saved_sample == 'missing' else {'草稿': saved}, 'verified': ['草稿'],
        'sample_reviews': {} if saved_sample == 'missing_review' else {'草稿': {'verdict': 'pass', 'findings': []}},
    }, skills.get(job['parent'])['markdown'], job['feedback']), status='waiting', diagnostic='service_interrupted')
    revisions.resume(skills, scope, queued['id'])
    job = revisions.claim(scope, 'test')
    calls = []

    async def runner(prompt):
        if '独立审查 Agent' in prompt:
            calls.append('review')
            return REVIEW_PASS
        calls.append('draft')
        return sample

    asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        result = revisions.read(db, queued['id'])
    assert result['status'] == 'published'
    assert result['checkpoint']['samples'] == {'草稿': sample}
    assert result['checkpoint']['verified'] == ['草稿']
    assert calls == {'valid': [], 'invalid': ['draft', 'review'], 'missing': ['draft', 'review'],
                     'missing_review': ['review']}[saved_sample]
    assert result['published_version'] == skills.project_binding(scope, project)


@pytest.mark.parametrize(('samples', 'reviews'), [
    ({}, {'草稿': {'verdict': 'pass', 'findings': []}}),
    ({'草稿': '一份样稿'}, {}),
    ({'草稿': '一份样稿'}, {'草稿': {'verdict': 'missing_evidence', 'findings': ['缺少材料']}}),
])
def test_publish_rejects_incomplete_sample_evidence(weekly_revision_context, samples, reviews):
    from personal_ai.persistence.database import StateConflict

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要分点。', 1)
    job = revisions.claim(scope, 'test')
    checkpoint = {'candidate': '# 周报', 'validation_cases': [{'name': '草稿'}], 'verified': ['草稿'],
                  'samples': samples, 'sample_reviews': reviews}
    with pytest.raises(StateConflict, match='全部样稿条件'):
        revisions.publish(skills, job, freeze_validation_state(checkpoint, skills.get(job['parent'])['markdown'], job['feedback']), '已验收材料 1')
    assert skills.project_binding(scope, project) is None
    with store.session() as db:
        assert revisions.read(db, job['id'])['published_version'] is None


@pytest.mark.parametrize(('decision', 'daily_limit', 'crash_after_stage'), [
    ('pass', 30, None), ('pass', 4, None), ('redraft', 30, None),
    ('redraft', 4, None), ('missing_evidence', 4, None),
    ('missing_priority', 4, 'Weekly validation review'),
    ('pass', 30, 'Skill candidate'), ('pass', 30, 'Skill consistency review'),
    ('pass', 30, 'Weekly validation draft'), ('pass', 4, 'Weekly validation review'),
    ('retry_pass', 5, 'Weekly validation review'),
    ('retry_invalid', 30, 'Weekly validation review'),
    ('retry_invalid', 30, 'Skill consistency review'),
])
def test_saved_revision_result_survives_restart_without_duplicate_dispatch(
        weekly_revision_context, monkeypatch, decision, daily_limit, crash_after_stage):
    import json

    from personal_ai.application.skill_revision_service import run_skill_revision
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    stages = []
    retry_stage = {'Weekly validation review': 'review', 'Skill consistency review': 'consistency'}.get(crash_after_stage)
    test_retry = decision in ('retry_pass', 'retry_invalid')

    def invalid_reply(stage):
        return test_retry and stage == retry_stage and (stages.count(stage) == 1 or decision == 'retry_invalid')

    sample = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n')

    if decision == 'missing_priority':
        sample += '\n- **提交结果**：完成核对后提交。\n'

    async def runner(prompt):
        if '验收规划 Agent' in prompt:
            stages.append('plan')
            return coverage_or_no_change(prompt)
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            return validation_reply(prompt, {'original': '每点单独成行。', 'replacement': '每点单独成行，优先写结果。'})
        if '一致性审查 Agent' in prompt or '验收规划 Agent' in prompt:
            stages.append('plan' if '验收规划 Agent' in prompt else 'consistency')
            if invalid_reply('consistency'):
                return '{}'
            return validation_reply(prompt, {'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '草稿', 'condition': '摘要优先写结果。', 'delivery': '草稿'},
            ]})
        if '独立审查 Agent' in prompt:
            stages.append('review')
            if invalid_reply('review'):
                return '{}'
            if decision == 'redraft' and stages.count('review') == 1:
                return review_evidence_reply(prompt, {'verdict': 'revise', 'findings': ['修正样稿措辞。'], 'repair_target': 'sample'})
            if decision in ('missing_evidence', 'missing_priority'):
                return review_evidence_reply(prompt, {'verdict': 'missing_evidence', 'findings': ['材料缺少对应记录。']})
            return REVIEW_PASS
        stages.append('draft')
        return sample

    save = revisions.save
    interrupted = False

    def cancel_after_saved_review(job, checkpoint, **kwargs):
        nonlocal interrupted
        save(job, checkpoint, **kwargs)
        if not interrupted and checkpoint.get('sample_reviews'):
            interrupted = True
            raise asyncio.CancelledError

    class SimulatedCrash(BaseException):
        pass

    finish_call = store.finish_call

    def crash_after_call(*args, **kwargs):
        finish_call(*args, **kwargs)
        with store.session() as db:
            stage, = db.execute('SELECT stage FROM model_calls WHERE id=?', (args[0],)).fetchone()
        if stage == crash_after_stage and (not test_retry or stages.count(retry_stage) == 2):
            raise SimulatedCrash

    if crash_after_stage:
        monkeypatch.setattr(store, 'finish_call', crash_after_call)
    else:
        monkeypatch.setattr(revisions, 'save', cancel_after_saved_review)
    store.set_auto(scope, True, daily_limit=daily_limit + 1)
    if daily_limit == 4:
        revisions.configure(scope, '尚未验证项目', WEEKLY, True)
        incomplete = revisions.enqueue(skills, scope, '尚未验证项目', 'test', '以后摘要分点。', 1)
        earlier = revisions.claim(scope, 'test')
        revisions.save(earlier, {}, status='waiting')
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写结果。', 1)
    with store.session() as db:
        store.add_dispatch_budget(db, 'skill_auto_revision', queued['id'], 1)
    job = revisions.claim(scope, 'test')
    with pytest.raises(SimulatedCrash if crash_after_stage else asyncio.CancelledError):
        asyncio.run(run_skill_revision(store, revisions, skills, job, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        paused = revisions.read(db, queued['id'])
        if crash_after_stage:
            assert paused['status'] == 'running'
            assert paused['checkpoint']['completed_call']['request']['stage'] == crash_after_stage
            if crash_after_stage == 'Weekly validation review':
                requests = paused['checkpoint']['sample_review_requests']['草稿']
                assert requests[-1] == paused['checkpoint']['completed_call']['request']['prompt_sha256']
                assert len(requests) == stages.count('review')
            assert db.execute('SELECT stop_reason FROM model_calls ORDER BY id DESC LIMIT 1').fetchone()[0] == 'completed'
        else:
            assert paused['status'] == 'queued' and paused['diagnostic'] == 'service_stopped'
            assert paused['checkpoint']['sample_reviews']['草稿']
        assert store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)['attempted_dispatches'] == len(stages)
    monkeypatch.setattr(store, 'finish_call', finish_call)

    if daily_limit == 4:
        revisions.resume(skills, scope, incomplete['id'])
        assert store.automatic_usage()['used'] == daily_limit + 1
    revisions = AutoRevisions(store)
    save = revisions.save

    def check_review_binding(job, checkpoint, **kwargs):
        assert checkpoint.get('sample_reviews', {}).keys() <= checkpoint.get('samples', {}).keys()
        save(job, checkpoint, **kwargs)

    monkeypatch.setattr(revisions, 'save', check_review_binding)
    resumed = revisions.claim(scope, 'test')
    assert resumed is not None and resumed['id'] == queued['id']
    asyncio.run(run_skill_revision(store, revisions, skills, resumed, resolve_runner=lambda _: (runner, 'test')))
    with store.session() as db:
        result = revisions.read(db, queued['id'])
        usage = store.usage(db, 'skill_auto_revision', queued['id'], reveal=True)
    if decision == 'retry_invalid':
        assert result['status'] == 'waiting', result
        assert '审查结果格式无效' in result['diagnostic']
        assert result['published_version'] is None
    elif decision in ('missing_evidence', 'missing_priority') or (decision == 'redraft' and daily_limit == 4):
        assert result['status'] == 'waiting', result
        if decision == 'redraft':
            assert result['diagnostic'] == 'daily_dispatch_budget_exhausted'
            checkpoint = result['checkpoint']
            assert '草稿' not in checkpoint['samples']
            assert '草稿' not in checkpoint['sample_reviews']
            previous = checkpoint['validation_history'][-1]
            assert previous['case'] == '草稿' and previous['sample']
            assert previous['review']['verdict'] == 'revise'
        else:
            assert result['diagnostic'].endswith('材料缺少对应记录。')
            if decision == 'missing_priority':
                assert '下一步' in result['diagnostic']
        assert result['published_version'] is None
    else:
        assert result['status'] == 'published', result
    assert 'completed_call' not in result['checkpoint']
    if crash_after_stage == 'Weekly validation review' and decision != 'redraft':
        assert result['checkpoint']['sample_review_requests']['草稿'] == requests
    expected = ['plan', 'candidate', 'consistency', 'draft', 'review']
    if test_retry:
        if retry_stage == 'consistency':
            expected = ['plan', 'candidate', 'consistency', 'consistency']
        else:
            expected += ['review']
    if decision == 'redraft':
        if daily_limit > 4:
            expected += ['draft', 'review']
        assert result['checkpoint']['repairs'] == 1
        assert result['checkpoint']['history'][-1]['repair_target'] == 'sample'
        assert result['checkpoint']['history'][-1]['stage'] == 'Weekly validation review'
    assert stages == expected
    assert usage['attempted_dispatches'] == len(expected)
    if daily_limit == 4:
        assert revisions.claim(scope, 'test') is None
        with store.session() as db:
            assert revisions.read(db, incomplete['id'])['status'] == 'queued'


def test_saved_revision_reply_survives_budget_pause_after_prompt_change(weekly_revision_context):
    from personal_ai.application.skill_revision_service import run_skill_revision

    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=1)
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要优先写核对结果。', 1)
    job = revisions.claim(scope, 'test')
    completed = {'request': {'stage': 'Skill candidate', 'model': 'test', 'prompt_sha256': '旧提示'},
                 'text': '{"original":"每点单独成行。","replacement":"旧候选。"}'}
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Skill candidate',
                            budget=(job['id'], 'validation', 3), automatic=True)
    store.finish_call(call, 'completed', 80, 1, save_result=lambda db: revisions.save(
        job, {'completed_call': completed}, db=db, status='queued'))
    seen = []

    async def runner(prompt):
        seen.append(prompt)
        return coverage_or_no_change(prompt)

    resolver = lambda _: (runner, 'test')
    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'), resolve_runner=resolver))
    assert seen == []
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
        assert saved['status'] == 'waiting' and saved['diagnostic'] == 'daily_dispatch_budget_exhausted'
        assert saved['checkpoint']['completed_call'] == completed
        assert store.usage(db, 'skill_auto_revision', queued['id'], reveal=False)['attempted_dispatches'] == 1
    store.set_auto(scope, True, daily_limit=4)
    resumed = revisions.resume(skills, scope, queued['id'])
    assert resumed['id'] == queued['id'] and resumed['checkpoint']['completed_call'] == completed
    asyncio.run(run_skill_revision(store, revisions, skills, revisions.claim(scope, 'test'), resolve_runner=resolver))
    assert len(seen) == 3
    with store.session() as db:
        saved = revisions.read(db, queued['id'])
        assert saved['status'] == 'no_change' and 'completed_call' not in saved['checkpoint']
        assert store.usage(db, 'skill_auto_revision', queued['id'], reveal=False)['attempted_dispatches'] == 4


@pytest.mark.parametrize(('reason', 'daily_limit'), [
    ('dispatch_budget_exhausted', 3), ('dispatch_budget_exhausted', 4),
    ('daily_dispatch_budget_exhausted', 3), ('daily_dispatch_budget_exhausted', 4),
    ('service_interrupted', 4),
])
@pytest.mark.parametrize(('project_enabled', 'source_enabled'), [(True, True), (False, True), (True, False), (False, False)])
def test_revision_budget_notice_uses_current_daily_limit(
        weekly_revision_context, tmp_path, reason, daily_limit, project_enabled, source_enabled):
    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要先写结果。', 1)
    job = revisions.claim(scope, 'test')
    validation_limit = 3 if reason == 'dispatch_budget_exhausted' else 5
    checkpoint = {'stage': 'Skill consistency review', 'previous_planned_calls': validation_limit - 3}
    for _ in range(3):
        call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', checkpoint['stage'],
                                automatic=True, budget=(job['id'], 'validation', validation_limit))
        store.finish_call(call, 'completed', 10, 0)
    revisions.save(job, checkpoint, status='waiting', diagnostic=reason)
    store.set_auto(scope, source_enabled, daily_limit=daily_limit)
    revisions.configure(scope, project, WEEKLY, project_enabled)
    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    with TestClient(create_app(tmp_path, research, 'test-token', weekly_inbox=weekly), headers=AUTH) as client:
        item, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                 if item['type'] == 'skill_auto_revision']
        assert item['reason'] == reason
        assert ('恢复每日额度' in item['action']) == (daily_limit == 3)
        assert ('--extra-calls' in item['action']) == (reason == 'dispatch_budget_exhausted')
        assert item['daily_budget']['limit'] == daily_limit
        assert item['validation_budget'] == {'used': 3, 'limit': validation_limit}
        assert item['usage']['attempted_dispatches'] == 3
        diagnosis = client.get(f"/skills/auto-revisions/{queued['id']}/diagnose?source=weekly").raise_for_status().json()
        assert diagnosis['category'] == 'external_condition'
        assert ('恢复每日额度' in diagnosis['next_action']) == (daily_limit == 3)
        assert ('--extra-calls' in diagnosis['next_action']) == (reason == 'dispatch_budget_exhausted')
        assert f"resume-skill-revision {queued['id']}" in diagnosis['next_action']
        assert diagnosis['usage']['attempted_dispatches'] == 3
        for action in (item['action'], diagnosis['next_action']):
            assert ('恢复项目的修订发布授权' in action) is not project_enabled
            assert ('恢复周报收件箱模型授权' in action) is not source_enabled
        assert diagnosis['authorization']['project_enabled'] is project_enabled
        assert diagnosis['authorization']['source_enabled'] is source_enabled
        assert diagnosis['validation_budget'] == item['validation_budget']
        assert diagnosis['daily_budget'] == item['daily_budget']
        if not project_enabled:
            assert client.post(f"/skills/auto-revisions/{queued['id']}/resume?source=weekly").status_code == 409
    with service_db.session() as db:
        saved = revisions.read(db, queued['id'])
        assert (saved['status'], saved['diagnostic'], saved['checkpoint']) == ('waiting', reason, checkpoint)
        assert service_db.usage(db, 'skill_auto_revision', queued['id'], reveal=False)['attempted_dispatches'] == 3


def test_attention_reports_queued_revision_blocked_by_daily_budget(weekly_revision_context, tmp_path):
    from time import monotonic, sleep

    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=1)
    queued = revisions.enqueue(skills, scope, project, 'test', '摘要先写结果。', 1)
    prior = store.start_call('test', 1, 1, '', 'test', '测试已用额度', automatic=True)
    store.finish_call(prior, 'completed', 10, 0)
    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return coverage_or_no_change(prompt)

    with TestClient(create_app(tmp_path, research, 'test-token', runner, weekly_inbox=weekly), headers=AUTH) as client:
        item, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                 if item.get('revision_id') == queued['id']]
        assert item['status'] == 'queued' and item['reason'] == 'daily_dispatch_budget_exhausted'
        assert '调度器将自动继续' in item['action']
        assert item['daily_budget'] == service_db.automatic_usage()
        assert item['usage']['attempted_dispatches'] == 0 and calls == []
        with service_db.session() as db:
            assert revisions.read(db, queued['id']) == queued
        client.post('/inbox/pause?source=weekly').raise_for_status()
        assert not any(item.get('revision_id') == queued['id'] for item in
                       client.get('/attention?source=weekly').raise_for_status().json())
        client.put('/inbox/policy?source=weekly', json={'enabled': True, 'reviewed_and_authorized': True,
                                                        'daily_model_limit': 4}).raise_for_status()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with service_db.session() as db:
                result = revisions.read(db, queued['id'])
            if result['status'] == 'no_change':
                break
            sleep(0.02)
        assert result['status'] == 'no_change' and result['generation'] == queued['generation']
        assert len(calls) == 3


@pytest.mark.parametrize(('section', 'table', 'valid'), [
    ('项目状态', '| 项目 | 状态 |\n| 核对 | 完成 |', False),
    ('项目状态', '| 子项目说明 | 状态备注 |\n| --- | --- |', False),
    ('项目状态', '| 项目 | 状态 | 依据 |\n| --- | --- |', False),
    ('项目状态', '项目 | 状态 | 依据\n:--- | ---: | ---\n核对 | 完成 | 日志', True),
    ('项目状态', '| 项目 | 状态 | 标签 \\| 环境 |\n| --- | --- | --- |', True),
    ('风险', '| 风险 | 优先级 | 影响 |\n\n| --- | --- | --- |', False),
    ('风险', '| 风险 | 优先级 | 影响 |\n| --- | --- | --- |', True),
    ('项目状态', '```markdown\n| 项目 | 状态 |\n| --- | --- |\n```', False),
    ('风险', '~~~~md\n~~~\n| 风险 | 优先级 | 影响 |\n| --- | --- | --- |\n~~~~', False),
    ('项目状态', '```text\n说明\n```\n\n| 项目 | 状态 |\n| --- | --- |', True),
])
def test_weekly_base_layout_checks_renderable_tables(section, table, valid):
    from personal_ai.workflows.weekly.revision import format_findings

    tables = {'项目状态': '| 项目 | 状态 |\n| --- | --- |\n| 核对 | 完成 |', '风险': ''}
    tables[section] = table
    sample = (f'## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n{tables["项目状态"]}\n\n'
              f'## 本周进展\n\n### 完成核对\n\n## 风险\n\n{tables["风险"]}\n\n## 下一步\n')
    assert (format_findings(sample) == []) is valid


@pytest.mark.parametrize(('table', 'valid'), [
    ('| 事项 | 结果 |\n| --- | --- |', True),
    ('事项 | 结果\n--- | :---:', True),
    ('| 事项 | 结果 |\n| --- | --- | --- |', False),
    ('| 事项 | 结果 |\n\n| --- | --- |', False),
])
def test_weekly_review_defined_layout_checks_renderable_tables(table, valid):
    from personal_ai.workflows.weekly.revision import format_findings

    layout = [{'heading': '项目概况', 'structure': '表格', 'columns': ['事项', '结果'], 'allow_empty': False}]
    assert (format_findings(f'## 项目概况\n\n{table}\n', layout) == []) is valid


@pytest.mark.parametrize(('wrap', 'progress', 'valid'), [
    ('', '### 完成核对\n\n```markdown\n## 不属于周报的示例\n```', True),
    ('', '```markdown\n### 只在代码块中出现的标题\n```', False),
    ('```markdown\n', '### 完成核对', False),
    ('~~~~markdown\n', '### 完成核对', False),
])
def test_weekly_layout_uses_visible_headings(wrap, progress, valid):
    from personal_ai.workflows.weekly.revision import format_findings

    sample = (f'{wrap}## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              f'| 核对 | 完成 |\n\n## 本周进展\n\n{progress}\n\n## 风险\n\n## 下一步\n')
    assert (format_findings(sample) == []) is valid


@pytest.mark.parametrize('valid', [False, True])
@pytest.mark.parametrize('recovery', ['restart', 'restore'])
def test_recovery_checks_saved_sample_before_daily_budget(weekly_revision_context, valid, recovery):
    from personal_ai.application.skill_revision_service import run_skill_revision
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=1)
    revision = revisions.enqueue(skills, scope, project, 'test', '以后摘要用列表。', 1)
    job = revisions.claim(scope, 'test')
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation draft',
                            budget=(job['id'], 'validation', 5), automatic=True)
    store.finish_call(call, 'completed', 10, 0)
    sample = '## 摘要\n\n- 完成核对。\n' if valid else '## 摘要\n\n完成核对。\n'
    checkpoint = {'validation_contract': validation_contract(), 'stage': 'Weekly validation draft', 'candidate': '# 候选', 'samples': {'草稿': sample},
                  'validation_cases': [{'name': '草稿', 'condition': '摘要用列表。', 'delivery': '草稿',
                                        'sections': [{'heading': '摘要', 'structure': '列表'}]}]}
    freeze_validation_state(checkpoint, skills.get(job['parent'])['markdown'], job['feedback'])
    if recovery == 'restore':
        revisions.save(job, checkpoint, status='waiting', diagnostic='authorization_required_after_restore')
    else:
        revisions.save(job, checkpoint)

    async def runner(_):
        pytest.fail('每日额度耗尽时不应派发模型')

    restarted = AutoRevisions(store)
    if recovery == 'restore':
        assert restarted.claim(scope, 'test') is None
        restarted.resume(skills, scope, revision['id'])
    resumed = restarted.claim(scope, 'test')
    assert resumed is not None and resumed['id'] == revision['id']
    asyncio.run(run_skill_revision(store, restarted, skills, resumed, resolve_runner=lambda _: (runner, 'test')))
    saved, = restarted.attention(skills, scope)
    assert (saved['status'], saved['diagnostic']) == ('waiting', 'daily_dispatch_budget_exhausted')
    assert saved['usage']['attempted_dispatches'] == 1
    assert saved['checkpoint']['candidate'] == '# 候选'
    assert saved['checkpoint']['samples'] == {'草稿': sample}
    assert saved['checkpoint']['stage'] == 'Weekly validation review'
    assert saved['checkpoint'].get('repairs', 0) == 0
    assert not saved['checkpoint'].get('history')
    assert restarted.claim(scope, 'test') is None


def test_recovery_keeps_missing_sample_queued_until_daily_budget_returns(weekly_revision_context):
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    store.set_auto(scope, True, daily_limit=1)
    revision = revisions.enqueue(skills, scope, project, 'test', '以后摘要用列表。', 1)
    job = revisions.claim(scope, 'test')
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation draft',
                            budget=(job['id'], 'validation', 5), automatic=True)
    store.finish_call(call, 'completed', 10, 0)
    checkpoint = {'candidate': '# 候选', 'samples': {}, 'verified': ['草稿'],
                  'validation_cases': [{'name': '草稿', 'condition': '摘要用列表。', 'delivery': '草稿'}]}
    revisions.save(job, checkpoint)

    restarted = AutoRevisions(store)
    assert restarted.claim(scope, 'test') is None
    notice, = restarted.attention(skills, scope, service_model='test', budget_blocked_model='test')
    assert (notice['status'], notice['diagnostic']) == ('queued', 'daily_dispatch_budget_exhausted')
    assert notice['checkpoint'] == checkpoint
    assert notice['usage']['attempted_dispatches'] == 1

    store.set_auto(scope, True, daily_limit=2)
    resumed = restarted.claim(scope, 'test')
    assert (resumed['id'], resumed['generation']) == (revision['id'], job['generation'])
    assert resumed['checkpoint'] == checkpoint


@pytest.mark.parametrize('changed', ['review_profile', 'responses_reasoning', 'service_model'])
def test_resume_rejects_changed_model_before_adding_calls(weekly_revision_context, tmp_path, monkeypatch, changed):
    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    defaults = {'base_url': 'http://127.0.0.1:1/v1', 'protocol': 'openai-responses',
                'credential_env': 'FIXTURE_API_KEY', 'context_window': 16000, 'max_output_tokens': 4096}
    models = {'default': defaults | {'endpoint': 'fixture', 'model': 'test'},
              'review': defaults | {'endpoint': 'review', 'model': 'test'}}
    previous = ModelCatalog.model_validate({'default': 'default', 'models': models})
    if changed == 'review_profile':
        models['review'] = models['review'] | {'max_output_tokens': 8192}
    if changed == 'responses_reasoning':
        models['default'] = models['default'] | {'responses_reasoning': True}
    active_alias = 'review' if changed == 'service_model' else 'default'
    current = ModelCatalog.model_validate({'default': active_alias, 'models': models})
    monkeypatch.setenv('FIXTURE_API_KEY', 'fixture-key')
    runner = current.runner(tmp_path, active_alias, workspace=None)
    identity = 'personal-fixture/test'
    store.set_auto(scope, True, identity, daily_limit=8)
    configured = {'review': 'review'}
    revisions.configure(scope, project, WEEKLY, True, models=configured)
    plan = {'configured': configured, 'roles': {'candidate': previous.selection('default'),
                                              'sample': previous.selection('default'),
                                              'review': previous.selection('review')}}
    queued = revisions.enqueue(skills, scope, project, identity, '以后摘要用列表。', 1, model_plan=plan)
    job = revisions.claim(scope, identity)
    for _ in range(3):
        call = store.start_call('skill_auto_revision', job['id'], 1, '', identity, 'Skill consistency review',
                                automatic=True, budget=(job['id'], 'validation', 3))
        store.finish_call(call, 'output_limit', 10, 0)
    checkpoint = {'candidate': '# 已保存候选', 'stage': 'Skill consistency review'}
    revisions.save(job, checkpoint, status='waiting', diagnostic='output_limit')
    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    with TestClient(create_app(tmp_path, research, 'test-token', runner, model_id=f'{runner.provider}/{runner.model}',
                               weekly_inbox=weekly, model_catalog=current), headers=AUTH) as client:
        response = client.post(f'/skills/auto-revisions/{queued["id"]}/resume',
                               params={'source': 'weekly', 'extra_calls': 1})
        assert response.status_code == 409
        expected = '恢复提交时的服务模型' if changed == 'service_model' else '冻结的模型配置已变化'
        assert expected in response.json()['detail']
        item, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                 if item.get('revision_id') == queued['id']]
        assert expected in item['action']
        assert 'resume-skill-revision' not in item['action']
    with service_db.session() as db:
        saved = revisions.read(db, job['id'])
        assert (saved['status'], saved['diagnostic'], saved['generation'], saved['checkpoint']) == (
            'waiting', 'output_limit', job['generation'], checkpoint)
        assert service_db.dispatch_budget(db, 'skill_auto_revision', job['id'], 'validation', 3) == {'used': 3, 'limit': 3}


def test_attention_keeps_queued_revision_visible_after_service_model_switch(weekly_revision_context, tmp_path):
    from time import monotonic, sleep

    from personal_ai.persistence.database import Store

    store, skills, revisions, scope, project = weekly_revision_context
    queued = revisions.enqueue(skills, scope, project, 'test', '以后摘要用列表。', 1)
    service_db = Store(tmp_path / 'tickets.sqlite3')
    with store.session() as source, service_db.session() as target:
        source.backup(target)
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()

    async def runner(prompt):
        pytest.fail('切换服务模型后不得派发旧模型的修订')

    with TestClient(create_app(tmp_path, research, 'test-token', runner, model_id='another-model',
                               weekly_inbox=weekly), headers=AUTH) as client:
        item, = [item for item in client.get('/attention?source=weekly').raise_for_status().json()
                 if item.get('revision_id') == queued['id']]
        assert (item['status'], item['reason']) == ('queued', 'service_model_changed')
        assert '恢复提交时的服务模型' in item['action']
        assert item['usage']['attempted_dispatches'] == 0
    with service_db.session() as db:
        assert revisions.read(db, queued['id']) == queued

    calls = []

    async def original_runner(prompt):
        calls.append(prompt)
        return coverage_or_no_change(prompt)

    with TestClient(create_app(tmp_path, research, 'test-token', original_runner, interval=0.02,
                               weekly_inbox=weekly), headers=AUTH) as client:
        deadline = monotonic() + 3
        while True:
            item = client.get(f'/skills/auto-revisions/{queued["id"]}?source=weekly').raise_for_status().json()
            if item['status'] == 'no_change' or monotonic() >= deadline:
                break
            sleep(0.02)
        assert item['status'] == 'no_change' and item['generation'] == queued['generation']
        assert len(calls) == item['usage']['attempted_dispatches'] == 3


@pytest.mark.parametrize('custom_layout', [False, True])
@pytest.mark.parametrize('verdict', ['missing_evidence', 'pass', 'revise'])
def test_omitted_action_priority_reaches_evidence_review_without_bypassing_format(verdict, custom_layout):
    import json

    from personal_ai.workflows.weekly.revision import validate_weekly_revision

    sample = ('## 摘要\n\n- 完成核对。\n\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n'
              '| 核对 | 完成 |\n\n## 本周进展\n\n### 完成核对\n\n## 风险\n\n## 下一步\n'
              '\n- **提交结果**：完成核对后提交。\n')
    state = {'candidate': '# 候选', 'validation_cases': [
        {'name': '正式稿', 'condition': '正式稿的下一步按模板写。', 'delivery': '正式稿'},
    ], 'samples': {'正式稿': sample}}
    if custom_layout:
        state['validation_cases'][0]['sections'] = [{'heading': '下一步', 'structure': '行动列表'}]
        state['samples']['正式稿'] = '## 下一步' + sample.split('## 下一步', 1)[1]
    freeze_validation_state(state, '# 基线', ['正式稿按模板写。'])
    missing = ['原记录未说明需要提交哪份结果，无法核对行动对象。']
    stages = []

    async def call(stage, prompt):
        stages.append(stage)
        assert '缺少优先级标签时也须核对候选是否包含该要求' in prompt
        assert '不得仅因原文没有 P0/P1/P2 就判定缺少证据' in prompt
        if verdict == 'revise':
            return review_evidence_reply(prompt, {'verdict': verdict, 'findings': ['保留提交前的核对条件。'], 'repair_target': 'sample'})
        return review_evidence_reply(prompt, {'verdict': verdict, 'findings': missing if verdict == 'missing_evidence' else []})

    result, findings = asyncio.run(validate_weekly_revision(
        call, '# 基线', ['正式稿按模板写。'], '完成核对后提交结果。', state, lambda _: None,
        candidate_budget=None, review_budget=None))
    assert stages == ['Weekly validation review']
    assert not state['verified']
    if verdict == 'missing_evidence':
        assert result == 'missing_evidence' and findings[1:] == missing
        assert '下一步' in findings[0]
    else:
        assert result == 'redraft'
        assert state['redraft_case'] == '正式稿'
        assert '下一步' in findings[0]
        if verdict == 'revise':
            assert findings[1:] == ['保留提交前的核对条件。']


@pytest.mark.parametrize('status', ['queued', 'running', 'waiting'])
def test_rollback_marks_dependent_revision_for_revalidation(weekly_revision_context, status):
    from personal_ai.persistence.database import StateConflict

    store, skills, revisions, scope, project = weekly_revision_context
    revisions.enqueue(skills, scope, project, 'test', '以后摘要分点。', 1)
    first = revisions.claim(scope, 'test')
    verified = {'candidate': '# 周报\n\n摘要分点。', 'verified': ['草稿'],
                'validation_cases': [{'name': '草稿'}], 'samples': {'草稿': '一份样稿'},
                'sample_reviews': {'草稿': {'verdict': 'pass', 'findings': []}}}
    published = revisions.publish(skills, first, freeze_validation_state(verified, skills.get(first['parent'])['markdown'], first['feedback']), '已验收材料 1')
    active = revisions.diagnose(skills, scope, first['id'])
    assert active['published_version'] == active['active_version'] == published
    assert '当前生效' in active['next_action']
    dependent = revisions.enqueue(skills, scope, project, 'test', '以后摘要最多三点。', 1)
    repair_progress = {'repairs': 2, 'history': [{'error': '摘要遗漏事项', 'stage': 'Weekly validation review'}]}
    if status != 'queued':
        running = revisions.claim(scope, 'test')
        revisions.save(running, running['checkpoint'] | repair_progress | {'stage': 'Skill candidate'}, status=status)
        call = store.start_call('skill_auto_revision', dependent['id'], 3, '', 'test', 'Skill candidate',
                                budget=(dependent['id'], 'validation', 3), automatic=True)
        store.finish_call(call, 'completed', 20, 4)
    before = revisions.status(skills, scope, dependent['id'])
    revisions.configure(scope, '其他项目', WEEKLY, True)
    unrelated = revisions.enqueue(skills, scope, '其他项目', 'test', '摘要只写结果。', 1)

    assert revisions.rollback(skills, scope, first['id']) == WEEKLY
    historical = revisions.diagnose(skills, scope, first['id'])
    assert (historical['status'], historical['published_version'], historical['active_version']) == (
        'published', published, WEEKLY,
    )
    assert '历史发布版本' in historical['next_action']
    assert historical['usage'] == active['usage']
    exported = revisions.status(skills, scope, first['id'], include_artifacts=True)
    rollback = exported['artifacts']['decision_history'][-1]
    assert rollback['reason'] == 'publication_rollback'
    assert rollback['from_version'] == published and rollback['to_version'] == WEEKLY
    assert rollback['at'] and historical['last_rollback'] == rollback
    with pytest.raises(StateConflict, match='仅可回滚当前生效'):
        revisions.rollback(skills, scope, first['id'])
    assert revisions.status(skills, scope, first['id'], include_artifacts=True)['artifacts']['decision_history'] == [rollback]
    if status == 'running':
        revisions.save(running, {'candidate': '回滚前派发的旧候选'})
    after, = revisions.attention(skills, scope)
    expected_checkpoint = dependent['checkpoint']
    if status != 'queued':
        expected_checkpoint |= repair_progress | {'stage': 'Skill candidate'}
    assert after['checkpoint'] == expected_checkpoint
    assert after['id'] == dependent['id'] and after['parent'] == published
    assert (after['status'], after['diagnostic']) == ('waiting', '项目当前生效 Skill 已变化')
    assert after['generation'] == before['generation'] and after['usage'] == before['usage']
    with pytest.raises(StateConflict, match='项目当前生效 Skill 已变化'):
        revisions.resume(skills, scope, dependent['id'])
    assert revisions.claim(scope, 'test')['id'] == unrelated['id']

    rebased = revisions.enqueue(skills, scope, project, 'test', '以后摘要最多三点。', 1)
    assert rebased['id'] == dependent['id'] and rebased['parent'] == WEEKLY
    assert rebased['status'] == 'queued' and 'stage' not in rebased['checkpoint']
    if status != 'queued':
        assert {k: v for k, v in rebased['checkpoint'].items() if k != 'decision_history'} == {'sample_digest': dependent['checkpoint']['sample_digest']} | repair_progress
        assert rebased['checkpoint']['decision_history'][-1]['checkpoint']['stage'] == 'Skill candidate'
        assert revisions.status(skills, scope, dependent['id'])['usage']['attempted_dispatches'] == 1


def test_budget_resumed_review_keeps_safe_evidence_diagnosis(tmp_path):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '独立审查 Agent' in prompt:
            return '{"verdict":"revise","findings":["业务原文不应进入安全诊断"]}'
        return '## 风险\n| 04 | 真实输入未验证 |'

    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.03, weekly_inbox=weekly),
                    headers=AUTH) as client:
        client.put('/inbox/policy?source=weekly', json={**AUTHORIZE_WEEKLY, 'daily_model_limit': 1}).raise_for_status()
        (weekly / 'source.md').write_text('04仅验证demo。')
        paused = wait_status(client, 1, 'budget_paused')
        assert paused['usage']['attempted_dispatches'] == 1
        client.put('/inbox/policy?source=weekly', json={**AUTHORIZE_WEEKLY, 'daily_model_limit': 2}).raise_for_status()
        client.post('/tickets/1/queue?source=weekly').raise_for_status()
        failed = wait_status(client, 1, 'failed')
        assert failed['usage']['attempted_dispatches'] == 2
        assert failed['draft'] == '## 风险\n| 04 | 真实输入未验证 |'
        assert 'review_evidence_coverage' in failed['events'][-1]['detail']
        assert '"findings_count": 1' in failed['events'][-1]['detail']
        assert '"missing_indices": [0]' in failed['events'][-1]['detail']
        assert '业务原文不应进入安全诊断' not in failed['events'][-1]['detail']
        assert failed['review'] is None
        assert len(calls) == 2


def test_runtime_origin_freezes_history_without_resetting_repair_budget(weekly_revision_context):
    import json
    from personal_ai.persistence.database import StateConflict
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    first = {'task_id': 3, 'artifact_id': 5, 'content': '原回复', 'content_sha256': 'digest-one'}
    job = revisions.enqueue(skills, scope, project, 'test', '摘要分点', None, runtime_origin=first)
    assert revisions.enqueue(skills, scope, project, 'test', '摘要分点', None, runtime_origin=first)['generation'] == 1
    assert AutoRevisions(store).status(skills, scope, job['id'])['runtime_origin'] == {
        key: value for key, value in first.items() if key != 'content'}
    with store.session() as db:
        db.execute('UPDATE skill_auto_revisions SET checkpoint=? WHERE id=?',
                   (json.dumps({'repairs': 2, 'validation_limit_override': 8}), job['id']))
    second = first | {'artifact_id': 6, 'content': '新回复'}
    updated = revisions.enqueue(skills, scope, project, 'test', '摘要分点', None, runtime_origin=second)
    assert updated['id'] == job['id'] and updated['generation'] == 2
    assert updated['runtime_origin'] == second
    assert updated['checkpoint']['repairs'] == 2
    assert updated['checkpoint']['validation_limit_override'] == 8
    assert updated['checkpoint']['decision_history'][0]['runtime_origin'] == first
    assert revisions.status(skills, scope, job['id'], include_artifacts=True)['artifacts']['runtime_origin'] == second
    with store.session() as db:
        db.execute('UPDATE skill_auto_revisions SET checkpoint=? WHERE id=?', (json.dumps({'repairs': 3}), job['id']))
    with pytest.raises(StateConflict, match='耗尽'):
        revisions.enqueue(skills, scope, project, 'test', '摘要分点', None, runtime_origin=first)
    with store.session() as db:
        db.execute("UPDATE skill_auto_revisions SET status='failed' WHERE id=?", (job['id'],))
    duplicate = revisions.enqueue(skills, scope, project, 'test', '摘要分点', None, runtime_origin=first)
    assert duplicate['id'] == job['id'] and duplicate['status'] == 'failed'


def test_legacy_revision_migration_adds_empty_origin_without_changing_feedback(weekly_revision_context):
    from personal_ai.skills.auto_revision import AutoRevisions

    store, skills, revisions, scope, project = weekly_revision_context
    job = revisions.enqueue(skills, scope, project, 'test', '摘要分点', None)
    with store.session() as db:
        db.execute('ALTER TABLE skill_auto_revisions DROP COLUMN runtime_origin')
    AutoRevisions(store)
    with store.session() as db:
        restored = AutoRevisions.read(db, job['id'])
    assert restored == job
