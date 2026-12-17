import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from sqlite3 import OperationalError, SQLITE_BUSY
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
from personal_ai.capabilities.registry import ToolRegistry
from personal_ai.domain.session import Message
from personal_ai.domain.usage import TokenUsage
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.personalization.memory import Memory
from personal_ai.policy import PermissionBroker
from personal_ai.runtime import ModelTurn, RuntimeHandle, RuntimeHooks, RuntimeService, RuntimeStore, ToolCall, ToolResult


class ReferenceAdapter:
    async def send(self, messages, tools):
        return ModelTurn(text='完成')
from personal_ai.runtime.hooks import _batch_additional_context
from personal_ai.skills.registry import SkillVersions, WEEKLY


AUTH = {'Authorization': 'Bearer test-token'}


@dataclass
class FakeRuntimeService:
    permission_factory = None
    task_id: int = 7
    session_id: int = 11

    def __post_init__(self):
        self.calls = []
        self.task = {'id': self.task_id, 'status': 'running', 'goal': '写摘要'}

    async def submit(self, prompt, *, goal=None, mode='interactive', skill_version=None,
                     skill_scope=None):
        self.calls.append(('submit', prompt, goal, mode, skill_version, skill_scope))
        return RuntimeHandle(self.task_id, self.session_id)

    def status(self, task_id):
        self.calls.append(('status', task_id))
        if task_id != self.task_id:
            raise KeyError(task_id)
        return self.task

    def diagnose(self, task_id):
        self.calls.append(('diagnose', task_id))
        return {'task_id': task_id, 'category': 'runtime_failure', 'rsi_ready': False}

    def handoff_repair(self, task_id):
        self.calls.append(('handoff', task_id))
        return {'task_id': task_id, 'repair_id': 12}

    async def pause(self, task_id):
        self.calls.append(('pause', task_id))
        return True

    async def resume(self, task_id):
        self.calls.append(('resume', task_id))
        return True

    async def cancel(self, task_id):
        self.calls.append(('cancel', task_id))
        return True

    async def authorize(self, task_id, capabilities, *, expires_at):
        self.calls.append(('authorize', task_id, capabilities, expires_at))
        return True

    async def revoke(self, task_id):
        self.calls.append(('revoke', task_id))
        return True

    async def resume_persisted(self, task_id):
        self.calls.append(('recover', task_id))
        return True

    async def retry(self, task_id, *, overwrite_record_id=None, expected_attempt_id=None,
                    validate_retry=None, record_retry=None):
        if validate_retry is not None:
            validate_retry(db=None)
        if overwrite_record_id is not None:
            self.calls.append(('approve-write', task_id, overwrite_record_id))
            if overwrite_record_id != 4:
                return None
        else:
            self.calls.append(('retry', task_id))
        handle = RuntimeHandle(self.task_id, self.session_id + 1)
        if record_retry is not None:
            record_retry(handle.task_id, handle.attempt_id, db=None)
        return handle

    async def resolve_confirmation(self, task_id, resolution, *, tool_record_id=None):
        self.calls.append(('resolve', task_id, resolution, tool_record_id))
        return RuntimeHandle(self.task_id, self.session_id)


def test_runtime_api_routes_delegate_to_injected_service(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        created = client.post('/runtime/tasks', headers=AUTH, json={
            'prompt': '写摘要', 'goal': '完成周报', 'mode': 'background',
        })
        assert created.status_code == 202
        assert created.json() == {'task_id': 7, 'session_id': 11, 'status': 'running'}
        assert client.get('/runtime/tasks/7', headers=AUTH).json()['status'] == 'running'
        assert client.get('/runtime/tasks/7/diagnose', headers=AUTH).json()['category'] == 'runtime_failure'
        assert client.post('/runtime/tasks/7/repair-handoff', headers=AUTH).json()['repair_id'] == 12
        assert client.post('/runtime/tasks/7/pause', headers=AUTH).status_code == 200
        assert client.post('/runtime/tasks/7/resume', headers=AUTH).status_code == 200
        assert client.post('/runtime/tasks/7/cancel', headers=AUTH).status_code == 200
        grant = {'capabilities': ['document.read']}
        assert client.post('/runtime/tasks/7/authorize', headers=AUTH, json=grant).status_code == 422
        assert client.post('/runtime/tasks/7/authorize', headers=AUTH, json=grant | {
            'expires_at': '2099-01-01T00:00:00',
        }).status_code == 422
        assert client.post('/runtime/tasks/7/authorize', headers=AUTH, json=grant | {
            'expires_at': '2099-01-01T00:00:00Z',
        }).status_code == 200
        assert client.post('/runtime/tasks/7/revoke', headers=AUTH).status_code == 200
        assert client.post('/runtime/tasks/7/recover', headers=AUTH).status_code == 200

    assert service.calls == [
        ('submit', '写摘要', '完成周报', 'background', None, None),
        ('status', 7), ('status', 7), ('diagnose', 7), ('handoff', 7), ('pause', 7), ('status', 7),
        ('resume', 7), ('status', 7), ('cancel', 7), ('status', 7),
        ('authorize', 7, ['document.read'], datetime(2099, 1, 1, tzinfo=timezone.utc)), ('status', 7),
        ('revoke', 7), ('status', 7), ('recover', 7), ('status', 7),
    ]


def test_runtime_harness_apply_route_requires_explicit_approval(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=FakeRuntimeService())) as client:
        assert client.post('/runtime/repairs/1/apply', headers=AUTH).status_code == 422
        assert client.post('/runtime/repairs/1/apply', headers=AUTH, json={'approve': False}).status_code == 422


def test_runtime_api_rejects_incomplete_skill_binding_for_injected_service(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)

    async def submit():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
        ) as client:
            for payload in ({'skill_version': 'weekly-v2'}, {'skill_scope': 'weekly'}):
                response = await client.post('/runtime/tasks', json={'prompt': '生成周报', **payload})
                assert response.status_code == 409
                assert 'skill_version 和 skill_scope' in response.json()['detail']
            for payload in ({}, {'skill_scope': 'weekly', 'skill_version': 'weekly-v2'},
                            {'skill_scope': 'installed'}):
                response = await client.post('/runtime/tasks', json={
                    'prompt': '/weekly', 'skill_no_arguments': True, **payload,
                })
                assert response.status_code == 409
            assert service.calls == []
            response = await client.post('/runtime/tasks', json={
                'prompt': '生成周报', 'skill_version': 'weekly-v2', 'skill_scope': 'weekly',
            })
            assert response.status_code == 202

    asyncio.run(submit())
    assert service.calls[0] == ('submit', '生成周报', None, 'interactive', 'weekly-v2', 'weekly')


def test_service_shutdown_does_not_lose_cancellation_after_scheduler_wake(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token')

    async def run():
        async with asyncio.timeout(2) as deadline:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
            ) as client:
                (await client.post('/inbox/scan')).raise_for_status()
        assert not deadline.expired(), 'scheduler ignored the initial shutdown cancellation'

    asyncio.run(run())


@pytest.mark.parametrize(('scope', 'origin', 'inbox_changed', 'rejected', 'expected'), [
    ('weekly', 'weekly', False, False, 'completed'),
    ('weekly', 'weekly', True, False, 'blocked'),
    (None, 'weekly', False, False, 'blocked'),
    (None, 'research', False, False, 'completed'),
    ('weekly', 'weekly', False, True, 'blocked'),
])
def test_runtime_recovery_checks_pinned_skill(tmp_path, monkeypatch, scope, origin, inbox_changed, rejected, expected):
    research = tmp_path / 'research'
    weekly = tmp_path / 'weekly'
    current_weekly = tmp_path / 'new-weekly' if inbox_changed else weekly
    research.mkdir()
    weekly.mkdir()
    current_weekly.mkdir(exist_ok=True)
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
    dispatched = []

    class Session:
        async def run(self, prompt, *, on_dispatch, on_event):
            on_dispatch()
            dispatched.append(prompt)
            return WorkerResult(text='已完成')

        async def close(self):
            pass

    async def open_session(*, extra_env):
        return Session()

    monkeypatch.setattr(runner, 'open_session', open_session)
    db = Store(tmp_path / 'tickets.sqlite3')
    Memory(db)
    inbox = weekly if origin == 'weekly' else research
    skills = SkillVersions(db, WEEKLY) if origin == 'weekly' else SkillVersions(db)
    markdown = '# 历史任务流程'
    version = skills.propose(str(inbox), skills.baseline, markdown, [], [])
    if rejected:
        skills.decide(str(inbox), version, None, None)
    # A persisted task may pin a previous version after the active pointer changes.
    runtime = RuntimeStore(db)
    task_id, _ = runtime.create_submission(
        '生成报告', '生成报告', mode='background', skill_scope=scope, skill_version=version,
        system_messages=lambda _: (markdown,),
    )
    app = create_app(tmp_path, research, 'test-token', runner, interval=0.05, weekly_inbox=current_weekly)

    async def recover():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
        ) as client:
            route = f'/runtime/tasks/{task_id}'
            assert (await client.post(f'{route}/recover')).status_code == 200
            async with asyncio.timeout(3):
                while True:
                    task = (await client.get(route)).raise_for_status().json()
                    if task['status'] == 'completed':
                        attempt, = task['attempts']
                        artifact, = task['artifacts']
                        detail = (await client.get(f"{route}/artifacts/{artifact['id']}")).raise_for_status().json()
                        assert task['skill_version'] == attempt['skill_version'] == detail['skill_version'] == version
                        assert detail['attempt_id'] == artifact['attempt_id'] == attempt['id']
                    if task['status'] != 'running':
                        return task['status']
                    await asyncio.sleep(0.01)

    assert asyncio.run(recover()) == expected
    if expected == 'blocked':
        assert not dispatched
    else:
        assert len(dispatched) == 1 and markdown in dispatched[0]


def test_runtime_api_requires_auth_and_valid_prompt(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/runtime/tasks/7').status_code == 401
        assert client.get('/runtime/tasks/7/artifacts/1').status_code == 401
        assert client.post('/runtime/tasks', headers=AUTH, json={'prompt': '   '}).status_code == 422
        for invalid in (-1, True, '4', 2**63):
            assert client.post('/runtime/tasks', headers=AUTH, json={
                'prompt': '测试', 'tool_proposal_limit': invalid,
            }).status_code == 422


def test_runtime_api_maps_failed_control_to_conflict(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()

    class Unavailable(FakeRuntimeService):
        async def pause(self, task_id):
            return False

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=Unavailable())) as client:
        response = client.post('/runtime/tasks/7/pause', headers=AUTH)

    assert response.status_code == 409
    assert 'cannot be paused' in response.json()['detail']


