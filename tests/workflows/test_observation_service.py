import asyncio
import json
from hashlib import sha256

import pytest
from pydantic import ValidationError

from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.application.observation_service import propose_runtime_classification, review_runtime_artifact
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.runtime.context import ContextBudget, ContextLimit
from personal_ai.workflows.research import CHECKS


@pytest.fixture
def review_case(tmp_path):
    scope = tmp_path / 'inbox'
    scope.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(scope, True, daily_limit=4)
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission(
        '整理技术材料', '整理技术材料', skill_scope='research', observation_scope=str(scope),
        project_key='项目甲', system_messages=lambda _: (),
    )
    artifact = runtime.complete_reply(task, session, '按材料整理的产物', turn_detail={})['id']
    runtime.accept_artifact(task, artifact)
    options = {'model': 'test', 'checks': CHECKS, 'authorization_epoch': store.authorization_epoch(scope, 'test')}
    return store, runtime, task, artifact, scope, options


@pytest.mark.parametrize('verdict', ['pass', 'revise', 'missing_evidence'])
def test_observation_service_records_independent_verdict_without_http(review_case, verdict):
    store, runtime, task, artifact, scope, options = review_case
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'verdict': verdict, 'findings': findings}, ensure_ascii=False)

    findings = [] if verdict == 'pass' else ['需要核对原记录。']
    result = asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope, **options))
    assert result.model_dump() == {'verdict': verdict, 'findings': findings}
    assert RuntimeStore(store).saved_observation_review(task, artifact, scope) == result.model_dump()
    with pytest.raises(KeyError):
        runtime.saved_observation_review(task, artifact, scope.parent / 'another-inbox')
    assert len(prompts) == 1 and all(text in prompts[0] for text in ('独立审查 Agent', '整理技术材料', '按材料整理的产物'))
    assert '按 current_user_request 审查已登记的助手回复' in prompts[0]
    request, draft = map(json.loads, prompts[0].splitlines()[-2:])
    assert request == {'current_user_request': '整理技术材料', 'prior_user_requests': []}
    assert draft == {'draft': '按材料整理的产物'}
    assert '勿把文件路径或交付声明视为文件内容已核验' in prompts[0]
    assert runtime.read_artifact(task, artifact)['content'] == '按材料整理的产物'
    with store.session() as db:
        observation = db.execute('SELECT status,accepted,evidence FROM skill_observations WHERE runtime_task_id=?',
                                 (task,)).fetchone()
        call, = db.execute("SELECT owner,stop_reason FROM model_calls WHERE kind='runtime_observation_review'").fetchall()
    assert observation['status'] == ('completed' if verdict == 'pass' else verdict)
    assert observation['accepted'] == 1
    assert json.loads(observation['evidence'])['review'] == {
        'verdict': verdict, 'model': 'test', 'reviewed_kind': 'runtime_response',
    }
    assert (call['owner'], call['stop_reason']) == (artifact, 'completed')


def test_observation_service_context_limit_keeps_artifact_without_dispatch(review_case):
    store, runtime, task, artifact, scope, options = review_case

    async def runner(_prompt):
        pytest.fail('完整审查提示超出预算时不能派发')

    with pytest.raises(ContextLimit, match='Runtime 产物审查'):
        asyncio.run(review_runtime_artifact(
            store, runtime, runner, task, artifact, scope, **options,
            context_budget=ContextBudget(context_window=100, output_reserve=20),
        ))
    assert runtime.observation_review_packet(task, artifact, scope)['status'] == 'unreviewed'
    assert runtime.read_artifact(task, artifact)['content'] == '按材料整理的产物'
    with store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0] == 0


