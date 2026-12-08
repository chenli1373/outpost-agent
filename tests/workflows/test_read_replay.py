import asyncio
import json
import os
from pathlib import Path

import pytest

from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult
from personal_ai.domain.session import Message
from personal_ai.evaluation.read_replay import ReadReplay, read_replay_manifest


@pytest.mark.parametrize('name', ('/absolute', '..', 'nested/../file', './file', 'dir\\file'))
def test_replay_snapshot_rejects_noncanonical_paths(name):
    with pytest.raises(ValueError, match='规范相对路径'):
        read_replay_manifest({name: '内容'})


@pytest.mark.parametrize('historical_content', ['第一行\n第二行', '第一行\r\n第二行'])
@pytest.mark.parametrize('extra_files', [{}, {'new.md': '独立的新材料'}])
def test_renamed_snapshot_cannot_be_used_as_both_regression_and_holdout(historical_content, extra_files):
    from personal_ai.evaluation.runner import RuntimeCase, replay_tools
    from personal_ai.persistence.database import StateConflict

    holdout = RuntimeCase(name='留出', packet='核对留出材料', read_files={'holdout.md': '第一行\n第二行'} | extra_files)
    seen = RuntimeCase(name='历史', packet='核对原材料', read_files={'old.md': historical_content})
    with pytest.raises(StateConflict, match='与历史回归材料重复'):
        replay_tools([(holdout, 'holdout'), (seen, 'regression')])


@pytest.mark.parametrize('turn', ['packet', 'followups'])
def test_holdout_input_cannot_reuse_a_regression_file(turn):
    from personal_ai.evaluation.runner import RuntimeCase, replay_tools
    from personal_ai.persistence.database import StateConflict

    original = '历史文档\n第二行'
    request = {'packet': '整理留出材料'}
    request[turn] = '\r\n历史文档\r\n第二行\r\n' if turn == 'packet' else ['历史文档\r\n第二行']
    holdout = RuntimeCase(name='留出', **request)
    regression = RuntimeCase(name='历史', packet='读取历史材料', read_files={'original.md': original})
    with pytest.raises(StateConflict, match='留出输入与历史回归文件快照重复'):
        replay_tools([(holdout, 'holdout'), (regression, 'regression')])


def test_historical_packet_cannot_be_repackaged_as_holdout_file(tmp_path):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase
    from personal_ai.persistence.database import StateConflict, Store

    store = Store(tmp_path / 'state.sqlite3')
    store.ingest(str(tmp_path / 'report.md'), 'historical', '第一行\n第二行', 'weekly-v1')
    evaluations = Evaluations(store)
    cases = [
        RuntimeCase(name='重用旧原文', packet='读取文件整理周报', read_files={'renamed.md': '\r\n第一行\r\n第二行\r\n'}),
        RuntimeCase(name='独立新原文', packet='汇总项目风险', read_files={'report.md': '新的原始材料'}),
    ]
    assert evaluations.holdout_conflicts(cases, include_prior_evaluations=True) == [
        '留出案例的文件快照与历史工单材料重复', None,
    ]
    with pytest.raises(StateConflict, match='文件快照与历史工单材料重复'):
        evaluations.check_holdout(cases)


def test_holdout_followups_are_checked_against_historical_and_previous_evaluation_inputs(tmp_path):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase
    from personal_ai.persistence.database import StateConflict, Store
    from personal_ai.runtime import RuntimeStore

    store = Store(tmp_path / 'state.sqlite3')
    store.ingest(str(tmp_path / 'old.md'), 'historical', '历史原文甲\n第二行', 'weekly-v1')
    evaluations = Evaluations(store)
    runtime = RuntimeStore(store)
    runtime.create_submission('历史任务', '历史原文乙', system_messages=lambda _: ())
    previous = RuntimeCase(name='旧留出', packet='旧评测首轮', followups=['旧评测追问'])
    with store.session() as db:
        db.execute('INSERT INTO evaluations(payload) VALUES (?)', (json.dumps({'cases': [previous.model_dump()]}),))
    cases = [
        RuntimeCase(name='复用工单', packet='首轮甲', followups=['\r\n历史原文甲\r\n第二行\r\n']),
        RuntimeCase(name='复用对话', packet='首轮乙', followups=['历史原文乙']),
        RuntimeCase(name='复用评测追问', packet='首轮丙', followups=['旧评测追问']),
        RuntimeCase(name='换位置复用评测追问', packet='旧评测追问'),
        RuntimeCase(name='独立材料', packet='首轮丁', followups=['新的原始材料']),
    ]
    assert evaluations.holdout_conflicts(cases, include_prior_evaluations=True) == [
        '留出案例的后续输入与历史工单材料重复',
        '留出案例的后续输入与历史 Runtime 用户输入重复',
        '留出案例的后续输入与既有评测材料重复',
        '评测案例与既有评测材料重复',
        None,
    ]
    with pytest.raises(StateConflict, match='后续输入与历史工单材料重复'):
        evaluations.check_holdout(cases)
    for case in cases[2:]:
        evaluations.check_holdout([case])


def test_holdout_checks_both_original_and_rendered_runtime_inputs(tmp_path):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase
    from personal_ai.persistence.database import StateConflict, Store
    from personal_ai.runtime import RuntimeStore

    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    original = '历史原文\n第二行'
    rendered = original + '\n\n获准引用：/workspace/input.md'
    runtime.create_submission('带引用的历史任务', rendered, input_text=original, system_messages=lambda _: ())
    evaluations = Evaluations(store)
    for case in (
        RuntimeCase(name='首轮', packet=original),
        RuntimeCase(name='追问', packet='新任务', followups=[original]),
        RuntimeCase(name='文件', packet='新任务', read_files={'renamed.md': original.replace('\n', '\r\n')}),
        RuntimeCase(name='完整提示词', packet=rendered),
    ):
        assert '历史 Runtime 用户输入' in evaluations.holdout_conflicts([case], include_prior_evaluations=True)[0]
        with pytest.raises(StateConflict, match='历史 Runtime 用户输入'):
            evaluations.check_holdout([case])


@pytest.mark.parametrize('reverse', [False, True])
def test_holdout_material_repeated_as_another_cases_followup_is_rejected(tmp_path, reverse):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase
    from personal_ai.persistence.database import StateConflict, Store

    evaluations = Evaluations(Store(tmp_path / 'state.sqlite3'))
    first = RuntimeCase(name='以原文开始', packet='项目材料\n第二行', followups=['用中文总结'])
    second = RuntimeCase(name='追问补充原文', packet='整理另一份报告',
                         followups=['用中文总结', '项目材料\r\n第二行'])
    cases = [second, first] if reverse else [first, second]
    assert evaluations.holdout_conflicts(cases, include_prior_evaluations=True) == [
        None, '评测案例包含重复材料',
    ]
    with pytest.raises(StateConflict, match='评测案例包含重复材料'):
        evaluations.check_holdout(cases)
    independent = second.model_copy(update={'followups': ['用中文总结']})
    evaluations.check_holdout([first, independent])


@pytest.mark.parametrize('repeated_in', ['packet', 'followups', 'read_files'])
@pytest.mark.parametrize('reverse', [False, True])
def test_holdout_suggestions_detect_reused_file_material_within_batch(tmp_path, repeated_in, reverse):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase
    from personal_ai.persistence.database import StateConflict, Store

    evaluations = Evaluations(Store(tmp_path / 'state.sqlite3'))
    original = RuntimeCase(name='原文', packet='首轮甲', read_files={'source.md': '材料\n正文', 'empty.md': ''})
    duplicate_text = '\r\n材料\r\n正文\r\n'
    fields = {'packet': '首轮乙', 'read_files': {'empty.md': ''}}
    if repeated_in == 'packet':
        fields['packet'] = duplicate_text
    elif repeated_in == 'followups':
        fields['followups'] = [duplicate_text]
    else:
        fields['read_files']['renamed.md'] = duplicate_text
    duplicate = RuntimeCase(name='重复原文', **fields)
    independent = RuntimeCase(name='独立原文', packet='首轮丙', read_files={'empty.md': ''})
    cases = [duplicate, original, independent] if reverse else [original, duplicate, independent]

    assert evaluations.holdout_conflicts(cases, include_prior_evaluations=True) == [
        None, '留出案例与本批其他案例使用了相同的文件材料', None,
    ]
    with pytest.raises(StateConflict, match='本批其他案例'):
        evaluations.check_holdout(cases)


def test_independent_replay_cases_can_share_an_empty_file():
    from personal_ai.evaluation.runner import RuntimeCase, replay_tools

    holdout = RuntimeCase(name='独立留出', packet='核对留出材料',
                          read_files={'holdout.md': '独立内容', 'empty.md': ''})
    seen = RuntimeCase(name='历史案例', packet='核对原材料',
                       read_files={'historical.md': '历史内容', 'placeholder.md': '\n'})
    manifest, = replay_tools([(holdout, 'holdout'), (seen, 'regression')])
    assert 'empty.md' in manifest['snapshots']['1']
    assert 'placeholder.md' in manifest['snapshots']['2']


