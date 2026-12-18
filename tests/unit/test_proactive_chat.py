import asyncio
from datetime import datetime, timedelta, timezone
from sqlite3 import OperationalError

import pytest

from personal_ai.application.proactive_chat import generate_proactive_chat
from personal_ai.persistence.database import Store, StateConflict, DispatchBudgetReached
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.runtime.context import ContextBudget


@pytest.fixture
def chat(tmp_path):
    now = [datetime(2026, 11, 27, 8, tzinfo=timezone.utc)]
    store = Store(tmp_path / 'state.sqlite3')
    records = ProactiveChatRecords(store, clock=lambda: now[0], interval=lambda low, high: low)
    records.user_activity()
    return records, now


def due(chat):
    records, clock = chat
    records.configure(enabled=True)
    clock[0] += timedelta(hours=2)
    return records


def test_opt_in_interval_idle_and_work_gate(chat):
    records, clock = chat
    assert records.reserve() is None
    records.configure(enabled=True)
    clock[0] += timedelta(minutes=31)
    assert records.reserve() is None
    clock[0] += timedelta(hours=2)
    assert records.reserve(has_runnable_work=True) is None
    assert records.reserve() is None
    assert records.get()['generated_count'] == 0
    assert records.get()['next_due_at'] == (clock[0] + timedelta(hours=2)).isoformat()
    records.user_activity()
    assert records.reserve() is None
    clock[0] += timedelta(hours=2)
    assert records.reserve() is not None
    assert records.reserve() is None


def test_proactive_interval_starts_when_message_is_saved(chat):
    records = due(chat)
    clock = chat[1]
    generation = records.reserve()
    clock[0] += timedelta(minutes=2)
    records.complete(generation, '你好')
    next_due = clock[0] + timedelta(hours=2)
    assert datetime.fromisoformat(records.get()['next_due_at']) == next_due
    clock[0] = next_due - timedelta(seconds=1)
    assert records.reserve() is None
    clock[0] = next_due
    assert records.reserve() is not None


def test_two_sent_messages_without_response_block_even_after_midnight(chat):
    records = due(chat)
    clock = chat[1]
    for _ in range(2):
        generation = records.reserve()
        records.complete(generation, '你好')
        clock[0] += timedelta(hours=2)
    assert records.reserve() is None
    clock[0] += timedelta(days=1)
    assert records.reserve() is None
    records.user_activity(content='回来了', proactive_session=True)
    clock[0] += timedelta(hours=2)
    assert records.reserve() is not None


def test_failure_counts_restart_preserves_usage_and_delays(chat):
    records = due(chat)
    clock = chat[1]
    for _ in range(3):
        generation = records.reserve()
        records.fail(generation, 'provider_timeout')
        clock[0] += timedelta(hours=2)
    assert records.get()['generated_count'] == 3
    assert records.get()['sent_count'] == 0
    records.restart()
    clock[0] += timedelta(hours=2)
    assert records.reserve() is None


@pytest.mark.parametrize('dispatched', [False, True])
def test_restart_releases_only_undispatched_proactive_reservation(chat, dispatched):
    records = due(chat)
    clock = chat[1]
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    generation = records.reserve()
    if dispatched:
        records.store.start_call('daily_chat', generation, 1, '', 'test', 'Chat', automatic=True)
    assert records.get()['generated_count'] == 1

    recovered = ProactiveChatRecords(records.store, clock=lambda: clock[0], interval=lambda low, high: low)
    recovered.restart()
    recovered.restart()
    state = recovered.get()
    assert state['generated_count'] == int(dispatched)
    assert state['usage']['attempted_dispatches'] == int(dispatched)
    assert records.store.automatic_usage()['used'] == int(dispatched)
    assert state['sent_count'] == 0
    assert state['generations'][0]['status'] == 'interrupted'
    assert not recovered.messages()
    assert recovered.reserve() is None
    assert state['next_due_at'] == (clock[0] + timedelta(hours=2)).isoformat()


def test_manual_pause_is_not_removed_by_activity_and_stale_generation_is_discarded(chat):
    records = due(chat)
    generation = records.reserve()
    records.user_activity()
    with pytest.raises(StateConflict):
        records.complete(generation, '过期消息')
    records.fail(generation, 'stale')
    records.configure(paused=True)
    records.user_activity()
    assert records.get()['paused'] == 1
    assert records.messages() == []


