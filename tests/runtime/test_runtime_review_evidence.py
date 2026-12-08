import asyncio
import json

import pytest

from personal_ai.application.observation_service import review_runtime_artifact
from personal_ai.domain.calls import ToolCall
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.runtime import RuntimeStore
from personal_ai.runtime.context import ContextBudget, ContextLimit


@pytest.fixture
def evidence_case(tmp_path, request):
    scope = tmp_path / 'inbox'
    scope.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(scope, True, daily_limit=3)
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('摘要', '读取后摘要', skill_scope='research',
        observation_scope=str(scope), project_key='测试项目', system_messages=lambda _: ())
    ids = []
    for name, status, summary in [('bad', 'failed', 'Offset 9999 is beyond end of file (4 lines total)'),
                                  ('good', 'ok', getattr(request, 'param', 'API 联调正在进行。'))]:
        number = runtime.record_tool_call(task, session, ToolCall(name, 'read'), status='dispatched')
        runtime.finish_tool_call(number, status=status, reason='tool_execution_failed' if status == 'failed' else None,
                                 content=json.dumps({'status': status, 'summary': summary}, ensure_ascii=False))
        ids.append(number)
    artifact = runtime.complete_reply(task, session, 'API 联调正在进行。', turn_detail={})['id']
    return store, runtime, task, session, artifact, scope, ids


def test_read_evidence_is_explicit_and_recorded_without_copying_body(evidence_case):
    store, runtime, task, session, artifact, scope, ids = evidence_case
    snapshots = runtime.observation_read_results(task, artifact, scope, ids)
    assert [r['status'] for r in snapshots] == ['failed', 'ok']
    assert snapshots[1]['summary'] == 'API 联调正在进行。'

    async def runner(prompt):
        assert 'recorded_read_results' in prompt
        assert 'Offset 9999 is beyond end of file' in prompt
        assert '不是文件完整性证明' in prompt
        return '{"verdict":"pass","findings":[]}'

    asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope,
        model='test', checks='核对事实', authorization_epoch=store.authorization_epoch(scope, 'test'), read_result_ids=ids))
    with store.session() as db:
        evidence = json.loads(db.execute('SELECT evidence FROM skill_observations WHERE runtime_task_id=?', (task,)).fetchone()[0])
    assert evidence['review']['read_results'] == [{k: v for k, v in r.items() if k != 'summary'} for r in snapshots]
    assert 'API 联调' not in json.dumps(evidence, ensure_ascii=False)


@pytest.mark.parametrize('evidence_case', ['标题\r\n\r\n  核对\u2028段落\r\n'], indirect=True)
@pytest.mark.parametrize('valid_digest', [True, False])
def test_review_numbers_only_digest_verified_full_read(evidence_case, valid_digest):
    from hashlib import sha256

    store, runtime, task, _, artifact, scope, ids = evidence_case
    digest = sha256('标题\r\n\r\n  核对\u2028段落\r\n'.encode()).hexdigest()
    with store.session() as db:
        db.execute('INSERT INTO runtime_read_evidence VALUES (?,?,?)',
                   (ids[1], '/private/record.md', digest if valid_digest else '0' * 64))
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        failed, verified = json.loads(prompt.rsplit('\n', 2)[1])['recorded_read_results']
        assert 'numbered_text' not in failed
        assert verified['numbered_text'] == '1\t标题\n2\t\n3\t  核对\u2028段落'
        assert verified['verified_full_sha256'] == digest
        assert 'summary' not in verified
        assert '/private/record.md' not in prompt
        return '{"verdict":"revise","findings":["核对段落位于第 3 行"]}'

    review = review_runtime_artifact(store, runtime, runner, task, artifact, scope, model='test',
        checks='核对引文', authorization_epoch=store.authorization_epoch(scope, 'test'), read_result_ids=ids)
    if valid_digest:
        assert asyncio.run(review).verdict == 'revise'
        assert len(calls) == 1
    else:
        with pytest.raises(StateConflict, match='摘要不匹配'):
            asyncio.run(review)
        assert calls == []
    with store.session() as db:
        evidence, = db.execute('SELECT evidence FROM skill_observations WHERE runtime_task_id=?', (task,)).fetchone()
    assert 'numbered_text' not in evidence


