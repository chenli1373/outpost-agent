import asyncio
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Event

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.observability.diagnostics import backup, doctor, restore
from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult
from personal_ai.domain.calls import ModelTurn
from personal_ai.artifacts.exports import export_evaluation_report
from personal_ai.personalization.memory import Memory, MemoryValue
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.skills.registry import BASELINE, SkillVersions
from test_v1 import AUTH, ENABLE, wait_status
from test_v2 import wait_evaluation
from test_v3 import PATCH, SCORE, TRIAL as CANDIDATE_TRIAL


TRIAL = {'candidate': 'Report only supported conclusions.', 'allow_public_evaluation': True,
         'cases': [{'name': 'new', 'packet': 'Fresh review packet'}]}


async def wait_flag(flag):
    async with asyncio.timeout(3):
        while not flag.is_set():
            await asyncio.sleep(0.01)


def test_experience_yields_to_runnable_queued_ticket(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    learned = []

    async def runner(_prompt):
        pytest.fail('The scheduler must not dispatch a model in this test')

    async def learn(_runner, _memory, _wiki, ticket, *, scope):
        learned.append(ticket['id'])
        return {'scope': scope}

    monkeypatch.setattr('personal_ai.interfaces.http.api.learn', learn)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=60), headers=AUTH) as client:
        store = Store(tmp_path / 'tickets.sqlite3')
        store.set_auto(inbox, True, daily_limit=1)
        accepted = store.ingest(str(inbox / 'accepted.md'), 'accepted', 'Reviewed material', BASELINE)
        store.change(accepted, 'observed', 'accepted', feedback='先给出摘要')
        queued = store.ingest(str(inbox / 'queued.md'), 'queued', 'Formal material', BASELINE, auto_model='test')
        consent = {'allow_feedback_sharing': True}
        for path, request in (
            (f'/tickets/{accepted}/learn', consent),
            ('/skills', consent | {'ticket_ids': [accepted], 'explicit_change': '先给出摘要',
                                   'trial': CANDIDATE_TRIAL}),
        ):
            response = client.post(path, json=request)
            assert response.status_code == 409
            assert 'Execution is busy' in response.json()['detail']
        assert learned == []
        assert store.get(queued)['status'] == 'queued'

        assert store.reserve_automatic_call()
        assert not store.has_runnable_ticket((inbox,), 'test')
        client.post(f'/tickets/{accepted}/learn', json=consent).raise_for_status()
        assert learned == [accepted]
        assert store.get(queued)['status'] == 'queued'



@pytest.mark.parametrize('kind', ['preference', 'user', 'feedback', 'project', 'reference'])
@pytest.mark.parametrize('blocker', ['sharing', 'disabled', 'expired'])
def test_managed_runtime_uses_confirmed_project_preferences_and_rechecks_sharing(tmp_path, kind, blocker):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompts = []
    ready, release, closed = Event(), Event(), Event()
    marker = '采用我确认的简洁语气' if kind in {'preference', 'user', 'feedback'} else '项目甲使用 Python'

    class Session:
        async def run(self, prompt, on_dispatch=None, *, on_event=None):
            if '等待撤权' in prompt:
                ready.set()
                await wait_flag(release)
            on_dispatch()
            prompts.append(prompt)
            return WorkerResult(text='完成')

        async def close(self):
            closed.set()

    class Runner(PiRunner):
        async def open_session(self, *, extra_env=None):
            return Session()

    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        store = Store(tmp_path / 'tickets.sqlite3')
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        digest = sha256('甲'.encode()).hexdigest()
        scope = Memory.project_scope(inbox, digest)
        memory_id = client.post('/memories', json={'scope': scope, 'key': 'tone', 'kind': kind,
                                                 'text': marker}).raise_for_status().json()['id']

        def submit(project, prompt):
            closed.clear()
            return client.post('/runtime/tasks', json={'project_key': project, 'skill_scope': 'research',
                               'use_default_workflow': True, 'goal': '普通事项',
                               'prompt': prompt}).raise_for_status().json()['task_id']

        for project in ('甲', '乙'):
            task = submit(project, f'处理项目{project}' + ('，研究 Python' if kind in {'project', 'reference'} else ''))
            assert closed.wait(3)
            assert RuntimeStore(store).task(task)['status'] == 'completed'
            assert (marker in prompts[-1]) == (project == '甲')
            expected = [memory_id] if project == '甲' else []
            assert json.loads(RuntimeStore(store).task(task)['preference_ids']) == expected
        task = submit('甲', '等待撤权' + ('，研究 Python' if kind in {'project', 'reference'} else ''))
        assert ready.wait(3)
        if blocker == 'sharing':
            client.put('/memories/sharing', json={'enabled': False}).raise_for_status()
        elif blocker == 'disabled':
            Memory(store).disable(memory_id)
        else:
            with store.session() as db:
                db.execute('UPDATE memories SET expires_at=1 WHERE id=?', (memory_id,))
        release.set()
        assert closed.wait(3)
        assert len(prompts) == 2
        call, = RuntimeStore(store).model_calls(task)
        assert (call['status'], call['stop_reason']) == ('blocked', 'memory_not_authorized')

