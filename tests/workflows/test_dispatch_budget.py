import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
import pytest

from personal_ai.adapters.pi.runner import WorkerError
from personal_ai.evaluation.runner import Case, Evaluations
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import DispatchBudgetReached, Store
from tests.workflows.test_v1 import AUTH, ENABLE, wait_status


def test_concurrent_dispatches_charge_their_arm_and_daily_budget_atomically(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(tmp_path, True, daily_limit=3)

    def dispatch(arm):
        try:
            store.start_call('evaluation', 1, 1, arm, 'test', 'Review', budget=(1, arm, 2), automatic=True)
        except DispatchBudgetReached as error:
            return error.reason
        return 'dispatched'

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(dispatch, ['a', 'b'] * 8))
    assert results.count('dispatched') == store.automatic_usage()['used'] == 3
    with store.session() as db:
        counts = db.execute('SELECT COUNT(*) FROM model_calls GROUP BY budget_bucket').fetchall()
    assert sorted(row[0] for row in counts) == [1, 2]


def test_failed_candidate_preflight_keeps_formal_cases_undispatched(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    store.set_auto(inbox, True, daily_limit=10)
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'writer', str(inbox), 1)
    evaluations.transition(number, 'queued', 'running')
    sent = []

    async def writer(prompt):
        sent.append(prompt)
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"revise","findings":["写入了原记录不存在的交付日期"]}'
        return '已在 9 月 1 日完成交付。'

    context = ([], [], {'memory_ids': [], 'wiki_versions': []})
    asyncio.run(evaluations.compare(
        number, [(Case(name='留出', packet='独立留出内容'), 'holdout')], writer, 'writer',
        '# 基线\n如实写状态。', '# 候选\n先说明交付结果。', ['base', 'candidate'],
        contexts=[context], check_context=lambda *_: None, checks='核对项目状态', budget=None,
        preflight=(Case(name='已验收工单', packet='尚未完成交付'), context, '先说明交付结果'), automatic=True,
    ))
    assert len(sent) == 2 and all('独立留出内容' not in prompt for prompt in sent)
    record = evaluations.get(number)
    assert record['status'] == 'preflight_failed' and record['completed_cases'] == 0
    assert record['preflight']['findings'] == ['写入了原记录不存在的交付日期']
    assert record['usage']['attempted_dispatches'] == 2
    assert record['usage']['phases']['preflight']['attempted_dispatches'] == 2
    assert record['usage']['phases']['formal']['attempted_dispatches'] == 0
    assert record['usage']['formal_started_runs'] == 0
    assert record['usage']['case_usage'] == {}
    assert 'calls' not in record['usage']
    from personal_ai.artifacts import export_evaluation_report
    import json
    output = export_evaluation_report(record, tmp_path / 'reports')
    report = json.loads((output / 'evaluation-report.json').read_text())
    assert report['preflight']['started'] is True
    assert report['formal_evaluation']['started'] is False
    assert report['comparison']['status'] == 'incomplete'
    with TestClient(create_app(tmp_path, inbox, 'test-token'), headers=AUTH) as client:
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('id') == number]
    assert '生成新候选后重新提交评测' in notice['action']
    assert '关闭当前批次' not in notice['action']



def test_automatic_ticket_resumes_at_saved_review_with_same_dispatch_count(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    seen = []

    async def runner(prompt):
        seen.append(prompt)
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return '保存的草稿'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 1}).raise_for_status()
        (inbox / 'auto.md').write_text('原始材料')
        paused = wait_status(client, 1, 'budget_paused')
        assert paused['draft'] == '保存的草稿' and paused['usage']['attempted_dispatches'] == 1
        notice, = [item for item in client.get('/attention').json() if item['type'] == 'ticket_budget_paused']
        assert notice['stage'] == 'Review'
        assert notice['usage']['attempted_dispatches'] == 1
        assert 'calls' not in notice['usage']
        assert notice['daily_budget']['used'] == notice['daily_budget']['limit'] == 1
        assert notice['source'] == 'research'
        assert '--extra-calls' not in notice['action']
        assert '保存的草稿' not in str(notice) and '原始材料' not in str(notice)
        assert client.post('/tickets/1/queue').status_code == 409
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 2}).raise_for_status()
        client.post('/tickets/1/queue').raise_for_status()
        ready = wait_status(client, 1, 'ready')
        assert ready['attempts'] == 1 and ready['draft'] == '保存的草稿'
        assert len(seen) == ready['usage']['attempted_dispatches'] == 2
        assert [call['stage'] for call in ready['usage']['calls']] == ['Execution', 'Review']
        for prompt in seen:
            assert '禁止从状态推断规定的顺序或前置条件' in prompt
            assert '保留材料明确规定的流程' in prompt
            assert '分别核对启动门槛和事项总数' in prompt
            assert '事项的总数未提供、完成比例未知' in prompt
            assert '待办中的差额须写明对应的启动门槛' in prompt
            assert '全部事项的剩余量须有已知总数作为依据' in prompt
            assert '单写 packet 或文件名不足以定位' in prompt
            assert '结论和待办都按并列条件表述' in prompt