@pytest.mark.parametrize('invalid_coordinate', [False, True])
def test_full_reply_review_validates_quoted_coordinates(evidence_case, invalid_coordinate):
    from hashlib import sha256
    from pydantic import ValidationError

    from personal_ai.runtime import RuntimeService

    store, runtime, task, _, artifact, scope, ids = evidence_case
    digest = sha256('API 联调正在进行。'.encode()).hexdigest()
    with store.session() as db:
        db.execute('INSERT INTO runtime_read_evidence VALUES (?,?,?)', (ids[1], '/private/record.md', digest))

    async def runner(prompt):
        data = json.loads(prompt.rsplit('\n', 2)[1])
        assert 'recorded_read_results' not in data
        documents = data['evidence_sources']
        assert documents['packet']['lines'] == '1\tAPI 联调正在进行。'
        assert documents['rules']['lines'] == '1\t核对引文'
        assert '只引用适用于本轮交付的条款' in prompt
        assert '根据原材料对齐同一对象的编号、名称和标识' in prompt
        assert '提交意见前逐条确认所引稿件确实存在所述问题' in prompt
        assert '必须满足 evidence_sources.rules 中的全部批准规则' not in prompt
        draft = {'source': 'draft', 'sha256': documents['draft']['sha256'], 'start_line': 1, 'end_line': 1,
                 'quote': 'API 联调正在进行。'}
        basis = draft | {'source': 'packet', 'sha256': digest}
        if invalid_coordinate:
            basis['quote'] = 'API 联调已经完成。'
        return json.dumps({'verdict': 'revise', 'findings': [
            {'finding': '核对联调状态', 'kind': 'statement', 'draft': draft, 'basis': basis},
        ]})

    review = review_runtime_artifact(store, runtime, runner, task, artifact, scope, model='test',
        checks='核对引文', authorization_epoch=store.authorization_epoch(scope, 'test'), read_result_ids=[ids[1]])
    if invalid_coordinate:
        with pytest.raises(ValidationError):
            asyncio.run(review)
        failures = RuntimeService(runtime, lambda: None).diagnose(task)['evidence']['reply_review_validation_failures']
        assert failures[0]['evidence_issues'][0]['quote_status'] == 'not_in_document'
        assert 'API 联调已经完成。' not in json.dumps(failures, ensure_ascii=False)
        with pytest.raises(KeyError):
            runtime.saved_observation_review(task, artifact, scope)
    else:
        result = asyncio.run(review)
        [evidence] = result.evidence
        assert evidence.finding_index == 0
        assert evidence.basis.model_dump() == {'source': 'packet', 'sha256': digest, 'start_line': 1, 'end_line': 1,
                                             'quote': 'API 联调正在进行。'}
        reopened = RuntimeStore(store)
        assert result.model_dump() == reopened.saved_observation_review(task, artifact, scope)
        with pytest.raises(KeyError):
            reopened.saved_observation_review(task, artifact, scope.parent / 'other-inbox')


def test_reply_review_coverage_diagnosis_is_current_only_until_review_is_saved(evidence_case):
    from personal_ai.runtime import RuntimeService

    _, runtime, task, session, artifact, scope, _ = evidence_case
    runtime.event(task, session, 'artifact_reply_review_invalid', {
        'artifact_id': artifact,
        'evidence_issues': [{'type': 'review_evidence_coverage', 'findings_count': 2, 'evidence_count': 1,
                             'missing_indices': [1], 'duplicate_indices': [], 'unexpected_indices': []}],
    })
    service = RuntimeService(runtime, lambda: None)
    diagnosis = service.diagnose(task)
    text = '2 条意见对应 1 条证据，缺少第 2 条意见的证据'
    assert text in diagnosis['next_action']
    history = diagnosis['evidence']['reply_review_validation_failures']
    assert history[0]['coverage_summary'] == text
    runtime.record_observation_review(task, artifact, scope, 'pass', model='test', findings=[])
    recovered = service.diagnose(task)
    assert text not in recovered['next_action']
    assert recovered['evidence']['reply_review_validation_failures'] == history