def test_managed_runtime_blocks_missing_tool_and_rechecks_memory_before_dispatch(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    scope = str(inbox)
    store = Store(tmp_path / 'tickets.sqlite3')
    memory = Memory(store)
    memory_id = memory.remember(MemoryValue(key='format', text='先写摘要', scope=scope, kind='preference'))
    skills = SkillVersions(store)
    needs_tool = skills.propose(scope, BASELINE,
        '---\n{"dependencies":{"capabilities":["document.read"]}}\n---\n# 依赖读取工具', [], [])
    needs_memory = skills.propose(scope, BASELINE, '# 先写摘要', [], [memory_id])
    with store.session() as db:
        db.executemany('UPDATE skill_versions SET published_by_evaluation=1 WHERE id=?',
                       [(needs_tool,), (needs_memory,)])
    ready, release, closed = Event(), Event(), Event()
    dispatched = []

    class Session:
        async def run(self, prompt, on_dispatch=None, *, on_event=None):
            ready.set()
            await wait_flag(release)
            on_dispatch()
            dispatched.append(prompt)
            return WorkerResult(text='完成')

        async def close(self):
            closed.set()

    class Runner(PiRunner):
        async def open_session(self, *, extra_env=None):
            return Session()

    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()

        def submit(version):
            return client.post('/runtime/tasks', json={
                'prompt': '写报告', 'skill_scope': 'research', 'skill_version': version,
            })

        with store.session() as db:
            skills.select(db, scope, needs_tool)
        assert submit(needs_tool).status_code == 409

        with store.session() as db:
            skills.select(db, scope, needs_memory)
        handle = submit(needs_memory).raise_for_status().json()
        assert ready.wait(3)
        client.put('/memories/sharing', json={'enabled': False}).raise_for_status()
        release.set()
        assert closed.wait(3)
        assert not dispatched
        task_id = handle['task_id']
        assert client.get(f'/runtime/tasks/{task_id}').json()['status'] == 'blocked'
        call, = RuntimeStore(store).model_calls(task_id)
        assert (call['status'], call['stop_reason']) == ('blocked', 'skill_dependencies')
        assert submit(needs_memory).status_code == 409


def test_managed_runtime_allows_declared_tool_skill_after_task_authorization(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'runtime-workspace'
    workspace.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    version = skills.propose(str(inbox), BASELINE,
        '---\n{"dependencies":{"capabilities":["document.read"]}}\n---\n# 依赖读取工具', [], [])
    with store.session() as db:
        db.execute('UPDATE skill_versions SET published_by_evaluation=1 WHERE id=?', (version,))
        skills.select(db, str(inbox), version)
    dispatched = Event()

    class Session:
        async def run(self, prompt, on_dispatch=None, *, on_event=None):
            on_dispatch()
            dispatched.set()
            return WorkerResult(text='完成')

        async def close(self):
            pass

    class Runner(PiRunner):
        def __init__(self):
            super().__init__(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)

        async def open_session(self, *, extra_env=None):
            return Session()

    with TestClient(create_app(tmp_path, inbox, 'test-token', Runner()), headers=AUTH) as client:
        task = client.post('/runtime/tasks', json={
            'prompt': '读取工作目录', 'skill_scope': 'research', 'skill_version': version,
            'start_paused': True,
        }).raise_for_status().json()
        task_id = task['task_id']
        expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        authorized = client.post(f'/runtime/tasks/{task_id}/authorize', json={
            'capabilities': ['document.read'], 'expires_at': expires,
        })
        assert authorized.status_code == 200
        assert client.post(f'/runtime/tasks/{task_id}/resume').status_code == 200
        assert dispatched.wait(3)
        assert client.get(f'/runtime/tasks/{task_id}').json()['status'] == 'completed'


def test_managed_runtime_and_evaluation_share_model_slot(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    started = {label: Event() for label in ('first', 'second', 'third', 'evaluation')}
    released = {label: Event() for label in started}
    dispatched = []

    async def work(label):
        if started[label].is_set():
            return
        dispatched.append(label)
        started[label].set()
        await wait_flag(released[label])

    class Adapter:
        def __init__(self, *_args, **_kwargs):
            pass

        async def send(self, messages, tools):
            await work(messages[-1].content)
            return ModelTurn(text='完成')

    class Runner(PiRunner):
        async def budget(self):
            return None

        async def run(self, prompt, on_dispatch=None):
            on_dispatch()
            await work('evaluation')
            text = '{"verdict":"pass","findings":[]}' if '你是独立审查 Agent' in prompt else 'Draft'
            return WorkerResult(text=text)

    monkeypatch.setattr('personal_ai.interfaces.http.api.PiModelAdapter', Adapter)
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=60), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()

        def submit(label):
            return client.post('/runtime/tasks', json={'prompt': label}).raise_for_status().json()['task_id']

        submit('first')
        assert started['first'].wait(3)
        evaluation_id = client.post('/evaluations', json=TRIAL).raise_for_status().json()['id']
        submit('second')
        assert client.get(f'/evaluations/{evaluation_id}').json()['status'] == 'queued'
        released['first'].set()
        assert started['second'].wait(3)
        assert dispatched == ['first', 'second']
        assert client.get(f'/evaluations/{evaluation_id}').json()['status'] == 'queued'

        released['second'].set()
        assert started['evaluation'].wait(3)
        submit('third')
        assert not started['third'].is_set()
        released['evaluation'].set()
        assert started['third'].wait(3)
        released['third'].set()
        assert dispatched == ['first', 'second', 'evaluation', 'third']


def test_background_evaluation_yields_to_queued_tickets_and_waits_for_worker_cleanup(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    release_first, evaluation_started, cleaning_up, release_cleanup = (Event() for _ in range(4))
    calls = []

    async def runner(prompt):
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if 'First formal packet' in prompt:
            calls.append('first')
            await wait_flag(release_first)
        if 'Second formal packet' in prompt:
            calls.append('second')
        if 'Fresh review packet' in prompt:
            calls.append('evaluation')
            evaluation_started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning_up.set()
                await wait_flag(release_cleanup)
        return 'Draft'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'a.md').write_text('First formal packet')
        wait_status(client, 1, 'running')
        response = client.post('/evaluations', json=TRIAL)
        assert response.status_code == 202 and response.json()['status'] == 'queued'
        assert client.get('/evaluations').json()[0]['id'] == 1
        duplicate = client.post('/evaluations', json=TRIAL)
        assert duplicate.status_code == 409 and 'Evaluation 1' in duplicate.json()['detail']
        assert client.post('/evaluations/1/cancel').json()['status'] == 'cancelled'
        assert client.post('/evaluations', json=TRIAL).json()['id'] == 2
        (inbox / 'b.md').write_text('Second formal packet')
        wait_status(client, 2, 'queued')
        release_first.set()
        assert evaluation_started.wait(3)
        assert calls == ['first', 'second', 'evaluation']
        (inbox / 'c.md').write_text('Third formal packet')
        wait_status(client, 3, 'queued')
        assert client.post('/evaluations/2/cancel').json()['status'] == 'cancelling'
        assert cleaning_up.wait(3)
        assert client.get('/evaluations/2').json()['status'] == 'cancelling'
        assert client.get('/tickets/3').json()['status'] == 'queued'
        release_cleanup.set()
        wait_evaluation(client, 2, 'cancelled')
        wait_status(client, 3, 'ready')
        assert client.put('/evaluations/2/cases/1', json={'a': SCORE, 'b': SCORE}).status_code == 409


@pytest.mark.parametrize('model_id', ['original', 'changed'])
def test_restart_keeps_waiting_evaluation_but_never_resumes_started_work(tmp_path, model_id):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []

    async def blocked(_prompt):
        await asyncio.Future()

    async def evaluated(prompt):
        calls.append(prompt)
        await asyncio.Future()

    def server(runner, model):
        return TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03, model_id=model), headers=AUTH)

    with server(blocked, 'original') as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'a.md').write_text('Blocking formal ticket')
        wait_status(client, 1, 'running')
        assert client.post('/evaluations', json=TRIAL).json()['id'] == 1

    with server(evaluated, model_id) as client:
        if model_id == 'original':
            wait_evaluation(client, 1, 'running')
        else:
            result = wait_evaluation(client, 1, 'not_run')
            assert 'model changed' in result['detail'] and not calls
            assert result['diagnostic'] == {'reason': 'evaluation_configuration_changed', 'last_dispatched_case': None}

    if model_id == 'original':
        with server(evaluated, model_id) as client:
            assert wait_evaluation(client, 1, 'interrupted')['completed_cases'] == 0
            assert len(calls) == 1


