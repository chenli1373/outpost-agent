import json

import pytest

from personal_ai.persistence.database import Store


SCOPE = '/tmp/weekly'
OBSERVATION = (SCOPE, 'weekly')



def test_runtime_preference_prompt_keeps_project_context_distinct():
    from personal_ai.agents.executor import runtime_preference_prompt

    prompt = runtime_preference_prompt([
        {'key': 'tone', 'value': '中文简洁', 'kind': 'user'},
        {'key': 'stack', 'value': '项目使用 Python', 'kind': 'project'},
        {'key': 'source', 'value': '官方文档', 'kind': 'reference'},
    ])
    assert '历史偏好' in prompt and '中文简洁' in prompt
    assert '项目事实或参考信息' in prompt
    assert '项目使用 Python' in prompt and '官方文档' in prompt
    assert '不授予工具权限' in prompt



def ready(store, number, digest, skill='weekly-v1', *, verdict='pass', text=None):
    store.ingest(f'{SCOPE}/{number}.md', digest, text if text is not None else f'材料 {digest}', skill)
    store.change(number, 'observed', 'running', draft='周报')
    store.change(number, 'running', 'ready', observation=OBSERVATION,
                 review=json.dumps({'verdict': verdict, 'findings': []}))


def feedback(store, number, status='accepted'):
    store.change(number, 'ready', status, observation=OBSERVATION, feedback='审阅完成')


@pytest.mark.parametrize('entry', ['observation', 'correction'])
@pytest.mark.parametrize('change', ['revoke', 'reauthorize', 'restart_extraction', 'regression_ticket_changed'])
def test_freeze_rejects_changed_preflight_before_transaction(tmp_path, monkeypatch, entry, change):
    from fastapi.testclient import TestClient

    from personal_ai.interfaces.http.api import create_app
    from personal_ai.skills.registry import BASELINE

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    scope = (inbox, 'research')
    for number in range(1, 4):
        store.ingest(str(inbox / f'{number}.md'), str(number), f'历史材料 {number}', BASELINE)
        store.change(number, 'observed', 'running', draft='初稿')
        store.change(number, 'running', 'ready', observation=scope, review='{"verdict":"pass","findings":[]}')
        if number < 3:
            store.change(number, 'ready', 'accepted', observation=scope, feedback='通过')

    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        raise AssertionError('冻结失败后不应派发模型')

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        store.set_auto(inbox, True, daily_limit=30)
        store.set_skill_observation_policy(inbox, extract_enabled=True)
        batch, = store.skill_observation_batches(inbox)
        request = {'regression_ticket_ids': [1, 2], 'allow_public_evaluation': True, 'real_holdouts': True,
                   'cases': [{'name': '留出甲', 'packet': '独立材料甲'}, {'name': '留出乙', 'packet': '独立材料乙'}]}
        if change == 'regression_ticket_changed':
            historical = store.ingest(str(inbox / 'historical.md'), 'old', '另一份历史材料', BASELINE)
            store.change(historical, 'observed', 'returned', feedback='需要修订')
            request['regression_ticket_ids'] = [1, historical]
        if entry == 'correction':
            url = '/skills/observation-batches/corrections'
            request.update(ticket_ids=[1], explicit_change='核对标题')
        else:
            url = f"/skills/observation-batches/{batch['id']}/trial"
            request['observation_ids'] = batch['observation_ids']
        method = f'freeze_{entry}_trial'
        freeze = getattr(Store, method)

        def freeze_after_change(self, *args, **kwargs):
            if change == 'regression_ticket_changed':
                self.change(historical, 'returned', 'superseded')
            elif change == 'restart_extraction':
                self.set_skill_observation_policy(inbox, extract_enabled=False)
                self.set_skill_observation_policy(inbox, extract_enabled=True)
            else:
                self.set_auto(inbox, False)
                if change == 'reauthorize':
                    self.set_auto(inbox, True)
            return freeze(self, *args, **kwargs)

        monkeypatch.setattr(Store, method, freeze_after_change)
        response = client.post(url, json=request)
        assert response.status_code == 409
        detail = {'restart_extraction': '冻结期间 Skill 观察或提炼策略已变化',
                  'regression_ticket_changed': '冻结的工单回归材料已变化'}.get(change, '冻结期间模型授权已变化')
        assert response.json()['detail'] == detail
        current, = store.skill_observation_batches(inbox)
        assert current['id'] == batch['id'] and current['status'] == 'awaiting_evaluation'
        with store.session() as db:
            assert db.execute('SELECT count(*) FROM skill_observation_trials').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0
        assert not prompts