def test_runtime_can_be_authorized_before_its_first_model_turn(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    database = tmp_path / 'runtime.sqlite3'
    approved = inbox / 'approved.md'
    other = inbox / 'other.md'
    approved.write_text('approved')
    other.write_text('other')
    read = ToolRegistry().get('document.read')
    calls = []

    class Adapter:
        def bind_runtime(self, *, permission, **_):
            self.permission = permission

        async def send(self, messages, tools):
            calls.append(self.permission.read_files)
            return ModelTurn(text='已完成')

    service = RuntimeService(RuntimeStore(Store(database)), Adapter, permission_factory=PermissionBroker)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        created = client.post('/runtime/tasks', headers=AUTH, json={
            'prompt': '读取资料', 'mode': 'background', 'start_paused': True,
        }).raise_for_status().json()
        task_id, session_id = created['task_id'], created['session_id']
        assert created['status'] == 'paused'
        reopened = RuntimeStore(Store(database))
        assert reopened.task(task_id)['status'] == 'paused'
        assert reopened.messages(session_id)[-1].content == '读取资料'
        assert not service.has_runnable_work()
        assert not calls

        path = f'/runtime/tasks/{task_id}'
        grant = {
            'capabilities': ['document.read'], 'expires_at': '2099-01-01T00:00:00Z',
        }
        assert client.post(f'{path}/authorize', headers=AUTH, json=grant | {
            'read_files': [str(inbox)],
        }).status_code == 422
        authorized = client.post(f'{path}/authorize', headers=AUTH, json=grant | {
            'read_files': [str(approved)],
        }).raise_for_status().json()
        assert authorized['status'] == 'paused'
        assert authorized['permission']['read_files'] == [str(approved)]
        client.post(f'{path}/authorize', headers=AUTH, json=grant).raise_for_status()
        broker = reopened.permission_broker(task_id)
        assert broker.review(ToolCall('one', 'read', {'path': str(approved)}), read).allowed
        assert not broker.review(ToolCall('two', 'read', {'path': str(other)}), read).allowed
        assert 'approved.md' not in str(reopened.events(task_id))
        assert not calls
        client.post(f'{path}/resume', headers=AUTH).raise_for_status()
        assert client.portal.call(service.wait, task_id).status == 'completed'

    assert calls == [frozenset({str(approved)})]


@pytest.mark.parametrize('target_matches_grant', [True, False])
def test_initial_conversation_grant_is_checked_again_on_retry(tmp_path, target_matches_grant):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    approved = tmp_path / 'approved.md'
    other = tmp_path / 'other.md'
    for file in (approved, other):
        file.write_text('fixture')
    target = approved if target_matches_grant else other
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    executed = []

    class Adapter:
        async def send(self, messages, tools):
            if messages[-1].role == 'tool':
                return ModelTurn(text='读取完成')
            return ModelTurn(tool_calls=(ToolCall('read-1', 'read', {'path': str(target)}),), stop_reason='tool_calls')

    class Gateway:
        async def execute(self, call, binding):
            executed.append(call.arguments['path'])
            return ToolResult('ok', '已读取')

    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker, gateway_factory=Gateway)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        created = client.post('/runtime/tasks', headers=AUTH, json={'prompt': '读取资料'}).raise_for_status().json()
        task_id = created['task_id']
        assert client.portal.call(service.wait, task_id).status == 'blocked'
        path = f'/runtime/tasks/{task_id}'
        pending = client.get(path, headers=AUTH).raise_for_status().json()['pending_initial_authorization']
        assert pending == {'tool': 'read', 'tool_record_id': runtime.tool_calls(task_id)[0]['id']}
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        grant = {'initial': True, 'capabilities': ['document.read'], 'expires_at': expires_at}
        assert client.post(f'{path}/authorize', headers=AUTH, json=grant).status_code == 422
        grant['read_files'] = [str(approved)]
        assert client.post(f'{path}/authorize', headers=AUTH, json=grant | {
            'expires_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }).status_code == 422
        granted = client.post(f'{path}/authorize', headers=AUTH, json=grant).raise_for_status().json()
        assert granted['permission']['expires_at'] == expires_at
        assert granted['permission']['read_files'] == [str(approved)]
        assert client.post(f'{path}/authorize', headers=AUTH, json=grant | {
            'read_files': [str(other)],
        }).status_code == 409
        assert executed == []
        client.post(f'{path}/retry', headers=AUTH).raise_for_status()
        assert client.portal.call(service.wait, task_id).status == ('completed' if target_matches_grant else 'blocked')
        assert executed == ([str(approved)] if target_matches_grant else [])
        if not target_matches_grant:
            assert runtime.tool_calls(task_id)[-1]['reason'] == 'path_outside_authorized_files'


def test_runtime_api_exposes_manual_retry_as_a_new_session(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post('/runtime/tasks/7/retry', headers=AUTH)

    assert response.status_code == 202
    assert response.json() == {'task_id': 7, 'session_id': 12, 'status': 'running'}
    assert service.calls == [('retry', 7), ('status', 7)]


def test_runtime_retry_rejects_a_stale_attempt_even_if_latest_attempt_also_failed(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id, first_session = runtime.create_submission('读取资料', '核对原文', system_messages=lambda _: ())
    runtime.finish(task_id, first_session, 'failed', reason='provider_connection')
    first_id = runtime.session(first_session)['attempt_id']
    second_session, second_id, _ = runtime.create_retry(task_id, require_authorized=False)
    runtime.finish(task_id, second_session, 'failed', reason='provider_connection')
    service = RuntimeService(runtime, lambda: pytest.fail('过期确认不应派发模型'))

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post(f'/runtime/tasks/{task_id}/retry', headers=AUTH,
                               params={'expected_attempt_id': first_id})
        assert response.status_code == 409
        assert '轮次已变化' in response.json()['detail']

    assert [attempt['id'] for attempt in runtime.attempts(task_id)] == [first_id, second_id]
    assert runtime.latest_session(task_id)['id'] == second_session
    assert runtime.model_calls(task_id) == []


def test_runtime_write_approval_requires_authentication_and_matching_record(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.post('/runtime/tasks/7/approve-write/4').status_code == 401
        assert client.post('/runtime/tasks/7/approve-write/5', headers=AUTH).status_code == 409
        response = client.post('/runtime/tasks/7/approve-write/4', headers=AUTH)

    assert response.status_code == 202
    assert response.json() == {'task_id': 7, 'session_id': 12, 'status': 'running'}
    assert service.calls == [('approve-write', 7, 5), ('approve-write', 7, 4), ('status', 7)]


def test_runtime_api_resolves_pending_confirmation(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post('/runtime/tasks/7/resolve', headers=AUTH,
                               json={'resolution': 'succeeded', 'tool_record_id': 4})

    assert response.status_code == 202
    assert response.json() == {'task_id': 7, 'session_id': 11, 'status': 'running'}
    assert service.calls == [('resolve', 7, 'succeeded', 4), ('status', 7)]


def test_attention_lists_current_background_overwrite_without_showing_content(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    reason = 'overwrite_requires_explicit_authorization'

    def proposal(task_id, session_id, *, preview=True):
        return runtime.record_tool_call(
            task_id, session_id, ToolCall('write-call', 'write', {'path': 'private.md', 'content': '私有拟稿'}),
            status='denied', side_effect='none', reason=reason,
            edit_preview={'path': 'private.md', 'diff': '私有预览'} if preview else None,
        )

    task_id = runtime.create_task('私有任务', mode='background')
    session_id = runtime.create_session(task_id)
    record_id = proposal(task_id, session_id)
    runtime.finish(task_id, session_id, 'blocked', reason=reason)
    interactive = runtime.create_task('交互任务')
    interactive_session = runtime.create_session(interactive)
    proposal(interactive, interactive_session)
    runtime.finish(interactive, interactive_session, 'blocked', reason=reason)
    without_diff = runtime.create_task('后台任务', mode='background')
    without_diff_session = runtime.create_session(without_diff)
    proposal(without_diff, without_diff_session, preview=False)
    runtime.finish(without_diff, without_diff_session, 'blocked', reason=reason)

    def unexpected_adapter():
        raise AssertionError('列出待审批项不应启动模型')

    service = RuntimeService(runtime, unexpected_adapter)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/attention?source=research', headers=AUTH).raise_for_status().json() == []
        item, = client.get('/attention', headers=AUTH).raise_for_status().json()
        assert (item['type'], item['task_id'], item['tool_record_id']) == (
            'runtime_write_approval', task_id, record_id,
        )
        assert '私有' not in str(item) and 'private.md' not in str(item)
        assert f'runtime-approve-write {task_id} {record_id}' in item['action']

        route = f'/runtime/tasks/{task_id}'
        assert client.post(f'{route}/reject-write/{record_id}').status_code == 401
        assert client.post(f'{route}/reject-write/{record_id + 1}', headers=AUTH).status_code == 409
        rejected = client.post(f'{route}/reject-write/{record_id}', headers=AUTH).raise_for_status().json()
        assert 'pending_write_approval' not in rejected
        assert runtime.tool_calls(task_id)[0]['resolution'] == 'rejected'
        assert client.get('/attention', headers=AUTH).raise_for_status().json() == []
        assert client.post(f'{route}/approve-write/{record_id}', headers=AUTH).status_code == 409

        attempt = runtime.create_attempt(task_id, reason='manual_retry')
        retry_session = runtime.create_session(task_id, attempt=attempt['number'])
        runtime.finish(task_id, retry_session, 'blocked', reason='tool_proposal_limit')
        assert client.get('/attention', headers=AUTH).raise_for_status().json() == []


@pytest.mark.parametrize('case', ['overwrite', 'initial_grant', 'resolved_failure', 'unresolved', 'cancelled'])
def test_followup_uses_same_session_after_stopped_operation(tmp_path, case):
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task = runtime.create_task('整理报告', model_call_limit=3)
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '整理报告'))
    if case == 'overwrite':
        reason = 'overwrite_requires_explicit_authorization'
        record = runtime.record_tool_call(
            task, session, ToolCall('write-1', 'write', {'path': 'report.md'}), status='denied',
            reason=reason, side_effect='none', edit_preview={'path': 'report.md', 'diff': '+ 新稿'})
        runtime.finish(task, session, 'blocked', reason=reason)
        assert runtime.append_followup(task, '改存新文件', max_turns=3) is None
        assert runtime.reject_overwrite(task, record)
    elif case == 'initial_grant':
        runtime.finish(task, session, 'blocked', reason='permission_not_authorized')
        assert runtime.append_followup(task, '继续读取', max_turns=3) is None
        permission = PermissionBroker()
        assert permission.authorize({'document.read'}, expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))
        runtime.set_permission(task, permission)
    elif case in {'resolved_failure', 'unresolved'}:
        record = runtime.record_tool_call(task, session, ToolCall('write-1', 'write', {'path': 'report.md'}),
                                          status='dispatched', side_effect='filesystem')
        assert runtime.reconcile_interrupted_tools(task, session)
        if case == 'unresolved':
            assert runtime.append_followup(task, '改存新文件', max_turns=3) is None
            return
        assert runtime.resolve_unknown_tool(task, 'failed', tool_record_id=record) == session
        assert runtime.repeats_unknown_tool_call(task, ToolCall('write-2', 'write', {'path': 'report.md'}))
    else:
        runtime.finish(task, session, 'cancelled', reason='cancelled')
    assert runtime.append_followup(task, '改为只列出关键结论', max_turns=3) == session
    assert runtime.messages(session)[-1].content == '改为只列出关键结论'
    assert len(runtime.attempts(task)) == 1


def test_attention_lists_only_current_background_confirmation(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    database = Store(tmp_path / 'runtime.sqlite3')
    runtime = RuntimeStore(database)
    for mode, count in [('background', 2), ('interactive', 1)]:
        task_id = runtime.create_task('任务原文', mode=mode)
        session_id = runtime.create_session(task_id)
        for index in range(count):
            runtime.record_tool_call(task_id, session_id, ToolCall(f'call-{index}', 'write'),
                                     status='dispatched', side_effect='filesystem')
        assert runtime.reconcile_interrupted_tools(task_id, session_id)

    def unexpected_adapter():
        raise AssertionError('Listing and resolving these items must not start a model')

    service = RuntimeService(RuntimeStore(database), unexpected_adapter)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/attention').status_code == 401
        assert client.get('/attention?source=research', headers=AUTH).json() == []
        item, = client.get('/attention', headers=AUTH).raise_for_status().json()
        assert item['type'] == 'runtime_confirmation'
        assert (item['task_id'], item['tool_record_id'], item['tool']) == (1, 2, 'write')
        assert '任务原文' not in str(item)

        path = '/runtime/tasks/1/resolve'
        resolved = client.post(path, headers=AUTH, json={'resolution': 'succeeded', 'tool_record_id': 2})
        assert resolved.raise_for_status().json()['status'] == 'awaiting_user'
        next_item, = client.get('/attention', headers=AUTH).raise_for_status().json()
        assert next_item['tool_record_id'] == 1

        trace = client.get('/runtime/tasks/1/trace', headers=AUTH).raise_for_status().json()
        assert [(call['id'], call['resolution']) for call in trace['tool_calls']] == [(1, None), (2, 'succeeded')]
        assert trace['model_calls'] == []

        stopped = client.post(path, headers=AUTH, json={'resolution': 'cancelled', 'tool_record_id': 1})
        assert stopped.raise_for_status().json()['status'] == 'cancelled'
        assert client.get('/attention', headers=AUTH).raise_for_status().json() == []


def test_last_tool_confirmation_requires_frozen_model_before_resuming(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission(
        '恢复原任务', '处理材料', system_messages=lambda _: (),
        model_selection={'alias': 'old-model'},
    )
    records = [runtime.record_tool_call(task, session, ToolCall(f'call-{index}', 'write'),
                                        status='dispatched', side_effect='filesystem') for index in range(2)]
    assert runtime.reconcile_interrupted_tools(task, session)
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner)) as client:
        route = f'/runtime/tasks/{task}/resolve'

        def resolve(record, resolution):
            return client.post(route, headers=AUTH, json={'tool_record_id': record, 'resolution': resolution})

        partial = resolve(records[1], 'succeeded').raise_for_status()
        assert partial.json()['status'] == 'awaiting_user'
        before = runtime.task(task), runtime.messages(session), runtime.events(task), runtime.tool_calls(task)
        rejected = resolve(records[0], 'succeeded')
        assert rejected.status_code == 409
        assert '冻结的模型配置已变化' in rejected.json()['detail']
        assert (runtime.task(task), runtime.messages(session), runtime.events(task), runtime.tool_calls(task)) == before
        assert runtime.model_calls(task) == []
        assert resolve(records[0], 'cancelled').raise_for_status().json()['status'] == 'cancelled'


@pytest.mark.parametrize(('mode', 'status'), [
    ('interactive', 'running'), ('background', 'running'), ('background', 'paused'),
])
def test_startup_reconciles_inflight_model_call_without_tool_activity(tmp_path, mode, status):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id, session_id = runtime.create_submission('原目标', '原提示', mode=mode, system_messages=lambda _: ())
    completed = runtime.start_model_call(task_id, session_id, 1)
    runtime.finish_model_call(completed, status='completed', stop_reason='tool_use', tokens=12)
    pending = runtime.start_model_call(task_id, session_id, 2)
    if status == 'paused':
        runtime.pause(task_id, session_id)
    calls = []

    def adapter():
        calls.append('模型派发')
        raise AssertionError('启动核对不能重新派发')

    traces = []
    for _ in range(2):
        service = RuntimeService(runtime, adapter)
        with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
            trace = client.get(f'/runtime/tasks/{task_id}/trace').raise_for_status().json()
            traces.append(trace['model_calls'])
            first, second = trace['model_calls']
            assert (first['id'], first['status'], first['tokens']) == (completed, 'completed', 12)
            assert (second['id'], second['status'], second['stop_reason']) == (pending, 'interrupted', 'interrupted')
            assert second['tokens'] is None and second['finished_at'] is not None
            assert runtime.model_call_progress(session_id) == (2, 2)
            assert runtime.task(task_id)['status'] == status
    assert traces[0] == traces[1]
    interrupted = [event for event in runtime.events(task_id) if event['type'] == 'model_calls_interrupted']
    assert len(interrupted) == 1 and interrupted[0]['detail'] == {'count': 1}
    assert calls == []


def test_startup_trace_closes_tool_proposal_even_without_an_inflight_model_call(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('生成文件', '按要求生成文件', system_messages=lambda _: ())
    model_call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(model_call, status='completed', stop_reason='tool_use', tokens=12)
    tool = runtime.record_tool_call(task, session, ToolCall('pending-write', 'write'), model_call_id=model_call)

    def adapter():
        pytest.fail('服务启动只核对记录')

    service = RuntimeService(runtime, adapter)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        trace = client.get(f'/runtime/tasks/{task}/trace').raise_for_status().json()
    record, = trace['tool_calls']
    assert (record['id'], record['status'], record['reason']) == (tool, 'cancelled', 'tool_dispatch_interrupted')
    assert trace['model_calls'][0]['status'] == 'completed'
    assert runtime.task(task)['tool_calls'] == 0
    assert runtime.pending_confirmation(task) is None


def test_attention_lists_unmanaged_background_tasks_without_recovering_them(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    def no_system_messages(_task_id):
        return ()

    running, session = runtime.create_submission('原始目标', '原始提示词', mode='background',
                                                 system_messages=no_system_messages)
    paused, paused_session = runtime.create_submission('暂停目标', '原始提示词', mode='background',
                                                       system_messages=no_system_messages)
    runtime.pause(paused, paused_session)
    unclaimed, _ = runtime.create_submission('待接管目标', '待接管提示词', mode='background',
                                             system_messages=no_system_messages)
    runtime.create_submission('交互式任务', '原始提示词', system_messages=no_system_messages)
    runtime.create_task('没有用户消息', mode='background')
    runtime.record_tool_call(running, session, ToolCall('call-1', 'write'),
                             status='dispatched', side_effect='filesystem')

    def unexpected_adapter():
        raise AssertionError('Listing and reconciling an uncertain tool must not start a model')

    service = RuntimeService(runtime, unexpected_adapter)
    from fastapi.responses import Response

    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)

    @app.middleware('http')
    async def lose_recovery_response(request, call_next):
        response = await call_next(request)
        if request.url.path == f'/runtime/tasks/{paused}/recover' and response.status_code == 200:
            return Response(status_code=503)
        return response

    with TestClient(app) as client:
        def attention():
            return client.get('/attention', headers=AUTH).raise_for_status().json()

        items = attention()
        assert [(item['type'], item['task_id']) for item in items] == [
            ('runtime_confirmation', running), ('runtime_recovery', paused), ('runtime_recovery', unclaimed),
        ]
        assert items[1]['status'] == 'paused'
        assert '原始' not in str(items)
        for index in range(20):
            runtime.create_task(f'较新的后台任务 {index}', mode='background')
        rows = client.get('/runtime/tasks', headers=AUTH).raise_for_status().json()
        assert {row['id']: row['pending_action'] for row in rows[:3]} == {
            running: 'confirm_tool', paused: 'recover', unclaimed: 'recover',
        }
        assert client.get('/attention?source=research', headers=AUTH).json() == []
        assert runtime.tool_calls(running)[0]['status'] == 'unknown'
        assert runtime.task(running)['status'] == 'awaiting_user'
        before = runtime.call_trace(running), runtime.events(running)
        diagnosis = client.get(f'/runtime/tasks/{running}/diagnose', headers=AUTH).raise_for_status().json()
        record_id = items[0]['tool_record_id']
        assert diagnosis['category'] == 'waiting_user' and diagnosis['repair_layer'] == 'none'
        assert f'runtime-resolve {running} <结果> --tool-record-id {record_id}' in diagnosis['next_action']
        assert '核实实际执行结果' in diagnosis['next_action']
        assert (runtime.call_trace(running), runtime.events(running)) == before
        assert [event['type'] for event in runtime.events(paused)].count('task_recovered') == 0

        for number in (paused, unclaimed):
            before = runtime.call_trace(number), runtime.events(number)
            diagnosis = client.get(f'/runtime/tasks/{number}/diagnose', headers=AUTH).raise_for_status().json()
            assert diagnosis['category'] == 'awaiting_recovery'
            assert diagnosis['repair_layer'] == 'none'
            assert f'runtime-recover {number}' in diagnosis['next_action']
            assert ('仍保持暂停' in diagnosis['next_action']) == (number == paused)
            assert (runtime.call_trace(number), runtime.events(number)) == before

        recovered = client.post(f'/runtime/tasks/{paused}/recover', headers=AUTH)
        assert recovered.status_code == 503
        assert runtime.task(paused)['status'] == 'paused'
        assert sum(event['type'] == 'task_recovered' for event in runtime.events(paused)) == 1
        assert client.post(f'/runtime/tasks/{running}/recover', headers=AUTH).status_code == 409
        diagnosis = client.get(f'/runtime/tasks/{paused}/diagnose', headers=AUTH).raise_for_status().json()
        assert diagnosis['category'] == 'paused'
        assert f'runtime-resume {paused}' in diagnosis['next_action']
        assert 'runtime-recover' not in diagnosis['next_action']
        assert [(item['type'], item['task_id']) for item in attention()] == [
            ('runtime_confirmation', running), ('runtime_recovery', unclaimed),
        ]
        rows = client.get('/runtime/tasks', headers=AUTH).raise_for_status().json()
        assert all(row['pending_action'] != 'recover' for row in rows if row['id'] == paused)

    assert runtime.task(paused)['status'] == 'cancelled'
    assert runtime.call_trace(paused)['model_calls'] == []
    assert runtime.task(unclaimed)['status'] == 'running'


@pytest.mark.parametrize('enabled', [False, True])
def test_runtime_doctor_reports_service_state(tmp_path, enabled):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService() if enabled else None

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/runtime/doctor').status_code == 401
        diagnosis = client.get('/runtime/doctor', headers=AUTH).raise_for_status().json()
        assert diagnosis['confirmed']['runtime_enabled'] is enabled
        if enabled:
            assert 'next_action' not in diagnosis
        else:
            assert '--env-file .env' in diagnosis['next_action']
            assert client.get('/runtime/tasks/7', headers=AUTH).status_code == 404


def test_managed_runtime_resolves_approved_project_skill_and_freezes_selection(tmp_path):
    research, weekly = tmp_path / 'research', tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    db = Store(tmp_path / 'tickets.sqlite3')
    Memory(db)
    skills = SkillVersions(db, WEEKLY)
    published = skills.propose(str(weekly), WEEKLY, '# 已发布周报流程', [], [])
    unapproved = skills.propose(str(weekly), WEEKLY, '# 待审流程', [], [])
    with db.session() as connection:
        connection.execute('UPDATE skill_versions SET published_by_evaluation=1 WHERE id=?', (published,))
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)

    with TestClient(create_app(tmp_path, research, 'test-token', runner, weekly_inbox=weekly), headers=AUTH) as client:
        path = '/skills/project-binding'
        selection = {'source': 'weekly', 'project_key': '项目甲/乙'}

        def bind(version, source='weekly'):
            return client.put(path, params={'source': source}, json={
                'project_key': selection['project_key'], 'skill_version': version,
            })

        def submit(**options):
            return client.post('/runtime/tasks', json={
                'prompt': '运行周报流程', 'start_paused': True, 'project_key': selection['project_key'], **options,
            })

        assert bind(unapproved).status_code == 409
        assert bind(published, 'research').status_code == 409
        assert bind(published).status_code == 200
        assert client.get(path, params=selection).json()['skill_version'] == published
        scoped = submit().raise_for_status().json()
        explicit = submit(skill_scope='weekly', skill_version=WEEKLY).raise_for_status().json()
        choices = client.get('/runtime/skills', params={'project_key': selection['project_key']}).raise_for_status().json()
        assert {'alias': 'weekly', 'version': published, 'description': '# 已发布周报流程'} in choices
        listed = submit(skill_scope='weekly', skill_version=published).raise_for_status().json()
        assert submit(skill_scope='weekly', skill_version=unapproved).status_code == 409
        linked = submit(prompt='同一会话中的另一项任务', skill_scope='research',
                        previous_task_id=scoped['task_id']).raise_for_status().json()
        linked_history = client.get(f"/runtime/sessions/{linked['session_id']}").raise_for_status().json()
        assert [message['content'] for message in linked_history['messages']] == ['运行周报流程', '同一会话中的另一项任务']
        linked_runtime = RuntimeStore(db)
        assert [message.content for message in linked_runtime.messages(linked['session_id']) if message.role == 'user'] == [
            '同一会话中的另一项任务',
        ]
        assert client.post('/runtime/tasks', json={'prompt': '错误项目', 'skill_scope': 'research', 'start_paused': True,
                                                  'previous_task_id': scoped['task_id']}).status_code == 409
        assert bind('technical-research-v1', 'research').status_code == 200
        assert submit().status_code == 409
        assert submit(skill_scope='weekly').status_code == 202
        assert client.delete(path, params=selection).raise_for_status().json()['skill_version'] is None
        default = submit(skill_scope='weekly').raise_for_status().json()
        assert submit(skill_scope='weekly', skill_version=published).status_code == 409
        runtime = RuntimeStore(db)
        for handle, expected in ((scoped, published), (listed, published), (explicit, WEEKLY), (default, WEEKLY)):
            state = client.get(f"/runtime/tasks/{handle['task_id']}").raise_for_status().json()
            assert state['skill_scope'] == 'weekly' and state['skill_version'] == expected
            assert state['attempts'][0]['skill_version'] == expected
            assert state['permission']['state'] == 'declared'
            assert any(expected in message.content for message in runtime.messages(handle['session_id'])
                       if message.role == 'system')


def test_runtime_call_trace_is_task_scoped_and_omits_tool_arguments(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id = runtime.create_task('仅用于任务状态的原文')
    session_id = runtime.create_session(task_id)
    model_call = runtime.start_model_call(task_id, session_id, 1)
    tool_call = runtime.record_tool_call(task_id, session_id, ToolCall('call-1', 'read', {'path': '/private/file'}),
                                         model_call_id=model_call)
    runtime.finish_tool_call(tool_call, status='denied', reason='permission_not_authorized')
    runtime.finish_model_call(model_call, status='failed', stop_reason='model_timeout',
                              token_usage=TokenUsage(input=9))
    runtime.event(task_id, session_id, 'model_provider_retry', {
        'reason': 'provider_http_503', 'model_call_id': model_call,
    })
    other_task = runtime.create_task('另一个任务')
    other_session = runtime.create_session(other_task)
    other_call = runtime.start_model_call(other_task, other_session, 1)
    runtime.event(other_task, other_session, 'model_provider_retry', {
        'reason': 'provider_http_429', 'model_call_id': other_call,
    })
    service = RuntimeService(runtime, lambda: None)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        route = f'/runtime/tasks/{task_id}/trace'
        assert client.get(route).status_code == 401
        assert client.get('/runtime/tasks/999/trace', headers=AUTH).status_code == 404
        response = client.get(route, headers=AUTH).raise_for_status()
        trace = response.json()
        model, = trace['model_calls']
        tool, = trace['tool_calls']
        assert model['id'] == tool['model_call_id'] == model_call
        assert model['attempt_id'] == tool['attempt_id'] == runtime.attempt(task_id, 1)['id']
        assert model['stop_reason'] == 'model_timeout'
        assert model['tokens'] is None and model['token_usage']['input'] == 9
        assert model['token_usage']['output'] is None
        retry, = trace['provider_retry_events']
        assert retry['model_call_id'] == model_call and retry['reason'] == 'provider_http_503'
        assert tool['reason'] == 'permission_not_authorized'
        assert 'arguments_digest' not in tool and 'argument_keys' not in tool
        assert '/private/file' not in response.text and '仅用于任务状态' not in response.text
        original = runtime.attempt(task_id, 1)['id']
        second = runtime.create_attempt(task_id, reason='manual_retry')
        second_session = runtime.create_session(task_id, attempt=second['number'])
        second_call = runtime.start_model_call(task_id, second_session, 1)
        runtime.event(task_id, second_session, 'model_provider_retry', {
            'reason': 'provider_http_429', 'model_call_id': second_call,
        })
        filtered = client.get(route, headers=AUTH, params={'attempt_id': original}).raise_for_status().json()
        assert filtered == trace | {'attempt_id': original}
        other_attempt = runtime.attempt(other_task, 1)['id']
        assert client.get(route, headers=AUTH, params={'attempt_id': other_attempt}).status_code == 404
        assert client.get(route, headers=AUTH, params={'attempt_id': 0}).status_code == 422


def test_runtime_session_history_exposes_only_interactive_conversation_without_resuming(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('交互任务', '用户输入', mode='interactive',
                                              system_messages=lambda _: ('内部指令',),
                                              start_paused=True)
    _, background = runtime.create_submission('后台任务', '后台输入', mode='background', system_messages=lambda _: ())
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/runtime/sessions').status_code == 401
        assert client.get('/runtime/sessions', headers=AUTH).json() == [
            {'session_id': session, 'task_id': task, 'status': 'paused', 'title': '交互任务', 'chat_detached': False},
        ]
        runtime.mark_chat_detached(task)
        assert client.get('/runtime/sessions', headers=AUTH).json() == [
            {'session_id': session, 'task_id': task, 'status': 'paused', 'title': '交互任务', 'chat_detached': True},
        ]
        assert client.get(f'/runtime/sessions/{background}', headers=AUTH).status_code == 404
        status = client.get(f'/runtime/tasks/{task}', headers=AUTH).raise_for_status().json()
        assert status['session_id'] == session
        assert client.get(f'/runtime/sessions/{session}', headers=AUTH).json() == {
            'task_id': task, 'session_id': session, 'current_session_id': session,
            'messages': [{'role': 'user', 'content': '用户输入'}],
        }
        assert runtime.task(task)['status'] == 'paused'


def test_session_picker_filters_project_before_recent_limit(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('项目甲会话', '问题', project_key='项目甲/子目录',
                                              system_messages=lambda _: (), start_paused=True)
    for index in range(20):
        runtime.create_submission(f'项目乙会话 {index}', '问题', project_key='项目乙',
                                  system_messages=lambda _: (), start_paused=True)
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        sessions = client.get('/runtime/sessions').raise_for_status().json()
        assert len(sessions) == 20 and all(row['session_id'] != session for row in sessions)
        scoped = client.get('/runtime/sessions', params={'project_key': '项目甲/子目录'})
        assert scoped.raise_for_status().json() == [
            {'session_id': session, 'task_id': task, 'status': 'paused', 'title': '项目甲会话', 'chat_detached': False},
        ]
        assert client.get('/runtime/sessions', params={'project_key': '项目甲'}).json() == []
        combined = client.get('/runtime/sessions', params=[('project_key', '项目甲'), ('project_key', '项目乙')])
        assert combined.raise_for_status().json() == sessions
        title_matches = client.get('/runtime/sessions', params={'title_contains': '甲会话'})
        assert title_matches.raise_for_status().json() == scoped.json()
        assert client.get('/runtime/sessions', params={'title_contains': '甲会话', 'project_key': '项目乙'}).json() == []
        assert client.get('/runtime/sessions', params={'title_contains': '%'}).json() == []
        assert client.get(f'/runtime/sessions/{session}').raise_for_status().json()['task_id'] == task


def test_session_picker_includes_recorded_worktree_subdirectories_without_other_projects(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    root_digest, other_digest = 'a' * 64, 'b' * 64
    for project, location in (
        ('legacy', None),
        ('nested', {'root_digest': root_digest, 'relative_directory': 'backend/jobs'}),
        ('unrelated', {'root_digest': other_digest, 'relative_directory': 'backend/jobs'}),
    ):
        runtime.create_submission(project, '问题', project_key=project, worktree_location=location,
                                  system_messages=lambda _: (), start_paused=True)
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        rows = client.get('/runtime/sessions', params={'project_key': 'legacy', 'worktree_digest': root_digest})
        assert [row['title'] for row in rows.raise_for_status().json()] == ['nested', 'legacy']
        rows = client.get('/runtime/sessions', params={'worktree_digest': root_digest})
        assert [row['title'] for row in rows.raise_for_status().json()] == ['nested']
        assert client.get('/runtime/sessions', params={'worktree_digest': 'malformed'}).status_code == 422


def test_session_picker_filters_git_branch_before_recency_limit(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    branch = 'c' * 64
    root = 'a' * 64
    for index in range(24):
        location = {'root_digest': root, 'relative_directory': '.'}
        if index != 1:
            location['branch_digest'] = branch if index in (0, 2) else 'd' * 64
        runtime.create_submission(f'核对会话 {index}', '问题', project_key='other' if index == 2 else 'project',
                                  worktree_location=location, system_messages=lambda _: (), start_paused=True)
    service = RuntimeService(runtime, lambda: pytest.fail('筛选会话不应调用模型'))
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        filters = {'project_key': 'project', 'title_contains': '核对会话'}
        rows = client.get('/runtime/sessions', params=filters | {'branch_digest': branch})
        assert [row['title'] for row in rows.raise_for_status().json()] == ['核对会话 0']
        assert len(client.get('/runtime/sessions', params=filters).raise_for_status().json()) == 20
        assert client.get('/runtime/sessions', params={'branch_digest': 'malformed'}).status_code == 422


def test_new_interactive_session_can_save_name_on_submission(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        body = {'prompt': '第一条问题', 'start_paused': True, 'session_name': '清空后会话'}
        assert client.post('/runtime/tasks', json=body | {'session_name': '123'}).status_code == 422
        assert client.post('/runtime/tasks', json=body | {'mode': 'background'}).status_code == 409
        task = client.post('/runtime/tasks', json=body).raise_for_status().json()
        rows = client.get('/runtime/sessions', params={'name': '清空后会话'}).raise_for_status().json()
        assert [row['task_id'] for row in rows] == [task['task_id']]
        assert runtime.task(task['task_id'])['goal'] == '第一条问题'


def test_rename_session_uses_local_history_and_preserves_task_and_resume_id(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('原目标', '用户首条输入\n下一行', project_key='项目甲',
                                              system_messages=lambda _: (), start_paused=True)
    background = runtime.create_task('后台任务', mode='background')
    service = RuntimeService(runtime, lambda: pytest.fail('重命名不应调用模型'))
    route = f'/runtime/tasks/{task}/session-name'
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.put(route, json={}).status_code == 401
        assert client.put(route, json={'name': '\x1b\u200b'}, headers=AUTH).status_code == 422
        assert client.put(f'/runtime/tasks/{background}/session-name', json={}, headers=AUTH).status_code == 404
        automatic = client.put(route, json={}, headers=AUTH).raise_for_status().json()
        assert automatic == {'name': '用户首条输入'}
        renamed = client.put(route, json={'name': '新\u2028名' + '长' * 200}, headers=AUTH).raise_for_status().json()
        assert renamed == {'name': '新 名' + '长' * 197}
        old_query = {'project_key': '项目甲', 'name': automatic['name']}
        assert client.get('/runtime/sessions', params=old_query, headers=AUTH).raise_for_status().json() == []
        new_query = old_query | {'name': renamed['name']}
        assert client.get('/runtime/sessions', params=new_query, headers=AUTH).raise_for_status().json() == [
            {'session_id': session, 'task_id': task, 'status': 'paused', 'title': renamed['name'], 'chat_detached': False},
        ]
        assert client.get(f'/runtime/sessions/{session}', headers=AUTH).raise_for_status().json()['task_id'] == task
        assert runtime.task(task)['goal'] == '原目标'


def test_manual_compaction_is_local_and_persists_the_view_used_for_followup(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    database = tmp_path / 'runtime.sqlite3'
    runtime = RuntimeStore(Store(database))
    task, session = runtime.create_submission('目标', '首次请求', mode='interactive', system_messages=lambda _: ())
    old = '较早内容' * 6000
    runtime.append_message(session, Message('assistant', old))
    runtime.append_message(session, Message('tool', '工具结果' * 750))
    runtime.complete_reply(task, session, '最近回复', turn_detail={})
    sent = []

    class Adapter:
        async def send(self, messages, tools):
            sent.extend(messages)
            return ModelTurn(text='继续完成')

    route = f'/runtime/tasks/{task}'
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, Adapter))) as client:
        assert client.get(f'{route}/checkpoints').status_code == 401
        assert client.get(f'{route}/checkpoints', headers=AUTH).json() == []
        result = client.post(f'{route}/compact', headers=AUTH).raise_for_status().json()
        assert result['changed'] and result['chars_after'] < result['chars_before']
        checkpoints = client.get(f'{route}/checkpoints', headers=AUTH).raise_for_status().json()
        assert len(checkpoints) == 1 and checkpoints[0]['manual'] is True
        assert checkpoints[0]['chars'] == result['chars_after']
        assert checkpoints[0]['session_id'] == session
        assert 'projection' not in checkpoints[0] and 'content' not in checkpoints[0]
        assert len(checkpoints[0]['projection_digest']) == 64
        assert client.get('/runtime/tasks/99999/checkpoints', headers=AUTH).status_code == 404
        assert result['tool_results_compacted'] == 1
        assert not client.post(f'{route}/compact', headers=AUTH).raise_for_status().json()['changed']
        assert not sent

    reopened = RuntimeStore(Store(database))
    service = RuntimeService(reopened, Adapter)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        client.post(f'{route}/followup', headers=AUTH, json={'prompt': '继续'}).raise_for_status()
        assert client.portal.call(service.wait, task).status == 'completed'

    assert old in [message.content for message in reopened.messages(session)]
    assert old not in [message.content for message in sent]
    assert sent[-1].content == '继续'


@pytest.mark.parametrize('mode', ['local', 'summary', 'unknown_tool', 'later_input'])
def test_manual_compaction_recovers_from_context_preflight(tmp_path, mode):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('目标', '首次请求', mode='interactive',
        system_messages=lambda _: (), model_call_limit=4,
        model_selection={'context_window': 8192, 'max_output_tokens': 1024})
    old = '历史正文' * 2000
    runtime.append_message(session, Message('assistant', old))
    first = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(first, status='completed', stop_reason='length', partial_text='截断正文')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    runtime.continue_output(task, first, max_turns=4, require_authorized=False, tool_budget_caps=(None, None))
    blocked = runtime.start_model_call(task, session, 2)
    runtime.finish_model_call(blocked, status='blocked', stop_reason='context_limit')
    runtime.finish(task, session, 'context_limit', reason='context_limit')
    if mode == 'unknown_tool':
        runtime.record_tool_call(task, session, ToolCall('unconfirmed', 'write', {}), status='unknown')
    if mode == 'later_input':
        assert runtime.append_followup(task, '新请求', max_turns=4) == session
        runtime.finish(task, session, 'context_limit', reason='context_limit')
    recoverable = mode in {'local', 'summary'}
    requests = []

    class Adapter:
        async def send(self, messages, tools):
            if mode == 'summary' and not requests:
                assert await service.retry(task) is None
            requests.append(messages)
            return ModelTurn(text='继续核对完成', tokens=9)

    service = RuntimeService(runtime, Adapter, model_adapter_factory=lambda _: Adapter())
    route = f'/runtime/tasks/{task}'
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        status = client.get(route).raise_for_status().json()
        assert status['context_compaction_available'] is recoverable
        result = client.post(f'{route}/compact', json={} if mode == 'summary' else None)
        if not recoverable:
            assert result.status_code == 409
            assert client.post(f'{route}/followup', json={'prompt': '再次追问'}).status_code == 409
            assert runtime.context_checkpoints(session) == []
            assert not requests
            return
        assert result.raise_for_status().json()['changed']
        assert runtime.task(task)['status'] == 'context_limit'
        assert Message('assistant', '截断正文', 'output_limit_reply') in runtime.model_messages(session)[0]
        assert old in [message.content for message in runtime.messages(session)]
        client.post(f'{route}/followup', json={'prompt': '接下来核对材料'}).raise_for_status()
        assert client.portal.call(service.wait, task).status == 'completed'
    calls = runtime.model_calls(task)
    assert len(calls) == (4 if mode == 'summary' else 3)
    assert all(call['session_id'] == session for call in calls)
    assert sum(call['tokens'] or 0 for call in calls) == (18 if mode == 'summary' else 9)
    assert requests[-1][-1].content == '接下来核对材料'


@pytest.mark.parametrize('focus', [None, '回滚验证'])
@pytest.mark.parametrize(('stop_reason', 'summary', 'failure_reason'), [
    ('stop', '保留回滚验证步骤。', None),
    ('length', '保留回滚验证步骤。', 'length'),
    ('stop', ' ', 'empty_summary'),
    ('stop', '摘要' * 301, 'summary_byte_limit'),
    ('blocked', '', None),
])
def test_focused_compaction_consumes_a_turn_and_only_publishes_usable_summary(
    tmp_path, stop_reason, focus, summary, failure_reason,
):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('项目方案', '保留项目边界', mode='interactive',
                                              system_messages=lambda _: ('保持范围',), model_call_limit=2,
                                              model_selection={'context_window': 8192, 'max_output_tokens': 1024})
    runtime.complete_reply(task, session, '方案包含回滚验证和发布步骤。', turn_detail={})
    original = runtime.messages(session)
    requests = []
    scheduler_states = []
    lifecycle = []

    def before(payload):
        assert payload['trigger'] == 'manual' and payload['focus'] == focus
        assert payload['custom_instructions'] == focus
        assert not runtime.context_checkpoints(session)
        lifecycle.append('before')
        return {'decision': 'block'} if stop_reason == 'blocked' else '保留独立审查结论'

    async def after(payload):
        assert payload['trigger'] == 'manual'
        assert payload['compact_summary'] == '保留回滚验证步骤。'
        assert runtime.context_checkpoints(session)[0]['manual']
        assert not await service.interrupt(task, compaction=True)
        lifecycle.append('after')

    class Adapter:
        async def send(self, messages, tools):
            assert lifecycle == ['before']
            requests.append(messages)
            assert not tools
            assert service.has_runnable_work()
            return ModelTurn(text=summary, stop_reason=stop_reason, tokens=23)

    hooks = RuntimeHooks({'before_compact': before, 'after_compact': after})
    service = RuntimeService(runtime, Adapter, hooks=hooks,
                             notify_scheduler=lambda: scheduler_states.append(service.has_runnable_work()))
    assert not service.has_runnable_work()
    route = f'/runtime/tasks/{task}/compact'
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        assert client.post(route, json={'focus': '   '}).status_code == 422
        body = {'focus': focus} if focus else {}
        response = client.post(route, json=body)
        if stop_reason == 'blocked':
            assert response.status_code == 409 and '阻止' in response.json()['detail']
            assert lifecycle == ['before'] and not requests
            assert runtime.model_calls(task) == []
            assert runtime.context_checkpoints(session) == []
            assert runtime.model_messages(session)[0] == original
            assert runtime.task(task)['status'] == 'completed'
            return
        result = response.raise_for_status().json()
        diagnosis = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
        failure_events = [event for event in runtime.events(task) if event['type'] == 'manual_context_compaction_failed']
        if failure_reason:
            event, = failure_events
            assert diagnosis['evidence']['manual_compaction_failures'] == [{
                'event_id': event['id'], 'session_id': session, 'summary_status': 'unusable',
                'summary_reason': failure_reason, 'summary_model_call_id': runtime.model_calls(task)[0]['id'],
            }]
        else:
            assert not failure_events
            assert 'manual_compaction_failures' not in diagnosis['evidence']
        assert diagnosis['category'] == 'completed'
        assert client.post(route, json=body).status_code == 409
    assert len(requests) == 1
    assert lifecycle == (['before', 'after'] if failure_reason is None else ['before'])
    assert not service.has_runnable_work()
    assert scheduler_states == [False]
    assert ('用户指定的摘要重点' in requests[0][0].content) is (focus is not None)
    if focus is not None:
        assert focus in requests[0][0].content
    assert '保留独立审查结论' in requests[0][0].content
    assert '回滚验证和发布步骤' in requests[0][1].content
    assert runtime.messages(session) == original
    assert runtime.task(task)['status'] == 'completed'
    assert runtime.model_calls(task)[0]['tokens'] == 23
    checkpoints = runtime.context_checkpoints(session)
    assert result['changed'] is (failure_reason is None)
    assert result.get('summary_reason') == failure_reason
    if failure_reason:
        assert runtime.model_messages(session)[0] == original
    if checkpoints:
        assert checkpoints[0]['manual']
        projection, _ = runtime.model_messages(session)
        assert [message.content for message in projection if message.role in {'system', 'user'}] == ['保持范围', '保留项目边界']
        assert any('保留回滚验证步骤' in message.content for message in projection)
    assert len(checkpoints) == int(failure_reason is None)


@pytest.mark.parametrize("block_local", [False, True])
def test_manual_compaction_rebuilds_saved_tool_preview_from_original_history(tmp_path, block_local):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('目标', '首次请求', mode='interactive', system_messages=lambda _: ())
    evidence = '旧预览遗漏的关键字段'
    raw = Message('tool', json.dumps({'status': 'ok', 'summary': '材料\n' * 300 + evidence + '\n补充' * 1000},
                                      ensure_ascii=False))
    runtime.append_message(session, raw)
    runtime.complete_reply(task, session, '最近回复', turn_detail={})
    original, through = runtime.model_messages(session)
    previous = [original[0], Message('tool', '{"truncated":true,"summary":"材料"}'), original[-1]]
    runtime.save_context_view(task, session, through, previous, {}, manual=False)
    route = f'/runtime/tasks/{task}'
    observed = []

    def before(payload):
        assert payload['trigger'] == 'manual' and payload['local']
        assert payload['custom_instructions'] is None
        observed.append('before')
        return {'decision': 'block'} if block_local else None

    def after(payload):
        assert payload['compact_summary'] is None
        assert len(runtime.context_checkpoints(session)) == 2
        observed.append('after')

    hooks = RuntimeHooks({'before_compact': before, 'after_compact': after})
    service = RuntimeService(runtime, lambda: None, hooks=hooks)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        response = client.post(f'{route}/compact')
        if block_local:
            assert response.status_code == 409 and '阻止' in response.json()['detail']
            assert observed == ['before']
            assert runtime.model_messages(session)[0] == previous
            assert len(runtime.context_checkpoints(session)) == 1
            assert runtime.call_trace(task)['model_calls'] == []
            return
        assert response.raise_for_status().json()['changed']
        assert not client.post(f'{route}/compact').raise_for_status().json()['changed']
        checkpoints = client.get(f'{route}/checkpoints').raise_for_status().json()
        assert len(checkpoints) == 2
        assert sorted(item['manual'] for item in checkpoints) == [False, True]

    assert observed == ['before', 'after']
    assert evidence in runtime.model_messages(session)[0][1].content
    assert runtime.messages(session) == original
    assert runtime.call_trace(task)['model_calls'] == []


def test_accept_runtime_artifact_requires_explicit_auth_and_correct_task(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('目标', '输入', mode='interactive', system_messages=lambda _: ())
    artifact = runtime.complete_reply(task, session, '结果', turn_detail={})
    route = f"/runtime/tasks/{task}/artifacts/{artifact['id']}/accept"
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        task_route = f'/runtime/tasks/{task}'
        assert client.get(task_route, headers=AUTH).raise_for_status().json()['accepted_artifact_ids'] == []
        assert client.post(route).status_code == 401
        assert not any(event['type'] == 'artifact_accepted' for event in runtime.events(task))
        assert client.post(route.replace(f'tasks/{task}/', f'tasks/{task + 1}/'), headers=AUTH).status_code == 404
        for _ in range(2):
            assert client.post(route, headers=AUTH).raise_for_status().json() == {
                'task_id': task, 'artifact_id': artifact['id'], 'artifact_version': artifact['version'],
                'attempt_id': artifact['attempt_id'], 'accepted': True,
            }
        assert client.get(task_route, headers=AUTH).raise_for_status().json()['accepted_artifact_ids'] == [artifact['id']]
        assert runtime.append_followup(task, '修改正文', max_turns=4) == session
        new_artifact = runtime.complete_reply(task, session, '新版结果', turn_detail={})
        status = client.get(task_route, headers=AUTH).raise_for_status().json()
        assert {item['id'] for item in status['artifacts']} == {artifact['id'], new_artifact['id']}
        assert status['accepted_artifact_ids'] == [artifact['id']]
    assert sum(event['type'] == 'artifact_accepted' for event in runtime.events(task)) == 1


def test_accept_runtime_background_artifact_when_execution_is_complete(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('后台目标', '后台输入', mode='background', system_messages=lambda _: ())
    artifact = runtime.complete_reply(task, session, '后台结果', turn_detail={})
    service = RuntimeService(runtime, lambda: None)
    route = f"/runtime/tasks/{task}/artifacts/{artifact['id']}/accept"
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post(route, headers=AUTH)
        assert response.raise_for_status().json()['accepted'] is True
        assert client.get(f'/runtime/tasks/{task}', headers=AUTH).raise_for_status().json()['accepted_artifact_ids'] == [artifact['id']]


def test_runtime_observation_requires_independent_review_and_project_accepts(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    db = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(db)
    calls = []

    async def review(prompt):
        calls.append(prompt)
        return '{"verdict":"pass","findings":[]}'

    def make_task(project, text):
        task, session = runtime.create_submission(
            text, text, skill_scope='research', observation_scope=str(inbox), project_key=project,
            system_messages=lambda _: (),
        )
        return task, runtime.complete_reply(task, session, '终稿内容', turn_detail={})['id']

    def route(pair, action):
        task, artifact = pair
        return f'/runtime/tasks/{task}/artifacts/{artifact}/{action}'

    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', review, runtime_service=service), headers=AUTH) as client:
        client.put('/inbox/policy', json={'enabled': True, 'declared_public_or_synthetic': True,
                                          'daily_model_limit': 30}).raise_for_status()
        client.put('/skills/observation-policy', params={'project_key': '关闭'},
                   json={'observe_enabled': False}).raise_for_status()
        absent = make_task('关闭', '关闭项目')
        client.post(route(absent, 'accept')).raise_for_status()
        assert client.post(route(absent, 'review'), json={'allow_model_review': True}).status_code == 409
        assert client.get('/skills/observations', params={'project_key': '关闭'}).json()['observations'] == []
        tasks = [make_task('甲', f'输入 {i}') for i in range(3)]
        for task in tasks[:2]:
            client.post(route(task, 'accept')).raise_for_status()
        assert not calls
        assert client.get(route(tasks[0], 'review')).status_code == 404
        assert client.get('/skills/observations', params={'project_key': '甲'}).json()['batches'] == []
        for task in tasks:
            response = client.post(route(task, 'review'), json={'allow_model_review': True})
            assert client.get(route(task, 'review')).raise_for_status().json() == response.raise_for_status().json()
            assert response.raise_for_status().json() == {
                'task_id': task[0], 'artifact_id': task[1], 'reviewed_kind': 'runtime_response',
                'verdict': 'pass', 'findings': [],
            }
        result = client.get('/skills/observations', params={'project_key': '甲'}).raise_for_status().json()
        assert len(result['observations']) == 3
        assert len(result['batches']) == 1
        assert len(calls) == 3 and all('终稿内容' in prompt for prompt in calls)
        assert '终稿内容' not in str(result) and '输入 0' not in str(result)
        assert client.get('/skills/observations', params={'project_key': '乙'}).json()['observations'] == []
        assert client.get('/skills/observations').json()['batches'] == []
        assert client.get('/attention').json()[0]['type'] == 'skill_observation_batch'
        assert response.json()['findings'] == []


@pytest.mark.parametrize(('failure', 'status', 'detail'), [
    ('output_limit', 502, '独立审查达到模型输出上限（已报告 8 个输出 Token）'),
    ('output_limit_known_reasoning', 502, '独立审查达到模型输出上限（已报告 8 个输出 Token），其中已报告推理 0 Token'),
    ('output_limit_unknown', 502, '独立审查达到模型输出上限'),
    ('invalid_format', 502, '独立审查返回格式不符合要求'),
    ('timeout', 504, '独立审查超过本地模型调用时限'),
    ('provider_timeout', 504, '独立审查等待模型服务超时'),
    ('provider_connection', 502, '独立审查的模型服务连接失败或响应流中断'),
])
def test_runtime_review_reports_failure_without_recording_a_verdict(tmp_path, failure, status, detail):
    from personal_ai.adapters.pi.runner import WorkerError

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission(
        '核对', '合成材料', skill_scope='research', observation_scope=str(inbox), project_key='甲',
        system_messages=lambda _: (),
    )
    artifact = runtime.complete_reply(task, session, '合成摘要', turn_detail={})['id']
    reason = 'output_limit' if failure.startswith('output_limit') else failure
    retry = False

    async def runner(prompt):
        if retry:
            return '{"verdict":"pass","findings":[]}'
        if failure == 'invalid_format':
            return '格式错误正文'
        usage = {'input': 4, 'output': 8} if failure in ('output_limit', 'output_limit_known_reasoning') else None
        if failure == 'output_limit_known_reasoning':
            usage['reasoning'] = 0
        raise WorkerError('不应公开的响应正文', reason=reason, tokens=12, token_usage=usage)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner,
                              runtime_service=RuntimeService(runtime, lambda: None)), headers=AUTH) as client:
        client.put('/inbox/policy', json={'enabled': True, 'declared_public_or_synthetic': True,
                                          'daily_model_limit': 2}).raise_for_status()
        route = f'/runtime/tasks/{task}/artifacts/{artifact}/review'
        result = client.post(route, json={'allow_model_review': True})
        assert result.status_code == status and result.json() == {'detail': detail}
        assert runtime.observation_review_packet(task, artifact, inbox)['status'] == 'unreviewed'
        with store.session() as db:
            call, = store.usage(db, 'runtime_observation_review', artifact, reveal=True)['calls']
        if failure != 'invalid_format':
            assert (call['stop_reason'], call['tokens']) == (reason, 12)
        if failure == 'output_limit':
            assert json.loads(call['token_usage'])['output'] == 8
        retry = True
        response = client.post(route, json={'allow_model_review': True}).raise_for_status()
        assert response.json()['verdict'] == 'pass'
        assert client.post(route, json={'allow_model_review': True}).status_code == 409
        with store.session() as db:
            assert store.usage(db, 'runtime_observation_review', artifact, reveal=True)['attempted_dispatches'] == 2


def test_runtime_workflow_proposal_waits_for_confirmation(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    database = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(database)
    task, session = runtime.create_submission('整理技术资料', '核对输入材料',
                                              project_key='未分类项目', system_messages=lambda _: ())
    runtime.complete_reply(task, session, '交付产物', turn_detail={})
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if '只返回含 workflow 的 JSON' in prompt:
            return '{"workflow":"research"}'
        return '{"verdict":"pass","findings":[]}'

    service = RuntimeService(runtime, lambda: None)
    route = f'/runtime/tasks/{task}/classification'
    app = create_app(tmp_path, inbox, 'test-token', runner, interval=0.02, runtime_service=service)
    with TestClient(app, headers=AUTH) as client:
        client.put('/inbox/policy', json={'enabled': True, 'declared_public_or_synthetic': True,
                                          'daily_model_limit': 20}).raise_for_status()
        project = {'project_key': '未分类项目'}
        assert client.post(route, json={}).status_code == 422
        assert client.get('/attention').json() == []
        assert prompts == []
        client.put('/skills/observation-policy', params=project, json={'extract_enabled': True}).raise_for_status()
        deadline = monotonic() + 3
        while not prompts and monotonic() < deadline:
            sleep(0.02)
        assert database.automatic_usage()['used'] == 1
        assert client.get('/attention').json() == []
        assert client.put(route, json={'workflow': 'research'}).status_code == 409
        second, session = runtime.create_submission('整理技术资料', '第二份材料',
                                                    project_key='未分类项目', system_messages=lambda _: ())
        artifact = runtime.complete_reply(second, session, '第二份产物', turn_detail={})['id']
        deadline = monotonic() + 3
        while monotonic() < deadline:
            pending = [item for item in client.get('/attention').raise_for_status().json()
                       if item['type'] == 'runtime_classification']
            if pending:
                break
            sleep(0.02)
        proposed, = pending
        assert proposed['task_id'] == second and proposed['candidate'] == 'research'
        assert database.automatic_usage()['used'] == 2
        assert runtime.proposed_workflow(runtime.task(task)['project_digest']) is None
        assert client.get('/skills/observations', params=project).json()['observations'] == []
        assert client.put(f'/runtime/tasks/{second}/classification',
                          json={'workflow': 'research'}).raise_for_status().json()['status'] == 'confirmed'
        observed, = client.get('/skills/observations', params=project).json()['observations']
        assert observed['runtime_artifact_id'] == artifact
        assert observed['status'] == 'unreviewed'
        assert len(prompts) == 2 and '核对输入材料' in prompts[0] and '交付产物' not in prompts[0]
        assert runtime.proposed_workflow(runtime.task(task)['project_digest']) == 'research'
        assert client.get('/attention').json() == []


def test_runtime_failed_classification_is_not_automatically_dispatched_again(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    database = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(database)
    task, session = runtime.create_submission('整理技术资料', '输入', project_key='项目甲', system_messages=lambda _: ())
    runtime.complete_reply(task, session, '产物', turn_detail={})

    async def runner(prompt):
        return '无法解析为任务分类'

    def app():
        return create_app(tmp_path, inbox, 'test-token', runner, interval=0.02,
                          runtime_service=RuntimeService(RuntimeStore(database), lambda: None))

    with TestClient(app(), headers=AUTH) as client:
        client.put('/inbox/policy', json={'enabled': True, 'declared_public_or_synthetic': True,
                                          'daily_model_limit': 10}).raise_for_status()
        client.put('/skills/observation-policy', params={'project_key': '项目甲'},
                   json={'extract_enabled': True}).raise_for_status()
        deadline = monotonic() + 3
        while database.automatic_usage()['used'] == 0 and monotonic() < deadline:
            sleep(0.02)
        assert database.automatic_usage()['used'] == 1
        info = client.get('/skills/learning-status', params={'project_key': '项目甲'}).raise_for_status().json()
        assert info['classification_stop'] == 'invalid_model_output'
        assert 'classification_stop' not in client.get('/skills/learning-status', params={'project_key': '项目乙'}).json()
        assert [e['detail'] for e in runtime.events(task) if e['type']=='runtime_classification_stopped'] == [
            {'error_code': 'invalid_model_output', 'automatic': True}]
    assert RuntimeStore(database).claim_classification([inbox]) is None
    with TestClient(app(), headers=AUTH) as client:
        assert client.get('/attention').json() == []
        assert client.post(f'/runtime/tasks/{task}/classification',
                           json={'allow_model_review': True}).status_code == 502
        assert database.automatic_usage()['used'] == 1


def test_desktop_reuses_pending_background_records_and_deduplicates_across_restart(tmp_path, monkeypatch):
    from personal_ai.adapters.desktop import DesktopNotifications

    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    first = runtime.create_task('私有任务', mode='background')
    session = runtime.create_session(first)
    records = [runtime.record_tool_call(first, session, ToolCall(f'call-{i}', 'write'),
                                        status='dispatched', side_effect='filesystem') for i in range(2)]
    assert runtime.reconcile_interrupted_tools(first, session)
    second = runtime.create_task('另一个私有任务', mode='background')
    session = runtime.create_session(second)
    reason = 'overwrite_requires_explicit_authorization'
    runtime.record_tool_call(second, session, ToolCall('write', 'write'), status='denied', reason=reason,
                             edit_preview={'path': 'private.md', 'diff': '私有预览'})
    runtime.finish(second, session, 'blocked', reason=reason)
    third = runtime.create_task('聊天任务')
    session = runtime.create_session(third)
    record = runtime.record_tool_call(third, session, ToolCall('read', 'read'), status='denied',
                                      reason='permission_not_authorized')
    runtime.mark_chat_detached(third)
    runtime.finish(third, session, 'blocked', reason='permission_not_authorized')
    sent = []

    async def send(task_id, title, command):
        sent.append((task_id, title, command))

    def open_service():
        service = RuntimeService(runtime, lambda: pytest.fail('提醒不能调用模型'))
        desktop = DesktopNotifications(tmp_path, 8765)
        monkeypatch.setattr(desktop, '_send', send)
        return TestClient(create_app(tmp_path, inbox, 'test-token', interval=0.01,
                                     runtime_service=service, desktop_notifications=desktop))

    def wait_for(count):
        deadline = monotonic() + 2
        while len(sent) < count and monotonic() < deadline:
            sleep(0.01)
        assert len(sent) == count

    with open_service() as client:
        wait_for(3)
        for index in range(20):
            runtime.create_task(f'较新的后台任务 {index}', mode='background')
        tasks = client.get('/runtime/tasks', headers=AUTH).raise_for_status().json()
        assert len(tasks) == 20
        assert {row['id']: row['pending_action'] for row in tasks[:3]} == {
            first: 'confirm_tool', second: 'approve_write', third: 'authorize_tool',
        }
        assert all(row['pending_action'] is None for row in tasks[3:])
        for _ in range(3):
            assert len(client.get('/attention', headers=AUTH).raise_for_status().json()) == 3
        assert sent == [(first, '任务等待确认', 'runtime-chat'),
                        (second, '任务等待覆盖审批', 'runtime-chat'),
                        (third, '任务等待工具授权', 'runtime-chat')]
        pending, = runtime.pending_initial_authorizations()
        assert pending == {'task_id': third, 'tool_record_id': record, 'tool': 'read'}
    with open_service() as client:
        response = client.post(f'/runtime/tasks/{first}/resolve', headers=AUTH,
                               json={'resolution': 'succeeded', 'tool_record_id': records[-1]})
        assert response.raise_for_status().json()['status'] == 'awaiting_user'
        wait_for(4)
        assert sent[-1] == (first, '任务等待确认', 'runtime-chat')


def test_idle_discovery_is_opt_in_and_keeps_private_details_out_of_notification(tmp_path, monkeypatch):
    from personal_ai.adapters.desktop import DesktopNotifications

    state = tmp_path / 'state'
    inbox = tmp_path / 'inbox'
    watched = tmp_path / 'watched'
    for directory in (state, inbox, watched):
        directory.mkdir()
    private = state / 'private.md'
    private.write_text('私有正文')
    (watched / '00-link').symlink_to(private)
    (watched / '.secret').write_text('隐藏内容')
    material = watched / 'notes.md'
    material.write_text('原始正文')
    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
    desktop = DesktopNotifications(state, 8765)
    sent = []

    async def send(*args):
        sent.append(args)

    monkeypatch.setattr(desktop, '_send', send)
    with TestClient(create_app(state, inbox, 'test-token', interval=0.01, desktop_notifications=desktop)) as client:
        assert client.get('/attention', headers=AUTH).json() == []
        assert client.put('/discovery/sources', headers=AUTH,
                          json={'project': 'weekly', 'path': str(private)}).status_code == 409
        assert client.put('/discovery/sources', headers=AUTH,
                          json={'project': 'weekly', 'path': str(watched)}).status_code == 200

        def wait_for_suggestion():
            deadline = monotonic() + 2
            while monotonic() < deadline:
                items = client.get('/attention', headers=AUTH).raise_for_status().json()
                if items:
                    item, = items
                    assert item['type'] == 'discovery_suggestion'
                    assert 'notes.md' not in str(item)
                    return item['id']
                sleep(0.01)
            pytest.fail('未生成建议')

        number = wait_for_suggestion()
        detail_path = f'/discovery/suggestions/{number}'
        detail = client.get(detail_path, headers=AUTH).raise_for_status().json()
        assert detail['path'] == str(material)
        assert '原始正文' not in str(detail)
        assert detail['reason'] and detail['expected_output']
        response = client.post(detail_path, headers=AUTH, json={'decision': 'ignore'})
        assert response.raise_for_status().json()['status'] == 'ignored'
        assert client.post(detail_path, headers=AUTH, json={'decision': 'accept'}).status_code == 409
        assert client.get('/attention', headers=AUTH).json() == []
        material.write_text('修改后的材料')
        new_number = wait_for_suggestion()
        assert new_number != number
        response = client.post(f'/discovery/suggestions/{new_number}', headers=AUTH, json={'decision': 'accept'})
        assert response.status_code == 409
        assert client.get(f'/discovery/suggestions/{new_number}', headers=AUTH).json()['status'] == 'pending'
        assert sent == [(number, '发现一项待处理建议', 'discovery-show'),
                        (new_number, '发现一项待处理建议', 'discovery-show')]
        assert client.put('/discovery/sources', headers=AUTH,
                          json={'project': 'weekly', 'path': None}).status_code == 200
        assert client.get('/discovery/sources', headers=AUTH).json() == []


def test_detached_interactive_task_remains_visible_after_completion(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id = runtime.create_task('后台跟进的交互任务')
    session_id = runtime.create_session(task_id)
    service = RuntimeService(runtime, lambda: pytest.fail('登记跟进不能启动模型'))

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/runtime/tasks', headers=AUTH).json() == []
        for _ in range(2):
            assert client.post(f'/runtime/tasks/{task_id}/detach', headers=AUTH).raise_for_status().json() == {
                'task_id': task_id,
            }
        assert runtime.task(task_id)['status'] == 'running'
        assert sum(item['type'] == 'chat_detached' for item in runtime.events(task_id)) == 1
        runtime.complete_reply(task_id, session_id, '已交付', turn_detail={})
        item, = client.get('/runtime/tasks', headers=AUTH).raise_for_status().json()
        assert item['id'] == task_id and item['status'] == 'completed'
        assert client.get(f'/runtime/tasks/{task_id}', headers=AUTH).json()['result'] == '已交付'


@pytest.mark.parametrize('compacted', [False, True])
def test_fork_from_completed_reply_cuts_history_and_starts_with_fresh_grant(tmp_path, compacted):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    sent = []

    class Adapter:
        async def send(self, messages, tools):
            sent.append(([message.content for message in messages], tools))
            return ModelTurn(text='分支回答')

    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker, max_turns=2)
    original = runtime.create_task('原任务', project_key='项目甲', model_call_limit=1)
    session = runtime.create_session(original)
    runtime.set_permission(original, PermissionBroker('authorized', frozenset({'document.read'}),
                                                      datetime.fromisoformat('2099-01-01T00:00:00+00:00')))
    first_message = runtime.append_message(session, Message('user', '第一问'))
    if compacted:
        runtime.save_context_view(original, session, first_message, [Message('user', '第一问摘要')], {'removed': 1})
    chosen = runtime.complete_reply(original, session, '第一答', turn_detail={})
    runtime.append_message(session, Message('user', '后续问题'))
    runtime.complete_reply(original, session, '后续回答', turn_detail={})

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        route = f'/runtime/tasks/{original}/fork'
        assert client.post(route, json={'artifact_id': 987}).status_code == 409
        for invalid_name in ('  \u200b ', '--all', '123', '长' * 201):
            assert client.post(route, json={'name': invalid_name}).status_code == 422
        body = {'artifact_id': chosen['id'], 'name': ' 核对\x1b分支 '}
        branch = client.post(route, json=body).raise_for_status().json()
        assert branch['source_session_id'] == session
        for index in range(20):
            runtime.create_submission(f'新会话 {index}', '问题', project_key='项目甲',
                                      system_messages=lambda _: (), start_paused=True)
        query = {'project_key': '项目甲', 'name': '核对 分支'}
        assert client.get('/runtime/sessions', params=query).raise_for_status().json() == [
            {'task_id': branch['task_id'], 'session_id': branch['session_id'],
             'status': 'completed', 'title': '核对 分支', 'chat_detached': False},
        ]
        assert client.get('/runtime/sessions', params=query | {'project_key': '项目乙'}).json() == []
        branch_path = f"/runtime/tasks/{branch['task_id']}"
        status = client.get(branch_path).raise_for_status().json()
        assert status['permission']['state'] == 'declared' and status['permission']['capabilities'] == []
        assert status['usage']['model_turns_remaining'] == 2
        assert status['project_digest'] == runtime.task(original)['project_digest']
        assert status['result'] == '第一答'
        assert sent == []
        assert client.get(f'/runtime/tasks/{original}').json()['result'] == '后续回答'
        assert client.get(f"/runtime/sessions/{branch['session_id']}").json()['messages'] == [
            {'role': 'user', 'content': '第一问'}, {'role': 'assistant', 'content': '第一答'},
        ]
        assert client.post(f'{branch_path}/followup', json={'prompt': '分支追问'}).status_code == 202
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if client.get(branch_path).json()['status'] == 'completed':
                break
            sleep(0.01)
        assert client.get(branch_path).json()['result'] == '分支回答'
        assert sent[0][0] == ['第一问摘要' if compacted else '第一问', '第一答', '分支追问']
        assert client.get(f'/runtime/tasks/{original}').json()['result'] == '后续回答'


def test_background_fork_waits_for_input_and_preserves_stricter_source_limits(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    original = runtime.create_task('原目标', model_call_limit=0, tool_call_limit=1, tool_proposal_limit=2)
    session = runtime.create_session(original)
    runtime.set_permission(original, PermissionBroker('authorized', frozenset({'document.read'}),
                                                      datetime.fromisoformat('2099-01-01T00:00:00+00:00')))
    runtime.complete_reply(original, session, '原回复', turn_detail={})
    service = RuntimeService(runtime, lambda: pytest.fail('后台分支未取得可执行的首轮'),
                             max_turns=3, max_tool_calls=4, max_tool_proposals=5)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        path = f'/runtime/tasks/{original}/fork'
        assert client.post(path, json={'prompt': '首轮'}).status_code == 422
        assert client.post(path, json={'background': True, 'prompt': '首轮'}).status_code == 409
        assert client.get('/runtime/tasks').raise_for_status().json() == []
        branch = client.post(path, json={'background': True}).raise_for_status().json()['task_id']
        row, = client.get('/runtime/tasks').raise_for_status().json()
        assert row['id'] == branch and row['pending_action'] == 'first_prompt'
        task = runtime.task(branch)
        assert task['model_call_limit'] == 0
        assert task['tool_call_limit'] == 1 and task['tool_proposal_limit'] == 2
        assert runtime.permission(branch)['state'] == 'declared'
        assert client.post(f'/runtime/tasks/{branch}/followup', json={'prompt': '首轮'}).status_code == 409
        assert runtime.interactive_transcript(original) == runtime.interactive_transcript(branch)


def test_reference_confirmation_rejects_changed_model_configuration_before_followup(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = runtime.create_submission('任务', '一轮', system_messages=lambda _: (),
                                              model_selection={'configuration': 'a' * 64})
    runtime.complete_reply(task, session, '回复', turn_detail={})
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post(f'/runtime/tasks/{task}/followup', headers=AUTH, json={
            'prompt': '读引用', 'references': [str(inbox)], 'reference_configuration': 'b' * 64,
        })
        assert response.status_code == 409
        assert '模型配置已变化' in response.json()['detail']
        assert runtime.permission(task)['state'] == 'declared'
        assert [message.content for message in runtime.messages(session)] == ['一轮', '回复']


def test_shutdown_runtime_failure_still_stops_ticket_and_closes_notifications(tmp_path, monkeypatch):
    async def run():
        inbox = tmp_path / 'inbox'
        inbox.mkdir()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        notification_closed = asyncio.Event()
        workers = []

        async def budget(self):
            return None

        async def run_worker(self, prompt, on_dispatch=None, **kwargs):
            workers.append(asyncio.current_task())
            on_dispatch()
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def fail_shutdown(self):
            raise OSError('runtime cleanup failed')

        class Notifications:
            available = False

            async def close(self):
                notification_closed.set()

        monkeypatch.setattr(PiRunner, 'budget', budget)
        monkeypatch.setattr(PiRunner, 'run', run_worker)
        monkeypatch.setattr(RuntimeService, 'shutdown', fail_shutdown)
        runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
        app = create_app(tmp_path, inbox, 'test-token', runner, interval=0.01,
                         desktop_notifications=Notifications())
        try:
            async with asyncio.timeout(2):
                with pytest.raises(OSError, match='runtime cleanup failed'):
                    async with app.router.lifespan_context(app), httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
                    ) as client:
                        response = await client.put('/inbox/policy', json={
                            'enabled': True, 'declared_public_or_synthetic': True, 'daily_model_limit': 4,
                        })
                        response.raise_for_status()
                        (inbox / 'packet.md').write_text('生成一份技术摘要')
                        await started.wait()
                assert cancelled.is_set(), 'Runtime 清理异常不能跳过工单取消'
                assert all(worker.done() for worker in workers)
                assert notification_closed.is_set()
                store = Store(tmp_path / 'tickets.sqlite3')
                assert store.get(1)['status'] == 'interrupted'
                assert store.get(1)['usage']['attempted_dispatches'] == 1
                assert store.get(1)['usage']['calls'][0]['stop_reason'] == 'cancelled'
        finally:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize(('change', 'expected_status'), [
    ('unchanged', 200), ('same_policy', 200), ('other_project', 200),
    ('disable', 409), ('disable_reenable', 409), ('source_regrant', 409),
])
def test_runtime_observation_review_rejects_withdrawn_project_authorization(tmp_path, change, expected_status):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    project = '项目甲'
    digest = sha256(project.encode()).hexdigest()
    calls = []

    async def review(prompt):
        calls.append(prompt)
        if len(calls) > 1:
            return '{"verdict":"pass","findings":[]}'
        if change == 'same_policy':
            store.set_skill_observation_policy(inbox, project_digest=digest, observe_enabled=True)
        elif change == 'other_project':
            store.set_skill_observation_policy(inbox, project_digest=sha256('项目乙'.encode()).hexdigest(),
                                               observe_enabled=False)
        elif change in ('disable', 'disable_reenable'):
            store.set_skill_observation_policy(inbox, project_digest=digest, observe_enabled=False)
            if change == 'disable_reenable':
                store.set_skill_observation_policy(inbox, project_digest=digest, observe_enabled=True)
        elif change == 'source_regrant':
            store.set_auto(inbox, False)
            store.set_auto(inbox, True)
        return '{"verdict":"pass","findings":[]}'

    service = RuntimeService(runtime, lambda: pytest.fail('审查不应重跑原任务'))
    with TestClient(create_app(tmp_path, inbox, 'test-token', review, runtime_service=service), headers=AUTH) as client:
        client.put('/inbox/policy', json={'enabled': True, 'declared_public_or_synthetic': True,
                                         'daily_model_limit': 4}).raise_for_status()
        task, session = runtime.create_submission(
            '整理项目进展', '整理项目进展', skill_scope='research', observation_scope=str(inbox),
            project_key=project, system_messages=lambda _: (),
        )
        artifact = runtime.complete_reply(task, session, '可核验的项目产物', turn_detail={})['id']
        route = f'/runtime/tasks/{task}/artifacts/{artifact}'
        client.post(route + '/accept').raise_for_status()
        response = client.post(route + '/review', json={'allow_model_review': True})
        assert response.status_code == expected_status
        assert len(calls) == 1
        with store.session() as db:
            observation = db.execute('SELECT status,accepted,evidence FROM skill_observations WHERE runtime_task_id=?',
                                     (task,)).fetchone()
            call, = db.execute("SELECT stop_reason FROM model_calls WHERE kind='runtime_observation_review'").fetchall()
        assert observation['accepted'] == 1
        assert observation['status'] == ('completed' if expected_status == 200 else 'unreviewed')
        assert ('"review"' in observation['evidence']) == (expected_status == 200)
        assert call['stop_reason'] == 'completed'
        if expected_status == 409:
            store.set_skill_observation_policy(inbox, project_digest=digest, observe_enabled=True)
            fresh = client.post(route + '/review', json={'allow_model_review': True})
            assert fresh.raise_for_status().json()['verdict'] == 'pass'
            assert len(calls) == 2
            with store.session() as db:
                assert db.execute('SELECT status FROM skill_observations WHERE runtime_task_id=?',
                                  (task,)).fetchone()['status'] == 'completed'
                assert db.execute("SELECT COUNT(*) FROM model_calls WHERE kind='runtime_observation_review'").fetchone()[0] == 2


def test_background_classification_logs_unexpected_failure_and_continues(tmp_path, caplog):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    database = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(database)
    tasks = []
    for prompt in ('第一份输入', '第二份输入'):
        task, session = runtime.create_submission(prompt, prompt, project_key='项目甲', system_messages=lambda _: ())
        runtime.complete_reply(task, session, '产物', turn_detail={})
        tasks.append(task)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise OSError('私有原始材料不应出现在日志')
        return '{"workflow":"research"}'

    app = create_app(tmp_path, inbox, 'test-token', runner, interval=0.02,
                     runtime_service=RuntimeService(runtime, lambda: None))
    with caplog.at_level('ERROR'), TestClient(app, headers=AUTH) as client:
        client.put('/inbox/policy', json={'enabled': True, 'declared_public_or_synthetic': True,
                                          'daily_model_limit': 10}).raise_for_status()
        client.put('/skills/observation-policy', params={'project_key': '项目甲'},
                   json={'extract_enabled': True}).raise_for_status()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with database.session() as db:
                classified = db.execute('SELECT task_id FROM runtime_task_classifications').fetchall()
            if classified:
                break
            sleep(0.01)
        assert [row['task_id'] for row in classified] == [tasks[1]]
        assert len(calls) == 2
        assert database.automatic_usage()['used'] == 2
        assert runtime.claim_classification([inbox]) is None
        with database.session() as db:
            recorded = db.execute(
                "SELECT owner,stop_reason FROM model_calls WHERE kind='runtime_classification' ORDER BY id"
            ).fetchall()
        assert [(row['owner'], row['stop_reason']) for row in recorded] == [
            (tasks[0], 'failed'), (tasks[1], 'completed'),
        ]
        assert all(runtime.task(task)['status'] == 'completed' for task in tasks)
    messages = [record.getMessage() for record in caplog.records
                if record.name == 'personal_ai.interfaces.http.api']
    assert messages == ['Background extraction or classification stopped unexpectedly: OSError']
    assert '私有原始材料' not in caplog.text


def test_history_search_requires_project_and_local_auth_and_is_source_scoped(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    weekly = tmp_path / 'weekly'
    weekly.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, lambda: None)
    task, _ = runtime.create_submission(
        '研究架构', 'Python 项目架构', system_messages=lambda _: (),
        observation_scope=str(inbox), project_key='项目甲')
    runtime.create_submission('其他项目', 'Python', system_messages=lambda _: (),
                              observation_scope=str(inbox), project_key='项目乙')
    with TestClient(create_app(tmp_path, inbox, 'test-token', weekly_inbox=weekly,
                              runtime_service=service)) as client:
        route = '/runtime/sessions/search'
        assert client.get(route, params={'project_key': '项目甲'}).status_code == 401
        assert client.get(route, headers=AUTH).status_code == 422
        result = client.get(route, headers=AUTH, params={'project_key': '项目甲', 'q': 'Python'}).raise_for_status().json()
        assert len(result) == 1 and result[0]['task_id'] == task
        assert client.get(route, headers=AUTH, params={'project_key': '项目甲', 'source': 'weekly'}).json() == []
        assert client.get(route, headers=AUTH, params={'project_key': '项目甲', 'limit': 0}).status_code == 422


def test_runtime_history_index_api_is_scoped_and_metadata_only(tmp_path):
    from hashlib import sha256
    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.interfaces.http.api import create_app
    import httpx

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('项目索引', 'Python 架构', system_messages=lambda _: (),
                                              observation_scope=str(inbox), project_key='项目甲')
    runtime.append_message(session, Message('assistant', '使用 FastAPI'))
    # The API owns the service reference; use the service wrapper expected by create_app.
    from personal_ai.application.runtime_service import RuntimeService
    service = RuntimeService(runtime, lambda: None)
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                     headers={'Authorization': 'Bearer test-token'}) as client:
            response = await client.get('/runtime/sessions/index', params={
                'project_key': '项目甲', 'q': 'Python', 'limit': 5})
            assert response.status_code == 200
            result = response.json()
            assert [row['task_id'] for row in result] == [task]
            assert 'content' not in result[0] and result[0]['message_count'] == 2
            assert result[0]['project_digest'] == sha256('项目甲'.encode()).hexdigest()
            assert result[0]['session_ids'] == [session]
            assert (await client.get('/runtime/sessions/index', params={'project_key': '项目乙'})).json() == []
            assert (await client.get('/runtime/sessions/index')).status_code == 422
            assert (await client.get('/runtime/sessions/index', params={'project_key': '项目甲', 'limit': 0})).status_code == 422
            client.headers.pop('Authorization')
            assert (await client.get('/runtime/sessions/index', params={'project_key': '项目甲'})).status_code == 401

    import asyncio
    asyncio.run(run())


def test_runtime_history_index_status_api_is_read_only(tmp_path):
    from hashlib import sha256
    from personal_ai.application.runtime_service import RuntimeService
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.interfaces.http.api import create_app
    from fastapi.testclient import TestClient

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    runtime.create_submission('项目甲', '输入', system_messages=lambda _: (),
                              observation_scope=str(inbox), project_key='项目甲')
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app) as client:
        assert client.get('/runtime/sessions/index/status', params={'project_key': '项目甲'}).status_code == 401
        client.headers['Authorization'] = 'Bearer test-token'
        result = client.get('/runtime/sessions/index/status', params={'project_key': '项目甲'}).raise_for_status().json()
        assert result['counts'] == {'pending': 1, 'ready': 0, 'excluded': 0, 'stale': 0}
        assert result['project_digest'] == sha256('项目甲'.encode()).hexdigest()
        with runtime.store.session() as db:
            assert db.execute('SELECT COUNT(*) FROM runtime_history_index').fetchone()[0] == 0
        assert client.get('/runtime/sessions/index/status', params={'project_key': '其他项目'}).json()['total'] == 0
        assert client.get('/runtime/sessions/index/status').status_code == 422


def test_runtime_history_index_maintenance_api_is_scoped_and_read_only(tmp_path):
    from personal_ai.application.runtime_service import RuntimeService
    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.interfaces.http.api import create_app
    from fastapi.testclient import TestClient

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('项目甲', '输入', system_messages=lambda _: (),
                                              observation_scope=str(inbox), project_key='项目甲')
    runtime.append_message(session, Message('assistant', '结果'))
    runtime.interactive_history_index(observation_scope=str(inbox),
                                      project_digest=runtime.task(task)['project_digest'])
    runtime.clear_history_index(observation_scope=str(inbox),
                                project_digest=runtime.task(task)['project_digest'], reason='test')
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app) as client:
        assert client.get('/runtime/sessions/index/maintenance',
                          params={'project_key': '项目甲'}).status_code == 401
        client.headers['Authorization'] = 'Bearer test-token'
        result = client.get('/runtime/sessions/index/maintenance',
                            params={'project_key': '项目甲'}).raise_for_status().json()
        assert len(result) == 1
        assert result[0]['cleared_count'] == 1 and result[0]['reason'] == 'test'
        assert 'summary' not in result[0] and 'content' not in result[0]
        assert client.get('/runtime/sessions/index/maintenance',
                          params={'project_key': '其他项目'}).json() == []
        assert client.get('/runtime/sessions/index/maintenance').status_code == 422


@pytest.mark.parametrize('outcome', ['completed', 'failed', 'error', 'shutdown'])
def test_runtime_harness_cli_replay_records_outcome_and_shutdown(tmp_path, outcome):
    from types import SimpleNamespace

    inbox = tmp_path / 'inbox'
    inbox.mkdir()

    class ReplayService(FakeRuntimeService):
        def background_confirmations(self):
            return []

        background_write_approvals = background_recoveries = background_confirmations

        async def retry(self, task_id, *, expected_attempt_id=None, validate_retry=None, record_retry=None):
            assert expected_attempt_id == original_attempt_id
            validate_retry(db=None)
            handle = await super().retry(task_id)
            replay = RuntimeHandle(handle.task_id, handle.session_id, attempt_id=replay_attempt_id)
            record_retry(replay.task_id, replay.attempt_id, db=None)
            return replay

        async def wait(self, task_id):
            if outcome == 'shutdown':
                await asyncio.Event().wait()
            if outcome == 'error':
                raise RuntimeError('private failure details')
            return SimpleNamespace(status=outcome, reason='model_stop' if outcome == 'completed' else 'model_timeout')

        def status(self, task_id):
            return super().status(task_id) | {
                'attempts': [{'id': original_attempt_id}, {'id': replay_attempt_id}],
                'artifacts': [{'id': 40, 'attempt_id': original_attempt_id}, {'id': 41, 'attempt_id': replay_attempt_id}],
            }

        def call_trace(self, task_id):
            self.calls.append(('trace', task_id))
            return {'model_calls': [{'id': 20, 'attempt_id': original_attempt_id}, {'id': 21, 'attempt_id': replay_attempt_id}],
                    'tool_calls': [{'id': 19, 'attempt_id': original_attempt_id}, {'id': 22, 'attempt_id': replay_attempt_id}]}

    original_attempt_id = replay_attempt_id = None
    service = ReplayService()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)

    async def run():
        nonlocal original_attempt_id, replay_attempt_id
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
        ) as client:
            store = Store(tmp_path / 'tickets.sqlite3')
            runtime = RuntimeStore(store)
            task_id, session_id = runtime.create_submission('原始失败任务', '测试', system_messages=lambda _: ())
            runtime.finish(task_id, session_id, 'failed', reason='RuntimeError')
            original_attempt_id = runtime.session(session_id)['attempt_id']
            replay_attempt_id = original_attempt_id + 1
            repair_id = store.handoff_runtime_repair(task_id, {
                'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness',
                'evidence': {'attempt_ids': [original_attempt_id]},
            })
            store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
            route = f'/runtime/repairs/{repair_id}/cli-replay'
            assert (await client.post(route, json={'allow_cli_replay': False})).status_code == 422
            assert service.calls == []
            response = await client.post(route, json={'allow_cli_replay': True})
            assert response.status_code == 202
            if outcome == 'shutdown':
                await asyncio.sleep(0)
            else:
                async with asyncio.timeout(2):
                    while store.get_repair(repair_id)['status'] == 'cli_replay_running':
                        await asyncio.sleep(0.01)
            attention = (await client.get('/attention')).raise_for_status().json()
            notices = [item for item in attention if item.get('repair_id') == repair_id]
            if outcome == 'completed':
                assert notices == []
            else:
                notice, = notices
                assert notice['task_id'] == task_id
                assert notice['replay_task_id'] == service.task_id
                assert notice['replay_attempt_id'] == replay_attempt_id
                if outcome == 'shutdown':
                    assert notice['type'] == 'runtime_cli_replay_running'
                    assert f'runtime-show {service.task_id}' in notice['action']
                else:
                    assert notice['type'] == 'runtime_cli_replay_failed'
                    assert notice['reason'] == ('model_timeout' if outcome == 'failed' else 'RuntimeError')
                    assert notice['evidence_status'] == 'complete'
                    assert f'runtime-trace {service.task_id} --attempt-id {replay_attempt_id}' in notice['action']
                assert 'private failure details' not in str(notice)
        repair = store.get_repair(repair_id)
        assert repair['status'] == ('cli_replay_passed' if outcome == 'completed' else 'cli_replay_failed')
        last = repair['history'][-1]
        assert last['reason'] == {
            'completed': 'model_stop', 'failed': 'model_timeout', 'error': 'RuntimeError',
            'shutdown': 'service_stopped',
        }[outcome]
        assert 'private failure details' not in str(repair)
        assert repair['history'][-2]['replay_attempt_id'] == replay_attempt_id
        assert last['replay_task_id'] == service.task_id
        assert last['replay_attempt_ids'] == [replay_attempt_id]
        assert last['replay_artifact_ids'] == [41]
        assert last['replay_model_call_ids'] == [21]
        assert last['replay_tool_call_ids'] == [22]
        assert last['evidence_status'] == 'complete'
        assert service.calls == [('retry', task_id), ('status', service.task_id), ('trace', service.task_id)]

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['handoff', 'proposal', 'cli-replay'])
def test_runtime_harness_rejects_a_newer_failed_attempt(tmp_path, stage):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task_id, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task_id)['repair_id']
    if stage == 'cli-replay':
        store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    retry_session, _, _ = runtime.create_retry(task_id, require_authorized=False)
    runtime.finish(task_id, retry_session, 'failed', reason='RuntimeError')
    attempts = runtime.attempts(task_id)
    before = store.get_repair(repair_id)
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '{}'

    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, runner=runner, model_id='test')
    with TestClient(app, headers=AUTH) as client:
        if stage == 'handoff':
            response = client.post(f'/runtime/tasks/{task_id}/repair-handoff')
        elif stage == 'proposal':
            response = client.post(f'/runtime/tasks/{task_id}/repair-proposal', json={'allow_model_repair': True})
        else:
            response = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        assert '失败轮次已变化' in response.json()['detail']
        assert runtime.attempts(task_id) == attempts
        assert store.get_repair(repair_id) == before
        assert [item['id'] for item in store.list_repairs()] == [repair_id]
        assert prompts == []


def test_harness_rechecks_origin_when_pi_is_ready_to_dispatch(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task)['repair_id']

    async def run(self, prompt, on_dispatch):
        retry_session, _, _ = runtime.create_retry(task, require_authorized=False)
        runtime.finish(task, retry_session, 'failed', reason='RuntimeError')
        on_dispatch()
        raise AssertionError('过期的修复请求已获准派发')

    monkeypatch.setattr(PiRunner, 'run', run)
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, runner=runner, model_id='fixture')
    with TestClient(app, headers=AUTH) as client:
        response = client.post(f'/runtime/tasks/{task}/repair-proposal', json={'allow_model_repair': True})
        assert response.status_code == 409
        assert '失败轮次已变化' in response.json()['detail']
        repair = client.get(f'/repairs/{repair_id}').raise_for_status().json()
        assert (repair['status'], repair['attempts']) == ('failed', 1)
        assert repair['usage']['attempted_dispatches'] == 0
        assert repair['history'][-1]['history'][-1]['status'] == 'failed'


@pytest.mark.parametrize(('status', 'reason', 'missing'), [
    ('interrupted', 'service_stopped', 'Harness 候选生成已停止'),
    ('failed', 'timeout', 'Harness 候选生成已停止'),
    ('failed', 'repair_source_changed', '候选生成期间提供的源码发生变化'),
    ('failed', 'repair_target_out_of_scope', '候选补丁目标未包含在已提供的源码清单中'),
    ('failed', 'repair_target_without_replay', '候选补丁目标未配置固定的隔离回放测试集'),
])
def test_attention_shows_unfinished_harness_proposal_after_restart(tmp_path, status, reason, missing):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task_id, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task_id)['repair_id']
    store.claim_runtime_repair(repair_id)
    store.reserve_runtime_repair_round(repair_id)
    if status == 'failed':
        store.finish_repair(repair_id, status, error=reason)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        before = store.get_repair(repair_id)
        assert before['status'] == status
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert notice['type'] == 'runtime_harness_proposal_stopped'
        assert notice['missing'] == missing
        assert (notice['status'], notice['reason'], notice['attempts'], notice['max_rounds']) == (status, reason, 1, 3)
        assert f'repair {repair_id}' in notice['action']
        assert 'runtime-propose-repair' not in notice['action']
        with pytest.raises(StateConflict):
            store.claim_runtime_repair(repair_id)
        assert store.get_repair(repair_id) == before
        assert len(runtime.attempts(task_id)) == 1


def test_attention_distinguishes_legacy_and_current_isolated_pass(tmp_path, monkeypatch):
    from hashlib import sha256
    from personal_ai.application import harness_repair

    target = 'src/personal_ai/application/example.py'
    source = tmp_path / target
    source.parent.mkdir(parents=True)
    source.write_text('VALUE = 1\n')
    test = tmp_path / 'tests/test_example.py'
    test.parent.mkdir()
    test.write_text('def test_example():\n    assert True\n')
    monkeypatch.setattr(harness_repair, '__file__', str(source.with_name('harness_repair.py')))
    monkeypatch.setitem(harness_repair.ISOLATED_TESTS, target, ('tests/test_example.py',))
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task_id, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None, permission_factory=PermissionBroker)
    repair_id = service.handoff_repair(task_id)['repair_id']
    store.claim_runtime_repair(repair_id)
    store.finish_repair(repair_id, 'needs_review')
    candidate = {'target': target, 'old_text': 'VALUE = 1', 'new_text': 'VALUE = 2', 'change_kind': 'flow'}
    digest = sha256(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    source_digest = sha256(source.read_bytes()).hexdigest()
    store.record_repair_attempt(repair_id, {
        'stage': 'source_context', 'sources': [{'target': target, 'sha256': source_digest}],
    })
    store.record_repair_attempt(repair_id, {'stage': 'proposal', 'history': [{'candidate': candidate}]})
    store.record_repair_attempt(repair_id, {'stage': 'verification', 'verdict': 'pass', 'candidate_digest': digest})
    evidence = {'stage': 'isolated_replay', 'verdict': 'pass', 'isolation_mode': 'bubblewrap',
                'candidate_digest': digest, 'patch': {'original_digest': source_digest}}
    store.record_repair_attempt(repair_id, evidence)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        before = store.get_repair(repair_id)
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'replay_test_digests_missing'
        assert f'runtime-replay-repair {repair_id}' in notice['action']
        assert store.get_repair(repair_id) == before

        evidence['test_digests'] = {'tests/test_example.py': sha256(test.read_bytes()).hexdigest()}
        store.record_repair_attempt(repair_id, evidence)
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'replay_fixed_test_pass_missing'
        assert f'runtime-replay-repair {repair_id}' in notice['action']

        store.record_repair_attempt(repair_id, evidence | {'fixed_test_passed': True})
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'awaiting_apply_approval'
        assert '独立应用审批' in notice['missing']
        assert f'用 repair {repair_id} 核对原故障的改善证据、运行回归和受保护边界' in notice['action']
        assert '纯排版差异可接受' in notice['action']
        assert f'runtime-replay-repair {repair_id}' in notice['action']
        assert '缺少原版本测试结果' in notice['missing']
        assert 'baseline_status' not in notice
        assert 'baseline_error' not in notice

        runtime.set_permission(task_id, PermissionBroker('revoked'))
        before = store.get_repair(repair_id), runtime.call_trace(task_id)
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'awaiting_apply_approval'
        assert '授权已撤回' in notice['cli_replay_blocker']
        assert (store.get_repair(repair_id), runtime.call_trace(task_id)) == before
        runtime.set_permission(task_id, PermissionBroker())
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert 'cli_replay_blocker' not in notice

        for baseline, same_cases, message in [
            ('pass', True, '原版本和候选均通过'),
            ('fail', True, '原版本失败，候选通过'),
            ('fail', False, '实际执行的用例不同'),
            ('fail', None, '缺少两边实际执行用例的对照证据'),
            ('unavailable', None, '原版本的固定测试结果不可用'),
        ]:
            store.record_repair_attempt(repair_id, evidence | {
                'fixed_test_passed': True, 'baseline': {'verdict': baseline}, 'same_executed_cases': same_cases,
            })
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('repair_id') == repair_id]
            assert notice['baseline_status'] == baseline
            if same_cases is False:
                before = store.get_repair(repair_id), source.read_bytes()
                assert notice['reason'] == 'apply_evidence_changed'
                reply = client.post(f'/runtime/repairs/{repair_id}/apply', json={'approve': True})
                assert reply.status_code == 409 and message in reply.json()['detail']
                assert (store.get_repair(repair_id), source.read_bytes()) == before
            else:
                assert notice['reason'] == 'awaiting_apply_approval' and notice['replay_status'] == 'pass'
            assert message in notice['missing']
            retry = f'runtime-replay-repair {repair_id}'
            assert (retry in notice['action']) is (same_cases is None)

        for verdict in ('running', 'fail', 'timeout', 'unavailable'):
            store.record_repair_attempt(repair_id, evidence | {'verdict': verdict})
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('repair_id') == repair_id]
            assert notice['replay_status'] == verdict
            assert notice.get('reason') != 'awaiting_apply_approval'

        store.record_repair_attempt(repair_id, evidence | {
            'verdict': 'unavailable', 'error': 'fixed_test_result_missing',
            'baseline': {'verdict': 'unavailable', 'error': 'fixed_test_interrupted'},
        })
        before = store.get_repair(repair_id)
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'fixed_test_result_missing'
        assert notice['baseline_error'] == 'fixed_test_interrupted'
        assert f'runtime-replay-repair {repair_id}' in notice['action']
        assert store.get_repair(repair_id) == before

        store.record_repair_attempt(repair_id, evidence | {'fixed_test_passed': True})
        before = store.get_repair(repair_id), runtime.call_trace(task_id), source.read_bytes()
        test.write_text('def test_example():\n    assert False\n')
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'apply_evidence_changed'
        response = client.post(f'/runtime/repairs/{repair_id}/apply', json={'approve': True})
        assert response.status_code == 409
        assert notice['missing'] == response.json()['detail']
        assert '固定测试清单或内容' in notice['missing']
        assert (store.get_repair(repair_id), runtime.call_trace(task_id), source.read_bytes()) == before
        assert len(runtime.attempts(task_id)) == 1


@pytest.mark.parametrize('trailing_verification', [False, True])
def test_attention_shows_interrupted_isolated_replay_after_restart(tmp_path, monkeypatch, trailing_verification):
    from personal_ai.interfaces.http import api

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task_id, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task_id)['repair_id']
    store.claim_runtime_repair(repair_id)
    store.finish_repair(repair_id, 'needs_review')
    for verdict in ('pass', 'running'):
        store.record_repair_attempt(repair_id, {'stage': 'isolated_replay', 'verdict': verdict})
    if trailing_verification:
        store.record_repair_attempt(repair_id, {'stage': 'verification', 'verdict': 'pass'})

    def replay(store, number):
        assert number == repair_id
        store.record_repair_attempt(number, {'stage': 'isolated_replay', 'verdict': 'pass'})
        return {'verdict': 'pass'}

    monkeypatch.setattr(api, 'run_isolated_runtime_replay', replay)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        # A fresh structure check leaves the latest replay interrupted.
        store.record_repair_attempt(repair_id, {'stage': 'verification', 'verdict': 'pass'})
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert notice['replay_status'] == 'interrupted'
        assert notice['reason'] == 'service_stopped'
        assert f'repair {repair_id}' in notice['action']
        assert f'runtime-replay-repair {repair_id}' in notice['action']
        assert client.post(f'/runtime/repairs/{repair_id}/replay').raise_for_status().json()['verdict'] == 'pass'
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert 'runtime-replay-repair' not in notice['action']

        store.record_repair_attempt(repair_id, {
            'stage': 'isolated_replay', 'verdict': 'interrupted', 'error': 'service_stopped',
        })
        runtime.create_attempt(task_id, reason='manual_retry')
        before = store.get_repair(repair_id)
        notices = client.get('/attention').raise_for_status().json()
        notice, = [item for item in notices if item.get('repair_id') == repair_id]
        assert notice['reason'] == 'repair_origin_changed'
        assert f'repair {repair_id}' in notice['action']
        assert 'runtime-replay-repair' not in notice['action']
        assert store.get_repair(repair_id) == before