def test_proactive_settings_invalidate_a_reserved_proactive_message(chat):
    records = due(chat)
    generation = records.reserve()
    records.configure(paused=True)
    records.configure(paused=False)
    with pytest.raises(StateConflict):
        records.validate(generation)
    with pytest.raises(StateConflict):
        records.complete(generation, '过期消息')
    assert not records.messages()


def test_background_chat_uses_fixed_history_and_measured_shared_budget(chat):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return '今天想聊什么？'
    first = asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000)))
    assert records.messages(proactive_session=True)[0]['source'] == 'proactive'
    assert first == records.messages(proactive_session=True)[0]['id']
    records.user_activity(content='聊架构', proactive_session=True)
    asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000), source='reply', proactive_session=True))
    assert '聊架构' in calls[-1]
    assert '缺少依据时用「上次」' in calls[0]
    assert '缺少依据时用「上次」' not in calls[-1]
    assert records.get()['generated_count'] == 1
    assert records.store.automatic_usage()['used'] == 1
    assert len(records.messages(proactive_session=True)) == 3


def test_repeated_unanswered_proactive_message_is_charged_once_without_second_delivery(chat):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    responses = iter(('今天想聊什么？', ' 今天想聊什么？\n', '最近读到什么有趣的内容？'))
    notifications = []

    async def runner(prompt):
        return next(responses)

    def generate():
        return asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000),
                                                   notify=notifications.append))

    first = generate()
    chat[1][0] += timedelta(hours=2)
    assert generate() is None
    state = records.get()
    assert state['generated_count'] == state['usage']['attempted_dispatches'] == 2
    assert state['sent_count'] == state['unanswered_count'] == 1
    assert state['generations'][0]['error'] == 'duplicate_proactive_message'
    assert records.store.automatic_usage()['used'] == 2
    assert notifications == [first]
    assert generate() is None

    chat[1][0] += timedelta(hours=2)
    third = generate()
    assert [message['id'] for message in records.messages(proactive_session=True)] == notifications == [first, third]
    assert records.get()['pause_reason'] == 'unanswered'


def test_new_activity_during_generation_prevents_delivery(chat):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    notifications = []
    async def runner(prompt):
        chat[1][0] += timedelta(seconds=1)
        records.user_activity()
        return '失效的原定消息'
    with pytest.raises(StateConflict):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000),
                                           notify=notifications.append))
    assert records.messages() == []
    assert notifications == []
    assert records.get()['generated_count'] == 1


def test_notify_failure_keeps_committed_message(chat):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    async def runner(prompt):
        return '已保存'
    def notify(number):
        raise OSError('notification unavailable')
    with pytest.raises(OSError):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000), notify=notify))
    assert records.messages(proactive_session=True)[0]['content'] == '已保存'
    assert records.get()['sent_count'] == 1


def test_sleep_does_not_catch_up_and_normal_polling_does_not_defer(chat):
    records, clock = chat
    records.configure(enabled=True)
    records.observe_tick(0)
    clock[0] += timedelta(hours=2)
    records.observe_tick(7200)
    assert records.reserve() is not None
    records.fail(1, 'test')
    records.observe_tick(7201)
    clock[0] += timedelta(hours=10)
    records.observe_tick(7202)
    assert records.reserve() is None
    clock[0] += timedelta(hours=2)
    assert records.reserve() is not None


def test_short_suspend_crossing_due_time_reschedules_chat(chat):
    records, clock = chat
    records.configure(enabled=True)
    clock[0] += timedelta(hours=2, seconds=-2)
    records.observe_tick(100, boottime=100)
    clock[0] += timedelta(seconds=6)
    records.observe_tick(101, boottime=106)
    assert records.reserve() is None
    assert datetime.fromisoformat(records.get()['next_due_at']) == clock[0] + timedelta(hours=2)