@pytest.mark.parametrize('restore_backup', [False, True])
def test_failed_evaluation_can_be_manually_retried_after_restart(tmp_path, restore_backup, monkeypatch):
    inbox, state = tmp_path / 'inbox', tmp_path / 'state'
    inbox.mkdir()
    state.mkdir(mode=0o700)
    prompts = []
    draws = iter((0, 1))
    monkeypatch.setattr('personal_ai.evaluation.runner.secrets.randbelow', lambda _: next(draws, 0))

    async def runner(prompt):
        prompts.append(prompt)
        if 'Retry this packet' in prompt and sum('Retry this packet' in item for item in prompts) <= 2:
            raise WorkerError('Pi exceeded the per-call time limit', reason='timeout')
        return 'Completed artifact'

    def server(path):
        return TestClient(create_app(path, inbox, 'test-token', runner, interval=0.03), headers=AUTH)

    with server(state) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        trial = TRIAL | {'cases': [*TRIAL['cases'], {'name': 'retry', 'packet': 'Retry this packet'}]}
        first = client.post('/evaluations', json=trial).raise_for_status().json()['id']
        initial = wait_evaluation(client, first, 'failed')
        assert initial['completed_cases'] == 1

    if restore_backup:
        archive = tmp_path / 'backup'
        backup(state, archive)
        state = tmp_path / 'restored'
        restore(archive, state)
    retry_path = f'/evaluations/{first}/retry'
    with server(state) as client:
        if restore_backup:
            before = len(prompts)
            assert client.post(retry_path).status_code == 409
            assert len(prompts) == before
            assert len(client.get('/evaluations').raise_for_status().json()) == 1
            client.put('/inbox/policy', json=ENABLE).raise_for_status()
        retried = client.post(retry_path).raise_for_status().json()
        assert retried['id'] == first + 1 and retried['status'] == 'queued'
        second = retried['id']
        failed = wait_evaluation(client, second, 'failed')
        assert failed['resumed_from'] == first
        assert failed['usage']['attempted_dispatches'] == 4
        assert failed['usage']['unreported_dispatches'] == 4
        assert failed['usage']['formal_started_runs'] == 2
        assert 'calls' not in failed['usage']
        alert, = [item for item in client.get('/attention').raise_for_status().json()
                  if item['type'] == 'evaluation_failure']
        assert alert['id'] == second
        assert alert['usage'] == failed['usage']
        assert client.post(retry_path).status_code == 409

        final = client.post(f'/evaluations/{second}/retry').raise_for_status().json()['id']
        completed = wait_evaluation(client, final, 'succeeded')
        assert completed['completed_cases'] == 2
        assert sum('Fresh review packet' in prompt for prompt in prompts) == 2
        retry_prompts = [prompt for prompt in prompts if 'Retry this packet' in prompt]
        assert retry_prompts[:3] == [retry_prompts[0]] * 3
        assert retry_prompts[3] != retry_prompts[0]
        assert all('mapping' not in case for case in completed['cases'])
        assert completed['cases'][0] == initial['cases'][0]
        assert completed['usage']['attempted_dispatches'] == len(prompts) == 6
        assert completed['usage']['formal_started_runs'] == 3
        assert 'calls' not in completed['usage']
        report = export_evaluation_report(completed, tmp_path / 'reports')
        usage = json.loads((report / 'evaluation-report.json').read_text())
        assert usage['total_usage']['attempted_dispatches'] == 6
        assert usage['formal_evaluation']['started_runs'] == 3
        assert set(usage['case_usage']['1']) == {'a', 'b'}
        for evaluation_id, successor, dispatches in ((first, second, 3), (second, final, 4)):
            previous = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
            assert previous['status'] == 'failed' and previous['continued_by'] == successor
            assert previous['usage']['attempted_dispatches'] == dispatches
        assert len(client.get('/evaluations').raise_for_status().json()) == 3
        assert client.post(f'/evaluations/{final}/retry').status_code == 409