@pytest.mark.parametrize('disconnect', [False, True])
def test_harness_isolated_replay_blocks_duplicate_and_apply_until_worker_finishes(tmp_path, monkeypatch, disconnect):
    from threading import Event
    from personal_ai.interfaces.http import api

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=FakeRuntimeService())
    started, release, finished = Event(), Event(), Event()
    calls = []

    def replay(store, repair_id):
        calls.append(('replay', repair_id))
        if repair_id == 7:
            started.set()
            assert release.wait(5)
            finished.set()
        return {'verdict': 'fail'}

    def apply(store, repair_id, **kwargs):
        calls.append(('apply', repair_id))
        return {'status': 'applied'}

    monkeypatch.setattr(api, 'run_isolated_runtime_replay', replay)
    monkeypatch.setattr(api, 'apply_runtime_repair', apply)

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
        ) as client:
            route = '/runtime/repairs/7'
            request = asyncio.create_task(client.post(f'{route}/replay'))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                if disconnect:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                assert (await client.post('/runtime/repairs/8/replay')).status_code == 200
                # Check apply first so a broken duplicate request cannot block the fixture.
                assert (await client.post(f'{route}/apply', json={'approve': True})).status_code == 409
                assert (await client.post(f'{route}/replay')).status_code == 409
                assert (await client.post(f'{route}/verify')).status_code == 409
                assert calls == [('replay', 7), ('replay', 8)]
            finally:
                if disconnect:
                    asyncio.get_running_loop().call_later(0.05, release.set)
                else:
                    release.set()
                    assert (await request).json() == {'verdict': 'fail'}
            if not disconnect:
                assert (await client.post(f'{route}/apply', json={'approve': True})).status_code == 200
        assert finished.is_set()

    asyncio.run(run())