def test_suspend_is_rechecked_when_reschedule_write_fails(chat, monkeypatch):
    records, clock = chat
    records.configure(enabled=True)
    records.observe_tick(100, boottime=100)
    clock[0] += timedelta(hours=3)

    def unavailable(**_kwargs):
        raise OperationalError('reschedule unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(records, 'restart', unavailable)
        with pytest.raises(OperationalError):
            records.observe_tick(101, boottime=106)
    assert records.observe_tick(102, boottime=107)
    assert datetime.fromisoformat(records.get()['next_due_at']) == clock[0] + timedelta(hours=2)
    assert records.reserve() is None


def test_boottime_ignores_wall_clock_changes_when_detecting_suspend(chat):
    records, clock = chat
    state = records.configure(enabled=True)
    records.observe_tick(100, boottime=100)
    clock[0] += timedelta(minutes=10)
    records.observe_tick(101, boottime=101)
    assert records.get()['next_due_at'] == state['next_due_at']


def test_process_scheduling_delay_between_clock_reads_does_not_reschedule_chat(chat, monkeypatch):
    from types import SimpleNamespace

    records, clock = chat
    state = records.configure(enabled=True)
    records.observe_tick(100, boottime=110)
    awake = iter((101, 104, 105, 105))
    elapsed = iter((114, 119))
    monkeypatch.setattr('personal_ai.persistence.repositories.proactive_chat.time', SimpleNamespace(
        CLOCK_BOOTTIME=7, monotonic=lambda: next(awake), clock_gettime=lambda _: next(elapsed)))

    clock[0] += timedelta(seconds=4)
    assert not records.observe_tick()
    assert records.get()['next_due_at'] == state['next_due_at']
    clock[0] += timedelta(seconds=5)
    assert records.observe_tick()
    assert records.get()['next_due_at'] == (clock[0] + timedelta(hours=2)).isoformat()


def test_resume_before_scheduler_tick_discards_in_flight_proactive_message(chat, monkeypatch):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    clocks = [100, 100]
    from types import SimpleNamespace

    monkeypatch.setattr('personal_ai.persistence.repositories.proactive_chat.time', SimpleNamespace(
        CLOCK_BOOTTIME=7, monotonic=lambda: clocks[0], clock_gettime=lambda _: clocks[1]))
    notifications = []

    async def runner(prompt):
        clocks[:] = [101, 106]
        chat[1][0] += timedelta(seconds=6)
        return '休眠前开始生成的消息'

    with pytest.raises(StateConflict):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000),
                                           notify=notifications.append))
    assert records.messages() == notifications == []
    assert records.get()['generated_count'] == records.store.automatic_usage()['used'] == 1
    assert datetime.fromisoformat(records.get()['next_due_at']) == chat[1][0] + timedelta(hours=2)


def test_detected_suspend_keeps_user_reply_in_flight(chat):
    records, clock = chat
    records.user_activity(content='继续刚才的话题')
    reply = records.reserve(source='reply')
    records.observe_tick(100, boottime=100)
    clock[0] += timedelta(seconds=6)
    records.observe_tick(101, boottime=106)
    records.validate(reply)
    records.complete(reply, '接着讲。')
    assert records.messages()[-1]['source'] == 'reply'
    assert records.get()['generated_count'] == 0


def test_budget_exhaustion_does_not_generate_or_send(chat):
    records = due(chat)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return '不应该发送'
    with pytest.raises(DispatchBudgetReached):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000)))
    assert calls == []
    assert records.messages() == []
    assert records.get()['generated_count'] == 0
    assert records.get()['generation_status'] == 'idle'
    assert records.get()['generations'][0]['error'] == 'daily_dispatch_budget_exhausted'


def test_activity_with_identical_clock_still_invalidates_generation(chat):
    records = due(chat)
    generation = records.reserve()
    records.user_activity()
    with pytest.raises(StateConflict):
        records.complete(generation, '旧消息')
    records.fail(generation, 'stale')
    assert records.messages() == []


def test_first_enable_counts_as_user_interaction_before_first_proactive_message(tmp_path):
    now = [datetime(2026, 11, 27, 8, tzinfo=timezone.utc)]
    records = ProactiveChatRecords(Store(tmp_path / 'state.sqlite3'), clock=lambda: now[0],
                                   interval=lambda low, high: low)
    records.configure(enabled=True)
    assert records.reserve() is None
    now[0] += timedelta(hours=2)
    assert records.reserve() is not None