@pytest.mark.parametrize('change', ['project', 'source'])
def test_observation_service_rechecks_authorization_after_async_budget_probe(review_case, monkeypatch, change):
    store, runtime, task, artifact, scope, options = review_case

    async def budget(_runner):
        if change == 'project':
            digest = sha256('项目甲'.encode()).hexdigest()
            store.set_skill_observation_policy(scope, project_digest=digest, observe_enabled=False)
            store.set_skill_observation_policy(scope, project_digest=digest, observe_enabled=True)
        else:
            store.set_auto(scope, False)
            store.set_auto(scope, True)
        return ContextBudget(context_window=8192, output_reserve=512)

    async def run_worker(_runner, _prompt, on_dispatch):
        on_dispatch()
        pytest.fail('预算查询期间撤回授权后不能发送模型请求')

    monkeypatch.setattr(PiRunner, 'budget', budget)
    monkeypatch.setattr(PiRunner, 'run', run_worker)
    runner = PiRunner(store.path.parent, 'fixture', 'fixture', None)
    with pytest.raises(StateConflict, match='授权已变化'):
        asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope, **options))
    assert runtime.observation_review_packet(task, artifact, scope)['status'] == 'unreviewed'
    with store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0] == 0


def test_observation_service_invalid_review_does_not_create_success_evidence(review_case):
    store, runtime, task, artifact, scope, options = review_case

    async def runner(_prompt):
        return '不是有效的审查 JSON'

    with pytest.raises(ValidationError):
        asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope, **options))
    assert runtime.observation_review_packet(task, artifact, scope)['status'] == 'unreviewed'
    with store.session() as db:
        call, = db.execute("SELECT stop_reason FROM model_calls WHERE kind='runtime_observation_review'").fetchall()
        assert call['stop_reason'] == 'completed'


@pytest.fixture
def classification_case(tmp_path):
    scope = tmp_path / 'inbox'
    scope.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(scope, True, daily_limit=4)
    digest = sha256('项目甲'.encode()).hexdigest()
    store.set_skill_observation_policy(scope, project_digest=digest, extract_enabled=True)
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('任务分类', '原始输入', project_key='项目甲', system_messages=lambda _: ())
    artifact = runtime.complete_reply(task, session, '不传给分类模型的产物正文', turn_detail={})['id']
    options = {'model': 'test', 'workflows': ('research',)}
    return store, runtime, task, artifact, scope, digest, options


@pytest.mark.parametrize('automatic', [False, True])
def test_classification_service_records_proposal_without_http(classification_case, automatic):
    store, runtime, task, artifact, scope, _, options = classification_case
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '{"workflow":"research"}'

    result = asyncio.run(propose_runtime_classification(
        store, runtime, runner, task, scope, automatic=automatic, **options,
    ))
    assert result == {'task_id': task, 'candidate': 'research',
                      'status': 'observing' if automatic else 'awaiting_confirmation'}
    assert len(prompts) == 1 and '原始输入' in prompts[0]
    assert '不传给分类模型的产物正文' not in prompts[0]
    assert store.automatic_usage()['used'] == int(automatic)
    assert runtime.read_artifact(task, artifact)['content'] == '不传给分类模型的产物正文'
    assert runtime.task(task)['skill_scope'] is None
    with store.session() as db:
        assert db.execute('SELECT candidate FROM runtime_task_classifications WHERE task_id=?',
                          (task,)).fetchone()[0] == 'research'
        assert db.execute("SELECT stop_reason FROM model_calls WHERE kind='runtime_classification'").fetchone()[0] == 'completed'


@pytest.mark.parametrize('withdrawal', ['source', 'project'])
def test_classification_service_rejects_stale_response_after_regrant(classification_case, withdrawal):
    store, runtime, task, _, scope, digest, options = classification_case

    async def runner(_prompt):
        if withdrawal == 'source':
            store.set_auto(scope, False)
            store.set_auto(scope, True)
        else:
            store.set_skill_observation_policy(scope, project_digest=digest, extract_enabled=False)
            store.set_skill_observation_policy(scope, project_digest=digest, extract_enabled=True)
        return '{"workflow":"research"}'

    with pytest.raises(StateConflict, match='任务分类授权已变化'):
        asyncio.run(propose_runtime_classification(store, runtime, runner, task, scope, **options))
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM runtime_task_classifications').fetchone()[0] == 0
        assert db.execute("SELECT stop_reason FROM model_calls WHERE kind='runtime_classification'").fetchone()[0] == 'completed'