def test_harness_proposal_can_be_resubmitted_after_restart_before_first_round(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task_id, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task_id)['repair_id']
    store.claim_runtime_repair(repair_id)
    old_context = {'stage': 'source_context', 'sources': [{'target': '旧源码.py', 'sha256': 'old'}]}
    store.record_repair_attempt(repair_id, old_context)
    other_task, other_session = runtime.create_submission('另一任务', '另一目标', system_messages=lambda _: ())
    runtime.finish(other_task, other_session, 'failed', reason='RuntimeError')
    other_repair = service.handoff_repair(other_task)['repair_id']
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '{"change_kind":"flow","summary":"修复","verification":["回归"],"risk":"低"}'

    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, runner=runner, model_id='test')
    with TestClient(app, headers=AUTH) as client:
        before = store.get_repair(repair_id)
        assert (before['status'], before['attempts']) == ('interrupted', 0)
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert f'runtime-propose-repair {task_id} --allow-model-repair' in notice['action']
        assert prompts == []
        path = f'/runtime/tasks/{task_id}/repair-proposal'
        assert client.post(path, json={'allow_model_repair': False}).status_code == 422
        result = client.post(path, json={'allow_model_repair': True}).raise_for_status().json()
        assert (result['id'], result['status'], result['attempts']) == (repair_id, 'needs_review', 1)
        rows = client.get('/repairs', params={'task_id': task_id}).raise_for_status().json()
        assert [(row['id'], row['status'], row['attempts']) for row in rows] == [(repair_id, 'needs_review', 1)]
        assert [row['id'] for row in client.get('/repairs').raise_for_status().json()] == [other_repair, repair_id]
        assert client.get('/repairs', params={'task_id': 999}).raise_for_status().json() == []
        assert len(prompts) == 1 and '源码材料：[]' in prompts[0]
        contexts = [entry for entry in result['history'] if entry['stage'] == 'source_context']
        assert contexts == [old_context, {'stage': 'source_context', 'sources': []}]
        assert client.post(f'/runtime/repairs/{repair_id}/verify').raise_for_status().json()['verdict'] == 'pass'
        assert client.post(path, json={'allow_model_repair': True}).status_code == 409
        assert len(prompts) == 1


@pytest.mark.parametrize('change', ['failure', 'source', 'followup'])
def test_runtime_harness_replay_revalidates_evidence_inside_retry_transaction(tmp_path, monkeypatch, change):
    from personal_ai.application import harness_repair

    monkeypatch.setattr(harness_repair, '__file__', str(tmp_path / 'src/personal_ai/application/harness_repair.py'))
    target = 'src/personal_ai/application/repair_service.py'
    path = tmp_path / target
    path.parent.mkdir(parents=True)
    path.write_text('approved')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('原任务', '请求', system_messages=lambda _: ())
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair_id, 'applied', {
        'stage': 'applied', 'target': target, 'after_digest': sha256(b'approved').hexdigest(),
    })
    before = store.get_repair(repair_id)
    before_attempts = runtime.attempts(task)
    create_retry = runtime.create_retry

    def retry_after_evidence_change(*args, **kwargs):
        if change == 'failure':
            runtime.finish(task, session, 'failed', reason='provider_connection')
        elif change == 'followup':
            runtime.append_message(session, Message('user', '原会话中的追问'))
        else:
            path.write_text('changed after preflight')
        return create_retry(*args, **kwargs)

    monkeypatch.setattr(runtime, 'create_retry', retry_after_evidence_change)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        response = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        if change == 'failure':
            assert '失败轮次已变化' in response.json()['detail']
            assert [(row['id'], row['reason']) for row in runtime.attempts(task)] == [
                (before_attempts[0]['id'], 'provider_connection'),
            ]
        else:
            expected = '多轮输入' if change == 'followup' else '目标文件在应用后已变化'
            assert expected in response.json()['detail']
            assert runtime.attempts(task) == before_attempts
        assert store.get_repair(repair_id) == before
        assert runtime.model_calls(task) == []


@pytest.mark.parametrize(('budget', 'change_during_retry'), [('calls', False), ('proposals', False), ('calls', True)])
def test_harness_replay_requires_budget_for_original_reads(tmp_path, monkeypatch, budget, change_during_retry):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('原任务', '读取材料', system_messages=lambda _: ())
    record = runtime.record_tool_call(task, session, ToolCall('original-read', 'read'), status='dispatched')
    runtime.finish_tool_call(record, status='ok')
    with store.session() as db:
        db.execute('INSERT INTO runtime_read_evidence VALUES (?,?,?)', (record, '/private/source.md', 'digest'))
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None, max_tool_calls=1 if budget == 'calls' else None)
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})
    if budget == 'proposals':
        assert runtime.reserve_tool_proposal(task)
        runtime.cap_tool_budgets(task, None, 1)
    elif change_during_retry:
        create_retry = runtime.create_retry

        def retry_after_budget_change(*args, **kwargs):
            assert runtime.reserve_tool_call(task)
            return create_retry(*args, **kwargs)

        monkeypatch.setattr(runtime, 'create_retry', retry_after_budget_change)
    else:
        assert runtime.reserve_tool_call(task)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        before = store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        detail = response.json()['detail']
        assert ('工具调用' if budget == 'calls' else '工具提议') in detail
        assert '至少需要 1 次' in detail and '剩余 0 次' in detail
        assert (store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)) == before
        if not change_during_retry:
            assert notice['missing'] == detail
            assert 'runtime-replay-applied' not in notice['action']


@pytest.mark.parametrize('tool', ['write', 'edit'])
def test_runtime_harness_cli_replay_rejects_unisolated_single_turn_mutation(tmp_path, tool):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(store := Store(tmp_path / 'tickets.sqlite3'))
    service = RuntimeService(runtime, lambda: pytest.fail('未准备隔离写入时不能派发模型'))
    task, session = runtime.create_submission('原任务', '交付文件', system_messages=lambda _: ())
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})
    # Model a repair approved before this preflight was introduced.
    record = runtime.record_tool_call(task, session, ToolCall('original-mutation', tool), status='dispatched')
    runtime.finish_tool_call(record, status='ok')
    before = store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409, response.text
        assert f'工具记录 {record}（{tool}）' in response.json()['detail']
        assert notice['missing'] == response.json()['detail']
    assert (store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)) == before