def test_user_activity_does_not_resume_manual_pause_after_unanswered_pause_is_distinguished(chat):
    records, clock = chat
    records.configure(enabled=True, paused=True)
    assert records.get()['pause_reason'] == 'manual'
    records.user_activity()
    assert records.get()['paused'] == 1
    assert records.get()['pause_reason'] == 'manual'
    records.configure(paused=False)
    assert records.get()['pause_reason'] == 'none'
    clock[0] += timedelta(hours=2)
    for _ in range(2):
        generation = records.reserve()
        records.complete(generation, '你好')
        clock[0] += timedelta(hours=2)
    assert records.get()['pause_reason'] == 'unanswered'
    records.user_activity(content='总会话消息')
    assert records.get()['paused'] == 1
    records.user_activity(content='主动聊天回复', proactive_session=True)
    assert records.get()['paused'] == 0
    assert records.get()['pause_reason'] == 'none'


@pytest.mark.parametrize('previously_manual', [False, True])
def test_explicit_resume_clears_unanswered_pause(chat, previously_manual):
    records, clock = chat
    due(chat)
    for _ in range(2):
        records.complete(records.reserve(), '你好')
        clock[0] += timedelta(hours=2)
    if previously_manual:
        records.configure(paused=True)

    state = records.configure(paused=False)
    assert state['unanswered_count'] == 0
    assert (state['paused'], state['pause_reason']) == (0, 'none')
    assert not records.ready()
    clock[0] += timedelta(hours=2)
    assert records.ready()


def test_reopen_repairs_old_unanswered_pause_display(chat):
    records, clock = chat
    due(chat)
    for _ in range(2):
        records.complete(records.reserve(), '你好')
        clock[0] += timedelta(hours=2)
    with records.store.session() as db:
        db.execute("UPDATE proactive_chat_state SET paused=0,pause_reason='none' WHERE id=1")

    reopened = ProactiveChatRecords(records.store, clock=lambda: clock[0], interval=lambda low, high: low)
    state = reopened.get()
    assert (state['paused'], state['pause_reason']) == (1, 'unanswered')
    assert not reopened.ready()


def test_manual_pause_after_two_unanswered_messages_survives_activity_and_restart(chat):
    records = due(chat)
    clock = chat[1]
    for _ in range(2):
        records.complete(records.reserve(), '你好')
        clock[0] += timedelta(hours=2)
    assert records.get()['pause_reason'] == 'unanswered'
    records.configure(paused=True)
    reopened = ProactiveChatRecords(records.store, clock=lambda: clock[0], interval=lambda low, high: low)
    reopened.restart()
    reopened.user_activity(content='稍后再聊')
    assert reopened.get()['paused'] == 1
    assert reopened.get()['pause_reason'] == 'manual'
    clock[0] += timedelta(hours=2)
    assert reopened.reserve() is None


def test_generation_crossing_midnight_counts_start_and_delivery_on_their_local_dates(chat):
    records, clock = chat
    clock[0] = clock[0].replace(hour=21, minute=59)
    records.configure(enabled=True)
    clock[0] += timedelta(hours=2)
    generation = records.reserve()
    assert records.get()['generated_count'] == 1
    clock[0] += timedelta(minutes=2)
    midnight = records.get()
    assert midnight['daily_date'] == clock[0].date().isoformat()
    assert midnight['generated_count'] == midnight['sent_count'] == 0
    assert midnight['generation_status'] == 'generating'
    records.complete(generation, '跨日送达')
    state = records.get()
    assert state['daily_date'] == clock[0].date().isoformat()
    assert state['generated_count'] == 0
    assert state['sent_count'] == 1
    assert state['unanswered_count'] == 1
    reopened = ProactiveChatRecords(records.store, clock=lambda: clock[0], interval=lambda low, high: low)
    reopened.restart()
    assert reopened.get()['sent_count'] == 1
    assert reopened.get()['generated_count'] == 0
    assert len(reopened.get()['generations']) == 1



def test_context_preflight_failure_does_not_consume_proactive_generation_quota(chat):
    from personal_ai.runtime.context import ContextLimit
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    async def runner(prompt):
        pytest.fail('上下文超限不应派发')
    with pytest.raises(ContextLimit):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(100, 50)))
    assert records.get()['generated_count'] == 0
    assert records.get()['usage']['attempted_dispatches'] == 0
    assert records.store.automatic_usage()['used'] == 0
    assert records.reserve() is None  # 准备失败也不立即重试。