@pytest.mark.parametrize('blocker', ['source', 'paused', 'project', 'context'])
def test_classification_service_blocks_before_dispatch(classification_case, blocker):
    store, runtime, task, _, scope, digest, options = classification_case
    if blocker == 'source':
        store.set_auto(scope, False)
    elif blocker == 'paused':
        store.pause(scope)
    elif blocker == 'project':
        store.set_skill_observation_policy(scope, project_digest=digest, extract_enabled=False)
    else:
        options['context_budget'] = ContextBudget(context_window=100, output_reserve=20)

    async def runner(_prompt):
        pytest.fail('授权或上下文检查失败时不能派发')

    with pytest.raises(ContextLimit if blocker == 'context' else StateConflict):
        asyncio.run(propose_runtime_classification(store, runtime, runner, task, scope, **options))
    assert store.automatic_usage()['used'] == 0
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0


@pytest.mark.parametrize('reply', ['不是 JSON', '{"workflow":"weekly"}'])
def test_classification_service_never_saves_invalid_or_unconfigured_workflow(classification_case, reply):
    store, runtime, task, _, scope, _, options = classification_case

    async def runner(_prompt):
        return reply

    with pytest.raises(ValidationError if reply == '不是 JSON' else StateConflict):
        asyncio.run(propose_runtime_classification(store, runtime, runner, task, scope, **options))
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM runtime_task_classifications').fetchone()[0] == 0
        assert db.execute("SELECT stop_reason FROM model_calls WHERE kind='runtime_classification'").fetchone()[0] == 'completed'


def test_recovered_read_is_visible_to_reviewer_and_not_automatically_quality_passed(tmp_path):
    from personal_ai.domain.calls import ToolCall
    scope = tmp_path / 'inbox'
    scope.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(scope, True, daily_limit=4)
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('解释材料', '读取材料并解释', skill_scope='research',
        observation_scope=str(scope), project_key='项目甲', system_messages=lambda _: ())
    runtime.record_tool_call(task, session, ToolCall('bad-offset', 'read'), status='failed', reason='tool_execution_failed')
    runtime.record_tool_call(task, session, ToolCall('corrected-read', 'read'), status='ok')
    artifact = runtime.complete_reply(task, session, '材料核对完毕', turn_detail={})['id']
    runtime.accept_artifact(task, artifact)

    async def runner(prompt):
        assert 'tool_execution_failed' in prompt
        assert '后续读取成功不代表事实已核验' in prompt
        return json.dumps({'verdict': 'missing_evidence', 'findings': ['请求没有提供材料正文。']})

    result = asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope,
        model='test', checks=CHECKS, authorization_epoch=store.authorization_epoch(scope, 'test')))
    assert result.verdict == 'missing_evidence'
    with store.session() as db:
        assert db.execute('SELECT status FROM skill_observations').fetchone()[0] == 'missing_evidence'
    assert [call['status'] for call in runtime.tool_calls(task)] == ['failed', 'ok']


@pytest.mark.parametrize('boundary', ['model', 'explicit_authorization'])
def test_one_shot_review_rechecks_boundary_after_budget_probe(review_case, monkeypatch, boundary):
    store, runtime, task, artifact, scope, options = review_case
    changed = False

    async def budget(_runner):
        nonlocal changed
        changed = True
        return ContextBudget(context_window=8192, output_reserve=512)

    def validate():
        if changed:
            raise StateConflict('单次审查边界已变化')

    async def run_worker(_runner, _prompt, on_dispatch):
        on_dispatch()
        pytest.fail('边界变化后不得派发')

    monkeypatch.setattr(PiRunner, 'budget', budget)
    monkeypatch.setattr(PiRunner, 'run', run_worker)
    runner = PiRunner(store.path.parent, 'fixture', 'fixture', None)
    checks = {'validate_authorization': validate if boundary == 'explicit_authorization' else lambda: None}
    if boundary == 'model':
        checks['validate_model'] = validate
    with pytest.raises(StateConflict, match='单次审查边界已变化'):
        asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope,
                                           **(options | {'authorization_epoch': None}), **checks))
    assert runtime.observation_review_packet(task, artifact, scope)['status'] == 'unreviewed'
    with store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0] == 0


