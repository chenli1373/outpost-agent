from concurrent.futures import ThreadPoolExecutor

import pytest

from personal_ai.domain.calls import ToolCall
from personal_ai.domain.session import Message
from personal_ai.observability.usage import runtime_usage
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore


def test_tool_proposal_reservations_are_atomic_and_survive_reopen(tmp_path):
    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task_id = runtime.create_task('usage', tool_call_limit=4, tool_proposal_limit=3)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(runtime.reserve_tool_proposal, [task_id] * 8)) == 3

    reopened = RuntimeStore(Store(path))
    assert not reopened.reserve_tool_proposal(task_id)
    usage = runtime_usage(reopened, task_id)
    assert usage['tool_proposals'] == 3
    assert usage['tool_proposal_limit'] == 3
    assert usage['tool_proposals_remaining'] == 0
    assert usage['tool_calls_remaining'] == 4


def test_native_and_gateway_dispatch_share_one_execution_slot(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('读取', tool_call_limit=1)
    session = runtime.create_session(task)
    gateway_call = runtime.record_tool_call(task, session, ToolCall('gateway', 'read'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        gateway = pool.submit(runtime.dispatch_tool_call, gateway_call, side_effect='none')
        native = pool.submit(runtime.record_tool_call, task, session, ToolCall('native', 'read'),
                             status='dispatched', side_effect='none')
        assert bool(gateway.result()) != bool(native.result())
    assert runtime.task(task)['tool_calls'] == 1
    assert [row['status'] for row in runtime.tool_calls(task)].count('dispatched') == 1


@pytest.mark.parametrize(('tokens', 'partial', 'status'), [
    (None, False, 'unknown'),
    (12, False, 'known'),
    (12, True, 'partial'),
])
def test_runtime_usage_preserves_reporting_status_within_one_turn(tmp_path, tokens, partial, status):
    db_path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(db_path))
    task_id = runtime.create_task('usage')
    session_id = runtime.create_session(task_id)
    call_id = runtime.start_model_call(task_id, session_id, 1)
    runtime.finish_model_call(call_id, status='completed', tokens=tokens, tokens_partial=partial)

    usage = runtime_usage(RuntimeStore(Store(db_path)), task_id)
    assert usage['model_calls'] == 1
    assert usage['reported_tokens'] == tokens
    assert usage['token_status'] == status


def test_runtime_usage_distinguishes_known_and_unknown_tokens(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('usage', tool_call_limit=3, context_chars_limit=100)
    session_id = runtime.create_session(task_id)
    runtime.append_message(session_id, Message('user', 'hello'))
    first = runtime.start_model_call(task_id, session_id, 1)
    runtime.finish_model_call(first, status='completed', tokens=12)
    second = runtime.start_model_call(task_id, session_id, 2)
    runtime.finish_model_call(second, status='completed', tokens=None)
    runtime.reserve_tool_call(task_id)
    runtime.record_context_usage(task_id, 40, 100)
    runtime.record_tool_call(task_id, session_id, ToolCall('call-1', 'read', {'path': 'a'}), model_call_id=first)

    usage = runtime_usage(runtime, task_id)
    assert usage['model_calls'] == 2
    assert usage['reported_tokens'] == 12
    assert usage['token_status'] == 'partial'
    assert usage['tool_calls'] == 1
    assert usage['tool_calls_remaining'] == 2
    assert usage['context_chars_used'] == 40
    assert usage['context_chars_limit'] == 100
    assert usage['context_chars_remaining'] == 60
    assert usage['account_balance'] == {'status': 'unavailable'}


def test_token_breakdown_survives_reopen_and_reports_zero_unknown_and_partial(tmp_path):
    from personal_ai.domain.usage import TokenUsage

    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('用量')
    session = runtime.create_session(task)
    first = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(first, status='completed', tokens=10,
                              token_usage=TokenUsage(input=6, output=4, cache_read=0))
    usage = runtime_usage(RuntimeStore(Store(path)), task)['token_breakdown']
    assert usage['input'] == {'tokens': 6, 'status': 'known'}
    assert usage['cache_read'] == {'tokens': 0, 'status': 'known'}
    assert usage['cache_write'] == {'tokens': None, 'status': 'unknown'}
    second = runtime.start_model_call(task, session, 2)
    runtime.finish_model_call(second, status='completed', tokens=None)
    usage = runtime_usage(RuntimeStore(Store(path)), task)['token_breakdown']
    assert usage['input'] == {'tokens': 6, 'status': 'partial'}
    assert usage['cache_read'] == {'tokens': 0, 'status': 'partial'}


def test_normalized_worker_usage_flows_through_runtime_adapter_and_store(tmp_path):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.runtime import AgentLoop

    class Runner(PiRunner):
        async def run(self, prompt, on_dispatch=None, **kwargs):
            return WorkerResult(text='完成', tokens=12, token_usage={
                'input': 6, 'output': 3, 'cache_read': 3, 'cache_write': 0})

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('用量')
    session = runtime.create_session(task)
    result = asyncio.run(AgentLoop(PiModelAdapter(Runner(tmp_path, 'test', 'test', None)), runtime).run(task, session, '继续'))
    assert result.status == 'completed'
    assert runtime.model_calls(task)[0]['token_usage']['cache_read'] == 3
    assert runtime_usage(runtime, task)['token_breakdown']['output'] == {'tokens': 3, 'status': 'known'}


def test_workflow_measured_call_preserves_breakdown_on_success_and_provider_failure(tmp_path):
    import asyncio
    import json
    from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult, measured_call
    from personal_ai.domain.usage import TokenUsage

    store = Store(tmp_path / 'state.sqlite3')
    token_usage = TokenUsage(input=2, output=1, cache_read=0, cache_write=0)

    class Runner(PiRunner):
        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            if prompt == 'failure':
                raise WorkerError('失败', reason='provider_http_503', tokens=3, token_usage=token_usage)
            return WorkerResult(text='完成', tokens=3, token_usage=token_usage)

    async def run():
        runner = Runner(tmp_path, 'test', 'test', None)
        for prompt in ('success', 'failure'):
            request = measured_call(store, runner, prompt, kind='test', owner=1, attempt=1,
                                    model='test', stage='execute', authorize=lambda: None)
            if prompt == 'failure':
                with pytest.raises(WorkerError):
                    await request
            else:
                assert await request == '完成'
    asyncio.run(run())
    with store.session() as db:
        rows = db.execute('SELECT token_usage FROM model_calls ORDER BY id').fetchall()
        assert [json.loads(row['token_usage'])['input'] for row in rows] == [2, 2]
        usage = Store.usage(db, 'test', 1, reveal=False)
    assert usage['token_breakdown']['input'] == {'tokens': 4, 'status': 'known'}
    with store.session() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM model_calls ORDER BY id')]
    assert [json.loads(row['token_usage']) for row in rows] == [token_usage.model_dump()] * 2
    assert Store.call_usage(rows)['token_breakdown']['input'] == {'tokens': 4, 'status': 'known'}


def test_finished_call_and_result_save_roll_back_together(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    number = store.start_call('skill_auto_revision', 1, 1, '', 'test', 'review')

    def save_result(db):
        db.execute("INSERT INTO settings VALUES ('test_result', '通过')")
        raise RuntimeError('中断保存')

    with pytest.raises(RuntimeError, match='中断保存'):
        store.finish_call(number, 'completed', 8, 1, save_result=save_result)
    with store.session() as db:
        row = db.execute('SELECT stop_reason,tokens FROM model_calls WHERE id=?', (number,)).fetchone()
        assert tuple(row) == ('pending', None)
        assert db.execute("SELECT value FROM settings WHERE key='test_result'").fetchone() is None


def test_breakdown_rejects_invalid_values_at_worker_boundary():
    from pydantic import ValidationError
    from personal_ai.adapters.pi.runner import WorkerResult

    for value in (-1, True, 1.5, '10'):
        with pytest.raises(ValidationError):
            WorkerResult(text='完成', token_usage={'input': value})


def test_token_breakdown_keeps_partial_and_unknown_fields_after_restart(tmp_path):
    from personal_ai.domain.usage import TokenUsage

    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('用量')
    session = runtime.create_session(task)
    first = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(first, status='completed', tokens=5,
                              token_usage=TokenUsage(input=3, output=2, cache_read=0, partial_fields=['cache_read']))
    second = runtime.start_model_call(task, session, 2)
    runtime.finish_model_call(second, status='completed', tokens=4)
    usage = runtime_usage(RuntimeStore(Store(path)), task)
    assert usage['token_status'] == 'known'
    assert usage['token_breakdown'] == {
        'input': {'tokens': 3, 'status': 'partial'},
        'output': {'tokens': 2, 'status': 'partial'},
        'cache_read': {'tokens': 0, 'status': 'partial'},
        'cache_write': {'tokens': None, 'status': 'unknown'},
        'reasoning': {'tokens': None, 'status': 'unknown'},
    }


def test_output_limit_retains_pi_token_breakdown(tmp_path):
    import asyncio
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.adapters.pi.runner import PiRunner, WorkerError
    from personal_ai.domain.usage import TokenUsage
    from personal_ai.runtime import AgentLoop, RuntimeService

    class Runner(PiRunner):
        async def run(self, prompt, on_dispatch=None, **kwargs):
            raise WorkerError('输出超限', reason='output_limit', tokens=5,
                              token_usage=TokenUsage(input=3, output=2))

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('用量')
    session = runtime.create_session(task)
    result = asyncio.run(AgentLoop(PiModelAdapter(Runner(tmp_path, 'test', 'test', None)), runtime).run(task, session, '继续'))
    assert result.status == 'output_limit'
    assert runtime_usage(runtime, task)['token_breakdown']['output'] == {'tokens': 2, 'status': 'known'}
    assert runtime.artifacts(task) == []

    before = runtime.call_trace(task)
    diagnosis = RuntimeService(runtime, None).diagnose(task)
    assert diagnosis['repair_layer'] == 'none'
    assert f'runtime-show {task}' in diagnosis['next_action']
    assert '输出 Token' in diagnosis['next_action']
    assert '已报告输出 2 Token' in diagnosis['next_action']
    assert '最近一次派发没有保存可续写的正文' in diagnosis['next_action']
    assert 'runtime-continue-output' not in diagnosis['next_action']
    assert '其中推理' not in diagnosis['next_action']
    assert runtime.call_trace(task) == before


@pytest.mark.parametrize(('worker_reason', 'runtime_reason'), [
    ('provider_authentication', 'provider_authentication'),
    ('timeout', 'model_timeout'),
])
@pytest.mark.parametrize('usage_mode', ['reported', 'partial', 'unknown'])
def test_pi_authentication_and_timeout_preserve_reported_usage(tmp_path, worker_reason, runtime_reason, usage_mode):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerError
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.runtime import AgentLoop

    known = usage_mode != 'unknown'
    partial = usage_mode == 'partial'

    class Runner(PiRunner):
        calls = 0

        async def run(self, prompt, on_dispatch=None, **kwargs):
            self.calls += 1
            raise WorkerError('测试失败', reason=worker_reason, tokens=12 if known else None,
                              tokens_partial=partial, token_usage={
                                  'input': 9 if known else None, 'output': 3 if known else None,
                                  'partial_fields': ['input', 'output'] if partial else [],
                              })

    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('核对失败用量')
    session = runtime.create_session(task)
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    result = asyncio.run(AgentLoop(PiModelAdapter(runner, retry_transient=True), runtime).run(task, session, '继续'))
    assert (result.status, result.reason) == ('failed', runtime_reason)
    assert runner.calls == 1
    reopened = RuntimeStore(Store(path))
    call, = reopened.model_calls(task)
    assert (call['status'], call['stop_reason']) == ('failed', runtime_reason)
    assert call['tokens'] == (12 if known else None)
    assert call['tokens_partial'] == partial
    usage = runtime_usage(reopened, task)
    assert usage['token_breakdown']['input'] == {
        'tokens': 9 if known else None,
        'status': 'partial' if partial else 'known' if known else 'unknown',
    }
    assert reopened.artifacts(task) == []


def test_pi_context_view_is_scoped_to_latest_model_call_and_survives_restart(tmp_path):
    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('上下文统计', tool_proposal_limit=2)
    session = runtime.create_session(task)
    first = runtime.start_model_call(task, session, 1)
    runtime.record_context_usage(task, 10, 100)
    runtime.event(task, session, 'pi_context_view', {'model_call_id': first, 'json_chars': 300, 'utf8_bytes': 500})
    runtime.event(task, session, 'pi_skill_listing', {'model_call_id': first, 'chars': 10, 'utf8_bytes': 20})
    runtime.event(task, session, 'pi_context_view', {'model_call_id': first, 'json_chars': 450, 'utf8_bytes': 800})
    assert 'skill_listing' not in runtime_usage(runtime, task)['pi_context_view']
    runtime.event(task, session, 'pi_skill_listing', {'model_call_id': first, 'chars': 25, 'utf8_bytes': 37})
    usage = runtime_usage(RuntimeStore(Store(path)), task)
    assert usage['pi_context_view']['json_chars'] == 450
    assert usage['pi_context_view']['utf8_bytes'] == 800
    assert usage['pi_context_view']['model_call_id'] == first
    assert usage['pi_context_view']['skill_listing'] == {'chars': 25, 'utf8_bytes': 37}
    assert usage['context_chars_remaining'] == 90
    assert usage['tool_proposals'] == 0
    runtime.finish_model_call(first, status='completed', tokens=7)
    second = runtime.start_model_call(task, session, 2)
    assert runtime_usage(runtime, task)['pi_context_view'] is None
    runtime.event(task, session, 'pi_context_view', {'model_call_id': second, 'json_chars': 15, 'utf8_bytes': 20})
    assert runtime_usage(runtime, task)['pi_context_view']['json_chars'] == 15
    assert 'skill_listing' not in runtime_usage(runtime, task)['pi_context_view']


def test_retry_usage_keeps_totals_but_clears_prior_session_context(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('核对重试用量', model_call_limit=2, tool_proposal_limit=2)
    old_session = runtime.create_session(task)
    runtime.append_message(old_session, Message('user', '继续'))
    call = runtime.start_model_call(task, old_session, 1)
    runtime.finish_model_call(call, status='failed', tokens=7)
    runtime.record_context_usage(task, 10, 100)
    runtime.event(task, old_session, 'pi_context_view', {'model_call_id': call, 'json_chars': 300, 'utf8_bytes': 500})
    assert runtime.reserve_tool_proposal(task)
    runtime.finish(task, old_session, 'failed', reason='model_error')

    assert runtime.create_retry(task, require_authorized=False) is not None
    runtime.cap_tool_budgets(task, None, 0)
    usage = runtime_usage(runtime, task)
    assert usage['model_calls'] == 1 and usage['reported_tokens'] == 7
    assert usage['model_turns'] == 0 and usage['model_turns_remaining'] == 2
    assert usage['tool_proposals'] == 1 and usage['tool_proposals_remaining'] == 0
    assert not runtime.reserve_tool_proposal(task)
    assert usage['context_chars_used'] is None and usage['pi_context_view'] is None
    assert runtime.latest_pi_context_view(task, call)['json_chars'] == 300


@pytest.mark.parametrize('partial', [False, True])
def test_output_diagnosis_keeps_dispatch_usage_distinct_from_request_cap(tmp_path, partial):
    import asyncio
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.adapters.pi.runner import PiRunner, WorkerError
    from personal_ai.domain.usage import TokenUsage
    from personal_ai.runtime import AgentLoop, RuntimeService

    class Runner(PiRunner):
        async def run(self, prompt, on_dispatch=None, **kwargs):
            raise WorkerError('输出超限', reason='output_limit', tokens=9826,
                              token_usage=TokenUsage(input=3039, output=4227, cache_read=2560,
                                                     reasoning=2814,
                                                     partial_fields=['output', 'reasoning'] if partial else []))

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('完整任务', model_call_limit=1,
                               model_selection={'max_output_tokens': 4096})
    session = runtime.create_session(task)
    asyncio.run(AgentLoop(PiModelAdapter(Runner(tmp_path, 'test', 'test', None)), runtime).run(task, session, '继续'))
    before = runtime.call_trace(task)
    action = RuntimeService(runtime, None).diagnose(task)['next_action']
    qualifier = '部分报告' if partial else '已报告'
    assert '冻结的模型输出上限为 4096 Token' in action
    assert f'{qualifier}输出 4227 Token' in action
    assert f'{qualifier}其中推理 2814 Token' in action
    assert '多个模型请求' in action
    assert '额度已用完，不能直接续写' in action
    assert 'runtime-continue-output' not in action
    assert runtime.call_trace(task) == before


@pytest.mark.parametrize('body', ['missing', 'current', 'older'])
def test_output_diagnosis_offers_continuation_only_for_latest_saved_body(tmp_path, body):
    from personal_ai.runtime import RuntimeService

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('完整任务', model_call_limit=3)
    session = runtime.create_session(task)
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', tokens=10,
                              partial_text='已保存的正文' if body != 'missing' else None)
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    if body == 'older':
        runtime.continue_output(task, call, max_turns=3, require_authorized=False, tool_budget_caps=(None, None))
        call = runtime.start_model_call(task, session, 2)
        runtime.finish_model_call(call, status='completed', stop_reason='length', tokens=10)
        runtime.finish(task, session, 'output_limit', reason='output_limit')

    before = runtime.call_trace(task), runtime.events(task)
    action = RuntimeService(runtime, None).diagnose(task)['next_action']
    assert '冻结的模型输出上限' not in action
    if body == 'current':
        assert f'runtime-continue-output {task} --expected-model-call-id {call}' in action
    else:
        assert '最近一次派发没有保存可续写的正文' in action
        assert 'runtime-continue-output' not in action
    assert (f'runtime-partial {task}' in action) == (body != 'missing')
    assert (runtime.call_trace(task), runtime.events(task)) == before


@pytest.mark.parametrize('permission_state', ['revoked', 'expired', 'legacy'])
@pytest.mark.parametrize('limit', [1, 3])
def test_output_diagnosis_reports_invalid_authorization_before_offering_continuation(tmp_path, permission_state, limit):
    from datetime import datetime, timezone

    from personal_ai.policy import PermissionBroker
    from personal_ai.runtime import RuntimeService

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('完整任务', '完整任务', system_messages=lambda _: (),
                                              model_call_limit=limit)
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text='已保存的正文')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    permission = (PermissionBroker(state='revoked') if permission_state == 'revoked' else
                  PermissionBroker(state='authorized', expires_at=(datetime.min.replace(tzinfo=timezone.utc)
                                                                     if permission_state == 'expired' else None)))
    runtime.set_permission(task, permission)

    before = runtime.call_trace(task), runtime.events(task)
    action = RuntimeService(runtime, None, permission_factory=PermissionBroker).diagnose(task)['next_action']
    assert ('已撤回' if permission_state == 'revoked' else '已过期') in action
    assert ('/authorize renew' in action) == (permission_state == 'expired')
    if permission_state != 'expired':
        assert '无法续期' in action
    assert f'runtime-partial {task}' in action
    assert 'runtime-continue-output' not in action
    assert 'runtime-budget' not in action
    assert (runtime.call_trace(task), runtime.events(task)) == before