def test_read_replay_manifest_preserves_original_line_endings():
    from hashlib import sha256

    from personal_ai.evaluation.runner import RuntimeCase, replay_tools

    content = '第一行\r\n第二行'
    case = RuntimeCase(name='留出', packet='读取材料', read_files={'notes.md': content})
    manifest, = replay_tools([(case, 'holdout')])
    assert manifest['snapshots']['1']['notes.md'] == sha256(content.encode()).hexdigest()


@pytest.mark.parametrize(('previous', 'proposed', 'was_regression'), [
    ('第一行\n第二行', '第一行\n第二行', False),
    ('第一行\r\n第二行', '第一行\n第二行', False),
    ('第一行\n第二行', '第一行\r\n第二行', True),
])
@pytest.mark.parametrize('extra_files', [{}, {'new.md': '独立的新材料'}])
def test_renamed_snapshot_from_prior_trial_is_not_an_independent_holdout(tmp_path, previous, proposed, was_regression, extra_files):
    from fastapi.testclient import TestClient

    from personal_ai.interfaces.http.api import create_app
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase, replay_tools
    from personal_ai.persistence.database import Store

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    Evaluations(store)
    historical = RuntimeCase(name='历史', packet='核对历史材料', read_files={'old.md': previous})
    plan = {'tools': replay_tools([(historical, 'regression' if was_regression else 'holdout')])}
    trial = ({'regression_read_files': {'1': historical.read_files}} if was_regression
             else {'cases': [historical.model_dump()]})
    with store.session() as db:
        batch = db.execute("""INSERT INTO skill_observation_batches
            (scope, task_type, project_key, status, observation_ids, reason)
            VALUES ('test', 'weekly', 'source', 'awaiting_evaluation', '[]', 'test')""").lastrowid
        db.execute("""INSERT INTO skill_observation_trials (batch_id, evaluation_plan, trial, observation_snapshot)
            VALUES (?, ?, ?, '[]')""", (batch, json.dumps(plan), json.dumps(trial)))

    renamed = RuntimeCase(name='留出', packet='整理新的周报', read_files={'renamed.md': proposed} | extra_files)
    independent = RuntimeCase(name='留出', packet='汇总本周风险', read_files={'old.md': '不同内容'})
    pasted = RuntimeCase(name='粘贴旧文件', packet='看这份材料', followups=[proposed])
    with TestClient(create_app(tmp_path, inbox, 'test-token'),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        response = client.post('/skills/holdout-suggestions', json=[renamed.model_dump(), independent.model_dump(), pasted.model_dump()])
    assert response.raise_for_status().json() == [
        {'index': 1, 'name': '留出', 'reason': '留出案例的文件快照与既有评测材料重复'},
        {'index': 2, 'name': '留出', 'reason': None},
        {'index': 3, 'name': '粘贴旧文件', 'reason': '留出案例的后续输入与既有评测材料重复'},
    ]


@pytest.mark.parametrize('placement', ['packet', 'followups', 'read_files'])
@pytest.mark.parametrize('history', ['trial', 'evaluation', 'evaluation_manifest'])
def test_holdout_suggestions_detect_legacy_snapshot_digest_across_input_forms(tmp_path, placement, history):
    from fastapi.testclient import TestClient

    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.persistence.database import Store

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    Evaluations(store)
    original = '既有评测快照的第一行\r\n第二行'
    plan = {'tools': [{'snapshots': {'1': read_replay_manifest({'old.md': original})}}]}
    with store.session() as db:
        if history in {'evaluation', 'evaluation_manifest'}:
            payload = {'manifest': plan} if history == 'evaluation_manifest' else plan
            db.execute('INSERT INTO evaluations(payload) VALUES (?)', (json.dumps(payload),))
        else:
            batch = db.execute("""INSERT INTO skill_observation_batches
                (scope, task_type, project_key, status, observation_ids, reason)
                VALUES ('test', 'weekly', 'source', 'awaiting_evaluation', '[]', 'test')""").lastrowid
            db.execute("""INSERT INTO skill_observation_trials (batch_id, evaluation_plan, trial, observation_snapshot)
                VALUES (?, ?, '{}', '[]')""", (batch, json.dumps(plan)))

    proposed = {'name': '备选留出', 'packet': '核对本周进展'}
    proposed[placement] = {'packet': original, 'followups': [original], 'read_files': {'renamed.md': original}}[placement]
    with TestClient(create_app(tmp_path, inbox, 'test-token'),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        result = client.post('/skills/holdout-suggestions', json=[proposed]).raise_for_status().json()
    assert '与既有评测材料重复' in result[0]['reason']


def test_file_replay_manifest_limits_each_case_to_historical_tools():
    from personal_ai.evaluation.runner import RuntimeCase, replay_tools
    from personal_ai.persistence.database import StateConflict

    write = RuntimeCase(name='历史新建', packet='新建 report.md', output_files=['report.md'])
    write._historical_tools = frozenset({'write'})
    read = RuntimeCase(name='历史读取', packet='读取旧资料', read_files={'notes.md': '旧资料'})
    read._historical_tools = frozenset({'read'})
    holdout = RuntimeCase(name='留出', packet='读取新资料并交付', read_files={'notes.md': '新资料'},
                          output_files=['report.md'])
    manifest, = replay_tools([(holdout, 'holdout'), (write, 'regression'), (read, 'regression')])
    assert manifest['case_tools'] == {'1': ['read', 'write'], '2': ['write'], '3': ['read']}
    assert replay_tools([(write, 'regression')], legacy=True)[0]['case_tools'] == {'1': ['write']}
    assert replay_tools([(read, 'regression')], legacy=True)[0]['name'] == 'read'
    with pytest.raises(StateConflict, match='对应工具的历史回归案例'):
        replay_tools([(holdout, 'holdout'), (read, 'regression')])

def test_file_replay_limits_reads_and_writes_to_declared_paths(tmp_path):
    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.domain.calls import ToolCall
    from personal_ai.evaluation.read_replay import ReplayFilePolicy

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    source = workspace / 'notes.md'
    source.write_text('原材料')
    policy = ReplayFilePolicy(workspace, ['report.md'], ['notes.md'])
    unexpected = workspace / 'unexpected.md'
    unexpected.write_text('未列入清单的材料')
    for target, allowed in ((source, True), (unexpected, False), (workspace, False)):
        read = ToolCall('read-1', 'read', {'path': str(target)})
        assert policy.review(read, ToolRegistry().get('read')).allowed is allowed
    binding = ToolRegistry().get('write')
    for path in (source, workspace / 'other.md', tmp_path / 'outside.md'):
        decision = policy.review(ToolCall('write-1', 'write', {'path': str(path), 'content': '新内容'}), binding)
        assert decision.reason == 'write_path_outside_replay_files'
    output = workspace / 'report.md'
    request = ToolCall('write-2', 'write', {'path': str(output), 'content': '新内容'})
    assert policy.review(request, binding).allowed
    output.write_text('初稿')
    assert policy.review(request, binding).reason == 'overwrite_requires_explicit_authorization'


def test_file_replay_checks_rendered_isolation_paths_before_dispatch(tmp_path, monkeypatch):
    from personal_ai.adapters.pi.model import runtime_prompt
    from personal_ai.runtime.context import ContextBudget, ContextLimit, REQUEST_OVERHEAD
    from personal_ai.skills.package import PackageFile, SkillPackage

    messages = [Message('user', '读取 source.md，交付 report.md。')]
    prompt = runtime_prompt(messages)
    length = len(prompt.encode('utf-8'))
    budget = ContextBudget(REQUEST_OVERHEAD + 12 + (length + 2) // 3, 12)
    assert budget.fits(prompt)

    async def unexpected_session(*args, **kwargs):
        pytest.fail('超限回放不能启动 Pi 会话')

    monkeypatch.setattr(PiRunner, 'open_session', unexpected_session)
    package = SkillPackage((PackageFile('SKILL.md', b'# Guide'),))
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {'source.md': '原文'}, messages,
                        output_files=('report.md',), skill_package=package, context_budget=budget)
    with pytest.raises(ContextLimit, match='Execution'):
        asyncio.run(replay.run(prompt, on_dispatch=lambda: pytest.fail('超限回放不能领取派发额度')))
    assert list(tmp_path.glob('skill-read-*')) == []


@pytest.mark.parametrize('size', [1000, 1001])
def test_installed_package_replay_enforces_character_limit_at_pi_request(tmp_path, monkeypatch, size):
    from personal_ai.runtime.context import ContextLimit
    from personal_ai.skills.package import PackageFile, SkillPackage

    class Session:
        def __init__(self, env):
            self.env = env

        async def run(self, prompt, on_dispatch, *, on_event):
            reader, writer = await asyncio.open_connection('127.0.0.1', int(self.env['PERSONAL_AI_TOOL_PORT']))
            try:
                request = {'id': '1', 'kind': 'pi_context_view', 'token': self.env['PERSONAL_AI_CONTEXT_TOKEN'],
                           'json_chars': size, 'utf8_bytes': 1200}
                writer.write((json.dumps(request) + '\n').encode())
                await writer.drain()
                result = json.loads(await reader.readline())['result']
            finally:
                writer.close()
                await writer.wait_closed()
            if size > 1000:
                assert result == {'allowed': False, 'reason': 'context_limit'}
                raise WorkerError('模型请求超出上下文预算', reason='context_limit')
            assert result == {'allowed': True}
            on_dispatch()
            return WorkerResult(text='完成。')

        async def close(self):
            pass

    async def open_session(self, *, extra_env=None):
        return Session(extra_env)

    monkeypatch.setattr(PiRunner, 'open_session', open_session)
    package = SkillPackage((PackageFile('SKILL.md', b'# Guide'),))
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {}, [Message('user', '写一行。')],
                        skill_package=package, context_chars_limit=1000)
    if size > 1000:
        with pytest.raises(ContextLimit):
            asyncio.run(replay.run('写一行。', on_dispatch=lambda: pytest.fail('超限请求不能派发')))
    else:
        assert asyncio.run(replay.run('写一行。')).text == '完成。'


def test_pi_read_replay_uses_exact_snapshot_and_separate_workspaces(tmp_path, monkeypatch):
    original = tmp_path / 'source.md'
    original.write_text('正式目录原稿', encoding='utf-8')
    runner = PiRunner(tmp_path, 'test', 'test', None)
    roots = []

    class Session:
        def __init__(self, root, env):
            self.root = root
            self.env = env

        async def run(self, prompt, on_dispatch, *, on_event):
            on_dispatch()
            assert self.env['PERSONAL_AI_TOOL_NAMES'] == 'read'
            path = self.root / 'notes' / 'source.md'
            target = original if '读取正式目录' in prompt else path
            request = {'id': '1', 'tool_call_id': 'tool-1', 'tool': 'read', 'arguments': {'path': str(target)}}
            reader, writer = await asyncio.open_connection('127.0.0.1', int(self.env['PERSONAL_AI_TOOL_PORT']))
            try:
                writer.write((json.dumps(request) + '\n').encode())
                await writer.drain()
                decision = json.loads(await reader.readline())['result']
                assert decision['allowed'] == (target == path)
            finally:
                writer.close()
                await writer.wait_closed()
            if decision['allowed']:
                on_event({'type': 'tool_execution_end', 'toolCallId': 'tool-1', 'toolName': 'read',
                          'result': {'content': [{'text': path.read_text()}]}, 'isError': False})
            return WorkerResult(text=path.read_text())

        async def close(self):
            pass

    async def open_session(self, *, extra_env=None):
        roots.append(self.session_cwd)
        return Session(self.session_cwd, extra_env)

    monkeypatch.setattr(PiRunner, 'open_session', open_session)

    async def run():
        files = {'notes/source.md': '冻结的周报材料'}
        reviews = []
        for _ in range(2):
            replay = ReadReplay(runner, files, [Message('user', '读取 notes/source.md')], on_tool_review=reviews.append)
            assert (await replay.run('读取快照')).text == files['notes/source.md']
        replay = ReadReplay(runner, files, [Message('user', '读取正式目录')], on_tool_review=reviews.append)
        with pytest.raises(WorkerError, match='path_outside_authorized_files') as blocked:
            await replay.run('读取正式目录')
        assert blocked.value.reason == 'replay_tool_failed'
        assert reviews == [True, True, False]

    asyncio.run(run())
    assert all(isinstance(root, Path) and not root.exists() for root in roots)
    assert len(set(roots)) == 3
    assert original.read_text() == '正式目录原稿'


def test_deferred_skill_replay_exposes_read_only_invocation_through_pi(tmp_path, monkeypatch):
    from personal_ai.runtime.skill_invocation import REPLAY_INVOCATION_FILE
    from personal_ai.skills.package import PackageFile, SkillPackage

    package = SkillPackage((PackageFile('SKILL.md', b'# template'),))
    invocation = '# 已渲染正文\n固定参数\n'

    class Session:
        async def run(self, prompt, on_dispatch, *, on_event):
            on_dispatch()
            assert str(self.path) in prompt
            assert invocation not in prompt
            assert self.path.stat().st_mode & 0o777 == 0o400
            reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
            try:
                request = {'id': '1', 'tool_call_id': 'call-1', 'tool': 'read', 'arguments': {'path': str(self.path)}}
                writer.write((json.dumps(request) + '\n').encode())
                await writer.drain()
                assert json.loads(await reader.readline())['result']['allowed']
                body = self.path.read_text()
                on_event({'type': 'tool_execution_end', 'toolCallId': 'call-1', 'toolName': 'read',
                          'result': {'content': [{'text': body}]}, 'isError': False})
            finally:
                writer.close()
                await writer.wait_closed()
            return WorkerResult(text=body)

        async def close(self):
            pass

    session = Session()

    async def open_session(self, *, extra_env=None):
        session.path = self.session_cwd / REPLAY_INVOCATION_FILE
        session.port = int(extra_env['PERSONAL_AI_TOOL_PORT'])
        return session

    monkeypatch.setattr(PiRunner, 'open_session', open_session)
    replay = ReadReplay(PiRunner(tmp_path, 'test', 'test', None), {}, [Message('user', '核对正文')],
                        skill_package=package, skill_invocation=invocation, tool_calls=1)
    assert asyncio.run(replay.run('核对正文')).text == invocation
    assert not session.path.exists()


@pytest.mark.parametrize('which', ['target', 'decoy', None, 'path-triggered'])
def test_model_skill_replay_requires_actual_target_load(tmp_path, monkeypatch, which):
    from personal_ai.skills.package import PackageFile, SkillPackage

    def package(text):
        return SkillPackage((PackageFile('SKILL.md', (text + '\n').encode()),))

    baseline = package('# 原规则 ${CLAUDE_PROJECT_DIR}')
    candidate = package('# 候选规则 ${CLAUDE_PROJECT_DIR} 会话 ${CLAUDE_SESSION_ID}')
    decoy = package('# 其他规则 ${CLAUDE_PROJECT_DIR}')
    model_skills = {'target_version': 'target-v1', 'model_selection': None,
        'project_root': '/frozen/project',
        'catalog': {
            'target': {'version': 'target-v1', 'description': '目标用途', 'digest': baseline.digest, 'rules_digest': None},
            'decoy': {'version': 'decoy-v1', 'description': '其他用途', 'digest': decoy.digest, 'rules_digest': None}},
        'entries': {'target': {'package': baseline, 'rules': None}, 'decoy': {'package': decoy, 'rules': None}}}
    files = {}
    if which == 'path-triggered':
        files['frozen.txt'] = '冻结报告'
        model_skills['catalog']['target']['paths'] = ['reports/**/*.md']
        model_skills['material_paths'] = {'frozen.txt': '/frozen/project/reports/status.md'}
        model_skills['read_scope'] = {'read_files': [], 'read_roots': []}
        model_skills['source_resources'] = tmp_path / 'unused-resources'

    class Session:
        async def run(self, prompt, on_dispatch, *, on_event):
            on_dispatch()
            tools = json.loads(self.env['PERSONAL_AI_MCP_TOOLS'])
            assert [item['name'] for item in tools] == ['skill']
            assert ('目标用途' in tools[0]['description']) == (which != 'path-triggered')
            assert '其他用途' in tools[0]['description']
            assert '候选规则' not in prompt
            if which is not None:
                reader, writer = await asyncio.open_connection('127.0.0.1', int(self.env['PERSONAL_AI_TOOL_PORT']))
                try:
                    async def call(request):
                        writer.write((json.dumps(request) + '\n').encode())
                        await writer.drain()
                        return json.loads(await reader.readline())['result']

                    name = 'target' if which == 'path-triggered' else which
                    if which == 'path-triggered':
                        token = self.env['PERSONAL_AI_CONTEXT_TOKEN']
                        path = self.workspace / 'frozen.txt'
                        decision = await call({'id': 'read', 'tool_call_id': 'read-1', 'tool': 'read',
                                               'arguments': {'path': str(path)}})
                        assert decision['allowed']
                        on_event({'type': 'tool_execution_end', 'toolCallId': 'read-1', 'toolName': 'read',
                                  'result': {'content': [{'text': path.read_text()}]}, 'isError': False})
                        result = await call({'id': 'catalog', 'kind': 'pi_skill_catalog', 'token': token})
                        assert '目标用途' in result['skill_description']
                    request = {'id': '1', 'tool_call_id': 'skill-1', 'tool': 'skill', 'arguments': {'name': name},
                               'token': self.env['PERSONAL_AI_MCP_TOKEN']}
                    result = await call(request)
                    assert result['status'] == 'ok'
                    assert ('候选规则' if name == 'target' else '其他规则') in result['text']
                    assert '原规则' not in result['text']
                    assert '/frozen/project' in result['text'] and '${CLAUDE_PROJECT_DIR}' not in result['text']
                    if name == 'target':
                        assert '会话 782' in result['text']
                finally:
                    writer.close()
                    await writer.wait_closed()
            return WorkerResult(text='完成回放')

        async def close(self):
            pass

    async def open_session(self, *, extra_env=None):
        session = Session()
        session.env = extra_env
        session.workspace = self.session_cwd
        return session

    monkeypatch.setattr(PiRunner, 'open_session', open_session)
    replay = ReadReplay(PiRunner(tmp_path, 'test', 'test', None), files, [Message('user', '回放任务')],
                        skill_package=candidate, model_skills=model_skills, skill_session_id=782,
                        tool_calls=2 if which == 'path-triggered' else 1)
    if which in ('target', 'path-triggered'):
        assert asyncio.run(replay.run('回放任务')).text == '完成回放'
        assert replay.loaded_skills == [{'version': 'target-v1', 'digest': candidate.digest}]
    else:
        with pytest.raises(WorkerError, match='没有实际加载修订目标'):
            asyncio.run(replay.run('回放任务'))


@pytest.mark.parametrize('mode', ['baseline', 'candidate', 'before_load', 'other_package', 'ungranted', 'host', 'followup'])
def test_model_skill_replay_gates_branch_resource_reads(tmp_path, monkeypatch, mode):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.skills.package import PackageFile, SkillPackage

    name = 'references/check.md'

    def package(body):
        return SkillPackage((PackageFile('SKILL.md', b'# Inspect\n${CLAUDE_SKILL_DIR}/references/check.md\n'),
                             PackageFile(name, body), PackageFile('ungranted.md', b'not authorized')))

    baseline, candidate, other = (package(body) for body in (b'original', b'candidate', b'other'))
    arm = baseline if mode == 'baseline' else candidate
    resources = tmp_path / 'skill-resources'
    original = resources / baseline.digest / name
    original.parent.mkdir(parents=True)
    original.write_bytes(b'host')
    catalog = {key: {'version': key, 'description': key, 'digest': value.digest, 'rules_digest': None}
               for key, value in (('target', baseline), ('other', other))}
    options = {'target_version': 'target', 'model_selection': None, 'catalog': catalog,
               'entries': {key: {'package': value, 'rules': None}
                           for key, value in (('target', baseline), ('other', other))},
               'read_scope': {'read_files': [str(original), str(resources / other.digest / name)], 'read_roots': []},
               'source_resources': resources}

    class Session:
        async def run(self, prompt, on_dispatch, *, on_event):
            on_dispatch()
            assert self.env['PERSONAL_AI_TOOL_NAMES'].split(',') == ['read', 'skill']
            assert '先调用 skill 加载该 Skill，再按回包给出的配套目录和文件路径读取' in prompt
            assert '首次读取就按要求填写 offset' in prompt
            reader, writer = await asyncio.open_connection('127.0.0.1', int(self.env['PERSONAL_AI_TOOL_PORT']))

            async def tool(tool_name, arguments, **fields):
                ident = tool_name + '-1'
                request = {'id': ident, 'tool_call_id': ident, 'tool': tool_name, 'arguments': arguments, **fields}
                writer.write((json.dumps(request) + '\n').encode())
                await writer.drain()
                return json.loads(await reader.readline())['result']

            try:
                target = self.workspace.parent / 'skill-resources' / arm.digest / name
                continuation = '继续核对分支资源' in prompt
                if continuation:
                    assert str(target) in prompt
                    assert first.replay_turn['root'] not in prompt
                    assert '候选版前一轮回复' in prompt
                elif mode != 'before_load':
                    result = await tool('skill', {'name': 'target'}, token=self.env['PERSONAL_AI_MCP_TOKEN'])
                    assert result['status'] == 'ok'
                    assert str(target) in result['text']
                path = {'host': original, 'ungranted': target.parent.parent / 'ungranted.md',
                        'other_package': target.parents[2] / other.digest / name}.get(mode, target)
                decision = await tool('read', {'path': str(path), 'limit': 2})
                assert decision['allowed'] == (mode in {'baseline', 'candidate', 'followup'})
                if decision['allowed']:
                    assert path.stat().st_mode & 0o777 == 0o400
                    body = path.read_text()
                    on_event({'type': 'tool_execution_end', 'toolCallId': 'read-1', 'toolName': 'read',
                              'result': {'content': [{'text': body}]}, 'isError': False})
                    return WorkerResult(text=body)
                return WorkerResult(text='读取被拒绝')
            finally:
                writer.close()
                await writer.wait_closed()

        async def close(self):
            pass

    async def open_session(self, *, extra_env=None):
        session = Session()
        session.env = extra_env
        session.workspace = self.session_cwd
        return session

    monkeypatch.setattr(PiRunner, 'open_session', open_session)
    replay = ReadReplay(PiRunner(tmp_path, 'test', 'test', None), {}, [Message('user', '回放任务')],
                        skill_package=arm, model_skills=options, tool_calls=2, record_read_ranges=True)
    if mode == 'followup':
        runner = PiRunner(tmp_path, 'test', 'test', None)
        first = ReadReplay(runner, {}, [Message('user', '回放任务')], skill_package=arm,
                           model_skills=options, tool_calls=2, prior_replay_turns=[])
        assert asyncio.run(first.run('回放任务')).text == 'candidate'
        prior = json.loads(json.dumps(first.replay_turn))
        history = [*first.messages, *(Message(**tool) for tool in prior['tools']),
                   Message('assistant', '候选版前一轮回复'), Message('user', '继续核对分支资源')]
        second = ReadReplay(runner, {}, history, skill_package=arm, model_skills=options,
                            tool_calls=1, prior_replay_turns=[prior], final_turn=True)
        assert asyncio.run(second.run('继续核对分支资源')).text == 'candidate'
        assert [item['tool'] for item in second.tool_trace] == ['read']
        assert second.loaded_skills == first.loaded_skills
        assert [item['name'] for item in second.replay_turn['tools']] == ['read']
        with pytest.raises(StateConflict, match='当前分支'):
            ReadReplay(runner, {}, history, skill_package=baseline, model_skills=options, prior_replay_turns=[prior])
    elif mode in {'baseline', 'candidate'}:
        expected = 'original' if mode == 'baseline' else 'candidate'
        assert asyncio.run(replay.run('回放任务')).text == expected
        assert [(item['tool'], item['status']) for item in replay.tool_trace] == [('skill', 'ok'), ('read', 'ok')]
        assert replay.tool_trace[-1]['skill_resource'] == name
        assert replay.tool_trace[-1]['read_range'] == {'offset': 1, 'limit': 2}
    else:
        with pytest.raises(WorkerError, match='path_outside_authorized_files') as blocked:
            asyncio.run(replay.run('回放任务'))
        assert blocked.value.reason == 'replay_tool_failed'
        assert replay.tool_trace[-1]['reason'] == 'path_outside_authorized_files'


def test_shell_replay_requires_a_matching_historical_tool():
    from personal_ai.evaluation.runner import RuntimeCase, replay_tools
    from personal_ai.persistence.database import StateConflict

    holdout = RuntimeCase(name='留出', packet='查看工作目录', shell=True)
    historical = RuntimeCase(name='历史', packet='打印当前目录', shell=True)
    historical._historical_tools = frozenset({'bash'})
    plain = RuntimeCase(name='留出', packet='总结文本')
    with pytest.raises(StateConflict, match='对应工具'):
        replay_tools([(holdout, 'holdout')])
    plan, = replay_tools([(holdout, 'holdout'), (plain, 'holdout'), (historical, 'regression')])
    assert plan['case_tools'] == {'1': ['bash'], '3': ['bash']}
    assert plan['shell_commands'] == ['printf', 'pwd']


@pytest.mark.parametrize(('write_artifact', 'failure', 'shell'), [
    (False, None, False), (True, None, False), (True, '503', False), (True, 'missing', False),
    pytest.param(False, 'read-recovery', False, id='read-error-then-correction'),
    pytest.param(False, 'package', False, id='complete-skill-packages'),
    pytest.param(False, 'package-unlimited', False, id='complete-skill-packages-unlimited'),
    pytest.param(True, 'after-edit', False, id='disconnect-after-edit'),
    pytest.param(True, 'budget', False, id='disconnect-with-budget-spent'),
    pytest.param(False, None, True, id='shell-host', marks=pytest.mark.skipif(
        os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1', reason='需要宿主机 Bubblewrap 命名空间')),
])
def test_blind_comparison_runs_native_pi_with_independent_files(tmp_path, monkeypatch, write_artifact, failure, shell):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from personal_ai.evaluation.runner import RUBRIC, Evaluations, RuntimeCase, replay_tools
    from personal_ai.observability.diagnostics import evaluation_diagnostic
    from personal_ai.persistence.database import Store

    unlimited = failure == 'package-unlimited'
    package_resources = failure in {'package', 'package-unlimited'}
    if package_resources:
        failure = None
    if failure == 'budget':
        monkeypatch.setattr('personal_ai.evaluation.runner.READ_LIMIT', 2)
    executions = []
    interruptions = []
    marker = '/workspace' if shell else '来自冻结快照的证据'
    quoted = "引号'和空格"

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            tools = [item['function']['name'] for item in payload.get('tools', [])]
            if tools:
                executions.append(payload)
                if write_artifact:
                    transcript = str(payload['messages'])
                    flow = '候选' if '候选做法' in transcript else '旧版'
                    followup = '请编辑产物' in transcript
                    missing = failure == 'missing' and flow == '候选'
                    if missing and followup and not interruptions:
                        interruptions.append(payload)
                        text, reason = {'content': '完成本轮'}, 'stop'
                    elif any(message['role'] == 'tool' for message in payload['messages']):
                        if failure in {'after-edit', 'budget'} and followup and flow == '候选' and not interruptions:
                            interruptions.append(payload)
                            self.send_error(503)
                            return
                        text, reason = {'content': '完成本轮'}, 'stop'
                    elif missing and not followup:
                        text, reason = {'content': '完成本轮'}, 'stop'
                    else:
                        if followup and not missing:
                            if failure == '503' and flow == '候选' and not interruptions:
                                interruptions.append(payload)
                                self.send_error(503)
                                return
                            name = 'edit'
                            args = {'path': 'report.md', 'edits': [{'oldText': flow, 'newText': flow + '定稿'}]}
                        else:
                            name = 'write'
                            args = {'path': 'report.md', 'content': flow + ('定稿' if followup else '')}
                        text, reason = {'tool_calls': [{
                            'index': 0, 'id': 'fixture-file', 'type': 'function',
                            'function': {'name': name, 'arguments': json.dumps(args)},
                        }]}, 'tool_calls'
                elif shell and sum(message['role'] == 'tool' for message in payload['messages']) == 1:
                    text, reason = {'tool_calls': [{
                        'index': 0, 'id': 'fixture-printf', 'type': 'function',
                        'function': {'name': 'bash', 'arguments': json.dumps({
                            'command': f'''printf '%s' "{quoted}"''',
                        })},
                    }]}, 'tool_calls'
                elif failure == 'read-recovery' and sum(message['role'] == 'tool' for message in payload['messages']) == 1:
                    text, reason = {'tool_calls': [{
                        'index': 0, 'id': 'corrected-read', 'type': 'function',
                        'function': {'name': 'read', 'arguments': '{"path":"notes.md","offset":1}'},
                    }]}, 'tool_calls'
                elif any(message['role'] == 'tool' for message in payload['messages']):
                    text, reason = {'content': '已读取周报材料'}, 'stop'
                else:
                    text, reason = {'tool_calls': [{
                        'index': 0, 'id': 'fixture-read', 'type': 'function',
                        'function': {'name': 'bash' if shell else 'read',
                                     'arguments': '{"command":"pwd"}' if shell else ('{"path":"notes.md","offset":9999}'
                                                  if failure == 'read-recovery' else '{"path":"notes.md"}')},
                    }]}, 'tool_calls'
            else:
                verdict = 'revise' if write_artifact or failure == 'read-recovery' else 'pass'
                text, reason = {'content': json.dumps({
                    'verdict': verdict, 'findings': ['产物尚需内容核验。'] if verdict == 'revise' else []})}, 'stop'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                     'choices': [{'index': 0, 'delta': {'role': 'assistant'} | text, 'finish_reason': reason}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        directory = tmp_path / 'pi'
        directory.mkdir()
        (directory / 'models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{server.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 8192, 'maxTokens': 1024}],
        }}}))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            store = Store(tmp_path / 'state.sqlite3')
            evaluations = Evaluations(store)
            evaluation_id = evaluations.submit({}, 'fixture/fixture', 'test', 1)
            cases = [(RuntimeCase(name='周报', packet='读取 notes.md', read_files={'notes.md': marker}), 'holdout')]
            if shell:
                case = RuntimeCase(name='当前目录', packet='查看当前目录', shell=True)
                case._historical_tools = frozenset({'bash'})
                cases = [(case, 'regression')]
            if write_artifact:
                case = RuntimeCase(name='周报', packet='写 report.md', output_files=['report.md'],
                                   followups=['请编辑产物'])
                case._historical_tools = frozenset({'edit', 'write'})
                cases = [(case, 'regression')]
            manifest = {'rubric': RUBRIC, 'runtime_persona': '使用中文', 'runtime_skill_label': '评测冻结版本',
                        'tools': replay_tools(cases)}
            runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
            packages = None
            if package_resources:
                from personal_ai.skills.package import PackageFile, SkillPackage
                packages = {name: SkillPackage((PackageFile('SKILL.md', '旧做法'.encode()),
                                                PackageFile('templates/report.md', text.encode())))
                            for name, text in [('baseline', '旧模板'), ('candidate', '新模板')]}
            dialogues = ([{name: [Message('system', '冻结人格：先说明结论。'),
                                    Message('system', '冻结 Skill：旧做法。冻结规则：核对材料。'),
                                    Message('user', cases[0][0].packet)] for name in packages}]
                         if packages else None)
            async def compare(candidate='候选做法'):
                if package_resources:
                    candidate = '旧做法'
                await evaluations.compare(
                    evaluation_id, cases, runner, 'fixture/fixture', '旧做法', candidate, ['旧版', '候选版'],
                    contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})], check_context=lambda *_: None,
                    checks='核对材料', budget=None, manifest=manifest, resume_cases=True, skill_packages=packages, runtime_dialogues=dialogues,
                    replay_limits={'tool_calls': None if unlimited else 1, 'tool_proposals': None if unlimited else 1} if packages else None,
                    total_call_limit=4 if packages else None)

            if failure and failure != 'read-recovery':
                with pytest.raises(WorkerError) as error:
                    asyncio.run(compare())
                if failure == 'missing':
                    assert error.value.reason == 'replay_output_missing'
                    with store.session() as db:
                        reasons = [row[0] for row in db.execute(
                            "SELECT stop_reason FROM model_calls WHERE kind='evaluation' AND owner=?",
                            (evaluation_id,))]
                    assert reasons.count('replay_output_missing') == 1
                    with store.session() as db:
                        diagnostic = evaluation_diagnostic(db, evaluation_id, 'failed', 'WorkerError')
                    assert diagnostic['reason'] == 'replay_output_missing'
                metadata, _ = evaluations.pending_request(evaluation_id)
                arms = metadata['_checkpoint']['0']['arms'].values()
                expected = {} if failure == 'missing' else {'report.md': '候选'}
                interrupted, = [arm for arm in arms if arm.get('output_files') == expected
                                and len(arm['dialogue_replies']) == 1]
                spent = {'missing': 0, '503': 1, 'after-edit': 2, 'budget': 2}[failure]
                assert (interrupted.get('read_calls', 0), interrupted.get('read_proposals', 0)) == (spent, spent)
                assert any('旧版定稿' in arm.get('artifact', '') for arm in arms)
                if failure == 'after-edit':
                    from personal_ai.persistence.database import StateConflict

                    before = len(executions)
                    with pytest.raises(StateConflict, match='候选正文与原评测不一致'):
                        asyncio.run(compare('被替换的候选正文'))
                    assert len(executions) == before
                if failure == 'budget':
                    with pytest.raises(WorkerError) as blocked:
                        asyncio.run(compare())
                    assert blocked.value.reason == 'replay_tool_budget_exhausted'
                    metadata, _ = evaluations.pending_request(evaluation_id)
                    interrupted, = [arm for arm in metadata['_checkpoint']['0']['arms'].values()
                                    if arm.get('output_files') == expected]
                    assert (interrupted['read_calls'], interrupted['read_proposals']) == (2, 3)
                    return
            asyncio.run(compare())
            if package_resources:
                with store.session() as db:
                    payload = json.loads(evaluations.read(db, evaluation_id)['payload'])
                assert payload['package_digests'] == {name: package.digest for name, package in packages.items()}
                assert payload['dispatch_conditions']['tools'] == {'tool_calls': None if unlimited else 1, 'tool_proposals': None if unlimited else 1}
                assert payload['dispatch_conditions']['total_calls'] == 4
                assert all('冻结人格：先说明结论。' in json.dumps(item, ensure_ascii=False) for item in executions)
                with store.session() as db:
                    budget = store.dispatch_budget(db, 'evaluation', evaluation_id, 'package', 4)
                assert budget == {'used': 4, 'limit': 4}
                assert Evaluations.release_blocker(payload, {}, ['旧版', '候选版'], manifest) == 'package_release_requires_package_evidence'
            output = evaluations.get(evaluation_id)
            assert output['status'] == 'succeeded'
            assert output['tools'] == manifest['tools']
            assert 'read_files' not in output['cases'][0]
            assert 'mapping' not in output['cases'][0]
        finally:
            server.shutdown()
            thread.join()

    if write_artifact:
        case = output['cases'][0]
        artifacts = list(case['artifacts'].values())
        assert len(executions) == 8 + len(interruptions) - (failure == 'missing') + (failure == 'after-edit')
        assert all(set(tool['function']['name'] for tool in item['tools']) == {'write', 'edit'}
                   for item in executions)
        assert sorted(json.loads(item.split('回放产物\n', 1)[1])['report.md'] for item in artifacts) == ['候选定稿', '旧版定稿']
        assert all(review['verdict'] == 'revise' for review in case['reviews'].values())
        return
    if failure == 'read-recovery':
        case = output['cases'][0]
        assert all(review['verdict'] == 'revise' for review in case['reviews'].values())
        assert len(case['tool_traces']) == 2
        for traces in case['tool_traces'].values():
            assert [call['status'] for call in traces[0]['calls']] == ['failed', 'ok']
            assert traces[0]['calls'][0]['reason'] == 'tool_execution_failed'
    assert len(executions) == (6 if shell or failure == 'read-recovery' else 4)
    assert all([tool['function']['name'] for tool in item['tools']] == ['bash' if shell else 'read']
               for item in executions)
    assert sum(any(message['role'] == 'tool' and marker in str(message['content'])
                   for message in item['messages']) for item in executions) == (4 if shell else 2)
    if shell:
        assert sum(any(message['role'] == 'tool' and quoted in str(message['content'])
                       for message in item['messages']) for item in executions) == 2