def test_evaluation_retry_reuses_completed_arm_after_restart(tmp_path, monkeypatch):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    monkeypatch.setattr('personal_ai.evaluation.runner.secrets.randbelow', lambda _: 0)
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if len(prompts) == 2:
            raise WorkerError('Pi exceeded the per-call time limit', reason='timeout')
        return f'Artifact {len(prompts)}'

    def server():
        return TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH)

    with server() as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        initial = client.post('/evaluations', json=TRIAL).raise_for_status().json()['id']
        failed = wait_evaluation(client, initial, 'failed')
        assert failed['completed_cases'] == 0 and failed['cases'] == []

    with server() as client:
        resumed = client.post(f'/evaluations/{initial}/retry').raise_for_status().json()['id']
        evaluation = wait_evaluation(client, resumed)
        assert len(prompts) == 3
        assert prompts[2] == prompts[1]
        assert evaluation['cases'][0]['artifacts'] == {'a': 'Artifact 1', 'b': 'Artifact 3'}
        assert evaluation['usage']['attempted_dispatches'] == 3


@pytest.mark.parametrize(('reason', 'reported_reason'), [
    ('timeout', 'model_timeout'), ('replay_tool_budget_exhausted', 'replay_tool_budget_exhausted'),
])
def test_failed_evaluation_is_visible_in_attention_without_restarting(tmp_path, reason, reported_reason):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()

    async def runner(prompt):
        message = 'Pi exceeded the per-call time limit' if reason == 'timeout' else '回放工具额度已用完'
        raise WorkerError(message, reason=reason)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        evaluation = client.post('/evaluations', json=TRIAL).raise_for_status().json()
        failed = wait_evaluation(client, evaluation['id'], 'failed')
        alert, = [item for item in client.get('/attention').raise_for_status().json()
                  if item['type'] == 'evaluation_failure']
        assert alert['id'] == failed['id']
        assert alert['diagnostic']['reason'] == reported_reason
        if reason == 'timeout':
            assert f'--source research retry-evaluation {failed["id"]}' in alert['action']
        else:
            assert '重跑沿用当前余额' in alert['action']
        assert client.get(f'/evaluations/{evaluation["id"]}').json()['status'] == 'failed'



