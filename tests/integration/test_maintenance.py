import fcntl
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from personal_ai.evaluation import Evaluations
from personal_ai.domain.calls import ToolCall
from personal_ai.domain.session import Message
from personal_ai.personalization.memory import Memory, MemoryValue
from personal_ai.skills.auto_revision import AutoRevisions
from personal_ai.skills.registry import BASELINE, WEEKLY, SkillVersions
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.knowledge.wiki import Topic, Wiki, WikiReview
from personal_ai.observability.diagnostics import copy_state, doctor
from personal_ai.policy import PermissionBroker
from personal_ai.runtime.recovery import RuntimeRecovery


def cli(*args):
    # The isolation runner supplies its mounted site-packages through PYTHONPATH.
    pythonpath = os.pathsep.join(filter(None, ('src', os.environ.get('PYTHONPATH'))))
    return subprocess.run([sys.executable, '-m', 'personal_ai', *map(str, args)],
                          cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=10,
                          env={'PYTHONPATH': pythonpath, 'PYTHONDONTWRITEBYTECODE': '1'})


def test_cli_restore_requires_fresh_weekly_publication_authorization_and_explicit_resume(tmp_path):
    state, archive, target = (tmp_path / name for name in ('state', 'backup', 'restored'))
    state.mkdir(mode=0o700)
    (state / 'service.lock').touch(mode=0o600)
    scope, project = str(tmp_path / 'inbox'), '甲项目'
    store = Store(state / 'tickets.sqlite3')
    Memory(store)
    Evaluations(store)
    skills, revisions = SkillVersions(store, WEEKLY), AutoRevisions(store)
    store.configure_inbox(scope, 'weekly')
    store.set_auto(scope, True, daily_limit=10)
    models = {'candidate': 'test'}
    plan = {'configured': models}
    original_policy = revisions.configure(scope, project, WEEKLY, True, models=models)
    from personal_ai.skills.library import SkillLibrary
    from personal_ai.skills.package_revision import PackageCandidates
    library = SkillLibrary(store)
    PackageCandidates(library)
    package_source = tmp_path / 'personal-skill'
    package_source.mkdir()
    (package_source / 'SKILL.md').write_text('# 个人技能\n按主题解释。')
    installed = library.install_local(package_source, personal=True)
    library.revision_policy(project, installed['version'], enabled=True, expected_revision=0)
    with store.session() as db:
        candidate = db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
                               ('restore-fixture', installed['version'], '{}')).lastrowid
        db.execute('''INSERT INTO skill_package_revision_controls
            (candidate,state,authorized,epoch,model_selection,call_limit) VALUES (?,'queued',1,1,'{}',4)''', (candidate,))

    revisions.configure(scope, '乙项目', WEEKLY, True)
    ticket = store.ingest(f'{scope}/sample.md', 'digest', '已验收材料', WEEKLY)
    store.change(ticket, 'observed', 'running', draft='周报')
    store.change(ticket, 'running', 'ready')
    store.change(ticket, 'ready', 'accepted', feedback='通过')

    revisions.enqueue(skills, scope, project, 'test', '按工作分组。', ticket, model_plan=plan)
    previous = revisions.claim(scope, 'test')
    # 备份恢复夹具包含新版发布门禁要求的冻结计划与候选审查摘要。
    from personal_ai.workflows.weekly import CHECKS
    from personal_ai.workflows.weekly.validation_plan import validation_input_digest

    validation_plan = {
        'inputs_sha256': validation_input_digest(skills.get(previous['parent'])['markdown'], previous['feedback'], CHECKS),
        'assertions': [{'name': '格式', 'condition': '按工作分组。', 'delivery': '草稿',
                        'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '按工作分组。'}]}],
    }
    published = revisions.publish(skills, previous, {
        'validation_plan': validation_plan,
        'reviewed_candidate_digest': sha256('已发布版本'.encode()).hexdigest(),
        'candidate': '已发布版本', 'validation_cases': [{'name': '格式'}], 'verified': ['格式'],
        'samples': {'格式': '一份样稿'}, 'sample_reviews': {'格式': {'verdict': 'pass', 'findings': []}},
    }, '已验收材料')
    job = revisions.enqueue(skills, scope, project, 'test', '摘要使用列表。', ticket, model_plan=plan)
    running = revisions.claim(scope, 'test')
    queued = revisions.enqueue(skills, scope, '乙项目', 'test', '调整标题。', ticket)
    checkpoint = {'candidate': '已保存候选'}
    revisions.save(running, checkpoint)
    call = store.start_call('skill_auto_revision', job['id'], 1, '', 'test', 'Weekly validation review',
                            budget=(job['id'], 'validation', 3), automatic=True)

    for command, destination, path in [('backup', state, archive), ('restore', target, archive)]:
        result = cli('--state', destination, command, path)
        assert result.returncode == 0, result.stderr

    recovered = Store(target / 'tickets.sqlite3')
    recovered_skills, recovered_revisions = SkillVersions(recovered, WEEKLY), AutoRevisions(recovered)
    with recovered.session() as db:
        policy = recovered_revisions.policy(db, scope, project, WEEKLY)
        saved = recovered_revisions.read(db, job['id'])
        assert policy == original_policy | {'enabled': False, 'epoch': original_policy['epoch'] + 1}
        package_policy = db.execute('SELECT enabled,revision FROM installed_skill_revision_policies').fetchone()
        assert (package_policy['enabled'], package_policy['revision']) == (0, 2)
        package_control = db.execute('SELECT * FROM skill_package_revision_controls WHERE candidate=?', (candidate,)).fetchone()
        assert (package_control['authorized'], package_control['epoch'], package_control['state']) == (0, 2, 'waiting')
        assert package_control['error'] == 'authorization_required_after_restore'

        assert recovered_revisions.read(db, previous['id'])['status'] == 'published'
        assert recovered_revisions.read(db, queued['id'])['status'] == 'waiting'
        assert saved['status'] == 'waiting'
        assert saved['diagnostic'] == 'authorization_required_after_restore'
        assert saved['checkpoint'] == checkpoint and saved['model_plan'] == plan
        assert db.execute('SELECT stop_reason FROM model_calls WHERE id=?', (call,)).fetchone()[0] == 'interrupted'
        usage = recovered.usage(db, 'skill_auto_revision', job['id'], reveal=True)
        assert usage['attempted_dispatches'] == usage['unreported_dispatches'] == 1
    assert recovered_skills.project_binding(scope, project) == published
    with store.session() as db:
        assert revisions.policy(db, scope, project, WEEKLY) == original_policy
        assert revisions.read(db, job['id'])['status'] == 'running'
        assert revisions.read(db, queued['id'])['status'] == 'queued'

    recovered.set_auto(scope, True)
    assert recovered_revisions.claim(scope, 'test') is None
    with pytest.raises(StateConflict, match='当前发布授权'):
        recovered_revisions.resume(recovered_skills, scope, job['id'])
    recovered_revisions.configure(scope, project, WEEKLY, True)
    assert recovered_revisions.claim(scope, 'test') is None
    resumed = recovered_revisions.resume(recovered_skills, scope, job['id'])
    assert resumed['checkpoint'] == checkpoint and resumed['generation'] == job['generation'] + 1
    assert recovered_revisions.claim(scope, 'test')['id'] == job['id']


def test_backup_omits_write_diff_even_without_edit_snapshots(tmp_path):
    state, archive = tmp_path / 'state', tmp_path / 'archive'
    state.mkdir()
    archive.mkdir()
    store = Store(state / 'tickets.sqlite3')
    Memory(store)
    SkillVersions(store)
    Evaluations(store)
    runtime = RuntimeStore(store)
    task = runtime.create_task('Write draft')
    session = runtime.create_session(task)
    marker = 'PRIVATE-WRITE-DIFF-FIXTURE'
    runtime.record_tool_call(task, session, ToolCall('write-1', 'write'),
                             edit_preview={'path': '/draft.md', 'diff': f'+{marker}'})

    copy_state(state, archive)

    assert marker.encode() not in (archive / 'tickets.sqlite3').read_bytes()
    recovered = RuntimeStore(Store(archive / 'tickets.sqlite3'))
    preview, = recovered.edit_previews(task, tool='write')
    assert preview['path'] == '/draft.md' and 'diff' not in preview
    assert runtime.edit_previews(task, tool='write')[0]['diff'] == f'+{marker}'


def test_cli_offline_backup_restore_and_read_only_diagnostics(tmp_path):
    state, target, archive = (tmp_path / name for name in ('state', 'restored', 'backup'))
    state.mkdir(mode=0o700)
    (state / 'pi').mkdir()
    secret, material = 'NOT-A-REAL-CREDENTIAL', 'Private-looking authored sample for the test only.'
    (state / 'api.token').write_text(secret)
    (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {'apiKey': secret}}}))
    lock = state / 'service.lock'
    lock.touch()
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'a.md').write_text(material)

    store = Store(state / 'tickets.sqlite3')
    memory = Memory(store)
    SkillVersions(store)
    evaluations = Evaluations(store)
    store.set_auto(inbox, True, daily_limit=15)
    memory.set_sharing(inbox, 'test', True)
    clock = [datetime.now().astimezone().replace(hour=9, minute=0, second=0, microsecond=0)]
    chat = ProactiveChatRecords(store, clock=lambda: clock[0], interval=lambda low, high: low)
    chat.configure(enabled=True)
    clock[0] += timedelta(hours=2)
    greeting = chat.reserve()
    chat_call = store.start_call('daily_chat', greeting, 1, '', 'test', 'Chat', automatic=True)
    store.finish_call(chat_call, 'completed', 16, 0.25)
    chat.complete(greeting, '备份前保存的招呼')
    clock[0] += timedelta(hours=2)
    memory.remember(MemoryValue(key='format', text='Concise', scope='global', kind='preference'))
    digest = sha256(material.encode()).hexdigest()
    ticket = store.ingest(str(inbox / 'a.md'), digest, material, BASELINE, auto_model='test')
    store.claim(inbox)
    call_id = store.start_call('ticket', ticket, 1, '', 'test', 'Review')
    store.finish_call(call_id, 'completed', None, 0.25)
    store.change(ticket, 'running', 'ready', draft=material, review='{"verdict":"pass","findings":[]}')
    Wiki(state / 'wiki', inbox).write(
        Topic(slug='sample', title='Sample', tags=[], related=[], summary=material, excerpt=material),
        store.get(ticket), WikiReview(verdict='pass', reason='Supported'))
    waiting = store.ingest(str(inbox / 'b.md'), digest, material, BASELINE, auto_model='test')
    queued_eval = evaluations.submit({'trial': {}}, 'test', str(inbox), 2)
    active_repair = store.start_repair('skill_candidate', inbox)
    record = {'attempt': 1, 'status': 'failed', 'error': 'invalid_format_proposal'}
    store.record_repair_attempt(active_repair, record)
    first_dispatch = store.start_call('repair', active_repair, 1, '', 'test', 'Skill candidate')
    store.finish_call(first_dispatch, 'completed', 12, 0.25)
    store.start_call('repair', active_repair, 2, '', 'test', 'Skill candidate')
    queued_repair = store.start_repair('harness_review_format', inbox)
    with store.session() as db:
        db.execute("UPDATE repair_runs SET status='queued' WHERE id=?", (queued_repair,))
    reviewable = store.start_repair('skill_candidate', inbox)
    store.finish_repair(reviewable, 'needs_review')
    runtime = RuntimeStore(store)
    runtime_task = runtime.create_task('编辑内容')
    runtime_session = runtime.create_session(runtime_task)
    completed_call = runtime.start_model_call(runtime_task, runtime_session, 1)
    runtime.finish_model_call(completed_call, status='completed', stop_reason='tool_use', tokens=12)
    pending_call = runtime.start_model_call(runtime_task, runtime_session, 2)
    permission = PermissionBroker()
    permission.authorize({'artifact.edit', 'document.read'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                         read_files=[str(inbox / 'a.md')])
    runtime.set_permission(runtime_task, permission, session_id=runtime_session,
                           event_type='permission_authorized')
    runtime.record_tool_call(runtime_task, runtime_session, ToolCall('edit-1', 'edit', {}),
                             status='dispatched', side_effect='filesystem', edit_preview={'diff': f'-{secret}'},
                             edit_snapshot=secret.encode())

    sqlite_before = store.path.read_bytes()
    with lock.open('rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = cli('--state', state, 'doctor', '--ticket', ticket, '--evaluation', queued_eval)
        assert report.returncode == 0, report.stderr
        checks = json.loads(report.stdout)['confirmed']
        assert checks['service_lock'] == 'held'
        assert checks['ticket']['last_saved_stage'] == 'final_review_saved'
        assert checks['ticket']['last_dispatch'] == {'stage': 'Review', 'stop_reason': 'completed'}
        assert checks['evaluation']['status'] == 'queued'
        assert checks['pi']['custom_models'] == 'readable'
        assert secret not in report.stdout and material not in report.stdout
        refused = cli('--state', state, 'backup', archive)
        assert refused.returncode != 0 and 'Stop the service' in refused.stderr and not archive.exists()
    assert store.path.read_bytes() == sqlite_before

    saved = cli('--state', state, 'backup', archive)
    assert saved.returncode == 0, saved.stderr
    assert json.loads(saved.stdout)['records'] == {'tickets': 2, 'memories': 1, 'skill_versions': 1, 'evaluations': 1}
    assert {path.name for path in archive.iterdir()} == {'tickets.sqlite3', 'wiki'}
    assert secret.encode() not in (archive / 'tickets.sqlite3').read_bytes()
    restored = cli('--state', target, 'restore', archive)
    assert restored.returncode == 0, restored.stderr
    assert json.loads(restored.stdout)['wiki_versions'] == 1
    assert target.stat().st_mode & 0o077 == 0
    assert not (target / 'api.token').exists() and not (target / 'pi').exists()

    recovered = Store(target / 'tickets.sqlite3')
    recovered_chat = ProactiveChatRecords(recovered, clock=lambda: clock[0], interval=lambda low, high: low)
    assert recovered_chat.get()['enabled'] == 0
    assert recovered_chat.messages() == chat.messages()
    assert recovered_chat.get()['usage']['reported_tokens'] == 16
    assert recovered_chat.get()['unanswered_count'] == 1
    assert recovered_chat.get()['generated_count'] == chat.get()['generated_count'] == 1
    assert recovered_chat.get()['next_due_at'] is None
    assert recovered.automatic_usage() == store.automatic_usage()
    assert recovered_chat.reserve() is None
    assert chat.get()['enabled'] == 1
    recovered_chat.configure(enabled=True)
    assert recovered_chat.reserve() is None
    preview, = runtime.edit_previews(runtime_task)
    assert runtime.read_artifact(runtime_task, preview['snapshot_artifact_id'])['content'] == secret
    recovered_runtime = RuntimeStore(recovered)
    restored_preview, = recovered_runtime.edit_previews(runtime_task)
    assert 'snapshot_artifact_id' not in restored_preview and 'diff' not in restored_preview
    assert runtime.permission_broker(runtime_task).effective_state == 'authorized'
    assert recovered_runtime.permission_broker(runtime_task) == PermissionBroker(state='revoked')
    calls = recovered_runtime.model_calls(runtime_task)
    assert [(call['id'], call['status'], call['tokens']) for call in calls] == [
        (completed_call, 'completed', 12), (pending_call, 'interrupted', None),
    ]
    assert calls[1]['stop_reason'] == 'interrupted' and calls[1]['finished_at'] is not None
    assert runtime.model_calls(runtime_task)[1]['status'] == 'started'
    assert [event['type'] for event in recovered_runtime.events(runtime_task)][-4:] == [
        'permission_authorized', 'approval_decision', 'permission_revoked', 'model_calls_interrupted',
    ]
    assert recovered_runtime.tool_calls(runtime_task)[0]['status'] == 'dispatched'
    assert RuntimeRecovery(recovered_runtime).prepare(runtime_task).status == 'awaiting_user'
    assert recovered_runtime.pending_confirmation(runtime_task)['call_id'] == 'edit-1'
    events = [item for item in recovered_runtime.events(runtime_task) if item['type'] == 'model_calls_interrupted']
    assert len(events) == 1 and events[0]['detail'] == {'count': 1}
    assert recovered_runtime.model_call_progress(runtime_session) == (2, 2)
    assert recovered.get(ticket)['draft'] == material
    assert recovered.get(ticket)['usage']['calls'][0]['stage'] == 'Review'
    assert Wiki(target / 'wiki', inbox).current('sample')['summary'] == material
    assert SkillVersions(recovered).get(BASELINE)['markdown'] == SkillVersions(store).get(BASELINE)['markdown']
    assert not recovered.auto_enabled(inbox) and not Memory(recovered).sharing(inbox, 'test')
    assert recovered.get(waiting)['status'] == 'observed'
    assert Evaluations(recovered).get(queued_eval)['status'] == 'not_run'
    for repair_id in (active_repair, queued_repair):
        repair = recovered.get_repair(repair_id)
        assert (repair['status'], repair['error']) == ('interrupted', 'authorization_required_after_restore')
    running_record = recovered.get_repair(active_repair)
    assert running_record['history'] == [record]
    calls = running_record['usage']['calls']
    assert [call['stop_reason'] for call in calls] == ['completed', 'interrupted']
    assert calls[0]['tokens'] == 12 and calls[1]['tokens'] is None
    assert recovered.get_repair(reviewable)['status'] == 'needs_review'
    assert recovered.claim_review_format_repair() is None
    assert store.get_repair(active_repair)['status'] == 'running'
    assert store.get_repair(queued_repair)['status'] == 'queued'
    assert store.auto_enabled(inbox) and memory.sharing(inbox, 'test')
    assert store.get(waiting)['status'] == 'queued'
    assert cli('--state', target, 'restore', archive).returncode != 0
    assert recovered.get(ticket)['draft'] == material


@pytest.mark.parametrize('legacy_runtime', [False, True])
def test_restore_accepts_backups_without_runtime_permission_expiry(tmp_path, legacy_runtime):
    archive = tmp_path / 'backup'
    archive.mkdir(mode=0o700)
    store = Store(archive / 'tickets.sqlite3')
    Memory(store)
    SkillVersions(store)
    Evaluations(store)
    if legacy_runtime:
        runtime = RuntimeStore(store)
        task_id = runtime.create_task('旧任务')
        with store.session() as db:
            db.execute('ALTER TABLE runtime_permissions DROP COLUMN expires_at')
            db.execute("UPDATE runtime_permissions SET state='authorized',capabilities='[\"document.read\"]'")

    target = tmp_path / 'restored'
    result = cli('--state', target, 'restore', archive)
    assert result.returncode == 0, result.stderr
    if legacy_runtime:
        recovered = RuntimeStore(Store(target / 'tickets.sqlite3'))
        assert recovered.permission_broker(task_id) == PermissionBroker(state='revoked')



def test_doctor_distinguishes_static_model_configuration_states(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    (state / 'pi').mkdir(mode=0o700)
    (state / 'pi/models.json').write_text(json.dumps({'providers': {
        'ready': {
            'api': 'openai-responses', 'baseUrl': 'https://relay.example/v1',
            'apiKey': '$READY_KEY', 'models': [{'id': 'model-a'}],
        },
        'missing': {
            'api': 'anthropic-messages', 'baseUrl': 'https://relay.example',
            'apiKey': '$MISSING_KEY', 'models': [{'id': 'model-b'}],
        },
        'invalid': {
            'api': 'unknown-protocol', 'baseUrl': 'not-an-url',
            'apiKey': '$READY_KEY', 'models': [],
        },
    }}))
    monkeypatch.setenv('READY_KEY', 'fixture-only')

    configuration = doctor(state)['confirmed']['pi']['model_configuration']

    assert configuration['status'] == 'invalid'
    providers = {item['name']: item for item in configuration['providers']}
    assert providers['ready']['status'] == 'ready'
    assert providers['ready']['credential'] == 'configured'
    assert providers['ready']['credential_env'] == 'READY_KEY'
    assert providers['missing']['status'] == 'missing_credential'
    assert providers['missing']['credential'] == 'missing'
    assert providers['missing']['credential_env'] == 'MISSING_KEY'
    assert providers['invalid']['status'] == 'invalid_base_url'
    assert providers['invalid']['protocol_status'] == 'unsupported'


def test_doctor_marks_valid_static_model_configuration_without_network_probe(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    (state / 'pi').mkdir(mode=0o700)
    (state / 'pi/models.json').write_text(json.dumps({'providers': {
        'fixture': {
            'api': 'openai-completions', 'baseUrl': 'http://127.0.0.1:1/v1',
            'apiKey': '$FIXTURE_KEY', 'models': [{'id': 'fixture'}],
        },
    }}))
    monkeypatch.setenv('FIXTURE_KEY', 'fixture-only')

    configuration = doctor(state)['confirmed']['pi']['model_configuration']

    assert configuration == {
        'status': 'ready',
        'providers': [{
            'name': 'fixture', 'status': 'ready', 'protocol': 'openai-completions',
            'protocol_status': 'supported', 'credential_env': 'FIXTURE_KEY',
            'credential': 'configured', 'model_count': 1,
        }],
    }



def test_doctor_finds_environment_generated_model_configuration(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    config_dir = state / 'configured-models' / ('a' * 64)
    config_dir.mkdir(mode=0o700, parents=True)
    (config_dir / 'models.json').write_text(json.dumps({'providers': {
        'personal-deepseek': {
            'api': 'openai-completions', 'baseUrl': 'https://api.deepseek.com',
            'apiKey': '$DEEPSEEK_API_KEY', 'models': [{'id': 'deepseek-flash'}],
        },
    }}))
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture-only')

    pi = doctor(state)['confirmed']['pi']

    assert pi['custom_models'] == 'readable'
    assert pi['model_configurations'][0]['path'] == (
        'configured-models/' + 'a' * 64 + '/models.json')
    assert pi['model_configuration']['status'] == 'ready'



def test_doctor_lists_legacy_and_generated_model_configurations(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    legacy = state / 'pi'
    legacy.mkdir(mode=0o700)
    (legacy / 'models.json').write_text(json.dumps({'providers': {
        'legacy': {
            'api': 'openai-completions', 'baseUrl': 'https://legacy.example/v1',
            'apiKey': '$LEGACY_KEY', 'models': [{'id': 'legacy-model'}],
        },
    }}))
    generated = state / 'configured-models' / ('b' * 64)
    generated.mkdir(mode=0o700, parents=True)
    (generated / 'models.json').write_text(json.dumps({'providers': {
        'generated': {
            'api': 'openai-responses', 'baseUrl': 'https://generated.example/v1',
            'apiKey': '$GENERATED_KEY', 'models': [{'id': 'generated-model'}],
        },
    }}))
    monkeypatch.setenv('LEGACY_KEY', 'fixture-only')
    monkeypatch.setenv('GENERATED_KEY', 'fixture-only')

    pi = doctor(state)['confirmed']['pi']

    assert pi['custom_models'] == 'readable'
    assert [item['path'] for item in pi['model_configurations']] == [
        'pi/models.json', 'configured-models/' + 'b' * 64 + '/models.json']
    assert [item['diagnostic']['status'] for item in pi['model_configurations']] == ['ready', 'ready']


def test_doctor_hides_unclassified_failure_and_does_not_create_state(tmp_path):
    location = tmp_path / 'absent'
    missing = cli('--state', location, 'doctor')
    assert json.loads(missing.stdout)['confirmed']['state'] == 'missing_or_not_private'
    assert not location.exists()
    location.mkdir(mode=0o700)
    store = Store(location / 'tickets.sqlite3')
    Memory(store)
    SkillVersions(store)
    Evaluations(store)
    ticket = store.ingest('/tmp/a.md', 'digest', 'raw source', BASELINE)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE tickets SET status='failed', error='private diagnostic input' WHERE id=?", (ticket,))
    report = cli('--state', location, 'doctor', '--ticket', ticket)
    assert report.returncode == 0, report.stderr
    assert 'private diagnostic input' not in report.stdout
    assert json.loads(report.stdout)['confirmed']['ticket']['reason'] == 'unclassified'


@pytest.mark.parametrize('operation', ['restart', 'restore'])
@pytest.mark.parametrize('outcome', ['legacy', 'missing', 'running', 'completed', 'failed', 'followup_completed',
                                     'followup_failed', 'multiturn_missing_snapshot', 'multiturn_empty_snapshot',
                                     'multiturn_wrong_plan', 'single_missing_snapshot', 'single_empty_snapshot',
                                     'single_context_changed'])
def test_recovery_closes_runtime_cli_replay_with_original_evidence(tmp_path, operation, outcome):
    source, backup, restored = (tmp_path / name for name in ('source', 'backup', 'restored'))
    source.mkdir(mode=0o700)
    backup.mkdir(mode=0o700)
    store = Store(source / 'tickets.sqlite3')
    Memory(store)
    SkillVersions(store)
    Evaluations(store)
    runtime = RuntimeStore(store)
    task_id, original_session = runtime.create_submission('原始失败任务', '原始目标', system_messages=lambda _: ())
    runtime.finish(task_id, original_session, 'failed', reason='original_failure')
    repair_id = store.handoff_runtime_repair(task_id, {
        'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness', 'evidence': {},
    })
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    replay = {'replay_task_id': task_id}
    finish_event = artifact_id = None
    multiturn = outcome.startswith('multiturn_')
    snapshot_required = outcome.startswith('single_')
    expected_outcome = 'completed' if outcome.startswith('followup_') or multiturn or snapshot_required else outcome
    if outcome == 'missing':
        replay['replay_attempt_id'] = 23
    elif outcome != 'legacy':
        session_id, attempt_id, _ = runtime.create_retry(task_id, require_authorized=False)
        replay['replay_attempt_id'] = attempt_id
        if outcome == 'followup_completed':
            store.transition_runtime_repair(repair_id, 'cli_replay_running', {'stage': 'cli_replay_started', **replay})
            model_call = runtime.start_model_call(task_id, session_id, 1)
            runtime.finish_model_call(model_call, status='completed', stop_reason='model_stop')
        if outcome == 'single_context_changed':
            runtime.event(task_id, session_id, 'pi_context_rebuilt', {})
        if expected_outcome == 'completed':
            artifact_id = runtime.complete_reply(task_id, session_id, '回复已保存', turn_detail={})['id']
        elif outcome == 'failed':
            runtime.finish(task_id, session_id, 'failed', reason='provider_http_400')
        if expected_outcome in {'completed', 'failed'}:
            finish_event = runtime.events(task_id)[-1]['id']
        if outcome.startswith('followup_'):
            assert runtime.append_followup(task_id, '后续追问', max_turns=8) == session_id
            if outcome == 'followup_failed':
                runtime.finish(task_id, session_id, 'failed', reason='followup_failure')
            else:
                runtime.complete_reply(task_id, session_id, '另一份回复', turn_detail={})
    if outcome != 'followup_completed':
        started = {'stage': 'cli_replay_started', **replay}
        if multiturn:
            started['expected_turns'] = 2
        if snapshot_required:
            started['snapshot_required'] = True
        store.transition_runtime_repair(repair_id, 'cli_replay_running', started)
    if outcome in {'multiturn_empty_snapshot', 'multiturn_wrong_plan', 'single_empty_snapshot'}:
        snapshot = {} if outcome.endswith('empty_snapshot') else {'replay_turn': 1, 'replay_expected_turns': 1}
        with store.session() as db:
            db.execute("UPDATE runtime_events SET detail=json_set(detail,'$.replay_evidence',json(?)) WHERE id=?",
                       (json.dumps(snapshot), finish_event))
    store.record_repair_attempt(repair_id, {'stage': 'verification', 'verdict': 'pass'})
    if operation == 'restore':
        copy_state(source, backup)
        result = cli('--state', restored, 'restore', backup)
        assert result.returncode == 0, result.stderr
        recovered = Store(restored / 'tickets.sqlite3')
        assert store.get_repair(repair_id)['status'] == 'cli_replay_running'
        reason = 'authorization_required_after_restore'
    else:
        store.recover()
        recovered = store
        reason = 'service_stopped'
    repair = recovered.get_repair(repair_id)
    passed = expected_outcome == 'completed' and not (multiturn or snapshot_required)
    assert repair['status'] == ('cli_replay_passed' if passed else 'cli_replay_failed')
    assert repair['error'] == (None if finish_event is not None else reason)
    final = repair['history'][-1]
    assert final['task_status'] == (expected_outcome if finish_event is not None else 'interrupted')
    assert final['reason'] == {'completed': 'model_stop', 'failed': 'provider_http_400'}.get(expected_outcome, reason)
    assert final.get('replay_finish_event_id') == finish_event
    assert final.get('replay_diagnostic') == {
        'missing': 'replay_finish_missing', 'running': 'replay_finish_missing',
        'single_missing_snapshot': 'replay_snapshot_missing', 'single_empty_snapshot': 'replay_snapshot_missing',
        'single_context_changed': 'replay_context_changed',
    }.get(outcome, 'replay_turn_evidence_missing' if multiturn else None)
    if outcome == 'single_context_changed':
        event = next(row for row in runtime.events(task_id) if row['type'] == 'pi_context_rebuilt')
        assert final['replay_context_events'] == [{'id': event['id'], 'type': event['type']}]
    if finish_event is not None:
        assert final['replay_attempt_ids'] == [replay['replay_attempt_id']]
        assert final['replay_artifact_ids'] == ([artifact_id] if artifact_id is not None else [])
    assert {key: final[key] for key in replay} == replay
    with recovered.session() as db:
        assert db.execute('SELECT count(*) FROM runtime_attempts WHERE task_id=?', (task_id,)).fetchone()[0] == (
            1 if outcome in {'legacy', 'missing'} else 2
        )
    if outcome == 'followup_completed':
        assert final['evidence_status'] == 'complete'
        assert final['replay_model_call_ids'] == [model_call]
        assert final['replay_tool_call_ids'] == []
    else:
        assert final['evidence_status'] == 'partial'
    recovered.recover()
    assert recovered.get_repair(repair_id)['history'] == repair['history']


@pytest.mark.parametrize('operation', ['restart', 'restore'])
@pytest.mark.parametrize('dispatched', [False, True])
def test_recovery_closes_running_harness_proposal_round(tmp_path, operation, dispatched):
    source, backup, restored = (tmp_path / name for name in ('source', 'backup', 'restored'))
    source.mkdir(mode=0o700)
    backup.mkdir(mode=0o700)
    store = Store(source / 'tickets.sqlite3')
    Memory(store)
    SkillVersions(store)
    Evaluations(store)
    task_id = RuntimeStore(store).create_task('原始失败任务')
    repair_id = store.handoff_runtime_repair(task_id, {
        'category': 'runtime_failure', 'reason': 'RuntimeError', 'repair_layer': 'harness', 'evidence': {},
    })
    store.claim_runtime_repair(repair_id)
    first = store.reserve_runtime_repair_round(repair_id)
    first_call = store.start_call('repair', repair_id, first, '', 'fixture', 'Harness proposal')
    store.finish_call(first_call, 'completed', 32, 0.1)
    invalid = {'status': 'invalid', 'error': 'proposal_schema_invalid'}
    store.finish_runtime_repair_round(repair_id, first, invalid)
    second = store.reserve_runtime_repair_round(repair_id)
    if dispatched:
        store.start_call('repair', repair_id, second, '', 'fixture', 'Harness proposal')
    if operation == 'restore':
        copy_state(source, backup)
        result = cli('--state', restored, 'restore', backup)
        assert result.returncode == 0, result.stderr
        recovered = Store(restored / 'tickets.sqlite3')
        original = store.get_repair(repair_id)
        assert original['status'] == 'running'
        if dispatched:
            assert original['usage']['calls'][-1]['stop_reason'] == 'pending'
        reason = 'authorization_required_after_restore'
    else:
        store.recover()
        recovered = store
        reason = 'service_stopped'

    repair = recovered.get_repair(repair_id)
    assert (repair['status'], repair['error'], repair['attempts']) == ('interrupted', reason, 2)
    assert repair['history'][-1]['history'] == [
        {'attempt': first, **invalid}, {'attempt': second, 'status': 'interrupted', 'error': reason},
    ]
    usage = repair['usage']
    assert usage['attempted_dispatches'] == (2 if dispatched else 1)
    assert usage['reported_tokens'] == 32
    assert usage['unreported_dispatches'] == int(dispatched)
    assert usage['tokens'] == (None if dispatched else 32)
    assert [(call['attempt'], call['stop_reason'], call['tokens']) for call in usage['calls']] == (
        [(first, 'completed', 32), (second, 'interrupted', None)] if dispatched else [(first, 'completed', 32)]
    )
    recovered.recover()
    assert recovered.get_repair(repair_id) == repair


def test_cli_clear_runtime_index_only_removes_derived_metadata(tmp_path):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    (state / 'service.lock').touch(mode=0o600)
    runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
    task, session = runtime.create_submission('索引清理', '保留原始历史', system_messages=lambda _: (),
                                              observation_scope='alpha', project_key='甲')
    runtime.append_message(session, Message('assistant', '结果'))
    runtime.interactive_history_index(observation_scope='alpha')
    digest = runtime.task(task)['project_digest']

    result = cli('--state', state, 'clear-runtime-index', '--confirm', 'DERIVED_INDEX',
                 '--observation-scope', 'alpha', '--project-digest', digest, '--reason', 'test')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['cleared_count'] == 1
    reopened = RuntimeStore(Store(state / 'tickets.sqlite3'))
    assert reopened.task(task)['goal'] == '索引清理'
    assert reopened.interactive_history_index(observation_scope='alpha')[0]['task_id'] == task


def test_cli_clear_runtime_index_rejects_running_service(tmp_path):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    lock_path = state / 'service.lock'
    lock_path.touch(mode=0o600)
    runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
    task, session = runtime.create_submission('运行中的索引', '保留', system_messages=lambda _: (),
                                              observation_scope='alpha', project_key='甲')
    runtime.append_message(session, Message('assistant', '结果'))
    runtime.interactive_history_index(observation_scope='alpha')
    with lock_path.open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = cli('--state', state, 'clear-runtime-index', '--confirm', 'DERIVED_INDEX')
    assert result.returncode != 0
    assert 'Stop the service' in result.stderr or 'Stop the service' in result.stdout
    assert RuntimeStore(Store(state / 'tickets.sqlite3')).interactive_history_index(
        observation_scope='alpha')[0]['task_id'] == task


def test_cli_index_preview_needs_no_delete_confirmation(tmp_path):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    (state / 'service.lock').touch(mode=0o600)
    runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
    task, session = runtime.create_submission('预览', '保留', system_messages=lambda _: (),
                                              observation_scope='alpha', project_key='甲')
    runtime.interactive_history_index(observation_scope='alpha')
    with runtime.store.session() as db:
        db.execute("UPDATE runtime_history_index SET indexed_at='2026-11-01 00:00:00'")
    preview = cli('--state', state, 'clear-runtime-index', '--dry-run',
                  '--before', '2026-12-01T00:00:00Z')
    assert preview.returncode == 0, preview.stderr
    assert json.loads(preview.stdout)['matched_count'] == 1
    denied = cli('--state', state, 'clear-runtime-index', '--before', '2026-12-01T00:00:00Z')
    assert denied.returncode != 0 and '--confirm DERIVED_INDEX' in denied.stderr
    with runtime.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM runtime_history_index').fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM runtime_history_index_maintenance').fetchone()[0] == 0
    cleared = cli('--state', state, 'clear-runtime-index', '--confirm', 'DERIVED_INDEX',
                  '--before', '2026-12-01T00:00:00Z')
    assert cleared.returncode == 0, cleared.stderr
    assert json.loads(cleared.stdout)['cleared_count'] == 1
    assert runtime.messages(session)


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")


def test_backup_restore_keeps_file_backed_skill_packages(tmp_path):
    from personal_ai.observability.diagnostics import backup, restore
    from personal_ai.skills.library import SkillLibrary

    state, archive, restored = (tmp_path / name for name in ('state', 'archive', 'restored'))
    state.mkdir(mode=0o700)
    (state / 'service.lock').touch()
    store = Store(state / 'tickets.sqlite3')
    Memory(store)
    Evaluations(store)
    source = tmp_path / 'reader'
    source.mkdir()
    original = b'# Durable installed skill\n'
    (source / 'SKILL.md').write_bytes(original)
    library = SkillLibrary(store)
    version = library.install_local(source)['version']
    backup(state, archive)
    restore(archive, restored)
    reopened = SkillLibrary(Store(restored / 'tickets.sqlite3'))
    reopened.sync_named_paths()
    assert Path(reopened.detail(version)['skill_path']).read_bytes() == original
    assert reopened.read_file(version, 'SKILL.md')[0] == original


def test_backup_restore_preserves_only_recorded_skill_invocation_files(tmp_path):
    from personal_ai.observability.diagnostics import backup, restore
    from personal_ai.runtime.skill_invocation import invocation_path
    from personal_ai.skills.library import SkillLibrary

    state, archive, restored = (tmp_path / name for name in ('state', 'archive', 'restored'))
    state.mkdir(mode=0o700)
    (state / 'service.lock').touch()
    store = Store(state / 'tickets.sqlite3')
    Memory(store)
    Evaluations(store)
    SkillLibrary(store)
    runtime = RuntimeStore(store)
    content = '可恢复的调用正文'.encode()
    digest = sha256(content).hexdigest()
    invocation_path(state, digest, content=content)
    orphan = b'unreferenced'
    orphan_path = invocation_path(state, sha256(orphan).hexdigest(), content=orphan)
    task, _ = runtime.create_submission('试用', '参数', prepare_messages=lambda _task_id, _session_id: ((), '参数', None, digest))

    backup(state, archive)
    restore(archive, restored)

    reopened = RuntimeStore(Store(restored / 'tickets.sqlite3'))
    assert reopened.skill_invocation_digest(task) == digest
    assert invocation_path(restored, digest).read_bytes() == content
    assert not (restored / orphan_path.relative_to(state)).exists()
