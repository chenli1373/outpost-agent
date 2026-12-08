import asyncio
from time import monotonic, sleep

from fastapi.testclient import TestClient
import pytest

from personal_ai.application.discovery import discover
from personal_ai.interfaces.http.api import create_app
from personal_ai.observability.diagnostics import backup, restore
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.discovery import DiscoveryRecords
from personal_ai.policy.permissions import PermissionBroker
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore

AUTH = {'Authorization': 'Bearer test-token'}


@pytest.fixture
def setup(tmp_path):
    state = tmp_path / 'state'
    state.mkdir()
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    watched = tmp_path / 'watched'
    watched.mkdir()
    material = watched / 'notes.md'
    material.write_text('原始材料内容', encoding='utf-8')
    runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
    records = DiscoveryRecords(runtime.store)
    records.configure('project', watched, 'research')
    number, = discover(records)
    calls = []
    class Adapter:
        async def send(self, messages, tools):
            calls.append(messages)
            return ModelTurn(text='研究摘要')
    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker)
    return state, inbox, material, runtime, records, number, calls, service


def wait_status(client, task_id, expected):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        task = client.get(f'/runtime/tasks/{task_id}', headers=AUTH).raise_for_status().json()
        if task['status'] == expected:
            return task
        sleep(0.01)
    pytest.fail(f'任务未到达 {expected}')


def test_accept_creates_one_atomic_task_waits_for_consent_and_freezes_input(setup):
    state, inbox, material, runtime, records, number, calls, service = setup
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)) as client:
        url = f'/discovery/suggestions/{number}'
        detail = client.get(url, headers=AUTH).json()
        assert detail['template'] == 'research'
        result = client.post(url, headers=AUTH, json={'decision': 'accept'}).raise_for_status().json()
        task_id = result['task_id']
        assert task_id and result['runtime']['status'] == 'paused'
        assert calls == []
        assert client.post(f'/runtime/tasks/{task_id}/resume', headers=AUTH).status_code == 409
        material.write_text('后来改写的原件', encoding='utf-8')
        again = client.post(url, headers=AUTH, json={'decision': 'accept'}).json()
        assert again['task_id'] == task_id
        allowed = client.post(url, headers=AUTH, json={'decision': 'accept', 'allow_model_read': True}).raise_for_status().json()
        assert allowed['task_id'] == task_id
        assert wait_status(client, task_id, 'completed')['result'] == '研究摘要'
        assert len(calls) == 1
        assert '原始材料内容' in calls[0][-1].content
        assert '后来改写的原件' not in calls[0][-1].content
        assert runtime.permission_broker(task_id).capabilities == frozenset()
        assert client.post(url, headers=AUTH, json={'decision': 'accept', 'allow_model_read': True}).json()['task_id'] == task_id
    asyncio.run(service.shutdown())