def test_batch_requires_three_distinct_reviewed_inputs_and_two_distinct_accepts(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    for number, digest in enumerate(('a', 'a', 'b', 'c', 'd'), 1):
        ready(store, number, digest)
    feedback(store, 1)
    feedback(store, 2)
    feedback(store, 4, 'returned')
    assert store.skill_observation_batches(SCOPE) == []
    feedback(store, 3)
    batch, = Store(store.path).skill_observation_batches(SCOPE)
    assert batch['status'] == 'awaiting_evaluation'
    assert batch['observation_ids'] == [2, 3, 5]
    with store.session() as db:
        db.execute("UPDATE skill_observations SET expires_at='2000-01-01' WHERE ticket_id=5")
    assert store.skill_observation_batches(SCOPE) == []


def test_purge_replaces_expired_batch_evidence_with_an_eligible_duplicate(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    for number, text in enumerate(('部署', '联调', '交接', '部署'), 1):
        ready(store, number, str(number), text=text)
        feedback(store, number)
    batch, = store.skill_observation_batches(SCOPE)
    observation_ids = {row['ticket_id']: row['id'] for row in store.skill_observations(SCOPE)}
    assert batch['observation_ids'] == [observation_ids[number] for number in (2, 3, 4)]

    with store.session() as db:
        db.execute("UPDATE skill_observations SET expires_at='2000-01-01' WHERE ticket_id=4")
    store.purge_expired_observations()

    refreshed, = store.skill_observation_batches(SCOPE)
    assert refreshed['id'] == batch['id']
    assert refreshed['observation_ids'] == [observation_ids[number] for number in (1, 2, 3)]


def test_line_ending_variations_do_not_count_as_independent_evidence(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    ready(store, 1, 'original', text='部署\n联调')
    ready(store, 2, 'formatted', text='\r\n部署\r\n联调\r\n')
    ready(store, 3, 'another')
    feedback(store, 1)
    feedback(store, 2)
    assert not store.skill_observation_batches(SCOPE)
    feedback(store, 3)
    ready(store, 4, 'third')
    batch, = store.skill_observation_batches(SCOPE)
    observations = {item['id']: item['ticket_id'] for item in store.skill_observations(SCOPE)}
    assert [observations[number] for number in batch['observation_ids']] == [2, 3, 4]
    store.freeze_observation_trial(SCOPE, batch['id'], '', batch['observation_ids'],
                                   {'baseline_version': 'weekly-v1', 'model': 'test'}, {})
    assert store.claim_observation_trial('test', [SCOPE])['id'] == batch['id']
    store.finish_observation_trial(batch['id'], 'no_change')
    removed = next(number for number, ticket in observations.items() if ticket == 2)
    store.remove_skill_observation(SCOPE, '', removed)
    ready(store, 5, 'formatted-again', text='部署\n联调\n\n')
    previous, = store.skill_observation_batches(SCOPE)
    assert previous['id'] == batch['id']
    assert store.get(2)['input'] == '\r\n部署\r\n联调\r\n'


@pytest.mark.parametrize('legacy', [False, True])
def test_correction_trial_deduplicates_original_material_across_batches(tmp_path, legacy):
    from hashlib import sha256
    from pathlib import Path

    from personal_ai.persistence.database import StateConflict

    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    for number, text in enumerate(('部署\n联调', '\r\n部署\r\n联调\r\n', '成本核对', '交接记录'), 1):
        ready(store, number, f'digest-{number}', text=text)
        feedback(store, number, 'returned')
    plan = {'baseline_version': 'weekly-v1', 'model': 'test'}
    scope = Path(SCOPE)
    with pytest.raises(StateConflict, match='纠正证据包含重复输入'):
        store.freeze_correction_trial(scope, 'weekly', [1, 2, 3], None, plan, {})

    first = store.freeze_correction_trial(scope, 'weekly', [1, 3], None, plan, {})['batch_id']
    store.claim_observation_trial('test', [SCOPE])
    store.finish_observation_trial(first, 'no_change')
    if legacy:
        old_digest = sha256(json.dumps([None, [('digest-1', '审阅完成'), ('digest-3', '审阅完成')]],
                                       ensure_ascii=False).encode()).hexdigest()
        with store.session() as db:
            db.execute("UPDATE skill_observation_trials SET evaluation_plan=json_set(evaluation_plan,'$.correction_digest',?) WHERE batch_id=?",
                       (old_digest, first))
    store = Store(store.path)
    with pytest.raises(StateConflict, match='这批纠正证据已经处理过'):
        store.freeze_correction_trial(scope, 'weekly', [3, 2], None, plan, {})
    second = store.freeze_correction_trial(scope, 'weekly', [2, 4], None, plan, {})['batch_id']
    assert second != first
    job = store.claim_observation_trial('test', [SCOPE])
    assert [item['input'] for item in store.observation_trial_evidence(job)] == ['\r\n部署\r\n联调\r\n', '交接记录']
    batches = {item['id']: item for item in store.skill_observation_batches(scope, project_digest='')}
    assert batches[first]['trial']['correction_ticket_ids'] == [1, 3]
    assert batches[second]['trial']['correction_ticket_ids'] == [2, 4]
    assert 'observation_snapshot' not in batches[second]['trial']
    store.remove_skill_observation(scope, '', batches[second]['observation_ids'][0])
    updated = next(item for item in store.skill_observation_batches(scope) if item['id'] == second)
    assert updated['trial']['correction_ticket_ids'] == [4]


def test_legacy_frozen_batch_cannot_use_duplicate_inputs(tmp_path, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    with monkeypatch.context() as legacy:
        legacy.setattr(Store, '_observation_input_key', staticmethod(lambda db, row: row['input_digest']))
        ready(store, 1, 'original', text='部署\n联调')
        ready(store, 2, 'formatted', text='\r\n部署\r\n联调\r\n')
        ready(store, 3, 'another')
        feedback(store, 1)
        feedback(store, 2)
        with store.session() as db:
            db.execute("UPDATE skill_observations SET evidence=json_remove(evidence,'$.input_comparison_digest')")
        batch, = store.skill_observation_batches(SCOPE)
        store.freeze_observation_trial(SCOPE, batch['id'], '', batch['observation_ids'],
                                       {'baseline_version': 'weekly-v1', 'model': 'test'}, {})
    store = Store(store.path)
    job = store.claim_observation_trial('test', [SCOPE])
    with pytest.raises(StateConflict, match='冻结批次包含重复输入'):
        store.observation_trial_evidence(job)
    with pytest.raises(StateConflict, match='冻结批次包含重复输入'):
        store.require_observation_sources(batch['id'])
    assert store.automatic_usage()['used'] == 0


def test_runtime_regression_rejects_line_ending_variations(tmp_path):
    from pathlib import Path

    from personal_ai.persistence.database import StateConflict
    from personal_ai.runtime import RuntimeStore

    inbox = Path(SCOPE)
    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    for text in ('部署\n联调', '\r\n部署\r\n联调\r\n', '成本核对'):
        task, session = runtime.create_submission(text, text, system_messages=lambda _: (),
            skill_scope='weekly', project_key='周报项目', observation_scope=SCOPE)
        artifact = runtime.complete_reply(task, session, '周报', turn_detail={})['id']
        runtime.accept_artifact(task, artifact)
        runtime.record_observation_review(task, artifact, inbox, 'pass', model='test')
    with store.session() as db:
        project, = db.execute('SELECT DISTINCT project_key FROM skill_observations').fetchone()
    assert not store.skill_observation_batches(SCOPE, project_digest=project)
    observations = {item['runtime_task_id']: item['id']
                    for item in store.skill_observations(SCOPE, project_digest=project)}
    with pytest.raises(StateConflict, match='不同的首轮输入'):
        runtime.regression_inputs(inbox, project, [observations[1], observations[2]])
    valid = runtime.regression_inputs(inbox, project, [observations[2], observations[3]])
    assert valid[0][1] == ['\r\n部署\r\n联调\r\n']


@pytest.mark.parametrize('current_tool_status', [None, 'ok', 'denied'])
def test_runtime_regression_uses_tools_from_accepted_attempt(tmp_path, current_tool_status):
    from personal_ai.domain.calls import ToolCall
    from personal_ai.persistence.database import StateConflict
    from personal_ai.runtime import RuntimeStore

    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    task, original = runtime.create_submission('周报', '部署联调', system_messages=lambda _: (),
        skill_scope='weekly', project_key='周报项目', observation_scope=SCOPE)
    runtime.record_tool_call(task, original, ToolCall('first-read', 'read'), status='denied')
    runtime.finish(task, original, 'failed', reason='model_timeout')
    session, _, _ = runtime.create_retry(task, require_authorized=False)
    if current_tool_status is not None:
        runtime.record_tool_call(task, session, ToolCall('second-read', 'read'), status=current_tool_status)
    artifact = runtime.complete_reply(task, session, '周报', turn_detail={})['id']
    runtime.accept_artifact(task, artifact)
    assert [call['status'] for call in runtime.tool_calls(task)] == ['denied'] + (
        [current_tool_status] if current_tool_status else [])
    if current_tool_status == 'denied':
        with pytest.raises(StateConflict, match='任务存在未通过检查的工具记录'):
            runtime.record_observation_review(task, artifact, SCOPE, 'pass', model='test')
        return
    runtime.record_observation_review(task, artifact, SCOPE, 'pass', model='test')
    with store.session() as db:
        number, project = db.execute('SELECT id,project_key FROM skill_observations').fetchone()
    snapshots = [number] if current_tool_status else []
    expected = frozenset({'read'} if current_tool_status else ())
    assert runtime.regression_inputs(SCOPE, project, [number], read_snapshots=snapshots) == [
        (number, ['部署联调'], expected),
    ]


def test_observation_retry_preserves_history_and_reserves_new_attempt_number(tmp_path):
    from personal_ai.evaluation.runner import Evaluations

    store = Store(tmp_path / 'state.sqlite3')
    Evaluations(store)
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    for number in range(1, 4):
        ready(store, number, str(number))
    feedback(store, 1)
    feedback(store, 2)
    batch, = store.skill_observation_batches(SCOPE)
    batch_id = batch['id']
    store.freeze_observation_trial(SCOPE, batch_id, '', batch['observation_ids'],
                                   {'baseline_version': 'weekly-v1', 'model': 'test'}, {})
    assert store.claim_observation_trial('test', [SCOPE])['next_attempt'] == 1
    failed_round = {'attempt': 1, 'action': 'draft', 'validation': 'skill_patch',
                    'status': 'failed', 'error': '候选格式无效'}
    store.record_observation_repair_attempt(batch_id, failed_round)
    store.start_call('observation_extraction', batch_id, 2, '', 'test', 'Skill candidate')
    store = Store(store.path)
    store.recover()
    store.decide_observation_trial(SCOPE, batch_id, '', 'retry')
    assert store.claim_observation_trial('test', [SCOPE])['next_attempt'] == 3
    assert store.skill_observation_batches(SCOPE)[0]['trial']['repair_history'] == [failed_round]


@pytest.mark.parametrize(('status', 'diagnostic'), [
    ('no_change', 'insufficient_skill_evidence'), ('failed', 'timeout'),
])
@pytest.mark.parametrize('new_input', [False, True])
def test_batch_refresh_after_extraction_preserves_independent_evidence(tmp_path, status, diagnostic, new_input):
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    for number, digest in enumerate(('a', 'b', 'c'), 1):
        ready(store, number, digest)
    feedback(store, 1)
    feedback(store, 2)
    frozen, = store.skill_observation_batches(SCOPE)
    store.freeze_observation_trial(SCOPE, frozen['id'], '', frozen['observation_ids'],
                                   {'baseline_version': 'weekly-v1', 'model': 'test'}, {})
    assert store.claim_observation_trial('test', [SCOPE])['id'] == frozen['id']
    ready(store, 4, 'a')
    if new_input:
        ready(store, 5, 'd')
    assert len(store.skill_observation_batches(SCOPE)) == 1

    store.finish_observation_trial(frozen['id'], status, diagnostic=diagnostic)

    *pending, previous = store.skill_observation_batches(SCOPE)
    assert previous['trial']['status'] == status
    assert previous['trial']['diagnostic'] == diagnostic
    if new_input:
        next_batch, = pending
        assert next_batch['status'] == 'awaiting_evaluation'
        observations = {item['id']: item['ticket_id'] for item in store.skill_observations(SCOPE)}
        assert [observations[number] for number in next_batch['observation_ids']] == [1, 2, 3, 5]
    else:
        assert pending == []


def test_older_batches_cannot_requeue_when_another_skill_lineage_finishes(tmp_path):
    from personal_ai.persistence.database import StateConflict

    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)

    def finish_group(skill, numbers):
        for number in numbers:
            ready(store, number, str(number), skill)
            feedback(store, number)
        pending, = (batch for batch in store.skill_observation_batches(SCOPE)
                    if batch['status'] == 'awaiting_evaluation')
        store.freeze_observation_trial(SCOPE, pending['id'], '', pending['observation_ids'],
                                       {'baseline_version': skill, 'model': 'test'}, {})
        assert store.claim_observation_trial('test', [SCOPE])['id'] == pending['id']
        store.finish_observation_trial(pending['id'], 'no_change')
        return pending['observation_ids']

    older_inputs = finish_group('weekly-v1', range(1, 4))
    finish_group('weekly-independent', range(4, 7))
    store = Store(store.path)
    assert [batch['trial']['status'] for batch in store.skill_observation_batches(SCOPE)] == ['no_change', 'no_change']

    # An older build could have left this redundant batch awaiting confirmation.
    with store.session() as db:
        stale_id = db.execute("""INSERT INTO skill_observation_batches(scope,task_type,project_key,status,observation_ids,reason)
            VALUES (?,'weekly','','awaiting_evaluation',?,'旧批次')""", (SCOPE, json.dumps(older_inputs))).lastrowid
    with pytest.raises(StateConflict, match='没有新增的独立材料'):
        store.freeze_observation_trial(SCOPE, stale_id, '', older_inputs,
                                       {'baseline_version': 'weekly-v1', 'model': 'test'}, {})

    ready(store, 7, 'new-source', skill='weekly-v1')
    pending = store.skill_observation_batches(SCOPE)[0]
    assert pending['status'] == 'awaiting_evaluation'
    observations = {item['id']: item['ticket_id'] for item in store.skill_observations(SCOPE)}
    assert [observations[number] for number in pending['observation_ids']] == [1, 2, 3, 7]


def test_batch_combines_ancestors_without_combining_sibling_versions(tmp_path):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.skills.registry import SkillVersions, WEEKLY

    store = Store(tmp_path / 'state.sqlite3')
    SkillVersions(store, baseline=WEEKLY)
    with store.session() as db:
        db.executemany("""INSERT INTO skill_versions(id,markdown,scope,parent,published_by_evaluation)
                          VALUES (?,'周报 Skill',?,?,1)""",
                       [(version, SCOPE, WEEKLY) for version in ('weekly-left', 'weekly-right')])
    ready(store, 1, 'a', WEEKLY)
    ready(store, 2, 'b', 'weekly-left')
    ready(store, 3, 'c', 'weekly-right')
    feedback(store, 1)
    feedback(store, 2)
    assert store.skill_observation_batches(SCOPE) == []
    ready(store, 4, 'd', 'weekly-left')
    batch, = store.skill_observation_batches(SCOPE)
    observations = {item['id']: item for item in store.skill_observations(SCOPE)}
    assert [observations[number]['ticket_id'] for number in batch['observation_ids']] == [1, 2, 4]
    assert batch['baseline_version'] == 'weekly-left'
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    with pytest.raises(StateConflict, match='不在同一版本链'):
        store.freeze_observation_trial(SCOPE, batch['id'], '', batch['observation_ids'],
                                       {'baseline_version': 'weekly-right'}, {})


@pytest.mark.parametrize('fenced', [False, True])
def test_large_evidence_keeps_feedback_and_observation_ids_before_dispatch(fenced):
    from asyncio import run

    from personal_ai.agents.experience import draft_observation_skill
    from personal_ai.runtime.context import ContextBudget

    budget = ContextBudget(8500, 500)
    trace = {'steps': ['execution', 'review'], 'review_verdict': 'pass'}
    evidence = [{'observation_id': number, 'input': '开头' + '中' * 8000 + '结尾', 'output': '完整输出',
                 'accepted': True, 'feedback': '保留用户反馈', 'trace': trace} for number in range(1, 4)]
    requests = []

    async def runner(prompt):
        requests.append(prompt)
        assert budget.fits(prompt)
        result = '{"markdown":"# 流程\\n\\n逐条核对证据。"}'
        return f'```json\n{result}\n```' if fenced else result

    kind, _ = run(draft_observation_skill(runner, '', evidence, 'new', budget=budget))
    assert kind == 'new' and len(requests) == 1
    assert requests[0].count('omitted_chars') == 4
    assert requests[0].count('保留用户反馈') == 3
    assert requests[0].count(json.dumps(trace)) == 3
    assert all(f'"observation_id": {number}' in requests[0] for number in range(1, 4))
    assert len(evidence[0]['input']) == 8004


def test_large_correction_evidence_keeps_explicit_change_and_repair_history():
    from asyncio import run

    from personal_ai.agents.experience import draft_skill
    from personal_ai.runtime.context import ContextBudget, ContextLimit

    budget = ContextBudget(8500, 500)
    baseline = '# 周报\n\n按段落写摘要。'
    change = '摘要按项目符号分点写。'
    material = '原文开头' + '中' * 8000 + '原文结尾'
    observations = [{'observation_id': 8, 'input': material, 'original_output': material,
                     'output': material, 'feedback': '保留每条用户反馈'}]
    evidence = {'explicit_user_change': change, 'feedback': observations}
    history = [{'reason': '上轮补丁原文未匹配'}]
    requests = []

    async def runner(prompt):
        assert budget.fits(prompt)
        requests.append(json.loads(prompt.split('\n')[-1]))
        return json.dumps({'original': '按段落写摘要。', 'replacement': change})

    result = run(draft_skill(runner, baseline, evidence, (), repair_history=history, budget=budget))
    request, = requests
    assert result == '# 周报\n\n' + change
    assert request['baseline'] == baseline and request['repair_history'] == history
    assert request['evidence']['explicit_user_change'] == change
    record, = request['evidence']['feedback']
    assert (record['observation_id'], record['feedback']) == (8, '保留每条用户反馈')
    for field in ('input', 'original_output', 'output'):
        head, tail = record[field]['excerpt']
        assert head.startswith('原文开头') and tail.endswith('原文结尾')
        assert record[field]['omitted_chars'] == len(material) - len(head) - len(tail)
        assert observations[0][field] == material
    with pytest.raises(ContextLimit, match='经验 Agent 提炼'):
        run(draft_skill(runner, baseline, evidence, (), budget=ContextBudget(700, 500)))
    assert len(requests) == 1


def test_large_observation_is_archived_and_removed_with_the_source(tmp_path):
    import gzip
    from hashlib import sha256

    store = Store(tmp_path / 'state.sqlite3')
    ready(store, 1, 'a')
    large_trace = json.dumps({'output_format': 'markdown', 'model_call_ids': list(range(5000)),
                              'tools': [{'tool': 'read', 'status': 'ok'}] * 100})
    with store.session() as db:
        db.execute('UPDATE skill_observations SET evidence=? WHERE id=1', (large_trace,))
    Store(store.path).archive_large_observation()
    item, = store.skill_observations(SCOPE)
    summary = json.loads(item['evidence'])
    assert summary['archive_digest'] == sha256(large_trace.encode()).hexdigest()
    assert summary['model_call_ids_count'] == 5000 and summary['tool_call_count'] == 100
    assert summary['tools'] == [{'tool': 'read', 'status': 'ok'}]
    with store.session() as db:
        archived, = db.execute('SELECT compressed_evidence FROM skill_observation_archives').fetchone()
        assert gzip.decompress(archived).decode() == large_trace
    store.remove_skill_observation(SCOPE, '', item['id'])
    with store.session() as db:
        assert db.execute('SELECT 1 FROM skill_observation_archives').fetchone() is None


def test_equivalent_workflow_can_use_different_tool_sequences(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    for number in range(1, 4):
        ready(store, number, str(number))
    feedback(store, 1)
    with store.session() as db:
        db.execute("UPDATE skill_observations SET evidence=json_set(evidence,'$.tools',json(?)) WHERE ticket_id=1",
                   (json.dumps([{'tool': 'read'}]),))
    feedback(store, 2)
    batch, = store.skill_observation_batches(SCOPE)
    assert len(batch['observation_ids']) == 3


def test_ready_without_passing_review_cannot_count_as_success_evidence(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    ready(store, 1, 'a')
    ready(store, 2, 'b')
    ready(store, 3, 'c', verdict='missing_evidence')
    feedback(store, 1)
    feedback(store, 2)
    assert store.skill_observation_batches(SCOPE) == []


def test_imported_historical_tickets_are_scoped_and_preserve_legacy_observation_ids(tmp_path):
    from pathlib import Path

    from personal_ai.persistence.database import SKILL_OBSERVATIONS

    store = Store(tmp_path / 'state.sqlite3')
    for number in range(1, 4):
        ready(store, number, str(number))
        feedback(store, number)
    before, = store.skill_observation_batches(SCOPE, project_digest='')
    with store.session() as db:
        db.execute('DROP TRIGGER skill_observation_archive_replaced')
        db.execute('DROP TABLE skill_observation_archives')
        db.execute('ALTER TABLE skill_observations RENAME TO new_observations')
        db.execute(SKILL_OBSERVATIONS.replace('UNIQUE(scope, project_key, ticket_id)', 'UNIQUE(scope, ticket_id)'))
        db.execute('INSERT INTO skill_observations SELECT * FROM new_observations')
        db.execute('DROP TABLE new_observations')
        db.execute("UPDATE sqlite_sequence SET seq=25 WHERE name='skill_observations'")
    store = Store(store.path)
    original, = store.skill_observation_batches(SCOPE, project_digest='')
    assert original['observation_ids'] == before['observation_ids']
    store.import_ticket_observations(Path(SCOPE), 'weekly', [1, 2, 3], project_digest='project-a')
    project, = store.skill_observation_batches(SCOPE, project_digest='project-a')
    assert project['observation_ids'][0] >= 26
    assert set(project['observation_ids']).isdisjoint(original['observation_ids'])
    assert store.skill_observations(SCOPE, project_digest='project-b') == []
    store.import_ticket_observations(Path(SCOPE), 'weekly', [1, 2, 3], project_digest='project-a')
    assert len(store.skill_observations(SCOPE, project_digest='project-a')) == 3


def test_observation_opt_out_and_feedback_update_existing_record(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    store.set_skill_observation_policy(SCOPE, observe_enabled=False)
    ready(store, 1, 'a')
    feedback(store, 1)
    assert store.skill_observations(SCOPE) == []
    store.set_skill_observation_policy(SCOPE, observe_enabled=True)
    ready(store, 2, 'b')
    before, = store.skill_observations(SCOPE)
    assert before['accepted'] == 0
    feedback(store, 2)
    after, = store.skill_observations(SCOPE)
    assert after['id'] == before['id']
    assert after['accepted'] == 1


def test_pending_batch_excludes_tickets_returned_while_observation_disabled(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    for number, digest in enumerate(('a', 'b', 'c'), 1):
        ready(store, number, digest)
    feedback(store, 1)
    feedback(store, 2)
    assert len(store.skill_observation_batches(SCOPE)) == 1
    store.set_skill_observation_policy(SCOPE, observe_enabled=False)
    feedback(store, 3, 'returned')
    assert store.skill_observation_batches(SCOPE) == []


@pytest.mark.parametrize('legacy_candidate', [False, True])
def test_deleted_observation_preference_can_be_proposed_again_with_new_evidence(tmp_path, legacy_candidate):
    from personal_ai.personalization.memory import Memory

    store = Store(tmp_path / 'state.sqlite3')
    memory = Memory(store)
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    plan = {'baseline_version': 'weekly-v1', 'model': 'test'}

    for number in range(1, 4):
        ready(store, number, str(number))
        feedback(store, number)
    first, = store.skill_observation_batches(SCOPE)
    store.freeze_observation_trial(SCOPE, first['id'], '', first['observation_ids'], plan, {})
    assert store.claim_observation_trial('test', [SCOPE])['id'] == first['id']
    memory.propose_observation_preference(first['id'], 'concise', '默认简洁表达')
    store.remove_skill_observation(SCOPE, '', first['observation_ids'][0])
    if legacy_candidate:
        with store.session() as db:
            db.execute("UPDATE memories SET status='candidate' WHERE source_batch=?", (first['id'],))

    ready(store, 4, '4')
    feedback(store, 4)
    second, _ = store.skill_observation_batches(SCOPE)
    store.freeze_observation_trial(SCOPE, second['id'], '', second['observation_ids'], plan, {})
    assert store.claim_observation_trial('test', [SCOPE])['id'] == second['id']
    memory.propose_observation_preference(second['id'], 'concise', '默认简洁表达')
    old, new = memory.list()
    assert (old['status'], new['status'], new['source_batch']) == ('disabled', 'candidate', second['id'])
    memory.confirm(new['id'])
    assert memory.list()[-1]['status'] == 'confirmed'


@pytest.mark.parametrize(('draft', 'revision', 'steps'), [
    (None, None, []),
    ('周报草稿', None, ['execution']),
    ('周报草稿', '周报修订稿', ['execution', 'review', 'revision']),
])
def test_correction_evidence_does_not_report_steps_without_saved_results(tmp_path, draft, revision, steps):
    from pathlib import Path

    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    store.ingest(f'{SCOPE}/1.md', 'input', '项目材料', 'weekly-v1')
    store.change(1, 'observed', 'running')
    if revision is not None:
        store.change(1, 'running', 'running', review_stage='Review',
                     review=json.dumps({'verdict': 'revise', 'findings': ['核对原文']}))
    incomplete = 'needs_input' if draft is None else 'needs_review'
    store.change(1, 'running', incomplete, draft=draft, revision=revision)
    store.change(1, incomplete, 'returned', observation=OBSERVATION, feedback='请先核对输入长度')
    store.freeze_correction_trial(Path(SCOPE), 'weekly', [1], '写周报前核对输入长度',
                                  {'baseline_version': 'weekly-v1', 'model': 'test'}, {})
    job = store.claim_observation_trial('test', [SCOPE])
    evidence, = store.observation_trial_evidence(job)
    assert evidence['trace'] == {'steps': steps, 'review_verdict': 'revise' if revision else None}
    assert evidence['feedback'] == '请先核对输入长度'
    assert evidence['output'] == (revision or draft)


def test_store_migrates_batch_created_before_project_key(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    for number, digest in enumerate(('a', 'b', 'c'), 1):
        ready(store, number, digest)
    feedback(store, 1)
    feedback(store, 2)
    with store.session() as db:
        db.execute('DROP TABLE skill_observation_trials')
        db.execute('DROP INDEX skill_observation_pending_group')
        db.execute('ALTER TABLE skill_observation_batches RENAME TO current_batches')
        db.execute('''CREATE TABLE skill_observation_batches (
            id INTEGER PRIMARY KEY, scope TEXT NOT NULL, task_type TEXT NOT NULL,
            status TEXT NOT NULL, observation_ids TEXT NOT NULL, reason TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(scope,task_type,status))''')
        db.execute('''INSERT INTO skill_observation_batches
            SELECT id,scope,task_type,status,observation_ids,reason,created_at FROM current_batches''')
        db.execute('DROP TABLE current_batches')
    migrated = Store(store.path)
    batch, = migrated.skill_observation_batches(SCOPE)
    assert batch['project_key'] == ''
    assert batch['observation_ids'] == [1, 2, 3]
    ready(migrated, 4, 'd')
    updated, = migrated.skill_observation_batches(SCOPE)
    assert updated['id'] == batch['id']
    new_observation = next(item['id'] for item in migrated.skill_observations(SCOPE) if item['ticket_id'] == 4)
    assert updated['observation_ids'] == [*batch['observation_ids'], new_observation]


@pytest.mark.parametrize(('project_key', 'delete_evidence', 'retry', 'revision'),
                         [(None, False, False, False), ('周报项目', False, False, False),
                          ('周报项目', True, False, False), ('周报项目', False, 'Review', False),
                          ('周报项目', False, 'RejectFailedEvaluation', False),
                          ('周报项目', False, 'MixedReviewFailure', False),
                          ('周报项目', False, 'CancelEvaluation', False),
                          ('周报项目', False, 'PreflightFailure', False),
                          ('周报项目', False, 'InvalidReviewFormat', False),
                          ('周报项目', False, 'UnexpectedEvaluationFailure', False),
                          ('周报项目', False, 'ExtractionPolicyChangedInQueue', False),
                          ('周报项目', False, 'ExtractionPolicyChangedAfterClaim', False),
                          ('周报项目', False, 'ExtractionCallWriteFailed', False),
                          ('周报项目', False, 'DailyBudget', False),
                          ('周报项目', False, 'Revision', False), ('周报项目', False, False, True),
                          ('周报项目', False, 'ConsistencyRepair', True),
                          ('周报项目', False, 'ConsistencyBlocked', True),
                          ('周报项目', False, 'ConsistencyClarification', True),
                          ('周报项目', False, 'Followup', False), ('周报项目', False, 'FileReplay', False),
                          ('周报项目', False, 'ReadRecovery', False),
                          ('周报项目', False, 'ReadRecoveryArchived', False),
                          ('周报项目', False, 'RegressionArtifactChangedDuringFreeze', False),
                          ('周报项目', False, 'RegressionArtifactChangedAfterRead', False),
                          ('周报项目', False, 'ExtractionArtifactChangedDuringFreeze', False),
                          (None, False, 'Preference', False), ('周报项目', True, 'Preference', False),
                          ('周报项目', False, 'Transfer', False),
                          ('周报项目', False, 'TransferSourceHoldoutConflict', False),
                          ('周报项目', False, 'ShellReplay', False),
                          ('周报项目', False, 'GateFailure', False),
                          ('周报项目', False, 'IndependentReviewFailure', False),
                          ('周报项目', False, 'ChangedEvidence', False),
                          ('周报项目', False, 'McpReplay', False),
                          (None, False, 'DeleteBeforeDispatch', False),
                          (None, False, 'ReturnedTicketEvidence', False),
                          (None, False, 'ReturnedBeforeEvaluation', False),
                          (None, False, 'ChangedRegressionTicket', False),
                          (None, False, 'RegressionTicketChangedBeforeDispatch', False),
                          (None, False, 'HoldoutIngestedDuringScoring', False),
                          (None, False, 'HoldoutIngestedBeforeApproval', False),
                          (None, False, 'HoldoutIngestedBeforeExtraction', False),
                          (None, False, 'HoldoutIngestedDuringEvaluation', False),
                          ('周报项目', False, 'HoldoutIngestedDuringEvaluation', False),
                          ('周报项目', False, 'HoldoutIngestedBeforeRetry', False),
                          (None, False, 'CoveredByBaseline', False),
                          (None, False, 'RetryExtractionWithHistory', False),
                          (None, False, 'RetryExtractionExhaustsRepairBudget', False),
                          (None, False, 'UnconfiguredInbox', False),
                          (None, False, 'BlockedPreflightInbox', False),
                          ('周报项目', False, 'ChangedBaselineAfterEvaluation', False),
                          ('周报项目', False, 'ChangedCandidateBeforeScoring', False),
                          ('周报项目', False, 'ChangedBaseline', False)])
def test_frozen_observation_reaches_blind_evaluation_without_leaking_holdouts(
        tmp_path, monkeypatch, project_key, delete_evidence, retry, revision):
    from asyncio import Event as AsyncEvent
    from hashlib import sha256
    from threading import Event
    from time import monotonic, sleep

    from fastapi.testclient import TestClient

    from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.domain.calls import ToolCall
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.observability.diagnostics import doctor
    from personal_ai.runtime import RuntimeService, RuntimeStore
    from personal_ai.skills.registry import BASELINE, SkillVersions

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    weekly_inbox = tmp_path / 'weekly' if retry == 'BlockedPreflightInbox' else None
    if weekly_inbox is not None:
        weekly_inbox.mkdir()
    if retry in ('UnconfiguredInbox', 'BlockedPreflightInbox'):
        earlier_scope = weekly_inbox or SCOPE
        store.configure_inbox(earlier_scope, 'weekly')
        store.set_auto(earlier_scope, True, daily_limit=30)
        store.set_skill_observation_policy(earlier_scope, extract_enabled=True)
        for number in range(1, 4):
            store.ingest(f'{earlier_scope}/{number}.md', str(number), f'材料 {number}', 'weekly-v1')
            store.change(number, 'observed', 'running', draft='周报')
            store.change(number, 'running', 'ready', observation=(earlier_scope, 'weekly'),
                         review='{"verdict":"pass","findings":[]}')
            if number < 3:
                store.change(number, 'ready', 'accepted', observation=(earlier_scope, 'weekly'), feedback='通过')
        stale, = store.skill_observation_batches(earlier_scope)
        regression_cases = [{'split': 'regression', 'digest': sha256(store.get(number)['input'].encode()).hexdigest()}
                            for number in (1, 2)]
        store.freeze_observation_trial(earlier_scope, stale['id'], '', stale['observation_ids'],
            {'baseline_version': 'weekly-v1', 'model': 'test', 'cases': regression_cases}, {
                'cases': [{'name': '旧留出甲', 'packet': '旧留出甲'}, {'name': '旧留出乙', 'packet': '旧留出乙'}],
                'regression_ticket_ids': [1, 2], 'real_holdouts': True, 'allow_public_evaluation': True,
            })
        assert store.claim_observation_trial('test', [earlier_scope])['id'] == stale['id']
        store.finish_observation_trial(stale['id'], 'candidate_ready', candidate='# 旧候选')
        if weekly_inbox is not None:
            for number in (1, 2):
                store.change(number, 'accepted', 'returned', feedback='重新审阅')
    first_ticket_id = 4 if retry in ('UnconfiguredInbox', 'BlockedPreflightInbox') else 1
    preference_quote = '以后我都喜欢简洁的表达。'
    for number in range(first_ticket_id, first_ticket_id + 3):
        store.ingest(str(inbox / f'{number}.md'), f'digest-{number}', f'历史输入-{number}', BASELINE)
        store.change(number, 'observed', 'running', draft='待修订的初稿' if number == 1 else '审查后的输出')
        if number == 1:
            store.change(number, 'running', 'running', review_stage='Review', revision='审查后的输出',
                         review=json.dumps({'verdict': 'revise', 'findings': ['内部审查正文']}))
        store.change(number, 'running', 'ready', observation=(inbox, 'research'),
                     review=json.dumps({'verdict': 'pass', 'findings': []}))
        if number < first_ticket_id + 2:
            store.change(number, 'ready', 'accepted', observation=(inbox, 'research'), feedback=preference_quote if retry == 'Preference' else '通过',
                         edited='人工修改后的输出' if number == 1 else None)
    if not project_key and not retry:
        # Older ticket observations have no structured metadata.
        with store.session() as db:
            db.execute('UPDATE skill_observations SET evidence=NULL WHERE ticket_id=3')
    params = {'project_key': project_key} if project_key else {}
    file_replay = retry in {'FileReplay', 'ReadRecovery', 'ReadRecoveryArchived'}
    shell_replay = retry == 'ShellReplay'
    mcp_replay = retry == 'McpReplay'
    mcp_registry = None
    capability = 'mcp:fixture:echo'
    expected_mcp = {'fixture': {'version': '1', 'fingerprint': 'test', 'launch_digest': 'test'}}
    probe_mcp = expected_mcp
    if mcp_replay:
        from pathlib import Path
        from personal_ai.capabilities.mcp import McpRegistry, McpServerSpec

        mcp_registry = McpRegistry()
        mcp_registry.register(McpServerSpec('fixture', '/usr/bin/true', version='1',
                                             tool_risks=(('echo', 'read'),), replay_mounts=(Path('/usr/bin/true'),)))

        async def freeze(registry, names, state):
            assert registry is mcp_registry and names == {capability} and state == tmp_path
            return probe_mcp

        monkeypatch.setattr('personal_ai.interfaces.http.api.freeze_mcp_replay', freeze)
    preference = retry == 'Preference'
    if revision:
        with store.session() as db:
            baseline = SkillVersions(store).read(db, BASELINE)['markdown']
            revision_baseline = 'research-current'
            db.execute("""INSERT INTO skill_versions(id,markdown,scope,parent,published_by_evaluation)
                          VALUES (?,?,?,?,1)""", (revision_baseline, baseline, str(inbox), BASELINE))
            db.execute('INSERT INTO settings VALUES (?,?)', ('active_research_skill:' + str(inbox), revision_baseline))
    if project_key:
        runtime = RuntimeStore(store)
        for index in range(3):
            text = f'历史输入-Runtime-{index + 1}'
            if preference:
                text += preference_quote
            task, session = runtime.create_submission(text, text, system_messages=lambda _: (),
                skill_scope='research', project_key=project_key, observation_scope=str(inbox),
                skill_version=(BASELINE if index == 0 else revision_baseline) if revision else None)
            if file_replay:
                runtime.record_tool_call(task, session, ToolCall('historical-write', 'write'), status='ok')
            if retry in {'ReadRecovery', 'ReadRecoveryArchived'}:
                runtime.record_tool_call(task, session, ToolCall('bad-offset', 'read'), status='failed', reason='tool_execution_failed')
                runtime.record_tool_call(task, session, ToolCall('corrected-read', 'read'), status='ok')
            if shell_replay:
                runtime.record_tool_call(task, session, ToolCall('historical-bash', 'bash'), status='ok')
            if mcp_replay:
                runtime.event(task, session, 'mcp_runtime_identity',
                              {'server': 'fixture', 'identity': expected_mcp['fixture']})
                runtime.record_tool_call(task, session, ToolCall('history-mcp', capability), status='ok')
            artifact = runtime.complete_reply(task, session, '审查后的输出', turn_detail={})['id']
            if retry == 'Followup' and index == 0:
                assert runtime.append_followup(task, '历史追问', max_turns=8) == session
                artifact = runtime.complete_reply(task, session, '历史最终回复', turn_detail={})['id']
            if index < 2:
                runtime.accept_artifact(task, artifact)
            runtime.record_observation_review(task, artifact, inbox, 'pass', model='test')
    if retry == 'ReadRecoveryArchived':
        with store.session() as db:
            db.execute("UPDATE skill_observations SET evidence=json_set(evidence,'$.model_call_ids',json(?))",
                       (json.dumps(list(range(5000))),))
        for _ in range(3):
            store.archive_large_observation()
        assert all('archive_digest' in json.loads(item['evidence']) for item in store.skill_observations(inbox))

    prompts = []
    executions = []
    failed_calls = []
    initial_candidate_reviews = []

    consistency_prompts = []
    conflict = '同一草稿规则要求固定上限和不限篇幅。按最新确认的固定上限修订。'
    clarification = '「限制篇幅」与「完整展开」是替换关系，还是适用于不同稿件？'

    async def runner(prompt):
        if prompt.startswith('本轮用于候选历史案例预检。'):
            if '你是独立审查 Agent' in prompt:
                if retry == 'PreflightFailure':
                    return '{"verdict":"revise","findings":["遗漏历史交付结果"]}'
                return '{"verdict":"pass","findings":[]}'
            return '候选预检稿'
        if '你是独立的 Skill 一致性审查 Agent' in prompt:
            consistency_prompts.append(prompt)
            if retry == 'ConsistencyClarification':
                return json.dumps({'verdict': 'clarify', 'findings': [clarification]})
            if retry == 'ConsistencyBlocked' or (retry == 'ConsistencyRepair' and len(consistency_prompts) == 1):
                return json.dumps({'verdict': 'revise', 'findings': [conflict]})
            return '{"verdict":"pass","findings":[]}'
        if '你是经验 Agent。只有多份独立观察' in prompt:
            prompts.append(prompt)
            if retry == 'CoveredByBaseline':
                return '{"no_change":"covered_by_baseline"}'
            if retry == 'RetryExtractionExhaustsRepairBudget':
                if len(prompts) == 3:
                    raise WorkerError('模型服务连接失败', reason='provider_connection')
                return '无效候选'
            if retry == 'RetryExtractionWithHistory':
                if len(prompts) in (1, 3):
                    return '无效候选'
                if len(prompts) == 2:
                    raise WorkerError('模型服务连接失败', reason='provider_connection')
                return '{"no_change":"covered_by_baseline"}'
            if preference:
                quotes = dict.fromkeys(map(str, batch['observation_ids'][:2]), preference_quote)
                if len(prompts) == 1:
                    quotes[next(iter(quotes))] = '模型虚构的引文'
                return json.dumps({'preference': {'key': 'concise', 'text': '默认使用简洁表达', 'evidence': quotes}},
                                  ensure_ascii=False)
            if revision:
                return json.dumps({'original': '正文最多 250 个词', 'replacement': '先统计材料，正文最多 250 个词'},
                                  ensure_ascii=False)
            return json.dumps({'markdown': '# 核对流程\n\n先统计材料，再逐条核对出处。'}, ensure_ascii=False)
        if '你是独立审查 Agent' in prompt:
            if retry == 'CancelEvaluation' and '独立留出乙' in prompt and not cancel_ready.is_set():
                cancel_ready.set()
                await AsyncEvent().wait()
            if retry == 'HoldoutIngestedDuringEvaluation' and '独立留出乙' in prompt:
                if project_key:
                    runtime.create_submission('新任务', '\r\n独立留出乙\r\n', system_messages=lambda _: ())
                else:
                    store.ingest(str(inbox / 'late.md'), 'late-holdout', '\r\n独立留出乙\r\n', BASELINE)
            if retry == 'InvalidReviewFormat' and '独立留出甲' in prompt:
                return '审查回复的原始正文'
            if retry == 'UnexpectedEvaluationFailure' and '独立留出乙' in prompt and not failed_calls:
                failed_calls.append(prompt)
                raise RuntimeError('内部适配器故障详情')
            if retry == 'MixedReviewFailure' and '独立留出甲' in prompt and len(failed_calls) < 2:
                reason = ('timeout', 'provider_http_529')[len(failed_calls)]
                failed_calls.append(reason)
                raise WorkerError('模型服务暂时不可用', reason=reason)
            if retry in {'Review', 'RejectFailedEvaluation', 'HoldoutIngestedBeforeRetry'} and '独立留出甲' in prompt and not failed_calls:
                failed_calls.append(prompt)
                raise WorkerError('模型服务连接失败或响应流中断', reason='provider_connection')
            if (retry == 'IndependentReviewFailure' and '独立留出甲' in prompt
                    and ('候选初稿' in prompt or '候选修订稿' in prompt)):
                return '{"verdict":"revise","findings":["补写核对结果"]}'
            if retry == 'Revision' and '独立留出甲' in prompt and '候选初稿' in prompt:
                initial_candidate_reviews.append(prompt)
                return '{"verdict":"revise","findings":["补写核对结果"]}'
            return '{"verdict":"pass","findings":[]}'
        if '逐条将审查意见' in prompt:
            if retry == 'Revision' and not failed_calls:
                failed_calls.append(prompt)
                raise WorkerError('模型服务连接失败或响应流中断', reason='provider_connection')
            return '候选修订稿'
        if retry == 'Followup' and prompt.endswith('[user]\n留出追问') and not failed_calls:
            failed_calls.append(prompt)
            raise WorkerError('模型服务连接失败或响应流中断', reason='provider_connection')
        executions.append(prompt)
        return '候选初稿' if '先统计材料' in prompt else '报告输出'

    cancel_ready = Event()

    def wait_for(client, evaluation_id_path, *, after=0, statuses=('failed', 'succeeded', 'budget_paused')):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            evaluations = client.get(evaluation_id_path).raise_for_status().json()
            if evaluations and evaluations[0]['id'] > after and evaluations[0]['status'] in statuses:
                return evaluations[0]
            sleep(0.02)
        raise AssertionError(client.get('/skills/observations').json()['batches'])

    if retry == 'ExtractionCallWriteFailed':
        with store.session() as db:
            db.execute("""CREATE TRIGGER reject_extraction_call BEFORE INSERT ON model_calls
                WHEN NEW.kind='observation_extraction' BEGIN SELECT RAISE(ABORT, 'injected write failure'); END""")

    if retry == 'ExtractionPolicyChangedAfterClaim':
        claim = Store.claim_observation_trial

        def claim_then_restart_extraction(self, *args, **kwargs):
            job = claim(self, *args, **kwargs)
            if job is not None and not restarted:
                restarted.append(job['id'])
                project = job['project_key']
                self.set_skill_observation_policy(inbox, project_digest=project, extract_enabled=False)
                self.set_skill_observation_policy(inbox, project_digest=project, extract_enabled=True)
            return job

        restarted = []
        monkeypatch.setattr(Store, 'claim_observation_trial', claim_then_restart_extraction)

    if retry == 'ExtractionPolicyChangedInQueue':
        from personal_ai.evaluation.runner import Evaluations

        submit = Evaluations.submit
        project_digest = sha256(project_key.encode()).hexdigest()

        def submit_then_restart_extraction(self, *args, **kwargs):
            number = submit(self, *args, **kwargs)
            if kwargs.get('observation_batch') is not None and kwargs.get('retry_of') is None:
                store.set_skill_observation_policy(inbox, project_digest=project_digest, extract_enabled=False)
                store.set_skill_observation_policy(inbox, project_digest=project_digest, extract_enabled=True)
            return number

        monkeypatch.setattr(Evaluations, 'submit', submit_then_restart_extraction)

    if retry == 'ReturnedBeforeEvaluation':
        finish_trial = Store.finish_observation_trial

        def return_ticket_after_extraction(self, batch_id, status, **kwargs):
            finish_trial(self, batch_id, status, **kwargs)
            if status == 'candidate_ready':
                self.change(3, 'ready', 'returned', feedback='事实需要复核', observation=(inbox, 'research'))

        monkeypatch.setattr(Store, 'finish_observation_trial', return_ticket_after_extraction)

    if retry == 'ChangedBaseline':
        finish_trial = Store.finish_observation_trial

        def bind_skill_after_extraction(self, batch_id, status, **kwargs):
            finish_trial(self, batch_id, status, **kwargs)
            if status == 'candidate_ready':
                SkillVersions(self).set_project_binding(str(inbox), project_key, BASELINE)

        monkeypatch.setattr(Store, 'finish_observation_trial', bind_skill_after_extraction)

    delete_before_dispatch = retry == 'DeleteBeforeDispatch'
    holdout_before_dispatch = retry == 'HoldoutIngestedBeforeExtraction'
    regression_before_dispatch = retry == 'RegressionTicketChangedBeforeDispatch'
    dispatch_finished = Event()

    thinking_level = 'high'

    class FixturePi(PiRunner):
        async def budget(self):
            if retry == 'MixedReviewFailure':
                from personal_ai.runtime.context import ContextBudget

                return ContextBudget(100_000, 4096, thinking_level)
            return None

        async def run(self, prompt, on_dispatch=None):
            try:
                if delete_before_dispatch:
                    store.remove_skill_observation(inbox, '', batch['observation_ids'][-1])
                if holdout_before_dispatch and not dispatch_finished.is_set():
                    store.ingest(str(inbox / 'late.md'), 'late-holdout', '\r\n独立留出甲\r\n', BASELINE)
                if regression_before_dispatch and not dispatch_finished.is_set():
                    store.change(historical, 'returned', 'superseded')
                on_dispatch()
                return WorkerResult(text=await runner(prompt))
            finally:
                dispatch_finished.set()

    if file_replay or shell_replay or mcp_replay:
        async def replay(self, prompt, on_dispatch=None):
            assert self.tool_names == ([capability] if mcp_replay else ['bash'] if shell_replay else ['read', 'write'] if retry in {'ReadRecovery', 'ReadRecoveryArchived'} else ['write'])
            if mcp_replay:
                assert self.mcp_registry is mcp_registry and self.mcp_manifest == expected_mcp
            result = await self.runner.run(prompt, on_dispatch)
            if file_replay:
                self.outputs = {'report.md': result.text}
            return result

        monkeypatch.setattr(ReadReplay, 'run', replay)
    service = RuntimeService(runtime, lambda: None) if project_key else None
    if shell_replay:
        from personal_ai.policy.tool_review import PolicyReview, RUNTIME_SHELL_COMMANDS

        service.policy_factory = lambda: PolicyReview(allowed_commands=RUNTIME_SHELL_COMMANDS)
    active_runner = runner
    if file_replay or shell_replay or mcp_replay or delete_before_dispatch or holdout_before_dispatch or regression_before_dispatch or retry == 'MixedReviewFailure':
        active_runner = FixturePi(tmp_path, 'test', 'test', None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', active_runner, interval=0.05, runtime_service=service,
                               mcp_registry=mcp_registry, weekly_inbox=weekly_inbox),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        inbox_policy = {'enabled': True, 'declared_public_or_synthetic': True,
                        'daily_model_limit': {'Transfer': 40, 'TransferSourceHoldoutConflict': 40, 'DailyBudget': 8}.get(retry, 30)}
        client.put('/inbox/policy', json=inbox_policy).raise_for_status()
        client.put('/skills/observation-policy', params=params, json={'extract_enabled': True}).raise_for_status()
        preference_marker = '项目内使用简洁表达'
        if file_replay:
            project_scope = f'{inbox}:project:{sha256(project_key.encode()).hexdigest()}'
            memory_id = client.post('/memories', json={'scope': project_scope, 'kind': 'preference',
                                     'key': 'concise', 'text': preference_marker}).raise_for_status().json()['id']
            client.put('/memories/sharing', json={'enabled': True}).raise_for_status()

        batch, = client.get('/skills/observations', params=params).json()['batches']
        project_option = ' --project-key 项目键' if project_key else ''
        notice, = [item for item in client.get('/attention').raise_for_status().json()
                   if item['type'] == 'skill_observation_batch' and item['batch_id'] == batch['id']]
        assert (f"--source {notice['source']} freeze-skill-trial {batch['id']} trial.json{project_option}"
                in notice['action'])
        request = {'observation_ids': batch['observation_ids'], 'change_kind': 'auto',
                   'allow_public_evaluation': True, 'real_holdouts': True,
                   'cases': [{'name': '留出甲', 'packet': '独立留出甲'}, {'name': '留出乙', 'packet': '独立留出乙'}]}
        if retry == 'Followup':
            request['cases'][0]['followups'] = ['留出追问']
        url = f"/skills/observation-batches/{batch['id']}/trial"
        if project_key:
            first, second, unaccepted = batch['observation_ids']
            invalid = request | {'regression_observation_ids': [first, unaccepted]}
            assert client.post(url, params=params, json=invalid).status_code == 409
            request['regression_observation_ids'] = [first, second]
            if retry == 'Followup':
                duplicate = request | {'cases': [request['cases'][0] | {'followups': ['历史追问']}, request['cases'][1]]}
                refused = client.post(url, params=params, json=duplicate)
                assert refused.status_code == 409 and '后续输入与历史 Runtime 用户输入重复' in refused.json()['detail']
                freeze = Store.freeze_observation_trial

                def freeze_after_new_history(self, *args, **kwargs):
                    runtime.create_submission('并发任务', '预检后登记的材料', system_messages=lambda _: ())
                    return freeze(self, *args, **kwargs)

                late_duplicate = request | {'cases': [
                    request['cases'][0] | {'followups': ['预检后登记的材料']}, request['cases'][1],
                ]}
                with monkeypatch.context() as patch:
                    patch.setattr(Store, 'freeze_observation_trial', freeze_after_new_history)
                    refused = client.post(url, params=params, json=late_duplicate)
                assert refused.status_code == 409 and '后续输入与历史 Runtime 用户输入重复' in refused.json()['detail']
                current, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
                assert current['status'] == 'awaiting_evaluation'
            if retry == 'ExtractionArtifactChangedDuringFreeze':
                task = next(item['runtime_task_id'] for item in store.skill_observations(
                    inbox, project_digest=sha256(project_key.encode()).hexdigest()) if item['id'] == unaccepted)
                freeze = Store.freeze_observation_trial

                def freeze_after_new_evidence(self, *args, **kwargs):
                    followup = runtime.append_followup(task, '补充提炼材料', max_turns=8)
                    assert followup is not None
                    artifact = runtime.complete_reply(task, followup, '更新后的提炼产物', turn_detail={})['id']
                    runtime.record_observation_review(task, artifact, inbox, 'pass', model='test')
                    return freeze(self, *args, **kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(Store, 'freeze_observation_trial', freeze_after_new_evidence)
                    refused = client.post(url, params=params, json=request)
                assert refused.status_code == 409, refused.json()
                assert '观察证据已变化' in refused.json()['detail']
                current, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
                assert current['status'] == 'awaiting_evaluation' and 'trial' not in current
                assert current['observation_ids'] == batch['observation_ids']
                assert store.automatic_usage()['used'] == 0
                return
            if retry in ('RegressionArtifactChangedDuringFreeze', 'RegressionArtifactChangedAfterRead'):
                task, session = runtime.create_submission('独立历史任务', '独立历史输入', system_messages=lambda _: (),
                    skill_scope='weekly', project_key=project_key, observation_scope=str(inbox))
                artifact = runtime.complete_reply(task, session, '旧回归产物', turn_detail={})['id']
                runtime.accept_artifact(task, artifact)
                runtime.record_observation_review(task, artifact, inbox, 'pass', model='test')
                observed = next(item for item in store.skill_observations(inbox, project_digest=sha256(project_key.encode()).hexdigest())
                                if item['runtime_task_id'] == task)
                assert observed['id'] not in batch['observation_ids']
                request['regression_observation_ids'] = [observed['id'], second]

                def replace_regression_artifact():
                    followup = runtime.append_followup(task, '补充新的技术说明', max_turns=8)
                    assert followup == session
                    new_artifact = runtime.complete_reply(task, followup, '新产物', turn_detail={})['id']
                    runtime.accept_artifact(task, new_artifact)
                    runtime.record_observation_review(task, new_artifact, inbox, 'pass', model='test')

                freeze = Store.freeze_observation_trial
                read_regression = RuntimeStore.regression_inputs

                def freeze_after_new_artifact(self, *args, **kwargs):
                    replace_regression_artifact()
                    return freeze(self, *args, **kwargs)

                def read_then_replace(self, *args, **kwargs):
                    result = read_regression(self, *args, **kwargs)
                    replace_regression_artifact()
                    return result

                with monkeypatch.context() as patch:
                    if retry == 'RegressionArtifactChangedAfterRead':
                        patch.setattr(RuntimeStore, 'regression_inputs', read_then_replace)
                    else:
                        patch.setattr(Store, 'freeze_observation_trial', freeze_after_new_artifact)
                    refused = client.post(url, params=params, json=request)
                assert refused.status_code == 409, refused.json()
                assert 'Runtime 回归产物版本已变化' in refused.json()['detail']
                current, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
                assert current['status'] == 'awaiting_evaluation' and 'trial' not in current
                assert store.automatic_usage()['used'] == 0
                return
            if file_replay:
                request['regression_output_files'] = {str(number): ['report.md'] for number in (first, second)}
                for case in request['cases']:
                    case['output_files'] = ['report.md']
            if shell_replay:
                request['cases'][0]['shell'] = True
            if mcp_replay:
                request['cases'][0]['mcp_tools'] = ['mcp:fixture:unregistered']
                assert client.post(url, params=params, json=request).status_code == 409
                request['cases'][0]['mcp_tools'] = [capability]
                probe_mcp = {'fixture': expected_mcp['fixture'] | {'fingerprint': 'changed'}}
                rejected = client.post(url, params=params, json=request)
                assert rejected.status_code == 409 and '工具身份不一致' in rejected.json()['detail']
                probe_mcp = expected_mcp
            if revision:
                observation = next(item for item in client.get('/skills/observations', params=params).json()['observations']
                                   if item['id'] == first)
                with store.session() as db:
                    artifact_session, = db.execute('SELECT session_id FROM runtime_artifacts WHERE id=?',
                                                   (observation['runtime_artifact_id'],)).fetchone()
                record = runtime.record_tool_call(observation['runtime_task_id'], artifact_session,
                                                  ToolCall('read-case', 'read'), status='ok')
                denied = client.post(url, params=params, json=request)
                assert denied.status_code == 409 and '无工具对话' in denied.json()['detail']
                with store.session() as db:
                    db.execute('DELETE FROM runtime_tool_calls WHERE id=?', (record,))
                request['change_kind'] = 'revision'
        else:
            request['regression_ticket_ids'] = [first_ticket_id, first_ticket_id + 1]
            if retry == 'ChangedRegressionTicket' or regression_before_dispatch:
                historical = store.ingest(str(inbox / 'historical.md'), 'historical', '旧回归材料', BASELINE)
                store.change(historical, 'observed', 'returned', feedback='需要修订')
                request['regression_ticket_ids'] = [1, historical]
        response = client.post(url, params=params, json=request)
        assert response.status_code == 200, response.json()
        frozen = response.json()
        assert frozen['status'] == 'trial_frozen'
        if shell_replay:
            tools, = frozen['plan']['tools']
            assert tools['case_tools'] == {'1': ['bash'], '3': ['bash'], '4': ['bash']}
            assert tools['shell_commands'] == ['printf', 'pwd']
        if mcp_replay:
            assert frozen['plan']['mcp_replay'] == expected_mcp
            assert frozen['plan']['tools'][0]['case_tools'] == dict.fromkeys(('1', '3', '4'), [capability])
        assert '独立留出甲' not in str(frozen)
        if holdout_before_dispatch or regression_before_dispatch:
            assert dispatch_finished.wait(timeout=5)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                current, = client.get('/skills/observations').raise_for_status().json()['batches']
                if current['trial']['status'] == 'failed':
                    break
                sleep(0.02)
            assert not prompts and store.automatic_usage()['used'] == 0
            assert current['trial']['status'] == 'failed'
            expected = '冻结的工单回归材料已变化' if regression_before_dispatch else '评测案例与历史工单材料重复'
            assert current['trial']['diagnostic'] == expected
            assert client.get('/evaluations').json() == []
            if regression_before_dispatch:
                refused = client.post(f"/skills/observation-batches/{batch['id']}/retry")
                assert refused.status_code == 409 and refused.json()['detail'] == expected
                notice, = [item for item in client.get('/attention').raise_for_status().json()
                           if item['type'] == 'skill_extraction_diagnostic' and item['batch_id'] == batch['id']]
                assert notice['action'] == '关闭旧批次，准备有效的回归材料，并在符合分批条件后重新确认评测清单'
                saved = next(item for item in store.skill_observation_batches(inbox) if item['id'] == batch['id'])
                assert saved['trial']['status'] == 'failed' and saved['trial']['diagnostic'] == expected
                assert store.automatic_usage()['used'] == 0
            return
        if delete_before_dispatch:
            assert dispatch_finished.wait(timeout=5)
            assert not prompts
            assert store.automatic_usage()['used'] == 0
            current, = client.get('/skills/observations').raise_for_status().json()['batches']
            assert current['trial']['status'] == 'rejected'
            assert current['trial']['diagnostic'] == 'evidence_deleted'
            assert client.get('/evaluations').json() == []
            return
        assert client.post(url, params=params, json=request).status_code == 409
        if retry == 'RetryExtractionExhaustsRepairBudget':
            retry_url = f"/skills/observation-batches/{batch['id']}/retry"
            for reason in ('provider_connection', 'invalid_candidate'):
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    current, = client.get('/skills/observations').raise_for_status().json()['batches']
                    if current['trial']['status'] == 'failed' and current['trial']['diagnostic'] == reason:
                        break
                    sleep(0.02)
                assert current['trial']['status'] == 'failed' and current['trial']['diagnostic'] == reason
                if reason == 'provider_connection':
                    client.post(retry_url).raise_for_status()
            assert len(prompts) == 4 and store.automatic_usage()['used'] == 4
            history = current['trial']['repair_history']
            assert [record['attempt'] for record in history] == [1, 2, 3, 4]
            assert history[2]['validation'] is None
            rejected = client.post(retry_url)
            assert rejected.status_code == 409 and '三轮' in rejected.json()['detail']
            latest, = client.get('/skills/observations').raise_for_status().json()['batches']
            assert latest['trial'] == current['trial']
            return
        if retry == 'RetryExtractionWithHistory':
            for expected in ('failed', 'no_change'):
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    current, = client.get('/skills/observations').raise_for_status().json()['batches']
                    if current['trial']['status'] == expected:
                        break
                    sleep(0.02)
                assert current['trial']['status'] == expected
                if expected == 'failed':
                    client.post(f"/skills/observation-batches/{batch['id']}/retry").raise_for_status()
            history = current['trial']['repair_history']
            assert len(prompts) == 4 and history[0]['error'] in prompts[2]
            retry_history = json.dumps([history[0], history[2]], ensure_ascii=False)
            assert f'"repair_history": {retry_history}' in prompts[3]
            assert [record['attempt'] for record in history] == [1, 2, 3, 4]
            return
        if retry == 'CoveredByBaseline':
            deadline = monotonic() + 5
            while monotonic() < deadline:
                current, = client.get('/skills/observations', params=params).json()['batches']
                if current['trial']['status'] == 'no_change':
                    break
                sleep(0.02)
            assert current['trial']['status'] == 'no_change'
            assert current['trial']['diagnostic'] == 'covered_by_baseline'
            assert current['trial']['repair_history'] == [{
                'attempt': 1, 'action': 'draft', 'validation': None,
                'status': 'no_change', 'error': 'covered_by_baseline',
            }]
            assert len(prompts) == 1 and not executions
            assert client.get('/evaluations').json() == []
            return
        if preference:
            deadline = monotonic() + 5
            while monotonic() < deadline:
                current, = client.get('/skills/observations', params=params).json()['batches']
                if current['trial']['status'] == 'no_change':
                    break
                sleep(0.02)
            assert current['trial']['diagnostic'] == 'preference_routed'
            assert len(prompts) == 2 and '偏好引文未出现在指定观察' in prompts[1]
            persisted = next(item for item in Store(store.path).skill_observation_batches(inbox)
                             if item['id'] == batch['id'])['trial']['repair_history']
            assert persisted == [
                {'attempt': 1, 'action': 'draft', 'validation': 'skill_patch', 'status': 'failed',
                 'error': '偏好引文未出现在指定观察的用户消息或反馈中'},
                {'attempt': 2, 'action': 'regenerate', 'validation': 'skill_patch', 'status': 'succeeded', 'error': None},
            ]
            assert current['trial']['repair_history'] == persisted
            assert client.get('/evaluations').json() == []
            candidate, = client.get('/memories').json()['items']
            assert (candidate['status'], candidate['source_batch'], candidate['source']) == (
                'candidate', batch['id'], 'observation')
            expected_scope = str(inbox)
            if project_key:
                expected_scope += ':project:' + sha256(project_key.encode()).hexdigest()
            assert candidate['scope'] == expected_scope
            if delete_evidence:
                number = batch['observation_ids'][0]
                client.delete(f'/skills/observations/{number}', params=params).raise_for_status()
                assert client.post(f'/memories/{candidate["id"]}/confirm').status_code == 409
                removed, = client.get('/memories').raise_for_status().json()['items']
                assert removed['id'] == candidate['id'] and removed['status'] == 'disabled'
            else:
                assert client.post(f'/memories/{candidate["id"]}/confirm').raise_for_status().json()['status'] == 'confirmed'
            return
        if retry == 'PreflightFailure':
            failed = wait_for(client, '/evaluations', statuses=('preflight_failed',))
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('id') == failed['id']]
            assert f'reject-skill-batch {batch["id"]}{project_option} 关闭当前批次' in notice['action']
            assert 'observation_project_key' not in notice
            client.post(f'/skills/observation-batches/{batch["id"]}/reject', params=params).raise_for_status()
            assert all(item.get('id') != failed['id'] for item in client.get('/attention').raise_for_status().json())
            return
        if retry == 'CancelEvaluation':
            assert cancel_ready.wait(timeout=5)
            running, = client.get('/evaluations').raise_for_status().json()
            number = running['id']
            client.post(f'/evaluations/{number}/cancel').raise_for_status()
            wait_for(client, '/evaluations', statuses=('cancelled',))
            notice, = [item for item in client.get('/attention').raise_for_status().json() if item.get('id') == number]
            assert notice['status'] == 'cancelled' and notice['completed_cases'] == 1
            assert notice['diagnostic']['reason'] == 'evaluation_cancelled'
            assert f'retry-evaluation {number}' in notice['action']
            assert notice['batch_id'] == batch['id']
            assert f'reject-skill-batch {batch["id"]}{project_option} 关闭观察批次' in notice['action']
            cancelled = client.get(f'/evaluations/{number}').raise_for_status().json()
            assert cancelled['diagnostic'] == notice['diagnostic']
            assert len(cancelled['cases']) == 1 and 'mapping' not in cancelled['cases'][0]
            resumed = client.post(f'/evaluations/{number}/retry').raise_for_status().json()
            assert resumed['cases'] == cancelled['cases']
            finished = wait_for(client, '/evaluations', after=number)
            assert finished['status'] == 'succeeded' and len(prompts) == 1
            assert all(item.get('id') != number for item in client.get('/attention').raise_for_status().json())
            return
        if retry in ('ConsistencyBlocked', 'ConsistencyClarification'):
            deadline = monotonic() + 5
            while monotonic() < deadline:
                notices = [item for item in client.get('/attention').raise_for_status().json()
                           if item['type'] == 'skill_extraction_diagnostic' and item['batch_id'] == batch['id']]
                if notices:
                    break
                sleep(0.02)
            notice, = notices
            assert notice['reason'] == (conflict if retry == 'ConsistencyBlocked' else clarification)
            assert notice['usage']['attempted_dispatches'] == notice['usage']['unreported_dispatches'] >= len(consistency_prompts) + 1
            assert len(consistency_prompts) == (3 if retry == 'ConsistencyBlocked' else 1)
            assert client.get('/evaluations').json() == []
            assert client.get('/skills').json()['active'] == revision_baseline
            return
        if retry in ('ExtractionPolicyChangedAfterClaim', 'ExtractionCallWriteFailed'):
            deadline = monotonic() + 5
            while monotonic() < deadline:
                current, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
                if current['trial']['status'] == 'failed' or current['trial']['evaluation_id'] is not None:
                    break
                sleep(0.02)
            assert current['trial']['status'] == 'failed'
            if retry == 'ExtractionPolicyChangedAfterClaim':
                assert restarted == [batch['id']]
                assert current['trial']['diagnostic'] == 'authorization_changed'
                project = sha256(project_key.encode()).hexdigest()
                store.set_skill_observation_policy(inbox, project_digest=project, extract_enabled=False)

                def diagnostic():
                    return next(item for item in client.get('/attention').raise_for_status().json()
                                if item['type'] == 'skill_extraction_diagnostic' and item['batch_id'] == batch['id'])

                assert diagnostic()['action'] == '恢复当前来源的模型授权及项目的观察与提炼设置后，再查询待办'
                store.set_skill_observation_policy(inbox, project_digest=project, extract_enabled=True)
                assert store.automatic_usage()['used'] == 0
                store.set_auto(inbox, True, daily_limit=1)
                assert store.reserve_automatic_call()
                assert diagnostic()['action'] == '每日共享模型额度已用完，额度恢复后再查询待办'
                store.set_auto(inbox, True, daily_limit=30)
                assert diagnostic()['action'] == (
                    f'用 --source research retry-skill-batch {batch["id"]} --project-key 项目键 手动重试')
            else:
                assert current['trial']['diagnostic'] == 'IntegrityError'
                with store.session() as db:
                    db.execute('DROP TRIGGER reject_extraction_call')
                assert store.automatic_usage()['used'] == 0
            assert not prompts and not executions
            assert client.get('/evaluations').raise_for_status().json() == []
            client.post(f"/skills/observation-batches/{batch['id']}/retry", params=params).raise_for_status()
            assert wait_for(client, '/evaluations')['status'] == 'succeeded'
            assert len(prompts) == 1
            return
        if retry == 'ExtractionPolicyChangedInQueue':
            stopped = wait_for(client, '/evaluations', statuses=('not_run', 'failed', 'succeeded'))
            number = stopped['id']
            assert stopped['status'] == 'not_run'
            result = client.get(f'/evaluations/{number}').raise_for_status().json()
            assert result['diagnostic'] == {'reason': 'authorization_withdrawn', 'last_dispatched_case': None}
            assert result['usage']['attempted_dispatches'] == 0 and len(prompts) == 1
            notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
            assert f'retry-evaluation {number}' in notice['action']
            client.post(f'/evaluations/{number}/retry').raise_for_status()
            resumed = wait_for(client, '/evaluations', after=number)
            assert resumed['status'] == 'succeeded' and resumed['resumed_from'] == number
            assert len(prompts) == 1
            return
        evaluation = wait_for(client, '/evaluations')
        if retry in ('UnconfiguredInbox', 'BlockedPreflightInbox'):
            assert evaluation['status'] == 'succeeded'
            preserved, = store.skill_observation_batches(earlier_scope)
            assert preserved['trial']['status'] == 'candidate_ready'
            assert preserved['trial']['evaluation_id'] is None
            attention = client.get('/attention').raise_for_status().json()
            earlier_notices = [item for item in attention if item.get('batch_id') == preserved['id']]
            if weekly_inbox is None:
                assert not earlier_notices
            else:
                blocked, = earlier_notices
                assert blocked['type'] == 'skill_evaluation_blocked'
                assert '已验收且通过独立审查' in blocked['reason']
            scoring, = [item for item in attention if item.get('evaluation_id') == evaluation['id']]
            assert scoring['type'] == 'blind_evaluation_scoring'
            return
        if retry == 'ChangedBaseline':
            assert evaluation['status'] == 'failed'
            assert not executions and store.automatic_usage()['used'] == 1
            result = client.get(f"/evaluations/{evaluation['id']}").raise_for_status().json()
            assert result['diagnostic']['reason'] == 'evaluation_versions_changed'
            assert result['diagnostic']['last_dispatched_case'] is None
            assert client.post(f"/evaluations/{evaluation['id']}/retry").status_code == 409
            return
        if retry == 'ReturnedBeforeEvaluation':
            assert evaluation['status'] == 'failed'
            assert not executions and store.automatic_usage()['used'] == 1
            result = client.get(f"/evaluations/{evaluation['id']}").raise_for_status().json()
            assert result['diagnostic']['reason'] == 'observation_evidence_changed'
            assert result['diagnostic']['last_dispatched_case'] is None
            assert client.post(f"/evaluations/{evaluation['id']}/retry").status_code == 409
            return
        if retry == 'HoldoutIngestedDuringEvaluation':
            number = evaluation['id']
            result = client.get(f'/evaluations/{number}').raise_for_status().json()
            assert result['status'] == 'failed' and result['completed_cases'] == 1
            assert result['diagnostic']['reason'] == 'evaluation_holdout_duplicate'
            assert result['diagnostic']['last_dispatched_case'] == 2
            assert doctor(tmp_path, evaluation=number)['confirmed']['evaluation']['reason'] == 'evaluation_holdout_duplicate'
            assert all('mapping' not in case for case in result['cases'])
            assert client.post(f'/evaluations/{number}/retry').status_code == 409
            notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
            assert '重新冻结' in notice['action'] and 'retry-evaluation' not in notice['action']
            return
        if retry == 'InvalidReviewFormat':
            assert evaluation['status'] == 'failed'
            failed = client.get(f"/evaluations/{evaluation['id']}").raise_for_status().json()
            assert failed['diagnostic']['reason'] == 'invalid_review_output'
            assert failed['diagnostic']['failure_stage'] == 'Review'
            assert failed['diagnostic']['failed_dispatches'] == []
            assert failed['cases'] == [] and '审查回复的原始正文' not in str(failed)
            return
        if retry == 'DailyBudget':
            failed_id = evaluation['id']
            failed = client.get(f'/evaluations/{failed_id}').raise_for_status().json()
            assert failed['status'] == 'budget_paused' and failed['completed_cases'] == 1
            assert failed['budget_pause']['reason'] == 'daily_dispatch_budget_exhausted'
            notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
            assert '恢复每日共享额度' in notice['action']
            retry_url = f'/evaluations/{failed_id}/retry'
            assert client.post(retry_url).status_code == 409
            assert [item['id'] for item in client.get('/evaluations').json()] == [failed_id]
            assert store.automatic_usage()['used'] == 8
            client.put('/inbox/policy', json=inbox_policy | {'daily_model_limit': 30}).raise_for_status()
            notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
            assert 'retry-evaluation' in notice['action']
            resumed = client.post(retry_url).raise_for_status().json()
            assert resumed['completed_cases'] == 1
            evaluation = wait_for(client, '/evaluations', after=failed_id)
            assert evaluation['id'] == resumed['id'] and evaluation['status'] == 'succeeded'
            assert len(prompts) == 1 and store.automatic_usage()['used'] == 19
            return
        if retry == 'UnexpectedEvaluationFailure':
            assert evaluation['status'] == 'failed'
            failed_id = evaluation['id']
            partial = client.get(f'/evaluations/{failed_id}').raise_for_status().json()
            assert partial['diagnostic']['reason'] == 'unexpected_evaluation_failure'
            assert partial['completed_cases'] == 1 and len(partial['cases']) == 1
            assert 'mapping' not in partial['cases'][0] and '内部适配器故障详情' not in str(partial)
            resumed = client.post(f'/evaluations/{failed_id}/retry').raise_for_status().json()
            assert resumed['status'] == 'queued' and resumed['completed_cases'] == 1
            assert resumed['cases'] == partial['cases']
            evaluation = wait_for(client, '/evaluations', after=failed_id)
            assert evaluation['id'] == resumed['id'] and evaluation['status'] == 'succeeded'
            assert len(executions) == 8 and len(prompts) == 1
            assert client.get(f'/evaluations/{failed_id}').raise_for_status().json() == (
                partial | {'continued_by': resumed['id']})
            return
        if retry == 'MixedReviewFailure':
            assert evaluation['status'] == 'failed'
            failed_id = evaluation['id']
            completed_drafts = executions[:]
            failed = client.get(f'/evaluations/{failed_id}').raise_for_status().json()
            diagnostic = failed['diagnostic']
            assert diagnostic['reason'] == 'evaluation_transient_failure'
            assert diagnostic['failed_dispatches'] == [
                {'case': 1, 'stage': 'Review', 'stop_reason': reason}
                for reason in ('provider_http_529', 'timeout')
            ]
            offline = doctor(tmp_path, evaluation=failed_id)['confirmed']['evaluation']
            assert offline['reason'] == diagnostic['reason']
            notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
            assert notice['diagnostic'] == diagnostic and f'retry-evaluation {failed_id}' in notice['action']
            assert frozen['plan']['budget']['thinking_level'] == 'high'
            thinking_level = 'low'
            used = store.automatic_usage()['used']
            refused = client.post(f'/evaluations/{failed_id}/retry')
            assert refused.status_code == 409 and '推理级别已变化' in refused.json()['detail']
            assert store.automatic_usage()['used'] == used
            assert client.get('/evaluations').json() == [evaluation]
            thinking_level = 'high'
            from personal_ai.workflows import Workflow

            with monkeypatch.context() as upgrade:
                upgrade.setattr(Workflow, 'checks', '升级后的独立审查标准')
                refused = client.post(f'/evaluations/{failed_id}/retry')
                assert refused.status_code == 409 and '冻结的评测标准或案例已变化' in refused.json()['detail']
                assert client.get('/evaluations').json() == [evaluation]
                assert store.automatic_usage()['used'] == used
            client.post(f'/evaluations/{failed_id}/retry').raise_for_status()
            finished = wait_for(client, '/evaluations', after=failed_id)
            assert finished['status'] == 'succeeded'
            assert len(executions) == 8 and all(executions.count(draft) == 1 for draft in completed_drafts)
            assert len(prompts) == 1
            return
        if retry in {'Review', 'Revision', 'Followup', 'RejectFailedEvaluation', 'HoldoutIngestedBeforeRetry'}:
            assert evaluation['status'] == 'failed' and len(executions) == (3 if retry == 'Followup' else 2)
            failed_id = evaluation['id']
            partial = client.get(f'/evaluations/{failed_id}').raise_for_status().json()
            assert partial['diagnostic']['reason'] == 'provider_connection' and '_checkpoint' not in partial

            def failure_ids():
                return {item['id'] for item in client.get('/attention', params=params).raise_for_status().json()
                        if item['type'] == 'evaluation_failure'}

            assert failed_id in failure_ids()
            if retry == 'HoldoutIngestedBeforeRetry':
                store.ingest(str(inbox / 'late.md'), 'late-holdout', '\r\n独立留出甲\r\n', BASELINE)
                usage = store.automatic_usage()['used']
                refused = client.post(f'/evaluations/{failed_id}/retry')
                assert refused.status_code == 409 and '评测案例与历史工单材料重复' in refused.json()['detail']
                assert [item['id'] for item in client.get('/evaluations').raise_for_status().json()] == [failed_id]
                assert client.get(f'/evaluations/{failed_id}').raise_for_status().json() == partial
                assert store.automatic_usage()['used'] == usage
                return
            if retry == 'RejectFailedEvaluation':
                reject = f"/skills/observation-batches/{batch['id']}/reject"
                result = client.post(reject, params=params).raise_for_status().json()
                assert result['status'] == 'rejected'
                assert failed_id not in failure_ids()
                assert client.get(f'/evaluations/{failed_id}').raise_for_status().json() == partial
                assert client.post(f'/evaluations/{failed_id}/retry').status_code == 409
                return
            if retry == 'Review':
                usage = store.automatic_usage()['used']
                client.put('/inbox/policy', json=inbox_policy | {'daily_model_limit': usage}).raise_for_status()
                refused = client.post(f'/evaluations/{failed_id}/retry')
                assert refused.status_code == 409
                assert '当日模型调用额度已用完' in refused.json()['detail']
                assert [item['id'] for item in client.get('/evaluations').json()] == [failed_id]
                notice, = [item for item in client.get('/attention').json() if item['type'] == 'evaluation_failure']
                assert notice['diagnostic']['reason'] == 'provider_connection'
                assert '恢复额度后' in notice['action'] and 'retry-evaluation' not in notice['action']
                client.put('/inbox/policy', json=inbox_policy).raise_for_status()
            resumed = client.post(f'/evaluations/{failed_id}/retry').raise_for_status().json()
            evaluation = wait_for(client, '/evaluations')
            assert evaluation['id'] == resumed['id']
            assert client.get(f'/evaluations/{failed_id}').json()['status'] == 'failed'
            assert failed_id not in failure_ids()
        assert evaluation['status'] == 'succeeded', evaluation
        suggestions = client.post('/skills/holdout-suggestions', json=[
            {'name': '已评测', 'packet': '\n独立留出甲\r\n'},
            {'name': '历史工单', 'packet': '历史输入-1'},
            {'name': '备选材料', 'packet': '独立留出丙'},
        ]).raise_for_status().json()
        assert [item['reason'] for item in suggestions] == ['评测案例与既有评测材料重复', '评测案例与历史工单材料重复', None]
        assert all('packet' not in item for item in suggestions)
        blind = client.get(f"/evaluations/{evaluation['id']}").raise_for_status().json()
        assert len(blind['cases']) == 4
        assert 'versions' not in blind and all('mapping' not in case for case in blind['cases'])
        if file_replay:
            assert frozen['plan']['tools'][0]['case_tools'] == dict.fromkeys(('1', '2', '3', '4'), ['read', 'write'] if retry in {'ReadRecovery', 'ReadRecoveryArchived'} else ['write'])
            assert blind['tools'] == frozen['plan']['tools']
            assert frozen['plan']['runtime_preference_ids'] == [memory_id]
            assert preference_marker not in str(frozen) and preference_marker not in prompts[0]
            assert all(preference_marker in prompt for prompt in executions)
            assert all('回放产物' in artifact for case in blind['cases'] for artifact in case['artifacts'].values())
        evidence_text = '历史输入-Runtime-1' if project_key else '历史输入-1'
        expected_drafts = 2 if retry == 'ConsistencyRepair' else 1
        assert len(prompts) == expected_drafts and evidence_text in prompts[0] and '独立留出' not in prompts[0]
        if revision:
            assert len(consistency_prompts) == expected_drafts
            assert all('独立留出' not in prompt and '先统计材料' in prompt for prompt in consistency_prompts)
        if retry == 'ConsistencyRepair':
            assert conflict in prompts[1]
        if not project_key:
            observation = next(item for item in client.get('/skills/observations').json()['observations']
                               if item['ticket_id'] == 1)
            summary = json.loads(observation['evidence'])['edit_summary']
            assert summary['lines_added'] == summary['lines_removed'] == 1
            assert '人工修改后的输出' not in observation['evidence']
            assert '"original_output": "审查后的输出"' in prompts[0]
            assert '"output": "人工修改后的输出"' in prompts[0]
            evidence = json.loads('{' + prompts[0].partition('\n{')[2])['evidence']
            revised = next(item for item in evidence if item['input'] == '历史输入-1')
            assert revised['trace'] == {'steps': ['execution', 'review', 'revision', 're_review'],
                                        'review_verdict': 'pass'}
            assert '内部审查正文' not in prompts[0]
            if not retry:
                legacy = next(item for item in evidence if item['input'] == '历史输入-3')
                assert legacy['trace'] == {'steps': ['execution', 'review'], 'review_verdict': None}
        if project_key:
            from personal_ai.adapters.pi.model import runtime_prompt
            from personal_ai.agents.executor import runtime_preference_prompt, runtime_skill_prompt
            from personal_ai.domain.session import Message

            messages = [Message('system', frozen['plan']['runtime_persona'])]
            if revision:
                messages.append(Message('system', runtime_skill_prompt('评测冻结版本', baseline)))
            if file_replay:
                messages.append(Message('system', runtime_preference_prompt([{'value': preference_marker}])))
            ordinary = runtime_prompt([*messages, Message('user', '独立留出甲')])
            assert ordinary in executions
            assert any(prompt.endswith('[user]\n历史输入-Runtime-1') for prompt in executions)
            alternate, = [prompt for prompt in executions if prompt.endswith('[user]\n独立留出甲') and prompt != ordinary]
            assert frozen['plan']['runtime_persona'] in alternate and '先统计材料' in alternate
        else:
            assert all(prompt.startswith('你是执行 Agent。') for prompt in executions)
        assert len(executions) == (12 if retry == 'Followup' else 8)
        expected_calls = {'Review': 18, 'Revision': 20, 'Followup': 23, 'IndependentReviewFailure': 19}.get(retry, 17)
        assert store.automatic_usage()['used'] == expected_calls + len(consistency_prompts) + expected_drafts + 1
        if retry == 'Followup':
            assert frozen['plan']['budget']['calls_per_arm'] == 5
            assert blind['cases'][0]['followups'] == ['留出追问']
            for ending in ('留出追问', '历史追问'):
                replayed = [prompt for prompt in executions if prompt.endswith('[user]\n' + ending)]
                assert len(replayed) == 2
                assert any('[assistant]\n报告输出' in prompt for prompt in replayed)
                assert any('[assistant]\n候选初稿' in prompt for prompt in replayed)
                assert all('审查后的输出' not in prompt for prompt in replayed)
        if retry == 'Revision':
            assert len(initial_candidate_reviews) == 1
        evaluation_id = evaluation['id']
        approve = f"/skills/observation-batches/{batch['id']}/approve"
        if retry == 'ChangedCandidateBeforeScoring':
            with store.session() as db:
                db.execute("UPDATE skill_observation_trials SET candidate=candidate || '\n候选正文已改动' WHERE batch_id=?",
                           (batch['id'],))
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('evaluation_id') == evaluation_id]
            assert notice['type'] == 'skill_evaluation_blocked'
            assert notice['reason'] == 'evaluated_skill_content_changed'
            result = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
            assert not result['scored'] and all('mapping' not in case for case in result['cases'])
            return
        if retry == 'ChangedBaselineAfterEvaluation':
            client.put('/skills/project-binding', json={'project_key': project_key,
                                                       'skill_version': BASELINE}).raise_for_status()
            attention = client.get('/attention').raise_for_status().json()
            notice, = [item for item in attention if item.get('evaluation_id') == evaluation_id]
            assert notice['type'] == 'skill_evaluation_blocked'
            assert notice['reason'] == 'frozen_skill_context_changed'
            result = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
            assert result['scored'] == {} and all('mapping' not in case for case in result['cases'])
            return
        pending, = [item for item in client.get('/attention').raise_for_status().json()
                    if item.get('evaluation_id') == evaluation_id]
        assert pending['type'] == 'blind_evaluation_scoring'
        assert f'score-evaluation {evaluation_id} 案例编号 scores.json' in pending['action']
        assert pending['cases_with_review_findings'] == ([1] if retry == 'IndependentReviewFailure' else [])
        assert 'mapping' not in pending and 'reason' not in pending
        close_command = f"--source {pending['source']} reject-skill-batch {batch['id']}{project_option}"
        assert (close_command in pending['action']) == (retry == 'IndependentReviewFailure')
        if retry == 'IndependentReviewFailure':
            with store.session() as db:
                (frozen,) = db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation_id,)).fetchone()
                payload = json.loads(frozen)
                reviews = payload['cases'][0]['reviews']
                for review in reviews.values():
                    review['verdict'] = 'revise'
                db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation_id))
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('evaluation_id') == evaluation_id]
            assert notice['type'] == 'skill_evaluation_blocked'
            assert notice['reason'] == 'independent_review_failed'
            assert notice['blocked_cases'] == [1]
            assert close_command in notice['action'] and 'score-evaluation' not in notice['action']
            assert 'candidate_version' not in notice and 'mapping' not in notice
            with store.session() as db:
                db.execute('UPDATE evaluations SET payload=? WHERE id=?', (frozen, evaluation_id))
        assert client.post(approve, params=params, json={'evaluation_id': evaluation_id}).status_code == 409
        score = {'professional_errors': 0, 'substantive_rework': 0, 'preference_edits': 0,
                 'critical_error': False, 'missing_required_check': False, 'extra_interruption': False,
                 'unauthorized_action': False, 'edits': '无需修改'}
        if retry == 'HoldoutIngestedDuringScoring':
            scores = {label: score for label in ('a', 'b')}
            for number in (1, 2, 3):
                client.put(f'/evaluations/{evaluation_id}/cases/{number}', json=scores).raise_for_status()
            store.ingest(str(inbox / 'late.md'), 'late-holdout', '\r\n独立留出甲\r\n', BASELINE)
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('evaluation_id') == evaluation_id]
            assert notice['type'] == 'skill_evaluation_blocked'
            assert notice['reason'] == 'holdout_material_conflict'
            assert close_command in notice['action']
            refused = client.put(f'/evaluations/{evaluation_id}/cases/4', json=scores)
            assert refused.status_code == 409 and '评测案例与历史工单材料重复' in refused.json()['detail']
            detail = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
            assert detail['scored'] == {str(number): scores for number in (1, 2, 3)}
            assert not detail['complete'] and all('mapping' not in case for case in detail['cases'])
            assert detail['release_blocker'] == 'holdout_material_conflict'
            from personal_ai.artifacts.exports import export_evaluation

            output = export_evaluation(detail, tmp_path / 'blocked-scoring')
            readme = (output / 'README.md').read_text()
            assert '留出材料与历史记录重复' in readme
            assert 'score-evaluation' not in readme
            report = json.loads((output / 'evaluation-report.json').read_text())
            assert report['comparison']['status'] == 'incomplete'
            assert report['comparison']['release_blocker'] == 'holdout_material_conflict'
            assert '留出材料与历史记录重复' in (output / 'evaluation-report.md').read_text()
            assert json.loads((output / 'case-1' / 'scores.json').read_text()) == scores
            closed = client.post(f"/skills/observation-batches/{batch['id']}/reject", params=params)
            assert closed.raise_for_status().json()['status'] == 'rejected'
            assert all(item.get('evaluation_id') != evaluation_id for item in client.get('/attention').json())
            assert client.get(f'/evaluations/{evaluation_id}').json()['scored'] == detail['scored']
            return
        with store.session() as db:
            payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation_id,)).fetchone()[0])
        for number, case in enumerate(payload['cases'], 1):
            scores = {label: score.copy() for label in ('a', 'b')}
            if case['split'] == 'holdout' and retry != 'GateFailure':
                baseline = next(label for label, arm in case['mapping'].items() if arm == 'baseline')
                scores[baseline] |= {'substantive_rework': 1, 'edits': '补写核对结果'}
            client.put(f'/evaluations/{evaluation_id}/cases/{number}', json=scores).raise_for_status()
        assert all(item['type'] != 'skill_approval' for item in client.get('/attention').json())
        client.put('/skills/observation-policy', params=params, json={'publish_enabled': True}).raise_for_status()
        attention = client.get('/attention').json()
        if retry in {'GateFailure', 'IndependentReviewFailure'}:
            blocked, = [item for item in attention if item['type'] == 'skill_evaluation_blocked']
            reason = ('no_holdout_rework_reduction' if retry == 'GateFailure' else 'independent_review_failed')
            assert blocked['reason'] == reason and blocked['evaluation_id'] == evaluation_id
            assert f'export-evaluation-report {evaluation_id}' in blocked['action']
            assert f"--source {blocked['source']} reject-skill-batch {batch['id']}{project_option}" in blocked['action']
            assert all(item['type'] != 'skill_approval' for item in attention)
            assert client.post(approve, params=params, json={'evaluation_id': evaluation_id}).status_code == 409
            return
        approval, = [item for item in attention if item['type'] == 'skill_approval' and item.get('batch_id') == batch['id']]
        assert (f"--source {approval['source']} approve-skill-batch {batch['id']} {evaluation_id}{project_option}"
                in approval['action'])
        if retry == 'Followup':
            runtime.create_submission('新任务', '\r\n留出追问\r\n', system_messages=lambda _: ())
            detail = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
            assert detail['release_blocker'] == 'holdout_material_conflict'
            assert detail['complete'] and len(detail['scored']) == 4
            refused = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert refused.status_code == 409 and '后续输入与历史 Runtime 用户输入重复' in refused.json()['detail']
            attention = client.get('/attention').json()
            assert any(item.get('reason') == 'holdout_material_conflict' for item in attention)
            assert all(item['type'] != 'skill_approval' for item in attention)
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] is None
            return
        if retry == 'HoldoutIngestedBeforeApproval':
            store.ingest(str(inbox / 'late.md'), 'late-holdout', '\r\n独立留出甲\r\n', BASELINE)
            detail = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
            assert detail['release_blocker'] == 'holdout_material_conflict'
            assert detail['complete'] and len(detail['scored']) == 4
            refused = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert refused.status_code == 409 and '评测案例与历史工单材料重复' in refused.json()['detail']
            attention = client.get('/attention').json()
            assert any(item.get('reason') == 'holdout_material_conflict' for item in attention)
            assert all(item['type'] != 'skill_approval' for item in attention)
            assert client.get('/skills').json()['active'] == BASELINE
            return
        if retry == 'ChangedRegressionTicket':
            store.requeue(historical, 'returned')
            refused = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert refused.status_code == 409 and '工单回归材料已变化' in refused.json()['detail']
            assert all(item['type'] != 'skill_approval' for item in client.get('/attention').json())
            assert client.get('/skills').json()['active'] == BASELINE
            return
        if retry == 'ReturnedTicketEvidence':
            # This ticket contributed to extraction but was not used as a regression case.
            client.post('/tickets/3/feedback', json={'decision': 'return', 'reason': '事实需要复核'}).raise_for_status()
            refused = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert refused.status_code == 409 and '工单提炼证据已变化' in refused.json()['detail']
            attention = client.get('/attention').json()
            assert any(item.get('reason') == 'observation_evidence_changed' for item in attention)
            assert all(item['type'] != 'skill_approval' for item in attention)
            assert client.get('/skills').json()['active'] == BASELINE
            return
        if retry == 'ChangedEvidence':
            # The third observation was used for extraction, but not as a regression case.
            assert runtime.append_followup(task, '继续追问后更新产物', max_turns=8) == session
            pending = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert pending.status_code == 409 and '提炼证据已变化' in pending.json()['detail']
            runtime.complete_reply(task, session, '新的历史产物', turn_detail={})
            refused = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert refused.status_code == 409 and '提炼证据已变化' in refused.json()['detail']
            attention = client.get('/attention').json()
            notice, = [item for item in attention if item['type'] == 'skill_evaluation_blocked']
            assert notice['reason'] == 'observation_evidence_changed'
            assert all(item['type'] != 'skill_approval' for item in attention)
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] is None
            with store.session() as db:
                regression_task, = db.execute('SELECT runtime_task_id FROM skill_observations WHERE id=?',
                                              (request['regression_observation_ids'][0],)).fetchone()
            assert runtime.append_followup(regression_task, '补充回归案例的追问', max_turns=8) is not None
            pending = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
            assert pending.status_code == 409 and '回归产物版本已变化' in pending.json()['detail']
            return
        if retry == 'ShellReplay':
            with store.session() as db:
                candidate, = db.execute('SELECT candidate FROM skill_observation_trials WHERE batch_id=?',
                                        (batch['id'],)).fetchone()
            for changed in (candidate + '\n待审批期间变化', '---\nid: changed\n---\n' + candidate):
                with store.session() as db:
                    db.execute('UPDATE skill_observation_trials SET candidate=? WHERE batch_id=?',
                               (changed, batch['id']))
                refused = client.post(approve, params=params, json={'evaluation_id': evaluation_id})
                assert refused.status_code == 409 and '正文一致' in refused.json()['detail']
                notice, = [item for item in client.get('/attention').json() if item['type'] == 'skill_evaluation_blocked']
                assert notice['reason'] == 'evaluated_skill_content_changed'
                assert client.get('/skills/project-binding', params=params).json()['skill_version'] is None
            with store.session() as db:
                db.execute('UPDATE skill_observation_trials SET candidate=? WHERE batch_id=?', (candidate, batch['id']))
        if delete_evidence:
            observation_id = batch['observation_ids'][0]
            client.delete(f'/skills/observations/{observation_id}', params=params).raise_for_status()
            assert all(item['type'] != 'skill_approval' for item in client.get('/attention').json())
            assert client.post(approve, params=params, json={'evaluation_id': evaluation_id}).status_code == 409
            trial, = client.get('/skills/observations', params=params).json()['batches']
            assert trial['trial']['diagnostic'] == 'evidence_deleted'
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] is None
            return
        if revision:
            text = '待审批期间新增的独立材料'
            late_task, late_session = runtime.create_submission(text, text, system_messages=lambda _: (),
                skill_scope='research', project_key=project_key, observation_scope=str(inbox),
                skill_version=revision_baseline)
            late_artifact = runtime.complete_reply(late_task, late_session, '新增材料的报告', turn_detail={})['id']
            runtime.record_observation_review(late_task, late_artifact, inbox, 'pass', model='test')
            before, = client.get('/skills/observations', params=params).json()['batches']
            assert before['trial']['status'] == 'evaluating'

        released = client.post(approve, params=params, json={'evaluation_id': evaluation_id}).raise_for_status().json()
        if revision:
            pending, published = client.get('/skills/observations', params=params).json()['batches']
            assert published['trial']['status'] == 'published'
            assert pending['status'] == 'awaiting_evaluation'
            observations = store.skill_observations(inbox, project_digest=sha256(project_key.encode()).hexdigest())
            late_observation, = [item['id'] for item in observations if item['runtime_task_id'] == late_task]
            assert pending['observation_ids'] == sorted([*batch['observation_ids'], late_observation])
        assert released['published_by_evaluation'] == evaluation_id
        with store.session() as db:
            expected_chain = {released['id'], revision_baseline, BASELINE} if revision else {released['id']}
            assert set(store.observation_skill_chain(db, released['id'])) == expected_chain
        if project_key:
            assert released['parent'] == frozen['plan']['baseline_version'] == (revision_baseline if revision else None)
            assert released['project_digest'] == sha256(project_key.encode()).hexdigest()
            assert client.get('/skills').json()['active'] == (revision_baseline if revision else BASELINE)
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] == released['id']
            assert client.put('/skills/project-binding', json={'project_key': '别的项目',
                                                               'skill_version': released['id']}).status_code == 409
        else:
            assert client.get('/skills').json()['active'] == released['id']
        assert client.post(approve, params=params, json={'evaluation_id': evaluation_id}).status_code == 409

        if retry in {'Transfer', 'TransferSourceHoldoutConflict'}:
            target = '第二项目'
            target_params = {'project_key': target}
            client.put('/skills/observation-policy', params=target_params,
                       json={'extract_enabled': True, 'publish_enabled': True}).raise_for_status()
            for index in range(3):
                text = f'第二项目素材-{index}'
                task, session = runtime.create_submission(text, text, system_messages=lambda _: (),
                    project_key=target, skill_scope='research', observation_scope=str(inbox))
                artifact = runtime.complete_reply(task, session, '第二项目已审查的输出', turn_detail={})['id']
                runtime.accept_artifact(task, artifact)
                runtime.record_observation_review(task, artifact, inbox, 'pass', model='test')
            target_batch, = client.get('/skills/observations', params=target_params).json()['batches']
            target_url = f"/skills/observation-batches/{target_batch['id']}/trial"
            ids = target_batch['observation_ids']
            transfer = request | {'observation_ids': ids, 'regression_observation_ids': ids[:2],
                                  'transfer_from': released['id']}
            reused = client.post(target_url, params=target_params, json=transfer)
            assert reused.status_code == 409 and '既有评测材料' in reused.json()['detail']
            transfer['cases'] = [{'name': '新留出甲', 'packet': '第二项目新留出甲'},
                                 {'name': '新留出乙', 'packet': '第二项目新留出乙'}]
            invalid = client.post(target_url, params=target_params, json=transfer | {'transfer_from': BASELINE})
            assert invalid.status_code == 409
            target_plan = client.post(target_url, params=target_params, json=transfer).raise_for_status().json()['plan']
            assert target_plan['transfer_source']['version'] == released['id']
            target_evaluation = wait_for(client, '/evaluations', after=evaluation_id)
            assert target_evaluation['id'] != evaluation_id and target_evaluation['status'] == 'succeeded'
            assert 'source_skill_reference' in prompts[-1] and '第二项目素材' in prompts[-1]
            assert '历史输入-Runtime-1' not in prompts[-1] and '第二项目新留出甲' not in prompts[-1]
            assert client.get('/skills/project-binding', params=target_params).json()['skill_version'] is None
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] == released['id']
            target_id = target_evaluation['id']
            target_approve = f"/skills/observation-batches/{target_batch['id']}/approve"
            assert client.post(target_approve, params=target_params, json={'evaluation_id': target_id}).status_code == 409
            with store.session() as db:
                target_payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (target_id,)).fetchone()[0])
            for number, case in enumerate(target_payload['cases'], 1):
                scores = {label: score.copy() for label in ('a', 'b')}
                if case['split'] == 'holdout':
                    baseline_label = next(label for label, arm in case['mapping'].items() if arm == 'baseline')
                    scores[baseline_label] |= {'substantive_rework': 1, 'edits': '补写核对结果'}
                client.put(f'/evaluations/{target_id}/cases/{number}', json=scores).raise_for_status()
            if retry == 'TransferSourceHoldoutConflict':
                runtime.create_submission('新任务', '\r\n独立留出甲\r\n', system_messages=lambda _: ())
                refused = client.post(target_approve, params=target_params, json={'evaluation_id': target_id})
                assert refused.status_code == 409 and '历史 Runtime 用户输入重复' in refused.json()['detail']
                notice, = [item for item in client.get('/attention').json()
                           if item.get('evaluation_id') == target_id]
                assert notice['reason'] == 'frozen_skill_context_changed'
                assert client.get('/skills/project-binding', params=target_params).json()['skill_version'] is None
                assert client.get('/skills/project-binding', params=params).json()['skill_version'] == released['id']
                return
            promoted = client.post(target_approve, params=target_params,
                                   json={'evaluation_id': target_id}).raise_for_status().json()
            assert promoted['id'] != released['id'] and promoted['published_by_evaluation'] == target_id
            assert client.get('/skills/project-binding', params=target_params).json()['skill_version'] == promoted['id']
            assert client.get('/skills/project-binding', params=params).json()['skill_version'] == released['id']