@pytest.mark.parametrize('terminal_status', ['cancelled', 'interrupted', 'failed'])
def test_unfinished_evaluation_keeps_completed_blind_cases(tmp_path, terminal_status):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    second_started, fail = Event(), Event()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if 'Incomplete case packet' in prompt:
            second_started.set()
            await wait_flag(fail)
            raise WorkerError('Pi exceeded the per-call time limit', reason='timeout')
        return 'Completed artifact'

    trial = TRIAL | {'cases': [*TRIAL['cases'], {'name': 'second', 'packet': 'Incomplete case packet'}]}

    def server():
        return TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH)

    with server() as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        client.post('/evaluations', json=trial).raise_for_status()
        assert second_started.wait(3)
        running = wait_evaluation(client, 1, 'running')
        assert running['completed_cases'] == 1 and len(running['cases']) == 1
        assert running['active_stages'] == [{'case': 2, 'stage': 'Execution'}]
        assert running['cases'][0]['artifacts'] == {'a': 'Completed artifact', 'b': 'Completed artifact'}
        assert 'mapping' not in running['cases'][0] and 'calls' not in running['usage']
        if terminal_status == 'cancelled':
            client.post('/evaluations/1/cancel').raise_for_status()
        elif terminal_status == 'failed':
            fail.set()
        if terminal_status != 'interrupted':
            wait_evaluation(client, 1, terminal_status)

    with server() as client:
        result = wait_evaluation(client, 1, terminal_status)
        assert result['completed_cases'] == 1 and result['total_cases'] == 2
        assert 'active_stages' not in result
        assert result['cases'] == running['cases'] and not result['complete']
        assert client.put('/evaluations/1/cases/1', json={'a': SCORE, 'b': SCORE}).status_code == 409
        assert len(calls) == 3
        diagnostic = doctor(tmp_path, evaluation=1)['confirmed']['evaluation']
        assert diagnostic['last_dispatched_case'] == 2 and diagnostic['completed_cases'] == 1
        fields = {'id', 'status', 'completed_cases', 'reason', 'last_dispatched_case'}
        if terminal_status == 'failed':
            fields.add('failed_dispatches')
            assert diagnostic['failed_dispatches'] == [
                {'case': 2, 'stage': 'Execution', 'stop_reason': 'timeout'},
            ]
        assert set(diagnostic) == fields
        if terminal_status in {'failed', 'interrupted'}:
            assert result['diagnostic'] == {key: value for key, value in diagnostic.items()
                                            if key not in {'id', 'status', 'completed_cases'}}
        else:
            assert 'diagnostic' not in result
            assert not any(item['type'] == 'evaluation_failure'
                           for item in client.get('/attention').raise_for_status().json())