def test_runtime_preflight_and_formal_daily_pause_resume_keep_separate_checkpoints(tmp_path):
    from personal_ai.evaluation.runner import RuntimeCase

    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(tmp_path, True, daily_limit=6)
    evaluations = Evaluations(store)
    request = {'versions': ['base', 'candidate']}
    regression = RuntimeCase(name='已验收历史对话', packet='历史首轮请求', followups=['历史追问'])
    holdout = RuntimeCase(name='留出对话', packet='独立留出内容')
    context = ([], [], {'memory_ids': [], 'wiki_versions': []})
    contexts = [context, context]
    inputs = [(holdout, 'holdout'), (regression, 'regression')]

    async def writer(prompt):
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return '已保存产物'

    def run(number):
        evaluations.transition(number, 'queued', 'running')
        try:
            asyncio.run(evaluations.compare(
                number, inputs, writer, 'writer', '# 基线\n照实记录。', '# 候选\n记录实际结果。', request['versions'],
                contexts=contexts, check_context=lambda *_: None, checks='核对事实', budget=None,
                manifest={'runtime_persona': '个人助手', 'rubric': {}},
                preflight=(regression, context, '记录实际结果'), automatic=True,
            ))
        except DispatchBudgetReached as error:
            evaluations.pause_budget(number, error)

    first = evaluations.submit(request, 'writer', str(tmp_path), 2)
    run(first)
    paused = evaluations.get(first)
    assert paused['status'] == 'budget_paused' and paused['completed_cases'] == 0
    assert paused['preflight']['verdict'] == 'pass'
    assert paused['usage']['attempted_dispatches'] == 6

    store.set_auto(tmp_path, True, daily_limit=20)
    second = evaluations.submit(request, 'writer', str(tmp_path), 2, retry_of=first)
    run(second)
    result = evaluations.get(second)
    assert result['status'] == 'succeeded' and result['completed_cases'] == 2
    assert result['usage']['attempted_dispatches'] == 13
    assert result['usage']['phases']['preflight']['attempted_dispatches'] == 3
    assert result['usage']['phases']['formal']['attempted_dispatches'] == 10
    assert result['usage']['formal_started_runs'] == 2
    assert sum(arm['attempted_dispatches'] for case in result['usage']['case_usage'].values()
               for arm in case.values()) == 10
    assert 'calls' not in result['usage']
    assert all(set(arms) <= {'a', 'b'} for arms in result['usage']['case_usage'].values())

    with store.session() as db:
        counts = db.execute('SELECT budget_bucket, COUNT(*) FROM model_calls GROUP BY budget_bucket').fetchall()
        assert dict(counts) == {'baseline': 5, 'candidate': 5, 'preflight': 3}
        assert db.execute('SELECT COUNT(*) FROM model_calls WHERE owner=? AND attempt=0', (second,)).fetchone()[0] == 0