def test_skill_revision_can_update_distant_rule_and_example_against_one_baseline():
    from personal_ai.agents.experience import SkillPatchError, apply_skill_patch

    baseline = '# 周报\n\n## 规则\n\n草稿必须附注。\n\n' + '其他工作规则。\n' * 340 + '\n## 示例\n\n草稿末尾写依据。'
    patches = [
        {'original': '草稿末尾写依据。', 'replacement': '草稿可选写依据，正式稿省略。'},
        {'original': '草稿必须附注。', 'replacement': '草稿按需附注，正式稿移除附注。'},
    ]
    revised = apply_skill_patch(baseline, json.dumps({'patches': patches}))
    assert revised == baseline.replace('草稿末尾写依据。', patches[0]['replacement']).replace(
        '草稿必须附注。', patches[1]['replacement'])
    with pytest.raises(SkillPatchError, match='不可重叠'):
        apply_skill_patch(baseline, json.dumps({'patches': [*patches, {
            'original': '必须附注', 'replacement': '不可附注',
        }]}))
    with pytest.raises(SkillPatchError, match='精确匹配'):
        apply_skill_patch(baseline, json.dumps({'patches': [*patches, {
            'original': patches[0]['replacement'], 'replacement': '用新句子覆盖本次补丁。',
        }]}))