@pytest.mark.parametrize('name', [None, 'output_continuation'])
def test_runtime_harness_cli_replay_waits_for_turn_preserving_replay(tmp_path, name):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    service = RuntimeService(runtime, lambda: pytest.fail('不能将多轮原任务缩成一次派发'))
    task, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.append_message(session, Message('assistant', '首轮答复'))
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied', 'service_process_id': 'previous-process'})
    # Simulate history added after an older service applied the candidate.
    runtime.append_message(session, Message('user', '修订首轮答复', name))
    before = store.get_repair(repair), runtime.attempts(task), runtime.events(task), runtime.call_trace(task)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        assert '多轮输入' in response.json()['detail']
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        assert notice['missing'] == response.json()['detail']
        assert 'runtime-replay-applied' not in notice['action']
        assert (store.get_repair(repair), runtime.attempts(task), runtime.events(task), runtime.call_trace(task)) == before


@pytest.mark.parametrize('event_type, detail, blocked', [
    ('context_compacted', {}, True),
    ('context_summary_started', {}, True),
    ('pi_context_rebuilt', {}, True),
    ('pi_context_compacted', {'json_chars_before': 300, 'json_chars': 290,
                              'utf8_bytes_before': 580, 'utf8_bytes': 580}, True),
    ('pi_context_compacted', {'json_chars_before': 300, 'json_chars': 300,
                              'utf8_bytes_before': 580, 'utf8_bytes': 580}, False),
])
def test_runtime_harness_single_input_checks_original_context(tmp_path, monkeypatch, event_type, detail, blocked):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    service = RuntimeService(runtime, lambda: pytest.fail('不应派发复验模型调用'))
    task, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.event(task, session, 'task_started', {})
    if event_type == 'context_summary_started':
        _, through = runtime.model_messages(session)
        call = runtime.start_model_call(task, session, 2, context_summary_through=through)
        runtime.finish_model_call(call, status='failed', stop_reason='provider_error')
    else:
        runtime.event(task, session, event_type, detail)
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    applied = {'stage': 'applied', 'service_process_id': 'previous-process'}
    if not blocked:
        store.transition_runtime_repair(repair, 'applied', applied)
        assert store.check_runtime_repair_replay_turns(task) == ()
        return

    event = next(item for item in runtime.events(task) if item['type'] == event_type)
    expected = f"事件 {event['id']}（{event_type}）"
    before = store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)
    with pytest.raises(StateConflict) as conflict:
        store.transition_runtime_repair(repair, 'applied', applied)
    assert expected in str(conflict.value)
    assert (store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)) == before

    with monkeypatch.context() as legacy:
        legacy.setattr(store, 'check_runtime_repair_replay_turns', lambda *args, **kwargs: ())
        store.transition_runtime_repair(repair, 'applied', applied)
    before = store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        reply = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert reply.status_code == 409 and expected in reply.json()['detail']
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        assert notice['missing'] == reply.json()['detail']
    assert (store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)) == before


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('original_wrote_file', [False, True])
def test_runtime_harness_replay_preserves_initial_pause(tmp_path, restart, original_wrote_file):
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.policy import PolicyReview

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)

    class Adapter(PiModelAdapter):
        def __init__(self):
            super().__init__(runner=None)

        async def send(self, messages, tools):
            return ModelTurn(text='已完成复验')

    task, original_session = runtime.create_submission(
        '原任务', '原目标', system_messages=lambda _: (), start_paused=True,
    )
    runtime.resume(task, original_session)
    runtime.event(task, original_session, 'task_started', {})
    if original_wrote_file:
        path = tmp_path / 'result.txt'
        permission = PermissionBroker('authorized', frozenset({'artifact.write'}),
                                      datetime.now(timezone.utc) + timedelta(minutes=10),
                                      write_roots=frozenset({str(tmp_path)}))
        runtime.set_permission(task, permission, session_id=original_session, event_type='permission_authorized')
        model_id = runtime.start_model_call(task, original_session, 1)
        call = ToolCall('original-write', 'write', {'path': str(path), 'content': '原产物'})
        review = PolicyReview(writable_roots=(tmp_path,)).review(call, ToolRegistry().get('write'))
        record = runtime.record_tool_call(task, original_session, call, status='dispatched', side_effect='filesystem',
                                          edit_preview=review.edit_preview, model_call_id=model_id)
        path.write_text('原产物')
        runtime.finish_tool_call(record, status='ok', side_effect='filesystem')
        runtime.finish_model_call(model_id, status='completed')
    original_calls = runtime.model_calls(task)
    runtime.finish(task, original_session, 'failed', reason='RuntimeError')

    def create_service():
        return RuntimeService(runtime, Adapter, permission_factory=PermissionBroker if original_wrote_file else None,
                              policy_factory=lambda: PolicyReview(writable_roots=(tmp_path,)))

    service = create_service()
    repair_id = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})

    def check_paused(client):
        assert runtime.task(task)['status'] == 'paused'
        assert runtime.model_calls(task) == original_calls
        notice = next(item for item in client.get('/attention').raise_for_status().json()
                      if item.get('repair_id') == repair_id)
        assert 'runtime-resume' in notice['action']

    def resume_and_check(client, service):
        client.post(f'/runtime/tasks/{task}/resume').raise_for_status()
        assert client.portal.call(service.wait, task).status == 'completed'
        assert len(runtime.model_calls(task)) == len(original_calls) + 1

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        reply = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        assert reply.status_code == 202, reply.text
        assert reply.json()['task_status'] == 'paused'
        check_paused(client)
        attempt_id = runtime.attempts(task)[-1]['id']
        if restart:
            client.portal.call(service.shutdown)
        else:
            resume_and_check(client, service)

    if restart:
        service = create_service()
        with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
            assert store.get_repair(repair_id)['status'] == 'cli_replay_running'
            assert client.post(f'/runtime/tasks/{task}/resume').status_code == 409
            assert client.post(f'/runtime/tasks/{task}/recover').raise_for_status().json()['status'] == 'paused'
            check_paused(client)
            resume_and_check(client, service)
    repair = store.get_repair(repair_id)
    if original_wrote_file:
        assert path.read_text() == '原产物'
        assert repair['status'] == 'cli_replay_failed'
        assert repair['history'][-1]['replay_diagnostic'] == 'replay_write_evidence_changed'
        assert repair['history'][-1]['replay_turn'] == 1
    else:
        assert repair['status'] == 'cli_replay_passed'
    assert repair['history'][-1]['replay_attempt_ids'] == [attempt_id]


@pytest.mark.parametrize('scenario', ['completed', 'two_continuations', 'early_completion', 'missing_replay_partial', 'missing_original_partial',
                                      'stale_original_link', 'insufficient_budget', 'shutdown_during_continuation'])
def test_runtime_harness_replay_continues_from_its_own_partial(tmp_path, scenario):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    turns = 3 if scenario == 'two_continuations' else 2
    task, original = runtime.create_submission('原任务', '写完整正文', system_messages=lambda _: (), model_call_limit=turns)
    runtime.event(task, original, 'task_started', {})
    source = runtime.start_model_call(task, original, 1)
    runtime.finish_model_call(source, status='completed', stop_reason='length', partial_text='原正文前缀\n')
    runtime.finish(task, original, 'output_limit', reason='output_limit')
    runtime.continue_output(task, source, max_turns=2, require_authorized=False, tool_budget_caps=(None, None))
    runtime.event(task, original, 'task_started', {})
    target = runtime.start_model_call(task, original, 2)
    if turns == 3:
        runtime.finish_model_call(target, status='completed', stop_reason='length', partial_text='原正文中段\n')
        runtime.finish(task, original, 'output_limit', reason='output_limit')
        runtime.continue_output(task, target, max_turns=turns, require_authorized=False, tool_budget_caps=(None, None))
        runtime.event(task, original, 'task_started', {})
        target = runtime.start_model_call(task, original, 3)
    runtime.finish_model_call(target, status='failed', stop_reason='RuntimeError')
    runtime.finish(task, original, 'failed', reason='RuntimeError')
    requests = []
    continuation_started = asyncio.Event()
    boundary_reached = asyncio.Event()
    release_boundary = asyncio.Event()

    class Adapter:
        async def send(self, messages, tools):
            requests.append(messages)
            if len(requests) == 1:
                if scenario == 'early_completion':
                    return ModelTurn(text='提前结束')
                return ModelTurn(text='' if scenario == 'missing_replay_partial' else '复验前缀\n', stop_reason='length')
            if turns == 3 and len(requests) == 2:
                return ModelTurn(text='复验中段\n', stop_reason='length')
            if scenario == 'shutdown_during_continuation':
                continuation_started.set()
                await asyncio.Event().wait()
            return ModelTurn(text='复验正文结尾')

    class Service(RuntimeService):
        async def continue_output(self, task_id, expected_call, *, harness_replay=False):
            if scenario == 'completed' and harness_replay:
                boundary_reached.set()
                await release_boundary.wait()
            return await super().continue_output(task_id, expected_call, harness_replay=harness_replay)

    service = Service(runtime, Adapter)
    repair_id = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    if scenario == 'missing_original_partial':
        with store.session() as db:
            db.execute("DELETE FROM runtime_events WHERE session_id=? AND type='partial_response_saved'", (original,))
    if scenario == 'stale_original_link':
        with store.session() as db:
            db.execute('UPDATE runtime_output_continuations SET target_call_id=NULL WHERE source_call_id=?', (source,))
    if scenario == 'insufficient_budget':
        with store.session() as db:
            db.execute('UPDATE runtime_tasks SET model_call_limit=1 WHERE id=?', (task,))
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        reply = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        if scenario in {'missing_original_partial', 'stale_original_link', 'insufficient_budget'}:
            assert reply.status_code == 409, reply.text
            assert not requests and len(runtime.attempts(task)) == 1
            return
        assert reply.status_code == 202, reply.text
        if scenario == 'completed':
            client.portal.call(asyncio.wait_for, boundary_reached.wait(), 5)
            partial_id = runtime.partial_response(task)['model_call_id']
            manual = client.post(f'/runtime/tasks/{task}/continue-output', params={'expected_model_call_id': partial_id})
            client.portal.call(release_boundary.set)
            assert manual.status_code == 409 and '逐轮复验管理' in manual.json()['detail']
        if scenario == 'shutdown_during_continuation':
            client.portal.call(asyncio.wait_for, continuation_started.wait(), 5)
            client.portal.call(service.shutdown)
        for _ in range(40):
            repair = store.get_repair(repair_id)
            if repair['status'] != 'cli_replay_running':
                break
            sleep(0.02)
        finished = repair['history'][-1]
        assert finished['replay_expected_turns'] == turns
        if scenario in {'early_completion', 'missing_replay_partial'}:
            assert repair['status'] == 'cli_replay_failed'
            assert finished['replay_diagnostic'] == {'early_completion': 'replay_boundary_changed',
                'missing_replay_partial': 'replay_continuation_partial_missing'}[scenario]
            assert len(requests) == finished['replay_turn'] == 1
            return
        assert len(requests) == turns
        assert requests[1][-1].name == 'output_continuation'
        assert requests[1][-1].content.endswith(json.dumps('复验前缀\n', ensure_ascii=False))
        assert not any('原正文前缀' in m.content for m in requests[1])
        assert finished['replay_turn'] == turns
        calls = service.call_trace(task)['model_calls'][-turns:]
        assert {call['session_id'] for call in calls} == {calls[0]['session_id']} != {original}
        assert {call['attempt_id'] for call in calls} == set(finished['replay_attempt_ids'])
        if scenario in {'completed', 'two_continuations'}:
            assert repair['status'] == 'cli_replay_passed'
            artifact, = runtime.artifacts(task)
            prefix = '复验前缀\n'
            if turns == 3:
                prefix += '复验中段\n'
                assert requests[2][-1].name == 'output_continuation'
                assert requests[2][-1].content.endswith(json.dumps(prefix, ensure_ascii=False))
            assert runtime.read_artifact(task, artifact['id'])['content'] == prefix + '复验正文结尾'
        else:
            assert repair['status'] == 'cli_replay_failed'
            assert finished['task_status'] == 'cancelled'
            assert runtime.artifacts(task) == []


@pytest.mark.parametrize('scenario', ['completed', 'paused_followup', 'unpaired_pause', 'mid_turn_pause',
                                      'early_failure', 'restart', 'shutdown_during_followup',
                                      'revoked_followup', 'revoked_without_grant', 'revoked_midturn',
                                      'missing_turn_evidence', 'invalid_turn_evidence',
                                      'pi_rebuilt', 'pi_trimmed', 'pi_same_size', 'pi_legacy_applied',
                                      'summary_failed', 'summary_legacy_applied',
                                      'replay_trimmed_first', 'replay_rebuilt_last', 'replay_same_size',
                                      'hook_matched', 'hook_changed', 'hook_missing', 'hook_attachment_legacy',
                                      'hook_attachment_matched', 'hook_attachment_changed',
                                      'hook_attachment_reordered', 'hook_attachment_missing',
                                      'hook_attachment_modified'])
def test_runtime_harness_replay_runs_plain_followup_after_first_reply(tmp_path, monkeypatch, scenario):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    received = []
    second_started = asyncio.Event()
    hook = "已核对的工具批次信息"
    revoked = scenario.startswith('revoked_')

    def append_hook(session_id, replay=False):
        if scenario.startswith('hook_attachment_'):
            decisions = [
                {'hookSpecificOutput': {'additionalContext': '甲' * 10_001 + label}}
                for label in ('甲', '乙')
            ]
            if replay and scenario == 'hook_attachment_changed':
                decisions[0]['hookSpecificOutput']['additionalContext'] += '新增尾部'
            if replay and scenario == 'hook_attachment_reordered':
                decisions.reverse()
            first, second = [_batch_additional_context(runtime, task, session_id, decision) for decision in decisions]
            files = (first[1], second[1])
            if not replay and scenario == 'hook_attachment_legacy':
                files = tuple((path, None) for path, _ in files)
            runtime.append_hook_context(session_id, '\n\n'.join((first[0], second[0])), files)
            if replay and scenario == 'hook_attachment_missing':
                files[0][0].unlink()
            if replay and scenario == 'hook_attachment_modified':
                with files[0][0].open('ab') as stream:
                    stream.write(b'changed')
        else:
            runtime.append_hook_context(session_id, '变化的批次信息' if replay and scenario == 'hook_changed' else hook, ())

    class Adapter:
        async def send(self, messages, tools):
            received.append([(m.role, m.content) for m in messages])
            if revoked:
                permission = runtime.permission_broker(task)
                assert permission.effective_state == ('authorized' if len(received) == 1 else 'revoked')
                decision = permission.review(ToolCall('test-read', 'read', {'path': str(inbox)}), ToolRegistry().get('read'))
                assert decision.allowed == (len(received) == 1)
            if scenario.startswith('hook_') and scenario != 'hook_missing' and len(received) == 1:
                append_hook(runtime.latest_session(task)['id'], replay=True)
            context_scenario = {'replay_trimmed_first': (1, 'pi_context_compacted', 550),
                                'replay_rebuilt_last': (2, 'pi_context_rebuilt', 550),
                                'replay_same_size': (1, 'pi_context_compacted', 580)}.get(scenario)
            if context_scenario is not None and len(received) == context_scenario[0]:
                _, event_type, after_bytes = context_scenario
                runtime.event(task, runtime.latest_session(task)['id'], event_type, {
                    'json_chars_before': 300, 'json_chars': 300,
                    'utf8_bytes_before': 580, 'utf8_bytes': after_bytes,
                })
            if scenario == 'shutdown_during_followup' and len(received) == 2:
                second_started.set()
                await asyncio.Event().wait()
            if scenario == 'early_failure':
                raise RuntimeError('首轮失败')
            return ModelTurn(text='复验首稿' if len(received) == 1 else '复验修订')

    task, original = runtime.create_submission('原任务', '写首稿', system_messages=lambda _: (),
                                              model_call_limit=2, start_paused=scenario == 'restart')
    if scenario == 'restart':
        assert runtime.resume(task, original)
    runtime.event(task, original, 'task_started', {})
    if scenario.startswith('hook_'):
        append_hook(original)
    runtime.append_message(original, Message('assistant', '原首稿'))
    runtime.finish(task, original, 'completed', reason='model_stop')
    if scenario.startswith('summary_'):
        _, through = runtime.model_messages(original)
        call = runtime.start_model_call(task, original, 2, context_summary_through=through)
        runtime.finish_model_call(call, status='failed', stop_reason='provider_error')
        runtime.event(task, original, 'manual_context_compaction_failed', {
            'summary_status': 'failed', 'summary_reason': 'provider_error',
        })
    permission = PermissionBroker('authorized', frozenset({'document.read'}),
                                  datetime.now(timezone.utc) + timedelta(minutes=5))
    if revoked and scenario != 'revoked_midturn':
        permission.revoke()
        runtime.set_permission(task, permission, session_id=original, event_type='permission_revoked')
    paused = scenario in {'paused_followup', 'unpaired_pause', 'revoked_followup'}
    assert runtime.append_followup(task, '修改首稿', max_turns=2, start_paused=paused) == original
    if scenario in {'paused_followup', 'revoked_followup'}:
        assert runtime.resume(task, original)
    runtime.event(task, original, 'task_started', {})
    if scenario == 'mid_turn_pause':
        assert runtime.pause(task, original)
        assert runtime.resume(task, original)
    if scenario == 'revoked_midturn':
        permission.revoke()
        runtime.set_permission(task, permission, session_id=original, event_type='permission_revoked')
    if scenario == 'pi_rebuilt':
        runtime.event(task, original, 'pi_context_rebuilt', {'removed': 2})
    elif scenario in {'pi_trimmed', 'pi_same_size'}:
        runtime.event(task, original, 'pi_context_compacted', {
            'json_chars_before': 300, 'json_chars': 300,
            'utf8_bytes_before': 580, 'utf8_bytes': 550 if scenario == 'pi_trimmed' else 580,
        })
    runtime.finish(task, original, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker if revoked else None)
    repair_id = service.handoff_repair(task)['repair_id']
    if scenario in {'unpaired_pause', 'mid_turn_pause', 'revoked_midturn'}:
        expected = 'permission_revoked' if revoked else 'task_paused'
        with pytest.raises(StateConflict, match=expected):
            store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
        assert len(runtime.attempts(task)) == 1 and not received
        return
    blockers = {'pi_rebuilt': 'pi_context_rebuilt', 'pi_trimmed': 'pi_context_compacted',
                'summary_failed': 'context_summary_started'}
    if scenario in blockers:
        event_type = blockers[scenario]
        event = next(event for event in runtime.events(task) if event['type'] == event_type)
        before = store.get_repair(repair_id), runtime.call_trace(task)
        with pytest.raises(StateConflict) as conflict:
            store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
        assert f"事件 {event['id']}（{event_type}）" in str(conflict.value)
        assert (store.get_repair(repair_id), runtime.call_trace(task)) == before
        assert len(runtime.attempts(task)) == 1 and not received
        return
    if scenario == 'summary_legacy_applied':
        # Represent a repair applied by the old gate with the original summary evidence present.
        with monkeypatch.context() as legacy:
            legacy.setattr(store, 'check_runtime_repair_replay_turns', lambda *args, **kwargs: ())
            store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    else:
        store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    if scenario in {'pi_legacy_applied', 'summary_legacy_applied'}:
        event_type = 'context_summary_started'
        if scenario == 'pi_legacy_applied':
            # Represent a repair applied before Pi context changes were checked.
            event_type = 'pi_context_compacted'
            runtime.event(task, original, event_type, {
                'json_chars_before': 300, 'json_chars': 290,
                'utf8_bytes_before': 580, 'utf8_bytes': 580,
            })
        event = next(event for event in runtime.events(task) if event['type'] == event_type)
        before = store.get_repair(repair_id), runtime.call_trace(task)
        with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
            reply = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        assert reply.status_code == 409
        assert f"事件 {event['id']}（{event_type}）" in reply.json()['detail']
        assert (store.get_repair(repair_id), runtime.call_trace(task)) == before
        assert len(runtime.attempts(task)) == 1 and not received
        return
    if scenario == 'revoked_followup':
        permission.state = 'authorized'
        runtime.set_permission(task, permission, session_id=original)
    if scenario == 'missing_turn_evidence':
        monkeypatch.setattr(Store, 'runtime_replay_snapshot', staticmethod(lambda *_: None))
    if scenario == 'invalid_turn_evidence':
        monkeypatch.setattr(Store, 'runtime_replay_snapshot', staticmethod(
            lambda *_: {'replay_turn': 1, 'replay_expected_turns': 2},
        ))

    def check_finish(client):
        for _ in range(30):
            repair = client.get(f'/repairs/{repair_id}').raise_for_status().json()
            if repair['status'] != 'cli_replay_running':
                break
            sleep(0.02)
        finished = repair['history'][-1]
        assert received[0][-1:] == [('user', '写首稿')]
        if scenario in {'missing_turn_evidence', 'invalid_turn_evidence'}:
            assert len(received) == 1
            assert repair['status'] == 'cli_replay_failed'
            assert finished['task_status'] == 'completed'
            assert finished['evidence_status'] == 'partial'
            assert finished['replay_diagnostic'] == 'replay_turn_evidence_missing'
            return
        if scenario in {'replay_trimmed_first', 'replay_rebuilt_last'}:
            event_type = 'pi_context_compacted' if scenario == 'replay_trimmed_first' else 'pi_context_rebuilt'
            event = next(row for row in runtime.events(task) if row['type'] == event_type)
            assert repair['status'] == 'cli_replay_failed'
            assert finished['task_status'] == 'completed'
            assert finished['replay_diagnostic'] == 'replay_context_changed'
            assert finished['replay_context_events'] == [{'id': event['id'], 'type': event_type}]
            assert len(received) == (1 if scenario == 'replay_trimmed_first' else 2)
            attention = client.get('/attention').raise_for_status().json()
            notice = next(item for item in attention if item.get('repair_id') == repair_id)
            assert f"事件 {event['id']}（{event_type}）" in notice['missing']
            return
        if scenario.startswith('hook_') and scenario not in {'hook_matched', 'hook_attachment_matched'}:
            assert len(received) == 1
            assert repair['status'] == 'cli_replay_failed'
            assert finished['replay_turn'] == 1
            assert len(finished['replay_original_hook_message_ids']) == 1
            assert len(finished['replay_hook_message_ids']) == (scenario != 'hook_missing')
            unverified = {'hook_attachment_legacy', 'hook_attachment_missing', 'hook_attachment_modified'}
            assert finished['replay_diagnostic'] == ('replay_hook_attachment_unverified' if scenario in unverified
                                                     else 'replay_hook_context_changed')
            return
        assert len(received) == (1 if scenario == 'early_failure' else 2)
        if scenario in {'early_failure', 'shutdown_during_followup'}:
            assert repair['status'] == 'cli_replay_failed'
            if scenario == 'early_failure':
                assert finished['replay_diagnostic'] == 'replay_turns_incomplete'
            else:
                assert finished['task_status'] == 'cancelled'
        else:
            conversation = [message for message in received[1] if message[0] != 'hook_context']
            assert conversation[-3:] == [('user', '写首稿'), ('assistant', '复验首稿'), ('user', '修改首稿')]
            assert repair['status'] == 'cli_replay_passed'
            assert finished['replay_turn'] == finished['replay_expected_turns'] == 2
            if scenario == 'paused_followup':
                assert repair['history'][-2]['paused_followup_turns'] == [2]
                session = runtime.latest_session(task)['id']
                controls = [event['type'] for event in runtime.events(task)
                            if event['session_id'] == session and event['type'] in
                            {'user_message', 'task_paused', 'task_resumed', 'task_started'}]
                assert controls == ['task_started', 'user_message', 'task_paused', 'task_resumed', 'task_started']
            if scenario == 'revoked_followup':
                assert repair['history'][-2]['revoked_followup_turns'] == [2]
                session = runtime.latest_session(task)['id']
                controls = [event['type'] for event in runtime.events(task)
                            if event['session_id'] == session and event['type'] in
                            {'permission_revoked', 'user_message', 'task_paused', 'task_resumed', 'task_started'}]
                assert controls == ['task_started', 'permission_revoked', 'user_message',
                                    'task_paused', 'task_resumed', 'task_started']
            if scenario == 'hook_matched':
                assert ('hook_context', hook) in received[1]
            if scenario in {'hook_matched', 'hook_attachment_matched'}:
                assert len(finished['replay_original_hook_message_ids']) == len(finished['replay_hook_message_ids']) == 1
        assert len(runtime.attempts(task)) == 2


    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        reply = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        if scenario == 'revoked_without_grant':
            assert reply.status_code == 409 and '已撤回' in reply.json()['detail']
            assert len(runtime.attempts(task)) == 1 and not received
            return
        assert reply.status_code == 202, reply.text
        if scenario == 'restart':
            assert reply.json()['task_status'] == 'paused'
            client.portal.call(service.shutdown)
        else:
            if scenario == 'shutdown_during_followup':
                client.portal.call(second_started.wait)
                client.portal.call(service.shutdown)
            check_finish(client)

    if scenario == 'restart':
        service = RuntimeService(runtime, Adapter)
        with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
            assert client.post(f'/runtime/tasks/{task}/recover').raise_for_status().json()['status'] == 'paused'
            assert received == []
            client.post(f'/runtime/tasks/{task}/resume').raise_for_status()
            check_finish(client)


@pytest.mark.parametrize('before_finish', [True, False])
@pytest.mark.parametrize('later_finish', [False, True])
def test_runtime_harness_recovery_bounds_context_evidence_to_replay_finish(tmp_path, before_finish, later_finish):
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    service = RuntimeService(runtime, lambda: pytest.fail('恢复复验记录不派发模型'))
    task, original = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    runtime.finish(task, original, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})
    runtime.create_retry(task, require_authorized=False)
    session = runtime.latest_session(task)
    replay = session['id']
    store.transition_runtime_repair(repair, 'cli_replay_running', {
        'stage': 'cli_replay_started', 'replay_task_id': task, 'replay_attempt_id': session['attempt_id'],
        **({'expected_turns': 1, 'snapshot_required': True} if later_finish else {}),
    })
    if before_finish:
        runtime.event(task, replay, 'context_summary_started', {})
    runtime.finish(task, replay, 'completed', reason='model_stop')
    first_finish = next(row for row in runtime.events(task) if row['type'] == 'session_finished'
                        and row['session_id'] == replay)
    if not before_finish:
        runtime.event(task, replay, 'context_summary_started', {})
    event = next(row for row in runtime.events(task) if row['type'] == 'context_summary_started')
    if later_finish:
        runtime.event(task, replay, 'session_finished', {'status': 'failed', 'reason': 'RuntimeError'})
    store.recover()
    result = store.get_repair(repair)
    finished = result['history'][-1]
    assert finished['replay_finish_event_id'] == first_finish['id']
    assert finished['task_status'] == 'completed'
    if before_finish:
        assert result['status'] == 'cli_replay_failed'
        assert finished['replay_diagnostic'] == 'replay_context_changed'
        assert finished['replay_context_events'] == [{'id': event['id'], 'type': event['type']}]
    else:
        assert result['status'] == 'cli_replay_passed'
        assert 'replay_context_events' not in finished


@pytest.mark.parametrize(('tool', 'fault'), [('write', None), ('write', 'read_digest'), ('write', 'same_turn'), ('write', 'same_turn_overlap'),
                                           ('edit', None),
                                           ('edit', 'missing_before'), ('edit', 'wrong_before'), ('edit', 'unknown')])