def test_new_material_version_creates_separate_task_with_its_own_snapshot_and_consent(setup):
    state, inbox, material, runtime, records, first_suggestion, calls, service = setup
    try:
        with TestClient(create_app(state, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
            def accept(suggestion, *, authorize=False):
                return client.post(f'/discovery/suggestions/{suggestion}', json={
                    'decision': 'accept', 'allow_model_read': authorize,
                }).raise_for_status().json()

            first = accept(first_suggestion)
            material.write_text('第二版合成材料', encoding='utf-8')
            second_suggestion, = discover(records)
            second = accept(second_suggestion)
            assert first['path'] == second['path'] == str(material)
            assert first['version'] != second['version']
            first_task, second_task = first['task_id'], second['task_id']
            assert first_task != second_task
            assert first['runtime']['status'] == second['runtime']['status'] == 'paused'
            assert calls == []

            assert accept(first_suggestion, authorize=True)['task_id'] == first_task
            wait_status(client, first_task, 'completed')
            assert client.get(f'/runtime/tasks/{second_task}').raise_for_status().json()['status'] == 'paused'
            assert len(calls) == 1
            assert '原始材料内容' in calls[0][-1].content
            assert '第二版合成材料' not in calls[0][-1].content

            assert accept(second_suggestion, authorize=True)['task_id'] == second_task
            wait_status(client, second_task, 'completed')
            assert len(calls) == 2
            assert '第二版合成材料' in calls[1][-1].content
            assert '原始材料内容' not in calls[1][-1].content
            for original in (first, second):
                repeated = accept(original['id'], authorize=True)
                assert repeated['task_id'] == original['task_id']
                assert repeated['version'] == original['version']
            assert len(runtime.background_tasks()) == len(calls) == 2
    finally:
        asyncio.run(service.shutdown())


def test_repeated_discovery_authorization_does_not_resume_user_paused_task(setup):
    from threading import Event

    state, inbox, _, runtime, _, number, _, _ = setup
    entered = Event()

    class Adapter:
        async def send(self, messages, tools):
            entered.set()
            await asyncio.Future()

    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker)
    try:
        with TestClient(create_app(state, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
            url = f'/discovery/suggestions/{number}'
            first = client.post(url, json={'decision': 'accept'}).raise_for_status().json()
            task_id = first['task_id']
            authorization = {'decision': 'accept', 'allow_model_read': True}
            client.post(url, json=authorization).raise_for_status()
            assert entered.wait(2)
            client.post(f'/runtime/tasks/{task_id}/pause').raise_for_status()
            replay = client.post(url, json=authorization).raise_for_status().json()
            assert replay['task_id'] == task_id and replay['runtime']['status'] == 'paused'
            assert [event['type'] for event in runtime.events(task_id)].count('task_resumed') == 1
    finally:
        asyncio.run(service.shutdown())


def test_weekly_discovery_reports_missing_skill_and_does_not_create_task(setup):
    state, inbox, material, runtime, records, _, calls, service = setup
    weekly_inbox = state.parent / 'weekly'
    weekly_inbox.mkdir()
    records.configure('weekly-project', material, 'weekly')
    number, = discover(records)
    with TestClient(create_app(state, inbox, 'test-token', weekly_inbox=weekly_inbox,
                               runtime_service=service), headers=AUTH) as client:
        url = f'/discovery/suggestions/{number}'
        plan = client.get(url).raise_for_status().json()
        assert plan['available'] is False
        assert '周报 Skill' in plan['unavailable_reason']
        response = client.post(url, json={'decision': 'accept', 'allow_model_read': True})
        assert response.status_code == 409
        assert response.json()['detail'] == plan['unavailable_reason']
    assert records.get(number)['status'] == 'pending'
    assert runtime.background_tasks() == []
    assert calls == []

def test_material_changed_before_accept_requires_new_suggestion(setup):
    state, inbox, material, runtime, records, number, calls, service = setup
    material.write_text('新版本', encoding='utf-8')
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)) as client:
        result = client.post(f'/discovery/suggestions/{number}', headers=AUTH, json={'decision': 'accept'})
        assert result.status_code == 409
        replacement = result.json()['detail']['suggestion_id']
        assert replacement != number
        assert records.get(number)['status'] == 'superseded'
        assert records.get(replacement)['status'] == 'pending'
        assert runtime.background_tasks() == []
    assert calls == []


@pytest.mark.parametrize('change', ['delete', 'unreadable', 'unsupported', 'template'])
def test_missing_material_or_capability_does_not_claim_accepted(setup, change):
    state, inbox, material, runtime, records, number, calls, service = setup
    if change == 'delete':
        material.unlink()
    elif change == 'unreadable':
        material.chmod(0)
    elif change == 'unsupported':
        renamed = material.with_suffix('.pdf')
        material.rename(renamed)
        with records.store.session() as db:
            db.execute('UPDATE discovery_suggestions SET path=? WHERE id=?', (str(renamed), number))
    else:
        with records.store.session() as db:
            db.execute('UPDATE discovery_suggestions SET template=NULL WHERE id=?', (number,))
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)) as client:
        assert client.post(f'/discovery/suggestions/{number}', headers=AUTH, json={'decision': 'accept'}).status_code == 409
        assert records.get(number)['status'] == 'pending'
        assert runtime.background_tasks() == []
    assert calls == []