def test_retry_adopts_old_unmapped_dispatches_without_resetting_formal_budget(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(tmp_path, True, daily_limit=20)
    evaluations = Evaluations(store)
    request = {'versions': ['base', 'candidate']}
    first = evaluations.submit(request, 'writer', str(tmp_path), 1)
    evaluations.transition(first, 'queued', 'running')
    store.start_call('evaluation', first, 1, 'a', 'writer', 'Execution')
    evaluations.transition(first, 'running', 'interrupted')

    second = evaluations.submit(request | {'preflight': {'ticket_id': 1}}, 'writer', str(tmp_path), 1, retry_of=first)
    assert evaluations.get(second)['usage']['attempted_dispatches'] == 1
    for arm in ('baseline', 'candidate'):
        try:
            store.start_call('evaluation', second, 1, 'a', 'writer', 'Execution',
                             budget=(first, arm, 1), automatic=True)
        except DispatchBudgetReached as error:
            assert error.reason == 'dispatch_budget_exhausted'
        else:
            raise AssertionError(f'{arm} 遗漏了旧版派发记录')



def test_retry_after_automatic_review_timeout_still_charges_automatic_budget(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    sent = []

    async def runner(prompt):
        sent.append(prompt)
        if len(sent) == 1:
            return '超时前保存的草稿'
        if len(sent) == 2:
            raise WorkerError('审查超时', reason='timeout')
        return '{"verdict":"pass","findings":[]}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 2}).raise_for_status()
        (inbox / 'auto.md').write_text('原始材料')
        wait_status(client, 1, 'failed')
        client.post('/tickets/1/queue').raise_for_status()
        paused = wait_status(client, 1, 'budget_paused')
        assert paused['draft'] == '超时前保存的草稿'
        assert len(sent) == paused['usage']['attempted_dispatches'] == 2
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 3}).raise_for_status()
        client.post('/tickets/1/queue').raise_for_status()
        ready = wait_status(client, 1, 'ready')
        assert [call['stage'] for call in ready['usage']['calls']] == ['Execution', 'Review', 'Review']
        assert Store(tmp_path / 'tickets.sqlite3').automatic_usage()['used'] == 3



@pytest.mark.parametrize(('stage', 'fail_at', 'prior_calls'), [
    ('Execution', 2, 0), ('Review', 3, 1), ('Revision', 4, 2), ('Re-review', 5, 3),
])
def test_first_memory_recheck_failure_preserves_stage_for_retry(tmp_path, monkeypatch, stage, fail_at, prior_calls):
    from sqlite3 import OperationalError
    from personal_ai.personalization.memory import Memory, MemoryValue

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    sent = []
    responses = iter(['原草稿', '{"verdict":"revise","findings":["补充依据"]}', '修订稿', '{"verdict":"pass","findings":[]}'])

    async def runner(prompt):
        sent.append(prompt)
        return next(responses)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
        memory_id = memory.remember(MemoryValue(key='format', text='先写结论', kind='user', scope=str(inbox)))
        original_read = Memory.active_for
        reads = 0

        def fail_once(self, scope):
            nonlocal reads
            reads += 1
            if reads == fail_at:
                raise OperationalError('private error')
            return original_read(self, scope)

        with monkeypatch.context() as patch:
            patch.setattr(Memory, 'active_for', fail_once)
            (inbox / 'auto.md').write_text('合成原始材料')
            failed = wait_status(client, 1, 'failed')
        assert reads == fail_at
        assert failed['error'] == '暂时无法复核工单的冻结记忆，请重试'
        assert failed['usage']['attempted_dispatches'] == len(sent) == prior_calls
        checkpoint = json.loads(failed['review_resume'])
        assert checkpoint['stage'] == stage and checkpoint['automatic']
        assert checkpoint['provenance']['memory_ids'] == [memory_id]

        client.post('/tickets/1/queue').raise_for_status()
        ready = wait_status(client, 1, 'ready')
        assert [call['stage'] for call in ready['usage']['calls']] == ['Execution', 'Review', 'Revision', 'Re-review']
        assert ready['draft'] == '原草稿' and ready['revision'] == '修订稿'
        assert memory.store.automatic_usage()['used'] == len(sent) == 4