def test_runtime_harness_preflight_links_later_read_to_frozen_mutation(tmp_path, tool, fault):
    from personal_ai.domain.session import FILE_REFERENCE_HEADER
    from personal_ai.policy import PolicyReview

    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    path = tmp_path / 'output.md'
    task, session = runtime.create_submission('两轮文件交付', '写文件', system_messages=lambda _: ())
    permission = PermissionBroker('authorized', frozenset({f'artifact.{tool}', 'document.read'} if fault in {'same_turn', 'same_turn_overlap'} else {f'artifact.{tool}'}),
                                  datetime.now(timezone.utc) + timedelta(minutes=10),
                                  write_roots=frozenset({str(tmp_path)}))
    runtime.set_permission(task, permission, session_id=session, event_type='permission_authorized')
    runtime.event(task, session, 'task_started', {})
    model = runtime.start_model_call(task, session, 1)
    args = {'path': str(path), 'content': '前轮产物'}
    if tool == 'edit':
        path.write_text('编辑前')
        args = {'path': str(path), 'old_text': '编辑前', 'new_text': '前轮产物'}
    write = ToolCall('write-output', tool, args)
    decision = PolicyReview(writable_roots=(tmp_path,)).review(write, ToolRegistry().get(tool))
    assert decision.allowed
    write_id = runtime.record_tool_call(task, session, write, status='dispatched', side_effect='filesystem',
                                        edit_preview=decision.edit_preview, edit_snapshot=decision.edit_snapshot,
                                        model_call_id=model)
    path.write_text('前轮产物')
    runtime.finish_tool_call(write_id, status='ok', side_effect='filesystem')
    if fault in {'same_turn', 'same_turn_overlap'}:
        read_id = runtime.record_tool_call(task, session, ToolCall('same-read', 'read', {'path': str(path)}),
                                           status='dispatched', model_call_id=model)
        runtime.finish_tool_call(read_id, status='ok', native_read_path=str(path),
                                 content=json.dumps({'summary': path.read_text()}))
        runtime.finish_model_call(model, status='completed')
        runtime.finish(task, session, 'completed', reason='model_stop')
        runtime.append_followup(task, '确认正文', max_turns=2)
        runtime.event(task, session, 'task_started', {})
        runtime.finish(task, session, 'failed', reason='RuntimeError')
        if fault == 'same_turn':
            assert store.check_runtime_repair_replay_turns(task) == (('确认正文', None),)
        else:
            with store.session() as db:
                db.execute('UPDATE runtime_tool_calls SET created_at=(SELECT finished_at FROM runtime_tool_calls WHERE id=?) WHERE id=?',
                           (write_id, read_id))
            with pytest.raises(StateConflict, match='产物读取记录'):
                store.check_runtime_repair_replay_turns(task)
        return
    runtime.finish_model_call(model, status='completed')
    runtime.finish(task, session, 'completed', reason='model_stop')
    permission.capabilities |= {'document.read'}
    permission.read_files = frozenset({str(path)})
    followup = '读文件'
    runtime.append_followup(task, followup + FILE_REFERENCE_HEADER + f'\n- {path}',
                            max_turns=2, permission=permission, input_text=followup)
    runtime.event(task, session, 'task_started', {})
    model = runtime.start_model_call(task, session, 2)
    read = ToolCall('read-output', 'read', {'path': str(path)})
    read_id = runtime.record_tool_call(task, session, read, status='dispatched', model_call_id=model)
    runtime.finish_tool_call(read_id, status='ok', native_read_path=str(path),
                             content=json.dumps({'summary': path.read_text()}))
    runtime.finish_model_call(model, status='completed')
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    if fault is None:
        assert store.check_runtime_repair_replay_turns(task) == ((followup + FILE_REFERENCE_HEADER + f'\n- {path}', followup),)
        return
    with store.session() as db:
        if fault == 'read_digest':
            db.execute('UPDATE runtime_read_evidence SET sha256=? WHERE tool_record_id=?', ('changed', read_id))
        elif fault == 'missing_before':
            db.execute('DELETE FROM runtime_edit_snapshots')
        elif fault == 'wrong_before':
            db.execute('UPDATE runtime_edit_snapshots SET original=?', (b'changed',))
        elif fault == 'unknown':
            db.execute("UPDATE runtime_tool_calls SET status='unknown' WHERE id=?", (write_id,))
    with pytest.raises(StateConflict, match='需逐轮回放') as conflict:
        store.check_runtime_repair_replay_turns(task)
    assert 'permission_authorized' in str(conflict.value)
    assert f'工具记录 {write_id}（{tool}）' in str(conflict.value)
    if fault == 'read_digest':
        assert f'产物读取记录 {read_id} 与原写入证据冲突' in str(conflict.value)


@pytest.mark.parametrize('scenario', ['different_turn', 'same_turn', 'changed_digest', 'original_overlap', 'replay_overlap',
                                     'before_and_after', 'after_only', 'after_overlap'])
def test_runtime_harness_replays_pre_edit_read_after_original_file_moves(tmp_path, scenario):
    from personal_ai.policy import PolicyReview

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    path = tmp_path / 'result.md'
    path.write_text('编辑前')
    task, session = runtime.create_submission('读取后修改', '读取', system_messages=lambda _: (), start_paused=True,
                                              tool_call_limit=6, model_call_limit=2)
    permission = PermissionBroker('authorized', frozenset({'document.read', 'artifact.edit'}),
                                  datetime.now(timezone.utc) + timedelta(minutes=10),
                                  read_files=frozenset({str(path)}), write_roots=frozenset({str(tmp_path)}))
    runtime.set_permission(task, permission, session_id=session, event_type='permission_authorized')
    runtime.event(task, session, 'task_started', {})
    model = runtime.start_model_call(task, session, 1)
    if scenario != 'after_only':
        read = runtime.record_tool_call(task, session, ToolCall('read', 'read', {'path': str(path)}),
                                        status='dispatched', model_call_id=model)
        runtime.finish_tool_call(read, status='ok', native_read_path=str(path), content=json.dumps({'summary': '编辑前'}))
    same_turn = scenario not in {'different_turn', 'changed_digest'}
    has_after = scenario in {'before_and_after', 'after_only', 'after_overlap'}
    if not same_turn:
        runtime.finish_model_call(model, status='completed')
        runtime.finish(task, session, 'completed', reason='model_stop')
        runtime.append_followup(task, '修改文件', max_turns=2)
        runtime.event(task, session, 'task_started', {})
        model = runtime.start_model_call(task, session, 2)
    edit = ToolCall('edit', 'edit', {'path': str(path), 'old_text': '编辑前', 'new_text': '编辑后'})
    decision = PolicyReview(writable_roots=(tmp_path,)).review(edit, ToolRegistry().get('edit'))
    record = runtime.record_tool_call(task, session, edit, status='dispatched', side_effect='filesystem',
                                      edit_preview=decision.edit_preview, edit_snapshot=decision.edit_snapshot,
                                      model_call_id=model)
    path.write_text('编辑后')
    runtime.finish_tool_call(record, status='ok', side_effect='filesystem')
    if has_after:
        after = runtime.record_tool_call(task, session, ToolCall('after', 'read', {'path': str(path)}),
                                         status='dispatched', model_call_id=model)
        runtime.finish_tool_call(after, status='ok', native_read_path=str(path), content=json.dumps({'summary': '编辑后'}))
    runtime.finish_model_call(model, status='completed')
    if same_turn:
        runtime.finish(task, session, 'completed', reason='model_stop')
        runtime.append_followup(task, '直接答复', max_turns=2)
        runtime.event(task, session, 'task_started', {})
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    path.rename(tmp_path / 'archived.md')
    if scenario in {'changed_digest', 'original_overlap', 'after_overlap'}:
        with store.session() as db:
            if scenario == 'changed_digest':
                db.execute('UPDATE runtime_read_evidence SET sha256=? WHERE tool_record_id=?', ('changed', read))
            elif scenario == 'after_overlap':
                db.execute('UPDATE runtime_tool_calls SET created_at=(SELECT finished_at FROM runtime_tool_calls WHERE id=?) WHERE id=?',
                           (record, after))
            else:
                db.execute('UPDATE runtime_tool_calls SET finished_at=(SELECT created_at FROM runtime_tool_calls WHERE id=?) WHERE id=?',
                           (record, read))
        with pytest.raises(StateConflict, match='原任务包含多轮'):
            store.check_runtime_repair_replay_turns(task)
        return

    service = RuntimeService(runtime, lambda: None, permission_factory=PermissionBroker,
                             policy_factory=lambda: PolicyReview(allowed_roots=(tmp_path,), writable_roots=(tmp_path,)))
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 202, response.text
        assert response.json()['task_status'] == 'paused'
        replay_session = runtime.latest_session(task)['id']
        with store.session() as db:
            digests, writes, frozen, edits = store.runtime_replay_round_files(db, task, replay_session)
        expected = set() if scenario == 'after_only' else {sha256('编辑前'.encode()).hexdigest()}
        if has_after:
            expected.add(sha256('编辑后'.encode()).hexdigest())
        assert digests == {path: expected}
        assert frozen == {path: '编辑前'.encode()}
        assert not writes and not path.exists()
        assert bool(edits) == same_turn
        if scenario == 'replay_overlap':
            model = runtime.start_model_call(task, replay_session, 1)
            mutation = runtime.record_tool_call(task, replay_session, edit, status='dispatched', side_effect='filesystem',
                                                edit_preview=decision.edit_preview, edit_snapshot=decision.edit_snapshot,
                                                model_call_id=model)
            runtime.finish_tool_call(mutation, status='ok', side_effect='filesystem', replay_file_path=str(tmp_path / 'archived.md'))
            late = runtime.record_tool_call(task, replay_session, ToolCall('late', 'read', {'path': str(path)}),
                                            status='dispatched', model_call_id=model)
            before = tmp_path / 'before.md'
            before.write_text('编辑前')
            runtime.finish_tool_call(late, status='ok', native_read_path=str(path), replay_file_path=str(before),
                                     content=json.dumps({'summary': '编辑前'}))
            runtime.finish_model_call(model, status='completed')
            with store.session() as db:
                snapshot = store.runtime_replay_snapshot(db, task, replay_session, 'completed')
            assert snapshot['replay_read_diagnostic'] == 'replay_read_evidence_changed'
            assert snapshot['replay_changed_read_call_ids'] == [late]


@pytest.mark.parametrize('scenario', ['matched', 'plain_scoped', 'wrong_round', 'insufficient_budget', 'reference', 'unverified_reference',
                                      'directory', 'legacy_directory', 'changed_directory', 'narrow_directory',
                                      'paused_directory_change', 'mid_replay_directory_change', 'read_and_hook_changed',
                                      'write_and_pause', 'revocation_then_read'])
def test_runtime_harness_multiturn_read_evidence_is_bound_to_input_round(tmp_path, scenario):
    from personal_ai.policy import PolicyReview

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    paused = scenario == 'paused_directory_change'
    task, original = runtime.create_submission('读两轮', '读首轮', system_messages=lambda _: (),
                                              model_call_limit=2, start_paused=paused,
                                              tool_call_limit=3 if scenario == 'insufficient_budget' else 4)
    directory = 'directory' in scenario
    references = directory or scenario in {'reference', 'unverified_reference'}
    scoped = references or scenario == 'plain_scoped'
    matching_reads = scoped and scenario != 'unverified_reference'
    materials = tmp_path / 'materials'
    materials.mkdir()
    extra_source = materials / 'not-used.md'
    extra_source.write_text('未读取的合成材料')
    source = str(tmp_path / 'first.md')
    second_source = str((materials if directory else tmp_path) / 'second.md') if scoped or scenario == 'wrong_round' else source
    for path in {source, second_source}:
        Path(path).write_text('合成材料')
    original_digest = sha256(Path(source).read_bytes()).hexdigest()
    broker = PermissionBroker('authorized', frozenset({'document.read'}),
                              datetime.now(timezone.utc) + timedelta(minutes=10),
                              read_files=frozenset({source, second_source}))

    def read(session_id, call_id, digest, label, *, path=source):
        tool_id = runtime.record_tool_call(task, session_id, ToolCall(label, 'read', {'path': path}),
                                           status='dispatched', model_call_id=call_id)
        runtime.finish_tool_call(tool_id, status='ok')
        with store.session() as db:
            db.execute('INSERT INTO runtime_read_evidence VALUES (?,?,?)', (tool_id, path, digest))
        return tool_id

    if paused:
        assert runtime.resume(task, original)
    runtime.event(task, original, 'task_started', {})
    call = runtime.start_model_call(task, original, 1)
    first_read = read(original, call, original_digest, 'original-1')
    if scenario == 'write_and_pause':
        write = runtime.record_tool_call(task, original, ToolCall('prior-write', 'write', {}),
                                         status='ok', side_effect='filesystem', model_call_id=call)
    if scenario == 'read_and_hook_changed':
        runtime.append_hook_context(original, '原工具批次上下文', ())
    runtime.finish_model_call(call, status='completed')
    runtime.finish(task, original, 'completed', reason='model_stop')
    if scenario == 'revocation_then_read':
        broker.revoke()
        runtime.set_permission(task, broker, session_id=original, event_type='permission_revoked')
    if references:
        from personal_ai.domain.session import FILE_REFERENCE_HEADER

        entries = ()
        if directory:
            from personal_ai.domain.session import directory_reference_preview

            preview = directory_reference_preview(materials)
            prompt = '再读一次' + FILE_REFERENCE_HEADER + f'\n- {materials}\n{preview}'
            if scenario != 'legacy_directory':
                entries = [(str(materials), preview)]
            if scenario != 'narrow_directory':
                broker.read_roots = frozenset({str(materials)})
        else:
            ref_path = second_source if matching_reads else str(tmp_path / 'unverified.md')
            prompt = '再读一次' + FILE_REFERENCE_HEADER + '\n- ' + ref_path
        runtime.append_followup(task, prompt, max_turns=2, permission=broker, input_text='再读一次',
                                reference_entries=entries)
    else:
        prompt = '再读一次'
        runtime.append_followup(task, prompt, max_turns=2)
    if scenario == 'plain_scoped':
        runtime.set_permission(task, broker, session_id=original)
    if scenario == 'write_and_pause':
        runtime.event(task, original, 'task_paused', {})
    runtime.event(task, original, 'task_started', {})
    call = runtime.start_model_call(task, original, 2)
    read(original, call, original_digest, 'original-2', path=second_source)
    if scenario == 'write_and_pause':
        edit = runtime.record_tool_call(task, original, ToolCall('prior-edit', 'edit', {}),
                                        status='ok', side_effect='filesystem', model_call_id=call)
    runtime.finish_model_call(call, status='completed')
    runtime.finish(task, original, 'failed', reason='RuntimeError')
    adapter_turns = []

    class Adapter:
        def bind_runtime(self, **kwargs):
            self.policy = kwargs['policy']

        async def send(self, messages, tools):
            adapter_turns.append(messages[-1].content)
            if matching_reads:
                expected = source if len(adapter_turns) == 1 else second_source
                wrong = second_source if len(adapter_turns) == 1 else source
                binding = ToolRegistry().get('read')
                assert self.policy.review(ToolCall('expected', 'read', {'path': expected}), binding).allowed
                assert self.policy.review(ToolCall('wrong', 'read', {'path': wrong}), binding).reason == 'outside_replay_read_scope'
                if scenario == 'plain_scoped':
                    path = Path(expected)
                    path.write_text('材料已经变化')
                    assert self.policy.review(ToolCall('changed', 'read', {'path': expected}), binding).reason == 'replay_read_evidence_changed'
                    path.write_text('合成材料')
                    digests = self.policy.replay_read_digests[path]
                    digests.add('conflicting-digest')
                    assert self.policy.review(ToolCall('ambiguous', 'read', {'path': expected}), binding).reason == 'replay_read_evidence_ambiguous'
                    digests.remove('conflicting-digest')
                if directory:
                    assert self.policy.review(ToolCall('extra', 'read', {'path': str(extra_source)}), binding).reason == 'outside_replay_read_scope'
            if matching_reads or scenario in {'matched', 'wrong_round', 'read_and_hook_changed'}:
                latest = runtime.model_calls(task)[-1]
                use_second_file = scenario == 'wrong_round' or (matching_reads and len(adapter_turns) == 2)
                digest = 'changed-digest' if scenario == 'read_and_hook_changed' else original_digest
                read(latest['session_id'], latest['id'], digest, f'replay-{len(adapter_turns)}',
                     path=second_source if use_second_file else source)
                if scenario == 'read_and_hook_changed':
                    runtime.append_hook_context(latest['session_id'], '复验工具批次上下文', ())
            if scenario == 'mid_replay_directory_change' and len(adapter_turns) == 1:
                (materials / 'added.md').touch()
            return ModelTurn(text='读取结果')

    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker if scoped else None,
                             policy_factory=(lambda: PolicyReview(allowed_roots=(tmp_path,))) if scoped else None)
    repair_id = service.handoff_repair(task)['repair_id']
    if scenario in {'unverified_reference', 'write_and_pause', 'revocation_then_read'}:
        before = store.get_repair(repair_id), runtime.call_trace(task)
        with pytest.raises(StateConflict, match='需逐轮回放') as conflict:
            store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
        if scenario == 'write_and_pause':
            assert 'task_paused' in str(conflict.value)
            assert f'工具记录 {write}（write），原写入证据不足（输入轮次 1）' in str(conflict.value)
            assert f'工具记录 {edit}（edit），原写入证据不足（输入轮次 2）' in str(conflict.value)
        elif scenario == 'revocation_then_read':
            assert 'permission_revoked' in str(conflict.value)
        assert (store.get_repair(repair_id), runtime.call_trace(task)) == before
        return
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    if scenario == 'changed_directory':
        (materials / 'added.md').touch()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        reply = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        if scenario in {'changed_directory', 'narrow_directory'}:
            assert reply.status_code == 409
            assert '目录预览' in reply.json()['detail']
            assert adapter_turns == [] and len(runtime.attempts(task)) == 1
            return
        if scenario == 'insufficient_budget':
            assert reply.status_code == 409 and '至少需要 2 次' in reply.json()['detail']
            assert adapter_turns == []
            return
        assert reply.status_code == 202, reply.text
        if paused:
            assert reply.json()['task_status'] == 'paused'
            (materials / 'added.md').touch()
            resume = client.post(f'/runtime/tasks/{task}/resume')
            assert resume.status_code == 409 and '目录预览已变化' in resume.json()['detail']
            assert not adapter_turns
            return
        for _ in range(30):
            repair = store.get_repair(repair_id)
            if repair['status'] != 'cli_replay_running':
                break
            sleep(0.02)
        if scenario == 'mid_replay_directory_change':
            assert adapter_turns == ['读首轮']
            assert repair['status'] == 'cli_replay_failed'
            assert repair['history'][-1]['replay_diagnostic'] == 'replay_prerequisite_changed'
            assert '目录预览已变化' in repair['history'][-1]['replay_block_reason']
        elif matching_reads or scenario == 'matched':
            assert adapter_turns == ['读首轮', prompt]
            assert repair['status'] == 'cli_replay_passed'
        elif scenario == 'read_and_hook_changed':
            assert adapter_turns == ['读首轮']
            assert repair['status'] == 'cli_replay_failed'
            finished = repair['history'][-1]
            assert finished['replay_diagnostic'] == 'replay_hook_context_changed'
            for record in (finished, next(x for x in client.get('/attention').raise_for_status().json()
                                          if x.get('repair_id') == repair_id)):
                assert record['replay_read_diagnostic'] == 'replay_read_evidence_changed'
                assert record['replay_hook_diagnostic'] == 'replay_hook_context_changed'
        else:
            assert adapter_turns == ['读首轮']
            assert repair['status'] == 'cli_replay_failed'
            assert repair['history'][-1]['replay_missing_original_read_call_ids'] == [first_read]
            assert repair['history'][-1]['replay_diagnostic'] == 'replay_read_evidence_changed'


@pytest.mark.parametrize('case', ['legacy_changed', 'empty_changed', 'narrowed_scope', 'paused_changed', 'unchanged'])
def test_harness_replay_checks_initial_directory_before_model_dispatch(tmp_path, case):
    from personal_ai.domain.session import FILE_REFERENCE_HEADER, directory_reference_preview

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    directory = tmp_path / 'material'
    directory.mkdir()
    file = directory / 'report.md'
    if case != 'empty_changed':
        file.write_text('合成材料')
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    paused = case == 'paused_changed'
    preview = directory_reference_preview(directory)
    prompt = '查看材料' + FILE_REFERENCE_HEADER + f'\n- {directory}'
    if preview:
        prompt += '\n' + preview
    task, session = runtime.create_submission(
        '查看材料', prompt, input_text='查看材料', system_messages=lambda _: (), start_paused=paused,
        reference_entries=() if case == 'legacy_changed' else [(str(directory), preview)],
        permission=PermissionBroker('authorized', frozenset({'document.read'}),
                                    datetime.now(timezone.utc) + timedelta(minutes=5),
                                    read_files=frozenset({str(file)}) if case == 'narrowed_scope' else None,
                                    read_roots=frozenset() if case == 'narrowed_scope' else frozenset({str(directory)})),
    )
    if paused:
        assert runtime.resume(task, session)
    runtime.event(task, session, 'task_started', {})
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    seen = []

    class Adapter:
        async def send(self, messages, tools):
            seen.append(messages[-1].content)
            return ModelTurn(text='已核对材料')

    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker)
    repair_id = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    if case in {'legacy_changed', 'empty_changed'}:
        (directory / 'new.md').touch()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        reply = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        if paused:
            assert reply.raise_for_status().json()['task_status'] == 'paused'
            (directory / 'new.md').touch()
            reply = client.post(f'/runtime/tasks/{task}/resume')
        if case != 'unchanged':
            assert reply.status_code == 409
            assert '目录预览' in reply.json()['detail']
            assert not seen and runtime.model_calls(task) == []
            assert len(runtime.attempts(task)) == (2 if paused else 1)
            return
        assert reply.status_code == 202, reply.text
        deadline = monotonic() + 3
        while store.get_repair(repair_id)['status'] == 'cli_replay_running' and monotonic() < deadline:
            sleep(0.02)
        assert store.get_repair(repair_id)['status'] == 'cli_replay_passed'
        assert seen == [prompt]


def test_runtime_harness_replay_waits_for_new_service_process(tmp_path, monkeypatch):
    monkeypatch.setattr('personal_ai.interfaces.http.api._SERVICE_PROCESS_ID', 'applying-process', raising=False)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id = runtime.create_task('原任务')
    repair_id = store.handoff_runtime_repair(task_id, {
        'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness', 'evidence': {},
    })
    store.transition_runtime_repair(repair_id, 'applied', {
        'stage': 'applied', 'service_process_id': 'applying-process',
    })
    from unittest.mock import AsyncMock

    service = RuntimeService(runtime, lambda: None)
    retry = AsyncMock()
    monkeypatch.setattr(service, 'retry', retry)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        response = client.post(f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        assert '重启' in response.json()['detail']
        retry.assert_not_awaited()
        assert store.get_repair(repair_id)['status'] == 'applied'
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert '重启' in notice['action']


def test_runtime_harness_cli_replay_checks_frozen_model_before_creating_attempt(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission(
        '原任务', '原目标', system_messages=lambda _: (), model_selection={'alias': 'old-model'},
    )
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = RuntimeService(runtime, lambda: None).handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied', 'service_process_id': 'previous-process'})
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        before = store.get_repair(repair), runtime.task(task), runtime.attempts(task), runtime.events(task)
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        assert '冻结的模型配置已变化' in response.json()['detail']
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        assert notice['missing'] == response.json()['detail']
        assert 'runtime-replay-applied' not in notice['action']
        assert (store.get_repair(repair), runtime.task(task), runtime.attempts(task), runtime.events(task)) == before
        assert runtime.model_calls(task) == []


@pytest.mark.parametrize(('permission', 'message'), [('expired', '已过期'), ('revoked', '已撤回')])
def test_runtime_harness_cli_replay_reports_original_permission_block(tmp_path, permission, message):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    service = RuntimeService(runtime, lambda: pytest.fail('授权无效时不应派发'), permission_factory=PermissionBroker)
    task, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    expiry = datetime.now(timezone.utc) - timedelta(seconds=1)
    runtime.set_permission(task, PermissionBroker('authorized' if permission == 'expired' else 'revoked',
                                                  expires_at=expiry))
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied', 'service_process_id': 'previous-process'})

    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        before = store.get_repair(repair), runtime.attempts(task), runtime.events(task)
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        assert message in response.json()['detail']
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        assert notice['missing'] == response.json()['detail']
        assert 'runtime-replay-applied' not in notice['action']
        assert (store.get_repair(repair), runtime.attempts(task), runtime.events(task)) == before
        assert runtime.model_calls(task) == []


@pytest.mark.parametrize('narrow_during_retry', [False, True])
def test_harness_replay_requires_original_read_scope(tmp_path, monkeypatch, narrow_during_retry):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    original_file = tmp_path / 'original.md'
    other_file = tmp_path / 'other.md'
    for file in (original_file, other_file):
        file.write_text('材料')
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    service = RuntimeService(runtime, lambda: None, permission_factory=PermissionBroker)
    task, session = runtime.create_submission('原任务', '原目标', system_messages=lambda _: ())
    record = runtime.record_tool_call(task, session, ToolCall('original-read', 'read'), status='dispatched')
    runtime.finish_tool_call(record, status='ok')
    with store.session() as db:
        db.execute('INSERT INTO runtime_read_evidence VALUES (?,?,?)', (record, str(original_file), 'digest'))
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    repair = service.handoff_repair(task)['repair_id']
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})

    def authorize(file):
        runtime.set_permission(task, PermissionBroker('authorized', frozenset({'document.read'}),
                               datetime.now(timezone.utc) + timedelta(minutes=5), read_files=frozenset({str(file)})))

    if narrow_during_retry:
        authorize(original_file)
        create_retry = runtime.create_retry

        def retry_after_scope_change(*args, **kwargs):
            authorize(other_file)
            return create_retry(*args, **kwargs)

        monkeypatch.setattr(runtime, 'create_retry', retry_after_scope_change)
    else:
        authorize(other_file)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH) as client:
        before = store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)
        notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('repair_id') == repair]
        response = client.post(f'/runtime/repairs/{repair}/cli-replay', json={'allow_cli_replay': True})
        assert response.status_code == 409
        detail = response.json()['detail']
        assert '当前授权无法读取原材料' in detail and str(original_file) not in detail
        assert (store.get_repair(repair), runtime.attempts(task), runtime.call_trace(task)) == before
        if not narrow_during_retry:
            assert notice['missing'] == detail
            assert 'runtime-replay-applied' not in notice['action']


