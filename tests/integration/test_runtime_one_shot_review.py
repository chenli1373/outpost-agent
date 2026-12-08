import json
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.runtime import RuntimeService, RuntimeStore
from personal_ai.runtime.context import ContextBudget
from personal_ai.skills.registry import SkillVersions

AUTH = {'Authorization': 'Bearer test-token'}


@pytest.mark.parametrize('change', [None, 'source', 'project'])
def test_one_shot_runtime_review_without_skill_does_not_enable_intake(tmp_path, change):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    digest = sha256('项目甲'.encode()).hexdigest()
    calls = []

    async def review(prompt):
        calls.append(prompt)
        if change == 'source':
            store.set_auto(inbox, True)
            store.set_auto(inbox, False)
        elif change == 'project':
            store.set_skill_observation_policy(inbox, project_digest=digest, observe_enabled=False)
            store.set_skill_observation_policy(inbox, project_digest=digest, observe_enabled=True)
        return '{"verdict":"pass","findings":[]}'

    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', review, runtime_service=service), headers=AUTH) as client:
        assert SkillVersions(store).current(str(inbox)) is None
        task, session = runtime.create_submission(
            '核对输入', '核对输入', skill_scope='research', observation_scope=str(inbox),
            project_key='项目甲', system_messages=lambda _: (),
        )
        artifact = runtime.complete_reply(task, session, '待审查回复', turn_detail={})['id']
        path = f'/runtime/tasks/{task}/artifacts/{artifact}/review'
        assert client.post(path, json={'one_shot': True}).status_code == 422
        assert client.post(path, json={'allow_model_review': True}).status_code == 409
        assert calls == []
        response = client.post(path, json={'allow_model_review': True, 'one_shot': True})
        assert response.status_code == (200 if change is None else 409), response.text
        assert len(calls) == 1
        assert not store.auto_enabled(inbox)
        assert not store.skill_observation_policy(inbox, project_digest=digest)['extract_enabled']
        assert not store.skill_observation_policy(inbox, project_digest=digest)['publish_enabled']
        assert store.list() == []
        grants = [event for event in runtime.events(task) if event['type'] == 'artifact_review_authorized']
        assert len(grants) == 1
        if change is None:
            saved = client.get(path).raise_for_status().json()
            assert saved['verdict'] == 'pass'
            assert client.post(path, json={'allow_model_review': True, 'one_shot': True}).status_code == 409
            assert len(calls) == 1
        else:
            assert client.get(path).status_code == 404
            assert runtime.observation_review_packet(task, artifact, inbox)['status'] == 'unreviewed'
    if change is None:
        weekly = tmp_path / 'weekly'
        weekly.mkdir()
        reopened = RuntimeService(RuntimeStore(Store(tmp_path / 'tickets.sqlite3')), lambda: None)
        app = create_app(tmp_path, inbox, 'test-token', review, weekly_inbox=weekly, runtime_service=reopened)
        with TestClient(app, headers=AUTH) as client:
            assert client.get(path).raise_for_status().json() == saved
            assert client.get(path, params={'source': 'weekly'}).status_code == 404
        assert len(calls) == 1


@pytest.mark.parametrize('verdict', ['revise', 'missing_evidence'])
def test_runtime_diagnose_keeps_saved_reply_review_when_observation_is_disabled(tmp_path, verdict):
    import json

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    calls = []

    async def review(prompt):
        calls.append(prompt)
        return json.dumps({'verdict': verdict, 'findings': ['核对原材料']}, ensure_ascii=False)

    app = create_app(tmp_path, inbox, 'test-token', review, runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app, headers=AUTH) as client:
        task, session = runtime.create_submission(
            '核对输入', '核对输入', mode='background', skill_scope='research', observation_scope=str(inbox),
            project_key='项目甲', system_messages=lambda _: (),
        )
        artifact = runtime.complete_reply(task, session, '待审查回复', turn_detail={})['id']
        path = f'/runtime/tasks/{task}/artifacts/{artifact}/review'
        saved = client.post(path, json={'allow_model_review': True, 'one_shot': True}).raise_for_status().json()
        assert saved['verdict'] == verdict
        policy = client.put('/skills/observation-policy', params={'project_key': '项目甲'},
                            json={'observe_enabled': False}).raise_for_status().json()
        assert not policy['observe_enabled']
        assert runtime.current_observation(task) is None
        diagnosis = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
        assert diagnosis['repair_layer'] == 'none'
        assert f'runtime-review {task} {artifact} --saved' in diagnosis['next_action']
        assert client.get(path).raise_for_status().json() == saved
        assert len(calls) == 1