def test_advice_survives_reload(review_case):
    store, runtime, task, artifact, scope, options = review_case
    expected = {'verdict':'pass', 'findings':[], 'suggestions':['可以把结论放在开头。']}
    async def runner(prompt):
        return json.dumps(expected)
    asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope, **options))
    assert RuntimeStore(store).saved_observation_review(task, artifact, scope) == expected


@pytest.mark.parametrize('phase', ['before_dispatch', 'before_parse', 'before_save'])
def test_classification_rechecks_grant_in_transaction(classification_case, monkeypatch, phase):
    store, runtime, task, _, scope, digest, options = classification_case
    original = store.start_call if phase == 'before_dispatch' else runtime.propose_workflow

    def withdraw():
        for value in (False, True):
            store.set_skill_observation_policy(scope, project_digest=digest, extract_enabled=value)

    def change_grant(*args, **kwargs):
        withdraw()
        return original(*args, **kwargs)

    if phase == 'before_dispatch':
        monkeypatch.setattr(store, 'start_call', change_grant)
    elif phase == 'before_save':
        monkeypatch.setattr(runtime, 'propose_workflow', change_grant)

    async def runner(prompt):
        assert phase != 'before_dispatch'
        if phase == 'before_parse':
            withdraw()
            return '无效结果，已经撤权'
        return '{"workflow":"research"}'

    with pytest.raises(StateConflict, match='任务分类授权已变化'):
        asyncio.run(propose_runtime_classification(store, runtime, runner, task, scope, automatic=True, **options))
    assert store.automatic_usage()['used'] == int(phase != 'before_dispatch')
    with store.session() as db:
        assert not db.execute('SELECT 1 FROM runtime_task_classifications').fetchone()
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == int(phase != 'before_dispatch')


@pytest.mark.parametrize('change', ["session_deleted_at='now'", 'session_archived=1', "observation_scope='other'"])
@pytest.mark.parametrize('phase', ['before', 'during', 'after'])
def test_hidden_or_unrelated_task_classification(classification_case, change, phase):
    store, runtime, task, _, scope, digest, options = classification_case
    def hide():
        with store.session() as db:
            db.execute(f'UPDATE runtime_tasks SET {change} WHERE id=?', (task,))
    async def runner(prompt):
        assert phase != 'before'
        if phase == 'during':
            hide()
        return '{"workflow":"research"}'
    if phase == 'before':
        hide()
        assert runtime.claim_classification([scope]) is None
    proposal = propose_runtime_classification(store, runtime, runner, task, scope, **options)
    if phase == 'after':
        assert asyncio.run(proposal)['status']=='awaiting_confirmation'
        hide()
    else:
        with pytest.raises(StateConflict, match='归档或删除|来源与分类'):
            asyncio.run(proposal)
        with store.session() as db:
            assert not db.execute('SELECT 1 FROM runtime_task_classifications').fetchone()
    assert not runtime.pending_classifications()
    with pytest.raises(StateConflict):
        runtime.confirm_workflow(task,scope,'research')


def test_migration_missing_classified_parent(classification_case):
    store, runtime, _, _, scope, digest, options = classification_case
    parent, session = runtime.create_submission('项目', '输入', project_key='项目甲', preference_ids=[5],
        observation_scope=str(scope), system_messages=lambda _: ())
    runtime.complete_reply(parent, session, '回复', turn_detail={})
    runtime.propose_workflow(parent,scope,'research')
    runtime.confirm_workflow(parent,scope,'research')
    branch, branch_session, _ = runtime.fork_interactive(parent,None,model_call_limit=2,tool_call_limit=2,
                                            tool_proposal_limit=3,context_chars_limit=10000)
    runtime.complete_reply(branch, branch_session, '继续', turn_detail={})
    child, _, _ = runtime.fork_interactive(branch,None,model_call_limit=2,tool_call_limit=2,
                                            tool_proposal_limit=3,context_chars_limit=10000)
    runtime.delete_interactive(parent,session)
    with store.session() as db:
        db.execute('UPDATE runtime_tasks SET project_preference_source=NULL WHERE id=?',(branch,))
        db.execute("DELETE FROM runtime_schema_migrations WHERE name LIKE 'project_preference_source%'")
    assert RuntimeStore(store).task(branch)['project_preference_source']==''
    assert runtime.task(child)['project_preference_source']==str(scope)