@pytest.mark.parametrize('outcome', ['success', 'read_recovered', 'read_unknown', 'read_cancelled', 'write_failed', 'authentication', 'timeout', 'budget', 'tool_failed',
                                    'incomplete', 'output_limit', 'output_missing', 'untracked_output', 'changed_carry',
                                    'provider_protocol', 'provider_connection', 'provider_http_503'])
@pytest.mark.parametrize('usage_mode', ['reported', 'partial', 'unknown'])
def test_replay_preserves_usage_on_success_and_controlled_failure(tmp_path, monkeypatch, outcome, usage_mode):
    from personal_ai.domain.calls import ModelAuthenticationError, ModelProviderError, ModelTimeout, ModelTurn, ToolCall
    from personal_ai.domain.usage import TokenUsage

    known = usage_mode != 'unknown'
    usage = {
        'tokens': 12 if known else None,
        'tokens_partial': usage_mode == 'partial',
        'token_usage': TokenUsage(input=9 if known else None, output=3 if known else None,
                                 cache_read=0 if known else None,
                                 partial_fields=['input', 'output'] if usage_mode == 'partial' else []),
    }
    closed = []

    class Adapter:
        def __init__(self, runner, **_kwargs):
            self.workspace = runner.session_cwd

        def bind_runtime(self, *, runtime, task_id, session_id, **_kwargs):
            self.runtime, self.task, self.session = runtime, task_id, session_id

        def bind_model_call(self, _):
            pass

        async def send(self, *_):
            if outcome in {'authentication', 'timeout'}:
                error_type = ModelAuthenticationError if outcome == 'authentication' else ModelTimeout
                raise error_type('测试失败', **usage)
            if outcome.startswith('provider_'):
                raise ModelProviderError(outcome, **usage)
            if outcome in {'budget', 'tool_failed'}:
                self.runtime.record_tool_call(
                    self.task, self.session, ToolCall('test', 'read'), status='denied',
                    reason='tool_proposal_limit' if outcome == 'budget' else 'permission_not_authorized',
                )
            if outcome in {'read_recovered', 'read_unknown', 'read_cancelled', 'write_failed'}:
                self.runtime.record_tool_call(
                    self.task, self.session, ToolCall('failed-call', 'write' if outcome == 'write_failed' else 'read'),
                    status={'read_unknown': 'unknown', 'read_cancelled': 'cancelled'}.get(outcome, 'failed'),
                    reason='tool_execution_failed',
                )
                self.runtime.record_tool_call(self.task, self.session, ToolCall('next-read', 'read'), status='ok')
            if outcome == 'output_limit':
                (self.workspace / 'result.md').write_bytes(b'x' * (256 * 1024 + 1))
            if outcome in {'untracked_output', 'changed_carry'}:
                (self.workspace / 'result.md').write_text('没有工具证据的正文')
            return ModelTurn(text='完成' if outcome != 'incomplete' else None,
                             stop_reason='length' if outcome == 'incomplete' else 'stop', **usage)

        async def close(self):
            closed.append(True)

    # 仅注入回放边界结果，验证用量传递；不作为真实 Agent 或 RSI 验收。
    monkeypatch.setattr('personal_ai.evaluation.read_replay.PiModelAdapter', Adapter)
    files = {'source.md': '原文'} | ({'result.md': '前轮正文'} if outcome == 'changed_carry' else {})
    outputs = ('result.md',) if outcome in {'output_limit', 'output_missing', 'untracked_output', 'changed_carry'} else ()
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), files, [], output_files=outputs,
                        final_turn=outcome == 'output_missing')
    if outcome in {'success', 'read_recovered'}:
        result = asyncio.run(replay.run('核对回放用量'))
    else:
        expected = outcome if outcome.startswith('provider_') else {'authentication': 'provider_authentication', 'timeout': 'timeout',
                    'budget': 'replay_tool_budget_exhausted', 'tool_failed': 'replay_tool_failed',
                    'read_unknown': 'replay_tool_failed', 'read_cancelled': 'replay_tool_failed',
                    'write_failed': 'replay_tool_failed',
                    'incomplete': 'length', 'output_limit': 'replay_output_limit',
                    'output_missing': 'replay_output_missing', 'untracked_output': 'replay_output_unverified',
                    'changed_carry': 'replay_output_unverified'}[outcome]
        with pytest.raises(WorkerError) as caught:
            asyncio.run(replay.run('核对回放用量'))
        result = caught.value
        assert result.reason == expected
        if outcome == 'write_failed':
            assert '文件回放工具 write 未成功（tool_execution_failed）' in str(result)
    assert result.tokens == usage['tokens']
    assert result.tokens_partial == usage['tokens_partial']
    assert result.token_usage == usage['token_usage']
    if outcome in {'read_recovered', 'read_unknown', 'read_cancelled', 'write_failed'}:
        assert [item['call_id'] for item in replay.tool_trace] == ['failed-call', 'next-read']
        assert replay.tool_trace[0]['status'] != 'ok'
        assert replay.tool_trace[1]['status'] == 'ok'
    assert closed == [True]
    assert list(tmp_path.glob('skill-read-*')) == []