@pytest.mark.parametrize('reviewed', [False, True])
def test_runtime_ignores_old_observation_after_unobserved_followup(tmp_path, reviewed):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))

    calls = []

    async def review(prompt):
        calls.append(prompt)
        return '{"verdict":"revise","findings":["核对原材料"]}'

    app = create_app(tmp_path, inbox, 'test-token', review, runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app, headers=AUTH) as client:
        task, session = runtime.create_submission(
            '核对输入', '核对输入', skill_scope='research', observation_scope=str(inbox),
            project_key='项目甲', system_messages=lambda _: (),
        )
        first = runtime.complete_reply(task, session, '初稿', turn_detail={})['id']
        review_path = f'/runtime/tasks/{task}/artifacts/{first}/review'
        request = {'allow_model_review': True, 'one_shot': True}
        if reviewed:
            saved = client.post(review_path, json=request).raise_for_status().json()
            assert saved['verdict'] == 'revise'
        policy_path = '/skills/observation-policy'
        project = {'project_key': '项目甲'}
        client.put(policy_path, params=project, json={'observe_enabled': False}).raise_for_status()
        assert runtime.append_followup(task, '更正材料', max_turns=3) is not None
        runtime.complete_reply(task, session, '按更正材料生成的新稿', turn_detail={})
        client.put(policy_path, params=project, json={'observe_enabled': True}).raise_for_status()

        diagnosis = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
        assert diagnosis['repair_layer'] == 'none'
        assert f'runtime-review {task} {first} --saved' not in diagnosis['next_action']
        assert runtime.current_observation(task) is None
        assert client.post(review_path, json=request).status_code == 409
        if reviewed:
            assert client.get(review_path).raise_for_status().json() == saved
        assert len(calls) == int(reviewed)