@pytest.mark.parametrize('reply,valid', [('```json\n{"workflow":"research"}\n```',True),
    ('{"workflow":"research","workflow":"research"}',False),('{"workflow":"research","note":1}',False),
    ('说明\n```json\n{"workflow":"research"}\n```',False),('{"workflow":"research"}\n{"workflow":"research"}',False)])
def test_classification_single_result(classification_case,reply,valid):
    store,runtime,task,_,scope,_,options=classification_case
    async def runner(prompt):
        assert '{"workflow":"research"}' in prompt and 'weekly' not in prompt
        return reply
    proposal=propose_runtime_classification(store,runtime,runner,task,scope,**options)
    if valid:
        assert asyncio.run(proposal)['candidate']=='research'
    else:
        with pytest.raises(ValidationError):
            asyncio.run(proposal)
        assert not runtime.pending_classifications()


def test_classification_reset_keeps_history_out_of_next_decision(classification_case):
    store, runtime, first, _, scope, digest, _ = classification_case
    def new(project='项目甲'):
        task, session=runtime.create_submission('任务','材料', project_key=project,system_messages=lambda _: ())
        runtime.complete_reply(task,session,'成果',turn_detail={})
        return task
    def propose(task):
        return runtime.propose_workflow(task,scope,'research',automatic=True)['status']
    assert propose(first)=='observing'
    second=new()
    assert propose(second)=='awaiting_confirmation'
    runtime.confirm_workflow(second,scope,'research')
    old=new()
    other=new('乙')
    other_digest=runtime.task(other)['project_digest']
    runtime.propose_workflow(other,scope,'research')
    runtime.confirm_workflow(other,scope,'research')
    revision=runtime.workflow_revision(digest,*runtime.workflow_state(digest))
    with pytest.raises(StateConflict):
        runtime.reset_workflow(other_digest,'research',revision)
    runtime.reset_workflow(digest,'research',revision)
    runtime=RuntimeStore(store)
    assert runtime.proposed_workflow(other_digest)=='research'
    assert runtime.proposed_workflow(digest) is None
    assert runtime.claim_classification([scope]) is None
    with pytest.raises(StateConflict):
        runtime.classification_input(old,scope)
    assert propose(new())=='observing'
    latest=new()
    assert propose(latest)=='awaiting_confirmation'
    runtime.confirm_workflow(latest,scope,'research')
    with pytest.raises(StateConflict):
        runtime.reset_workflow(digest,'research',revision)
    assert runtime.proposed_workflow(digest)=='research'


def test_explicit_retry_after_reset_and_stale_classification(classification_case):
    store, runtime, failed, _, scope, digest, options=classification_case
    def change_workflow():
        task, session=runtime.create_submission('任务','材料',project_key='项目甲',system_messages=lambda _: ())
        runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.propose_workflow(task,scope,'research')
        runtime.confirm_workflow(task,scope,'research')
        revision=runtime.workflow_revision(digest,*runtime.workflow_state(digest))
        runtime.reset_workflow(digest,'research',revision)
    async def stale(prompt):
        change_workflow()
        return '{"workflow":"research"}'
    async def retry(prompt):
        return '{"workflow":"research"}'
    with pytest.raises(StateConflict,match='撤销'):
        asyncio.run(propose_runtime_classification(store,runtime,stale,failed,scope,**options))
    assert runtime.claim_classification([scope]) is None
    assert not runtime.pending_classifications()
    proposal=asyncio.run(propose_runtime_classification(store,runtime,retry,failed,scope,**options))
    assert proposal['status']=='awaiting_confirmation'
    runtime.confirm_workflow(failed,scope,'research')
    revision=runtime.workflow_revision(digest,*runtime.workflow_state(digest))
    runtime.reset_workflow(digest,'research',revision)
    assert not runtime.pending_classifications()