def test_package_replay_materializes_complete_readonly_package_per_arm(tmp_path, monkeypatch):
    from personal_ai.domain.calls import ModelTurn, ToolCall
    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.skills.package import PackageFile, SkillPackage
    package = SkillPackage((PackageFile('SKILL.md', b'# Guide'),
                            PackageFile('templates/report.md', '摘要\r\n正文'.encode()),
                            PackageFile('references/chart.png', b'\x89PNG\r\n\x1a\n')))
    observed = []

    class Adapter:
        def __init__(self, runner, **kwargs):
            self.root = runner.session_cwd
            observed.append(self.root)

        def bind_runtime(self, *, policy, **kwargs):
            self.policy = policy

        def bind_model_call(self, model_call):
            pass

        async def send(self, messages, tools):
            registry = ToolRegistry()
            assert str(self.root / '.skill') in messages[0].content
            assert messages[0].role == 'system'
            assert (self.root / 'input.md').read_text() == '原始材料'
            for item in package.files:
                path = self.root / '.skill' / item.path
                assert path.read_bytes() == item.content
                read = ToolCall('read', 'read', {'path': str(path)})
                assert self.policy.review(read, registry.get('read')).allowed
                write = ToolCall('write', 'write', {'path': str(path), 'content': '篡改'})
                assert self.policy.review(write, registry.get('write')).reason == 'write_path_outside_replay_files'
            assert not self.policy.review(ToolCall('escape', 'read', {'path': str(tmp_path / 'outside.md')}),
                                          registry.get('read')).allowed
            return ModelTurn(text='完成')

        async def close(self):
            pass

    monkeypatch.setattr('personal_ai.evaluation.read_replay.PiModelAdapter', Adapter)

    async def run():
        for _ in range(2):
            replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {'input.md': '原始材料'},
                                [Message('user', '按 Skill 讲解')], skill_package=package)
            assert (await replay.run('回放')).text == '完成'

    asyncio.run(run())
    assert len(set(observed)) == 2
    assert all(not path.exists() for path in observed)
    assert package.files[1].content == '摘要\r\n正文'.encode()