@pytest.mark.parametrize(('source', 'fail_record', 'followup'), [
    ('approved', False, False), ('changed', False, False), (None, False, False), ('approved', True, False),
    ('approved', False, True), ('approved', False, 'later_failure'), ('approved', False, 'shutdown'), ('approved', False, 'legacy'),
    ('approved', False, 'commit_busy'), ('approved', False, 'evidence_busy'),
    ('approved', False, 'missing_finish'), ('approved', False, 'origin_changed'),
    ('approved', False, 'context_unchanged'), ('approved', False, 'context_changed'),
    ('approved', False, 'input_same'), ('approved', False, 'input_changed'),
    ('approved', False, 'input_changed_on_shutdown'),
    ('approved', False, 'input_denied'), ('approved', False, 'input_unverified'),
    ('approved', False, 'input_skipped_on_shutdown'),
    ('approved', False, 'same_process'), ('changed', False, 'same_process'),
])
def test_runtime_harness_cli_replay_binds_trace_to_approved_source(tmp_path, monkeypatch, source, fail_record, followup):
    from dataclasses import replace

    from personal_ai.application import harness_repair

    monkeypatch.setattr(harness_repair, '__file__', str(tmp_path / 'src/personal_ai/application/harness_repair.py'))
    target = 'src/personal_ai/application/repair_service.py'
    path = tmp_path / target
    path.parent.mkdir(parents=True)
    if source is not None:
        path.write_text(source)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id, session_id = runtime.create_submission('原任务', '请求', system_messages=lambda _: ())
    original_call = runtime.start_model_call(task_id, session_id, 1)
    runtime.finish_model_call(original_call, status='failed', stop_reason='model_timeout')

    def record_read(session, call, digest, *, denied=False):
        record = runtime.record_tool_call(task_id, session, ToolCall('read-material', 'read'),
                                          status='dispatched', model_call_id=call)
        runtime.finish_tool_call(record, status='denied' if denied else 'ok',
                                 reason='tool_budget_exhausted' if denied else None)
        if digest is not None:
            with store.session() as db:
                db.execute('INSERT INTO runtime_read_evidence VALUES (?,?,?)',
                           (record, '/private/material.md', digest))
        return record

    changed = followup in {'input_changed', 'input_changed_on_shutdown'}
    missing = followup in {'input_denied', 'input_unverified', 'input_skipped_on_shutdown'}
    has_input = changed or missing or followup == 'input_same'
    replay_reads_input = has_input and followup != 'input_skipped_on_shutdown'
    original_digest = sha256(b'original input').hexdigest()
    if has_input:
        original_read = record_read(session_id, original_call, original_digest)
    runtime.finish(task_id, session_id, 'failed', reason='RuntimeError')
    repair_id = store.handoff_runtime_repair(task_id, {
        'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness',
        'evidence': {'attempt_ids': [runtime.session(session_id)['attempt_id']]},
    })
    if followup in {'context_unchanged', 'context_changed'}:
        context_path = path.with_name('context.py')
        context_path.write_text('reviewed context')
        store.record_repair_attempt(repair_id, {'stage': 'source_context', 'sources': [
            {'target': target, 'sha256': sha256(b'original target').hexdigest()},
            {'target': str(context_path.relative_to(tmp_path)), 'sha256': sha256(b'reviewed context').hexdigest()},
        ]})
    if followup == 'same_process':
        monkeypatch.setattr('personal_ai.interfaces.http.api._SERVICE_PROCESS_ID', 'previous-process')
    store.transition_runtime_repair(repair_id, 'applied', {
        'stage': 'applied', 'service_process_id': 'previous-process', 'target': target,
        'after_digest': sha256(b'approved').hexdigest(),
    })
    if followup == 'context_changed':
        context_path.write_text('changed context')

    if followup == 'origin_changed':
        runtime.finish(task_id, session_id, 'failed', reason='provider_connection')

    class Adapter:
        async def send(self, messages, tools):
            repair = store.get_repair(repair_id)
            assert repair['status'] == 'cli_replay_running'
            assert repair['history'][-1]['replay_attempt_id'] == runtime.attempts(task_id)[-1]['id']
            if replay_reads_input:
                replay_call = runtime.model_calls(task_id)[-1]
                digest = sha256(b'changed input').hexdigest() if changed else original_digest
                record_read(replay_call['session_id'], replay_call['id'], None if missing else digest,
                            denied=followup == 'input_denied')
            return ModelTurn(text='复验产物')

    class ReplayService(RuntimeService):
        async def wait(self, task_id):
            result = await super().wait(task_id)
            if followup == 'missing_finish':
                with store.session() as db:
                    db.execute("DELETE FROM runtime_events WHERE task_id=? AND type='session_finished' "
                               "AND session_id!=?", (task_id, session_id))
            if followup in {'shutdown', 'input_changed_on_shutdown', 'input_skipped_on_shutdown'}:
                await asyncio.Event().wait()
            if followup is True or followup == 'later_failure':
                session = runtime.append_followup(task_id, '复验完成后的追问', max_turns=8)
                call_id = runtime.start_model_call(task_id, session, 2)
                if followup == 'later_failure':
                    runtime.finish_model_call(call_id, status='failed', stop_reason='model_timeout')
                    runtime.finish(task_id, session, 'failed', reason='model_timeout')
                    return replace(result, status='failed', text=None, reason='model_timeout')
                runtime.finish_model_call(call_id, status='completed', stop_reason='model_stop')
                runtime.complete_reply(task_id, session, '追问回复', turn_detail={})
            return result

    if followup == 'legacy':
        monkeypatch.setattr(Store, 'runtime_replay_snapshot', staticmethod(lambda db, task_id, session_id, status: None))
    terminal_writes = []
    if followup == 'commit_busy':
        transition = Store.transition_runtime_repair

        def transition_with_busy(store, repair_id, status, record, *, db=None):
            if status == 'cli_replay_passed' and db is None:
                terminal_writes.append(record)
                if len(terminal_writes) == 1:
                    error = OperationalError('database is locked')
                    error.sqlite_errorcode = SQLITE_BUSY
                    raise error
            return transition(store, repair_id, status, record, db=db)

        monkeypatch.setattr(Store, 'transition_runtime_repair', transition_with_busy)
    evidence_reads = []
    if followup == 'evidence_busy':
        read_finish = Store.runtime_replay_finish

        def read_finish_with_busy(db, task_id, attempt_id, *, expected_turns=None):
            evidence_reads.append(attempt_id)
            if len(evidence_reads) == 1:
                error = OperationalError('database is locked')
                error.sqlite_errorcode = SQLITE_BUSY
                raise error
            return read_finish(db, task_id, attempt_id, expected_turns=expected_turns)

        monkeypatch.setattr(Store, 'runtime_replay_finish', staticmethod(read_finish_with_busy))
    service = ReplayService(runtime, Adapter)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service), headers=AUTH,
                    raise_server_exceptions=False) as client:
        route = f'/runtime/repairs/{repair_id}/cli-replay'
        if fail_record:
            with store.session() as db:
                db.execute('''CREATE TRIGGER reject_replay BEFORE UPDATE ON repair_runs
                    WHEN NEW.status = 'cli_replay_running'
                    BEGIN SELECT RAISE(ABORT, 'test replay write failure'); END''')
            assert client.post(route, json={'allow_cli_replay': True}).status_code == 500
            assert store.get_repair(repair_id)['status'] == 'applied'
            assert runtime.task(task_id)['status'] == 'failed'
            assert len(runtime.attempts(task_id)) == len(runtime.call_trace(task_id)['model_calls']) == 1
            with store.session() as db:
                db.execute('DROP TRIGGER reject_replay')
        before = store.get_repair(repair_id), runtime.attempts(task_id), runtime.call_trace(task_id)
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert notice['type'] == 'runtime_cli_replay'
        assert (store.get_repair(repair_id), runtime.attempts(task_id), runtime.call_trace(task_id)) == before
        response = client.post(route, json={'allow_cli_replay': True})
        if source != 'approved' or followup in {'context_changed', 'same_process', 'origin_changed'}:
            assert response.status_code == 409
            expected = {'context_changed': '源码材料', 'same_process': '重启服务', 'origin_changed': '失败轮次已变化'}.get(followup, '目标文件')
            assert expected in response.json()['detail']
            assert response.json()['detail'] in notice['missing']
            assert 'runtime-replay-applied' not in notice['action']
            assert f'repair {repair_id}' in notice['action']
            assert store.get_repair(repair_id)['status'] == 'applied'
            assert len(runtime.attempts(task_id)) == len(runtime.call_trace(task_id)['model_calls']) == 1
            return
        assert response.status_code == 202
        assert f'runtime-replay-applied {repair_id} --allow-cli-replay' in notice['action']
        deadline = monotonic() + 2
        if followup in {'shutdown', 'input_changed_on_shutdown', 'input_skipped_on_shutdown'}:
            while runtime.task(task_id)['status'] != 'completed' and monotonic() < deadline:
                sleep(0.01)
            assert runtime.task(task_id)['status'] == 'completed'
            assert store.get_repair(repair_id)['status'] == 'cli_replay_running'
        else:
            while store.get_repair(repair_id)['status'] == 'cli_replay_running' and monotonic() < deadline:
                sleep(0.01)
            if followup in {'commit_busy', 'evidence_busy'}:
                assert store.get_repair(repair_id)['status'] == 'cli_replay_passed'
            if followup == 'missing_finish':
                notice, = [item for item in client.get('/attention').raise_for_status().json()
                           if item.get('repair_id') == repair_id]
                assert notice['type'] == 'runtime_cli_replay_failed'
                assert notice['replay_diagnostic'] == 'replay_finish_missing'
    repair = store.get_repair(repair_id)
    if followup == 'missing_finish':
        evidence = repair['history'][-1]
        assert repair['status'] == 'cli_replay_failed'
        assert evidence['task_status'] == 'completed'
        assert evidence['evidence_status'] == 'partial'
        assert evidence['replay_diagnostic'] == 'replay_finish_missing'
        assert 'replay_finish_event_id' not in evidence
        return
    expected_status = 'cli_replay_failed' if changed or missing or followup == 'legacy' else 'cli_replay_passed'
    assert repair['status'] == expected_status
    original, replay = runtime.attempts(task_id)
    first_call, replay_call, *later_calls = runtime.call_trace(task_id)['model_calls']
    artifact, *later_artifacts = runtime.artifacts(task_id)
    assert len(later_calls) == int(followup is True or followup == 'later_failure')
    assert len(later_artifacts) == int(followup is True)
    evidence = repair['history'][-1]
    if followup == 'commit_busy':
        assert terminal_writes == [evidence, evidence]
    if followup == 'evidence_busy':
        assert evidence_reads == [replay['id'], replay['id']]
    assert evidence['task_status'] == 'completed' and evidence['reason'] == 'model_stop'
    assert first_call['id'] == original_call and first_call['attempt_id'] == original['id']
    assert replay_call['attempt_id'] == artifact['attempt_id'] == replay['id']
    assert evidence['replay_attempt_ids'] == [replay['id']]
    assert evidence['replay_artifact_ids'] == [artifact['id']]
    assert evidence['replay_finish_event_id'] > 0
    if followup == 'legacy':
        assert evidence['evidence_status'] == 'partial'
        assert evidence['replay_diagnostic'] == 'replay_snapshot_missing'
        assert 'replay_model_call_ids' not in evidence
        assert 'replay_tool_call_ids' not in evidence
    else:
        assert evidence['evidence_status'] == 'complete'
        assert evidence['replay_model_call_ids'] == [replay_call['id']]
        replay_reads = [item['id'] for item in runtime.call_trace(task_id)['tool_calls']
                        if item['attempt_id'] == replay['id']]
        assert evidence['replay_tool_call_ids'] == replay_reads
        assert len(replay_reads) == int(replay_reads_input)
        if changed:
            assert evidence['replay_diagnostic'] == 'replay_read_evidence_changed'
            assert evidence['replay_changed_read_call_ids'] == replay_reads
            assert original_read not in replay_reads
            assert '/private/material.md' not in json.dumps(evidence)
        elif missing:
            assert evidence['replay_diagnostic'] == 'replay_read_evidence_missing'
            assert evidence['replay_missing_original_read_call_ids'] == [original_read]
            assert '/private/material.md' not in json.dumps(evidence)
        else:
            assert 'replay_diagnostic' not in evidence


@pytest.mark.parametrize('outcome', ['cli_replay_passed', 'cli_replay_failed', 'rolled_back', 'applied'])
@pytest.mark.parametrize('attempt_id', [None, 8])
def test_runtime_harness_repair_detail_explains_replay_evidence_scope(tmp_path, outcome, attempt_id):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task = runtime.create_task('原任务')
    repair_id = store.handoff_runtime_repair(task, {
        'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness', 'evidence': {},
    })
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    if outcome != 'applied':
        store.transition_runtime_repair(repair_id, 'cli_replay_running', {'stage': 'cli_replay_started'})
        failed = outcome == 'cli_replay_failed'
        store.transition_runtime_repair(repair_id, 'cli_replay_failed' if failed else 'cli_replay_passed', {
            'stage': 'cli_replay_finished', 'task_status': 'failed' if failed else 'completed',
            'replay_task_id': task, 'replay_attempt_id': attempt_id,
        })
        if outcome == 'rolled_back':
            store.transition_runtime_repair(repair_id, 'rolled_back', {'stage': 'rolled_back'})
    app = create_app(tmp_path, inbox, 'test-token')
    with TestClient(app, headers=AUTH) as client:
        before = store.get_repair(repair_id)
        detail = client.get(f'/repairs/{repair_id}').raise_for_status().json()
        assert detail['status'] == outcome
        assert detail['history'] == before['history']
        if outcome == 'applied':
            assert 'replay_notice' not in detail
        else:
            assert '原故障及业务产物仍须按验收条件核对' in detail['replay_notice']
            if attempt_id is not None:
                assert f'runtime-trace {task} --attempt-id {attempt_id}' in detail['replay_notice']
            else:
                assert 'runtime-trace' not in detail['replay_notice']
        assert store.get_repair(repair_id) == before


@pytest.mark.parametrize('verdict,extra_output', [('pass', False), ('fail', False), ('fail', True)])
def test_harness_replay_records_manual_review_on_the_frozen_artifact(tmp_path, verdict, extra_output):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('原任务', '检查顺序', system_messages=lambda _: ())
    runtime.complete_reply(task, session, '首轮正文', turn_detail={})
    artifact, = runtime.artifacts(task)
    snapshot = runtime.record_artifact(task, session, kind='runtime_edit_snapshot', format='text/plain',
                                       content_ref='runtime-edit-snapshot://1')
    extra_ids = []
    if extra_output:
        extra = runtime.record_artifact(task, session, kind='file', format='text', content_ref='extra.txt')
        extra_ids.append(extra['id'])
    other_task, other_session = runtime.create_submission('另一任务', '另一材料', system_messages=lambda _: ())
    runtime.complete_reply(other_task, other_session, '另一份正文', turn_detail={})
    other_artifact, = runtime.artifacts(other_task)
    attempt = artifact['attempt_id']
    repair = store.handoff_runtime_repair(task, {
        'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness', 'evidence': {},
    })
    store.transition_runtime_repair(repair, 'applied', {'stage': 'applied'})
    review = {'attempt_id': attempt, 'artifact_id': artifact['id'], 'verdict': verdict, 'note': '逐行核对已完成'}
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        route = f'/runtime/repairs/{repair}/output-review'
        assert client.post(route, json=review).status_code == 401
        store.transition_runtime_repair(repair, 'cli_replay_running', {'stage': 'cli_replay_started'})
        assert client.post(route, headers=AUTH, json=review).status_code == 409
        store.transition_runtime_repair(repair, 'cli_replay_passed', {
            'stage': 'cli_replay_finished', 'task_status': 'completed', 'replay_task_id': task,
            'replay_attempt_id': attempt, 'replay_artifact_ids': [artifact['id'], snapshot['id'], *extra_ids],
        })
        assert client.post(route, headers=AUTH, json=review | {'attempt_id': attempt + 1}).status_code == 409
        assert client.post(route, headers=AUTH, json=review | {'artifact_id': other_artifact['id']}).status_code == 409
        assert client.post(route, headers=AUTH, json=review | {'note': '  '}).status_code == 422
        assert client.post(route, headers=AUTH, json=review | {'artifact_id': snapshot['id']}).status_code == 409
        before = store.get_repair(repair)
        pending = client.get(f'/repairs/{repair}', headers=AUTH).json()
        assert 'replay_output_reviews' not in pending
        assert '不影响使用的排版可接受' in pending['replay_notice']
        assert f'runtime-export {task} {artifact["id"]}' in pending['replay_notice']
        assert f'runtime-export {task} {snapshot["id"]} ' not in pending['replay_notice']
        assert (f'runtime-review-replay-output {repair} --attempt-id {attempt} --artifact-id {artifact["id"]}'
                in pending['replay_notice'])

        def output_attention():
            return [item for item in client.get('/attention', headers=AUTH).raise_for_status().json()
                    if item['type'] in ('runtime_cli_replay_output_pending', 'runtime_cli_replay_output_failed')]

        item, = output_attention()
        assert item['type'] == 'runtime_cli_replay_output_pending'
        assert (item['repair_id'], item['replay_task_id'], item['replay_attempt_id'], item['pending_artifact_ids']) == (
            repair, task, attempt, [artifact['id'], *extra_ids])
        assert f'repair {repair}' in item['action']
        assert store.get_repair(repair) == before

        result = client.post(route, headers=AUTH, json=review).raise_for_status().json()
        assert result['source'] == 'manual' and result['verdict'] == verdict
        assert client.post(route, headers=AUTH, json=review).raise_for_status().json() == result
        detail = client.get(f'/repairs/{repair}', headers=AUTH).raise_for_status().json()
        assert detail['replay_output_reviews'] == [result]
        assert f'--artifact-id {artifact["id"]} --verdict' not in detail['replay_notice']
        assert detail['history'] == before['history'] + [result]
        assert detail['status'] == before['status'] and detail['attempts'] == before['attempts']

        if verdict == 'fail':
            item, = output_attention()
            assert item['type'] == 'runtime_cli_replay_output_failed'
            assert item.get('pending_artifact_ids', []) == extra_ids
            assert (item['repair_id'], item['replay_task_id'], item['replay_attempt_id'], item['artifact_ids']) == (
                repair, task, attempt, [artifact['id']])
            client.post(route, headers=AUTH, json=review | {'verdict': 'pass'}).raise_for_status()
        if extra_output:
            item, = output_attention()
            assert item['type'] == 'runtime_cli_replay_output_pending'
            assert item['pending_artifact_ids'] == extra_ids
            client.post(route, headers=AUTH, json=review | {
                'artifact_id': extra_ids[0], 'verdict': 'pass',
            }).raise_for_status()
        assert output_attention() == []
    assert runtime.read_artifact(task, artifact['id'])['content'] == '首轮正文'


def test_runtime_harness_cli_replay_keeps_terminal_state_when_evidence_is_unavailable(tmp_path):
    from types import SimpleNamespace

    class MissingEvidenceService(FakeRuntimeService):
        async def wait(self, task_id):
            return SimpleNamespace(status='completed', reason='model_stop')

        def status(self, task_id):
            raise KeyError(task_id)

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = MissingEvidenceService()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test', headers=AUTH,
        ) as client:
            store = Store(tmp_path / 'tickets.sqlite3')
            runtime = RuntimeStore(store)
            task_id = runtime.create_task('证据不可读的复验任务')
            repair_id = store.handoff_runtime_repair(task_id, {
                'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness', 'evidence': {},
            })
            store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
            response = await client.post(
                f'/runtime/repairs/{repair_id}/cli-replay', json={'allow_cli_replay': True})
            assert response.status_code == 202
            async with asyncio.timeout(2):
                while store.get_repair(repair_id)['status'] == 'cli_replay_running':
                    await asyncio.sleep(0.01)
        repair = store.get_repair(repair_id)
        assert repair['status'] == 'cli_replay_passed'
        evidence = repair['history'][-1]
        assert evidence['evidence_status'] == 'unavailable'
        assert 'replay_model_call_ids' not in evidence
        assert 'private failure details' not in str(repair)

    asyncio.run(run())


@pytest.mark.parametrize(('share_source', 'proposal_kind'), [
    (False, 'plan'), (True, 'plan'), (True, 'patch'), (False, 'invalid'), (False, 'not_repairable'),
])
def test_runtime_harness_api_only_shares_explicit_source_files(tmp_path, monkeypatch, share_source, proposal_kind):
    import json
    from personal_ai.application import harness_repair

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    root = tmp_path / 'source'
    target = 'src/personal_ai/application/example.py'
    path = root / target
    path.parent.mkdir(parents=True)
    path.write_text("def example():\n    return '已授权的源码材料'\n")
    monkeypatch.setattr(harness_repair, '__file__', str(root / 'src/personal_ai/application/harness_repair.py'))
    monkeypatch.setitem(harness_repair.ISOLATED_TESTS, target, ('tests/test_example.py',))
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('修复已确认的运行故障')
    session = runtime.create_session(task)
    runtime.finish(task, session, 'failed', reason='RuntimeError')
    service = RuntimeService(runtime, lambda: None)
    repair_id = service.handoff_repair(task)['repair_id']
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if proposal_kind == 'invalid':
            return '{}'
        proposal = {'change_kind': 'flow', 'summary': '修复计划',
                    'verification': ['固定回归'], 'risk': '受控'}
        if proposal_kind == 'not_repairable':
            proposal.update(change_kind='not_repairable', summary='现有证据无法定位可修复缺陷')
        if proposal_kind == 'patch':
            proposal.update(target=target, old_text='已授权的源码材料', new_text='修订后的返回值')
        return json.dumps(proposal, ensure_ascii=False)

    app = create_app(tmp_path, inbox, 'test-token', runner=runner, model_id='test', runtime_service=service)
    body = {'allow_model_repair': True}
    if share_source:
        body['source_files'] = [target]
    with TestClient(app) as client:
        url = f'/runtime/tasks/{task}/repair-proposal'
        assert client.post(url, json=body).status_code == 401
        assert client.post(url, headers=AUTH, json={'source_files': [target]}).status_code == 422
        assert prompts == []
        pending, = [item for item in client.get('/attention', headers=AUTH).raise_for_status().json()
                    if item.get('repair_id') == repair_id]
        assert '等待受控修复入口处理' in pending['missing']
        result = client.post(url, headers=AUTH, json=body).raise_for_status().json()
        assert result['id'] == repair_id
        assert result['status'] == 'needs_review'
        notice, = [item for item in client.get('/attention', headers=AUTH).raise_for_status().json()
                   if item.get('repair_id') == repair_id]
        assert f'repair {repair_id}' in notice['action']
        if proposal_kind == 'invalid':
            assert result['error'] == 'proposal_schema_invalid'
            assert '已达到轮次上限' in notice['missing']
            assert client.post(url, headers=AUTH, json=body).status_code == 409
            assert len(prompts) == 3
        elif proposal_kind == 'not_repairable':
            assert notice['reason'] == 'not_repairable'
            assert '核对无法修复的依据' in notice['action']
            assert len(prompts) == 1
        elif proposal_kind == 'plan':
            assert '修复计划已生成，缺少可回放的补丁' in notice['missing']
            assert len(prompts) == 1
        else:
            assert '候选已生成' in notice['missing']
            assert len(prompts) == 1
        assert target not in str(notice) and '修订后的返回值' not in str(notice)
        assert ('已授权的源码材料' in prompts[0]) is share_source
        assert path.read_text() == "def example():\n    return '已授权的源码材料'\n"


@pytest.mark.parametrize('field', ['model_call_limit', 'tool_call_limit'])
@pytest.mark.parametrize('limit', [-1, True, '2', 2**63])
def test_runtime_api_rejects_invalid_task_limit_before_submission(tmp_path, field, limit):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = FakeRuntimeService()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post('/runtime/tasks', headers=AUTH, json={'prompt': '受限任务', field: limit})
    assert response.status_code == 422
    assert service.calls == []


@pytest.mark.parametrize('field,limit', [('model_call_limit', 7), ('tool_call_limit', 8), ('tool_call_limit', 0)])
def test_runtime_api_forwards_requested_task_limit(tmp_path, field, limit):
    class BudgetService(FakeRuntimeService):
        async def submit(self, prompt, **kwargs):
            self.requested_limit = kwargs.pop(field)
            return await super().submit(prompt, **kwargs)

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = BudgetService()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        response = client.post('/runtime/tasks', headers=AUTH, json={'prompt': '受限任务', field: limit})
    assert response.status_code == 202
    assert service.requested_limit == limit


def test_installed_trial_requires_explicit_authorization_and_keeps_project_unbound(tmp_path):
    import json
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'reader'
    source.mkdir()
    (source / 'SKILL.md').write_text('---\nreleased: 2026-12-03\n---\n# 原始流程\n解释项目入口。')
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        item = client.post('/skill-library/local', json={'directory': str(source), 'personal': True}).raise_for_status().json()
        assert item['metadata']['released'] == '2026-12-03'
        body = {'prompt': '解释项目', 'start_paused': True, 'project_key': '项目甲',
                'skill_scope': 'installed', 'skill_version': item['version']}
        normal = client.post('/runtime/tasks', json=body)
        assert normal.status_code == 202, normal.text
        assert client.post('/runtime/tasks', json=body | {'skill_trial': True}).status_code == 409
        trial = client.post('/runtime/tasks', json=body | {'skill_trial': True,
                    'skill_trial_criteria': '解释入口与调用链', 'model_call_limit': 2}).raise_for_status().json()
        store = Store(tmp_path / 'tickets.sqlite3')
        runtime = RuntimeStore(store)
        task = runtime.task(trial['task_id'])
        assert task['skill_scope'] == 'installed' and task['skill_version'] == item['version']
        assert task['observation_scope'] == str(inbox)
        with store.session() as db:
            event = db.execute("SELECT detail FROM runtime_events WHERE task_id=? AND type='skill_trial_authorized'", (task['id'],)).fetchone()
        assert json.loads(event[0]) == {'version': item['version'], 'digest': item['digest'], 'criteria': '解释入口与调用链'}
        assert runtime.model_calls(task['id']) == []
        assert client.get('/skill-library/' + item['version']).json()['status'] == 'pending'
        assert client.get('/skills/project-binding', params={'project_key': '项目甲'}).json()['skill_version'] is None
        assert any('原始流程' in message.content for message in runtime.messages(trial['session_id']))
        store.set_skill_observation_policy(inbox, project_digest=task['project_digest'], observe_enabled=True)
        runtime.complete_reply(task['id'], trial['session_id'], '合成试用回复', turn_detail={})
        assert runtime.current_observation(task['id']) is None


def test_runtime_freezes_installed_project_candidates_without_selecting_one(tmp_path):
    from personal_ai.skills.library import SkillLibrary
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    store = Store(tmp_path / 'tickets.sqlite3')
    library = SkillLibrary(store)
    versions = []
    for alias in ('reader', 'research'):
        source = tmp_path / alias
        source.mkdir()
        markdown = '---\ndescription: 用于研究入口\nargument-hint: \"[材料]\"\n---\n' if alias == 'research' else ''
        (source / 'SKILL.md').write_text(markdown + '# 合成测试流程')
        item = library.install_local(source)
        # 工程夹具只验证路由；不作为真实试用或发布证据。
        with store.session() as db:
            db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (item['version'],))
            db.execute("""INSERT INTO skill_installation_reviews(version,task_id,artifact_id,digest,criteria,note)
                VALUES (?,1,1,?,'合成标准','工程夹具')""", (item['version'], item['digest']))
        versions.append(item['version'])
    library.bind('项目甲', versions[0])
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        response = client.post('/runtime/tasks', json={'prompt': '解释入口', 'project_key': '项目甲', 'start_paused': True})
        assert response.status_code == 202, response.text
        runtime = RuntimeStore(store)
        task = runtime.task(response.json()['task_id'])
        assert task['skill_scope'] is None and task['skill_version'] is None
        assert {name: item['version'] for name, item in runtime.skill_catalog(task['id']).items()} == {'reader': versions[0]}
        library.bind('项目甲', versions[1])
        choices = client.get('/runtime/skills', params={'project_key': '项目甲'}).json()
        assert {'alias': 'installed:research', 'scope': 'installed',
                'version': versions[1], 'description': '用于研究入口', 'argument-hint': '[材料]'} in choices
        assert {'alias': 'reader', 'scope': 'installed', 'version': versions[0],
                'description': '# 合成测试流程'} in choices
        multi = client.post('/runtime/tasks', json={
            'prompt': '解释入口', 'project_key': '项目甲', 'start_paused': True,
        }).raise_for_status().json()
        assert {name: item['version'] for name, item in runtime.skill_catalog(multi['task_id']).items()} == {
            'reader': versions[0], 'research': versions[1],
        }
        assert set(runtime.skill_catalog(task['id'])) == {'reader'}
        assert runtime.skill_project_root(task['id']) is None
        project = str(workspace)
        library.bind(project, versions[0])
        directory_task = client.post('/runtime/tasks', json={
            'prompt': '解释入口', 'project_key': project, 'start_paused': True,
        }).raise_for_status().json()
        assert runtime.skill_project_root(directory_task['task_id']) == project
        background = client.post('/runtime/tasks', json={
            'prompt': '解释入口', 'project_key': '项目甲', 'mode': 'background', 'start_paused': True,
        })
        assert background.status_code == 409 and '多个' in background.json()['detail']
        explicit = client.post('/runtime/tasks', json={'prompt': '解释入口', 'project_key': '项目甲',
                    'skill_scope': 'installed', 'skill_version': versions[1], 'start_paused': True})
        assert explicit.status_code == 202, explicit.text
        assert not runtime.skill_catalog(explicit.json()['task_id'])
        other = client.get('/runtime/skills', params={'project_key': '项目乙'}).json()
        assert {row['alias'] for row in other if row.get('scope') == 'installed'} == {'skill-installer', 'find-skills', 'reader', 'installed:research'}