def test_runtime_diagnose_retains_failed_reply_review_dispatch(tmp_path):
    from personal_ai.adapters.pi.runner import WorkerError

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    calls = []

    async def review(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise WorkerError('供应商原始错误', reason='output_limit', tokens=2048, tokens_partial=True)
        return '{"verdict":"pass","findings":[]}'

    app = create_app(tmp_path, inbox, 'test-token', review, runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app, headers=AUTH) as client:
        task, session = runtime.create_submission(
            '核对输入', '核对输入', skill_scope='research', observation_scope=str(inbox),
            project_key='项目甲', system_messages=lambda _: (),
        )
        artifact = runtime.complete_reply(task, session, '待审查回复', turn_detail={})['id']
        order = f'/runtime/tasks/{task}/artifacts/{artifact}/review'
        diagnose = f'/runtime/tasks/{task}/diagnose'
        options = {'allow_model_review': True, 'one_shot': True}
        assert client.post(order, json=options).status_code == 502
        failed = client.get(diagnose).raise_for_status().json()
        failure, = failed['evidence']['reply_review_dispatch_failures']
        assert failure == {'artifact_id': artifact, 'model_call_id': 1, 'stop_reason': 'output_limit',
                           'tokens': 2048, 'tokens_partial': True}
        assert failed['status'] == failed['category'] == 'completed'
        assert '供应商原始错误' not in str(failed)
        assert 'file_review_dispatch_failures' not in failed['evidence']
        assert client.get(order).status_code == 404
        assert client.post(order, json=options).raise_for_status().json()['verdict'] == 'pass'
        assert client.get(diagnose).raise_for_status().json()['evidence']['reply_review_dispatch_failures'] == [failure]


def test_runtime_review_uses_user_request_at_each_artifact_boundary(tmp_path):
    import json

    inbox = tmp_path / 'inbox'
    weekly = tmp_path / 'weekly'
    inbox.mkdir()
    weekly.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    captured = []

    async def review(prompt):
        captured.append((prompt, json.loads(prompt.rsplit('\n', 2)[1])))
        return '{"verdict":"pass","findings":[]}'

    app = create_app(tmp_path, inbox, 'test-token', review, weekly_inbox=weekly,
                     runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app, headers=AUTH) as client:
        initial = '生成可供审阅的中文项目周报草稿。'
        followup = '只用三行核对原文的断网边界。'
        task, session = runtime.create_submission(initial, initial, skill_scope='weekly',
            observation_scope=str(weekly), project_key='项目甲', system_messages=lambda _: ())
        def submit_review(artifact):
            route = f'/runtime/tasks/{task}/artifacts/{artifact}/review?source=weekly'
            return client.post(route, json={'allow_model_review': True, 'one_shot': True})

        first = runtime.complete_reply(task, session, '初稿', turn_detail={})['id']
        assert submit_review(first).status_code == 200
        assert runtime.latest_reply_review(task) == {'artifact_id': first, 'verdict': 'pass'}
        assert runtime.append_followup(task, followup, max_turns=3) is not None
        second = runtime.complete_reply(task, session, '追问回复', turn_detail={})['id']
        assert runtime.latest_reply_review(task) is None
        assert submit_review(first).status_code == 409
        assert submit_review(second).status_code == 200

    (first_prompt, first_source), (second_prompt, second_source) = captured
    assert first_source == {'current_user_request': initial, 'prior_user_requests': []}
    assert second_source == {'current_user_request': followup, 'prior_user_requests': [initial]}
    assert followup not in first_prompt
    assert '草稿保留草稿阶段允许的内容' in first_prompt
    assert '各阶段适用的格式要求与事实准确性分别核对' in first_prompt
    assert '只核对适用于当前请求和回复的工作流要求' in second_prompt
    assert '风险使用表格' in second_prompt


@pytest.mark.parametrize('include_result', [False, True])
@pytest.mark.parametrize('text', ['', '仅在读取结果里存在的原文'])
def test_formal_review_only_sends_explicitly_selected_read_results(tmp_path, include_result, text):
    import json
    from personal_ai.domain.calls import ToolCall

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    calls = []

    async def review(prompt):
        calls.append(prompt)
        assert ('仅在读取结果里存在的原文' in prompt) == (include_result and bool(text))
        assert ('recorded_read_results' in prompt) == include_result
        return '{"verdict":"missing_evidence","findings":["仍需核对任务所需完整证据"]}'

    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', review, runtime_service=service), headers=AUTH) as client:
        task, session = runtime.create_submission('核对', '核对', skill_scope='research',
            observation_scope=str(inbox), project_key='甲', system_messages=lambda _: ())
        number = runtime.record_tool_call(task, session, ToolCall('read', 'read'), status='dispatched')
        runtime.finish_tool_call(number, status='ok',
            content=json.dumps({'status': 'ok', 'summary': text}, ensure_ascii=False))
        artifact = runtime.complete_reply(task, session, '待核验', turn_detail={})['id']
        route = f'/runtime/tasks/{task}/artifacts/{artifact}/review'
        body = {'allow_model_review': True, 'one_shot': True}
        assert client.post(route, json=body | {'read_result_ids': [True]}).status_code == 422
        assert client.post(route, json=body | {'read_result_ids': [99999]}).status_code == 409
        assert calls == []
        if include_result:
            body['read_result_ids'] = [number]
        result = client.post(route, json=body).raise_for_status().json()
        assert result['verdict'] == 'missing_evidence'
        assert len(calls) == 1
        assert not store.auto_enabled(inbox)


@pytest.mark.parametrize('mode', ['research', 'weekly', 'continued', 'inline', 'deferred', 'damaged'])
@pytest.mark.parametrize('review_evidence', ['valid', 'pass', 'missing_evidence', 'invented_quote', 'wrong_lines', 'empty_quote', 'missing', 'invalid_json'])
def test_frozen_file_review_binds_source_and_rejects_invalid_evidence(tmp_path, review_evidence, mode, monkeypatch):
    import json
    from datetime import datetime, timezone

    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.agents.executor import SKILL_INVOCATION_SEPARATOR, runtime_skill_prompt
    from personal_ai.runtime.skill_invocation import invocation_path
    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.domain.calls import ToolCall
    from personal_ai.policy import PermissionBroker, PolicyReview

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    source = tmp_path / 'source.md'
    source.write_text('尚未提交')
    delivery = tmp_path / 'delivery.md'
    calls = []
    source_hash = sha256(f'原材料读取编号 1\n{source.read_text()}'.encode()).hexdigest()
    delivery_hash = sha256('已提交'.encode()).hexdigest()
    weekly = tmp_path / 'weekly' if mode == 'weekly' else None
    if weekly is not None:
        weekly.mkdir()
    source_name = 'weekly' if weekly is not None else 'research'

    timeout_once = mode == 'weekly' and review_evidence == 'valid'

    async def review(prompt):
        calls.append(prompt)
        if timeout_once and len(calls) == 1:
            raise WorkerError('供应商原始错误不应公开', reason='provider_timeout')
        if timeout_once and len(calls) == 3:
            raise WorkerError('对照达到输出上限', reason='output_limit')
        assert '尚未提交' in prompt and '已提交' in prompt and '行动须有依据' in prompt
        assert '状态、原因、影响、执行范围和授权来源' in prompt
        assert '标题、摘要和表格中的状态也须与原材料及正文一致' in prompt
        assert '核对标题在所属章节中暗示的进度' in prompt
        assert '标题中的「未开始」需要原文支持' in prompt
        assert '完成复写不能作为正文事实通过的依据' in prompt
        assert '核对改期或延期是否有原定安排和变更依据' in prompt
        assert '若原文仍在等待决定或列出多个待选安排' in prompt
        assert '冻结规则允许依据材料推定建议优先级时' in prompt
        assert '核对「与某操作无关」「可排除某原因」这类结论是否有直接依据' in prompt
        assert '授权已转移' not in prompt
        if mode == 'weekly':
            assert '（优先级：P0）' in prompt
            assert '优先级的具体写法按本轮冻结 Skill 核对' in prompt
            assert '括号内只写优先级值' not in prompt
            assert '后续行动须对应记录中的计划或待办' in prompt
        if review_evidence == 'invalid_json':
            return '{'
        if review_evidence == 'pass':
            return json.dumps({'verdict': 'pass', 'findings': []})
        assert '每条 findings 记录同时包含 finding' in prompt
        assert 'finding_index' not in prompt
        finding = {
            'finding': '状态有误', 'kind': 'statement',
            'draft': {'source': 'draft', 'sha256': delivery_hash, 'start_line': 1, 'end_line': 1, 'quote': '已提交'},
            'basis': {'source': 'packet', 'sha256': source_hash, 'start_line': 1 if review_evidence == 'wrong_lines' else 2, 'end_line': 2,
                      'quote': '尚未提交' if review_evidence in {'valid', 'missing_evidence', 'wrong_lines'} else '凭空生成'},
        }
        if review_evidence == 'missing':
            del finding['basis']
        if review_evidence == 'empty_quote':
            finding['draft']['quote'] = ''
        if review_evidence == 'wrong_lines':
            finding['basis']['end_line'] = 1
        if review_evidence == 'valid':
            del finding['draft']['sha256']
            del finding['basis']['sha256']
        verdict = 'missing_evidence' if review_evidence == 'missing_evidence' else 'revise'
        return json.dumps({'verdict': verdict, 'findings': [finding]}, ensure_ascii=False)

    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', review, runtime_service=service,
                               weekly_inbox=weekly), headers=AUTH) as client:
        options = {'skill_scope': 'research',
                   'system_messages': lambda _: (runtime_skill_prompt('test-skill', '行动须有依据'),)}
        frozen = None
        if mode == 'weekly':
            options = {'skill_scope': 'weekly',
                       'system_messages': lambda _: (runtime_skill_prompt('test-skill', '行动须有依据。写作示例（优先级：P0）。'),)}
        elif mode not in {'research', 'continued'}:
            rules = '行动须有依据' + SKILL_INVOCATION_SEPARATOR + '核对来源。'
            digest = sha256(rules.encode()).hexdigest()
            system = (runtime_skill_prompt('test-skill', '核对交付规则'),)
            if mode == 'inline':
                preparation = (system, '核对简报' + SKILL_INVOCATION_SEPARATOR + rules, None,
                               {'digest': digest, 'body_chars': len(rules)})
            else:
                frozen = invocation_path(tmp_path, digest, content=rules.encode())
                preparation = (system, '核对简报', None, digest)
            options = {'skill_scope': 'installed', 'prepare_messages': lambda *_: preparation,
                       'skill_selection': {'version': 'test-skill', 'digest': 'package'}}
        task, session = runtime.create_submission('核对简报', '核对简报',
            skill_version='test-skill', observation_scope=str(weekly or inbox), project_key='项目甲', **options)
        broker = PermissionBroker()
        broker.authorize({'document.read', 'artifact.write'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                         read_files=[str(source)], write_roots=[str(tmp_path)])
        runtime.set_permission(task, broker)
        read_id = runtime.record_tool_call(task, session, ToolCall('read', 'read', {'path': str(source)}),
                                           status='dispatched', side_effect='none')
        runtime.finish_tool_call(read_id, status='ok', native_read_path=str(source),
                                 content=json.dumps({'summary': source.read_text(), 'status': 'ok'}))
        if mode in {'research', 'weekly'} and review_evidence == 'pass':
            other_read_id = runtime.record_tool_call(task, session, ToolCall('other-read', 'read', {'path': str(source)}),
                                                     status='dispatched', side_effect='none')
            runtime.finish_tool_call(other_read_id, status='ok', native_read_path=str(source),
                                     content=json.dumps({'summary': source.read_text(), 'status': 'ok'}))
        if mode == 'continued':
            model_call = runtime.start_model_call(task, session, 1)
            runtime.finish_model_call(model_call, status='completed', stop_reason='length', partial_text='正在核对')
            runtime.finish(task, session, 'output_limit', reason='output_limit')
            runtime.continue_output(task, model_call, max_turns=2, require_authorized=True,
                                    tool_budget_caps=(None, None))
        call = ToolCall('write', 'write', {'path': str(delivery), 'content': '已提交'})
        preview = PolicyReview(writable_roots=(tmp_path,)).review(call, ToolRegistry().get('write')).edit_preview
        write_id = runtime.record_tool_call(task, session, call, status='dispatched',
                                            side_effect='filesystem', edit_preview=preview)
        delivery.write_text('已提交')
        runtime.finish_tool_call(write_id, status='ok', side_effect='filesystem', content='写入完成')
        reply = runtime.complete_reply(task, session, '授权已转移', turn_detail={})
        file, = [a for a in runtime.artifacts(task) if a['kind'] == 'runtime_file']
        route = f'/runtime/tasks/{task}/artifacts/{file["id"]}/review?source={source_name}'
        body = {'allow_model_review': True, 'one_shot': True, 'file_review': True, 'read_result_ids': [read_id]}
        comparison_route = route + '&compare_saved=true'
        review_prefix = '--source weekly ' if source_name == 'weekly' else ''
        saved_command = f'{review_prefix}runtime-review {task} {file["id"]} --saved'
        comparison = body | {'compare_saved': True}
        assert client.post(route, json=body | {'read_result_ids': [write_id]}).status_code == 409
        assert calls == []
        source.write_text('后来修改了原路径')
        delivery.write_text('后来修改了交付路径')
        if mode == 'damaged':
            frozen.chmod(0o600)
            frozen.write_text('替换的规则')
            assert client.post(route, json=body).status_code == 409
            assert calls == []
            return
        diagnose_route = f'/runtime/tasks/{task}/diagnose'
        before = client.get(diagnose_route).raise_for_status().json()
        assert 'file_reviews_needing_attention' not in before['evidence']
        rejected = client.post(route, json=comparison)
        assert rejected.status_code == 409 and '已保存的首次文件审查' in rejected.json()['detail']
        assert calls == []
        response = client.post(route, json=body)
        assert len(calls) == 1
        expected_calls = 1
        if timeout_once:
            assert response.status_code == 504
            diagnostic = client.get(diagnose_route).raise_for_status().json()
            failure, = diagnostic['evidence']['file_review_dispatch_failures']
            assert failure['artifact_id'] == file['id']
            assert failure['stop_reason'] == 'provider_timeout' and failure['tokens'] is None
            assert failure['compare_saved'] is False
            assert '曾因等待模型服务超时而中断，尚无已保存的首审结论' in diagnostic['next_action']
            assert '供应商原始错误' not in str(diagnostic)
            assert diagnostic['status'] == diagnostic['category'] == 'completed'
            assert 'file_review_validation_failures' not in diagnostic['evidence']
            assert client.get(route).status_code == 404
            response = client.post(route, json=body)
            expected_calls = 2
            assert calls[0] == calls[1]
            recovered = client.get(diagnose_route).raise_for_status().json()
            assert recovered['evidence']['file_review_dispatch_failures'] == [failure]
        assert client.get(f'/runtime/tasks/{task}/artifacts/{reply["id"]}/review').status_code == 404
        if review_evidence in {'valid', 'pass', 'missing_evidence'}:
            assert response.status_code == 200, response.text
            assert response.json()['reviewed_kind'] == 'runtime_file'
            assert response.json()['prompt_sha256'] == sha256(calls[0].encode()).hexdigest()
            diagnosis = client.get(diagnose_route).raise_for_status().json()
            assert diagnosis['status'] == diagnosis['category'] == 'completed'
            assert diagnosis['repair_layer'] == before['repair_layer']
            assert diagnosis['rsi_ready'] is False
            if review_evidence == 'pass':
                assert response.json()['findings'] == []
                assert 'file_reviews_needing_attention' not in diagnosis['evidence']
            else:
                verdict = 'revise' if review_evidence == 'valid' else 'missing_evidence'
                assert response.json()['findings'] == ['状态有误']
                assert response.json()['evidence'][0]['finding_index'] == 0
                assert response.json()['evidence'][0]['draft']['sha256'] == delivery_hash
                assert response.json()['evidence'][0]['basis']['sha256'] == source_hash
                assert diagnosis['evidence']['file_reviews_needing_attention'] == [
                    {'artifact_id': file['id'], 'verdict': verdict},
                ]
                assert f'请用 {saved_command} 查看意见。' in diagnosis['next_action']
            assert client.get(route).json() == response.json()
            assert client.post(route, json=body).status_code == 409
            assert len(calls) == expected_calls
            if timeout_once:
                failed = client.post(route, json=comparison)
                assert failed.status_code == 502
                diagnosis = client.get(diagnose_route).raise_for_status().json()
                assert '尚无已保存的首审结论' not in diagnosis['next_action']
                _, failure = diagnosis['evidence']['file_review_dispatch_failures']
                assert failure['compare_saved'] is True and failure['stop_reason'] == 'output_limit'
                assert '同稿对照达到输出上限，已用完对照额度' in diagnosis['next_action']
                assert f'请用 {saved_command} 查看首审。' in diagnosis['next_action']
                assert client.get(comparison_route).status_code == 404
                assert client.get(route).json() == response.json()
                assert client.post(route, json=comparison).status_code == 409
                assert len(calls) == 3
            if mode in {'research', 'weekly'} and review_evidence == 'pass':
                assert client.get(comparison_route).status_code == 404
                assert client.post(route, json=comparison | {'one_shot': False}).status_code == 422
                rejected = client.post(route, json=comparison | {'read_result_ids': [other_read_id]})
                assert rejected.status_code == 409 and '首审的稿件、读取证据' in rejected.json()['detail']
                assert len(calls) == 1
                if mode == 'weekly':
                    from personal_ai.application import observation_service

                    async def unavailable_budget():
                        raise WorkerError('测试中的私有 Pi 启动信息')

                    async def insufficient_budget():
                        return ContextBudget(10, 4)

                    with monkeypatch.context() as preflight:
                        preflight.setattr(observation_service, 'PiRunner', type(review))
                        for budget, status_code in [(unavailable_budget, 502), (insufficient_budget, 409)]:
                            preflight.setattr(review, 'budget', budget, raising=False)
                            failed = client.post(route, json=comparison)
                            assert failed.status_code == status_code
                    assert len(calls) == 1 and client.get(comparison_route).status_code == 404
                    preflight_diagnosis = client.get(diagnose_route).raise_for_status().json()
                    preflight_failures = preflight_diagnosis['evidence']['file_review_preflight_failures']
                    assert [(item['artifact_id'], item['compare_saved'], item['stage'], item['reason'])
                            for item in preflight_failures] == [
                                (file['id'], True, 'model_budget', 'failed'),
                                (file['id'], True, 'context_budget', 'context_limit'),
                            ]
                    assert '测试中的私有 Pi 启动信息' not in str(preflight_diagnosis)
                    assert 'file_review_dispatch_failures' not in preflight_diagnosis['evidence']
                    from personal_ai.interfaces.http import api

                    monkeypatch.setattr(api, 'WEEKLY_FILE_REVIEW_CHECKS', '更新后的默认审查规则')
                    with store.session() as db:
                        archived = db.execute('SELECT result FROM runtime_file_reviews WHERE artifact_id=?',
                                              (file['id'],)).fetchone()[0]
                        assert json.loads(archived)['review_checks']
                        assert 'review_checks' not in response.json()
                        db.execute("UPDATE runtime_file_reviews SET result=json_set(result, '$.review_checks', ?) "
                                   "WHERE artifact_id=?", ('无法通过摘要验证的规则', file['id']))
                    assert client.post(route, json=comparison).status_code == 409
                    with store.session() as db:
                        db.execute("UPDATE runtime_file_reviews SET result=json_remove(result, '$.review_checks') "
                                   "WHERE artifact_id=?", (file['id'],))
                    assert client.post(route, json=comparison).status_code == 409
                    assert len(calls) == 1
                    with store.session() as db:
                        db.execute('UPDATE runtime_file_reviews SET result=? WHERE artifact_id=?',
                                   (archived, file['id']))
                    render_prompt = observation_service.review_prompt
                    monkeypatch.setattr(observation_service, 'review_prompt',
                                        lambda *args, **kwargs: render_prompt(*args, **kwargs) + '\n核对标题范围。')
                else:
                    review_evidence = 'valid'
                compared = client.post(route, json=comparison).raise_for_status().json()
                expected_verdict = 'pass' if mode == 'weekly' else 'revise'
                assert compared['verdict'] == expected_verdict and compared['baseline_verdict'] == 'pass'
                assert compared['evidence_sha256'] == response.json()['evidence_sha256']
                assert compared['baseline_prompt_sha256'] == response.json()['prompt_sha256']
                assert client.get(comparison_route).json() == compared
                if mode == 'weekly':
                    assert client.get(comparison_route.replace('source=weekly', 'source=research')).status_code == 404
                assert client.get(route).json() == response.json()
                assert client.post(route, json=comparison).status_code == 409
                assert len(calls) == 2 and (calls[0] == calls[1]) == (mode == 'research')
                diagnosis = client.get(diagnose_route).raise_for_status().json()
                assert 'file_reviews_needing_attention' not in diagnosis['evidence']
                verdicts = {'artifact_id': file['id'], 'baseline_verdict': 'pass',
                            'comparison_verdict': expected_verdict}
                assert diagnosis['evidence']['file_review_comparisons'] == [
                    verdicts | {'same_prompt': mode == 'research'},
                ]
                if mode == 'research':
                    assert diagnosis['evidence']['file_review_disagreements'] == [verdicts]
                else:
                    assert 'file_review_disagreements' not in diagnosis['evidence']
                    assert '使用了不同的审查提示' in diagnosis['next_action']
                assert f'请用 {saved_command} 和 {saved_command} --compare-saved' in diagnosis['next_action']
                if mode == 'weekly':
                    # 模拟旧档案没有首审提示摘要，仍可读取原对照结论。
                    with store.session() as db:
                        db.execute("""UPDATE runtime_file_reviews SET result=json_remove(result, '$.prompt_sha256')
                                      WHERE artifact_id=?""", (file['id'],))
                    legacy = client.get(diagnose_route).raise_for_status().json()
                    assert legacy['evidence']['file_review_comparisons'] == [verdicts | {'same_prompt': None}]

        else:
            assert response.status_code == 502, response.text
            detail = response.json()['detail']
            assert f'--source {source_name} runtime-diagnose {task}' in detail
            assert (f'--source {source_name} runtime-review {task} {file["id"]} '
                    f'--file --allow-model-review --one-shot --read-result {read_id}') in detail
            assert client.get(route).status_code == 404
            diagnosis = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
            failure, = diagnosis['evidence']['file_review_validation_failures']
            assert failure['artifact_id'] == file['id'] and failure['session_id'] == session
            frozen_source_hash = sha256('尚未提交'.encode()).hexdigest()
            assert failure['read_results'] == [{'tool_record_id': read_id, 'sha256': frozen_source_hash}]
            assert failure['file_sha256'] == delivery_hash
            assert failure['prompt_sha256'] == sha256(calls[0].encode()).hexdigest()
            if review_evidence == 'invalid_json':
                assert failure['error_types'] == ['json_invalid']
                assert failure['evidence_issues'] == []
                review_evidence = 'valid'
                recovered = client.post(route, json=body).raise_for_status().json()
                assert recovered == client.get(route).json()
                assert recovered['read_results'] == failure['read_results']
                assert recovered['file_sha256'] == failure['file_sha256']
                assert len(calls) == 2 and calls[0] == calls[1]
                after_retry = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
                assert after_retry['evidence']['file_review_validation_failures'] == [failure]
                if mode == 'research':
                    review_evidence = 'invalid_json'
                    rejected = client.post(route, json=comparison)
                    assert rejected.status_code == 502 and '本次对照的校验记录' in rejected.json()['detail']
                    assert client.get(comparison_route).status_code == 404
                    assert client.get(route).json() == recovered
                    rejected = client.post(route, json=comparison)
                    assert rejected.status_code == 409 and '额度已用完' in rejected.json()['detail']
                    assert len(calls) == 3 and calls[1] == calls[2]
                    after = client.get(diagnose_route).raise_for_status().json()
                    original_failure, comparison_failure = after['evidence']['file_review_validation_failures']
                    assert original_failure == failure
                    assert comparison_failure['compare_saved'] is True
                    assert comparison_failure['error_types'] == ['json_invalid']
                    assert after['evidence']['file_reviews_needing_attention'] == [
                        {'artifact_id': file['id'], 'verdict': 'revise'},
                    ]
            elif review_evidence == 'missing':
                assert failure['error_types'] == ['missing']
                assert failure['evidence_issues'] == []
                if mode == 'research':
                    # 历史独立审查格式曾允许单独返回意见和证据数组。
                    runtime.event(task, session, 'artifact_file_review_invalid', {
                        'artifact_id': file['id'], 'evidence_issues': [
                            {'type': 'review_evidence_coverage', 'findings_count': 1, 'evidence_count': 0,
                             'missing_indices': [0], 'duplicate_indices': [], 'unexpected_indices': []}],
                    })
                    historical = client.get(f'/runtime/tasks/{task}/diagnose').raise_for_status().json()
                    text = '1 条意见对应 0 条证据，缺少第 1 条意见的证据'
                    assert historical['evidence']['file_review_validation_failures'][-1]['coverage_summary'] == text
                    assert text in historical['next_action']
            else:
                issue, = failure['evidence_issues']
                assert failure['error_types'] == ['review_evidence_quote']
                if review_evidence == 'wrong_lines':
                    assert issue['quote_status'] == 'wrong_lines'
                    assert (issue['matched_start_line'], issue['matched_end_line']) == (2, 2)
                    assert f'文件产物 {file["id"]} 的独立审查引文行号不符' in diagnosis['next_action']
                    assert '第 1 至 1 行' in diagnosis['next_action']
                    assert '第 2 至 2 行' in diagnosis['next_action']
                    review_evidence = 'valid'
                    client.post(route, json=body).raise_for_status()
                    recovered = client.get(diagnose_route).raise_for_status().json()
                    assert '独立审查引文行号不符' not in recovered['next_action']
                    assert recovered['evidence']['file_review_validation_failures'] == [failure]
                elif review_evidence == 'empty_quote':
                    assert issue['quote_status'] == 'empty'
                    assert f'文件产物 {file["id"]} 的独立审查引文为空' in diagnosis['next_action']
                    assert '稿件申报第 1 至 1 行' in diagnosis['next_action']
                    review_evidence = 'valid'
                    client.post(route, json=body).raise_for_status()
                    recovered = client.get(diagnose_route).raise_for_status().json()
                    assert '独立审查引文为空' not in recovered['next_action']
                    assert recovered['evidence']['file_review_validation_failures'] == [failure]
                else:
                    assert issue['quote_status'] == 'not_in_document'
                    notice = f'文件产物 {file["id"]} 的独立审查引文在冻结文档中找不到'
                    assert notice in diagnosis['next_action']
                    assert '送审材料申报第 2 至 2 行' in diagnosis['next_action']
                    assert '凭空生成' not in diagnosis['next_action']
                    review_evidence = 'valid'
                    client.post(route, json=body).raise_for_status()
                    recovered = client.get(diagnose_route).raise_for_status().json()
                    assert notice not in recovered['next_action']
                    assert recovered['evidence']['file_review_validation_failures'] == [failure]
                    if mode == 'research':
                        review_evidence = 'invented_quote'
                        assert client.post(route, json=comparison).status_code == 502
                        rejected = client.get(diagnose_route).raise_for_status().json()
                        assert notice not in rejected['next_action']
                        assert rejected['evidence']['file_review_validation_failures'][-1]['compare_saved'] is True
            assert '凭空生成' not in json.dumps(failure, ensure_ascii=False)
            assert diagnosis['status'] == 'completed'


def test_installed_reply_review_explains_scope_without_dispatch(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('核对简报', '核对简报', skill_scope='installed',
        observation_scope=str(inbox), project_key='项目甲', system_messages=lambda _: ())
    artifact = runtime.complete_reply(task, session, '已完成回复', turn_detail={})['id']

    async def review(prompt):
        pytest.fail('回复审查不应派发模型')

    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', review, runtime_service=service), headers=AUTH) as client:
        before = runtime.events(task), runtime.call_trace(task)
        options = {'allow_model_review': True, 'one_shot': True}
        path = f'/runtime/tasks/{task}/artifacts'
        denied = client.post(f'{path}/{artifact}/review', json=options)
        assert denied.status_code == 409
        assert 'installed' in denied.json()['detail'] and '--file' in denied.json()['detail']
        unknown = client.post(f'{path}/{artifact + 1}/review', json=options)
        assert unknown.status_code == 409
        assert unknown.json()['detail'] == '当前项目没有这份可审查的观察产物'
        assert (runtime.events(task), runtime.call_trace(task)) == before