def test_dispatched_model_failure_still_consumes_both_quotas_without_retry(chat):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        raise TimeoutError('供应商超时')
    with pytest.raises(TimeoutError):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000)))
    assert len(calls) == 1
    assert records.get()['generated_count'] == 1
    assert records.get()['sent_count'] == 0
    assert records.get()['usage']['attempted_dispatches'] == 1
    assert records.store.automatic_usage()['used'] == 1
    assert records.reserve() is None
    records.fail(1, '重复处理', release_unstarted=True)
    assert records.get()['generated_count'] == 1


def test_budget_taken_between_preflight_and_dispatch_releases_only_unstarted_chat_quota(chat, monkeypatch):
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=1)
    original = records.store.start_call
    def consume_before_dispatch(*args, **kwargs):
        assert records.store.reserve_automatic_call()
        return original(*args, **kwargs)
    monkeypatch.setattr(records.store, 'start_call', consume_before_dispatch)
    async def runner(prompt):
        pytest.fail('最后一个共享名额已被其他调用占用')
    with pytest.raises(DispatchBudgetReached):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000, 1000)))
    assert records.get()['generated_count'] == 0
    assert records.store.automatic_usage()['used'] == 1
    assert records.get()['usage']['attempted_dispatches'] == 0
    assert records.get()['generations'][0]['error'] == 'daily_dispatch_budget_exhausted'
    records.fail(1, '再次处理', release_unstarted=True)
    assert records.get()['generated_count'] == 0


@pytest.mark.parametrize('source', ['reply', 'proactive'])
def test_daily_chat_continues_when_optional_memory_read_fails(chat, source, monkeypatch, caplog):
    from personal_ai.personalization.memory import Memory, MemoryValue
    records, _ = chat
    records.user_activity(content='聊聊今天的工作')
    if source == 'proactive':
        due(chat)
        records.store.set_auto('/source', True, 'test', daily_limit=4)
    memory = Memory(records.store)
    memory.remember(MemoryValue(key='topic', text='喜欢研究工具恢复', scope='global', kind='user'))
    memory.set_sharing('daily-chat', 'test', True)

    def unavailable(scope):
        raise OperationalError('private storage detail')

    monkeypatch.setattr(memory, 'active_for', unavailable)

    async def runner(prompt):
        assert ('聊聊今天的工作' in prompt) == (source == 'reply')
        assert '喜欢研究工具恢复' not in prompt
        return '继续日常聊天'

    asyncio.run(generate_proactive_chat(records, runner, model='test', memory=memory, source=source,
                                       budget=ContextBudget(20000, 1000)))
    assert records.messages(proactive_session=source == 'proactive')[-1]['content'] == '继续日常聊天'
    assert records.get()['usage']['attempted_dispatches'] == 1
    assert '日常聊天记忆读取失败' in caplog.text
    assert 'private storage detail' not in caplog.text


@pytest.mark.parametrize('change', ['disable', 'revoke', 'expire', 'unavailable'])
def test_daily_memory_change_during_model_call_discards_response(chat, change, monkeypatch):
    from personal_ai.personalization.memory import Memory, MemoryValue
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    memory = Memory(records.store)
    number = memory.remember(MemoryValue(key='topic', text='喜欢研究工具恢复', scope='global', kind='user'))
    memory.set_sharing('daily-chat', 'test', True)
    async def runner(prompt):
        assert '喜欢研究工具恢复' in prompt
        if change == 'disable':
            memory.disable(number)
        elif change == 'revoke':
            memory.set_sharing('daily-chat', 'test', False)
        elif change == 'expire':
            with memory.store.session() as db:
                db.execute('UPDATE memories SET expires_at=1 WHERE id=?', (number,))
        else:
            def unavailable(scope):
                raise OperationalError('memory read unavailable')

            monkeypatch.setattr(memory, 'active_for', unavailable)
        return '不应落入会话'
    with pytest.raises(OperationalError if change == 'unavailable' else StateConflict):
        asyncio.run(generate_proactive_chat(records, runner, model='test', memory=memory,
                                           budget=ContextBudget(20000, 1000)))
    assert records.messages() == []
    assert records.get()['generated_count'] == 1


