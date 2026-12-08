"""显式续期的工程验证；不作为真实模型验收。"""

import asyncio
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.policy import PermissionBroker
from personal_ai.runtime import Message, RuntimeService, RuntimeStore


@pytest.fixture
def completed_task(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('修订周报', model_call_limit=4, tool_proposal_limit=6)
    session = runtime.create_session(task)
    source = tmp_path / 'input.md'
    source.write_text('原始记录')
    broker = PermissionBroker('authorized', frozenset({'document.read', 'artifact.write'}),
                              datetime.now(timezone.utc) - timedelta(minutes=1),
                              frozenset({str(source)}), frozenset({str(tmp_path)}))
    runtime.set_permission(task, broker, session_id=session)
    runtime.append_message(session, Message('assistant', '原周报已完成'))
    runtime.finish(task, session, 'completed')

    def no_model():
        pytest.fail('续期不得启动模型')

    service = RuntimeService(runtime, no_model, permission_factory=PermissionBroker)
    return runtime, service, task, session, broker


def test_completed_task_renewal_survives_reopen_without_scheduling_or_budget_reset(completed_task):
    runtime, service, task, session, broker = completed_task
    before = runtime.task(task)
    attempts = runtime.attempts(task)
    deadline = datetime.now(timezone.utc) + timedelta(minutes=20)
    assert asyncio.run(service.authorize(task, broker.capabilities, expires_at=deadline)) is False
    assert asyncio.run(service.authorize(task, broker.capabilities, expires_at=deadline, renew=True))
    reopened = RuntimeStore(Store(runtime.store.path))
    saved = reopened.permission_broker(task)
    assert saved.effective_state == 'authorized' and saved.expires_at == deadline
    assert saved.capabilities == broker.capabilities
    assert saved.read_files == broker.read_files and saved.write_roots == broker.write_roots
    assert reopened.task(task) == before
    assert reopened.attempts(task) == attempts
    assert reopened.latest_session(task)['id'] == session
    assert reopened.events(task)[-1]['type'] == 'permission_renewed'


@pytest.mark.parametrize('status', ['completed', 'failed'])
@pytest.mark.parametrize('change', ['capabilities', 'read_files', 'write_roots', 'revoked', 'legacy', 'initial', 'too_long', 'past', 'naive'])
def test_renewal_rejects_scope_expansion_and_invalid_grants(completed_task, change, tmp_path, status):
    runtime, service, task, session, broker = completed_task
    if status == 'failed':
        runtime.finish(task, session, status, reason='RuntimeError')
    kwargs = {'expires_at': datetime.now(timezone.utc) + timedelta(minutes=20), 'renew': True}
    capabilities = broker.capabilities
    if change == 'capabilities':
        capabilities = capabilities | {'shell.command'}
    elif change in {'read_files', 'write_roots'}:
        kwargs[change] = [str(tmp_path / 'other')]
    elif change in {'revoked', 'legacy'}:
        if change == 'revoked':
            broker.state = 'revoked'
        else:
            broker.expires_at = None
        runtime.set_permission(task, broker, session_id=session)
    elif change == 'initial':
        kwargs['initial'] = True
    elif change == 'too_long':
        kwargs['expires_at'] += timedelta(hours=1)
    elif change == 'past':
        kwargs['expires_at'] -= timedelta(hours=1)
    elif change == 'naive':
        kwargs['expires_at'] = kwargs['expires_at'].replace(tzinfo=None)
    before = runtime.permission(task)
    events = runtime.events(task)
    if change in {'too_long', 'past', 'naive'}:
        with pytest.raises(ValueError):
            asyncio.run(service.authorize(task, capabilities, **kwargs))
    else:
        assert not asyncio.run(service.authorize(task, capabilities, **kwargs))
    assert runtime.permission(task) == before
    assert runtime.events(task) == events


def test_failed_renewal_audit_rolls_back_grant(completed_task):
    runtime, service, task, _, broker = completed_task
    before = runtime.permission(task)
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER fail_renew BEFORE INSERT ON runtime_events
                      WHEN NEW.type='permission_renewed'
                      BEGIN SELECT RAISE(ABORT, 'renew audit failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='renew audit failed'):
        asyncio.run(service.authorize(task, broker.capabilities,
                                     expires_at=datetime.now(timezone.utc) + timedelta(minutes=20), renew=True))
    assert runtime.permission(task) == before


@pytest.mark.parametrize('status', ['completed', 'output_limit', 'failed'])
def test_explicit_renewal_http_contract(completed_task, tmp_path, status):
    runtime, service, task, session, broker = completed_task
    if status != 'completed':
        runtime.finish(task, session, status, reason='RuntimeError' if status == 'failed' else status)
    before = runtime.task(task), runtime.attempts(task), runtime.call_trace(task)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        body = {'renew': True, 'capabilities': sorted(broker.capabilities),
                'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()}
        path = f'/runtime/tasks/{task}/authorize'
        headers = {'Authorization': 'Bearer test-token'}
        assert client.post(path, json=body | {'initial': True}, headers=headers).status_code == 422
        reply = client.post(path, json=body, headers=headers)
        assert reply.status_code == 200, reply.text
        assert reply.json()['status'] == status
        assert reply.json()['permission']['state'] == 'authorized'
        events = runtime.events(task)
        assert events[-1]['type'] == 'permission_renewed'
        assert client.post(path, json=body, headers=headers).status_code == 409
        assert runtime.events(task) == events
        assert (runtime.task(task), runtime.attempts(task), runtime.call_trace(task)) == before


def test_renewal_keeps_frozen_path_when_original_file_becomes_symlink(completed_task, tmp_path):
    runtime, service, task, _, broker = completed_task
    original = tmp_path / 'input.md'
    target = tmp_path / 'other.md'
    target.write_text('未授权的内容')
    original.unlink()
    original.symlink_to(target)
    assert asyncio.run(service.authorize(task, broker.capabilities, renew=True,
                                        read_files=list(broker.read_files), write_roots=list(broker.write_roots),
                                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=20)))
    saved = runtime.permission_broker(task)
    assert saved.read_files == broker.read_files
    assert str(target) not in saved.read_files


@pytest.mark.parametrize('expired', [False, True])
@pytest.mark.parametrize('status', ['completed', 'blocked', 'interrupted', 'failed'])
def test_completed_task_can_revoke_without_resuming_and_cannot_renew(completed_task, expired, status):
    runtime, service, task, session, broker = completed_task
    runtime.finish(task, session, status)
    if not expired:
        broker.expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
        runtime.set_permission(task, broker, session_id=session)
    before = runtime.task(task)
    attempts = runtime.attempts(task)
    assert asyncio.run(service.revoke(task))
    saved = RuntimeStore(Store(runtime.store.path))
    assert saved.permission_broker(task).effective_state == 'revoked'
    assert saved.events(task)[-1]['type'] == 'permission_revoked'
    assert saved.task(task) == before and saved.attempts(task) == attempts
    assert not asyncio.run(service.authorize(task, broker.capabilities, renew=True,
                                            expires_at=datetime.now(timezone.utc) + timedelta(minutes=20)))


def test_revoke_audit_failure_does_not_desynchronize_live_grant(tmp_path):
    from personal_ai.runtime import ModelTurn

    async def exercise():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        entered, release = asyncio.Event(), asyncio.Event()
        broker = PermissionBroker('authorized', frozenset({'document.read'}),
                                  datetime.now(timezone.utc) + timedelta(minutes=10))

        class Adapter:
            async def send(self, messages, tools):
                entered.set()
                await release.wait()
                return ModelTurn(text='完成')

        service = RuntimeService(runtime, Adapter, permission_factory=lambda: broker)
        handle = await service.submit('授权撤销的事务检查')
        await entered.wait()
        before = runtime.permission(handle.task_id)
        with runtime.store.session() as db:
            db.execute("""CREATE TRIGGER fail_revoke BEFORE INSERT ON runtime_events
                          WHEN NEW.type='permission_revoked'
                          BEGIN SELECT RAISE(ABORT, 'revoke audit failed'); END""")
        try:
            with pytest.raises(sqlite3.IntegrityError, match='revoke audit failed'):
                await service.revoke(handle.task_id)
            assert broker.state == 'authorized'
            assert runtime.permission(handle.task_id) == before
        finally:
            release.set()
            await service.wait(handle.task_id)

    asyncio.run(exercise())