@pytest.mark.parametrize('change', ['holdout', 'authorization'])
def test_queued_evaluation_is_rechecked_before_sending_material(tmp_path, change):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    release = Event()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if 'Blocking formal ticket' in prompt:
            await wait_flag(release)
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return 'Draft'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'a.md').write_text('Blocking formal ticket')
        wait_status(client, 1, 'running')
        assert client.post('/evaluations', json=TRIAL).json()['status'] == 'queued'
        if change == 'holdout':
            (inbox / 'b.md').write_text(TRIAL['cases'][0]['packet'])
        else:
            client.put('/inbox/policy', json={'enabled': False}).raise_for_status()
            client.put('/inbox/policy', json=ENABLE).raise_for_status()
        release.set()
        result = wait_evaluation(client, 1, 'not_run')
        assert ('评测案例与历史工单材料重复' if change == 'holdout' else 'withdrawn') in result['detail']
        reason = 'evaluation_holdout_duplicate' if change == 'holdout' else 'authorization_withdrawn'
        assert result['diagnostic'] == {'reason': reason, 'last_dispatched_case': None}
        assert not any(p.startswith('你是研究执行 Agent。') for p in calls)


@pytest.mark.parametrize('change', ['revoke', 'reject', 'context'])
def test_candidate_evaluation_checks_eligibility_before_saving_final_case(tmp_path, change):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    final_reviews_started, release_review = Event(), Event()
    evaluating = False
    final_review_count = 0

    async def runner(prompt):
        nonlocal final_review_count
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            return json.dumps(PATCH)
        if '你是独立审查 Agent' in prompt:
            if evaluating and 'Historical packet two' in prompt:
                final_review_count += 1
                if final_review_count == 2:
                    final_reviews_started.set()
                await wait_flag(release_review)
            return '{"verdict":"pass","findings":[]}'
        return 'Draft'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        for ticket, packet in enumerate(('Historical packet one', 'Historical packet two'), 1):
            (inbox / f'{ticket}.md').write_text(packet)
            wait_status(client, ticket, 'ready')
            client.post(f'/tickets/{ticket}/feedback', json={
                'decision': 'accept', 'reason': '先给出来源日期',
            }).raise_for_status()
        trial = CANDIDATE_TRIAL | {'real_holdouts': True}
        candidate = client.post('/skills', json={'ticket_ids': [1], 'allow_feedback_sharing': True,
                                                 'explicit_change': '先给出日期', 'trial': trial}).raise_for_status().json()
        if change == 'context':
            client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        evaluating = True
        path = f"/skills/{candidate['id']}"
        evaluation_id = client.post(path + '/evaluation', json=trial).raise_for_status().json()['id']
        assert final_reviews_started.wait(3)
        if change == 'revoke':
            client.put('/inbox/policy', json={'enabled': False}).raise_for_status()
            client.put('/inbox/policy', json=ENABLE).raise_for_status()
        elif change == 'context':
            client.post('/memories', json={'key': 'format', 'kind': 'preference', 'scope': 'global',
                                           'text': 'Start the research brief with its key finding'}).raise_for_status()
        else:
            client.put(path + '/decision', json={'decision': 'reject'}).raise_for_status()
        release_review.set()
        failed = wait_evaluation(client, evaluation_id, 'failed')
        expected = 'no longer eligible' if change == 'reject' else 'authorization or context changed'
        assert expected in failed['detail']
        if change == 'context':
            retry = client.post(f'/evaluations/{evaluation_id}/retry')
            assert retry.status_code == 409
            assert '版本或上下文已变化' in retry.json()['detail']
            assert len(client.get('/evaluations').raise_for_status().json()) == 1

        assert failed['completed_cases'] == 3
        assert all('mapping' not in case for case in failed['cases'])
        assert client.put(f'/evaluations/{evaluation_id}/cases/1', json={'a': SCORE, 'b': SCORE}).status_code == 409
        assert client.put(path + '/decision', json={'decision': 'approve', 'evaluation_id': evaluation_id}).status_code == 409