def test_review_recovery_keeps_draft_and_checkpoint_during_memory_read_failure(tmp_path, monkeypatch):
    from sqlite3 import OperationalError

    from personal_ai.personalization.memory import Memory, MemoryValue

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    sent = []

    async def runner(prompt):
        sent.append(prompt)
        if len(sent) == 1:
            return '已经保存的草稿'
        if len(sent) == 2:
            raise WorkerError('审查超时', reason='timeout')
        if len(sent) == 3:
            return '{"verdict":"revise","findings":["补充依据"]}'
        if len(sent) == 4:
            return '完成修订的草稿'
        return '{"verdict":"pass","findings":[]}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
        memory_id = memory.remember(MemoryValue(key='format', text='先写结论', kind='user', scope=str(inbox)))
        (inbox / 'auto.md').write_text('合成原始材料')
        failed = wait_status(client, 1, 'failed')
        checkpoint = failed['review_resume']
        assert '先写结论' in sent[-1]
        assert checkpoint and json.loads(checkpoint)['provenance']['memory_ids'] == [memory_id]

        original_read = Memory.active_for
        for fail_at in (1, 2, 3):
            reads = 0

            def fail_once(self, scope):
                nonlocal reads
                reads += 1
                if reads == fail_at:
                    raise OperationalError('private error')
                return original_read(self, scope)

            with monkeypatch.context() as patch:
                patch.setattr(Memory, 'active_for', fail_once)
                client.post('/tickets/1/queue').raise_for_status()
                unavailable = wait_status(client, 1, 'failed')
                assert unavailable['error'] == '暂时无法复核工单的冻结记忆，请重试'
                assert unavailable['draft'] == '已经保存的草稿'
                if fail_at < 3:
                    assert unavailable['review_resume'] == checkpoint
                    assert unavailable['usage']['attempted_dispatches'] == len(sent) == 2
                else:
                    assert json.loads(unavailable['review_resume'])['stage'] == 'Revision'
                    assert unavailable['usage']['attempted_dispatches'] == len(sent) == 3
                assert reads == fail_at

        client.post('/tickets/1/queue').raise_for_status()
        paused = wait_status(client, 1, 'budget_paused')
        assert paused['revision'] == '完成修订的草稿'
        assert paused['usage']['attempted_dispatches'] == len(sent) == 4
        client.post('/tickets/1/queue', params={'extra_calls': 1}).raise_for_status()
        ready = wait_status(client, 1, 'ready')
        assert [call['stage'] for call in ready['usage']['calls']] == ['Execution', 'Review', 'Review', 'Revision', 'Re-review']
        assert sent[1] == sent[2]


def test_blind_usage_separates_preflight_and_partial_token_reports(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', str(tmp_path), 1)
    for attempt, arm, tokens, partial in ((0, 'preflight', 30, False), (1, 'a', 20, True),
                                         (1, 'b', None, False)):
        call = store.start_call('evaluation', number, attempt, arm, 'fixture', 'Review')
        store.finish_call(call, 'completed', tokens, 1, tokens_partial=partial)
    record = evaluations.get(number)
    usage = record['usage']
    assert usage['phases']['preflight']['reported_tokens'] == 30
    assert usage['phases']['formal']['reported_tokens'] == 20
    assert usage['phases']['formal']['tokens'] is None
    assert usage['phases']['formal']['unreported_dispatches'] == 1
    assert usage['phases']['formal']['partially_reported_dispatches'] == 1
    assert usage['case_usage']['1']['a']['partially_reported_dispatches'] == 1
    assert usage['case_usage']['1']['b']['unreported_dispatches'] == 1
    assert usage['formal_started_runs'] == 1
    assert 'calls' not in usage
    assert 'baseline' not in str(usage) and 'candidate' not in str(usage)


@pytest.mark.parametrize('model_id', ['fixture', 'switched'])
def test_paused_evaluation_attention_keeps_cumulative_blind_usage_after_resume(tmp_path, model_id):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    store.set_auto(inbox, True, 'fixture', daily_limit=10)
    evaluations = Evaluations(store)
    request = {'versions': ['base', 'candidate']}
    first = evaluations.submit(request, 'fixture', str(inbox), 1)
    evaluations.transition(first, 'queued', 'running')
    call = store.start_call('evaluation', first, 0, 'preflight', 'fixture', 'Preflight Execution',
                            budget=(first, 'preflight', 2), automatic=True)
    store.finish_call(call, 'completed', 30, 1)
    evaluations.pause_budget(first, DispatchBudgetReached('dispatch_budget_exhausted', 'Preflight Review'))
    second = evaluations.submit(request, 'fixture', str(inbox), 1, retry_of=first, extra_calls=1)
    evaluations.transition(second, 'queued', 'running')
    call = store.start_call('evaluation', second, 0, 'preflight', 'fixture', 'Preflight Review',
                            budget=(first, 'preflight', 2), automatic=True)
    store.finish_call(call, 'completed', None, 1)
    evaluations.pause_budget(second, DispatchBudgetReached('daily_dispatch_budget_exhausted', 'Execution'))

    async def runner(_):
        raise AssertionError('查询待办不得派发模型')

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, model_id=model_id), headers=AUTH) as client:
        notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
        assert notice['id'] == second
        assert notice['usage']['attempted_dispatches'] == 2
        assert notice['usage']['reported_tokens'] == 30
        assert notice['usage']['unreported_dispatches'] == 1
        assert notice['usage']['phases']['formal']['attempted_dispatches'] == 0
        assert notice['budget_pause']['stage'] == 'Execution'
        assert 'calls' not in notice['usage']
        assert 'versions' not in notice
        assert notice['daily_budget']['used'] == 2
        if model_id == 'fixture':
            assert f'retry-evaluation {second}' in notice['action']
        else:
            assert '恢复原模型配置' in notice['action']
            assert 'retry-evaluation' not in notice['action']
            assert client.post(f'/evaluations/{second}/retry?extra_calls=1').status_code == 409
            assert evaluations.get(second)['status'] == 'budget_paused'