@pytest.mark.parametrize('collision', ['input', 'output', 'missing_read'])
def test_package_replay_rejects_resource_namespace_collision_and_missing_capability(tmp_path, collision):
    from personal_ai.skills.package import PackageFile, SkillPackage
    package = SkillPackage((PackageFile('SKILL.md', b'# Guide'),))
    with pytest.raises(ValueError):
        ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None),
                   {'.skill/SKILL.md': 'fake'} if collision == 'input' else {}, [],
                   output_files=['.skill/new.md'] if collision == 'output' else [],
                   tool_names=['write'] if collision == 'missing_read' else ['read'], skill_package=package)


@pytest.mark.parametrize('change', ['resource', 'drop_packages', 'missing_read'])
def test_package_comparison_refuses_changed_resources_on_resume_before_dispatch(tmp_path, change):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase, RUBRIC
    from personal_ai.skills.package import PackageFile, SkillPackage
    from personal_ai.persistence.database import Store, StateConflict
    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', 'test', 1)
    packages = {name: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', content)))
                for name, content in [('baseline', b'old'), ('candidate', b'new')]}
    digests = {name: package.digest for name, package in packages.items()}
    with store.session() as db:
        db.execute("UPDATE evaluations SET payload=json_set(payload,'$._checkpoint_package_digests',json(?)) WHERE id=?",
                   (json.dumps(digests), number))
    if change == 'resource':
        packages['candidate'] = SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', b'changed')))
    elif change == 'drop_packages':
        packages = None
    # Dropping packages also changes candidate text so the package-identity guard is reached.
    candidate = '# Guide' if packages else '# Another Guide'
    with pytest.raises(StateConflict, match='冻结工具清单' if change == 'missing_read' else '完整 Skill 包'):
        asyncio.run(evaluations.compare(number, [(RuntimeCase(name='原问题', packet='解释项目'), 'regression')],
            None, 'fixture', '# Guide', candidate, ['old', 'new'],
            contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})], check_context=lambda *_: None, checks='完整', budget=None,
            manifest={'runtime_persona': '中文', 'rubric': RUBRIC,
                      'tools': [] if change == 'missing_read' else [{'name': 'read'}]}, skill_packages=packages))
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0