def test_legacy_reply_review_migrates_without_fabricating_evidence(evidence_case):
    store, _, task, _, artifact, scope, _ = evidence_case
    with store.session() as db:
        db.execute('ALTER TABLE runtime_reply_reviews DROP COLUMN evidence')
        db.execute('INSERT INTO runtime_reply_reviews VALUES (?,?,?)', (artifact, 'revise', '["核对行号"]'))

    reopened = RuntimeStore(store)
    assert reopened.saved_observation_review(task, artifact, scope) == {'verdict': 'revise', 'findings': ['核对行号']}


@pytest.mark.parametrize('change', ['duplicate_id', 'other_task', 'after_artifact', 'shell', 'missing',
                                    'malformed', 'status_mismatch', 'duplicate_message', 'wrong_timestamp'])
def test_review_rejects_unrelated_or_unverifiable_read_evidence(evidence_case, change):
    store, runtime, task, session, artifact, scope, ids = evidence_case
    selected = [ids[1]]
    if change == 'duplicate_id':
        selected *= 2
    elif change in ('other_task', 'after_artifact', 'shell'):
        owner, owner_session = task, session
        if change == 'other_task':
            owner, owner_session = runtime.create_submission('其他', '其他', system_messages=lambda _: ())
        number = runtime.record_tool_call(owner, owner_session,
            ToolCall('extra', 'bash' if change == 'shell' else 'read'), status='dispatched')
        runtime.finish_tool_call(number, status='ok', content='{"status":"ok","summary":"不能发送"}')
        selected = [number]
    elif change == 'missing':
        selected = [99999]
    else:
        with store.session() as db:
            message = db.execute("SELECT * FROM runtime_messages WHERE session_id=? AND tool_call_id='good'", (session,)).fetchone()
            if change == 'duplicate_message':
                db.execute("""INSERT INTO runtime_messages(id,session_id,role,content,name,tool_call_id,created_at)
                    VALUES (-1,?,?,?,?,?,?)""", (session, 'tool', message['content'], 'read', 'good', message['created_at']))
            elif change == 'wrong_timestamp':
                db.execute("UPDATE runtime_messages SET created_at='2000-01-01' WHERE id=?", (message['id'],))
            else:
                text = '{' if change == 'malformed' else '{"status":"failed","summary":"不能发送"}'
                db.execute('UPDATE runtime_messages SET content=? WHERE id=?', (text, message['id']))
    with pytest.raises(StateConflict):
        runtime.observation_read_results(task, artifact, scope, selected)


def test_evidence_change_during_review_cannot_publish_verdict(evidence_case):
    store, runtime, task, session, artifact, scope, ids = evidence_case

    async def runner(prompt):
        with store.session() as db:
            db.execute("UPDATE runtime_messages SET content=? WHERE session_id=? AND tool_call_id='good'",
                       ('{"status":"ok","summary":"被改动"}', session))
        return '{"verdict":"pass","findings":[]}'

    with pytest.raises(StateConflict, match='读取证据已变化'):
        asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope,
            model='test', checks='核对事实', authorization_epoch=store.authorization_epoch(scope, 'test'), read_result_ids=ids))
    with pytest.raises(KeyError):
        runtime.saved_observation_review(task, artifact, scope)
    assert runtime.observation_review_packet(task, artifact, scope)['status'] == 'unreviewed'