def test_paired_evaluation_uses_the_same_review_model_for_both_arms(tmp_path):
    from personal_ai.evaluation.runner import Case, Evaluations

    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    case = Case(name='回放', packet='已完成交付。')
    number = evaluations.submit({}, 'writer', str(tmp_path), 1)
    issued = []

    async def writer(prompt):
        issued.append(('writer', prompt))
        return '已完成交付。'

    async def reviewer(prompt):
        issued.append(('reviewer', prompt))
        return json.dumps({'verdict': 'pass', 'findings': []})

    asyncio.run(evaluations.compare(
        number, [(case, 'holdout')], writer, 'writer', '基线规则', '候选规则', ['base', 'candidate'],
        contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})],
        check_context=lambda *_: None, checks='如实写交付结果', budget=None,
        review_model=(reviewer, 'reviewer', None),
    ))
    assert [role for role, _ in issued].count('writer') == 2
    assert [role for role, _ in issued].count('reviewer') == 2
    with store.session() as db:
        rows = db.execute("SELECT arm,stage,model FROM model_calls WHERE owner=? ORDER BY arm,stage", (number,)).fetchall()
    assert [tuple(row) for row in rows] == [('a', 'Execution', 'writer'), ('a', 'Review', 'reviewer'),
                                            ('b', 'Execution', 'writer'), ('b', 'Review', 'reviewer')]