@pytest.mark.parametrize('change', ['resume', 'before_dispatch', 'legacy'])
def test_package_environment_change_stops_before_model_call(tmp_path, monkeypatch, change):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase, RUBRIC
    from personal_ai.skills.package import PackageFile, SkillPackage
    from personal_ai.persistence.database import Store, StateConflict
    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', 'test', 1)
    packages = {name: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', content)))
                for name, content in [('baseline', b'old'), ('candidate', b'new')]}
    environment = {'digest': 'original', 'manifest': {'node': 'fixture'}}
    reads = []

    def fingerprint():
        reads.append(True)
        return environment if change != 'before_dispatch' or len(reads) == 1 else {'digest': 'changed'}

    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', fingerprint)
    if change != 'before_dispatch':
        with store.session() as db:
            if change == 'resume':
                db.execute("UPDATE evaluations SET payload=json_set(payload,'$._checkpoint_environment',json(?)) WHERE id=?",
                           (json.dumps({'digest': 'old'}), number))
            else:
                db.execute("UPDATE evaluations SET payload=json_set(payload,'$._checkpoint',json(?)) WHERE id=?",
                           (json.dumps({'revision_check': '旧记录'}), number))
    with pytest.raises(StateConflict, match='运行实现|派发条件'):
        asyncio.run(evaluations.compare(number,
            [(RuntimeCase(name='原问题', packet='解释项目', read_files={'main.py': 'code'}), 'regression')],
            None, 'fixture', '# Guide', '# Guide', ['old', 'new'],
            contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})], check_context=lambda *_: None, checks='完整', budget=None,
            manifest={'runtime_persona': '中文', 'rubric': RUBRIC, 'tools': [{'name': 'read'}]}, skill_packages=packages))
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0