def test_read_evidence_over_context_limit_is_not_silently_removed(evidence_case):
    store, runtime, task, session, artifact, scope, ids = evidence_case

    async def runner(prompt):
        pytest.fail('超出窗口不能派发')

    with pytest.raises(ContextLimit):
        asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope,
            model='test', checks='核对事实', authorization_epoch=store.authorization_epoch(scope, 'test'), read_result_ids=ids,
            context_budget=ContextBudget(context_window=100, output_reserve=20)))


def test_atomic_review_record_revalidates_selected_evidence(evidence_case):
    store, runtime, task, session, artifact, scope, ids = evidence_case
    snapshots = runtime.observation_read_results(task, artifact, scope, ids)
    with store.session() as db:
        db.execute("UPDATE runtime_messages SET content=? WHERE session_id=? AND tool_call_id='good'",
                   ('{"status":"ok","summary":"并发变化"}', session))
    with pytest.raises(StateConflict, match='读取证据已变化'):
        runtime.record_observation_review(task, artifact, scope, 'pass', model='test', findings=[], read_results=snapshots)
    assert runtime.observation_review_packet(task, artifact, scope)['status'] == 'unreviewed'


def test_accept_and_archive_preserve_review_evidence_and_read_failure_reason(evidence_case):
    from personal_ai.domain.calls import is_completed_read_error

    store, runtime, task, session, artifact, scope, ids = evidence_case
    snapshots = runtime.observation_read_results(task, artifact, scope, ids)
    runtime.record_observation_review(task, artifact, scope, 'pass', model='test', findings=[], read_results=snapshots)
    runtime.accept_artifact(task, artifact)
    with store.session() as db:
        row = db.execute('SELECT id,project_key,evidence FROM skill_observations WHERE runtime_task_id=?', (task,)).fetchone()
        evidence = json.loads(row['evidence'])
        original_review = evidence['review']
        evidence['model_call_ids'] = list(range(5000))
        db.execute('UPDATE skill_observations SET evidence=? WHERE id=?', (json.dumps(evidence), row['id']))
    store.archive_large_observation()
    with store.session() as db:
        archived = db.execute('SELECT evidence,accepted,status FROM skill_observations WHERE id=?', (row['id'],)).fetchone()
    summary = json.loads(archived['evidence'])
    assert 'archive_digest' in summary
    assert summary['review'] == original_review
    assert archived['accepted'] == 1 and archived['status'] == 'completed'
    assert all(item['status'] == 'ok' or is_completed_read_error(item['tool'], item['status'], item.get('reason'))
               for item in summary['tools'])
    assert summary['tools'] == evidence['tools']
    assert runtime.regression_inputs(scope, row['project_key'], [row['id']], read_snapshots=[row['id']])


def test_archive_does_not_merge_different_failure_reasons_or_invent_missing_reason(evidence_case):
    store, runtime, task, session, artifact, scope, ids = evidence_case
    tools = [
        {'tool': 'read', 'status': 'failed', 'reason': 'tool_execution_failed'},
        {'tool': 'read', 'status': 'failed', 'reason': 'tool_budget_exhausted'},
        {'tool': 'read', 'status': 'failed'},
        {'tool': 'read', 'status': 'failed', 'reason': 'tool_execution_failed'},
    ]
    with store.session() as db:
        row = db.execute('SELECT id,evidence FROM skill_observations WHERE runtime_task_id=?', (task,)).fetchone()
        evidence = json.loads(row['evidence'])
        evidence.update(tools=tools, model_call_ids=list(range(5000)))
        db.execute('UPDATE skill_observations SET evidence=? WHERE id=?', (json.dumps(evidence), row['id']))
    store.archive_large_observation()
    with store.session() as db:
        summary = json.loads(db.execute('SELECT evidence FROM skill_observations WHERE id=?', (row['id'],)).fetchone()[0])
    assert summary['tool_call_count'] == 4
    assert summary['tools'] == tools[:3]