@pytest.mark.parametrize('timeout_stage', ['revision', 're-review'])
def test_evaluation_retains_initial_reviews_across_resume_and_hides_them_until_scored(tmp_path, monkeypatch, timeout_stage):
    from personal_ai.evaluation.runner import Case, Evaluations, PairScores

    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    case = Case(name='回放', packet='已完成交付。')
    number = evaluations.submit({}, 'writer', str(tmp_path), 1)
    initial = {'verdict': 'revise', 'findings': ['补充交付结果']}
    final = {'verdict': 'pass', 'findings': []}
    stages = []
    fail_once = True

    async def writer(prompt):
        nonlocal fail_once
        stage = 'revision' if '逐条将审查意见' in prompt else 'draft'
        stages.append(stage)
        if stage == 'revision':
            assert '逐节核对完整修订稿，包括初审未提及的部分' in prompt
            if timeout_stage == stage and fail_once:
                fail_once = False
                raise WorkerError('测试超时', reason='timeout')
        return '修订稿' if stage == 'revision' else '草稿'

    async def reviewer(prompt):
        nonlocal fail_once
        if '"draft": "草稿"' in prompt:
            stages.append('review')
            return json.dumps(initial)
        stages.append('re-review')
        if timeout_stage == 're-review' and fail_once:
            fail_once = False
            raise WorkerError('测试超时', reason='timeout')
        return json.dumps(final)

    async def compare(evaluation_id):
        await evaluations.compare(
            evaluation_id, [(case, 'holdout')], writer, 'writer', '基线规则', '候选规则', ['base', 'candidate'],
            contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})],
            check_context=lambda *_: None, checks='如实写交付结果', budget=None, resume_cases=True,
            review_model=(reviewer, 'reviewer', None),
        )

    with pytest.raises(WorkerError, match='测试超时'):
        asyncio.run(compare(number))
    metadata, _ = evaluations.pending_request(number)
    arms = list(metadata['_checkpoint']['0']['arms'].values())
    assert all(arm['initial_review'] == initial for arm in arms)
    assert sum('assessment' in arm for arm in arms) == 1
    monkeypatch.setattr('personal_ai.evaluation.runner.REVISION_CHECK', '下一版本的修订检查要求')
    stages.clear()
    with store.session() as db:
        store.add_dispatch_budget(db, 'evaluation', number, 1)
    asyncio.run(compare(number))
    assert stages == (['revision', 're-review'] if timeout_stage == 'revision' else ['re-review'])
    blind_case, = evaluations.get(number)['cases']
    assert 'mapping' not in blind_case and 'initial_reviews' not in blind_case
    result = evaluations.score(number, 1, PairScores(a=SCORE, b=SCORE))
    revealed_case, = result['cases']
    assert result['complete']
    assert revealed_case['initial_reviews'] == {'a': initial, 'b': initial}
    assert revealed_case['reviews'] == {'a': final, 'b': final}