@pytest.mark.parametrize('failure', ['after_save', 'unknown', 'budget', 'legacy_snapshot', 'legacy_script_snapshot',
                                     'legacy_missing_mapping'])
@pytest.mark.parametrize('write_artifact', [False, True])
@pytest.mark.parametrize('script_artifact', [False, True])
def test_package_calls_recover_saved_responses_without_resetting_budget(tmp_path, monkeypatch, failure, write_artifact, script_artifact):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase, RUBRIC
    from personal_ai.skills.package import PackageFile, SkillPackage
    from personal_ai.persistence.database import Store, StateConflict, DispatchBudgetReached
    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', 'test', 1)
    packages = {name: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', content)))
                for name, content in [('baseline', b'old'), ('candidate', b'new')]}
    executions = []
    dispatch_mappings = []
    review_inputs = []
    instances = []
    original_init = ReadReplay.__init__

    def initialize(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        if script_artifact:
            self.script_environment = {'fixture': '仅验证回包保存，不执行脚本'}
        instances.append(self)

    monkeypatch.setattr(ReadReplay, '__init__', initialize)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixed'})

    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        with store.session() as db:
            reverse = db.execute("SELECT json_extract(payload,'$._checkpoint.0.reverse') FROM evaluations WHERE id=?",
                                 (number,)).fetchone()[0]
        dispatch_mappings.append(reverse)
        executions.append(self.skill_package.digest)
        self.tool_trace = [{'call_id': self.skill_package.digest, 'tool': 'write' if write_artifact else 'read',
                            'status': 'ok', 'reason': None, 'arguments_digest': 'fixture'}]
        if script_artifact:
            import base64
            from personal_ai.artifacts.script_outputs import capture_script_outputs
            folder = tmp_path / self.skill_package.digest
            folder.mkdir(exist_ok=True)
            (folder / 'binary.bin').write_bytes(b'\x00\xff' + self.skill_package.digest.encode())
            (folder / 'report.md').write_text('脚本正文：' + self.skill_package.digest)
            raw, manifest, failure = capture_script_outputs(folder)
            assert failure is None
            self.script_artifacts = [{'archive_base64': base64.b64encode(raw).decode(),
                                      'sha256': __import__('hashlib').sha256(raw).hexdigest(), 'files': manifest}]
        if write_artifact:
            self.outputs = {'report.md': '冻结文件正文：' + self.skill_package.digest}
        return WorkerResult(text='来自冻结材料的正文。')

    async def review(prompt):
        review_inputs.append(prompt)
        return '{"verdict":"pass","findings":[]}'

    monkeypatch.setattr(ReadReplay, 'run', execute)
    finish_call = store.finish_call
    interrupted = []

    def interrupt(call_id, *args, **kwargs):
        with store.session() as db:
            stage = db.execute('SELECT stage FROM model_calls WHERE id=?', (call_id,)).fetchone()[0]
        if failure != 'budget' and stage == 'Execution' and not interrupted:
            interrupted.append(True)
            if failure == 'unknown':
                kwargs['save_result'] = None
            finish_call(call_id, *args, **kwargs)
            if failure == 'legacy_snapshot':
                with store.session() as db:
                    db.execute('UPDATE evaluation_package_calls SET replay_state=NULL')
            if failure == 'legacy_script_snapshot':
                with store.session() as db:
                    db.execute("UPDATE evaluation_package_calls SET replay_state=json_remove(replay_state,'$.script_artifacts')")
            raise StateConflict('模拟回包后的服务中断')
        return finish_call(call_id, *args, **kwargs)

    monkeypatch.setattr(store, 'finish_call', interrupt)

    async def compare():
        await evaluations.compare(number,
            [(RuntimeCase(name='原问题', packet='解释项目', read_files={'main.py': 'code'},
                          output_files=['report.md'] if write_artifact else []), 'regression')],
            review, 'fixture', '# Guide', '# Guide', ['old', 'new'],
            contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})], check_context=lambda *_: None, checks='完整', budget=None,
            manifest={'runtime_persona': '中文', 'rubric': RUBRIC, 'tools': [{'name': 'read'}]},
            skill_packages=packages, total_call_limit=1 if failure == 'budget' else 4)

    with pytest.raises(DispatchBudgetReached if failure == 'budget' else StateConflict):
        asyncio.run(compare())
    monkeypatch.setattr(store, 'finish_call', finish_call)
    assert dispatch_mappings and dispatch_mappings[0] in (0, 1)
    before = len(executions)
    if failure == 'legacy_missing_mapping':
        with store.session() as db:
            db.execute("UPDATE evaluations SET payload=json_remove(payload,'$._checkpoint.0') WHERE id=?", (number,))
        with pytest.raises(StateConflict, match='缺少原始匿名分支映射'):
            asyncio.run(compare())
        assert len(executions) == before
        return
    if failure in {'unknown', 'legacy_snapshot'} or (failure == 'legacy_script_snapshot' and script_artifact):
        message = ('结果未保存' if failure == 'unknown' else
                   '缺少冻结产物' if failure == 'legacy_script_snapshot' else '缺少文件与工具快照')
        with pytest.raises(StateConflict, match=message):
            asyncio.run(compare())
        assert len(executions) == before
        return
    if failure == 'budget':
        with pytest.raises(DispatchBudgetReached):
            asyncio.run(compare())
        assert len(executions) == before
        with store.session() as db:
            store.add_dispatch_budget(db, 'evaluation', number, 3)
    asyncio.run(compare())
    assert len(executions) == 2
    if script_artifact:
        import base64
        # 第一回包之后重建的回放对象也必须恢复原二进制结果，不多执行一次。
        completed = [item for item in instances if item.script_artifacts]
        assert len(completed) >= len(executions)
        if failure == 'after_save':
            assert len(completed) > len(executions)
        for item in completed:
            artifact, = item.script_artifacts
            from io import BytesIO
            from zipfile import ZipFile
            with ZipFile(BytesIO(base64.b64decode(artifact['archive_base64']))) as archive:
                assert archive.read('binary.bin') == b'\x00\xff' + item.skill_package.digest.encode()
    assert sorted(executions) == sorted(package.digest for package in packages.values())
    with store.session() as db:
        count = db.execute('SELECT count(*) FROM model_calls').fetchone()[0]
        assert count == 4
        assert store.dispatch_budget(db, 'evaluation', number, 'package', 1 if failure == 'budget' else 4) == {'used': 4, 'limit': 4}
    result = evaluations.get(number)
    assert result['status'] == 'succeeded'
    if script_artifact:
        assert len(review_inputs) == 2
        assert all('脚本正文：' in prompt and 'binary_not_inspected' in prompt for prompt in review_inputs)
    with store.session() as db:
        case = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (number,)).fetchone()[0])['cases'][0]
    for label, version in case['mapping'].items():
        if write_artifact:
            assert '冻结文件正文：' + packages[version].digest in case['artifacts'][label]
        if script_artifact:
            assert '脚本正文：' + packages[version].digest in case['artifacts'][label]
            assert 'binary_not_inspected' in case['artifacts'][label]
            assert case['script_artifacts'][label]
        traces = case['tool_traces'][label]
        calls = [call for trace in traces for call in trace['calls']]
        assert [call['call_id'] for call in calls] == [packages[version].digest]