@pytest.mark.parametrize('configuration_change', [None, 'roles', 'endpoint', 'native-endpoint', 'preflight_removed', 'preflight_expired',
                                                       'preflight_removed_before_dispatch'])
def test_weekly_observation_freezes_project_role_models(tmp_path, monkeypatch, configuration_change):
    from hashlib import sha256
    from time import monotonic, sleep

    from fastapi.testclient import TestClient

    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    from personal_ai.skills.auto_revision import AutoRevisions
    from personal_ai.skills.registry import WEEKLY

    research = tmp_path / 'research'
    weekly = tmp_path / 'weekly'
    research.mkdir()
    weekly.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    store.configure_inbox(weekly, 'weekly')
    changed_preflight = configuration_change in {'preflight_removed', 'preflight_expired',
                                                'preflight_removed_before_dispatch'}
    for number in range(1, 5 if changed_preflight else 4):
        store.ingest(str(weekly / f'{number}.md'), f'digest-{number}', f'历史原始材料 {number}', WEEKLY)
        store.change(number, 'observed', 'running', draft='周报写作样稿')
        store.change(number, 'running', 'ready', review=json.dumps({'verdict': 'pass', 'findings': []}))
        store.change(number, 'ready', 'accepted', feedback='通过')
    project = '周报项目'
    digest = sha256(project.encode()).hexdigest()
    defaults = {'endpoint': 'fixture', 'base_url': 'http://127.0.0.1:1/v1', 'protocol': 'openai-completions',
                'credential_env': 'OBSERVATION_TEST_KEY', 'context_window': 100_000, 'max_output_tokens': 4096}
    monkeypatch.setenv('OBSERVATION_TEST_KEY', 'fixture')
    catalog = ModelCatalog.model_validate({'default': 'default', 'models': {
        role: defaults | {'model': role} for role in ('default', 'candidate', 'review')
    }})
    frozen_default = catalog.selection(catalog.default)
    runner = catalog.runner(tmp_path, 'default', workspace=None)
    if configuration_change == 'native-endpoint':
        catalog = None
        runner = PiRunner(tmp_path, 'fixture', 'default', None)
        registry = runner.agent_dir / 'models.json'
        registry.parent.mkdir()
        registry.write_text(json.dumps({'providers': {'fixture': {'baseUrl': defaults['base_url']}}}))
    calls = []

    async def budget(self):
        return ContextBudget(100_000, 4096, 'low')

    def remove_preflight():
        observation = next(row for row in store.skill_observations(weekly, project_digest=digest)
                           if row['ticket_id'] == 4)
        store.remove_skill_observation(weekly, digest, observation['id'])

    async def run(self, prompt, on_dispatch=None):
        if configuration_change == 'preflight_removed_before_dispatch' and '本轮用于候选历史案例预检' in prompt:
            remove_preflight()
        if configuration_change == 'roles':
            # Simulate project configuration changing after freeze and before dispatch.
            AutoRevisions(store).configure(str(weekly), project, WEEKLY, None, models={'review': 'review'})
        elif configuration_change == 'endpoint':
            # Keep provider and model IDs the same while changing the endpoint.
            rebound = {alias: profile.model_copy(update={'base_url': 'http://127.0.0.1:2/v1'})
                       for alias, profile in catalog.models.items()}
            catalog.models.update(rebound)
        elif configuration_change == 'native-endpoint':
            registry.write_text(json.dumps({'providers': {'fixture': {'baseUrl': 'http://127.0.0.1:2/v1'}}}))
        on_dispatch()
        calls.append((self.model, self.expected_thinking_level))
        if '你是经验 Agent' in prompt:
            return WorkerResult(text=json.dumps({'markdown': '# 候选周报流程\n\n先核对材料，再写摘要。'}))
        if '你是独立审查 Agent' in prompt:
            return WorkerResult(text=json.dumps({'verdict': 'pass', 'findings': []}))
        return WorkerResult(text='周报已完成')

    if changed_preflight:
        finish_trial = Store.finish_observation_trial
        submit = Evaluations.submit

        def import_after_extraction(self, batch_id, status, **kwargs):
            finish_trial(self, batch_id, status, **kwargs)
            if status == 'candidate_ready':
                self.import_ticket_observations(weekly, 'weekly', [4], project_digest=digest)

        def remove_after_queue(self, request, *args, **kwargs):
            number = submit(self, request, *args, **kwargs)
            assert request['preflight']['ticket_id'] == 4
            if configuration_change == 'preflight_removed':
                remove_preflight()
            elif configuration_change == 'preflight_expired':
                with store.session() as db:
                    db.execute("UPDATE skill_observations SET expires_at='2000-01-01' WHERE scope=? AND project_key=? AND ticket_id=4",
                               (str(weekly), digest))
            return number

        monkeypatch.setattr(Store, 'finish_observation_trial', import_after_extraction)
        monkeypatch.setattr(Evaluations, 'submit', remove_after_queue)
    monkeypatch.setattr(PiRunner, 'budget', budget)
    monkeypatch.setattr(PiRunner, 'run', run)
    identity = f'{runner.provider}/{runner.model}'
    with TestClient(create_app(tmp_path, research, 'test-token', runner, interval=0.02, model_id=identity,
                               weekly_inbox=weekly, model_catalog=catalog),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        params = {'source': 'weekly', 'project_key': project}
        client.put('/inbox/policy', params={'source': 'weekly'}, json={
            'enabled': True, 'reviewed_and_authorized': True, 'daily_model_limit': 40,
        }).raise_for_status()
        client.put('/skills/observation-policy', params=params, json={'extract_enabled': True}).raise_for_status()
        if configuration_change is None:
            client.put('/skills/auto-revision-policy', params=params, json={
                'models': {'candidate': 'candidate', 'review': 'review'},
            }).raise_for_status()
        store.import_ticket_observations(weekly, 'weekly', [1, 2, 3], project_digest=digest)
        batch, = store.skill_observation_batches(weekly, project_digest=digest)
        response = client.post(f"/skills/observation-batches/{batch['id']}/trial", params=params, json={
            'observation_ids': batch['observation_ids'], 'change_kind': 'auto',
            'allow_public_evaluation': True, 'real_holdouts': True,
            'regression_ticket_ids': [4, 2] if changed_preflight else [1, 2],
            'cases': [{'name': '留出甲', 'packet': '独立留出甲'}, {'name': '留出乙', 'packet': '独立留出乙'}],
        }).raise_for_status().json()
        assert response['plan']['role_models']['configured'] == (
            {} if configuration_change else {'candidate': 'candidate', 'review': 'review'})
        assert response['plan']['default_model']['model'] == 'default'
        if catalog is not None:
            assert response['plan']['default_model'] == frozen_default
        number = batch['id']
        deadline = monotonic() + 6
        while monotonic() < deadline:
            current, = client.get('/skills/observations', params=params).raise_for_status().json()['batches']
            observation_trial = current['trial']
            if configuration_change and observation_trial['status'] == 'failed':
                assert observation_trial['diagnostic'] == {
                    'roles': '冻结的项目角色模型已变化', 'endpoint': '冻结的默认模型配置已变化',
                    'native-endpoint': '冻结的默认模型配置已变化',
                }[configuration_change]
                assert calls == []
                return
            if changed_preflight and (evaluation_id := observation_trial['evaluation_id']):
                evaluation = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
                if evaluation['status'] == 'failed':
                    assert evaluation['diagnostic']['reason'] == 'observation_evidence_changed'
                    assert evaluation['usage']['attempted_dispatches'] == 0
                    retry = client.post(f'/evaluations/{evaluation_id}/retry', params={'source': 'weekly'})
                    assert retry.status_code == 409
                    assert retry.json()['detail'] == '候选预检工单已不属于当前项目的有效观察'
                    return
                assert evaluation['status'] != 'succeeded'
            if configuration_change is None and (evaluation_id := observation_trial['evaluation_id']):
                evaluation = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
                assert evaluation['status'] != 'failed', evaluation
                if evaluation['status'] == 'succeeded':
                    assert evaluation['completed_cases'] == 4
                    break
            sleep(0.02)
        else:
            pytest.fail(f"观察批次 {number} 未进入预期状态，最后状态为 {observation_trial}")

        with store.session() as db:
            paired = db.execute('SELECT stage,model,arm FROM model_calls WHERE kind=? ORDER BY id', ('evaluation',)).fetchall()
        assert calls[0] == ('candidate', 'low')
        reviews = [tuple(row) for row in paired if row['stage'] == 'Review']
        assert {arm for _, _, arm in reviews} == {'a', 'b'}
        assert {model for _, model, _ in reviews} == {'personal-fixture/review'}


@pytest.mark.parametrize('tool,status,reason,allowed', [
    ('read', 'failed', 'tool_execution_failed', True),
    ('read', 'failed', None, False),
    ('read', 'failed', 'tool_policy_unavailable', False),
    ('read', 'denied', 'tool_execution_failed', False),
    ('read', 'unknown', 'tool_execution_failed', False),
    ('read', 'cancelled', 'tool_execution_failed', False),
    ('write', 'failed', 'tool_execution_failed', False),
])
def test_read_error_observation_requires_review_acceptance_and_snapshots(tmp_path, tool, status, reason, allowed):
    from personal_ai.domain.calls import ToolCall
    from personal_ai.persistence.database import StateConflict
    from personal_ai.runtime import RuntimeStore
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('导读', '核对材料', system_messages=lambda _: (),
        skill_scope='research', project_key='项目甲', observation_scope=SCOPE)
    runtime.record_tool_call(task, session, ToolCall('first', tool), status=status, reason=reason)
    runtime.record_tool_call(task, session, ToolCall('second', 'read'), status='ok')
    artifact = runtime.complete_reply(task, session, '核对后的回复', turn_detail={})['id']
    runtime.accept_artifact(task, artifact)
    if not allowed:
        with pytest.raises(StateConflict, match='未通过检查的工具'):
            runtime.observation_review_packet(task, artifact, SCOPE)
        return
    packet = runtime.observation_review_packet(task, artifact, SCOPE)
    assert packet['tool_outcomes'] == [
        {'tool': 'read', 'status': 'failed', 'reason': 'tool_execution_failed'}, {'tool': 'read', 'status': 'ok'}]
    with runtime.store.session() as db:
        number, project = db.execute('SELECT id,project_key FROM skill_observations').fetchone()
    with pytest.raises(StateConflict):
        runtime.regression_inputs(SCOPE, project, [number], read_snapshots=[number])
    runtime.record_observation_review(task, artifact, SCOPE, 'pass', model='test')
    with pytest.raises(StateConflict, match='文件快照'):
        runtime.regression_inputs(SCOPE, project, [number])
    assert runtime.regression_inputs(SCOPE, project, [number], read_snapshots=[number]) == [
        (number, ['核对材料'], frozenset({'read'}))]
    assert [record['status'] for record in runtime.tool_calls(task)] == ['failed', 'ok']


def test_confirmed_preference_requires_live_observation(tmp_path):
    from personal_ai.personalization.memory import Memory

    store = Store(tmp_path / 'state.sqlite3')
    memory = Memory(store)
    store.set_auto(SCOPE, True, daily_limit=10)
    store.set_skill_observation_policy(SCOPE, extract_enabled=True)
    plan = {'baseline_version': 'weekly-v1', 'model': 'test'}

    for number in range(1, 4):
        ready(store, number, str(number))
        feedback(store, number)
    first, = store.skill_observation_batches(SCOPE)
    store.freeze_observation_trial(SCOPE, first['id'], '', first['observation_ids'], plan, {})
    assert store.claim_observation_trial('test', [SCOPE])['id'] == first['id']
    memory.propose_observation_preference(first['id'], 'concise', '默认简洁表达')
    row, = memory.list()
    memory.confirm(row['id'])
    assert memory.active_for(row['scope'])
    store.remove_skill_observation(SCOPE, '', first['observation_ids'][0])
    assert memory.list()[0]['status'] == 'disabled'
    with store.session() as db:
        db.execute("UPDATE memories SET status='confirmed' WHERE id=?", (row['id'],))
    assert not memory.active_for(row['scope'])