def test_management_authorization_only_targets_paused_builtin_installer(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        installer = next(row for row in client.get('/skill-library').json()['items'] if row['alias'] == 'skill-installer')
        task = client.post('/runtime/tasks', json={'prompt': '列出安装库', 'start_paused': True,
            'skill_scope': 'installed', 'skill_version': installer['version'], 'skill_trial': True,
            'skill_trial_criteria': '调用管理工具并准确报告'}).raise_for_status().json()
        url = f"/runtime/tasks/{task['task_id']}/skill-management"
        assert client.post(url, json={'operation': 'list', 'arguments': {}}).status_code == 422
        assert client.post(url, json={'operation': 'install_local', 'arguments': {'directory': '/a', 'category': 'builtin'}, 'confirm': True}).status_code == 409
        assert client.get(url).json()['items'] == []
        request = client.post(url, json={'operation': 'list', 'arguments': {}, 'confirm': True}).raise_for_status().json()
        assert client.get(url).json()['items'][0]['id'] == request['request_id']
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        assert 'skill.manage' in runtime.permission_broker(task['task_id']).capabilities
        assert any(request['request_id'] in message.content for message in runtime.messages(task['session_id']))
        assert runtime.model_calls(task['task_id']) == []


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")


def test_management_proposal_confirmation_keeps_frozen_parameters(tmp_path):
    from personal_ai.skills.library import SkillLibrary
    from personal_ai.skills.management import SkillManagement
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        installer = next(row for row in client.get('/runtime/skills').json() if row['alias'] == 'skill-installer')
        task = client.post('/runtime/tasks', json={'prompt': '准备安装提案', 'start_paused': True,
            'skill_scope': 'installed', 'skill_version': installer['version']}).raise_for_status().json()
        task_id = task['task_id']
        store = Store(tmp_path / 'tickets.sqlite3')
        runtime = RuntimeStore(store)
        broker = runtime.permission_broker(task_id)
        assert 'skill.propose' in broker.capabilities and 'skill.manage' not in broker.capabilities
        management = SkillManagement(SkillLibrary(store))
        # 工程夹具只模拟工具保存提案，不作为真实模型已提出提案的证据。
        arguments = {'directory': '/unread', 'personal': True}
        number = management.propose(task_id, 'install_local', arguments)
        url = f'/runtime/tasks/{task_id}/skill-management'
        changed = {'proposal_id': number, 'operation': 'install_local',
                   'arguments': arguments | {'personal': False}, 'confirm': True}
        assert client.post(url, json=changed).status_code == 409
        assert management.status(task_id, number)['status'] == 'proposed'
        assert 'skill.manage' not in runtime.permission_broker(task_id).capabilities
        response = client.post(url, json=changed | {'arguments': arguments})
        assert response.status_code == 200, response.text
        assert response.json()['request_id'] == number
        assert len(client.get(url).json()['items']) == 1
        assert management.status(task_id, number)['status'] == 'authorized'


def test_github_skill_routes_reject_unsupported_path_field(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        before = client.get('/skill-library').json()
        for path in ('/skill-library/github', '/skill-library/github/inspect'):
            response = client.post(path, json={'repository': 'owner/repo', 'path': 'skills/reader'})
            assert response.status_code == 422, response.text
            assert any(error['loc'] == ['body', 'path'] and error['type'] == 'extra_forbidden'
                       for error in response.json()['detail'])
        assert client.get('/skill-library').json() == before


def test_management_lifecycle_operations_share_explicit_authorization(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        installer = next(row for row in client.get('/runtime/skills').json() if row['alias'] == 'skill-installer')
        task = client.post('/runtime/tasks', json={'prompt': '核对管理范围', 'start_paused': True,
            'skill_scope': 'installed', 'skill_version': installer['version']}).raise_for_status().json()
        url = f"/runtime/tasks/{task['task_id']}/skill-management"
        operations = {
            'bindings': {'project_key': 'p'},
            'bind': {'project_key': 'p', 'version': 'candidate'},
            'unbind': {'project_key': 'p', 'version': 'old'},
            'rollback_binding': {'project_key': 'p', 'version': 'old', 'expected_version': None},
            'uninstall': {'version': 'old'}, 'restore': {'version': 'old'},
            'fork_personal': {'version': 'old', 'alias': 'personal'},
            'attach_acceptance_rules': {'version': 'candidate', 'path': '/explicit/rules.md'},
        }
        for operation, arguments in operations.items():
            body = {'operation': operation, 'arguments': arguments}
            assert client.post(url, json=body).status_code == 422
            response = client.post(url, json=body | {'confirm': True})
            assert response.status_code == 200, response.text
        requests = client.get(url).json()['items']
        assert {item['operation']: item['arguments'] for item in requests} == operations
        assert all(item['status'] == 'authorized' for item in requests)
        assert client.post(url, json={'operation': 'confirm_trial', 'arguments': {}, 'confirm': True}).status_code == 422


@pytest.mark.parametrize('rules_timing', ['none', 'before', 'after', 'after_fork', 'trial_fork', 'upgraded_fork'])
def test_installed_dispatch_requires_task_frozen_rules(tmp_path, monkeypatch, rules_timing):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'reader'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 原始流程\n解释指定项目。\n')
    rules = tmp_path / 'rules.md'
    rules.write_text('# 验收规则\n解释入口与调用链。\n')
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    dispatched = []

    class Session:
        async def run(self, prompt, *, on_dispatch, on_event):
            on_dispatch()
            dispatched.append(prompt)
            return WorkerResult(text='已完成')

        async def close(self):
            pass

    async def open_session(*, extra_env):
        return Session()

    monkeypatch.setattr(runner, 'open_session', open_session)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        item = client.post('/skill-library/local', json={
            'directory': str(source), 'personal': True}).raise_for_status().json()
        rule_route = f"/skill-library/{item['version']}/acceptance-rules"
        if rules_timing == 'before':
            client.post(rule_route, json={'path': str(rules)}).raise_for_status()
        request = {
            'prompt': '解释项目', 'start_paused': True, 'project_key': '项目甲',
            'skill_scope': 'installed', 'skill_version': item['version'],
            'model_call_limit': 2,
        }
        if rules_timing not in {'after_fork', 'upgraded_fork'}:
            request.update(skill_trial=True, skill_trial_criteria='解释入口与调用链')
        submitted = client.post('/runtime/tasks', json=request).raise_for_status().json()
        if rules_timing == 'after':
            client.post(rule_route, json={'path': str(rules)}).raise_for_status()
        def wait_for_result(route):
            deadline = monotonic() + 5
            while True:
                task = client.get(route).raise_for_status().json()
                if task['status'] != 'running':
                    return task
                assert monotonic() < deadline
                sleep(0.01)

        route = f"/runtime/tasks/{submitted['task_id']}"
        client.post(route + '/resume').raise_for_status()
        task = wait_for_result(route)
        assert task['status'] == ('blocked' if rules_timing == 'after' else 'completed')
        assert len(dispatched) == (0 if rules_timing == 'after' else 1)
        if rules_timing == 'before':
            assert rules.read_text() in dispatched[0]
        if rules_timing in {'after_fork', 'trial_fork', 'upgraded_fork'}:
            fork = client.post(route + '/fork', json={}).raise_for_status().json()
            assert fork['source_session_id'] == submitted['session_id']
            if rules_timing == 'after_fork':
                client.post(rule_route, json={'path': str(rules)}).raise_for_status()
            if rules_timing == 'upgraded_fork':
                store = Store(tmp_path / 'tickets.sqlite3')
                with store.session() as db:
                    db.execute("DELETE FROM runtime_schema_migrations WHERE name='fork_installed_skill_selection'")
                    db.execute("DELETE FROM runtime_events WHERE task_id=? AND type='installed_skill_selected'",
                               (fork['task_id'],))
                RuntimeStore(store)
            fork_route = f"/runtime/tasks/{fork['task_id']}"
            client.post(fork_route + '/followup', json={'prompt': '继续核对分支'}).raise_for_status()
            branch = wait_for_result(fork_route)
            if rules_timing == 'upgraded_fork':
                assert branch['status'] == 'completed'
                assert len(dispatched) == 2
            else:
                assert branch['status'] == 'blocked'
                assert branch['attempts'][-1]['reason'] == 'skill_dependencies'
                assert len(dispatched) == 1


def test_partial_response_api_is_read_only_and_never_accepts_truncated_reply(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('导读', mode='interactive')
    session = runtime.create_session(task)
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', tokens=25, partial_text='尚未讲完的正文\n下一节')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    before = runtime.model_calls(task)
    with TestClient(app) as client:
        route = f'/runtime/tasks/{task}/partial-response'
        assert client.get(route).status_code == 401
        partial = client.get(route, headers=AUTH).raise_for_status().json()
        assert partial['content'] == '尚未讲完的正文\n下一节'
        assert partial['complete'] is False
        assert partial['model_call_id'] == call
        assert client.get(route, headers=AUTH).json() == partial
        assert client.get(route, headers=AUTH, params={'latest_only': True}).json() == partial
    assert runtime.model_calls(task) == before
    assert runtime.task(task)['status'] == 'output_limit'
    assert runtime.artifacts(task) == []
    assert RuntimeStore(Store(tmp_path / 'tickets.sqlite3')).partial_response(task) == partial


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('configuration_changed', [False, True])
def test_output_diagnosis_checks_frozen_model_before_offering_actions(tmp_path, limit, configuration_changed):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    selection = {'alias': 'previous-model'} if configuration_changed else None
    task, session = runtime.create_submission(
        '完整导读', '完整导读', system_messages=lambda _: (), model_selection=selection, model_call_limit=limit,
    )
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text='尚未讲完的正文')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        before = runtime.call_trace(task), runtime.events(task)
        action = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()['next_action']
        assert f'runtime-partial {task}' in action
        if configuration_changed:
            response = client.post(f'/runtime/tasks/{task}/continue-output', params={'expected_model_call_id': call})
            assert response.status_code == 409
            detail = response.json()['detail']
            assert '冻结的模型配置已变化' in detail
            assert detail in action
        assert (f'runtime-continue-output {task}' in action) == (not configuration_changed and limit == 3)
        assert (f'runtime-budget {task}' in action) == (not configuration_changed and limit == 1)
        assert (runtime.call_trace(task), runtime.events(task)) == before


@pytest.mark.parametrize('skipped_on_latest_call', [False, True])
def test_output_diagnosis_reports_undispatched_tools_from_latest_call(tmp_path, skipped_on_latest_call):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('读取资料', '读取资料', system_messages=lambda _: ())
    first = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(first, status='completed', stop_reason='stop')
    latest = runtime.start_model_call(task, session, 2)
    runtime.record_tool_call(task, session, ToolCall('skipped', 'read'), status='failed',
                             model_call_id=latest if skipped_on_latest_call else first,
                             reason='tool_not_dispatched', side_effect='none')
    runtime.record_tool_call(task, session, ToolCall('failed', 'read'), status='failed',
                             model_call_id=latest, reason='tool_execution_failed', side_effect='none')
    runtime.finish_model_call(latest, status='completed', stop_reason='length')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))

    with TestClient(app, headers=AUTH) as client:
        diagnosis = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
    assert diagnosis['repair_layer'] == 'none'
    assert ('有 1 条工具提议未派发' in diagnosis['next_action']) == skipped_on_latest_call
    assert (f'runtime-trace {task}' in diagnosis['next_action']) == skipped_on_latest_call


def test_partial_response_latest_only_excludes_older_body_after_empty_truncation(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('完整导读', '完整导读', system_messages=lambda _: ())
    first = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(first, status='completed', stop_reason='length', partial_text='旧正文')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    runtime.continue_output(task, first, max_turns=3, require_authorized=False, tool_budget_caps=(None, None))
    second = runtime.start_model_call(task, session, 2)
    runtime.finish_model_call(second, status='completed', stop_reason='length')
    runtime.finish(task, session, 'output_limit', reason='output_limit')

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    before = runtime.call_trace(task)
    with TestClient(app) as client:
        route = f'/runtime/tasks/{task}/partial-response'
        assert client.get(route, headers=AUTH).json()['model_call_id'] == first
        latest = client.get(route, headers=AUTH, params={'latest_only': True}).raise_for_status().json()
        assert latest == {'task_id': task, 'available': False, 'complete': False}
    assert runtime.call_trace(task) == before


def test_partial_reply_and_call_usage_commit_atomically(tmp_path):
    from sqlite3 import IntegrityError
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('导读')
    session = runtime.create_session(task)
    call = runtime.start_model_call(task, session, 1)
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER reject_partial_event BEFORE INSERT ON runtime_events
            WHEN NEW.type='partial_response_saved' BEGIN SELECT RAISE(ABORT, 'fixture save failure'); END""")
    with pytest.raises(IntegrityError):
        runtime.finish_model_call(call, status='completed', stop_reason='length', tokens=25, partial_text='未完')
    assert runtime.model_calls(task)[0]['status'] == 'started'
    assert runtime.messages(session) == []
    assert runtime.partial_response(task)['available'] is False


@pytest.mark.parametrize('instruction', [None, '继续写，后面只保留结论'])
def test_output_continuation_keeps_session_budget_and_assembles_only_after_completion(tmp_path, instruction):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('完整导读', mode='interactive', model_call_limit=3, tool_call_limit=0, tool_proposal_limit=0)
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '完整导读'))
    first = runtime.start_model_call(task, session, 1)
    first_text = '长' * 160 + '第一段\n'
    runtime.finish_model_call(first, status='completed', stop_reason='length', tokens=10, partial_text=first_text)
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    calls = []

    class Adapter:
        async def send(self, messages, tools):
            calls.append(messages)
            if len(calls) == 1:
                return ModelTurn(text='第二段\n', stop_reason='length', tokens=11)
            return ModelTurn(text='最后一段', tokens=12)

    service = RuntimeService(runtime, Adapter)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, interval=0.01)
    with TestClient(app) as client:
        route = f'/runtime/tasks/{task}/continue-output'
        assert client.post(route, params={'expected_model_call_id': first}).status_code == 401
        assert client.post(route, headers=AUTH).status_code == 422
        assert client.post(route, headers=AUTH, params={'expected_model_call_id': first + 100}).status_code == 409
        for source, expected_status in ((first, 'output_limit'), (None, 'completed')):
            if source is None:
                source = runtime.partial_response(task)['model_call_id']
            options = {'json': {'instruction': instruction}} if instruction else {}
            response = client.post(route, headers=AUTH, params={'expected_model_call_id': source}, **options).raise_for_status().json()
            assert response['session_id'] == session
            deadline = monotonic() + 5
            while runtime.task(task)['status'] == 'running':
                assert monotonic() < deadline
                sleep(0.01)
            assert runtime.task(task)['status'] == expected_status
            if expected_status == 'output_limit':
                assert runtime.partial_response(task)['content'] == first_text + '第二段\n'
                assert runtime.artifacts(task) == []
                assert client.post(route, headers=AUTH, params={'expected_model_call_id': first}).status_code == 409
        assert client.post(route, headers=AUTH, params={'expected_model_call_id': source}).status_code == 409
    artifact, = runtime.artifacts(task)
    assert runtime.read_artifact(task, artifact['id'])['content'] == first_text + '第二段\n最后一段'
    original, first_continuation, final_continuation = runtime.model_calls(task)
    assert all(call['session_id'] == session for call in (original, first_continuation, final_continuation))
    assert sum(call['tokens'] for call in (original, first_continuation, final_continuation)) == 33
    assert runtime.output_continuation_fragments(session) == []
    assert runtime.output_continuation_fragments(session, target_call_id=original['id']) == []
    assert runtime.output_continuation_fragments(session, target_call_id=first_continuation['id']) == [first_text]
    assert sorted(runtime.output_continuation_fragments(session, target_call_id=final_continuation['id'])) == sorted([
        first_text, '第二段\n',
    ])
    assert any(message.content == first_text for message in calls[0])
    assert any(message.content == '第二段\n' for message in calls[1])
    for messages, prefix in zip(calls, (first_text, first_text + '第二段\n'), strict=True):
        assert messages[-1].name == 'output_continuation'
        boundary = json.dumps(prefix[-160:], ensure_ascii=False)
        if instruction:
            assert f'{boundary}\n用户对剩余正文的补充要求' in messages[-1].content
            assert messages[-1].content.endswith(instruction)
        else:
            assert messages[-1].content.endswith(boundary)
    assert runtime.task(task)['tool_calls'] == runtime.task(task)['tool_proposals'] == 0


@pytest.mark.parametrize('case', ['provider', 'web_denied', 'unknown_write', 'budget', 'revoked'])
def test_existing_material_followup_reuses_context_without_tool_access(tmp_path, case):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('查找资料', model_call_limit=1 if case == 'budget' else 3)
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '查找资料'))
    runtime.append_message(session, Message('assistant', '已知事实 A'))
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='failed', stop_reason='provider_connection', tokens=10)
    if case == 'unknown_write':
        record = runtime.record_tool_call(task, session, ToolCall('write-1', 'write', {'path': '稿件.md'}),
                                          status='dispatched', side_effect='filesystem')
        runtime.finish_tool_call(record, status='unknown', reason='tool_result_missing')
    if case == 'revoked':
        permission = PermissionBroker()
        permission.revoke()
        runtime.set_permission(task, permission)
    status = 'blocked' if case == 'web_denied' else 'failed'
    runtime.finish(task, session, status, reason='web_approval_not_granted' if case == 'web_denied' else 'provider_connection')
    calls = []

    class Adapter:
        def bind_runtime(self, **binding):
            assert binding['gateway'] is binding['policy'] is binding['permission'] is None

        async def send(self, messages, tools):
            calls.append(messages)
            assert tools == ()
            return ModelTurn(text='结论 A', tokens=11)

    def forbidden_factory():
        pytest.fail('只用已有资料的轮次不应创建工具网关或工具策略')

    service = RuntimeService(runtime, Adapter, gateway_factory=forbidden_factory, policy_factory=forbidden_factory)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, interval=0.01)
    with TestClient(app) as client:
        prompt = '继续，GitHub 连不上就用已有资料'
        response = client.post(f'/runtime/tasks/{task}/followup', headers=AUTH,
                               json={'prompt': prompt, 'existing_material_only': True})
        if case in {'unknown_write', 'budget', 'revoked'}:
            assert response.status_code == 409
            assert runtime.task(task)['status'] == status
            assert len(runtime.model_calls(task)) == 1
            assert not calls
            return
        assert response.raise_for_status().json()['session_id'] == session
        deadline = monotonic() + 5
        while runtime.task(task)['status'] == 'running':
            assert monotonic() < deadline
            sleep(0.01)
        assert runtime.task(task)['status'] == 'completed'
    messages, = calls
    assert any(message.content == '已知事实 A' for message in messages)
    assert prompt in messages[-1].content
    assert len(runtime.attempts(task)) == 1
    assert [call['tokens'] for call in runtime.model_calls(task)] == [10, 11]


@pytest.mark.parametrize('case', ['exhausted', 'missing', 'revoked', 'stale'])
def test_output_continuation_rejects_missing_prerequisites_without_new_attempt(tmp_path, case):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('导读', model_call_limit=1 if case == 'exhausted' else 3)
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '导读'))
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text=None if case == 'missing' else '前文')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    if case == 'revoked':
        permission = PermissionBroker()
        permission.revoke()
        runtime.set_permission(task, permission)
    before = runtime.events(task)
    with pytest.raises(StateConflict):
        runtime.continue_output(task, call + 1 if case == 'stale' else call, max_turns=3,
                                require_authorized=True, tool_budget_caps=(None, None))
    assert runtime.events(task) == before
    assert len(runtime.model_calls(task)) == 1
    assert runtime.task(task)['status'] == 'output_limit'


def test_output_continuation_refuses_compaction_that_loses_saved_prefix(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('导读', model_call_limit=3, context_chars_limit=500)
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '完整解释项目'))
    first = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(first, status='completed', stop_reason='length', partial_text='已经保存的正文' * 1000)
    runtime.finish(task, session, 'output_limit', reason='output_limit')

    class Adapter:
        async def send(self, *args):
            pytest.fail('正文被压缩丢失时不得派发续写')

    service = RuntimeService(runtime, Adapter)

    async def run():
        await service.continue_output(task, first)
        return await service.wait(task)

    result = asyncio.run(run())
    assert result.status == 'context_limit'
    assert len(runtime.model_calls(task)) == 1
    assert runtime.partial_response(task)['content'] == '已经保存的正文' * 1000
    assert runtime.artifacts(task) == []


@pytest.mark.parametrize('with_reference', [False, True])
def test_runtime_authorization_preflights_material_scope_over_http(tmp_path, with_reference):
    from personal_ai.policy import PolicyReview

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    material = tmp_path / 'material.txt'
    material.write_text('合成材料')
    state = tmp_path / 'state'
    state.mkdir()
    runtime = RuntimeStore(Store(state / 'runtime.sqlite3'))
    calls = []

    class Adapter:
        async def send(self, messages, tools):
            calls.append(True)
            return ModelTurn(text='完成')

    service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker,
                             policy_factory=lambda: PolicyReview(allowed_roots=(workspace,)))
    with TestClient(create_app(state, inbox, 'test-token', runtime_service=service)) as client:
        request = {'prompt': '读取材料', 'start_paused': True}
        if with_reference:
            request['references'] = [str(material)]
        created = client.post('/runtime/tasks', headers=AUTH, json=request).raise_for_status().json()
        task_id = created['task_id']
        before = runtime.permission(task_id)
        result = client.post(f'/runtime/tasks/{task_id}/authorize', headers=AUTH, json={
            'capabilities': ['document.read'], 'read_files': [str(material)],
            'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        })
        if with_reference:
            result.raise_for_status()
            assert runtime.permission_broker(task_id).effective_state == 'authorized'
        else:
            assert result.status_code == 422
            assert '--reference' in result.json()['detail']
            assert runtime.permission(task_id) == before
            assert not any(event['type'] == 'permission_authorized' for event in runtime.events(task_id))
        assert runtime.task(task_id)['status'] == 'paused'
        assert service.status(task_id)['usage']['model_calls'] == 0
        assert runtime.tool_calls(task_id) == []
        assert calls == []



def test_runtime_interrupt_endpoint_targets_manual_compaction(tmp_path):
    async def run():
        inbox = tmp_path / 'inbox'
        inbox.mkdir()
        runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
        task, session = runtime.create_submission(
            '摘要测试', '原任务', mode='interactive', system_messages=lambda _: (),
            model_selection={'context_window': 8192, 'max_output_tokens': 1024},
        )
        runtime.complete_reply(task, session, '原始回复', turn_detail={})
        started = asyncio.Event()

        class Adapter:
            async def send(self, messages, tools):
                started.set()
                await asyncio.Future()

        service = RuntimeService(runtime, Adapter)
        app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)
        route = f'/runtime/tasks/{task}'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://testserver', headers=AUTH) as client:
            summary = asyncio.create_task(client.post(f'{route}/compact', json={}))
            try:
                await asyncio.wait_for(started.wait(), 2)
                assert (await client.post(f'{route}/interrupt')).status_code == 409
                interrupt = await client.post(f'{route}/interrupt?compaction=true')
                assert interrupt.raise_for_status().json() == {'interrupt_requested': True}
                result = await asyncio.wait_for(summary, 2)
                assert result.raise_for_status().json() == {'changed': False, 'summary_status': 'interrupted'}
                assert (await client.post(f'{route}/interrupt?compaction=true')).status_code == 409
            finally:
                if not summary.done():
                    summary.cancel()
                    await asyncio.gather(summary, return_exceptions=True)
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(('status', 'stop_reason', 'denial_reason'), [
    ('completed', 'model_stop', 'tool_budget_exhausted'),
    ('completed', 'model_stop', 'overwrite_requires_explicit_authorization'),
    ('blocked', 'tool_proposal_limit', 'tool_proposal_limit'),
])
@pytest.mark.parametrize('later', ['none', 'successful_write', 'new_model_call'])
def test_diagnosis_reports_current_unrecovered_write_denial(tmp_path, status, stop_reason, denial_reason, later):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('写入交付文件', '写入交付文件', system_messages=lambda _: ())
    call = runtime.start_model_call(task, session, 1)
    runtime.record_tool_call(task, session, ToolCall('denied', 'write'), status='denied',
                             model_call_id=call, reason=denial_reason, side_effect='none')
    if later == 'successful_write':
        runtime.record_tool_call(task, session, ToolCall('retry', 'write'), status='ok',
                                 model_call_id=call, side_effect='filesystem')
    runtime.finish_model_call(call, status='completed', stop_reason='stop')
    if later == 'new_model_call':
        latest = runtime.start_model_call(task, session, 2)
        runtime.finish_model_call(latest, status='completed', stop_reason='stop')
    runtime.finish(task, session, status, reason=stop_reason)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    before = runtime.call_trace(task), runtime.events(task)

    with TestClient(app, headers=AUTH) as client:
        diagnosis = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()

    assert diagnosis['status'] == status
    assert diagnosis['reason'] == stop_reason
    if status == 'blocked':
        assert diagnosis['repair_layer'] == 'none'
    assert ('最近一次模型调用的写入被拒绝' in diagnosis['next_action']) == (later == 'none')
    if later == 'none':
        assert denial_reason in diagnosis['next_action']
        assert f'runtime-trace {task}' in diagnosis['next_action']
    assert (runtime.call_trace(task), runtime.events(task)) == before


def test_archive_and_delete_project_session(tmp_path):
    from hashlib import sha256

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    db_path = tmp_path / 'runtime.sqlite3'
    runtime = RuntimeStore(Store(db_path))
    project = {'observation_scope': str(inbox), 'project_key': '项目甲', 'project_directory': str(tmp_path)}
    task, session = runtime.create_submission('旧会话', 'Python 旧任务', system_messages=lambda _: (), **project)
    other, other_session = runtime.create_submission('其他会话', 'Python 其他任务', system_messages=lambda _: (), **project)
    runtime.mark_chat_detached(task)
    route = f'/runtime/sessions/{session}'
    params = {'project_key': '项目甲', 'q': 'Python'}
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app) as client:
        assert client.delete(route).status_code == 401
        runtime.start_attempt(task, session)
        assert client.delete(route, headers=AUTH).status_code == 409
        runtime.complete_reply(task, session, '原项目结果', turn_detail={})
        runtime.set_project_schedule(task, interval_seconds=60, due_at=1e12, repetitions=2)
        assert client.delete(route, headers=AUTH).status_code == 409
        runtime.remove_project_schedule(task)
        assert any(row['task_id'] == task for row in client.get('/runtime/sessions/index', headers=AUTH, params=params).json())
        assert client.put(route + '/archive?archived=true', headers=AUTH).raise_for_status().json() == {'archived': True}
        assert client.get(route, headers=AUTH).raise_for_status().json()['archived']
        assert [row['task_id'] for row in client.get('/runtime/sessions', headers=AUTH).json()] == [other]
        assert [row['task_id'] for row in client.get('/runtime/sessions?archived=true', headers=AUTH).json()] == [task]
        assert client.put(route + '/archive?archived=false', headers=AUTH).raise_for_status().json() == {'archived': False}
        assert client.delete(route, headers=AUTH).raise_for_status().json() == {'deleted': True}
        assert client.delete(route, headers=AUTH).status_code == 404
        assert client.get(route, headers=AUTH).status_code == 404
        assert client.get(f'/runtime/sessions/{other_session}', headers=AUTH).status_code == 200
        assert [row['task_id'] for row in client.get('/runtime/sessions', headers=AUTH).json()] == [other]
        for suffix in ('search', 'index'):
            assert {row['task_id'] for row in client.get(f'/runtime/sessions/{suffix}', headers=AUTH, params=params).json()} == {other}
    reopened = RuntimeStore(Store(db_path))
    assert reopened.background_tasks() == []
    assert [row['task_id'] for row in reopened.project_sessions(str(tmp_path))] == [other]
    assert [row['task_id'] for row in reopened.interactive_sessions(project_digests=[sha256('项目甲'.encode()).hexdigest()])] == [other]
    with reopened.store.session() as db:
        assert db.execute('SELECT * FROM runtime_tasks WHERE id=?', (task,)).fetchone() is None
        assert db.execute('SELECT * FROM runtime_messages WHERE session_id=?', (session,)).fetchall() == []
        assert db.execute('SELECT * FROM runtime_artifacts WHERE task_id=?', (task,)).fetchall() == []
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    next_task, next_session = reopened.create_submission('下一个', '下一个', system_messages=lambda _: ())
    assert next_task > other and next_session > other_session


def test_session_picker_includes_all_visible_sessions_with_directory_metadata(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    visible = {}
    for number in range(23):
        directory = str(tmp_path / str(number % 2)) if number else None
        task, session = runtime.create_submission('同名记录', '测试', system_messages=lambda _: (),
                                                  project_directory=directory)
        if number == 22:
            runtime.finish(task, session, 'cancelled')
            runtime.delete_interactive(task, session)
        else:
            visible[session] = directory
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get('/runtime/sessions?picker=true').status_code == 401
        standard = client.get('/runtime/sessions', headers=AUTH).raise_for_status().json()
        assert len(standard) == 20 and 'directory' not in standard[0]
        grouped = client.get('/runtime/sessions?picker=true', headers=AUTH).raise_for_status().json()
        assert {item['session_id']: item['directory'] for item in grouped} == visible
        assert all(item['updated_at'] for item in grouped)


def test_delivery_summary_endpoint(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, _ = runtime.create_submission('目标', '问题', system_messages=lambda _: ())
    service = RuntimeService(runtime, lambda: None)
    app = create_app(tmp_path, inbox, 'token', runtime_service=service)
    with TestClient(app, headers={'Authorization': 'Bearer token'}) as client:
        result = client.get(f'/runtime/tasks/{task_id}/delivery-summary')
        assert result.status_code == 200
        assert result.json() == []


def test_task_steps_and_resume_plan_endpoints(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, _ = runtime.create_submission('目标', '问题', system_messages=lambda _: ())
    runtime.register_task_steps(task_id, ['收集材料', '生成结果'])
    runtime.start_task_step(task_id, '收集材料')
    service = RuntimeService(runtime, lambda: None)
    app = create_app(tmp_path, inbox, 'token', runtime_service=service)
    with TestClient(app, headers={'Authorization': 'Bearer token'}) as client:
        steps = client.get(f'/runtime/tasks/{task_id}/steps')
        plan = client.get(f'/runtime/tasks/{task_id}/resume-plan')
        assert steps.status_code == 200 and len(steps.json()) == 2
        assert plan.status_code == 200 and plan.json()['next_step']['step_key'] == '收集材料'
        status = client.get(f'/runtime/tasks/{task_id}')
        assert status.status_code == 200 and status.json()['resume_plan']['total_count'] == 2


def test_delivery_retry_endpoint_only_returns_safe_candidates(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id, session_id = runtime.create_submission('目标', '问题', system_messages=lambda _: ())
    ready = runtime.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain',
                                    content_ref='file:///tmp/result.txt')
    building = runtime.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain',
                                       content_ref='runtime-file-pending://2', version=2, status='building')
    runtime.record_delivery(task_id, ready['id'], channel='wechat', target='user',
                            idempotency_key='retry-api-1', status='failed', retry_allowed=True)
    runtime.record_delivery(task_id, building['id'], channel='wechat', target='user',
                            idempotency_key='retry-api-2', status='failed', retry_allowed=True)
    runtime.complete_reply(task_id, session_id, "已生成", turn_detail={"stop_reason": "stop"})
    runner = PiRunner(tmp_path, 'deepseek', 'test-model', None, session_cwd=tmp_path)
    app = create_app(tmp_path, inbox, 'token', runner=runner,
                     launch_directory=tmp_path, project_archive_root=tmp_path / 'archive')
    with TestClient(app, headers={'Authorization': 'Bearer token'}) as client:
        result = client.post(f'/runtime/tasks/{task_id}/delivery/retry')
        assert result.status_code == 200, result.text
        body = result.json()
        assert [item['artifact_id'] for item in body['delivery_retry_candidates']] == [ready['id']]
        assert runtime.delivery_summary(task_id)[0]['status'] == 'failed'


def test_runtime_reference_resolution_endpoint(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ReferenceAdapter)
    task_id = runtime.create_task('整理季度销售数据')
    session_id = runtime.create_session(task_id)
    with runtime.store.session() as db:
        message_id = db.execute("INSERT INTO runtime_messages(session_id,role,content,created_at) VALUES (?,?,?,datetime('now')) RETURNING id",
                                (session_id, 'user', '销售明细.xlsx')).fetchone()[0]
        db.execute('INSERT INTO runtime_input_materials(input_id,names) VALUES (?,?)',
                   (message_id, json.dumps(['销售明细.xlsx'], ensure_ascii=False)))
    with TestClient(create_app(tmp_path, tmp_path / 'inbox', 'test-token', runtime_service=service), headers=AUTH) as client:
        response = client.post('/runtime/references/resolve', json={'text': '任务 #1 里的销售明细.xlsx'})
    assert response.status_code == 200
    body = response.json()
    assert body['status'] == 'resolved'
    assert body['resolved']['type'] == 'material'
    assert body['resolved']['task_id'] == task_id