@pytest.mark.parametrize('evidence_case', ['', '\n'], indirect=True)
def test_successful_empty_read_is_preserved_as_evidence_without_claiming_file_completeness(evidence_case):
    store, runtime, task, _, artifact, scope, ids = evidence_case
    snapshots = runtime.observation_read_results(task, artifact, scope, [ids[1]])
    assert snapshots[0]['summary'] in {'', '\n'}
    assert snapshots[0]['status'] == 'ok'

    async def runner(prompt):
        assert json.loads(prompt.rsplit('\n', 2)[1])['recorded_read_results'] == snapshots
        assert '空文本不证明整个文件为空' in prompt
        assert '不证明图像内容已审阅' in prompt
        return '{"verdict":"missing_evidence","findings":["读取结果不能支持回复中的业务事实"]}'

    result = asyncio.run(review_runtime_artifact(store, runtime, runner, task, artifact, scope,
        model='test', checks='核对事实', authorization_epoch=store.authorization_epoch(scope, 'test'),
        read_result_ids=[ids[1]]))
    assert result.verdict == 'missing_evidence'
    assert runtime.saved_observation_review(task, artifact, scope)['verdict'] == 'missing_evidence'


@pytest.mark.parametrize('summary', [None, 0, {}, []])
def test_nontext_read_summary_is_not_treated_as_empty_text(evidence_case, summary):
    store, runtime, task, session, artifact, scope, ids = evidence_case
    with store.session() as db:
        db.execute("UPDATE runtime_messages SET content=? WHERE session_id=? AND tool_call_id='good'",
                   (json.dumps({'status': 'ok', 'summary': summary}), session))
    with pytest.raises(StateConflict, match='缺少匹配状态的文本'):
        runtime.observation_read_results(task, artifact, scope, [ids[1]])


def test_failed_read_without_diagnostic_remains_unverifiable(evidence_case):
    store, runtime, task, session, artifact, scope, ids = evidence_case
    with store.session() as db:
        db.execute("UPDATE runtime_messages SET content=? WHERE session_id=? AND tool_call_id='bad'",
                   (json.dumps({'status': 'failed', 'summary': ''}), session))
    with pytest.raises(StateConflict, match='缺少匹配状态的文本'):
        runtime.observation_read_results(task, artifact, scope, [ids[0]])


def test_continued_reply_review_and_regression_use_original_user_request(tmp_path):
    scope = tmp_path / 'inbox'
    scope.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(scope, True, daily_limit=3)
    runtime = RuntimeStore(store)
    request = '请说明原项目的交付状态'
    task, session = runtime.create_submission(request, request, skill_scope='research',
        observation_scope=str(scope), project_key='测试项目', system_messages=lambda _: (), model_call_limit=2)
    source = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(source, status='completed', stop_reason='length', partial_text='目前')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    runtime.continue_output(task, source, max_turns=2, require_authorized=False, tool_budget_caps=(None, None))
    target = runtime.start_model_call(task, session, 2)
    artifact = runtime.finish_model_call(target, status='completed', stop_reason='stop', final_text='尚未交付。')['id']

    async def reviewer(prompt):
        assert request in prompt and '目前尚未交付。' in prompt
        assert '已保存正文的末尾字符' not in prompt
        return '{"verdict":"pass","findings":[]}'

    asyncio.run(review_runtime_artifact(store, runtime, reviewer, task, artifact, scope,
        model='test', checks='核对事实', authorization_epoch=store.authorization_epoch(scope, 'test')))
    runtime.accept_artifact(task, artifact)
    with store.session() as db:
        observation = db.execute('SELECT id,project_key FROM skill_observations WHERE runtime_task_id=?', (task,)).fetchone()
    assert runtime.regression_inputs(scope, observation['project_key'], [observation['id']]) == [
        (observation['id'], [request], frozenset()),
    ]