def test_personal_memory_sharing_is_model_specific_and_keeps_latest_reply_within_budget(chat):
    from personal_ai.personalization.memory import Memory, MemoryValue
    records, _ = chat
    records.user_activity(content='保留最新问题')
    memory = Memory(records.store)
    memory.remember(MemoryValue(key='large', text='独立兴趣' * 400, scope='global', kind='user'))
    memory.set_sharing('daily-chat', 'other-model', True)
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return '回应'
    asyncio.run(generate_proactive_chat(records, runner, model='test', source='reply', memory=memory,
                                       budget=ContextBudget(3016, 1000)))
    assert '独立兴趣' not in prompts[-1]
    memory.set_sharing('daily-chat', 'test', True)
    records.user_activity(content='保留最新问题')
    asyncio.run(generate_proactive_chat(records, runner, model='test', source='reply', memory=memory,
                                       budget=ContextBudget(3016, 1000)))
    assert '保留最新问题' in prompts[-1]
    assert '独立兴趣' not in prompts[-1]


@pytest.mark.parametrize('change', ['revoke', 'unavailable'])
def test_memory_recheck_at_pi_dispatch_boundary_prevents_model_call_record(chat, change, monkeypatch):
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.personalization.memory import Memory, MemoryValue
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    memory = Memory(records.store)
    memory.remember(MemoryValue(key='interest', text='想了解上下文压缩', scope='global', kind='user'))
    memory.set_sharing('daily-chat', 'test', True)

    def unavailable(scope):
        raise OperationalError('memory read unavailable')

    class Runner(PiRunner):
        async def budget(self):
            return ContextBudget(20000, 1000)
        async def run(self, prompt, on_dispatch=None, **kwargs):
            assert '想了解上下文压缩' in prompt
            if change == 'revoke':
                memory.set_sharing('daily-chat', 'test', False)
            else:
                monkeypatch.setattr(memory, 'active_for', unavailable)
            on_dispatch()
            pytest.fail('记忆复核失败应在模型派发前阻断')
    with pytest.raises(OperationalError if change == 'unavailable' else StateConflict):
        asyncio.run(generate_proactive_chat(records, Runner(records.store.path.parent, 'fixture', 'fixture', None),
                                           model='test', memory=memory))
    assert records.get()['usage']['attempted_dispatches'] == 0
    assert records.get()['generated_count'] == 0
    assert records.store.automatic_usage()['used'] == 0


def test_status_reads_generation_and_usage_from_the_same_snapshot(chat, monkeypatch):
    records = due(chat)
    with records.store.session() as db:
        db.execute('PRAGMA journal_mode=WAL')
    generation = records.reserve()
    assert generation is not None
    clock = records.clock

    def dispatch_between_queries():
        call = records.store.start_call('daily_chat', generation, 1, '', 'test', 'Chat')
        records.store.finish_call(call, 'cancelled', None, 1,
                                  save_result=lambda db: records.fail(generation, 'interrupted', db=db))
        return clock()

    with monkeypatch.context() as patch:
        patch.setattr(records, 'clock', dispatch_between_queries)
        during = records.get()
    assert during['generation_status'] == 'generating'
    assert during['generations'][0]['status'] == 'generating'
    assert during['usage']['attempted_dispatches'] == 0
    after = records.get()
    assert after['generation_status'] == 'idle'
    assert after['generations'][0]['status'] == 'interrupted'
    assert after['usage']['attempted_dispatches'] == 1


def test_proactive_interests_rotate_without_mutating_preferences(chat):
    from personal_ai.personalization.memory import Memory, MemoryValue
    records = due(chat)
    records.store.set_auto('/source', True, 'test', daily_limit=4)
    memory = Memory(records.store)
    number = memory.remember(MemoryValue(key='natural_interest', text='我喜欢观星', scope='global', kind='user'))
    memory.set_sharing('daily-chat', 'test', True)
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return f'第{len(prompts)}次问候'
    for _ in range(2):
        asyncio.run(generate_proactive_chat(records, runner, model='test', budget=ContextBudget(20000,1000),
                                            memory=memory, memory_model='test'))
        chat[1][0] += timedelta(hours=2)
    assert '我喜欢观星' in prompts[0] and '我喜欢观星' not in prompts[1]
    assert memory.active_for('global')[0]['id'] == number