def test_failed_link_write_rolls_back_task_and_session(setup):
    state, inbox, material, runtime, records, number, calls, service = setup
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER fail_discovery_link BEFORE UPDATE OF task_id ON discovery_suggestions
            BEGIN SELECT RAISE(ABORT, 'injected link failure'); END""")
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service), raise_server_exceptions=False) as client:
        result = client.post(f'/discovery/suggestions/{number}', headers=AUTH, json={'decision': 'accept'})
        assert result.status_code == 500
        assert records.get(number)['status'] == 'pending'
        assert runtime.background_tasks() == []
        with runtime.store.session() as db:
            assert db.execute('SELECT COUNT(*) FROM runtime_sessions').fetchone()[0] == 0
    assert calls == []


@pytest.mark.parametrize('grant_saved_before_restart', [False, True])
def test_waiting_discovery_task_is_queryable_and_authorizable_after_restart(setup, grant_saved_before_restart):
    state, inbox, material, runtime, records, number, calls, service = setup
    url = f'/discovery/suggestions/{number}'
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)) as client:
        first = client.post(url, headers=AUTH, json={'decision': 'accept'}).raise_for_status().json()
        client.portal.call(service.shutdown)
    task_id = first['task_id']
    if grant_saved_before_restart:
        records.authorize_model(number)
    assert runtime.task(task_id)['status'] == 'paused'
    assert calls == []
    class Adapter:
        async def send(self, messages, tools):
            calls.append(messages)
            return ModelTurn(text='重启后完成')
    recovered = RuntimeService(RuntimeStore(Store(state / 'tickets.sqlite3')), Adapter,
                               permission_factory=PermissionBroker)
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=recovered)) as client:
        again = client.post(url, headers=AUTH, json={'decision': 'accept'}).raise_for_status().json()
        assert again['task_id'] == task_id
        assert len(runtime.background_tasks()) == 1
        response = client.post(url, headers=AUTH, json={'decision': 'accept', 'allow_model_read': True})
        assert response.status_code == 200
        assert wait_status(client, task_id, 'completed')['result'] == '重启后完成'
        assert len(calls) == 1
    asyncio.run(recovered.shutdown())


@pytest.mark.parametrize('recovery', ['restart', 'restore'])
def test_queued_discovery_recovers_once_with_original_snapshot(setup, tmp_path, recovery):
    state, inbox, material, runtime, records, number, calls, service = setup
    # 没有执行名额，模拟已受理但尚未开始的排队任务。
    queued = RuntimeService(runtime, service.adapter_factory, permission_factory=PermissionBroker,
                            execution_slots=asyncio.Semaphore(0))
    url = f'/discovery/suggestions/{number}'
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=queued)) as client:
        first = client.post(url, headers=AUTH,
                            json={'decision': 'accept', 'allow_model_read': True}).raise_for_status().json()
        task_id = first['task_id']
        assert calls == []
        assert task_id in records.queued_tasks()
        original_session = runtime.latest_session(task_id)['id']
        original_permission = runtime.permission_broker(task_id).state
        client.portal.call(queued.shutdown)
    material.write_text('重启后修改的原件', encoding='utf-8')
    destination = state
    if recovery == 'restore':
        state.chmod(0o700)
        archive, destination = tmp_path / 'backup', tmp_path / 'restored'
        backup(state, archive)
        restore(archive, destination)
    resumed_runtime = RuntimeStore(Store(destination / 'tickets.sqlite3'))
    recover_url = f'/runtime/tasks/{task_id}/recover'
    if recovery == 'restore':
        restored_service = RuntimeService(resumed_runtime, service.adapter_factory, permission_factory=PermissionBroker)
        with TestClient(create_app(destination, inbox, 'test-token', runtime_service=restored_service)) as client:
            assert records.get(number)['model_authorized'] == 1
            restored_records = DiscoveryRecords(resumed_runtime.store)
            assert restored_records.get(number)['model_authorized'] == 0
            assert restored_records.queued_tasks() == []
            assert calls == []
            denied = client.post(recover_url, headers=AUTH)
            assert denied.status_code == 409 and '授权模型读取' in denied.json()['detail']
            assert not any(event['type'] == 'task_recovered' for event in resumed_runtime.events(task_id))
            renewed = client.post(url, headers=AUTH,
                                  json={'decision': 'accept', 'allow_model_read': True}).raise_for_status().json()
            assert renewed['task_id'] == task_id and calls == []
    recovered = RuntimeService(resumed_runtime, service.adapter_factory, permission_factory=PermissionBroker)
    with TestClient(create_app(destination, inbox, 'test-token', runtime_service=recovered)) as client:
        if recovery == 'restore':
            assert not any(event['type'] == 'task_recovered' for event in resumed_runtime.events(task_id))
            assert calls == []
            client.post(recover_url, headers=AUTH).raise_for_status()
        assert wait_status(client, task_id, 'completed')['result'] == '研究摘要'
        again = client.post(url, headers=AUTH,
                            json={'decision': 'accept', 'allow_model_read': True}).raise_for_status().json()
        assert again['task_id'] == task_id
        assert len(calls) == 1
        assert '原始材料内容' in calls[0][-1].content
        assert '重启后修改的原件' not in calls[0][-1].content
        assert resumed_runtime.latest_session(task_id)['id'] == original_session
        assert resumed_runtime.permission_broker(task_id).state == original_permission
        assert resumed_runtime.permission_broker(task_id).capabilities == frozenset()
        assert len(resumed_runtime.attempts(task_id)) == 1
    asyncio.run(recovered.shutdown())


def test_started_discovery_does_not_automatically_replay_after_restart(setup):
    from threading import Event

    state, inbox, material, runtime, records, number, calls, service = setup
    entered = Event()
    class WaitingAdapter:
        async def send(self, messages, tools):
            calls.append(messages)
            entered.set()
            await asyncio.Event().wait()
    running = RuntimeService(runtime, WaitingAdapter, permission_factory=PermissionBroker)
    url = f'/discovery/suggestions/{number}'
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=running)) as client:
        task_id = client.post(url, headers=AUTH,
                              json={'decision': 'accept', 'allow_model_read': True}).raise_for_status().json()['task_id']
        assert entered.wait(3)
        client.portal.call(running.shutdown)
    assert task_id not in records.queued_tasks()
    recovered = RuntimeService(RuntimeStore(Store(state / 'tickets.sqlite3')), service.adapter_factory,
                               permission_factory=PermissionBroker)
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=recovered)) as client:
        detail = client.get(f'/runtime/tasks/{task_id}', headers=AUTH).raise_for_status().json()
        assert detail['status'] == 'running'
        assert len(calls) == 1
        assert not any(e['type'] == 'task_recovered' for e in runtime.events(task_id))
        client.post(f'/runtime/tasks/{task_id}/recover', headers=AUTH).raise_for_status()
        assert wait_status(client, task_id, 'completed')['result'] == '研究摘要'
        assert len(calls) == 2
        assert len(runtime.attempts(task_id)) == 1
    asyncio.run(recovered.shutdown())


@pytest.mark.parametrize('repeat_completed_tool', [False, True])
def test_discovery_recovery_reuses_completed_tool_and_preserves_original_budget(setup, repeat_completed_tool):
    from datetime import datetime, timedelta, timezone
    from hashlib import sha256

    from personal_ai.domain.calls import ToolCall, ToolResult

    state, inbox, material, runtime, records, number, calls, service = setup
    async def run():
        second_turn = asyncio.Event()
        executed = []
        class Gateway:
            async def execute(self, call, binding):
                executed.append(call.id)
                return ToolResult('ok', '已读取固定快照', data={'text': '原始材料内容'})
        class InterruptedAdapter:
            async def send(self, messages, tools):
                calls.append(messages)
                if len(calls) == 1:
                    return ModelTurn(tool_calls=(ToolCall('read-once', 'read', {'path': str(material)}),))
                second_turn.set()
                await asyncio.Event().wait()
        def permissions():
            broker = PermissionBroker()
            broker.authorize(['document.read'], expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                             read_files=[str(material)])
            return broker
        running = RuntimeService(runtime, InterruptedAdapter, gateway_factory=Gateway, permission_factory=permissions,
                                 max_turns=3, max_tool_calls=1, max_tool_proposals=2)
        record = records.get(number)
        handle = await running.submit('分析原始材料内容', mode='background', discovery_submission={
            'id': number, 'version': record['version'], 'model_authorized': True,
            'snapshot_digest': sha256(b'fixture').hexdigest(),
        })
        async with asyncio.timeout(3):
            await second_turn.wait()
        original_permission = runtime.permission_broker(handle.task_id)
        await running.shutdown()
        assert executed == ['read-once']
        assert runtime.task(handle.task_id)['status'] == 'running'
        class RecoveredAdapter:
            async def send(self, messages, tools):
                calls.append(messages)
                assert any(m.role == 'tool' and '已读取固定快照' in m.content for m in messages)
                if repeat_completed_tool:
                    return ModelTurn(tool_calls=(ToolCall('repeat-read', 'read', {'path': str(material)}),))
                return ModelTurn(text='利用已有读取结果完成')
        reopened = RuntimeStore(Store(state / 'tickets.sqlite3'))
        recovered = RuntimeService(reopened, RecoveredAdapter, gateway_factory=Gateway,
                                   permission_factory=permissions, max_turns=99, max_tool_calls=99,
                                   max_tool_proposals=99)
        assert await recovered.resume_persisted(handle.task_id)
        result = await recovered.wait(handle.task_id)
        assert result.status == ('blocked' if repeat_completed_tool else 'completed')
        assert executed == ['read-once']
        task = reopened.task(handle.task_id)
        assert task['model_call_limit'] == 3
        assert task['tool_call_limit'] == 1
        assert task['tool_proposal_limit'] == 2
        assert task['tool_calls'] == 1
        assert task['tool_proposals'] == (2 if repeat_completed_tool else 1)
        assert len(reopened.model_calls(handle.task_id)) == 3
        assert reopened.latest_session(handle.task_id)['id'] == handle.session_id
        assert len(reopened.attempts(handle.task_id)) == 1
        assert reopened.permission_broker(handle.task_id) == original_permission
        await recovered.shutdown()
    asyncio.run(run())


def test_discovery_unknown_tool_result_waits_for_confirmation_across_restart(setup):
    from hashlib import sha256

    from personal_ai.domain.calls import ToolCall, ToolResult

    state, inbox, material, runtime, records, number, calls, service = setup
    async def run():
        executed = []
        class Gateway:
            async def execute(self, call, binding):
                executed.append(call.id)
                return ToolResult('unknown', '结果无法核对', side_effect='process')
        class Adapter:
            async def send(self, messages, tools):
                calls.append(messages)
                if len(calls) == 1:
                    return ModelTurn(tool_calls=(ToolCall('uncertain', 'bash', {'command': 'inspect'}),))
                return ModelTurn(text='按确认结果继续')
        # 此处不注入 PermissionBroker，仅验证恢复契约；不作为真实工具授权证据。
        running = RuntimeService(runtime, Adapter, gateway_factory=Gateway, max_turns=3, max_tool_calls=1)
        record = records.get(number)
        handle = await running.submit('执行已受理任务', discovery_submission={
            'id': number, 'version': record['version'], 'model_authorized': True,
            'snapshot_digest': sha256(b'fixture').hexdigest(),
        })
        assert (await running.wait(handle.task_id)).status == 'awaiting_user'
        await running.shutdown()
        reopened = RuntimeStore(Store(state / 'tickets.sqlite3'))
        recovered = RuntimeService(reopened, Adapter, gateway_factory=Gateway, max_turns=99, max_tool_calls=99)
        assert handle.task_id not in records.queued_tasks()
        assert not await recovered.resume_persisted(handle.task_id)
        assert executed == ['uncertain']
        assert len(calls) == 1
        assert (await recovered.resolve_confirmation(handle.task_id, 'succeeded')).task_id == handle.task_id
        assert (await recovered.wait(handle.task_id)).status == 'completed'
        assert executed == ['uncertain']
        assert reopened.task(handle.task_id)['tool_calls'] == 1
        assert reopened.task(handle.task_id)['tool_call_limit'] == 1
        assert len(reopened.attempts(handle.task_id)) == 1
        await recovered.shutdown()
    asyncio.run(run())


def test_restored_discovery_requires_renewed_model_access_before_confirming_success(setup, tmp_path):
    from personal_ai.domain.calls import ToolCall

    state, inbox, _, runtime, records, number, calls, service = setup
    task, session = runtime.create_submission(
        '恢复发现任务', '处理已有快照', mode='background', system_messages=lambda _: (),
        discovery_submission={'id': number, 'version': records.get(number)['version'],
                              'model_authorized': True, 'snapshot_digest': 'fixture'},
    )
    tool = runtime.record_tool_call(task, session, ToolCall('uncertain', 'write'),
                                    status='dispatched', side_effect='filesystem')
    assert runtime.reconcile_interrupted_tools(task, session)
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)):
        pass
    state.chmod(0o700)
    archive, destination = tmp_path / 'backup', tmp_path / 'restored'
    backup(state, archive)
    restore(archive, destination)
    restored = RuntimeStore(Store(destination / 'tickets.sqlite3'))
    recovered = RuntimeService(restored, service.adapter_factory)

    with TestClient(create_app(destination, inbox, 'test-token', runtime_service=recovered)) as client:
        route = f'/runtime/tasks/{task}/resolve'
        confirmation = {'resolution': 'succeeded', 'tool_record_id': tool}
        denied = client.post(route, headers=AUTH, json=confirmation)
        assert denied.status_code == 409 and '授权模型读取' in denied.json()['detail']
        assert restored.task(task)['status'] == 'awaiting_user'
        unresolved, = restored.tool_calls(task)
        assert unresolved['id'] == tool and unresolved['resolution'] is None
        assert restored.model_calls(task) == []
        assert calls == []

        renewed = client.post(f'/discovery/suggestions/{number}', headers=AUTH,
                              json={'decision': 'accept', 'allow_model_read': True}).raise_for_status().json()
        assert renewed['task_id'] == task and calls == []
        resumed = client.post(route, headers=AUTH, json=confirmation).raise_for_status().json()
        assert resumed['session_id'] == session
        assert wait_status(client, task, 'completed')['result'] == '研究摘要'
        assert len(calls) == 1
        resolved, = restored.tool_calls(task)
        assert resolved['id'] == tool and resolved['resolution'] == 'succeeded'


@pytest.mark.parametrize('entry', ['retry', 'cli-replay'])
def test_restored_discovery_requires_model_access_before_creating_retry(setup, tmp_path, entry):
    state, inbox, _, runtime, records, number, calls, service = setup
    task, session = runtime.create_submission(
        '恢复发现任务', '处理已有快照', mode='background', system_messages=lambda _: (),
        discovery_submission={'id': number, 'version': records.get(number)['version'],
                              'model_authorized': True, 'snapshot_digest': 'fixture'},
    )
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    runtime.store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)):
        pass
    state.chmod(0o700)
    archive, destination = tmp_path / 'backup', tmp_path / 'restored'
    backup(state, archive)
    restore(archive, destination)
    restored = RuntimeStore(Store(destination / 'tickets.sqlite3'))
    recovered = RuntimeService(restored, service.adapter_factory)

    with TestClient(create_app(destination, inbox, 'test-token', runtime_service=recovered), headers=AUTH) as client:
        route, body = (f'/runtime/tasks/{task}/retry', None) if entry == 'retry' else (
            f'/runtime/repairs/{repair}/cli-replay', {'allow_cli_replay': True},
        )
        original = restored.attempts(task), restored.store.get_repair(repair)
        denied = client.post(route, json=body)
        assert denied.status_code == 409 and '授权模型读取' in denied.json()['detail']
        assert restored.task(task)['status'] == 'failed'
        assert (restored.attempts(task), restored.store.get_repair(repair)) == original
        assert calls == []

        client.post(f'/discovery/suggestions/{number}',
                    json={'decision': 'accept', 'allow_model_read': True}).raise_for_status()
        assert calls == []
        assert client.post(route, json=body).status_code == 202
        assert wait_status(client, task, 'completed')['result'] == '研究摘要'
        assert len(restored.attempts(task)) == 2
        assert len(calls) == 1


@pytest.mark.parametrize('side_effect,tool_status,task_status', [
    ('filesystem', 'unknown', 'awaiting_user'),
    ('none', 'cancelled', 'running'),
])
def test_restart_reconciles_unfinished_tools_before_showing_attention(setup, side_effect, tool_status, task_status):
    from personal_ai.domain.calls import ToolCall

    state, inbox, _, runtime, records, number, calls, service = setup
    task_id, session_id = runtime.create_submission(
        '处理中断的任务', '处理材料', mode='background', system_messages=lambda _: (),
        model_call_limit=2, tool_call_limit=1, discovery_submission={
            'id': number, 'version': records.get(number)['version'],
            'model_authorized': True, 'snapshot_digest': 'fixture',
        },
    )
    runtime.event(task_id, session_id, 'task_started', {})
    model_id = runtime.start_model_call(task_id, session_id, 1)
    tool_id = runtime.record_tool_call(
        task_id, session_id, ToolCall('first', 'write' if side_effect == 'filesystem' else 'read', {}),
        model_call_id=model_id, status='dispatched', side_effect=side_effect,
    )
    for _ in range(2):
        reopened = RuntimeStore(Store(state / 'tickets.sqlite3'))
        recovered = RuntimeService(reopened, service.adapter_factory, permission_factory=PermissionBroker)
        with TestClient(create_app(state, inbox, 'test-token', runtime_service=recovered)) as client:
            task = client.get(f'/runtime/tasks/{task_id}', headers=AUTH).raise_for_status().json()
            assert task['status'] == task_status
            attention = client.get('/attention', headers=AUTH).raise_for_status().json()
            entries = [item for item in attention if item.get('task_id') == task_id]
            if side_effect == 'filesystem':
                assert task['pending_confirmation']['id'] == tool_id
                assert [item['type'] for item in entries] == ['runtime_confirmation']
                assert entries[0]['tool_record_id'] == tool_id
                assert client.post(f'/runtime/tasks/{task_id}/recover', headers=AUTH).status_code == 409
            else:
                assert [item['type'] for item in entries] == ['runtime_recovery']
            assert calls == []
            assert reopened.tool_calls(task_id)[0]['status'] == tool_status
            assert reopened.model_calls(task_id)[0]['status'] == 'interrupted'
            assert reopened.task(task_id)['tool_calls'] == 1
            assert reopened.latest_session(task_id)['id'] == session_id
            assert len(reopened.attempts(task_id)) == 1
            assert len([event for event in reopened.events(task_id) if event['type'] == 'tool_interrupted']) == 1


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")