def test_single_ticket_budget_notice_preserves_weekly_source_and_requires_extra_calls(tmp_path):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    store.configure_inbox(weekly, 'weekly')
    store.set_auto(weekly, True, daily_limit=10)
    store.ingest(str(weekly / 'source.md'), 'digest', '不能出现在待办中的材料',
                 'project-weekly-v1', auto_model='test')
    ticket = store.claim(weekly)
    for stage in ('Execution', 'Review', 'Revision', 'Re-review'):
        call = store.start_call('ticket', ticket['id'], ticket['attempts'], '', 'test', stage,
                                budget=(ticket['id'], 'draft', 4), automatic=True)
        store.finish_call(call, 'completed', 10, 1)
    store.change(ticket['id'], 'running', 'budget_paused', error='dispatch_budget_exhausted',
                 review_resume={'budget_pause': 'dispatch_budget_exhausted', 'stage': 'Re-review'})

    async def runner(_):
        raise AssertionError('待办查询不能调用模型')

    with TestClient(create_app(tmp_path, research, 'test-token', runner, weekly_inbox=weekly), headers=AUTH) as client:
        notice, = [item for item in client.get('/attention?source=weekly').json()
                   if item['type'] == 'ticket_budget_paused']
        assert notice['source'] == 'weekly'
        assert notice['stage'] == 'Re-review'
        assert notice['reason'] == 'dispatch_budget_exhausted'
        assert f'--source weekly queue {ticket["id"]} --extra-calls' in notice['action']
        assert notice['usage']['attempted_dispatches'] == 4
        assert notice['usage']['reported_tokens'] == 40
        assert notice['daily_budget']['used'] == 4
        assert '不能出现在待办中的材料' not in str(notice)
        assert not any(item['type'] == 'ticket_budget_paused'
                       for item in client.get('/attention?source=research').json())


def test_automatic_ticket_failure_and_return_retain_dispatch_budget(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    seen = []

    async def runner(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            raise WorkerError('供应商断连', reason='provider_connection')
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return '需要验收的草稿'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 10}).raise_for_status()
        (inbox / 'auto.md').write_text('授权的原始材料')
        failed = wait_status(client, 1, 'failed')
        assert failed['usage']['attempted_dispatches'] == 1
        client.post('/tickets/1/queue').raise_for_status()
        ready = wait_status(client, 1, 'ready')
        assert ready['usage']['attempted_dispatches'] == 3
        client.post('/tickets/1/feedback', json={'decision': 'return', 'reason': '需要重新核对'}).raise_for_status()
        client.post('/tickets/1/queue').raise_for_status()
        paused = wait_status(client, 1, 'budget_paused')
        assert len(seen) == paused['usage']['attempted_dispatches'] == 4
        assert client.get('/inbox').json()['automatic_usage']['used'] == 4
        assert json.loads(paused['review_resume'])['budget_pause'] == 'dispatch_budget_exhausted'
        assert client.post('/tickets/1/queue').status_code == 409
        client.post('/tickets/1/queue', params={'extra_calls': 1}).raise_for_status()
        completed = wait_status(client, 1, 'ready')
        assert completed['usage']['attempted_dispatches'] == len(seen) == 5
        assert client.get('/inbox').json()['automatic_usage']['used'] == 5


def test_ticket_budget_includes_legacy_manual_retries_without_rewriting_usage(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(tmp_path, True, daily_limit=10)
    first = store.start_call('ticket', 1, 1, '', 'test', 'Execution', budget=(1, 'draft', 4), automatic=True)
    for attempt in (2, 3, 4):
        store.start_call('ticket', 1, attempt, '', 'test', 'Execution')
    with store.session() as db:
        assert store.dispatch_budget(db, 'ticket', 1, 'draft', 4) == {'used': 4, 'limit': 4}
    with pytest.raises(DispatchBudgetReached):
        store.start_call('ticket', 1, 5, '', 'test', 'Execution', budget=(1, 'draft', 4), automatic=True)
    with store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM model_calls WHERE budget_owner IS NULL').fetchone()[0] == 3
        assert db.execute('SELECT id FROM model_calls WHERE budget_owner=1').fetchone()[0] == first
    assert store.automatic_usage()['used'] == 1