@pytest.mark.parametrize('change_at', ['execution', 'last_review'])
@pytest.mark.parametrize('unavailable', [False, True])
def test_package_environment_change_during_call_rejects_result_and_keeps_usage(tmp_path, monkeypatch, change_at, unavailable):
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase, RUBRIC
    from personal_ai.skills.package import PackageFile, SkillPackage
    from personal_ai.persistence.database import Store, StateConflict

    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', 'test', 1)
    packages = {name: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', content)))
                for name, content in [('baseline', b'old'), ('candidate', b'new')]}
    changed = False
    calls = []
    executed_packages = []

    def fingerprint():
        if changed and unavailable:
            raise StateConflict('无法核对对照 Runtime 的源码、依赖或 Node 版本')
        return {'digest': 'changed' if changed else 'original'}

    async def execute(self, prompt, on_dispatch=None):
        nonlocal changed
        on_dispatch()
        calls.append('execution')
        executed_packages.append(self.skill_package.digest)
        if change_at == 'execution':
            changed = True
        return WorkerResult(text='来自冻结材料的正文。', tokens=7, tokens_partial=True,
                            token_usage={'input': 2, 'output': 5, 'partial_fields': ['input']})

    async def review(prompt):
        nonlocal changed
        calls.append('review')
        if change_at == 'last_review' and calls.count('review') == 2:
            changed = True
        return '{"verdict":"pass","findings":[]}'

    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', fingerprint)
    monkeypatch.setattr(ReadReplay, 'run', execute)

    async def compare():
        await evaluations.compare(number,
            [(RuntimeCase(name='原问题', packet='解释项目', read_files={'main.py': 'code'}), 'regression')],
            review, 'fixture', '# Guide', '# Guide', ['old', 'new'],
            contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})], check_context=lambda *_: None,
            checks='完整', budget=None,
            manifest={'runtime_persona': '中文', 'rubric': RUBRIC, 'tools': [{'name': 'read'}]},
            skill_packages=packages, total_call_limit=4)

    with pytest.raises(StateConflict, match='Runtime|运行实现'):
        asyncio.run(compare())
    assert calls == (['execution'] if change_at == 'execution' else ['execution', 'review'] * 2)
    assert evaluations.get(number)['status'] != 'succeeded'
    with store.session() as db:
        rows = db.execute('SELECT stage,stop_reason,tokens,tokens_partial,token_usage FROM model_calls ORDER BY id').fetchall()
        assert len(rows) == len(calls)
        assert [row['stop_reason'] for row in rows] == ['completed'] * (len(calls) - 1) + ['failed']
        assert sum(row['tokens'] or 0 for row in rows) == 7 * calls.count('execution')
        for row in rows:
            if row['stage'] == 'Execution':
                assert row['tokens_partial'] == 1
                assert json.loads(row['token_usage'])['partial_fields'] == ['input']
        assert db.execute('SELECT response FROM evaluation_package_calls ORDER BY rowid DESC LIMIT 1').fetchone()[0] is None
        assert store.dispatch_budget(db, 'evaluation', number, 'package', 4)['used'] == len(calls)
    before = list(calls)
    with pytest.raises(StateConflict, match='Runtime|运行实现'):
        asyncio.run(compare())
    assert calls == before

    changed = False
    with pytest.raises(StateConflict, match='结果未保存'):
        asyncio.run(compare())
    # 显式续跑时尚未派发的另一侧可启动，原来已派发的侧不能重放。
    assert len(executed_packages) == len(set(executed_packages))
    assert evaluations.get(number)['status'] != 'succeeded'


def test_package_call_snapshot_migration_preserves_old_rows_without_inventing_files(tmp_path):
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.persistence.database import Store

    store = Store(tmp_path / 'state.sqlite3')
    with store.session() as db:
        db.executescript("""
            CREATE TABLE evaluations (id INTEGER PRIMARY KEY, payload TEXT NOT NULL, scores TEXT NOT NULL DEFAULT '{}');
            INSERT INTO evaluations(id,payload) VALUES (1,'{}');
            CREATE TABLE evaluation_package_calls (
                origin INTEGER NOT NULL REFERENCES evaluations(id),
                case_number INTEGER NOT NULL, arm TEXT NOT NULL, stage TEXT NOT NULL, ordinal INTEGER NOT NULL,
                request_digest TEXT NOT NULL, response TEXT,
                PRIMARY KEY(origin,case_number,arm,stage,ordinal)
            );
            INSERT INTO evaluation_package_calls VALUES (1,1,'a','Execution',0,'old-digest','旧回复');
        """)
    Evaluations(store)
    Evaluations(Store(store.path))
    with store.session() as db:
        row = db.execute('SELECT request_digest,response,replay_state FROM evaluation_package_calls').fetchone()
    assert tuple(row) == ('old-digest', '旧回复', None)


@pytest.mark.parametrize('review_slot', ['invalid', 'unknown', 'budget_exhausted'])
def test_package_comparison_retry_reuses_execution_and_recovers_invalid_review(tmp_path, monkeypatch, review_slot):
    from personal_ai.agents.reviewer import ReviewFormatError
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase, RUBRIC
    from personal_ai.persistence.database import DispatchBudgetReached, Store, StateConflict
    from personal_ai.skills.package import PackageFile, SkillPackage

    store = Store(tmp_path / 'state.sqlite3')
    store.set_automatic_daily_limit(5)
    evaluations = Evaluations(store)
    packages = {name: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', content)))
                for name, content in [('baseline', b'old'), ('candidate', b'new')]}
    execution_calls, review_calls = [], []
    request = {'versions': ['old', 'new']}
    case = RuntimeCase(name='原问题', packet='解释项目', read_files={'main.py': 'code'})

    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        execution_calls.append(self.skill_package.digest)
        return WorkerResult(text='来自冻结材料的正文。')

    async def review(prompt):
        review_calls.append(prompt)
        if len(review_calls) == 2:
            if review_slot == 'unknown':
                raise WorkerError('供应商回包未知', reason='timeout')
            return '{"verdict":"revise","findings":[]}'
        return '{"verdict":"pass","findings":[]}'

    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    monkeypatch.setattr(ReadReplay, 'run', execute)

    async def compare(number):
        await evaluations.compare(number, [(case, 'regression')], review, 'fixture', '# Guide', '# Guide', request['versions'],
            contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})], check_context=lambda *_: None,
            checks='完整', budget=None,
            manifest={'runtime_persona': '中文', 'rubric': RUBRIC, 'tools': [{'name': 'read'}]},
            skill_packages=packages, allow_artifact_revision=False,
            total_call_limit=4 if review_slot == 'budget_exhausted' else 5)

    first = evaluations.submit(request, 'fixture', 'test', 1)
    evaluations.transition(first, 'queued', 'running')
    with pytest.raises(WorkerError if review_slot == 'unknown' else ReviewFormatError) as error:
        asyncio.run(compare(first))
    evaluations.transition(first, 'running', 'failed', error=str(error.value))
    assert len(execution_calls) == len(review_calls) == 2

    resumed = evaluations.submit(request, 'fixture', 'test', 1, retry_of=first)
    evaluations.transition(resumed, 'queued', 'running')
    if review_slot == 'unknown':
        with pytest.raises(StateConflict, match='结果未保存'):
            asyncio.run(compare(resumed))
        assert len(execution_calls) == len(review_calls) == 2
    elif review_slot == 'budget_exhausted':
        with pytest.raises(DispatchBudgetReached, match='dispatch_budget_exhausted'):
            asyncio.run(compare(resumed))
        assert len(execution_calls) == len(review_calls) == 2
    else:
        asyncio.run(compare(resumed))
        assert evaluations.get(resumed)['status'] == 'succeeded'
        assert len(execution_calls) == 2 and len(review_calls) == 3
        assert review_calls[1] == review_calls[2]
        assert evaluations.get(resumed)['usage']['attempted_dispatches'] == 5
        assert evaluations.get(first)['usage']['attempted_dispatches'] == 4
        with store.session() as db:
            rows = db.execute("SELECT ordinal,response FROM evaluation_package_calls WHERE stage='Review' ORDER BY rowid").fetchall()
        assert [(row['ordinal'], json.loads(row['response'])['verdict']) for row in rows] == [
            (0, 'pass'), (0, 'revise'), (1, 'pass')]
