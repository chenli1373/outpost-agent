from hashlib import sha256
import json

import pytest

from personal_ai.persistence.database import StateConflict, Store
from personal_ai.runtime import RuntimeStore
from personal_ai.skills.library import SkillLibrary
from personal_ai.skills.package_revision import PackageCandidates


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / 'tickets.sqlite3')
    store.set_auto(tmp_path / 'inbox', True, daily_limit=10)
    library = SkillLibrary(store)
    source = tmp_path / 'skill'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 导读\n写成长段。\n')
    (source / 'references').mkdir()
    (source / 'references' / 'example.md').write_text('# 示例\n写成长段。\n')
    item = library.install_local(source, personal=True)
    rules = tmp_path / 'rules.md'
    rules.write_text('讲解必须对应源码。')
    item = library.attach_acceptance_rules(item['version'], rules)
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('解释项目', '解释项目', system_messages=lambda _: (),
        mode='interactive', skill_scope='installed', skill_version=item['version'],
        project_key='项目甲', observation_scope=str(tmp_path / 'inbox'),
        skill_trial={'version': item['version'], 'digest': item['digest'],
                     'rules_digest': item['acceptance_rules']['digest'], 'criteria': '解释项目'})
    call = runtime.start_model_call(task, session, 1)
    artifact = runtime.finish_model_call(call, status='completed', final_text='一大段源码讲解。')
    candidates = PackageCandidates(library)
    args = dict(task_id=task, artifact_id=artifact['id'], project_key='项目甲', feedback='按主题分点。',
                editable_paths=['SKILL.md', 'references/example.md'],
                validation_plan={'verdict': 'pass', 'findings': [], 'validation_cases': [
                    {'name': '清晰导读', 'condition': '分点讲解', 'delivery': '正式稿',
                     'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '按主题分点。'}]}]})
    return library, runtime, candidates, item, args


def proposal(replacement='按主题分点。'):
    return json.dumps({'patches': [
        {'path': path, 'original': '写成长段。', 'replacement': replacement}
        for path in ('SKILL.md', 'references/example.md')]}, ensure_ascii=False)



def passing_review(prompt):
    # 工程夹具模拟独立审查的结构化响应，不作为真实语义审查证据。
    plan = json.loads(prompt.rsplit('\n', 1)[1])['validation_plan']
    return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [],
                      'semantic_only_cases': [
                          {'name': case['name'], 'reason': '测试夹具：需结合全文核对语义质量。'}
                          for case in plan['validation_cases']
                          if not any(case.get(key) for key in ('sections', 'section_checks', 'text_checks'))
                      ]}, ensure_ascii=False)


def test_frozen_inputs_and_complete_candidate_survive_restart_without_publication(setup):
    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args)
    assert candidates.prepare(runtime, **args) == number
    before = library.detail(item['version'])
    baseline = candidates.baseline(number)
    assert baseline['inputs']['origin']['content'] == '一大段源码讲解。'
    assert baseline['inputs']['rules'] == '讲解必须对应源码。'
    assert baseline['inputs']['validation_plan']['verdict'] == 'pass'
    digest = candidates.save(number, proposal())
    assert candidates.save(number, proposal()) == digest
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    package = restarted.candidate(number)
    assert package.digest == digest != item['digest']
    assert all('按主题分点。' in file.content.decode() for file in package.files)
    assert library.detail(item['version']) == before
    assert len(library.list()) == 1
    assert library.bindings('项目甲') == []
    assert '写成长段。' in restarted.baseline(number)['package'].document.markdown


@pytest.fixture
def reviewed_file(setup, tmp_path):
    from datetime import datetime, timezone

    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.domain.calls import ToolCall
    from personal_ai.policy import PermissionBroker, PolicyReview

    library, runtime, _, _, args = setup
    reply = runtime.read_artifact(args['task_id'], args['artifact_id'])
    delivery = tmp_path / 'delivery.md'
    content = '一大段源码讲解。'
    broker = PermissionBroker()
    broker.authorize({'artifact.write'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                     write_roots=[str(tmp_path)])
    runtime.set_permission(args['task_id'], broker)
    call = ToolCall('write', 'write', {'path': str(delivery), 'content': content})
    preview = PolicyReview(writable_roots=(tmp_path,)).review(call, ToolRegistry().get('write')).edit_preview
    write_id = runtime.record_tool_call(args['task_id'], reply['session_id'], call, status='dispatched',
                                        side_effect='filesystem', edit_preview=preview)
    delivery.write_text(content)
    runtime.finish_tool_call(write_id, status='ok', side_effect='filesystem', content='写入完成')
    artifact, = [a for a in runtime.artifacts(args['task_id']) if a['kind'] == 'runtime_file']
    review = {'verdict': 'revise', 'findings': ['长段落没有按主题分点。'],
              'file_sha256': sha256(content.encode()).hexdigest(), 'evidence_sha256': {'draft': sha256(content.encode()).hexdigest()}}
    # 工程夹具直接写入独立审查结果。审查生成和引文核对由对应入口测试覆盖。
    with library.store.session() as db:
        db.execute('INSERT INTO runtime_file_reviews VALUES (?,?)', (artifact['id'], json.dumps(review)))
    return args | {'artifact_id': artifact['id']}, review


@pytest.mark.parametrize('include', [False, True])
def test_file_review_opt_in_is_frozen_and_reaches_candidate_after_restart(setup, reviewed_file, include):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate

    library, runtime, candidates, _, _ = setup
    args, review = reviewed_file
    number = candidates.prepare(runtime, **args, include_file_review=include)
    assert candidates.prepare(runtime, **args, include_file_review=include) == number
    with pytest.raises(StateConflict, match='文件审查证据已冻结'):
        candidates.prepare(runtime, **args, include_file_review=not include)
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.baseline(number)['inputs']['origin'].get('file_review') == (review if include else None)
    summary = {key: value for key, value in review.items() if key != 'findings'}
    assert restarted.status(number).get('origin_file_review') == (summary if include else None)

    async def runner(prompt):
        evidence = json.loads(prompt.rsplit('\n', 1)[1])['evidence']
        assert evidence['runtime_diagnostic'].get('file_review') == (review if include else None)
        assert evidence['validation_plan'] == restarted.baseline(number)['inputs']['validation_plan']
        assert ('仅用它定位用户反馈对应的偏差' in prompt) is include
        return proposal()

    asyncio.run(generate_package_candidate(restarted, number, runner=runner, model_id='fixture',
                                          call_limit=1, authorize=lambda db: None))


@pytest.mark.parametrize('defect, reason', [
    ('wrong_artifact', '请选择有独立审查记录的冻结文件'),
    ('missing', '没有已保存的独立审查'),
    ('digest', '与交付文件摘要不匹配'),
])
def test_file_review_opt_in_rejects_wrong_evidence(setup, reviewed_file, defect, reason):
    library, runtime, candidates, _, reply_args = setup
    args, review = reviewed_file
    with library.store.session() as db:
        if defect == 'missing':
            db.execute('DELETE FROM runtime_file_reviews WHERE artifact_id=?', (args['artifact_id'],))
        elif defect == 'digest':
            review['file_sha256'] = '0' * 64
            db.execute('UPDATE runtime_file_reviews SET result=? WHERE artifact_id=?',
                       (json.dumps(review), args['artifact_id']))
        else:
            args = reply_args
    with pytest.raises(StateConflict, match=reason):
        candidates.prepare(runtime, **args, include_file_review=True)


def test_saved_candidate_cannot_be_overwritten(setup):
    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    digest = candidates.save(number, proposal())
    with pytest.raises(StateConflict, match='不能覆盖'):
        candidates.save(number, proposal('按主题写短句。'))
    assert candidates.candidate(number).digest == digest


def test_failed_patch_does_not_save_partial_candidate(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    patches = json.loads(proposal())
    patches['patches'][1]['original'] = '不存在的文字'
    with pytest.raises(StateConflict, match='精确匹配'):
        candidates.save(number, json.dumps(patches))
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidate_files').fetchone()[0] == 0
    with pytest.raises(StateConflict, match='尚未生成'):
        candidates.candidate(number)


@pytest.mark.parametrize('change', ['uninstall', 'rules', 'binding'])
def test_changed_baseline_blocks_candidate_save(setup, change):
    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args)
    if change == 'uninstall':
        library.uninstall(item['version'])
    else:
        with library.store.session() as db:
            if change == 'rules':
                db.execute('UPDATE skill_acceptance_rules SET content=? WHERE version=?',
                           (b'changed', item['version']))
            else:
                db.execute('INSERT INTO installed_skill_bindings VALUES (?,?,?)',
                           (sha256('项目甲'.encode()).hexdigest(), item['skill_id'], item['version']))
    with pytest.raises(StateConflict):
        candidates.save(number, proposal())


@pytest.mark.parametrize('change', ['project', 'rules_grant', 'category', 'plan', 'model_call'])
def test_unqualified_origin_or_plan_cannot_prepare_candidate(setup, change):
    library, runtime, candidates, item, args = setup
    if change == 'project':
        args['project_key'] = '其他项目'
    elif change == 'plan':
        args['validation_plan']['validation_cases'][0]['sources'][0]['quote'] = '不属于反馈的要求'
    else:
        with library.store.session() as db:
            if change == 'rules_grant':
                db.execute("DELETE FROM runtime_events WHERE type='skill_trial_authorized'")
            elif change == 'model_call':
                db.execute("UPDATE runtime_model_calls SET status='failed'")
            else:
                db.execute("UPDATE skill_identities SET category='external' WHERE id=?", (item['skill_id'],))
    with pytest.raises(StateConflict):
        candidates.prepare(runtime, **args)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 0


def test_frozen_plan_cannot_be_replaced_by_a_clarification(setup):
    library, runtime, candidates, _, args = setup
    args['validation_plan'] = {'verdict': 'clarify', 'findings': ['请明确范围'], 'validation_cases': []}
    with pytest.raises(StateConflict, match='尚待澄清'):
        candidates.prepare(runtime, **args)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 0


@pytest.mark.parametrize('change', ['content', 'missing_file'])
def test_saved_candidate_integrity_is_checked_after_restart(setup, change):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.save(number, proposal())
    with library.store.session() as db:
        if change == 'content':
            db.execute("UPDATE skill_package_candidate_files SET content=? WHERE candidate=? AND path='SKILL.md'",
                       (b'changed', number))
        else:
            db.execute("DELETE FROM skill_package_candidate_files WHERE candidate=? AND path='SKILL.md'", (number,))
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    with pytest.raises(StateConflict, match='摘要|清单'):
        restarted.candidate(number)


@pytest.mark.parametrize('guidance_version', list(range(10)))
def test_model_generation_is_metered_and_completed_reply_reused_after_interruption(setup, monkeypatch, guidance_version):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    assert candidates.baseline(number)['inputs']['revision_guidance_version'] == 9
    if guidance_version < 9:
        with library.store.session() as db:
            inputs = candidates.baseline(number)['inputs']
            if guidance_version:
                inputs['revision_guidance_version'] = guidance_version
            else:
                del inputs['revision_guidance_version']
            db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    frozen_inputs = candidates.baseline(number)['inputs']
    assert candidates.prepare(runtime, **args) == number
    assert candidates.baseline(number)['inputs'] == frozen_inputs
    calls = []

    async def runner(prompt):
        assert ('定位缺失、冲突或不明确的适用条件' in prompt) == (guidance_version >= 1)
        assert ('限制词的原文依据' in prompt) == (guidance_version >= 9)
        assert ('不添加省略条件' in prompt) == (guidance_version >= 8)
        assert ('示范固定部分的准确写法' in prompt) == (guidance_version >= 7)
        assert ('逐一对照冻结验收场景' in prompt) == (guidance_version >= 2)
        assert ('reflection' in prompt) == (guidance_version >= 5)
        assert ('写明识别条件及转换步骤' in prompt) == (guidance_version >= 4)
        assert '逐项处理最新退回的具体缺口' not in prompt
        assert '输出范围和停止条件' not in prompt
        calls.append(prompt)
        return proposal()

    original_save = candidates.save

    def interrupted(*args, **kwargs):
        raise RuntimeError('模拟回包保存后进程退出')

    monkeypatch.setattr(candidates, 'save', interrupted)
    kwargs = dict(runner=runner, model_id='fixture', call_limit=3, authorize=lambda db: None)
    with pytest.raises(RuntimeError, match='模拟回包保存后进程退出'):
        asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    monkeypatch.setattr(candidates, 'save', original_save)
    result = asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert len(calls) == 1
    assert result.digest == candidates.candidate(number).digest
    asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert len(calls) == 1
    with library.store.session() as db:
        usage = library.store.dispatch_budget(db, 'skill_package_revision', number, 'validation', 3)
        assert usage == {'used': 1, 'limit': 3}
        assert db.execute("SELECT stop_reason FROM model_calls WHERE kind='skill_package_revision'").fetchone()[0] == 'completed'


def test_bad_model_patch_is_repaired_with_cumulative_budget(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '{}' if len(prompts) == 1 else proposal()

    asyncio.run(generate_package_candidate(candidates, number, runner=runner, model_id='fixture',
                                          call_limit=3, authorize=lambda db: None))
    assert len(prompts) == 2
    assert '包候选格式无效' in prompts[1]
    with library.store.session() as db:
        assert library.store.dispatch_budget(db, 'skill_package_revision', number, 'validation', 3)['used'] == 2


def test_exhausted_budget_and_bad_patch_rounds_are_not_reset_on_resume(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    from personal_ai.persistence.database import DispatchBudgetReached

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return '{}'

    kwargs = dict(runner=runner, model_id='fixture', call_limit=1, authorize=lambda db: None)
    for _ in range(2):
        with pytest.raises(DispatchBudgetReached):
            asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert len(calls) == 1
    with pytest.raises(StateConflict, match='冻结模型或派发额度'):
        asyncio.run(generate_package_candidate(candidates, number, **(kwargs | {'call_limit': 3})))
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidate_calls').fetchone()[0] == 1


def test_unknown_model_outcome_is_not_replayed(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate

    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        raise asyncio.CancelledError()

    kwargs = dict(runner=runner, model_id='fixture', call_limit=3, authorize=lambda db: None)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    with pytest.raises(StateConflict, match='不能自动重放'):
        asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert len(calls) == 1


def test_authorization_revoked_during_generation_prevents_candidate_save(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    allowed = True

    def authorize(db):
        if not allowed:
            raise StateConflict('已撤权')

    async def runner(prompt):
        nonlocal allowed
        allowed = False
        return proposal()

    with pytest.raises(StateConflict, match='已撤权'):
        asyncio.run(generate_package_candidate(candidates, number, runner=runner, model_id='fixture',
                                              call_limit=3, authorize=authorize))
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidate_files').fetchone()[0] == 0
        assert db.execute('SELECT response FROM skill_package_candidate_calls').fetchone()[0] is not None


def test_concurrent_generators_do_not_dispatch_same_round_twice(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate

    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)

    async def exercise():
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = []

        async def runner(prompt):
            calls.append(prompt)
            started.set()
            await finish.wait()
            return proposal()

        kwargs = dict(runner=runner, model_id='fixture', call_limit=3, authorize=lambda db: None)
        first = asyncio.create_task(generate_package_candidate(candidates, number, **kwargs))
        await asyncio.wait_for(started.wait(), 2)
        try:
            with pytest.raises(StateConflict, match='不能自动重放'):
                await generate_package_candidate(candidates, number, **kwargs)
        finally:
            finish.set()
            await first
        assert len(calls) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize('identical, expected', [(True, 2), (False, 3)])
def test_failed_rounds_remain_exhausted_after_resume(setup, identical, expected):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    from personal_ai.agents.experience import SkillPatchError

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return '{}' if identical else json.dumps({'bad':len(calls)})

    kwargs = dict(runner=runner, model_id='fixture', call_limit=8, authorize=lambda db: None)
    for _ in range(2):
        with pytest.raises(SkillPatchError):
            asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert len(calls) == expected
    assert library.store.automatic_usage()['used'] == expected


def test_daily_budget_rejection_does_not_leave_unknown_dispatch_record(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    from personal_ai.persistence.database import DispatchBudgetReached

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        db.execute("UPDATE settings SET value='0' WHERE key='auto_daily_limit'")
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return proposal()

    kwargs = dict(runner=runner, model_id='fixture', call_limit=3, authorize=lambda db: None)
    with pytest.raises(DispatchBudgetReached):
        asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert calls == []
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidate_calls').fetchone()[0] == 0
        db.execute("UPDATE settings SET value='10' WHERE key='auto_daily_limit'")
    asyncio.run(generate_package_candidate(candidates, number, **kwargs))
    assert len(calls) == 1


@pytest.mark.parametrize('presentation_only', [False, True])
@pytest.mark.parametrize('verdict,findings', [('pass', []), ('revise', ['参考文件仍有冲突']), ('clarify', ['请明确适用条件'])])
def test_independent_package_review_is_saved_without_publishing(setup, verdict, findings, presentation_only):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate, review_package_candidate

    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args, presentation_only=presentation_only)
    prompts = []

    async def writer(prompt):
        assert ('仅调整标题、列表、表格' in prompt) is presentation_only
        return proposal()

    async def reviewer(prompt):
        prompts.append(prompt)
        return json.dumps({'verdict': verdict, 'findings': findings, 'validation_cases': [],
                           'semantic_only_cases': [{'name': '清晰导读', 'reason': '需结合源码判断讲解质量。'}]
                           if verdict == 'pass' else []}, ensure_ascii=False)

    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='writer',
                                          call_limit=4, authorize=lambda db: None))
    before = library.detail(item['version'])
    kwargs = dict(runner=reviewer, model_id='reviewer', authorize=lambda db: None)
    result = asyncio.run(review_package_candidate(candidates, number, **kwargs))
    assert result['verdict'] == verdict
    assert json.loads(prompts[0].rsplit('\n', 1)[1]).get('presentation_only', False) is presentation_only
    if presentation_only:
        assert '改变专业判断' in prompts[0]
        assert '范围声明不等于发布授权' in prompts[0]
    assert 'references/example.md' in prompts[0]
    assert '同一场景同时生效' in prompts[0]
    assert '事实依据及工具操作由对照样稿和执行记录验证' in prompts[0]
    assert '讲解必须对应源码。' in prompts[0]
    assert '一大段源码讲解。' not in prompts[0]  # 诊断产物不作为审查规则来源。
    assert asyncio.run(review_package_candidate(candidates, number, **kwargs)) == result
    assert len(prompts) == 1
    assert library.detail(item['version']) == before
    with library.store.session() as db:
        row = db.execute('SELECT * FROM skill_package_candidate_reviews').fetchone()
        assert row['digest'] == candidates.candidate(number).digest
        assert row['rules_digest'] == item['acceptance_rules']['digest']
        assert library.store.dispatch_budget(db, 'skill_package_revision', number, 'validation', 4)['used'] == 2


def test_structured_package_review_archives_candidate_and_preserves_raw_findings(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate, review_package_candidate

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    raw = json.dumps({'verdict': 'revise', 'findings': [
        {'file': 'SKILL.md', 'issue': '恢复仍适用的固定措辞。'},
    ]}, ensure_ascii=False)

    async def writer(prompt):
        return proposal()

    async def reviewer(prompt):
        return raw

    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='writer',
                                          call_limit=2, authorize=lambda db: None))
    result = asyncio.run(review_package_candidate(candidates, number, runner=reviewer, model_id='reviewer',
                                                 authorize=lambda db: None))
    assert result['verdict'] == 'revise'
    assert result['findings'] == ['SKILL.md：恢复仍适用的固定措辞。']
    candidates.retire_rejected_candidate(number, authorize=lambda db: None)
    assert candidates.repair_history(number)[0]['review'] == result
    with library.store.session() as db:
        saved = db.execute("SELECT response FROM skill_package_candidate_calls WHERE stage='consistency:1'").fetchone()
    assert saved['response'] == raw
    assert library.store.automatic_usage()['used'] == 2


@pytest.mark.parametrize('review_prompt_version', list(range(1, 7)))
def test_review_format_retry_reuses_original_budget_and_keeps_frozen_plan(setup, review_prompt_version):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate, review_package_candidate

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    inputs = candidates.baseline(number)['inputs']
    assert inputs['review_prompt_version'] == 6
    assert inputs['plan_prompt_version'] == 9
    if review_prompt_version < 6:
        inputs['review_prompt_version'] = review_prompt_version
        with library.store.session() as db:
            db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    prompts = []

    async def writer(prompt):
        return proposal()

    async def reviewer(prompt):
        assert ('不自行转换' in prompt) == (review_prompt_version >= 6)
        assert ('检查覆盖三项' in prompt) is (review_prompt_version >= 5)
        assert ('把样本结论当成默认值' in prompt) is (review_prompt_version >= 2)
        assert ('包括已经填写部分机械断言的场景' in prompt) is (review_prompt_version >= 3)
        prompts.append(prompt)
        return '{}' if len(prompts) == 1 else passing_review(prompt)

    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='writer',
                                          call_limit=3, authorize=lambda db: None))
    result = asyncio.run(review_package_candidate(candidates, number, runner=reviewer, model_id='reviewer',
                                                 authorize=lambda db: None))
    assert result['verdict'] == 'pass'
    assert len(prompts) == 2 and 'format_error' in prompts[1]
    assert candidates.baseline(number)['inputs']['validation_plan']['validation_cases'][0]['name'] == '清晰导读'
    assert library.store.automatic_usage()['used'] == 3


def test_review_cannot_reset_budget_or_switch_model(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate, review_package_candidate
    from personal_ai.persistence.database import DispatchBudgetReached

    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)

    async def writer(prompt):
        return proposal()

    async def forbidden(prompt):
        raise AssertionError('审查超预算仍被派发')

    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='writer',
                                          call_limit=1, authorize=lambda db: None))
    with pytest.raises(DispatchBudgetReached):
        asyncio.run(review_package_candidate(candidates, number, runner=forbidden, model_id='reviewer',
                                             authorize=lambda db: None))
    with pytest.raises(StateConflict, match='模型已冻结'):
        asyncio.run(review_package_candidate(candidates, number, runner=forbidden, model_id='new-reviewer',
                                             authorize=lambda db: None))


def test_model_plans_before_generation_and_review_with_one_shared_budget(setup):
    import asyncio
    from personal_ai.application.package_revision_service import (
        plan_package_candidate, generate_package_candidate, review_package_candidate)

    library, runtime, candidates, _, args = setup
    args.pop('validation_plan')
    number = candidates.prepare(runtime, **args)
    stages = []

    async def planner(prompt):
        stages.append('plan')
        assert '继续遵守已批准的完整周报布局' not in prompt
        assert '一大段源码讲解。' not in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
            {'name': '清晰导读', 'condition': '分点讲解', 'delivery': '正式稿', 'sources': ['R1']}]})

    async def writer(prompt):
        stages.append('candidate')
        assert '清晰导读' in prompt
        return proposal()

    async def reviewer(prompt):
        stages.append('review')
        return passing_review(prompt)

    writer_args = dict(runner=writer, model_id='writer', call_limit=3, authorize=lambda db: None)
    with pytest.raises(StateConflict, match='先冻结'):
        asyncio.run(generate_package_candidate(candidates, number, **writer_args))
    plan_args = dict(runner=planner, model_id='planner', candidate_model_id='writer', call_limit=3,
                     authorize=lambda db: None)
    plan = asyncio.run(plan_package_candidate(candidates, number, **plan_args))
    assert candidates.prepare(runtime, **args) == number
    assert asyncio.run(plan_package_candidate(candidates, number, **plan_args)) == plan
    asyncio.run(generate_package_candidate(candidates, number, **writer_args))
    asyncio.run(review_package_candidate(candidates, number, runner=reviewer, model_id='reviewer',
                                         authorize=lambda db: None))
    assert stages == ['plan', 'candidate', 'review']
    assert library.store.automatic_usage()['used'] == 3
    assert plan['validation_cases'][0]['sources'][0]['quote'] == '按主题分点。'


def test_plan_cannot_be_changed_or_bypassed_using_duplicate_request(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    plan = json.loads(json.dumps(args['validation_plan']))
    plan['validation_cases'][0]['condition'] = '未经批准的新含义'
    with pytest.raises(StateConflict, match='已冻结'):
        candidates.freeze_plan(number, plan, authorize=lambda db: None)
    args['validation_plan'] = plan
    with pytest.raises(StateConflict, match='已冻结'):
        candidates.prepare(runtime, **args)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 1


def test_missing_plan_prevents_direct_candidate_save(setup):
    _, runtime, candidates, _, args = setup
    args.pop('validation_plan')
    number = candidates.prepare(runtime, **args)
    with pytest.raises(StateConflict, match='先冻结'):
        candidates.save(number, proposal())


def test_clarification_in_plan_does_not_generate_candidate(setup):
    import asyncio
    from personal_ai.application.package_revision_service import plan_package_candidate
    from personal_ai.agents.experience import SkillClarificationRequired

    library, runtime, candidates, _, args = setup
    args.pop('validation_plan')
    number = candidates.prepare(runtime, **args)
    calls = []

    async def planner(prompt):
        calls.append(prompt)
        return '{"verdict":"clarify","findings":["请明确例外条件"],"validation_cases":[]}'

    kwargs = dict(runner=planner, model_id='planner', call_limit=3, authorize=lambda db: None)
    for _ in range(2):
        with pytest.raises(SkillClarificationRequired):
            asyncio.run(plan_package_candidate(candidates, number, **kwargs))
    assert len(calls) == 1
    assert candidates.baseline(number)['inputs']['validation_plan'] is None
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidate_files').fetchone()[0] == 0


def test_completed_plan_reply_recovers_without_new_model_call(setup, monkeypatch):
    import asyncio
    from personal_ai.application.package_revision_service import plan_package_candidate

    _, runtime, candidates, _, args = setup
    args.pop('validation_plan')
    number = candidates.prepare(runtime, **args)
    calls = []

    async def planner(prompt):
        calls.append(prompt)
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
            {'name': '清晰导读', 'condition': '分点讲解', 'delivery': '正式稿', 'sources': ['R1']}]})

    original = candidates.freeze_plan

    def interrupted(*args, **kwargs):
        raise RuntimeError('规划回包保存后退出')

    monkeypatch.setattr(candidates, 'freeze_plan', interrupted)
    kwargs = dict(runner=planner, model_id='planner', call_limit=3, authorize=lambda db: None)
    with pytest.raises(RuntimeError, match='规划回包保存后退出'):
        asyncio.run(plan_package_candidate(candidates, number, **kwargs))
    monkeypatch.setattr(candidates, 'freeze_plan', original)
    assert asyncio.run(plan_package_candidate(candidates, number, **kwargs))['verdict'] == 'pass'
    assert len(calls) == 1


@pytest.mark.parametrize('presentation_only', [False, True])
def test_formal_feedback_api_freezes_request_without_model_dispatch(setup, tmp_path, presentation_only):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService

    library, runtime, candidates, _, args = setup
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    route = f"/runtime/tasks/{args['task_id']}/skill-revisions"
    body = {key: args[key] for key in ('artifact_id', 'project_key', 'feedback')}
    body['presentation_only'] = presentation_only
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(app) as client:
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=auth, json=body | {'validation_plan': args['validation_plan']}).status_code == 422
        assert client.post(route, headers=auth, json=body | {'editable_paths': ['../SKILL.md']}).status_code == 409
        item = client.post(route, headers=auth, json=body).raise_for_status().json()
        assert item['status'] == 'prepared' and item['published'] is False
        assert item['editable_paths'] == ['SKILL.md']
        assert item['presentation_only'] is presentation_only
        assert client.post(route, headers=auth, json=body | {'presentation_only': not presentation_only}).status_code == 409
        assert 'origin' not in item and 'feedback' not in item
        assert client.post(route, headers=auth, json=body).json()['id'] == item['id']
        assert client.get(route, headers=auth).json() == [item]
        assert client.get(f"/skill-library/revisions/{item['id']}", headers=auth).json() == item
        with library.store.session() as db:
            assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0
        assert candidates.baseline(item['id'])['inputs']['validation_plan'] is None


@pytest.mark.parametrize('plan_only', [False, True])
def test_formal_run_api_schedules_authorized_revision_and_never_publishes(setup, tmp_path, replay_sources, plan_only):
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService

    library, runtime, candidates, item, args = setup
    args.pop('validation_plan')
    number = candidates.prepare(runtime, **args)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    stages = []

    async def runner(prompt):
        if '验收规划 Agent' in prompt:
            stages.append('plan')
            return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '清晰导读', 'condition': '分点讲解', 'delivery': '正式稿', 'sources': ['R1']}]})
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            return proposal()
        assert '包一致性审查 Agent' in prompt
        assert '不影响使用的排版可接受' in prompt
        assert '验收规则和计划已冻结，不能修改或放宽' in prompt
        stages.append('review')
        return passing_review(prompt)

    app = create_app(tmp_path, inbox, 'test-token', runner=runner, model_id='fixture',
                     runtime_service=RuntimeService(runtime, lambda: None), interval=0.05)
    auth = {'Authorization': 'Bearer test-token'}
    route = f'/skill-library/revisions/{number}'
    with TestClient(app) as client:
        assert client.post(route + '/run', json={'allow_model_revision': True, 'call_limit': 3}).status_code == 401
        assert client.post(route + '/run', headers=auth, json={'call_limit': 3}).status_code == 422
        assert stages == []
        response = client.post(route + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 3, 'plan_only': plan_only})
        assert response.status_code == 202
        deadline = monotonic() + 5
        while True:
            current = client.get(route, headers=auth).raise_for_status().json()
            if current['execution']['state'] not in ('queued', 'running'):
                break
            assert monotonic() < deadline
            sleep(0.01)
        if current['execution']['state'] == 'planned':
            assert current['execution']['state'] == 'planned'
            assert current['validation_plan']['validation_cases'][0]['name'] == '清晰导读'
            assert current['candidate_digest'] is None
            assert stages == ['plan']
            client.post(route + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 3, 'plan_only': True}).raise_for_status()
            assert candidates.claim_execution() is None
            bindings = {'原任务对照': '清晰导读'}
            client.post(route + '/replay-materials', headers=auth, json={
                'allow_material_snapshot': True, 'sources': replay_sources[1], 'scenario_bindings': bindings}).raise_for_status()
            assert candidates.scenario_bindings(number) == bindings
            client.post(route + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 3}).raise_for_status()
            deadline = monotonic() + 5
            while True:
                current = client.get(route, headers=auth).raise_for_status().json()
                if current['execution']['state'] not in ('queued', 'running'):
                    break
                assert monotonic() < deadline
                sleep(0.01)
        assert current['execution']['state'] == 'reviewed', current
        assert current['review']['verdict'] == 'pass'
        assert current['published'] is False
        assert stages == ['plan', 'candidate', 'review']
        assert client.post(route + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 3}).status_code == 202
        assert stages == ['plan', 'candidate', 'review']
        assert client.post(route + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 4}).status_code == 409
        revoked = client.post(route + '/revoke', headers=auth).raise_for_status().json()
        assert revoked['execution']['state'] == 'revoked'
        assert revoked['execution']['authorized'] == 0
        assert library.detail(item['version'])['status'] == 'pending'
        assert library.bindings('项目甲') == []


def test_execution_epoch_blocks_revoked_job_and_restart_requires_resume(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 3)
    job = candidates.claim_execution()
    assert candidates.claim_execution() is None
    candidates.revoke_execution(number)
    with library.store.session() as db, pytest.raises(StateConflict, match='授权已变化'):
        candidates.require_execution(db, job)
    candidates.authorize_execution(number, None, 3)
    new_job = candidates.claim_execution()
    assert new_job['epoch'] > job['epoch']
    candidates.finish_execution(job, 'reviewed')
    assert candidates.status(number)['execution']['state'] == 'running'
    candidates.recover_executions()
    assert candidates.claim_execution() is None
    assert candidates.status(number)['execution']['state'] == 'waiting'
    with library.store.session() as db, pytest.raises(StateConflict, match='授权已变化'):
        candidates.require_execution(db, new_job)


def test_rejected_candidate_is_archived_then_repaired_with_same_plan_and_budget(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision

    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6)
    job = candidates.claim_execution()
    stages = []
    candidate_prompts = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            candidate_prompts.append(prompt)
            data = json.loads(proposal('按主题分点。' if len(candidate_prompts) == 1 else '按工作主题分点，逐项解释源码。'))
            data['reflection'] = dict(problem='缺少引用', evidence='本轮用户要求', hypothesis='没有区分分组依据',
                                      change='先分组', scope='仅本项目', benefit='减少遗漏', risk='忽略例外', check='人工核对')
            return json.dumps(data, ensure_ascii=False)
        stages.append('review')
        if len(candidate_prompts) == 1:
            return '{"verdict":"revise","findings":["references/example.md 还需说明分点如何对应源码"],"validation_cases":[]}'
        return passing_review(prompt)

    asyncio.run(execute_package_revision(candidates, job, resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['execution']['state'] == 'reviewed', status
    assert status['review']['verdict'] == 'pass'
    assert status['candidate_attempt'] == 2
    assert len(status['history']) == 1
    assert stages == ['candidate', 'review', 'candidate', 'review']
    assert '还需说明分点如何对应源码' in candidate_prompts[1]
    assert 'candidate_diff' in candidate_prompts[1]
    assert '没有区分分组依据' in candidate_prompts[1]
    assert 'prior_hypothesis' in candidate_prompts[1]
    assert '仅本项目' not in candidate_prompts[1]
    assert library.store.automatic_usage()['used'] == 4
    assert candidates.baseline(number)['inputs']['validation_plan']['validation_cases'][0]['name'] == '清晰导读'
    with library.store.session() as db:
        archived = db.execute('SELECT content FROM skill_package_candidate_history_files WHERE candidate=? AND path=?',
                              (number, 'SKILL.md')).fetchone()[0]
        assert '按主题分点。' in archived.decode()
        assert db.execute('SELECT count(*) FROM skill_package_candidate_calls').fetchone()[0] == 4
    assert library.detail(item['version'])['digest'] == item['digest']


def test_format_error_and_review_rejection_share_three_candidate_rounds(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 10)
    writes = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            writes.append(prompt)
            if len(writes) == 1:
                return '{}'
            return proposal('按主题分点。' if len(writes) == 2 else '按工作主题分点。')
        return '{"verdict":"revise","findings":["参考文件仍需说明源码定位要求"],"validation_cases":[]}'

    for _ in range(2):
        candidates.authorize_execution(number, None, 10)
        job = candidates.claim_execution()
        asyncio.run(execute_package_revision(candidates, job, resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['execution']['state'] == 'failed'
    assert '三轮' in status['execution']['error']
    assert len(writes) == 3
    assert status['candidate_attempt'] == 3
    assert status['review']['verdict'] == 'revise'
    assert library.store.automatic_usage()['used'] == 5


def test_same_rejected_package_cannot_be_reused_as_new_candidate(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 8)
    job = candidates.claim_execution()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if '独立的经验 Agent' in prompt:
            return proposal()
        return '{"verdict":"revise","findings":["仍有规则冲突"],"validation_cases":[]}'

    asyncio.run(execute_package_revision(candidates, job, resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['execution']['state'] == 'waiting'
    assert '已被退回' in status['execution']['error']
    assert len(calls) == 3
    assert status['candidate_rounds_used'] == 2
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    with pytest.raises(StateConflict, match='已被退回'):
        restarted.authorize_execution(number, None, 8)
    assert restarted.claim_execution() is None
    assert len(status['history']) == 1
    assert status['candidate_digest'] is None
    assert library.store.automatic_usage()['used'] == 3


def test_restart_after_rejection_archive_continues_next_round_without_replaying(setup, monkeypatch):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6)
    writes = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            writes.append(prompt)
            return proposal('按主题分点。' if len(writes) == 1 else '按工作主题分点解释。')
        return json.dumps({'verdict': 'revise' if len(writes) == 1 else 'pass',
                           'findings': ['请补充主题分组规则'] if len(writes) == 1 else [], 'validation_cases': [],
                           'semantic_only_cases': [] if len(writes) == 1 else [
                               {'name': '清晰导读', 'reason': '需结合源码判断讲解质量。'}]})

    retire = candidates.retire_rejected_candidate

    def interrupted(*args, **kwargs):
        retire(*args, **kwargs)
        raise RuntimeError('归档后进程退出')

    monkeypatch.setattr(candidates, 'retire_rejected_candidate', interrupted)
    with pytest.raises(RuntimeError, match='归档后进程退出'):
        asyncio.run(execute_package_revision(candidates, candidates.claim_execution(),
                                            resolve_runner=lambda _: (runner, 'fixture')))
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    restarted.authorize_execution(number, None, 6)
    asyncio.run(execute_package_revision(restarted, restarted.claim_execution(),
                                        resolve_runner=lambda _: (runner, 'fixture')))
    assert len(writes) == 2
    assert restarted.status(number)['review']['verdict'] == 'pass'
    assert restarted.status(number)['candidate_rounds_used'] == 2
    assert library.store.automatic_usage()['used'] == 4


def test_reviewed_package_can_be_staged_for_runtime_without_installation_approval(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision

    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args)
    with pytest.raises(StateConflict):
        candidates.prepare_trial_version(number)
    candidates.authorize_execution(number, None, 4)

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            return proposal()
        return passing_review(prompt)

    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(),
                                        resolve_runner=lambda _: (runner, 'fixture')))
    staged = candidates.prepare_trial_version(number)
    assert candidates.prepare_trial_version(number)['version'] == staged['version']
    assert staged['category'] == 'personal' and staged['status'] == 'pending'
    assert staged['skill_id'] == item['skill_id']
    assert staged['source']['kind'] == 'rsi_candidate'
    assert staged['version'] not in {row['version'] for row in library.callable_versions()}
    with pytest.raises(StateConflict, match='RSI 候选'):
        library.require_callable(staged['version'], '项目甲')
    assert staged['source']['parent'] == item['version']
    assert staged['source']['project_digest'] == sha256('项目甲'.encode()).hexdigest()
    document = library.trial_document(staged['version'])
    assert document['acceptance_rules']['text'] == '讲解必须对应源码。'
    assert '按主题分点。' in document['markdown']
    with library.resource_snapshot(staged['version']) as root:
        assert (root / 'references' / 'example.md').read_text() == '# 示例\n按主题分点。\n'
    assert library.bindings('项目甲') == []
    for operation in (lambda: library.confirm_trial(staged['version'], task_id=args['task_id'],
                                                   artifact_id=args['artifact_id'], note='不能绕过'),
                      lambda: library.uninstall(staged['version']),
                      lambda: library.restore(staged['version']),
                      lambda: library.bind('项目甲', staged['version'])):
        with pytest.raises(StateConflict):
            operation()
    assert library.detail(item['version'])['removed_at'] is None


@pytest.mark.parametrize('same_artifact', [True, False])
def test_clarification_requires_feedback_and_guides_same_artifact_replanning(setup, same_artifact):
    import asyncio
    from personal_ai.application.package_revision_service import (
        generate_package_candidate, plan_package_candidate, review_package_candidate,
    )
    from personal_ai.agents.experience import SkillClarificationRequired

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 3)
    job = candidates.claim_execution()

    async def writer(prompt):
        return proposal()

    async def reviewer(prompt):
        return '{"verdict":"clarify","findings":["请明确范围"],"validation_cases":[]}'

    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='fixture',
                                          call_limit=3, authorize=lambda db: None))
    asyncio.run(review_package_candidate(candidates, number, runner=reviewer, model_id='fixture',
                                         authorize=lambda db: None))
    candidates.finish_execution(job, 'reviewed')
    notice, = candidates.attention()
    assert notice['review_verdict'] == 'clarify'
    assert f'--expected-revision {number}' in notice['action']
    assert '请明确范围' not in json.dumps(notice, ensure_ascii=False)
    with pytest.raises(StateConflict, match='须先通过'):
        candidates.prepare_trial_version(number)
    assert len(library.list()) == 1

    update = args | {'feedback': '只在单独询问时调整格式。', 'expected_revision': number, 'validation_plan': None}
    if not same_artifact:
        session = runtime.latest_session(args['task_id'])['id']
        call = runtime.start_model_call(args['task_id'], session, 2)
        update['artifact_id'] = runtime.finish_model_call(call, status='completed', final_text='另一份交付。')['id']
    next_number = candidates.prepare(runtime, **update)
    assert candidates.prepare(runtime, **update) == next_number
    assert candidates.status(number)['review']['verdict'] == 'clarify'
    assert candidates.revision_cycle(next_number)['usage']['attempted_dispatches'] == 2

    async def planner(prompt):
        data = json.loads(prompt.rsplit('\n', 1)[1])
        if same_artifact:
            assert data['prior_review_clarification'] == {'revision': number, 'findings': ['请明确范围']}
        else:
            assert 'prior_review_clarification' not in data
        assert all(item['quote'] != '请明确范围' for item in data['reference_catalog'].values())
        assert any(item['quote'] == update['feedback'] for item in data['reference_catalog'].values())
        return '{"verdict":"clarify","findings":["仍需核对范围"],"validation_cases":[]}'

    with pytest.raises(SkillClarificationRequired):
        asyncio.run(plan_package_candidate(candidates, next_number, runner=planner, model_id='fixture',
                                           call_limit=3, authorize=lambda db: None))
    assert candidates.revision_cycle(next_number)['usage']['attempted_dispatches'] == 3


@pytest.mark.parametrize('same_artifact', [True, False])
def test_plan_clarification_guides_feedback_without_replaying_model(setup, same_artifact):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision

    _, runtime, candidates, _, args = setup
    args = args | {'validation_plan': None}
    number = candidates.prepare(runtime, **args)
    findings = ['单独询问时用几行？', '完整核对时也适用吗？']
    prompts = []

    async def planner(prompt):
        prompts.append(json.loads(prompt.rsplit('\n', 1)[1]))
        return '```json\n' + json.dumps({'verdict': 'clarify', 'findings': findings}) + '\n```'

    def run(revision):
        candidates.authorize_execution(revision, None, 2, plan_only=True)
        asyncio.run(execute_package_revision(candidates, candidates.claim_execution(),
                                            resolve_runner=lambda _: (planner, 'fixture')))

    run(number)
    run(number)
    assert len(prompts) == 1
    assert candidates.status(number)['execution']['error'] == '；'.join(findings)
    notice, = candidates.attention()
    assert f'--expected-revision {number}' in notice['action']
    assert all(question not in json.dumps(notice, ensure_ascii=False) for question in findings)

    update = args | {'feedback': '只在单独询问时适用。', 'expected_revision': number}
    if not same_artifact:
        session = runtime.latest_session(args['task_id'])['id']
        call = runtime.start_model_call(args['task_id'], session, 2)
        update['artifact_id'] = runtime.finish_model_call(call, status='completed', final_text='另一份交付。')['id']
    next_number = candidates.prepare(runtime, **update)
    assert candidates.prepare(runtime, **update) == next_number
    run(next_number)
    assert len(prompts) == 2
    clarification = {'revision': number, 'findings': findings} if same_artifact else None
    assert prompts[-1].get('prior_plan_clarification') == clarification
    quotes = {item['quote'] for item in prompts[-1]['reference_catalog'].values()}
    assert update['feedback'] in quotes
    assert quotes.isdisjoint(findings)
    assert candidates.revision_cycle(next_number)['usage']['attempted_dispatches'] == 2


def test_formal_runtime_loads_frozen_trial_package_and_rejects_other_project(setup, tmp_path):
    import asyncio
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.application.package_revision_service import execute_package_revision
    from personal_ai.interfaces.http.api import create_app

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 4)

    async def writer_review(prompt):
        if '独立的经验 Agent' in prompt:
            return proposal()
        return passing_review(prompt)

    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(),
                                        resolve_runner=lambda _: (writer_review, 'fixture')))
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    pi = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', pi),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        staged = client.post(f'/skill-library/revisions/{number}/trial-version').raise_for_status().json()
        body = {'prompt': '解释项目入口', 'project_key': '其他项目', 'start_paused': True,
                'skill_scope': 'installed', 'skill_version': staged['version'],
                'skill_trial': True, 'skill_trial_criteria': '按冻结规则核对源码与讲解'}
        assert client.post('/runtime/tasks', json=body).status_code == 409
        trial = client.post('/runtime/tasks', json=body | {'project_key': '项目甲'}).raise_for_status().json()
        messages = runtime.messages(trial['session_id'])
        assert any('按主题分点。' in message.content for message in messages)
        assert any('讲解必须对应源码。' in message.content for message in messages)
        assert runtime.task(trial['task_id'])['skill_version'] == staged['version']
        assert runtime.model_calls(trial['task_id']) == []
        assert library.bindings('项目甲') == []


def test_replay_conditions_are_frozen_and_do_not_create_new_request_after_permission_change(setup):
    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args)
    original = candidates.replay_conditions(number)
    assert original['goal'] == '解释项目'
    assert original['tool_scope']['capabilities'] == []
    assert original['model_selection'] is None
    assert original['limits']['tool_call_limit'] is None
    with library.store.session() as db:
        db.execute("UPDATE runtime_permissions SET capabilities='[\"document.read\"]', read_roots='[\"/new-material\"]' WHERE task_id=?",
                   (args['task_id'],))
        db.execute('UPDATE runtime_tasks SET tool_call_limit=99 WHERE id=?', (args['task_id'],))
    assert candidates.prepare(runtime, **args) == number
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.replay_conditions(number) == original
    assert restarted.status(number)['replay_conditions_digest'] == candidates.status(number)['replay_conditions_digest']
    assert restarted.status(number)['published'] is False


def test_replay_conditions_reject_tampering_and_missing_historical_snapshot(setup):
    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()['inputs'])
        inputs['replay_conditions']['goal'] = '另一个目标'
        db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    with pytest.raises(StateConflict, match='摘要不匹配'):
        candidates.replay_conditions(number)
    with library.store.session() as db:
        del inputs['replay_conditions']
        del inputs['replay_conditions_digest']
        db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    with pytest.raises(StateConflict, match='未冻结'):
        candidates.replay_conditions(number)
    assert candidates.status(number)['replay_conditions_digest'] is None


@pytest.fixture
def replay_sources(setup, tmp_path):
    from datetime import datetime, timezone
    from hashlib import sha256
    from personal_ai.policy import PermissionBroker
    library, runtime, candidates, item, args = setup
    root = tmp_path / 'project'
    root.mkdir()
    source = root / 'main.py'
    source.write_text('print("冻结材料")\n')
    permission = PermissionBroker(state='authorized', capabilities=frozenset({'document.read'}),
                                  expires_at=datetime.max.replace(tzinfo=timezone.utc),
                                  read_roots=frozenset({str(root)}))
    runtime.set_permission(args['task_id'], permission)
    sources = {'project/main.py': {'path': str(source), 'sha256': sha256(source.read_bytes()).hexdigest()}}
    return source, sources


def test_frozen_materials_preserve_bytes_after_source_changes_and_restart(setup, replay_sources):
    library, runtime, candidates, item, args = setup
    source, sources = replay_sources
    original = source.read_text()
    number = candidates.prepare(runtime, **args)
    frozen = candidates.freeze_replay_materials(number, sources)
    source.write_text('已变化')
    assert candidates.freeze_replay_materials(number, sources) == frozen
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.replay_materials(number) == {'project/main.py': original}
    assert restarted.status(number)['replay_materials_digest'] == frozen['digest']
    with pytest.raises(StateConflict, match='不能覆盖'):
        restarted.freeze_replay_materials(number, {'different.py': sources['project/main.py']})
    assert len(library.list()) == 1
    assert restarted.status(number)['published'] is False


@pytest.mark.parametrize('problem', ['changed', 'outside', 'symlink', 'env', 'traversal', 'oversized', 'candidate'])
def test_invalid_replay_materials_never_leave_partial_snapshot(setup, replay_sources, problem):
    from hashlib import sha256
    library, runtime, candidates, item, args = setup
    source, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    if problem == 'changed':
        source.write_text('变化后文件')
    elif problem == 'outside':
        outside = source.parent.parent / 'outside.md'
        outside.write_text('未授权材料')
        sources['outside.md'] = {'path': str(outside), 'sha256': sha256(outside.read_bytes()).hexdigest()}
    elif problem == 'symlink':
        link = source.parent / 'link.py'
        link.symlink_to(source)
        sources['link.py'] = sources['project/main.py'] | {'path': str(link)}
    elif problem == 'env':
        secret = source.parent / '.env'
        secret.write_text('TEST=not-a-secret')
        sources['env.txt'] = {'path': str(secret), 'sha256': sha256(secret.read_bytes()).hexdigest()}
    elif problem == 'traversal':
        sources['../escape.py'] = sources.pop('project/main.py')
    elif problem == 'oversized':
        source.write_text('x' * 128001)
        sources['project/main.py']['sha256'] = sha256(source.read_bytes()).hexdigest()
    else:
        candidates.save(number, proposal())
    with pytest.raises(StateConflict):
        candidates.freeze_replay_materials(number, sources)
    with pytest.raises(StateConflict, match='尚未冻结'):
        candidates.replay_materials(number)
    assert candidates.status(number)['replay_materials_digest'] is None


def test_frozen_materials_detect_storage_corruption(setup, replay_sources):
    library, runtime, candidates, item, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    candidates.freeze_replay_materials(number, sources)
    with library.store.session() as db:
        db.execute("UPDATE skill_package_replay_materials SET files='{}' WHERE candidate=?", (number,))
    with pytest.raises(StateConflict, match='摘要不匹配'):
        candidates.replay_materials(number)


@pytest.mark.parametrize('adjacent_cases', [[], [{'name': '关联问题', 'packet': '解释读取材料的边界。'}]])
def test_material_snapshot_api_requires_explicit_request_and_returns_only_manifest(setup, replay_sources, tmp_path, adjacent_cases):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    route = f'/skill-library/revisions/{number}/replay-materials'
    auth = {'Authorization': 'Bearer test-token'}
    body = {'sources': sources, 'allow_material_snapshot': True, 'adjacent_cases': adjacent_cases}
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=RuntimeService(runtime, lambda: None))
    with TestClient(app) as client:
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=auth, json={'sources': sources}).status_code == 422
        assert client.post(route, headers=auth, json=body | {'allow_material_snapshot': False}).status_code == 422
        assert client.post(route, headers=auth, json=body | {'sources': {'../bad': next(iter(sources.values()))}}).status_code == 409
        result = client.post(route, headers=auth, json=body).raise_for_status().json()
        assert set(result) == {'digest', 'files'} | ({'adjacent_cases'} if adjacent_cases else set())
        assert candidates.replay_cases(number) == adjacent_cases
        assert result['files'] == ['project/main.py']
        status = client.get(f'/skill-library/revisions/{number}', headers=auth).raise_for_status().json()
        assert status['replay_materials_digest'] == result['digest']
        assert status['published'] is False
        assert status['replay_adjacent_cases'] == len(adjacent_cases)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0


@pytest.mark.parametrize('deferred', [False, True, 'headings-v1'])
def test_replay_context_preserves_user_requirements_and_rules_but_replaces_skill_slot(setup, deferred):
    from personal_ai.domain.session import Message
    from personal_ai.agents.executor import runtime_skill_prompt, runtime_skill_resources_prompt, runtime_skill_reference_prompt
    from personal_ai.skills.package import PackageFile, SkillPackage
    from pathlib import Path
    library, runtime, candidates, item, args = setup
    session = runtime.read_artifact(args['task_id'], args['artifact_id'])['session_id']
    runtime.append_message(session, Message('system', '人格：通俗中文。'))
    document = library.trial_document(item['version'])
    suffix = '\n本次通过标准：核对入口。\n冻结规则：讲解必须对应源码。'
    old_root = Path(library.store.path).resolve().parent / 'skill-resources' / item['digest']
    prefix = (runtime_skill_reference_prompt(item['version'], document['metadata'],
              raw_document='# 导读\n写成长段。\n' if deferred == 'headings-v1' else None) if deferred
              else runtime_skill_prompt(item['version'], document['markdown']))
    runtime.append_message(session, Message('system', prefix + suffix + runtime_skill_resources_prompt(old_root)))
    runtime.append_message(session, Message('system', '偏好：不要大段文字。'))
    runtime.append_message(session, Message('user', '请保留风险说明。'))
    runtime.append_message(session, Message('tool', '本轮执行中产生的结果不应预先喂给对照。', 'read', 'tool-new'))
    call = runtime.start_model_call(args['task_id'], session, 2)
    artifact = runtime.finish_model_call(call, status='completed', final_text='修改后的说明。')
    runtime.append_message(session, Message('user', '这是后来的任务，不应混入。'))
    number = candidates.prepare(runtime, **(args | {'artifact_id': artifact['id']}))
    baseline = candidates.baseline(number)['package']
    original = candidates.replay_messages(number, baseline)
    candidates.save(number, proposal())
    changed = candidates.replay_messages(number, candidates.candidate(number))
    assert [message for message in original if not message.content.startswith('以下是已冻结')] == [
        message for message in changed if not message.content.startswith('以下是已冻结')]
    old_skill, = [message for message in original if message.content.startswith('以下是已冻结')]
    new_skill, = [message for message in changed if message.content.startswith('以下是已冻结')]
    if deferred:
        assert ('章节索引' if deferred == 'headings-v1' else '先用 read 分段读取 SKILL.md') in new_skill.content
        assert '写成长段。' not in old_skill.content and '按主题分点。' not in new_skill.content
    else:
        assert '写成长段。' in old_skill.content and '按主题分点。' in new_skill.content
    assert old_skill.content.endswith(suffix) and new_skill.content.endswith(suffix)
    assert str(old_root) not in new_skill.content
    assert any(message.content == '请保留风险说明。' for message in changed)
    assert not any('后来的任务' in message.content for message in changed)
    assert not any('本轮执行中产生' in message.content for message in changed)
    assert any(message.role == 'assistant' and message.content == '一大段源码讲解。' for message in changed)
    foreign = SkillPackage((PackageFile('SKILL.md', b'# unrelated'),))
    with pytest.raises(StateConflict, match='基线或候选包'):
        candidates.replay_messages(number, foreign)


def test_replay_context_missing_skill_slot_is_not_invented(setup):
    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    with pytest.raises(StateConflict, match='唯一'):
        candidates.replay_messages(number, candidates.baseline(number)['package'])


def test_model_loaded_skill_requires_frozen_catalog_before_creating_revision(setup):
    from personal_ai.domain.session import Message
    library, runtime, candidates, item, args = setup
    task, session = runtime.create_submission('解释项目', '解释项目', system_messages=lambda _: (),
                                              mode='interactive', project_key='项目甲')
    call = runtime.start_model_call(task, session, 1)
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'skill': {
        'version': item['version'], 'digest': item['digest']}}), 'skill', 'skill-call'))
    artifact = runtime.finish_model_call(call, status='completed', final_text='入口说明。')
    with pytest.raises(StateConflict, match='模型按需加载.*无法重建'):
        candidates.prepare(runtime, **(args | {'task_id': task, 'artifact_id': artifact['id']}))
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 0


@pytest.mark.parametrize(('location', 'field'), [
    ('artifact', 'digest'), ('artifact', 'rules_digest'), ('catalog', 'digest'), ('catalog', 'rules_digest'),
])
def test_model_loaded_skill_rejects_mismatched_frozen_identity(setup, location, field):
    from personal_ai.domain.session import Message
    library, runtime, candidates, item, args = setup
    library.bind('项目甲', item['version'])
    catalog = library.model_catalog('项目甲')
    entry, = catalog.values()
    identity = {key: entry[key] for key in ('version', 'digest', 'rules_digest')}
    (entry if location == 'catalog' else identity)[field] = 'a' * 64
    task, session = runtime.create_submission('解释项目', '解释项目', system_messages=lambda _: (),
                                              mode='interactive', project_key='项目甲', skill_catalog=catalog)
    call = runtime.start_model_call(task, session, 1)
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'skill': identity}), 'skill', 'skill-call'))
    artifact = runtime.finish_model_call(call, status='completed', final_text='入口说明。')
    with pytest.raises(StateConflict, match='原任务未冻结当前包与验收规则'):
        candidates.prepare(runtime, **(args | {'task_id': task, 'artifact_id': artifact['id']}))
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 0


@pytest.mark.parametrize(('blocker', 'notice'), [
    ('context_compacted', '上下文压缩'),
    ('pi_context_rebuilt', '上下文压缩'),
    ('context_summary_started', '上下文压缩'),
    ('permission_revoked', '原任务授权已撤回'),
    ('permission_renewed', '无法证明同一授权覆盖所有原始轮次'),
])
def test_model_skill_history_blocks_revision_before_model_dispatch(setup, blocker, notice):
    import asyncio
    from dataclasses import replace
    from datetime import datetime, timezone
    from personal_ai.application.package_revision_service import execute_package_revision
    from personal_ai.domain.session import Message
    from personal_ai.policy import PermissionBroker
    library, runtime, candidates, item, args = setup
    library.bind('项目甲', item['version'])
    catalog = library.model_catalog('项目甲')
    entry, = catalog.values()
    identity = {key: entry[key] for key in ('version', 'digest', 'rules_digest')}
    selection = {'alias': 'fixture', 'endpoint': 'fixture', 'provider': 'fixture', 'model': 'fixture',
                 'configuration': sha256(b'pi-direct:fixture/fixture').hexdigest()}
    task, session = runtime.create_submission('解释项目', '解释项目', system_messages=lambda _: (), mode='interactive',
                                              project_key='项目甲', skill_catalog=catalog, model_selection=selection)
    if blocker.startswith('permission_'):
        grant = PermissionBroker(state='authorized', capabilities=frozenset({'document.read'}),
                                 expires_at=datetime.max.replace(tzinfo=timezone.utc))
        runtime.set_permission(task, grant, session_id=session, event_type='permission_authorized')
    first = runtime.start_model_call(task, session, 1)
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'skill': identity,
        'summary': '旧版专属规则。'}, ensure_ascii=False), 'skill', 'skill-call'))
    runtime.finish_model_call(first, status='completed', final_text='入口说明。')
    runtime.append_message(session, Message('user', '补充读取边界。'))
    if blocker in {'context_compacted', 'pi_context_rebuilt'}:
        runtime.event(task, session, blocker, {'removed': 2} if blocker == 'pi_context_rebuilt' else {})
    if blocker == 'permission_renewed':
        runtime.set_permission(task, grant, session_id=session, event_type=blocker)
    if blocker == 'context_summary_started':
        summary = runtime.start_model_call(task, session, 2)
        runtime.event(task, session, blocker, {'model_call_id': summary})
        runtime.finish_model_call(summary, status='completed')
    second = runtime.start_model_call(task, session, 3 if blocker == 'context_summary_started' else 2)
    artifact = runtime.finish_model_call(second, status='completed', final_text='读取边界说明。')
    if blocker == 'permission_revoked':
        runtime.set_permission(task, replace(runtime.permission_broker(task), state='revoked'),
                               session_id=session, event_type='permission_revoked')
    number = candidates.prepare(runtime, **(args | {'task_id': task, 'artifact_id': artifact['id']}))
    conditions = candidates.replay_conditions(number)
    assert any('旧版专属规则' in message['content'] for message in conditions['context'])
    readiness = candidates.candidate_readiness(number)
    assert readiness['reason'] == 'replay_model_skill_history'
    assert notice in readiness['notice']
    with pytest.raises(StateConflict, match='无法安全地'):
        candidates.replay_messages(number, candidates.baseline(number)['package'])
    candidates.authorize_execution(number, selection, 4)

    def resolve_runner(_):
        pytest.fail('回放缺少历史隔离能力时不应启动模型')

    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=resolve_runner))
    status = candidates.status(number)
    assert status['execution']['state'] == 'waiting'
    assert status['execution']['error'] == 'replay_model_skill_history'
    assert status['usage']['attempted_dispatches'] == 0

    assert status['candidate_readiness'] == readiness
    row, = (row for row in candidates.attention() if row['revision_id'] == number)
    assert row['action'] == readiness['notice']


def test_inline_replay_rejects_missing_or_mismatched_frozen_body(setup):
    from personal_ai.agents.executor import SKILL_INVOCATION_SEPARATOR
    from personal_ai.skills.loader import parse
    library, _, candidates, item, _ = setup
    document = parse(library.read_file(item['version'], 'SKILL.md')[0].decode())
    message = {'content': '用户要求' + SKILL_INVOCATION_SEPARATOR + '伪造的调用正文', 'input_text': None}
    with pytest.raises(StateConflict, match='未保存参数'):
        candidates._freeze_inline_invocation(message, document, '项目甲', 1, None)
    with pytest.raises(StateConflict, match='与冻结包及参数不匹配'):
        candidates._freeze_inline_invocation(message | {'input_text': ''}, document, '项目甲', 1, None)


@pytest.mark.parametrize('legacy', [False, True])
def test_frozen_explicit_skill_replay_keeps_the_saved_named_argument_rule(setup, legacy):
    from hashlib import sha256

    from personal_ai.agents.executor import SKILL_INVOCATION_SEPARATOR
    from personal_ai.skills.loader import parse

    _, _, candidates, _, _ = setup
    document = parse('---\nname: reader\narguments: [issue, branch]\n---\n分支 [$branch]')
    body = '分支 []' + ('\n\nARGUMENTS: 议题甲' if legacy else '')
    message = {'content': '用户要求' + SKILL_INVOCATION_SEPARATOR + body, 'input_text': '议题甲'}
    inline = candidates._freeze_inline_invocation(message, document, '项目甲', 1, None)
    digest = sha256(body.encode()).hexdigest()
    deferred, rendered = candidates._freeze_invocation(
        message, document, '项目甲', 1, None,
        matches=lambda value: sha256(value.encode()).hexdigest() == digest, mismatch='摘要不匹配',
    )

    assert rendered.body == body
    for invocation in (inline, deferred):
        assert invocation['legacy_missing_named'] == legacy
        assert candidates._render_replay_invocation(document, invocation).body == body
    if legacy:
        del deferred['legacy_missing_named']
        assert candidates._render_replay_invocation(document, deferred).body == body


@pytest.fixture
def comparison_ready(setup, replay_sources, request, tmp_path):
    import asyncio
    from dataclasses import replace
    from pathlib import Path
    from personal_ai.domain.session import Message
    from personal_ai.agents.executor import (INLINE_SKILL_INSTRUCTIONS, SKILL_INVOCATION_SEPARATOR,
                                             render_runtime_skill, runtime_skill_prompt, runtime_skill_reference_prompt,
                                             runtime_skill_resources_prompt)
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, item, args = setup
    _, sources = replay_sources
    selection = {'alias': 'fixture', 'endpoint': 'fixture', 'provider': 'fixture', 'model': 'fixture',
                 'configuration': sha256(b'pi-direct:fixture/fixture').hexdigest()}
    with library.store.session() as db:
        db.execute('''UPDATE runtime_tasks SET model_selection=?,model_call_limit=4,tool_call_limit=2,
            tool_proposal_limit=3,context_chars_limit=24000 WHERE id=?''', (json.dumps(selection), args['task_id']))
    option = getattr(request, 'param', [])
    if isinstance(option, dict) and option.get('holdouts'):
        runtime.accept_artifact(args['task_id'], args['artifact_id'])
        library.confirm_trial(item['version'], task_id=args['task_id'], artifact_id=args['artifact_id'], note='工程夹具')
        library.bind('项目甲', item['version'])
    if isinstance(option, dict) and option.get('unlimited'):
        with library.store.session() as db:
            db.execute('UPDATE runtime_tasks SET tool_call_limit=NULL,tool_proposal_limit=NULL,context_chars_limit=NULL WHERE id=?',
                       (args['task_id'],))
    if isinstance(option, dict) and option.get('unlimited_model'):
        with library.store.session() as db:
            db.execute('UPDATE runtime_tasks SET model_call_limit=NULL WHERE id=?', (args['task_id'],))
    task = args['task_id']
    packet = '解释项目入口。'
    if isinstance(option, dict) and option.get('file_delivery'):
        source, _ = replay_sources
        packet = f"读取 {source} 后写入 {tmp_path / 'delivery.md'}。"
    document = library.trial_document(item['version'])
    dynamic = isinstance(option, dict) and option.get('dynamic')
    if dynamic:
        library.bind('项目甲', item['version'])
        catalog = library.model_catalog('项目甲')
        task, session = runtime.create_submission(packet, packet, mode='interactive', project_key='项目甲',
            system_messages=lambda _: ('用中文解释项目。',), model_selection=selection,
            skill_project_root=str(tmp_path) if option.get('dynamic_project_root') else None,
            skill_catalog=catalog, model_call_limit=4, tool_call_limit=2, tool_proposal_limit=3)
        if option.get('dynamic_materials'):
            runtime.set_permission(task, runtime.permission_broker(args['task_id']))
        elif option.get('dynamic_read'):
            runtime.set_permission(task, replace(runtime.permission_broker(args['task_id']), read_roots=frozenset()))
    elif isinstance(option, dict) and option.get('file_delivery') and 'inline' not in option:
        task, session = runtime.create_submission(packet, packet, mode='interactive', project_key='项目甲',
            skill_scope='installed', skill_version=item['version'], model_selection=selection,
            system_messages=lambda _: (runtime_skill_prompt(item['version'], document['markdown']),),
            skill_trial={'version': item['version'], 'digest': item['digest'],
                         'rules_digest': document['acceptance_rules']['digest']},
            model_call_limit=1, tool_call_limit=2, tool_proposal_limit=3)
    elif isinstance(option, dict) and ('inline' in option or 'deferred' in option):
        deferred = 'deferred' in option
        arguments = option['deferred' if deferred else 'inline']
        resource_root = Path(library.store.path).parent / 'skill-resources' / item['digest']
        hint = runtime_skill_resources_prompt(resource_root)
        skill_trial = {'version': item['version'], 'digest': item['digest'],
                       'rules_digest': document['acceptance_rules']['digest']}
        original = runtime.task(task)
        def prepare_messages(_, session_id):
            rendered = render_runtime_skill(document['markdown'], document['metadata'], arguments,
                resource_root=resource_root, session_id=session_id, max_bytes=65536)
            permission = runtime.permission_broker(task)
            if deferred:
                digest = sha256(rendered.body.encode()).hexdigest()
                path = resource_root.parent.parent / 'skill-invocations' / (digest + '.md')
                instructions = runtime_skill_reference_prompt(item['version'], document['metadata'],
                    raw_document=document['markdown'], invocation_path=path, invocation=rendered)
                if option.get('internal_only'):
                    permission = replace(permission, read_roots=frozenset(), read_files=frozenset({str(path)}))
                else:
                    permission = replace(permission, read_files=frozenset({str(path)}))
                return ('用中文解释项目。', instructions + hint), packet, permission, digest
            if option.get('internal_only'):
                permission = replace(permission, read_roots=frozenset(), read_files=frozenset({str(resource_root / 'SKILL.md')}))
            instructions = runtime_skill_prompt(item['version'], INLINE_SKILL_INSTRUCTIONS)
            return ('用中文解释项目。', instructions + hint), packet + SKILL_INVOCATION_SEPARATOR + rendered.body, permission, None

        task, session = runtime.create_submission(packet, packet,
            input_text=arguments, mode='interactive', project_key='项目甲', skill_scope='installed',
            skill_version=item['version'], skill_trial=skill_trial, prepare_messages=prepare_messages,
            model_selection=selection, **{key: original[key] for key in ('model_call_limit', 'tool_call_limit',
                                                                      'tool_proposal_limit', 'context_chars_limit')})
        if option.get('followup'):
            first = runtime.start_model_call(task, session, 1)
            runtime.finish_model_call(first, status='completed', final_text='首次说明。')
            runtime.append_message(session, Message('user', option['followup']))
    else:
        session = runtime.read_artifact(task, args['artifact_id'])['session_id']
        runtime.append_message(session, Message('system', '用中文解释项目。'))
        runtime.append_message(session, Message('system', runtime_skill_prompt(item['version'], document['markdown'])))
        runtime.append_message(session, Message('user', packet))
    call = runtime.start_model_call(task, session, 1)
    if dynamic:
        identity = {key: value for key, value in next(iter(catalog.values())).items() if key != 'description'}
        runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'skill': identity}), 'skill', 'skill-call'))
        if option.get('dynamic_followup'):
            runtime.event(task, session, 'pi_context_compacted', {
                'json_chars_before': 10, 'json_chars': 10, 'utf8_bytes_before': 20, 'utf8_bytes': 20})
            runtime.finish_model_call(call, status='completed', final_text='原历史回复，不进入对照。')
            runtime.append_message(session, Message('user', '补充读取边界。'))
            call = runtime.start_model_call(task, session, 2)
    if isinstance(option, dict) and option.get('file_delivery'):
        from datetime import datetime, timezone
        from personal_ai.capabilities.registry import ToolRegistry
        from personal_ai.domain.calls import ToolCall
        from personal_ai.policy import PermissionBroker, PolicyReview

        source, _ = replay_sources
        delivery = tmp_path / 'delivery.md'
        broker = PermissionBroker()
        broker.authorize({'document.read', 'artifact.write'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                         read_files=[str(source)], write_roots=[str(tmp_path)])
        runtime.set_permission(task, broker)
        read = runtime.record_tool_call(task, session, ToolCall('read-source', 'read', {'path': str(source)}),
                                       status='dispatched', side_effect='none', model_call_id=call)
        runtime.finish_tool_call(read, status='ok', side_effect='none', native_read_path=str(source),
                                 content=json.dumps({'summary': source.read_text()}))
        write = ToolCall('write-delivery', 'write', {'path': str(delivery), 'content': '入口说明。'})
        preview = PolicyReview(writable_roots=(tmp_path,)).review(write, ToolRegistry().get('write')).edit_preview
        write_id = runtime.record_tool_call(task, session, write, status='dispatched', side_effect='filesystem',
                                            edit_preview=preview, model_call_id=call)
        delivery.write_text('入口说明。')
        runtime.finish_tool_call(write_id, status='ok', side_effect='filesystem', content='写入完成')
    artifact = runtime.finish_model_call(call, status='completed', final_text='入口说明。')
    option = getattr(request, 'param', [])
    bindings = None
    if isinstance(option, dict):
        if option.get('file_delivery'):
            artifact, = [item for item in runtime.artifacts(task) if item['kind'] == 'runtime_file']
        if option.get('internal_only'):
            sources = {}
        bindings = option.get('bindings')
        if bindings is not None:
            args['validation_plan']['validation_cases'].append(
                args['validation_plan']['validation_cases'][0] | {'name': '边界说明', 'condition': '核对边界'})
        option = option.get('adjacent', [])
    number = candidates.prepare(runtime, **(args | {'task_id': task, 'artifact_id': artifact['id']}))
    if isinstance(getattr(request, 'param', None), dict) and request.param.get('prepare_only'):
        return number, selection
    if isinstance(getattr(request, 'param', None), dict) and request.param.get('holdouts'):
        from personal_ai.application.package_evaluation import PackageComparisons
        from personal_ai.evaluation.runner import Evaluations, PackageReplayCase
        comparisons = PackageComparisons(candidates, Evaluations(library.store))
        holdouts = [PackageReplayCase.model_validate(item) for item in request.param['holdouts']]
        if request.param.get('missing_holdout_arguments'):
            with pytest.raises(StateConflict, match='真实留出须匹配原任务的显式 Skill 调用方式和参数'):
                comparisons.freeze_holdouts(number, holdouts)
            return number, selection
        comparisons.freeze_holdouts(number, holdouts)
    legacy_conditions = [key for flag, key in (('legacy_review_dialogue', 'model_skill_review_dialogue'),
                                               ('legacy_scenario_review', 'scenario_review_format'),
                                               ('legacy_review_resources', 'model_skill_review_resources'))
                         if isinstance(getattr(request, 'param', None), dict) and request.param.get(flag)]
    if legacy_conditions:
        with library.store.session() as db:
            inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()[0])
            conditions = inputs['replay_conditions']
            for key in legacy_conditions:
                assert conditions.pop(key) == (3 if key == 'model_skill_review_resources' else 1)
                if key == 'model_skill_review_resources' and request.param['legacy_review_resources'] == 2:
                    conditions[key] = 2
            inputs['replay_conditions_digest'] = sha256(json.dumps(conditions, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?',
                       (json.dumps(inputs, ensure_ascii=False, sort_keys=True), number))
    if dynamic and request.param.get('dynamic_project_root'):
        assert candidates.model_replay_options(number)['project_root'] == str(tmp_path)
    if dynamic and not request.param.get('dynamic_materials'):
        sources = {}
    if dynamic and bindings is not None:
        assert candidates.candidate_readiness(number)['state'] == 'awaiting_materials'
    if dynamic and sources and option:
        with pytest.raises(StateConflict, match='须明确指定 1 至 8 个文件'):
            candidates.freeze_replay_materials(number, {}, adjacent_cases=option, scenario_bindings=bindings)
    if (not dynamic or sources or option) and not (isinstance(getattr(request, 'param', None), dict) and request.param.get('no_snapshot')):
        candidates.freeze_replay_materials(number, sources, adjacent_cases=option, scenario_bindings=bindings)
    candidates.authorize_execution(number, selection, 4)

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            if dynamic and request.param.get('shared_review_resource'):
                return json.dumps({'patches': json.loads(proposal())['patches'][:1]}, ensure_ascii=False)
            return proposal()
        return passing_review(prompt)

    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    return number, selection


@pytest.mark.parametrize('comparison_ready', [
    {'inline': '读 ${CLAUDE_SKILL_DIR}/references/example.md', 'followup': '补充读取边界。'},
], indirect=True)
def test_inline_replay_keeps_followup_and_rebases_skill_resources(setup, comparison_ready):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    snapshot = PackageComparisons(candidates, Evaluations(library.store)).snapshot(number)
    assert snapshot['case'].packet == '补充读取边界。'
    for arm, expected in [('baseline', '写成长段。'), ('candidate', '按主题分点。')]:
        dialogue = snapshot['dialogues'][arm]
        original, followup = [message.content for message in dialogue if message.role == 'user']
        assert expected in original and '读 .skill/references/example.md' in original
        assert followup == '补充读取边界。'
        assert all('/skill-resources/' not in message.content for message in dialogue)


@pytest.mark.parametrize('comparison_ready', [
    {'file_delivery': True}, {'file_delivery': True, 'inline': '说明入口。'},
], indirect=True)
@pytest.mark.parametrize('defect', [None, 'overwrite', 'missing_before', 'broken_snapshot', 'wrong_preview_path',
                                    'invalid_preview', 'binary_snapshot', 'changed_read', 'extra_write', 'adjacent'])
def test_file_comparison_uses_frozen_write_and_read_evidence(setup, comparison_ready, tmp_path, defect):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    compare = PackageComparisons(candidates, Evaluations(library.store))
    if defect:
        with library.store.session() as db:
            if defect == 'overwrite':
                db.execute("UPDATE runtime_edit_previews SET preview=json_set(preview,'$.before_sha256','previous')")
            elif defect == 'missing_before':
                db.execute("UPDATE runtime_edit_previews SET preview=json_remove(preview,'$.before_sha256')")
            elif defect == 'broken_snapshot':
                db.execute("UPDATE runtime_file_snapshots SET content=?", (b'changed',))
            elif defect == 'invalid_preview':
                db.execute("UPDATE runtime_edit_previews SET preview='{'")
            elif defect == 'binary_snapshot':
                content = b'\x00\xff'
                digest = sha256(content).hexdigest()
                db.execute('UPDATE runtime_file_snapshots SET content=?, sha256=?', (content, digest))
                db.execute("UPDATE runtime_edit_previews SET preview=json_set(preview,'$.after_sha256',?)", (digest,))
            elif defect == 'wrong_preview_path':
                db.execute("UPDATE runtime_edit_previews SET preview=json_set(preview,'$.path','/wrong.md')")
            elif defect == 'changed_read':
                db.execute("UPDATE runtime_read_evidence SET sha256='changed'")
            elif defect == 'extra_write':
                db.execute("UPDATE runtime_tool_calls SET tool='write' WHERE tool='read'")
        expected = {'overwrite': '初始状态', 'missing_before': '初始状态', 'broken_snapshot': '交付摘要',
                    'invalid_preview': '交付摘要', 'binary_snapshot': '交付摘要',
                    'wrong_preview_path': '原写入路径', 'changed_read': '匹配原读取证据',
                    'extra_write': '唯一、成功', 'adjacent': '相近任务需要独立冻结'}
        with pytest.raises(StateConflict, match=expected[defect]):
            compare.snapshot(number, include_adjacent=defect == 'adjacent')
        return

    delivery = tmp_path / 'delivery.md'
    delivery.write_text('后来修改，回放不能接触宿主文件。')
    snapshot = compare.snapshot(number)
    assert snapshot['case'].read_files == {'project/main.py': 'print("冻结材料")\n'}
    assert snapshot['case'].output_files == ['delivery.md']
    assert snapshot['signature']['output_paths'] == {str(delivery): 'delivery.md'}
    assert snapshot['case'].packet == '读取 project/main.py 后写入 delivery.md。'
    for dialogue in snapshot['dialogues'].values():
        assert dialogue[-1].content.startswith(snapshot['case'].packet)
        assert str(delivery) not in dialogue[-1].content
        assert any('只读材料' in message.content and 'project/main.py' in message.content
                   and 'delivery.md' in message.content for message in dialogue)
        assert all(str(tmp_path) not in message.content for message in dialogue)
    assert delivery.read_text() == '后来修改，回放不能接触宿主文件。'


def test_original_comparison_submission_is_atomic_and_idempotent(setup, comparison_ready, tmp_path):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    budget = ContextBudget(32000, 4096)
    evaluation = comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 4)
    assert comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 4) == evaluation
    assert comparisons.linked(number) == [evaluation]
    with pytest.raises(StateConflict, match='额度已冻结'):
        comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 5)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM evaluations').fetchone()[0] == 1
    snapshot = comparisons.snapshot(number)
    assert snapshot['limits'] == {'tool_calls': 2, 'tool_proposals': 3, 'context_chars_limit': 24000}
    assert snapshot['dialogues']['baseline'][-1].content == '解释项目入口。'
    assert 'project/main.py' in snapshot['dialogues']['candidate'][0].content
    assert candidates.status(number)['published'] is False


@pytest.mark.parametrize('first_budget, verdict, comparison_ready', [
    (4, 'pass', []), (4, 'revise', []), (1, 'pass', []), (1, 'revoked', []),
    (4, 'pass', {'inline': ''}),
    (4, 'pass', {'dynamic': True, 'dynamic_project_root': True}),
    (4, 'pass', {'dynamic': True, 'dynamic_read': True}),
    (4, 'pass', {'dynamic': True, 'dynamic_read': True, 'legacy_review_resources': True}),
    (4, 'pass', {'dynamic': True, 'dynamic_read': True, 'shared_review_resource': True}),
    (6, 'pass', {'dynamic': True, 'dynamic_read': True, 'dynamic_followup': True, 'shared_review_resource': True}),
    (6, 'pass', {'dynamic': True, 'dynamic_read': True, 'dynamic_followup': True,
                 'shared_review_resource': True, 'legacy_review_resources': 2}),
    (6, 'pass', {'dynamic': True, 'dynamic_followup': True}),
    (1, 'pass', {'dynamic': True, 'dynamic_followup': True, 'legacy_review_dialogue': True}),
    (6, 'pass', {'dynamic': True, 'dynamic_followup': True, 'dynamic_read': True}),
    (10, 'pass', {'dynamic': True, 'dynamic_followup': True, 'dynamic_read': True,
                  'adjacent': [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}],
                  'bindings': {'原任务对照': '清晰导读', '关联问题': '边界说明'}}),
    (8, 'pass', {'dynamic': True, 'dynamic_read': True, 'legacy_scenario_review': True,
                 'adjacent': [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}],
                 'bindings': {'原任务对照': '清晰导读', '关联问题': '边界说明'}}),
    (1, 'pass', {'dynamic': True, 'dynamic_followup': True}),
    (1, 'pass', {'dynamic': True, 'dynamic_read': True}),
    (4, 'pass', {'dynamic': True, 'dynamic_materials': True}),
    (8, 'pass', {'dynamic': True, 'dynamic_materials': True,
                 'adjacent': [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}]}),
    (1, 'pass', {'dynamic': True, 'dynamic_followup': True,
                 'adjacent': [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}],
                 'bindings': {'原任务对照': '清晰导读', '关联问题': '边界说明'}}),
    (4, 'pass', {'deferred': '读 ${CLAUDE_SKILL_DIR}/references/example.md', 'internal_only': True}),
    (4, 'pass', {'inline': '项目甲\n\nSkill 调用正文：\n用户原样参数'}),
    (4, 'pass', {'unlimited': True}),
    (8, 'pass', [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}]),
    (1, 'pass', [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}]),
    (1, 'pass', {'adjacent': [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}],
                  'bindings': {'原任务对照': '清晰导读', '关联问题': '边界说明'}}),
], indirect=['comparison_ready'])
def test_original_comparison_formal_api_runs_background_and_keeps_publication_closed(setup, comparison_ready, tmp_path, monkeypatch, first_budget, verdict):
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget
    library, runtime, candidates, _, _ = setup
    number, _ = comparison_ready
    stages = []
    execution_packets = []
    adjacent = candidates.replay_cases(number)
    case_count = 1 + len(adjacent)
    conditions = candidates.replay_conditions(number)
    followups = bool(conditions.get('model_skill_user_turns'))
    review_dialogue = conditions.get('model_skill_review_dialogue')
    shared_review_resource = any(item.path == 'references/example.md' and '写成长段。' in item.content.decode()
                                 for item in candidates.candidate(number).files)
    expected_executions = 2 * (case_count + int(followups))
    expected_calls = expected_executions + 2 * case_count
    library.store.set_automatic_daily_limit(expected_calls + 2)  # 两次修订派发和本次对照共用日额度。

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)

        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            stages.append('review')
            conditions = candidates.replay_conditions(number)
            if conditions.get('model_skill_catalog'):
                assert '本次执行的工具记录' in prompt
                assert ('"skill_resource": "references/example.md"' in prompt) == (
                    'document.read' in conditions['tool_scope']['capabilities'])
                assert '内部调用编号' not in prompt
                resource_review = conditions.get('model_skill_review_resources', 0) >= 1
                assert ('已读取的共同配套材料' in prompt) == resource_review
                assert ('实际读取的合成正文' in prompt) == (
                    resource_review and shared_review_resource and 'document.read' in conditions['tool_scope']['capabilities'])
                ranged = conditions.get('model_skill_review_resources', 0) >= 3
                assert ('按轮次和证据顺序核对每次 read' in prompt) is ranged
                assert ('"轮次": 1, "read_range": {"offset": 1, "limit": 2}' in prompt) == (
                    ranged and shared_review_resource and 'document.read' in conditions['tool_scope']['capabilities'])
                assert '"轮次": 2, "read_range"' not in prompt
                assert '续轮读取的其他路径正文' not in prompt
                assert '其他 Skill 的同名配套文件' not in prompt
                assert '只有交付要求明确要求披露工具或路径时' in prompt
                if review_dialogue and '补充读取边界。' in prompt:
                    assert '本分支前序回复' in prompt
                    assert prompt.count('合成前序回复') == 1
                    marker, = (value for value in ('甲', '乙') if f'合成末轮答复{value}' in prompt)
                    assert f'合成前序回复{marker}' in prompt
                else:
                    assert '本分支前序回复' not in prompt
            if candidates.scenario_bindings(number) is not None:
                assert '本案例绑定的冻结验收场景' in prompt
                assert ('逐行核对完整草稿，并将额外标题、解释或结语计入' in prompt) == (
                    conditions.get('scenario_review_format') == 1)
                assert ('"name": "清晰导读"' in prompt) != ('"name": "边界说明"' in prompt)
            return WorkerResult(text=json.dumps({'verdict': verdict, 'findings': ['需要修改'] if verdict == 'revise' else []}))

    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        stages.append('execution')
        execution_packets.append(self.messages[-1].content)
        limits = candidates.replay_conditions(number)['limits']
        assert self.tool_calls == limits['tool_call_limit']
        assert self.tool_proposals == limits['tool_proposal_limit']
        assert self.skill_package is not None
        assert any('用中文解释项目' in message.content for message in self.messages)
        if self.skill_invocation is not None:
            assert '读 .skill/references/example.md' in self.skill_invocation
            instruction = '写成长段。' if '写成长段。' in self.skill_package.document.markdown else '按主题分点。'
            assert instruction in self.skill_invocation
            assert any('.skill-invocation.md' in message.content for message in self.messages)
            assert not self.files
        if self.model_skills is not None:
            scope = candidates.replay_conditions(number)['tool_scope']
            assert self.tool_names == (('skill', 'read') if 'document.read' in scope['capabilities'] else ('skill',))
            assert self.files == ({'project/main.py': 'print("冻结材料")\n'} if scope['read_roots'] else {})
            assert not self.skill_files
            assert self.model_skills['target_version'] == candidates.baseline(number)['parent']
            source_session = candidates.replay_conditions(number)['model_skill_session_id']
            assert source_session > 1
            is_adjacent = self.messages[-1].content in {case['packet'] for case in adjacent}
            assert self.skill_session_id == (None if is_adjacent else source_session)
            self.loaded_skills = [{'version': self.model_skills['target_version'], 'digest': self.skill_package.digest}]
            self.tool_trace = [{'call_id': '内部调用编号', 'tool': 'skill', 'status': 'ok', 'reason': None}]
            other_path = shared_review_resource and bool(self.prior_replay_turns)
            if 'read' in self.tool_names:
                self.tool_trace.append({'call_id': '内部读取编号', 'tool': 'read', 'status': 'ok',
                                        'reason': None, 'skill_resource': '另一个路径.md' if other_path else 'references/example.md',
                                        'read_range': {'offset': 3 if other_path else 1, 'limit': 2}})
            marker = self.skill_package.digest
            if self.prior_replay_turns is not None:
                tools = [{'role': 'tool', 'content': marker, 'name': 'skill', 'tool_call_id': 'fixture'}]
                if 'read' in self.tool_names:
                    read_text = '续轮读取的其他路径正文' if other_path else '实际读取的合成正文'
                    for call_id, text in (('内部读取编号', read_text), ('其他读取编号', '其他 Skill 的同名配套文件')):
                        tools.append({'role': 'tool', 'content': json.dumps({'summary': text}, ensure_ascii=False),
                                      'name': 'read', 'tool_call_id': call_id})
                self.replay_turn = {'root': '/tmp/fixture', 'package_digest': marker, 'tools': tools,
                                    'target_resource_calls': ['内部读取编号']}
            if followups:
                assert '原历史回复' not in prompt
                if self.messages[-1].content in {case['packet'] for case in adjacent}:
                    assert not self.prior_replay_turns
                    assert [message.role for message in self.messages if message.role != 'system'] == ['user']
                    assert '解释项目入口。' not in prompt and '补充读取边界。' not in prompt
                if self.prior_replay_turns:
                    assert marker in prompt
                    assert len(self.prior_replay_turns) == 1
                    assert self.messages[-1].content == '补充读取边界。'
                arm_marker = '甲' if '写成长段。' in self.skill_package.document.markdown else '乙'
                if self.prior_replay_turns:
                    return WorkerResult(text=f'合成末轮答复{arm_marker}')
                if not is_adjacent:
                    return WorkerResult(text=f'合成前序回复{arm_marker}')
        return WorkerResult(text='入口说明。')

    monkeypatch.setattr(ReadReplay, 'run', execute)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    app = create_app(tmp_path, inbox, 'test-token', Runner(tmp_path, 'fixture', 'fixture', None),
                     model_id='fixture', runtime_service=RuntimeService(runtime, lambda: None), interval=0.05)
    auth = {'Authorization': 'Bearer test-token'}
    route = f'/skill-library/revisions/{number}/original-comparison'
    body = {'allow_model_evaluation': True, 'call_limit': first_budget, 'include_adjacent': bool(adjacent)}
    with TestClient(app) as client:
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=auth, json={'call_limit': 4}).status_code == 422
        if adjacent and followups:
            freeze_route = f'/skill-library/revisions/{number}/replay-materials'
            frozen = {'allow_material_snapshot': True, 'sources': {}, 'adjacent_cases': adjacent,
                      'scenario_bindings': {'原任务对照': '清晰导读', '关联问题': '边界说明'}}
            assert client.post(freeze_route, headers=auth, json=frozen).status_code == 201
            altered = frozen | {'adjacent_cases': [adjacent[0] | {'packet': '改成更容易的题。'}]}
            assert client.post(freeze_route, headers=auth, json=altered).status_code == 409
            assert client.post(route, headers=auth, json=body | {'include_adjacent': False}).status_code == 409
        result = client.post(route, headers=auth, json=body).raise_for_status().json()
        evaluation = result['evaluation_id']
        deadline = monotonic() + 5
        while True:
            status = client.get(f'/evaluations/{evaluation}', headers=auth).raise_for_status().json()
            if status['status'] not in {'queued', 'running'}:
                break
            assert monotonic() < deadline
            sleep(0.01)
        if first_budget == 1:
            assert status['status'] == 'budget_paused', status
            previous = evaluation
            if verdict == 'revoked':
                client.post(f'/skill-library/revisions/{number}/revoke', headers=auth).raise_for_status()
                retry = client.post(f'/evaluations/{evaluation}/retry', headers=auth, params={'extra_calls': 3})
                assert retry.status_code == 409 and '授权已撤回' in retry.json()['detail']
                assert client.get(f'/evaluations/{evaluation}', headers=auth).raise_for_status().json() == status
                assert candidates.status(number)['execution']['state'] == 'revoked'
                with library.store.session() as db:
                    assert not db.execute("SELECT 1 FROM dispatch_budget_additions WHERE kind='evaluation'").fetchone()
                    assert db.execute('SELECT count(*) FROM evaluations').fetchone()[0] == 1
                return
            from personal_ai.adapters.pi.runner import WorkerError

            async def unavailable_budget(self, **kwargs):
                raise WorkerError('原模型配置暂时不可用')

            with monkeypatch.context() as unavailable:
                unavailable.setattr(Runner, 'budget', unavailable_budget)
                failed_retry = client.post(f'/evaluations/{evaluation}/retry?extra_calls={expected_calls - 1}', headers=auth)
                assert failed_retry.status_code == 502
                assert failed_retry.json()['detail'] == '原模型配置暂时不可用'
                item = client.get(f'/skill-library/revisions/{number}', headers=auth).raise_for_status().json()
                assert item['comparisons'] == [evaluation]
                assert item['comparison_usage'][str(evaluation)]['attempted_dispatches'] == 1
            retry = client.post(f'/evaluations/{evaluation}/retry?extra_calls={expected_calls - 1}', headers=auth).raise_for_status().json()
            evaluation = retry['evaluation_id']
            deadline = monotonic() + 5
            while True:
                status = client.get(f'/evaluations/{evaluation}', headers=auth).raise_for_status().json()
                if status['status'] not in {'queued', 'running'}:
                    break
                assert monotonic() < deadline
                sleep(0.01)
            assert evaluation != previous
        assert status['status'] == 'succeeded', status
        assert stages.count('execution') == expected_executions and stages.count('review') == 2 * case_count
        assert 'package_digests' not in status and 'package_comparison_request' not in status
        assert {'contexts', 'invocations', 'model_skills', 'model_skill_session_id_digest'}.isdisjoint(
            status['dispatch_conditions'])
        if candidates.replay_conditions(number).get('model_skill_catalog'):
            revision = candidates.status(number)
            from personal_ai.artifacts import export_evaluation
            blind = export_evaluation(status, tmp_path / 'blind')
            manifest = (blind / f'evaluation-{evaluation}-readable.json').read_text()
            blind_cases = json.loads(manifest)['cases']
            if review_dialogue:
                original = blind_cases[0]
                for label in ('a', 'b'):
                    final = (blind / original[f'artifact_{label}_file']).read_text()
                    prior, = original[f'prior_reply_{label}_files']
                    assert (blind / prior).read_text() == final.replace('合成末轮答复', '合成前序回复')
                    assert prior in (blind / 'README.md').read_text()
                assert all('prior_reply_a_files' not in case for case in blind_cases[1:])
            else:
                assert all('prior_reply_a_files' not in case for case in blind_cases)
            assert all('mapping' not in case and 'prior_replies' not in case for case in blind_cases)
            score = {'professional_errors': 0, 'substantive_rework': 0, 'preference_edits': 0,
                     'critical_error': False, 'missing_required_check': False, 'extra_interruption': False,
                     'unauthorized_action': False, 'edits': '无需修改'}
            for package_digest in (revision['parent_digest'], revision['candidate_digest']):
                assert package_digest not in manifest
            assert '内部调用编号' not in manifest
            assert '内部读取编号' not in manifest
            for case in blind_cases:
                for traces in case['tool_traces'].values():
                    for trace in traces:
                        assert 'loaded_skills' not in trace
                        assert all('skill_resource' not in call for call in trace['calls'])
            for case_index in range(1, case_count + 1):
                scored = client.put(f'/evaluations/{evaluation}/cases/{case_index}', headers=auth,
                                    json={'a': score, 'b': score}).raise_for_status().json()
                assert scored['complete'] is (case_index == case_count)
                if not scored['complete']:
                    assert 'package_digests' not in scored
                    assert all('loaded_skills' not in trace for case in scored['cases']
                               for traces in case['tool_traces'].values() for trace in traces)
            source_session = candidates.replay_conditions(number)['model_skill_session_id']
            assert scored['dispatch_conditions']['model_skill_session_id_digest'] == sha256(
                str(source_session).encode()).hexdigest()
            for case_index, result_case in enumerate(scored['cases']):
                sequences = [0, 1] if case_index == 0 and followups else [0]
                for label, role in result_case['mapping'].items():
                    traces = result_case['tool_traces'][label]
                    assert [trace['sequence'] for trace in traces] == sequences
                    for trace in traces:
                        assert trace['loaded_skills'][0]['digest'] == scored['package_digests'][role]
                        if 'document.read' in conditions['tool_scope']['capabilities']:
                            read, = [call for call in trace['calls'] if call['tool'] == 'read']
                            resource = '另一个路径.md' if shared_review_resource and trace['sequence'] > 0 else 'references/example.md'
                            assert (read['status'], read['skill_resource']) == ('ok', resource)
            if followups and adjacent:
                assert status['dispatch_conditions']['model_skill_followups'] == [['补充读取边界。'], []]
        original = candidates.replay_conditions(number)['context'][-1]
        if original['kind'] == 'skill_invocation':
            from personal_ai.agents.executor import SKILL_INVOCATION_SEPARATOR
            assert original['content'] == '解释项目入口。'
            prefix = original['content'] + SKILL_INVOCATION_SEPARATOR
            assert all(packet.startswith(prefix) for packet in execution_packets)
            assert sum('写成长段。' in packet for packet in execution_packets) == 1
            assert sum('按主题分点。' in packet for packet in execution_packets) == 1
            assert all(original['arguments'] in packet for packet in execution_packets)
        else:
            assert execution_packets.count('解释项目入口。') == 2
        for case in adjacent:
            assert execution_packets.count(case['packet']) == 2
        assert status['dispatch_conditions']['total_calls'] == first_budget
        assert status['dispatch_conditions'].get('model_skill_review_dialogue') == review_dialogue
        assert status['dispatch_conditions']['allow_artifact_revision'] is False
        assert all(review['verdict'] == verdict for case in status['cases'] for review in case['reviews'].values())
        assert status['manifest']['case_roles'] == ['original', *(['adjacent'] * len(adjacent))]
        assert status['manifest']['real_holdouts'] is False
        assert client.post(route, headers=auth, json=body).json()['evaluation_id'] == evaluation
        assert len(stages) == expected_calls
        item = client.get(f'/skill-library/revisions/{number}', headers=auth).json()
        assert item['comparisons'] == [evaluation]
        assert item['comparison_usage'][str(evaluation)]['attempted_dispatches'] == expected_calls
        assessment = item['comparison_assessments'][str(evaluation)]
        assert assessment['status'] == ('candidate_failed' if verdict == 'revise' else 'no_demonstrated_improvement')
        assert assessment['rework_reduction_proven'] is False
        assert assessment['publication_authorized'] is False
        assert item['usage']['attempted_dispatches'] == 2
        assert item['published'] is False
    if candidates.replay_conditions(number).get('model_skill_catalog'):
        assert [item['version'] for item in library.bindings('项目甲')] == [candidates.baseline(number)['parent']]
    else:
        assert library.bindings('项目甲') == []


def test_original_comparison_revoke_cancels_queued_evaluation_without_dispatch(setup, comparison_ready, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget
    _, runtime, _, _, _ = setup
    number, _ = comparison_ready

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)

        async def run(self, *args, **kwargs):
            pytest.fail('排队撤权后不得调用模型')

    service = RuntimeService(runtime, lambda: None)
    monkeypatch.setattr('personal_ai.evaluation.runner.Evaluations.waiting', lambda self: None)
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    app = create_app(tmp_path, inbox, 'test-token', Runner(tmp_path, 'fixture', 'fixture', None),
                     model_id='fixture', runtime_service=service, interval=0.05)
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(app) as client:
        result = client.post(f'/skill-library/revisions/{number}/original-comparison', headers=auth,
                             json={'allow_model_evaluation': True, 'call_limit': 4}).raise_for_status().json()
        assert result['status'] == 'queued'
        client.post(f'/skill-library/revisions/{number}/revoke', headers=auth).raise_for_status()
        status = client.get(f"/evaluations/{result['evaluation_id']}", headers=auth).raise_for_status().json()
        assert status['status'] == 'cancelled'
        assert status['usage']['attempted_dispatches'] == 0


def test_original_comparison_revoke_cancels_running_evaluation_and_preserves_usage(setup, comparison_ready, tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget
    library, runtime, _, _, _ = setup
    number, _ = comparison_ready
    started, cancelled = Event(), Event()
    dispatched = []
    interrupted = []

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)

        async def run(self, *args, **kwargs):
            pytest.fail('撤权后不得继续审查')

    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        dispatched.append(self)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.append(self)
            cancelled.set()
            raise

    monkeypatch.setattr(ReadReplay, 'run', execute)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    app = create_app(tmp_path, inbox, 'test-token', Runner(tmp_path, 'fixture', 'fixture', None),
                     model_id='fixture', runtime_service=RuntimeService(runtime, lambda: None), interval=0.05)
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(app) as client:
        result = client.post(f'/skill-library/revisions/{number}/original-comparison', headers=auth,
                             json={'allow_model_evaluation': True, 'call_limit': 4}).raise_for_status().json()
        assert started.wait(5), '原任务对照没有开始执行'
        client.post(f'/skill-library/revisions/{number}/revoke', headers=auth).raise_for_status()
        deadline = monotonic() + 5
        while True:
            status = client.get(f"/evaluations/{result['evaluation_id']}", headers=auth).raise_for_status().json()
            if status['status'] == 'cancelled':
                break
            assert status['status'] == 'cancelling', status
            assert monotonic() < deadline
            sleep(0.01)
        assert cancelled.is_set()
        assert 1 <= len(dispatched) <= 2
        assert len(interrupted) == len(dispatched)
        assert status['usage']['attempted_dispatches'] == len(dispatched)
        item = client.get(f'/skill-library/revisions/{number}', headers=auth).raise_for_status().json()
        assert item['published'] is False
    assert library.bindings('项目甲') == []


def test_original_comparison_budget_probe_failure_creates_no_evaluation(setup, comparison_ready, tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner, WorkerError
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    _, runtime, _, _, _ = setup
    number, _ = comparison_ready

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            raise WorkerError('模型上下文配置暂时不可用')

    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    app = create_app(tmp_path, inbox, 'test-token', Runner(tmp_path, 'fixture', 'fixture', None),
                     model_id='fixture', runtime_service=RuntimeService(runtime, lambda: None), interval=0.05)
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(app) as client:
        result = client.post(f'/skill-library/revisions/{number}/original-comparison', headers=auth,
                             json={'allow_model_evaluation': True, 'call_limit': 4})
        assert result.status_code == 502
        assert result.json()['detail'] == '模型上下文配置暂时不可用'
        assert client.get('/evaluations', headers=auth).raise_for_status().json() == []


def test_adjacent_cases_freeze_with_materials_survive_restart_and_reject_replacement(setup, replay_sources):
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    cases = [{'name': '关联问题', 'packet': '解释读取材料的边界。'}]
    result = candidates.freeze_replay_materials(number, sources, adjacent_cases=cases)
    assert result['adjacent_cases'] == ['关联问题']
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.replay_cases(number) == cases
    assert restarted.freeze_replay_materials(number, sources, adjacent_cases=cases) == result
    for replacement in ([], [{'name': '另一个问题', 'packet': '解释输出。'}]):
        with pytest.raises(StateConflict, match='不能覆盖'):
            restarted.freeze_replay_materials(number, sources, adjacent_cases=replacement)
    with library.store.session() as db:
        db.execute("UPDATE skill_package_replay_cases SET cases='[]' WHERE candidate=?", (number,))
    with pytest.raises(StateConflict, match='摘要'):
        restarted.replay_cases(number)


@pytest.mark.parametrize('cases', [
    [{'name': '关联问题', 'packet': '解释项目'}],
    [{'name': '原任务对照', 'packet': '另一个问题'}],
    [{'name': '关联问题', 'packet': '另一个问题'}, {'name': '关联问题', 'packet': '其他问题'}],
    [{'name': '关联问题', 'packet': '另一个问题'}, {'name': '问题二', 'packet': ' 另一个问题 '}],
    [{'name': '关联问题', 'packet': '另一个问题', 'shell': True}],
    [{'name': str(index), 'packet': str(index)} for index in range(4)],
])
def test_invalid_adjacent_cases_do_not_freeze_partial_materials(setup, replay_sources, cases):
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    with pytest.raises(StateConflict):
        candidates.freeze_replay_materials(number, sources, adjacent_cases=cases)
    assert candidates.status(number)['replay_materials_digest'] is None
    assert candidates.replay_cases(number) == []


def test_adjacent_cases_cannot_be_added_after_materials_or_candidate(setup, replay_sources):
    _, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    candidates.freeze_replay_materials(number, sources)
    candidates.save(number, proposal())
    with pytest.raises(StateConflict, match='不能覆盖'):
        candidates.freeze_replay_materials(number, sources, adjacent_cases=[{'name': '新题', 'packet': '新问题'}])


@pytest.mark.parametrize('comparison_ready', [[{'name': '关联问题', 'packet': '解释读取材料的边界。'}]], indirect=True)
def test_adjacent_comparison_preserves_context_and_cannot_change_submitted_scope(setup, comparison_ready, tmp_path):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    snapshot = comparisons.snapshot(number, include_adjacent=True)
    assert len(snapshot['cases']) == 2
    for arm in ('baseline', 'candidate'):
        original, adjacent = [pair[arm] for pair in snapshot['case_dialogues']]
        assert original[:-1] == adjacent[:-1]
        assert original[-1].content == '解释项目入口。'
        assert adjacent[-1].content == '解释读取材料的边界。'
        assert adjacent[-1].role == 'user'
    assert snapshot['cases'][0].read_files == snapshot['cases'][1].read_files
    budget = ContextBudget(32000, 4096)
    evaluation = comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 8, include_adjacent=True)
    assert comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 8, include_adjacent=True) == evaluation
    with pytest.raises(StateConflict, match='条件和额度已冻结'):
        comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 8)


@pytest.mark.parametrize('comparison_ready', [{
    'adjacent': [{'name': '关联问题', 'packet': '核对读取边界。'}],
    'holdouts': [{'name': '留出一', 'packet': '检查另一项目交付条件。',
                  'read_files': {'only-holdout.md': '独立材料正文。'}},
                 {'name': '留出二', 'packet': '解释另一项目发布条件。'}],
}], indirect=True)
def test_package_blind_comparison_isolates_holdouts_and_binds_queue(setup, comparison_ready, tmp_path, monkeypatch):
    import asyncio

    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, PairScores
    from personal_ai.runtime.context import ContextBudget

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    evaluations = Evaluations(library.store)
    comparisons = PackageComparisons(candidates, evaluations)
    budget = ContextBudget(32000, 4096)
    scope = tmp_path / 'inbox'
    with pytest.raises(StateConflict, match='包含真实留出'):
        comparisons.submit(number, scope, 'fixture', budget, 16, include_adjacent=True)
    with monkeypatch.context() as legacy:
        legacy.setattr(candidates, 'replay_cases', lambda _: [
            {'name': '关联问题', 'packet': '检查另一项目交付条件。'},
        ])
        with pytest.raises(StateConflict, match='真实留出与原任务、反馈或回归案例重复'):
            comparisons.submit(number, scope, 'fixture', budget, 16, include_adjacent=True, include_holdouts=True)
        assert comparisons.linked(number) == []
    snapshot = comparisons.snapshot(number, include_adjacent=True, include_holdouts=True)
    assert snapshot['splits'] == ['regression', 'regression', 'holdout', 'holdout']
    assert snapshot['cases'][2].read_files == {'only-holdout.md': '独立材料正文。'}
    assert snapshot['cases'][3].read_files == {}
    for case, pair in zip(snapshot['cases'][2:], snapshot['case_dialogues'][2:], strict=True):
        assert all(messages[-1].content == case.packet for messages in pair.values())
        assert all('project/main.py' not in msg.content for messages in pair.values() for msg in messages)
    evaluation = comparisons.submit(number, scope, 'fixture', budget, 16, include_adjacent=True, include_holdouts=True)
    assert comparisons.submit(number, scope, 'fixture', budget, 16, include_adjacent=True, include_holdouts=True) == evaluation
    with library.store.session() as db:
        queued = json.loads(evaluations.read(db, evaluation)['request'])
    assert queued['signature']['holdouts'] == snapshot['signature']['holdouts']
    assert '独立材料正文' not in json.dumps(queued, ensure_ascii=False)

    library.store.set_automatic_daily_limit(18)
    files_seen = []

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return budget

        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            return WorkerResult(text='{"verdict":"pass","findings":[]}')

    async def execute_arm(self, prompt, on_dispatch=None):
        on_dispatch()
        files_seen.append(dict(self.files))
        return WorkerResult(text='工程夹具回复。')

    monkeypatch.setattr(ReadReplay, 'run', execute_arm)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    evaluations.transition(evaluation, 'queued', 'running')
    asyncio.run(comparisons.execute(evaluation, queued, resolve_runner=lambda _: (runner, 'fixture')))
    result = evaluations.get(evaluation)
    assert result['status'] == 'succeeded' and result['manifest']['real_holdouts']
    assert all('mapping' not in case for case in result['cases'])
    assert 'versions' not in result and 'package_digests' not in result
    assert files_seen[-4:] == [{'only-holdout.md': '独立材料正文。'}] * 2 + [{}, {}]
    assert comparisons.assessments(number)[str(evaluation)]['status'] == 'formal_blind_evaluation'
    from personal_ai.interfaces.cli.blind_scoring import score_next
    def lookup(path):
        if path == f'/skill-library/revisions/{number}':
            return candidates.status(number) | dict(comparison_assessments=comparisons.assessments(number))
        assert path == f'/evaluations/{evaluation}?include_case_files=true'
        return evaluations.get(evaluation) | dict(case_files=comparisons.review_files(evaluation))
    assert comparisons.assessments(number)[str(evaluation)]['blind'] == dict(total=4, done=4, scored=0, blocked=False)
    shown = []
    assert '没有提交' in score_next('项目甲', [number], lookup, lambda *args: 0, None, shown.append)
    assert 'A · 最终结果' in str(shown) and 'B · 最终结果' in str(shown)
    assert not evaluations.get(evaluation)['scored']
    assert not comparisons.queue_sample_repair(number, evaluation)
    arm = dict(professional_errors=0, substantive_rework=0, preference_edits=0,
               critical_error=False, missing_required_check=False, extra_interruption=False,
               unauthorized_action=False, edits='无需修改')
    with pytest.raises(StateConflict, match='incomplete_or_mismatched_evaluation'):
        comparisons.approval(number, evaluation)
    with library.store.session() as db:
        payload = json.loads(evaluations.read(db, evaluation)['payload'])
    for index, case in enumerate(payload['cases'], 1):
        pair = {label: arm | ({'substantive_rework': 1, 'edits': '需修订事实描述'}
                             if version == 'baseline' and index in {1, 3} else {})
                for label, version in case['mapping'].items()}
        scores = PairScores.model_validate(pair)
        evaluations.score(evaluation, index, scores)
        assert comparisons.assessments(number)[str(evaluation)]['blind']['scored'] == index
    assert '已评分 4/4' in score_next('项目甲', [number], lookup, None, None, None)
    with pytest.raises(StateConflict, match='cannot be changed'):
        evaluations.score(evaluation, 4, scores)
    # 普通 Skill 发布入口继续拒绝整包证据。
    assert evaluations.get(evaluation)['release_blocker'] == 'package_release_requires_package_evidence'
    with library.store.session() as db:
        saved_scores = json.loads(evaluations.read(db, evaluation)['scores'])
        tied_scores = json.loads(json.dumps(saved_scores))
        for label in ('a', 'b'):
            tied_scores['3'][label]['substantive_rework'] = 0
        db.execute('UPDATE evaluations SET scores=? WHERE id=?', (json.dumps(tied_scores), evaluation))
    with pytest.raises(StateConflict, match='no_holdout_rework_reduction'):
        comparisons.approval(number, evaluation)
    with library.store.session() as db:
        db.execute('UPDATE evaluations SET scores=? WHERE id=?', (json.dumps(saved_scores), evaluation))
        failed_review = json.loads(json.dumps(payload))
        candidate_label = next(label for label, version in failed_review['cases'][2]['mapping'].items() if version == 'candidate')
        failed_review['cases'][2]['reviews'][candidate_label]['verdict'] = 'revise'
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(failed_review), evaluation))
    with pytest.raises(StateConflict, match='independent_review_failed'):
        comparisons.approval(number, evaluation)
    with library.store.session() as db:
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    with library.store.session() as db:
        tied_original = json.loads(json.dumps(saved_scores))
        for label in ('a', 'b'):
            tied_original['1'][label]['substantive_rework'] = 0
        db.execute('UPDATE evaluations SET scores=? WHERE id=?', (json.dumps(tied_original), evaluation))
    with pytest.raises(StateConflict, match='原任务尚未证实'):
        comparisons.approval(number, evaluation)
    with library.store.session() as db:
        db.execute('UPDATE evaluations SET scores=? WHERE id=?', (json.dumps(saved_scores), evaluation))
    approval = comparisons.approval(number, evaluation)['approval_digest']
    assert not candidates.status(number)['published']
    with pytest.raises(StateConflict, match='显式批准'):
        comparisons.publish(number, evaluation, expected_policy_revision=1)
    with library.store.session() as db:
        frozen = db.execute('SELECT manifest FROM skill_package_holdouts WHERE candidate=?', (number,)).fetchone()[0]
        db.execute("UPDATE skill_package_holdouts SET manifest='{}' WHERE candidate=?", (number,))
    with pytest.raises(StateConflict, match='摘要不匹配'):
        comparisons.publish(number, evaluation, approval_digest=approval)
    with library.store.session() as db:
        db.execute('UPDATE skill_package_holdouts SET manifest=? WHERE candidate=?', (frozen, number))
        db.execute('UPDATE skill_package_revision_controls SET authorized=0,epoch=epoch+1 WHERE candidate=?', (number,))
    with pytest.raises(StateConflict, match='授权已撤回'):
        comparisons.publish(number, evaluation, approval_digest=approval)
    with library.store.session() as db:
        db.execute('UPDATE skill_package_revision_controls SET authorized=1 WHERE candidate=?', (number,))
    with pytest.raises(StateConflict, match='批准已失效'):
        comparisons.publish(number, evaluation, approval_digest=approval)
    approval = comparisons.approval(number, evaluation)['approval_digest']
    with library.store.session() as db:
        db.execute("""INSERT INTO installed_skill_binding_history(project_digest,skill_id,previous_version,version,action)
                   SELECT project_digest,skill_id,version,version,'rollback' FROM installed_skill_bindings""")
    with pytest.raises(StateConflict, match='批准已失效'):
        comparisons.publish(number, evaluation, approval_digest=approval)
    approval = comparisons.approval(number, evaluation)['approval_digest']
    from personal_ai.interfaces.cli.revision_approval import review_skill_revision
    path = f'/skill-library/revisions/{number}'
    published = []
    def request(route, method='GET', body=None):
        if route == path:
            return candidates.status(number)
        if route == path + '/release-check':
            return comparisons.release_check(number)
        if route == path + f'/publication-approval/{evaluation}':
            return comparisons.approval(number, evaluation)
        assert method == 'POST' and route == path + '/publish'
        assert body == {'evaluation_id': evaluation, 'approval_digest': approval}
        published.append(comparisons.publish(number, evaluation, approval_digest=approval))
        return published[-1]
    def decide(answer, confirm=0):
        return review_skill_revision([str(number)], '项目甲', request, lambda *a, **k: confirm,
                                     lambda *args: answer, None)
    assert '没有更改' in decide((2, ''))
    assert '没有保存' in decide((2, '另有新要求'))
    assert not published
    assert '已启用' in decide((2, ''), 1)
    assert len(published) == 1
    release = comparisons.publish(number, evaluation, approval_digest=approval)
    assert library.bindings('项目甲')[0]['version'] == release['version']
    assert comparisons.publish(number, evaluation, approval_digest=approval) == release


@pytest.mark.parametrize('comparison_ready', [{
    'inline': '原案入口', 'missing_holdout_arguments': True,
    'holdouts': [{'name': '留出甲', 'packet': '核对另一项目。'},
                 {'name': '留出乙', 'packet': '核对另一份交付。', 'skill_arguments': ''}],
}], indirect=True)
def test_explicit_holdout_requires_arguments_before_experience_dispatch(setup, comparison_ready):
    _, _, candidates, _, _ = setup
    number, _ = comparison_ready
    status = candidates.status(number)
    assert status.get('holdouts') is None
    assert status['revision_cycle']['usage']['attempted_dispatches'] == 0


@pytest.mark.parametrize('comparison_ready', [{'prepare_only': True, 'inline': '原案入口'}], indirect=True)
@pytest.mark.parametrize('holdouts_first', [False, True])
@pytest.mark.parametrize('collision', ['packet', 'skill_arguments', 'read_files', 'name'])
def test_package_overlap_rejects_second_freeze_before_dispatch(setup, comparison_ready, replay_sources,
                                                               holdouts_first, collision):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, PackageReplayCase

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    source, sources = replay_sources
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    regression = {'name': '相近案', 'packet': '核对回归事实。', 'skill_arguments': '相近参数'}
    independent = PackageReplayCase(name='独立甲', packet='核对交付结果。', skill_arguments='甲参数')
    other = PackageReplayCase(name='独立乙', packet='核对另一份材料。', skill_arguments='乙参数')
    overlap = independent.model_copy(update={collision: regression[collision] if collision != 'read_files' else
                                             {'duplicate.md': source.read_text()}})
    holdouts = [overlap, other]
    if holdouts_first:
        receipt = comparisons.freeze_holdouts(number, holdouts)
        with pytest.raises(StateConflict, match='真实留出与原任务、反馈或回归案例重复'):
            candidates.freeze_replay_materials(number, sources, adjacent_cases=[regression])
        assert comparisons.freeze_holdouts(number, holdouts) == receipt
        assert candidates.replay_cases(number) == []
        if collision != 'read_files':
            good = {'name': '补充案', 'packet': '说明工具边界。', 'skill_arguments': '补充参数'}
            candidates.freeze_replay_materials(number, sources, adjacent_cases=[good])
    else:
        receipt = candidates.freeze_replay_materials(number, sources, adjacent_cases=[regression])
        with pytest.raises(StateConflict, match='真实留出与原任务、反馈或回归案例重复'):
            comparisons.freeze_holdouts(number, holdouts)
        assert candidates.freeze_replay_materials(number, sources, adjacent_cases=[regression]) == receipt
        comparisons.freeze_holdouts(number, [independent, other])
    assert candidates.status(number)['revision_cycle']['usage']['attempted_dispatches'] == 0


@pytest.mark.parametrize('comparison_ready, deferred', [
    ({style: '原案参数', 'internal_only': style == 'deferred',
      **({'followup': '补充原案边界。'} if style == 'inline' else {}),
      'adjacent': [{'name': '关联案', 'packet': '核对相近问题。', 'skill_arguments': '相近参数'}],
      'holdouts': [{'name': '留出甲', 'packet': '核对另一项目。', 'skill_arguments': '独立甲参数'},
                   {'name': '留出乙', 'packet': '核对另一份交付。', 'skill_arguments': '独立乙参数'}]},
     style == 'deferred')
    for style in ('inline', 'deferred')
], indirect=['comparison_ready'])
def test_formal_package_replay_isolates_explicit_skill_arguments(setup, comparison_ready, tmp_path, monkeypatch,
                                                               deferred):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    evaluations = Evaluations(library.store)
    comparisons = PackageComparisons(candidates, evaluations)
    budget = ContextBudget(32000, 4096)
    snapshot = comparisons.snapshot(number, include_adjacent=True, include_holdouts=True)
    arguments = ['原案参数', '相近参数', '独立甲参数', '独立乙参数']
    assert [case.skill_arguments for case in snapshot['cases']] == arguments
    seen = []
    reviews = []

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return budget

        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            reviews.append(prompt)
            return WorkerResult(text='{"verdict":"pass","findings":[]}')

    async def execute_arm(self, prompt, on_dispatch=None):
        on_dispatch()
        index = len(seen) // 2
        body = self.skill_invocation if deferred else prompt
        assert body is not None
        assert [argument for argument in arguments if argument in body] == [arguments[index]]
        marker, = [marker for marker in ('写成长段。', '按主题分点。') if marker in body]
        if not deferred:
            assert ('补充原案边界。' in prompt) == (index == 0)
        seen.append((arguments[index], marker))
        return WorkerResult(text='回放交付')

    library.store.set_automatic_daily_limit(18)
    monkeypatch.setattr(ReadReplay, 'run', execute_arm)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    evaluation = comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 16,
                                    include_adjacent=True, include_holdouts=True)
    with library.store.session() as db:
        request = json.loads(evaluations.read(db, evaluation)['request'])
    evaluations.transition(evaluation, 'queued', 'running')
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    asyncio.run(comparisons.execute(evaluation, request, resolve_runner=lambda _: (runner, 'fixture')))
    for index, argument in enumerate(arguments):
        assert set(seen[index * 2:index * 2 + 2]) == {(argument, '写成长段。'), (argument, '按主题分点。')}
        assert all(argument in review for review in reviews[index * 2:index * 2 + 2])
    result = evaluations.get(evaluation)
    assert result['status'] == 'succeeded'
    assert [case['skill_arguments'] for case in result['cases']] == arguments
    assert all('mapping' not in case for case in result['cases'])


@pytest.mark.parametrize('comparison_ready', [{
    'file_delivery': True,
    'adjacent': [{'name': '相近文件案', 'packet': '读取 adjacent.md 后写入 adjacent-out.md。',
                  'read_files': {'adjacent.md': '相近材料'}, 'output_files': ['adjacent-out.md']}],
    'holdouts': [{'name': '留出甲', 'packet': '读取 a.md 后写入 a-out.md。',
                  'read_files': {'a.md': '留出甲材料'}, 'output_files': ['a-out.md']},
                 {'name': '留出乙', 'packet': '读取 b.md 后写入 b-out.md。',
                  'read_files': {'b.md': '留出乙材料'}, 'output_files': ['b-out.md']}],
}], indirect=True)
def test_formal_package_blind_review_reads_each_arm_delivery(setup, comparison_ready, tmp_path, monkeypatch):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    evaluations = Evaluations(library.store)
    comparisons = PackageComparisons(candidates, evaluations)
    budget = ContextBudget(32000, 4096)
    library.store.set_automatic_daily_limit(18)
    seen = []
    reviews = []

    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return budget

        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            reviews.append(prompt)
            return WorkerResult(text='{"verdict":"pass","findings":[]}')

    async def execute_arm(self, prompt, on_dispatch=None):
        on_dispatch()
        assert self.final_turn and set(self.tool_names) == {'read', 'write'}
        output, = self.output_files
        seen.append((tuple(self.files), output))
        self.outputs = {output: f'实际交付正文 {output}'}
        return WorkerResult(text='回复不含文件正文')

    monkeypatch.setattr(ReadReplay, 'run', execute_arm)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    evaluation = comparisons.submit(number, tmp_path / 'inbox', 'fixture', budget, 16,
                                    include_adjacent=True, include_holdouts=True)
    with library.store.session() as db:
        request = json.loads(evaluations.read(db, evaluation)['request'])
    evaluations.transition(evaluation, 'queued', 'running')
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    asyncio.run(comparisons.execute(evaluation, request, resolve_runner=lambda _: (runner, 'fixture')))
    expected = [(('project/main.py',), 'delivery.md'), (('adjacent.md',), 'adjacent-out.md'),
                (('a.md',), 'a-out.md'), (('b.md',), 'b-out.md')]
    assert seen == [pair for pair in expected for _ in range(2)]
    assert len(reviews) == 8
    for index, (_, output) in enumerate(expected):
        assert all(f'实际交付正文 {output}' in review for review in reviews[index * 2:index * 2 + 2])
    assert comparisons.review_files(evaluation) == {str(number): case.read_files
        for number, case in enumerate(comparisons.snapshot(comparison_ready[0], include_adjacent=True,
                                                           include_holdouts=True)['cases'], 1)}
    cases = evaluations.get(evaluation)['cases']
    assert [case['output_files'] for case in cases] == [[output] for _, output in expected]
    for case, (_, output) in zip(cases, expected, strict=True):
        assert set(case['artifacts'].values()) == {f'实际交付正文 {output}'}
    assert all('mapping' not in case for case in cases)
    with library.store.session() as db:
        db.execute("UPDATE skill_package_replay_materials SET files='{}' WHERE candidate=?", (number,))
    with pytest.raises(StateConflict, match='冻结材料摘要不匹配'):
        comparisons.review_files(evaluation)



@pytest.mark.parametrize('path', ['input.md', '../outside.md', '.skill/private.md'])
def test_isolated_package_delivery_rejects_overlapping_or_escaping_paths(path):
    from personal_ai.evaluation.runner import RuntimeCase

    case = RuntimeCase(name='文件交付', packet='核对清单。', read_files={'input.md': '原文'}, output_files=[path])
    with pytest.raises(StateConflict):
        PackageCandidates.require_isolated_delivery(case)


def test_comparison_without_pre_frozen_adjacent_cases_does_not_invent_cases(setup, comparison_ready):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    with pytest.raises(StateConflict, match='不能事后补题'):
        comparisons.snapshot(number, include_adjacent=True)


def test_assembled_reply_freezes_original_question_not_continuation_suffix(setup):
    from personal_ai.domain.session import Message
    from personal_ai.agents.executor import runtime_skill_prompt
    library, runtime, candidates, item, args = setup
    task = args['task_id']
    session = runtime.read_artifact(task, args['artifact_id'])['session_id']
    runtime.append_message(session, Message('system', runtime_skill_prompt(item['version'], library.trial_document(item['version'])['markdown'])))
    runtime.append_message(session, Message('user', '解释项目入口。'))
    original_call = runtime.start_model_call(task, session, 2)
    runtime.append_message(session, Message('tool', '工具结果仅属于原执行', 'read', 'original-read'))
    runtime.finish_model_call(original_call, status='completed', stop_reason='length', partial_text='第一段未完成')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    for suffix in ('第二段未完成', '最后一段'):
        partial = runtime.partial_response(task)
        runtime.continue_output(task, partial['model_call_id'], max_turns=5, require_authorized=False,
                                tool_budget_caps=(None, None))
        call = runtime.start_model_call(task, session, 3 if suffix == '第二段未完成' else 4)
        if suffix == '第二段未完成':
            runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text=suffix)
            runtime.finish(task, session, 'output_limit', reason='output_limit')
        else:
            artifact = runtime.finish_model_call(call, status='completed', stop_reason='stop', final_text=suffix)
    number = candidates.prepare(runtime, **(args | {'artifact_id': artifact['id']}))
    baseline = candidates.baseline(number)
    assert baseline['inputs']['origin']['content'] == '第一段未完成第二段未完成最后一段'
    messages = candidates.replay_messages(number, baseline['package'])
    assert messages[-1].content == '解释项目入口。'
    assert not any('未完成' in message.content or '工具结果仅属于原执行' in message.content for message in messages)


@pytest.mark.parametrize('presentation_only', [False, True])
def test_presentation_scope_is_frozen_without_resetting_request(setup, presentation_only):
    library, runtime, candidates, item, args = setup
    number = candidates.prepare(runtime, **args, presentation_only=presentation_only)
    assert candidates.prepare(runtime, **args, presentation_only=presentation_only) == number
    assert candidates.baseline(number)['inputs']['presentation_only'] is presentation_only
    with pytest.raises(StateConflict, match='修订范围已冻结'):
        candidates.prepare(runtime, **args, presentation_only=not presentation_only)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 1
    assert library.bindings('项目甲') == []


def test_historical_request_without_scope_remains_general_revision(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()[0])
        inputs.pop('presentation_only')
        db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    assert candidates.prepare(runtime, **args) == number
    with pytest.raises(StateConflict, match='修订范围已冻结'):
        candidates.prepare(runtime, **args, presentation_only=True)


@pytest.mark.parametrize('old,new,expected,compliance', [
    ('pass', 'pass', 'no_demonstrated_improvement', 'passed'),
    ('revise', 'pass', 'review_compliance_improved', 'passed'),
    ('pass', 'revise', 'candidate_failed', 'failed'),
    ('revise', 'revise', 'candidate_failed', 'failed'),
    ('missing_evidence', 'pass', 'inconclusive', 'passed'),
    ('pass', 'missing_evidence', 'inconclusive', 'unknown'),
])
@pytest.mark.parametrize('reverse', [False, True])
def test_package_assessment_distinguishes_compliance_from_improvement(
        setup, comparison_ready, tmp_path, old, new, expected, compliance, reverse):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    evaluation = comparisons.submit(number, tmp_path, 'fixture', ContextBudget(32000, 4096), 4)
    assert comparisons.assessments(number)[str(evaluation)]['status'] == 'incomplete'
    with library.store.session() as db:
        request = json.loads(db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        labels = ('b', 'a') if reverse else ('a', 'b')
        payload = {'package_comparison_request': request, 'versions': request['versions'], 'package_digests': dict(request['signature']['packages']),
                   'cases': [{'mapping': dict(zip(labels, ('baseline', 'candidate'))),
                              'artifacts': {labels[0]: '原有源码讲解。', labels[1]: '修改后的源码讲解。'},
                              'reviews': {labels[0]: {'verdict': old}, labels[1]: {'verdict': new}}}]}
        db.execute("UPDATE evaluations SET status='succeeded',payload=? WHERE id=?", (json.dumps(payload), evaluation))
    result = comparisons.assessments(number)[str(evaluation)]
    assert result['status'] == expected
    assert result['candidate_compliance'] == compliance
    assert result['current_candidate'] is True
    assert result['case_count'] == 1
    assert result['rework_reduction_proven'] is False
    assert result['publication_authorized'] is False
    assert library.bindings('项目甲') == []
    with library.store.session() as db:
        payload['package_digests']['candidate'] = 'mismatched'
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    assert comparisons.assessments(number)[str(evaluation)]['status'] == 'evidence_mismatch'
    with library.store.session() as db:
        payload.pop('package_comparison_request')
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
        db.execute('UPDATE skill_package_candidates SET candidate_digest=NULL WHERE id=?', (number,))
    historical = comparisons.assessments(number)[str(evaluation)]
    assert historical['status'] == 'evidence_unavailable'
    assert historical['current_candidate'] is False


@pytest.mark.parametrize('bad_candidate', [False, True])
def test_package_format_checks_use_frozen_generic_layout_without_weekly_template(bad_candidate):
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [{'name': '结构', 'condition': '按主题列表', 'delivery': '正式稿',
        'sections': [{'heading': '技术栈', 'structure': '列表', 'columns': [], 'allow_empty': False}],
        'sources': []}]}
    candidate = '## 技术栈\n大段描述。' if bad_candidate else '## 技术栈\n- Python\n- TypeScript'
    payload = {'cases': [{'mapping': {'a': 'candidate', 'b': 'baseline'},
                         'artifacts': {'a': candidate, 'b': '## 技术栈\n旧版大段描述。'}}]}
    result = package_format_checks(payload, plan)
    assert result['status'] == ('failed' if bad_candidate else 'passed')
    assert result['cases'][0]['baseline']
    assert bool(result['cases'][0]['candidate']) is bad_candidate
    assert '周报' not in json.dumps(result, ensure_ascii=False)


def test_package_format_checks_do_not_claim_success_without_applicable_structure():
    from personal_ai.application.package_evaluation import package_format_checks
    item = {'name': '清晰', 'condition': '讲清楚', 'delivery': '正式稿', 'sources': []}
    assert package_format_checks({'cases': []}, {'validation_cases': [item]}) == {
        'status': 'not_checked', 'reason': 'no_structured_layout_requirements'}
    assert package_format_checks({'cases': []}, {'validation_cases': [item, item | {'name': '另一场景'}]}) == {
        'status': 'not_checked', 'reason': 'multiple_validation_scenarios_require_case_binding'}


def test_package_local_section_checks_preserve_other_sections_and_ignore_fenced_examples():
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [{'name': '栈表格', 'condition': '技术栈用表格', 'delivery': '正式稿',
        'section_checks': [{'heading': '技术栈', 'structure': '表格', 'columns': ['组件', '用途'], 'allow_empty': False}],
        'sources': []}]}
    text = '## 概述\n说明项目。\n## 技术栈\n| 组件 | 用途 |\n| --- | --- |\n| Pi | 执行 |\n## 实现\n细节。'
    payload = {'cases': [{'mapping': {'a': 'baseline', 'b': 'candidate'}, 'artifacts': {'a': text, 'b': text}}]}
    assert package_format_checks(payload, plan)['status'] == 'passed'
    payload['cases'][0]['artifacts']['b'] = '```markdown\n' + text + '\n```'
    assert package_format_checks(payload, plan)['status'] == 'failed'


def test_program_format_failure_blocks_compliance_even_when_model_passes(setup, tmp_path, request):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget
    library, _, candidates, _, args = setup
    args['validation_plan']['validation_cases'][0]['section_checks'] = [
        {'heading': '技术栈', 'structure': '列表', 'columns': [], 'allow_empty': False}]
    number, _ = request.getfixturevalue('comparison_ready')
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    evaluation = comparisons.submit(number, tmp_path, 'fixture', ContextBudget(32000, 4096), 4)
    with library.store.session() as db:
        frozen = json.loads(db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        payload = {'package_comparison_request': frozen, 'versions': frozen['versions'],
                   'package_digests': frozen['signature']['packages'], 'cases': [{
                       'mapping': {'a': 'candidate', 'b': 'baseline'},
                       'artifacts': {'a': '## 技术栈\n大段描述。', 'b': '## 技术栈\n- Python'},
                       'reviews': {'a': {'verdict': 'pass'}, 'b': {'verdict': 'pass'}}}]}
        db.execute("UPDATE evaluations SET status='succeeded',payload=?,request=NULL WHERE id=?", (json.dumps(payload), evaluation))
    assessment = comparisons.assessments(number)[str(evaluation)]
    assert assessment['status'] == 'candidate_failed'
    assert assessment['candidate_compliance'] == 'failed'
    assert assessment['review_status'] == 'no_demonstrated_improvement'
    assert assessment['program_checks']['status'] == 'failed'
    assert assessment['publication_authorized'] is False


@pytest.fixture
def publication_ready(setup, request, tmp_path):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget
    library, runtime, candidates, item, args = setup
    runtime.accept_artifact(args['task_id'], args['artifact_id'])
    library.confirm_trial(item['version'], task_id=args['task_id'], artifact_id=args['artifact_id'], note='工程夹具核对通过')
    library.bind('项目甲', item['version'])
    args['presentation_only'] = True
    semantic = getattr(request, 'param', None) in {'semantic', 'mixed'}
    if semantic:
        args['feedback'] = '讲解自然连贯。'
        args['validation_plan']['validation_cases'][0].update({
            'condition': '讲解自然连贯，不堆砌术语',
            'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '讲解自然连贯。'}],
        })
        if request.param == 'mixed':
            args['feedback'] += '不写仅供参考。'
            args['validation_plan']['validation_cases'][0]['execution_group'] = '同一稿件'
            args['validation_plan']['validation_cases'].append({
                'name': '禁用措辞', 'condition': '不写仅供参考', 'delivery': '正式稿', 'execution_group': '同一稿件',
                'text_checks': [{'mode': 'not_contains', 'text': '仅供参考'}],
                'sources': [{'source': 'feedback', 'feedback_index': 0, 'quote': '不写仅供参考。'}]})
    else:
        args['validation_plan']['validation_cases'][0]['section_checks'] = [
            {'heading': '技术栈', 'structure': '列表', 'columns': [], 'allow_empty': False}]
    number, _ = request.getfixturevalue('comparison_ready')
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    adjacent = getattr(request, 'param', None) == 'explicit'
    evaluation = comparisons.submit(number, tmp_path / 'inbox', 'fixture', ContextBudget(32000, 4096),
                                    8 if adjacent else 4, include_adjacent=adjacent)
    with library.store.session() as db:
        frozen = json.loads(db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        payload = {'package_comparison_request': frozen, 'versions': frozen['versions'],
                   'package_digests': frozen['signature']['packages'], 'cases': [{
                       'mapping': {'a': 'candidate', 'b': 'baseline'},
                       'artifacts': {'a': '## 技术栈\n- Python', 'b': '## 技术栈\n旧版段落。'},
                       'reviews': {'a': {'verdict': 'pass'}, 'b': {'verdict': 'revise'}}}]}
        if adjacent:
            payload['cases'].append(dict(payload['cases'][0]))
        db.execute("UPDATE evaluations SET status='succeeded',payload=?,request=NULL WHERE id=?", (json.dumps(payload), evaluation))
    if semantic:
        with library.store.session() as db:
            row = db.execute('SELECT review FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
            review = json.loads(row['review'])
            review['semantic_only_cases'] = [{'name': '清晰导读', 'reason': '自然连贯需要结合源码和读者理解判断，无指定布局或原文片段。'}]
            db.execute('UPDATE skill_package_candidate_reviews SET review=? WHERE candidate=?', (json.dumps(review), number))
    library.revision_policy('项目甲', item['version'], enabled=True, expected_revision=0)
    return comparisons, number, evaluation, frozen['versions'][1]


def test_package_publication_is_atomic_idempotent_and_reversible(setup, publication_ready):
    library, runtime, candidates, item, args = setup
    comparisons, number, evaluation, version = publication_ready
    original_artifact = runtime.read_artifact(args['task_id'], args['artifact_id'])
    assert comparisons.release_check(number)['state'] == 'checked'
    assert not candidates.status(number)['published']
    release = comparisons.publish(number, evaluation, expected_policy_revision=1)
    assert library.require_binding('项目甲', version)['id'] == version
    assert library.detail(version)['review'] is None
    assert library.detail(version)['publication']['candidate'] == number
    assert candidates.status(number)['published'] is True
    assert comparisons.publish(number, evaluation, expected_policy_revision=1) == release
    assert runtime.read_artifact(args['task_id'], args['artifact_id']) == original_artifact
    with pytest.raises(StateConflict, match='原项目'):
        library.bind('项目乙', version)
    library.rollback_binding('项目甲', item['version'], expected_version=version)
    assert library.require_binding('项目甲', item['version'])['id'] == item['version']
    comparisons.publish(number, evaluation, expected_policy_revision=1)
    assert library.bindings('项目甲')[0]['version'] == item['version']
    library.rollback_binding('项目甲', version, expected_version=item['version'])
    assert library.require_binding('项目甲', version)['id'] == version


@pytest.mark.parametrize('blocker', ['policy', 'scope', 'execution', 'format', 'review', 'binding', 'newer', 'digest', 'request'])
def test_package_publication_rechecks_gates_without_changing_binding(setup, publication_ready, blocker):
    library, _, candidates, item, _ = setup
    comparisons, number, evaluation, version = publication_ready
    if blocker == 'policy':
        library.revision_policy('项目甲', item['version'], enabled=False, expected_revision=1)
    elif blocker == 'execution':
        candidates.revoke_execution(number)
    elif blocker == 'binding':
        library.unbind('项目甲', item['version'])
    else:
        with library.store.session() as db:
            if blocker in ('scope', 'newer'):
                inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()[0])
                if blocker == 'scope':
                    inputs['presentation_only'] = False
                    db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
                else:
                    db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
                               ('new-feedback', item['version'], json.dumps(inputs)))
            elif blocker == 'review':
                db.execute("UPDATE skill_package_candidate_reviews SET review=? WHERE candidate=?",
                           (json.dumps({'verdict': 'revise', 'findings': ['仍有冲突'], 'validation_cases': []}), number))
            else:
                payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
                if blocker == 'format':
                    payload['cases'][0]['artifacts']['a'] = '## 技术栈\n未按要求分点。'
                elif blocker == 'request':
                    payload['package_comparison_request']['model'] = 'different-model'
                else:
                    payload['package_digests']['candidate'] = 'changed'
                db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    before = library.bindings('项目甲')
    assert comparisons.release_check(number)['state'] == 'blocked'
    if blocker == 'request':
        assert comparisons.assessments(number)[str(evaluation)]['status'] == 'evidence_mismatch'
    with pytest.raises(StateConflict):
        comparisons.publish(number, evaluation, expected_policy_revision=1)
    assert library.bindings('项目甲') == before
    assert library.detail(version)['status'] == 'pending'
    assert candidates.status(number)['published'] is False


def test_package_holdouts_freeze_before_extraction_and_query_only_receipt(setup, tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app

    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    holdouts = [{'name': '案例一', 'packet': '核对不同材料中的依赖次序。'},
                {'name': '案例二', 'packet': '解释另一项目的发布限制。'}]
    body = {'real_holdouts': True, 'cases': holdouts}
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    app = create_app(tmp_path, inbox, 'test-token')
    auth = {'Authorization': 'Bearer test-token'}
    revision = f'/skill-library/revisions/{number}'
    with TestClient(app) as client:
        route = f'{revision}/holdouts'
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=auth, json=body | {'real_holdouts': False}).status_code == 422
        assert client.post(route, headers=auth, json=body | {'cases': [holdouts[0], holdouts[0]]}).status_code == 409
        historical = {'name': '历史题', 'packet': '解释项目'}
        collision = client.post(route, headers=auth, json=body | {'cases': [historical, holdouts[1]]})
        assert collision.status_code == 409
        assert '历史 Runtime 用户输入' in collision.json()['detail']
        receipt = client.post(route, headers=auth, json=body).raise_for_status().json()
        assert receipt['case_count'] == 2
        assert client.post(route, headers=auth, json=body).raise_for_status().json() == receipt
        assert client.post(route, headers=auth, json=body | {'cases': holdouts[::-1]}).status_code == 409
        status = client.get(revision, headers=auth).raise_for_status().json()
        assert status['holdouts'] == receipt
        assert holdouts[0]['packet'] not in json.dumps(status, ensure_ascii=False)
        assert not status['published']


def test_package_holdouts_check_each_feedback_history_item():
    from personal_ai.skills.package_revision import check_package_holdout_overlap
    from personal_ai.evaluation.runner import PackageReplayCase
    inputs = {'feedback': '合并反馈', 'feedback_history': ['第一次要求保留编号', '第二次要求说明状态']}
    with pytest.raises(StateConflict, match='真实留出'):
        check_package_holdout_overlap(inputs, [PackageReplayCase(name='独立', packet='第一次要求保留编号')], [], {})
    with pytest.raises(StateConflict, match='真实留出'):
        check_package_holdout_overlap(inputs, [PackageReplayCase(name='独立', packet='第二次要求说明状态')], [], {})


def test_package_holdouts_reject_freeze_after_first_planning_dispatch(setup):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, RuntimeCase

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    with library.store.session() as db:
        db.execute("""INSERT INTO skill_package_candidate_calls(candidate,stage,attempt,request_digest)
                      VALUES (?,'plan',1,'dispatched')""", (number,))
    cases = [RuntimeCase(name='案例一', packet='核对一份独立材料。'),
             RuntimeCase(name='案例二', packet='检查另一份独立材料。')]
    with pytest.raises(StateConflict, match='任何提炼派发前'):
        comparisons.freeze_holdouts(number, cases)
    with library.store.session() as db:
        assert candidates.frozen_holdouts(db, number) is None


def test_package_publish_api_and_attention_use_separate_release_evidence(setup, publication_ready, tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    library, _, candidates, _, _ = setup
    _, number, evaluation, version = publication_ready
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        route = f'/skill-library/revisions/{number}/publish'
        body = {'evaluation_id': evaluation, 'expected_policy_revision': 1}
        assert client.post(route, json=body).status_code == 401
        auth = {'Authorization': 'Bearer test-token'}
        assert client.post(route, headers=auth, json=body | {'expected_policy_revision': True}).status_code == 422
        assert client.post(route, headers=auth, json=body).raise_for_status().json()['version'] == version
        comparison_route = f'/skill-library/revisions/{number}/original-comparison'
        replay = client.post(comparison_route, headers=auth, json={'allow_model_evaluation': True, 'call_limit': 4})
        assert replay.raise_for_status().json()['evaluation_id'] == evaluation
        assert replay.json()['published'] is True  # 无配置模型的服务也能返回历史回执。
        assert client.post(comparison_route, headers=auth,
                           json={'allow_model_evaluation': True, 'call_limit': 5}).status_code == 409
        artifacts_route = f'/skill-library/revisions/{number}/publication-artifacts'
        assert client.get(artifacts_route).status_code == 401
        artifacts = client.get(artifacts_route, headers=auth).raise_for_status().json()
        assert artifacts['version'] == version and artifacts['samples'][0]['content'] == '## 技术栈\n- Python'
        attention = client.get('/attention', headers=auth).raise_for_status().json()
        assert str(number) in json.dumps(attention) and 'installed_skill_publication' in json.dumps(attention)
    assert candidates.status(number)['published'] is True


def test_completed_formal_comparison_automatically_publishes_under_project_policy(
        setup, publication_ready, tmp_path, monkeypatch):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.runtime.context import ContextBudget
    library, _, candidates, _, _ = setup
    comparisons, number, evaluation, version = publication_ready
    with library.store.session() as db:
        payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        frozen = payload['package_comparison_request']
        db.execute("UPDATE evaluations SET status='running',request=?,payload=?,progress=0 WHERE id=?",
                   (json.dumps(frozen), json.dumps({'model': 'fixture', 'scope': str(tmp_path), 'total_cases': 1}), evaluation))
    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)
        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            return WorkerResult(text='{"verdict":"pass","findings":[]}')
    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        return WorkerResult(text='## 技术栈\n- Python')
    monkeypatch.setattr(ReadReplay, 'run', execute)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    asyncio.run(comparisons.execute(evaluation, frozen, resolve_runner=lambda _: (runner, 'fixture')))
    assert library.require_binding('项目甲', version)['id'] == version
    assert candidates.status(number)['published'] is True
    evidence = json.loads(library.detail(version)['publication']['evidence'])
    assert evidence['assessment']['status'] == 'no_demonstrated_improvement'
    assert evidence['release_basis'] == 'explicit_rule_compliance'
    assert evidence['assessment']['rework_reduction_proven'] is False
    assert '按主题分点' in evidence['diff']


def test_published_package_can_be_the_next_normal_rsi_baseline(setup, publication_ready):
    library, runtime, candidates, _, args = setup
    comparisons, number, evaluation, version = publication_ready
    comparisons.publish(number, evaluation, expected_policy_revision=1)
    item = library.detail(version)
    task, session = runtime.create_submission('再解释一次', '再解释一次', system_messages=lambda _: (),
        mode='interactive', skill_scope='installed', skill_version=version, project_key='项目甲',
        skill_trial={'version': version, 'digest': item['digest'],
                     'rules_digest': item['acceptance_rules']['digest'], 'criteria': '解释项目'})
    call = runtime.start_model_call(task, session, 1)
    artifact = runtime.finish_model_call(call, status='completed', final_text='新的已完成讲解。')
    following = candidates.prepare(runtime, **(args | {'task_id': task, 'artifact_id': artifact['id']}))
    assert following != number
    assert candidates.baseline(following)['parent'] == version
    assert candidates.baseline(following)['inputs']['bound_version'] == version


def test_concurrent_publication_records_one_switch(setup, publication_ready):
    from concurrent.futures import ThreadPoolExecutor
    library, _, _, _, _ = setup
    comparisons, number, evaluation, version = publication_ready
    with ThreadPoolExecutor(max_workers=2) as pool:
        releases = list(pool.map(lambda _: comparisons.publish(number, evaluation, expected_policy_revision=1), range(2)))
    assert releases[0] == releases[1]
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_releases WHERE candidate=?', (number,)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM installed_skill_binding_history WHERE version=? AND action='publish'", (version,)).fetchone()[0] == 1


def test_publication_artifact_export_preserves_original_text_and_reports_rollback(setup, publication_ready, tmp_path):
    from personal_ai.artifacts.exports import export_skill_publication
    library, _, _, item, _ = setup
    comparisons, number, evaluation, version = publication_ready
    with pytest.raises(StateConflict, match='尚无发布记录'):
        comparisons.publication_artifacts(number)
    comparisons.publish(number, evaluation, expected_policy_revision=1)
    assert setup[2].status(number)['version_state']['state'] == 'active'
    publication = comparisons.publication_artifacts(number)
    assert publication['samples'][0]['content'] == '## 技术栈\n- Python'
    output = export_skill_publication(publication, tmp_path / 'output')
    assert (output / 'case-1.md').read_bytes() == '## 技术栈\n- Python'.encode()
    assert '发布前对照保存' in (output / 'README.md').read_text()
    with pytest.raises(FileExistsError):
        export_skill_publication(publication, tmp_path / 'output')
    assert (output / 'case-1.md').read_text() == publication['samples'][0]['content']
    library.rollback_binding('项目甲', item['version'], expected_version=version)
    assert setup[2].status(number)['version_state']['state'] == 'rolled_back'
    restored = comparisons.publication_artifacts(number)
    assert restored['active_version'] == item['version']
    assert restored['version'] == version
    assert restored['samples'] == publication['samples']
    with library.store.session() as db:
        payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        payload['cases'][0]['artifacts']['a'] = '另写的样稿'
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    with pytest.raises(StateConflict, match='摘要不匹配'):
        comparisons.publication_artifacts(number)


@pytest.mark.parametrize('legacy_guidance', [False, True])
@pytest.mark.parametrize('covered', [True, False])
def test_no_change_claim_requires_independent_package_coverage_and_keeps_budget(setup, covered, legacy_guidance):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, _, candidates, item, args = setup
    if covered:
        args['feedback'] = '继续写成长段。'
        args['validation_plan']['validation_cases'][0]['sources'][0]['quote'] = args['feedback']
    number = candidates.prepare(setup[1], **args)
    if legacy_guidance:
        with library.store.session() as db:
            inputs = candidates.baseline(number)['inputs']
            del inputs['revision_guidance_version']
            db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    candidates.authorize_execution(number, None, 4)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        if '独立的经验 Agent' in prompt:
            assert ('定位缺失、冲突或不明确的适用条件' in prompt) is not legacy_guidance
            if sum('独立的经验 Agent' in call for call in calls) == 1:
                return '{"no_change":"covered_by_baseline"}'
            assert '尚未分点' in prompt
            assert ('逐项处理最新退回的具体缺口' in prompt) is not legacy_guidance
            return proposal()
        if '覆盖核查 Agent' in prompt:
            assert ('不要求逐字列举每种错误话术' in prompt) is not legacy_guidance
            assert 'references/example.md' in prompt
            return json.dumps({'verdict': 'pass' if covered else 'revise',
                'findings': [] if covered else ['尚未分点'], 'coverage': [
                    {'feedback_index': 0, 'quote': '写成长段。', 'explanation': '原规则已要求长段。', 'status': 'covered'}] if covered else []})
        return passing_review(prompt)
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['status'] == ('no_change_required' if covered else 'reviewed')
    assert status['execution']['state'] == ('no_change_required' if covered else 'reviewed')
    assert status['candidate_rounds_used'] == (1 if covered else 2)
    assert status['usage']['attempted_dispatches'] == (2 if covered else 4)
    assert status['published'] is False
    assert library.bindings('项目甲') == []
    if covered:
        assert status['candidate_digest'] is None
        candidates.authorize_execution(number, None, 4)
        assert candidates.claim_execution() is None
        assert len(calls) == 2
        candidates.revoke_execution(number)
        new = candidates.prepare(setup[1], **(args | {'feedback': '标题中文。', 'validation_plan': None}))
        assert candidates.status(new)['revision_cycle']['root'] == new
        assert candidates.status(new)['feedback_history'] == ['标题中文。']
    else:
        assert candidates.repair_history(number)[0]['no_change'] == 'covered_by_baseline'


def test_repeated_rejected_no_change_claims_share_three_candidate_rounds(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        if '独立的经验 Agent' in prompt:
            return '{"no_change":"covered_by_baseline"}'
        return json.dumps({'verdict': 'revise', 'findings': [f'第 {len(calls) // 2} 轮尚未分点'], 'coverage': []})
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['execution']['state'] == 'failed'
    assert status['candidate_rounds_used'] == 3
    coverage_history = status['coverage_review_history']
    assert [(item['attempt'], item['review']['findings']) for item in coverage_history] == [
        (1, ['第 1 轮尚未分点']), (2, ['第 2 轮尚未分点']), (3, ['第 3 轮尚未分点']),
    ]
    assert status['coverage_review'] == coverage_history[-1]['review']
    assert len(calls) == status['usage']['attempted_dispatches'] == 6
    candidates.authorize_execution(number, None, 6)
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    assert len(calls) == 6
    assert candidates.status(number)['candidate_digest'] is None


def test_no_change_coverage_requires_real_file_quote_and_reuses_saved_decision(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision, review_package_coverage
    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 3)
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        if '独立的经验 Agent' in prompt:
            return '{"no_change":"covered_by_baseline"}'
        quote = '文件：SKILL.md' if len(prompts) == 2 else '写成长段。'
        return json.dumps({'verdict': 'pass', 'findings': [], 'coverage': [
            {'feedback_index': 0, 'quote': quote, 'explanation': '核对覆盖', 'status': 'covered'}]})
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    assert candidates.status(number)['status'] == 'no_change_required'
    assert len(prompts) == 3
    result = asyncio.run(review_package_coverage(candidates, number, runner=runner, model_id='fixture',
                                               call_limit=3, authorize=lambda db: None))
    assert result['verdict'] == 'pass' and len(prompts) == 3


def test_scenario_bindings_freeze_before_candidates_and_survive_restart(setup, replay_sources):
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    bindings = {'原任务对照': '清晰导读'}
    candidates.freeze_replay_materials(number, sources, scenario_bindings=bindings)
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.scenario_bindings(number) == bindings
    assert restarted.status(number)['scenario_bindings'] == bindings
    restarted.freeze_replay_materials(number, sources, scenario_bindings=bindings)
    with pytest.raises(StateConflict, match='不能覆盖'):
        restarted.freeze_replay_materials(number, sources)
    candidates.save(number, proposal())
    with pytest.raises(StateConflict, match='不能覆盖'):
        restarted.freeze_replay_materials(number, sources, scenario_bindings={'原任务对照': '新场景'})
    with library.store.session() as db:
        db.execute("UPDATE skill_package_scenario_bindings SET bindings='{}' WHERE candidate=?", (number,))
    with pytest.raises(StateConflict, match='摘要不匹配'):
        restarted.scenario_bindings(number)


@pytest.mark.parametrize('bindings', [{}, {'未知任务': '清晰导读'}, {'原任务对照': '未知场景'}, {'原任务对照': ['清晰导读']}])
def test_invalid_scenario_bindings_leave_no_frozen_materials(setup, replay_sources, bindings):
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **args)
    with pytest.raises(StateConflict, match='场景绑定'):
        candidates.freeze_replay_materials(number, sources, scenario_bindings=bindings)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_replay_materials').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM skill_package_scenario_bindings').fetchone()[0] == 0


def test_bound_scenarios_check_each_case_without_applying_other_delivery_layouts():
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [
        {'name': name, 'condition': '按对应结构展示', 'delivery': delivery,
         'sections': [{'heading': heading, 'structure': '列表', 'columns': [], 'allow_empty': False}], 'sources': []}
        for name, delivery, heading in [('草稿结构', '草稿', '草稿说明'), ('正式结构', '正式稿', '结论')]]}
    bindings = {'原任务对照': '草稿结构', '正式交付': '正式结构'}
    payload = {'cases': [
        {'name': name, 'mapping': {'a': 'baseline', 'b': 'candidate'},
         'artifacts': {'a': text, 'b': text}}
        for name, text in [('原任务对照', '## 草稿说明\n- 草稿'), ('正式交付', '## 结论\n- 结论')]]}
    assert package_format_checks(payload, plan, bindings=bindings)['status'] == 'passed'
    payload['cases'][1]['artifacts']['b'] = '## 草稿说明\n- 草稿'
    assert package_format_checks(payload, plan, bindings=bindings)['status'] == 'failed'
    for cases in [payload['cases'][:1], [payload['cases'][0]] * 2, []]:
        assert package_format_checks({'cases': cases}, plan, bindings=bindings) == {
            'status': 'not_checked', 'reason': 'validation_scenario_coverage_mismatch'}


def test_pending_feedback_merges_history_and_supersedes_old_execution(setup):
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    candidates.authorize_execution(first, None, 6)
    old_job = candidates.claim_execution()
    second_args = args | {'feedback': '标题也用中文。', 'validation_plan': None}
    second = candidates.prepare(runtime, **second_args)
    assert second != first
    assert candidates.prepare(runtime, **second_args) == second
    assert candidates.prepare(runtime, **args) == first
    status = candidates.status(second)
    assert status['feedback_history'] == ['按主题分点。', '标题也用中文。']
    assert status['validation_plan'] is None
    assert status['revision_cycle']['root'] == first
    assert status['revision_cycle']['members'] == [first, second]
    assert candidates.status(first)['status'] == 'superseded'
    with library.store.session() as db, pytest.raises(StateConflict, match='授权已变化'):
        candidates.require_execution(db, old_job)
    with pytest.raises(StateConflict, match='更新反馈'):
        candidates.authorize_execution(first, None, 6)
    with pytest.raises(StateConflict, match='总额度'):
        candidates.authorize_execution(second, None, 7)
    candidates.authorize_execution(second, None, 6)
    assert candidates.claim_execution()['candidate'] == second
    candidates.finish_execution(old_job, 'reviewed')
    assert candidates.status(first)['execution']['state'] == 'superseded'
    assert '第 1 次明确反馈' in candidates.baseline(second)['inputs']['feedback']


def test_new_feedback_does_not_reset_actual_candidate_dispatch_budget(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    from personal_ai.persistence.database import DispatchBudgetReached
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return proposal()

    options = dict(runner=runner, model_id='fixture', call_limit=1, authorize=lambda db: None)
    asyncio.run(generate_package_candidate(candidates, first, **options))
    second = candidates.prepare(runtime, **(args | {'feedback': '标题也用中文。', 'validation_plan': None}))
    with pytest.raises(StateConflict, match='验收计划'):
        candidates.freeze_plan(second, args['validation_plan'], authorize=lambda db: None)
    plan = json.loads(json.dumps(args['validation_plan']))
    plan['validation_cases'][0]['sources'] = [
        {'source': 'feedback', 'feedback_index': index, 'quote': text}
        for index, text in enumerate(candidates.status(second)['feedback_history'])]
    candidates.freeze_plan(second, plan, authorize=lambda db: None)
    with pytest.raises(DispatchBudgetReached):
        asyncio.run(generate_package_candidate(candidates, second, **options))
    assert len(calls) == 1
    assert candidates.status(second)['revision_cycle']['usage']['attempted_dispatches'] == 1
    assert candidates.status(second)['candidate_rounds_used'] == 1
    with pytest.raises(StateConflict, match='派发额度'):
        asyncio.run(generate_package_candidate(candidates, second, **(options | {'call_limit': 2})))


def test_feedback_cycle_three_round_limit_includes_prior_generations(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    library, runtime, candidates, _, args = setup
    numbers = []
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return proposal()

    for feedback in ['按主题分点。', '标题也用中文。', '段落改为表格。']:
        number = candidates.prepare(runtime, **(args | {'feedback': feedback, 'validation_plan': None}))
        numbers.append(number)
        plan = json.loads(json.dumps(args['validation_plan']))
        plan['validation_cases'][0]['sources'] = [
            {'source': 'feedback', 'feedback_index': index, 'quote': text}
            for index, text in enumerate(candidates.status(number)['feedback_history'])]
        candidates.freeze_plan(number, plan, authorize=lambda db: None)
        asyncio.run(generate_package_candidate(candidates, number, runner=runner, model_id='fixture',
                                              call_limit=6, authorize=lambda db: None))
    assert len(prompts) == 3
    assert '最新要求' in prompts[-1]
    assert all(text in prompts[-1] for text in ['按主题分点。', '标题也用中文。', '段落改为表格。'])
    assert candidates.status(numbers[-1])['candidate_rounds_used'] == 3
    with pytest.raises(StateConflict, match='三轮'):
        candidates.prepare(runtime, **(args | {'feedback': '再调整标题。', 'validation_plan': None}))
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidates').fetchone()[0] == 3


def test_feedback_merge_does_not_expand_editable_paths_or_presentation_scope(setup):
    _, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    with pytest.raises(StateConflict, match='不兼容'):
        candidates.prepare(runtime, **(args | {'feedback': '只改标题。', 'editable_paths': ['SKILL.md'], 'validation_plan': None}))
    assert candidates.status(first)['status'] == 'planned'
    second = candidates.prepare(runtime, **(args | {'feedback': '标题中文。', 'presentation_only': True, 'validation_plan': None}))
    assert candidates.status(second)['presentation_only'] is False
    assert candidates.prepare(runtime, **(args | {'feedback': '标题中文。', 'presentation_only': True, 'validation_plan': None})) == second


def test_feedback_update_during_generation_keeps_late_response_as_history(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    library, runtime, candidates, _, args = setup

    async def run():
        first = candidates.prepare(runtime, **args)
        candidates.authorize_execution(first, None, 6)
        job = candidates.claim_execution()
        dispatched, release = asyncio.Event(), asyncio.Event()

        async def runner(prompt):
            dispatched.set()
            await release.wait()
            return proposal()

        pending = asyncio.create_task(generate_package_candidate(candidates, first, runner=runner,
            model_id='fixture', call_limit=6, authorize=lambda db: candidates.require_execution(db, job)))
        await dispatched.wait()
        second = candidates.prepare(runtime, **(args | {'feedback': '标题也用中文。', 'validation_plan': None}))
        release.set()
        with pytest.raises(StateConflict, match='授权已变化|更新反馈'):
            await pending
        assert candidates.status(first)['candidate_digest'] is None
        assert candidates.status(second)['candidate_digest'] is None
        assert candidates.status(second)['revision_cycle']['usage']['attempted_dispatches'] == 1
        with library.store.session() as db:
            saved = db.execute("SELECT response FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate'", (first,)).fetchone()
            assert saved['response'] == proposal()

    asyncio.run(run())


def test_feedback_cycle_comparison_budget_includes_old_generations_and_explicit_additions(setup, comparison_ready, tmp_path):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget
    library, runtime, candidates, _, args = setup
    first, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    evaluation = comparisons.submit(first, tmp_path / 'inbox', 'fixture', ContextBudget(32000, 4096), 4)
    call = library.store.start_call('evaluation', evaluation, 1, 'a', 'fixture', 'Execution', budget=(evaluation, 'package', 4))
    library.store.finish_call(call, 'completed', 7, 0.1)
    origin = candidates.baseline(first)['inputs']
    second = candidates.prepare(runtime, **(args | {'artifact_id': origin['artifact_id'], 'feedback': '标题中文。', 'validation_plan': None}))
    with library.store.session() as db:
        budget = comparisons.cycle_budget(second, 4, db=db)
        assert (budget['used'], budget['limit']) == (1, 4)
        assert budget['usage']['reported_tokens'] == 7
        with pytest.raises(StateConflict, match='基础额度'):
            comparisons.cycle_budget(second, 5, db=db)
        library.store.add_dispatch_budget(db, 'evaluation', evaluation, 2)
        assert comparisons.cycle_budget(second, 4, db=db)['limit'] == 6
    assert comparisons.usage(second)[str(evaluation)]['reported_tokens'] == 7


def test_legacy_parallel_pending_requests_merge_all_history_and_count_unknown_calls(setup):
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (first,)).fetchone()[0])
        inputs['feedback'] = '补充风险。'
        inputs.pop('feedback_history')
        legacy = db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
            ('legacy-request', candidates.status(first)['parent'], json.dumps(inputs, ensure_ascii=False))).lastrowid
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    library.store.start_call('skill_package_revision', first, 1, '', 'fixture', 'plan', budget=(first, 'validation', 6))
    library.store.start_call('skill_package_revision', legacy, 1, '', 'fixture', 'plan', budget=(legacy, 'validation', 6))
    latest = restarted.prepare(runtime, **(args | {'feedback': '标题中文。', 'validation_plan': None}))
    status = restarted.status(latest)
    assert status['feedback_history'] == ['按主题分点。', '补充风险。', '标题中文。']
    assert status['revision_cycle']['usage']['attempted_dispatches'] == 2
    assert status['revision_cycle']['usage']['unreported_dispatches'] == 2
    assert status['revision_cycle']['members'] == [first, legacy, latest]
    assert restarted.status(legacy)['status'] == 'superseded'


def test_formal_feedback_run_api_keeps_one_current_generation_and_shared_budget(setup, tmp_path):
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    library, runtime, candidates, _, args = setup
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    stages = []
    plans = []

    async def runner(prompt):
        if '验收规划 Agent' in prompt:
            stages.append('plan')
            plans.append(prompt)
            sources = ['R1'] if len(plans) == 1 else ['R1', 'R2']
            return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
                {'name': '完整反馈', 'condition': '分点并保留中文标题要求', 'delivery': '正式稿', 'sources': sources}]})
        if '独立的经验 Agent' in prompt:
            stages.append('candidate')
            if len(plans) == 2:
                assert '标题也用中文。' in prompt and '按主题分点。' in prompt
            return proposal()
        stages.append('review')
        if len(plans) == 2:
            assert '标题也用中文。' in prompt and '按主题分点。' in prompt
        return passing_review(prompt)

    app = create_app(tmp_path, inbox, 'test-token', runner=runner, model_id='fixture',
                     runtime_service=RuntimeService(runtime, lambda: None), interval=0.05)
    auth = {'Authorization': 'Bearer test-token'}
    body = {key: args[key] for key in ('artifact_id', 'project_key', 'feedback', 'editable_paths')}
    route = f"/runtime/tasks/{args['task_id']}/skill-revisions"
    with TestClient(app) as client:
        numbers = []
        for feedback in ['按主题分点。', '标题也用中文。', '下一步按优先级列出。']:
            item = client.post(route, headers=auth, json=body | {'feedback': feedback}).raise_for_status().json()
            number = item['id']
            numbers.append(number)
            assert client.post(route, headers=auth, json=body | {'feedback': feedback}).json()['id'] == number
            endpoint = f'/skill-library/revisions/{number}'
            client.post(endpoint + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 6}).raise_for_status()
            deadline = monotonic() + 5
            while True:
                current = client.get(endpoint, headers=auth).raise_for_status().json()
                if current['execution']['state'] not in ('queued', 'running'):
                    break
                assert monotonic() < deadline
                sleep(0.01)
            assert current['execution']['state'] == ('waiting' if len(numbers) == 3 else 'reviewed')
            assert current['revision_cycle']['root'] == numbers[0]
            assert current['candidate_rounds_used'] == min(len(numbers), 2)
            assert current['published'] is False
        assert stages == ['plan', 'candidate', 'review'] * 2
        assert current['revision_cycle']['usage']['attempted_dispatches'] == 6
        assert current['execution']['error'] == 'dispatch_budget_exhausted'
        assert client.get(f'/skill-library/revisions/{numbers[0]}', headers=auth).json()['status'] == 'superseded'
        assert client.post(endpoint + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 7}).status_code == 409


def test_ordered_feedback_coverage_retains_each_index_and_explains_replaced_rule():
    import asyncio
    from personal_ai.agents.experience import review_skill_coverage
    async def runner(prompt):
        assert '明确冲突采用最新要求' in prompt
        assert '替代它的反馈序号' in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'coverage': [
            {'feedback_index': 0, 'quote': '标题用中文。', 'explanation': '旧英文要求被序号1明确替代'},
            {'feedback_index': 1, 'quote': '标题用中文。', 'explanation': '当前规则满足最新要求'}]})
    result = asyncio.run(review_skill_coverage(runner, '标题用中文。', ['标题用英文。', '标题改用中文。'], ordered_feedback=True))
    assert result['verdict'] == 'pass'
    assert {item['feedback_index'] for item in result['coverage']} == {0, 1}


def test_expected_revision_distinguishes_reapplied_feedback_from_stale_retry(setup):
    _, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    second_args = args | {'feedback': '改用表格。', 'validation_plan': None}
    second = candidates.prepare(runtime, **second_args)
    assert candidates.prepare(runtime, **args) == first
    assert candidates.prepare(runtime, **(second_args | {'expected_revision': second})) == second
    reapplied = args | {'expected_revision': second, 'validation_plan': None}
    third = candidates.prepare(runtime, **reapplied)
    assert third not in (first, second)
    assert candidates.status(third)['feedback_history'] == ['按主题分点。', '改用表格。', '按主题分点。']
    assert candidates.prepare(runtime, **reapplied) == third
    with pytest.raises(StateConflict, match='待发布修订已变化'):
        candidates.prepare(runtime, **(args | {'feedback': '再加摘要。', 'validation_plan': None, 'expected_revision': second}))
    assert candidates.status(third)['revision_cycle']['members'] == [first, second, third]


def test_concurrent_feedback_keeps_all_requirements_and_only_one_current_generation(setup):
    from concurrent.futures import ThreadPoolExecutor
    _, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(candidates.prepare, runtime, **(args | {'feedback': text, 'validation_plan': None}))
                   for text in ['标题中文。', '摘要分点。']]
        numbers = [future.result() for future in futures]
    current = candidates.status(max(numbers))
    assert current['revision_cycle']['root'] == first
    assert current['feedback_history'][0] == '按主题分点。'
    assert set(current['feedback_history'][1:]) == {'标题中文。', '摘要分点。'}
    assert sum(candidates.status(number)['status'] != 'superseded' for number in [first, *numbers]) == 1


def test_merging_legacy_branches_orders_feedback_by_original_requests(setup):
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        initial = db.execute('SELECT parent,inputs FROM skill_package_candidates WHERE id=?', (first,)).fetchone()
        for digest, feedback, root in [('parallel', '改用表格。', None), ('branch', '标题中文。', first)]:
            value = json.loads(initial['inputs'])
            value['feedback'] = feedback
            value['feedback_history'] = [feedback] if root is None else [args['feedback'], feedback]
            number = db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
                (digest, initial['parent'], json.dumps(value, ensure_ascii=False))).lastrowid
            db.execute('INSERT INTO skill_package_revision_lineage(candidate,root,previous) VALUES (?,?,?)',
                (number, root or number, root))
            if root:
                db.execute('UPDATE skill_package_revision_lineage SET superseded_by=? WHERE candidate=?', (number, root))
    latest = candidates.prepare(runtime, **(args | {'feedback': '风险用表格。', 'validation_plan': None}))
    assert candidates.status(latest)['feedback_history'] == ['按主题分点。', '改用表格。', '标题中文。', '风险用表格。']


@pytest.fixture
def failed_sample(publication_ready):
    comparisons, number, evaluation, version = publication_ready
    with comparisons.store.session() as db:
        payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        payload['cases'][0]['artifacts']['a'] = '## 技术栈\n没有分点的失败样稿。'
        payload['cases'][0]['reviews']['a'] = {'verdict': 'revise', 'findings': ['技术栈须分点。']}
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    return comparisons, number, evaluation, payload


def test_sample_failure_archives_pass_review_and_preserves_failed_output(setup, failed_sample):
    library, _, candidates, _, _ = setup
    comparisons, number, evaluation, payload = failed_sample
    digest = candidates.candidate(number).digest
    assert comparisons.queue_sample_repair(number, evaluation)
    assert not comparisons.queue_sample_repair(number, evaluation)
    history = candidates.repair_history(number)
    assert history[0]['review']['verdict'] == 'pass'
    assert history[0]['candidate_digest'] == digest
    assert history[0]['sample_failure']['cases'] == payload['cases']
    assert candidates.status(number)['execution']['state'] == 'queued'
    assert candidates.status(number)['candidate_digest'] is None
    with library.store.session() as db:
        saved = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        assert saved == payload
        assert db.execute('SELECT count(*) FROM skill_package_candidate_history_files WHERE candidate=?', (number,)).fetchone()[0] == 2
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.repair_history(number) == history
    with pytest.raises(StateConflict, match='已被退回'):
        candidates.save(number, proposal(), attempt=2)


@pytest.mark.parametrize('change', ['missing_evidence', 'revoked', 'signature', 'third_round', 'budget'])
def test_sample_failure_cannot_bypass_missing_evidence_authority_or_limits(setup, failed_sample, change):
    from personal_ai.persistence.database import DispatchBudgetReached
    library, _, candidates, _, _ = setup
    comparisons, number, evaluation, payload = failed_sample
    digest = candidates.candidate(number).digest
    with library.store.session() as db:
        if change == 'missing_evidence':
            payload['cases'][0]['reviews']['b']['verdict'] = 'missing_evidence'
        elif change == 'signature':
            payload['package_comparison_request']['signature']['materials'] = 'changed'
        elif change == 'revoked':
            db.execute('UPDATE skill_package_revision_controls SET authorized=0 WHERE candidate=?', (number,))
        elif change == 'third_round':
            db.execute('UPDATE skill_package_candidates SET candidate_attempt=3 WHERE id=?', (number,))
        elif change == 'budget':
            db.execute('UPDATE skill_package_revision_controls SET call_limit=2 WHERE candidate=?', (number,))
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    with pytest.raises((StateConflict, DispatchBudgetReached)):
        comparisons.queue_sample_repair(number, evaluation)
    if change == 'signature':
        assert comparisons.advance_sample_repair(number) is None
        execution = candidates.status(number)['execution']
        assert execution['state'] == 'waiting'
        assert '对照证据与冻结请求不匹配' in execution['error']
    assert candidates.candidate(number).digest == digest
    assert candidates.repair_history(number) == []


@pytest.mark.parametrize('publication_ready, comparison_ready', [
    (None, []),
    ('explicit', {'deferred': '原案入口', 'internal_only': True,
                  'adjacent': [{'name': '关联案', 'packet': '核对边界。', 'skill_arguments': '关联入口'}]}),
], indirect=True)
def test_sample_failure_regenerates_through_experience_agent_and_reuses_comparison_conditions(
        setup, failed_sample, publication_ready, comparison_ready):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, _, candidates, _, _ = setup
    comparisons, number, evaluation, payload = failed_sample
    assert comparisons.queue_sample_repair(number, evaluation)
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if '独立的经验 Agent' in prompt:
            assert 'sample_failure' in prompt and '没有分点的失败样稿' in prompt
            assert '逐项检查候选是否写清输出范围和停止条件' in prompt
            return proposal('技术栈按主题逐项列出。')
        return passing_review(prompt)

    job = candidates.claim_execution()
    asyncio.run(execute_package_revision(candidates, job, resolve_runner=lambda _: (runner, 'fixture')))
    assert candidates.status(number)['execution']['state'] == 'reviewed'
    assert candidates.status(number)['candidate_attempt'] == 2
    next_evaluation = comparisons.resume_sample_comparison(number)
    assert next_evaluation != evaluation
    assert comparisons.resume_sample_comparison(number) == next_evaluation
    with library.store.session() as db:
        db.execute('UPDATE skill_package_sample_repairs SET next_evaluation=NULL WHERE candidate=?', (number,))
    assert comparisons.resume_sample_comparison(number) == next_evaluation
    with library.store.session() as db:
        request = json.loads(db.execute('SELECT request FROM evaluations WHERE id=?', (next_evaluation,)).fetchone()[0])
        assert json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0]) == payload
    original = payload['package_comparison_request']
    for key in ('budget', 'scope', 'call_limit', 'model'):
        assert request[key] == original[key]
    for key in ('conditions', 'materials', 'rules', 'plan'):
        assert request['signature'][key] == original['signature'][key]
    assert request['signature']['packages']['baseline'] == original['signature']['packages']['baseline']
    assert request['signature']['packages']['candidate'] != original['signature']['packages']['candidate']
    if request.get('include_adjacent'):
        rerun, first = (entry['signature']['case_invocations'][0] for entry in (request, original))
        assert rerun['baseline'] == first['baseline']
        assert rerun['candidate'] != first['candidate']
    assert len(prompts) == 2
    assert candidates.status(number)['revision_cycle']['usage']['attempted_dispatches'] == 4
    assert not candidates.status(number)['published']


@pytest.mark.parametrize('comparison_ready', [{
    'adjacent': [{'name': '关联问题', 'packet': '解释项目读取材料的边界。'}],
    'bindings': {'原任务对照': '清晰导读', '关联问题': '边界说明'},
}], indirect=True)
def test_sample_failure_passes_frozen_case_bindings_to_experience_agent(setup, comparison_ready, tmp_path):
    import asyncio
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.application.package_revision_service import execute_package_revision
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    evaluation = comparisons.submit(number, tmp_path, 'fixture', ContextBudget(32000, 4096), 16, include_adjacent=True)
    with library.store.session() as db:
        frozen = json.loads(db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        cases = [{'name': name, 'mapping': {'a': 'candidate', 'b': 'baseline'},
                  'artifacts': {'a': '失败样稿。', 'b': '基线样稿。'},
                  'reviews': {'a': {'verdict': 'revise'}, 'b': {'verdict': 'pass'}}}
                 for name in ('原任务对照', '关联问题')]
        payload = {'package_comparison_request': frozen, 'versions': frozen['versions'],
                   'package_digests': frozen['signature']['packages'], 'cases': cases}
        db.execute("UPDATE evaluations SET status='succeeded',payload=?,request=NULL WHERE id=?", (json.dumps(payload), evaluation))
    assert comparisons.queue_sample_repair(number, evaluation)
    bindings = {'原任务对照': '清晰导读', '关联问题': '边界说明'}
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.repair_history(number)[0]['sample_failure']['scenario_bindings'] == bindings
    prompts = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            prompts.append(prompt)
            return proposal('技术栈按主题逐项列出。')
        return passing_review(prompt)

    job = restarted.claim_execution()
    asyncio.run(execute_package_revision(restarted, job, resolve_runner=lambda _: (runner, 'fixture')))
    prompt, = prompts
    request = json.loads(prompt.split('\n')[-1])
    assert request['repair_history'][0]['sample_failure']['scenario_bindings'] == bindings
    assert '按案例名称查找对应的冻结验收场景' in prompt
    assert restarted.status(number)['execution']['state'] == 'reviewed'
    assert not restarted.status(number)['published']


@pytest.mark.parametrize('evidence_mismatch', [False, True])
def test_completed_sample_failure_automatically_checks_repair_readiness(
    setup, failed_sample, tmp_path, monkeypatch, evidence_mismatch,
):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.runtime.context import ContextBudget
    _, _, candidates, _, _ = setup
    comparisons, number, evaluation, payload = failed_sample
    frozen = payload['package_comparison_request']
    with comparisons.store.session() as db:
        db.execute("UPDATE evaluations SET status='running',request=?,payload=?,progress=0 WHERE id=?",
                   (json.dumps(frozen), json.dumps({'model': 'fixture', 'scope': str(tmp_path), 'total_cases': 1}), evaluation))
    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)
        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            return WorkerResult(text='{"verdict":"revise","findings":["技术栈须分点。"]}')
    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        return WorkerResult(text='## 技术栈\n大段描述。')
    monkeypatch.setattr(ReadReplay, 'run', execute)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    if evidence_mismatch:
        compare = comparisons.evaluations.compare

        async def compare_with_changed_archive(*args, **kwargs):
            await compare(*args, **kwargs)
            with comparisons.store.session() as db:
                db.execute("""UPDATE evaluations SET payload=json_set(payload,
                    '$.package_comparison_request.signature.materials','changed') WHERE id=?""", (evaluation,))

        monkeypatch.setattr(comparisons.evaluations, 'compare', compare_with_changed_archive)
    # 此夹具对照用满四次预算，故自动修复须等待；不得新建请求重获额度。
    digest = candidates.candidate(number).digest
    asyncio.run(comparisons.execute(evaluation, frozen, resolve_runner=lambda _: (Runner(tmp_path, 'fixture', 'fixture', None), 'fixture')))
    with comparisons.store.session() as db:
        saved = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        assert comparisons.cycle_budget(number, 4, db=db)['used'] == 4
    assert candidates.status(number)['execution']['state'] == 'waiting'
    expected_error = '对照证据与冻结请求不匹配' if evidence_mismatch else 'dispatch_budget_exhausted'
    assert expected_error in candidates.status(number)['execution']['error']
    assert candidates.status(number)['candidate_digest'] == digest
    assert candidates.repair_history(number) == []
    expected_status = 'evidence_mismatch' if evidence_mismatch else 'candidate_failed'
    assert comparisons.assessments(number)[str(evaluation)]['status'] == expected_status
    assert 'package_publication_blocker' not in saved


def test_completed_sample_comparison_calls_and_additions_remain_in_cycle_budget(setup, failed_sample):
    from personal_ai.persistence.database import DispatchBudgetReached
    library, _, _, _, _ = setup
    comparisons, number, evaluation, _ = failed_sample
    for _ in range(4):
        call = library.store.start_call('evaluation', evaluation, 1, 'candidate', 'fixture', 'sample')
        library.store.finish_call(call, 'completed', 7, 0.1)
    with library.store.session() as db:
        assert db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0] is None
        budget = comparisons.cycle_budget(number, 4, db=db)
        assert budget['used'] == budget['limit'] == 4
        with pytest.raises(StateConflict, match='基础额度'):
            comparisons.cycle_budget(number, 5, db=db)
    with pytest.raises(DispatchBudgetReached):
        comparisons.queue_sample_repair(number, evaluation)
    with library.store.session() as db:
        library.store.add_dispatch_budget(db, 'evaluation', evaluation, 4)
        assert comparisons.cycle_budget(number, 4, db=db)['limit'] == 8
    assert comparisons.queue_sample_repair(number, evaluation)


def test_restart_advances_completed_failed_comparison_once(setup, failed_sample):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    library, _, candidates, _, _ = setup
    _, number, evaluation, _ = failed_sample
    restarted = PackageComparisons(PackageCandidates(SkillLibrary(Store(library.store.path))), Evaluations(library.store))
    restarted.advance_sample_repair(number)
    restarted.advance_sample_repair(number)
    assert candidates.status(number)['execution']['state'] == 'queued'
    assert candidates.status(number)['sample_repairs'] == [{'attempt': 1, 'evaluation': evaluation, 'next_evaluation': None}]


def test_revoked_authority_blocks_comparison_before_dispatch(setup, failed_sample, tmp_path):
    import asyncio
    from personal_ai.runtime.context import ContextBudget
    _, _, candidates, _, _ = setup
    comparisons, number, evaluation, payload = failed_sample
    candidates.revoke_execution(number)
    class Runner:
        async def budget(self):
            return ContextBudget(32000, 4096)
    with pytest.raises(StateConflict, match='授权已撤回'):
        asyncio.run(comparisons.execute(evaluation, payload['package_comparison_request'], resolve_runner=lambda _: (Runner(), 'fixture')))


@pytest.mark.parametrize(('initial_limit', 'revoked', 'rounds'), [
    (4, False, 2), (4, True, 2), (8, False, 2), (4, False, 3),
])
def test_formal_background_sample_repair_and_original_condition_recomparison(
        setup, tmp_path, request, monkeypatch, initial_limit, revoked, rounds):
    from time import monotonic, sleep
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget
    library, runtime, candidates, _, args = setup
    args['validation_plan']['validation_cases'][0]['section_checks'] = [
        {'heading': '技术栈', 'structure': '列表', 'columns': [], 'allow_empty': False}]
    number, _ = request.getfixturevalue('comparison_ready')
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    library.store.set_auto(inbox, True, daily_limit=20)
    # 为 HTTP 夹具冻结上下文及已生成候选的修订额度。
    with library.store.session() as db:
        db.execute('UPDATE skill_package_revision_controls SET context_budget=?,call_limit=? WHERE candidate=?',
                   (json.dumps([32000, 4096, None]), rounds * 2, number))
        db.execute('UPDATE skill_package_candidate_runs SET call_limit=? WHERE candidate=?', (rounds * 2, number))
    stages = []
    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)
        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            if '独立的经验 Agent' in prompt:
                stages.append('candidate')
                assert 'sample_failure' in prompt and '未按要求分点' in prompt
                suffix = f'第 {stages.count("candidate")} 次修订。' if rounds == 3 else ''
                return WorkerResult(text=proposal('技术栈按主题逐项列出。' + suffix))
            if 'Skill 包一致性审查 Agent' in prompt:
                stages.append('consistency')
                return WorkerResult(text='{"verdict":"pass","findings":[],"validation_cases":[]}')
            stages.append('sample_review')
            return WorkerResult(text='{"verdict":"pass","findings":[]}')
    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        stages.append('sample')
        text = ('## 技术栈\n- Python' if rounds == 2 and '技术栈按主题逐项列出。' in self.skill_package.document.markdown
                else '## 技术栈\n未按要求分点。')
        return WorkerResult(text=text)
    monkeypatch.setattr(ReadReplay, 'run', execute)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    app = create_app(tmp_path, inbox, 'test-token', Runner(tmp_path, 'fixture', 'fixture', None),
                     model_id='fixture', runtime_service=RuntimeService(runtime, lambda: None), interval=0.02)
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(app) as client:
        result = client.post(f'/skill-library/revisions/{number}/original-comparison', headers=auth,
                             json={'allow_model_evaluation': True, 'call_limit': initial_limit}).raise_for_status().json()
        first = result['evaluation_id']
        if initial_limit == 4:
            deadline = monotonic() + 10
            while True:
                status = client.get(f'/skill-library/revisions/{number}', headers=auth).raise_for_status().json()
                if status['execution']['state'] == 'waiting':
                    break
                assert monotonic() < deadline, status
                sleep(0.01)
            assert 'dispatch_budget_exhausted' in status['execution']['error']
            assert status['sample_repairs'] == []
            original = client.get(f'/evaluations/{first}', headers=auth).raise_for_status().json()
            assert original['status'] == 'succeeded'
            assert stages.count('sample') == stages.count('sample_review') == 2
            retry = f'/evaluations/{first}/retry'
            assert client.post(retry, headers=auth).status_code == 409
            if revoked:
                client.post(f'/skill-library/revisions/{number}/revoke', headers=auth).raise_for_status()
                rejected = client.post(retry, headers=auth, params={'extra_calls': 4})
                assert rejected.status_code == 409 and '授权' in rejected.json()['detail']
                assert candidates.status(number)['sample_repairs'] == []
                with library.store.session() as db:
                    assert not db.execute("SELECT 1 FROM dispatch_budget_additions WHERE kind='evaluation'").fetchone()
                return
            receipt = client.post(retry, headers=auth, params={'extra_calls': 4}).raise_for_status().json()
            assert receipt['evaluation_id'] == first and receipt['sample_repair_queued']
            assert client.post(retry, headers=auth, params={'extra_calls': 4}).status_code == 409
            assert client.get(f'/evaluations/{first}', headers=auth).raise_for_status().json() == original
        evaluation = first
        for attempt in range(1, rounds):
            deadline = monotonic() + 10
            while True:
                status = client.get(f'/skill-library/revisions/{number}', headers=auth).raise_for_status().json()
                repairs = status['sample_repairs']
                followup = repairs[attempt - 1]['next_evaluation'] if len(repairs) >= attempt else None
                if followup:
                    final = client.get(f'/evaluations/{followup}', headers=auth).raise_for_status().json()
                    if final['status'] == 'succeeded' and (rounds == 2 or status['execution']['state'] == 'waiting'):
                        break
                assert monotonic() < deadline, status
                sleep(0.01)
            assert repairs[attempt - 1]['evaluation'] == evaluation
            assert status['comparison_assessments'][str(evaluation)]['status'] == 'candidate_failed'
            assert final['dispatch_conditions']['total_calls'] == initial_limit
            evaluation = followup
            if attempt + 1 < rounds:
                assert 'dispatch_budget_exhausted' in status['execution']['error']
                retry = f'/evaluations/{evaluation}/retry'
                receipt = client.post(retry, headers=auth, params={'extra_calls': 4}).raise_for_status().json()
                assert receipt['evaluation_id'] == evaluation and receipt['sample_repair_queued']
                assert client.get(f'/evaluations/{evaluation}', headers=auth).raise_for_status().json() == final

        status = candidates.status(number)
        assert status['candidate_rounds_used'] == rounds
        assert not status['published']
        if rounds == 3:
            assert '三轮' in status['execution']['error']
            denied = client.post(f'/evaluations/{evaluation}/retry', headers=auth, params={'extra_calls': 4})
            assert denied.status_code == 409
            assert len(candidates.status(number)['sample_repairs']) == 2
        from personal_ai.application.package_evaluation import PackageComparisons
        from personal_ai.evaluation.runner import Evaluations
        comparisons = PackageComparisons(candidates, Evaluations(library.store))
        with library.store.session() as db:
            budget = comparisons.cycle_budget(number, initial_limit, db=db)
            assert budget['used'] == budget['limit'] == rounds * 4
        assessment = comparisons.assessments(number)[str(evaluation)]
        assert assessment['candidate_compliance'] == ('passed' if rounds == 2 else 'failed')
        assert stages.count('candidate') == stages.count('consistency') == rounds - 1
        assert stages.count('sample') == stages.count('sample_review') == rounds * 2


def test_new_feedback_invalidates_sample_repair_without_archiving_old_candidate(setup, failed_sample):
    library, runtime, candidates, _, args = setup
    comparisons, number, evaluation, _ = failed_sample
    next_args = args | {'feedback': '标题也改成中文。', 'validation_plan': None}
    newer = candidates.prepare(runtime, **next_args)
    assert newer != number
    with pytest.raises(StateConflict, match='反馈'):
        comparisons.queue_sample_repair(number, evaluation)
    with library.store.session() as db:
        assert db.execute('SELECT candidate_digest FROM skill_package_candidates WHERE id=?', (number,)).fetchone()[0]
        assert not db.execute('SELECT 1 FROM skill_package_sample_repairs WHERE candidate=?', (number,)).fetchone()


@pytest.mark.parametrize('change', ['archived_body', 'added_invocations', 'removed_dialogues', 'missing_baseline'])
def test_changed_failed_evidence_blocks_followup_before_model_dispatch(setup, failed_sample, monkeypatch, change):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, _, candidates, _, _ = setup
    comparisons, number, evaluation, payload = failed_sample
    comparisons.queue_sample_repair(number, evaluation)
    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            return proposal('技术栈逐项列出。')
        return passing_review(prompt)
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    if change == 'archived_body':
        with library.store.session() as db:
            payload['cases'][0]['artifacts']['a'] = '替换原失败文本'
            db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
        expected = '原失败样稿证据已变化'
    else:
        snapshot = comparisons.snapshot(number)
        signature = snapshot['signature']
        if change == 'added_invocations':
            signature['invocations'] = {'baseline': 'old', 'candidate': 'new'}
        elif change == 'removed_dialogues':
            signature.pop('dialogues')
        else:
            signature['dialogues'].pop('baseline')
        monkeypatch.setattr(comparisons, 'snapshot', lambda *_args, **_kwargs: snapshot)
        expected = '新候选复验的原材料、任务或规则已变化'
    comparisons.advance_sample_repair(number)
    status = candidates.status(number)
    assert status['execution']['state'] == 'waiting'
    assert expected in status['execution']['error']
    assert status['sample_repairs'][0]['next_evaluation'] is None
    assert comparisons.linked(number) == [evaluation]


def test_new_package_plan_capacity_is_frozen_and_rejects_excess_groups(setup):
    from copy import deepcopy
    library, runtime, candidates, _, args = setup
    plan = deepcopy(args['validation_plan'])
    plan['validation_cases'] = [dict(plan['validation_cases'][0], name=f'检查{i}', execution_group=f'组{i}') for i in range(7)]
    with pytest.raises(StateConflict, match='最多支持 4 个执行组'):
        candidates.prepare(runtime, **(args | {'validation_plan': plan}))
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    assert candidates.baseline(number)['inputs']['plan_execution_limit'] == 4
    with pytest.raises(StateConflict, match='最多支持 4 个执行组'):
        candidates.freeze_plan(number, plan, authorize=lambda db: None)
    assert candidates.baseline(number)['inputs']['validation_plan'] is None
    assert candidates.status(number)['usage']['attempted_dispatches'] == 0


def test_legacy_package_request_receipt_and_frozen_plan_survive_capability_upgrade(setup):
    from copy import deepcopy
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()[0])
        del inputs['plan_execution_limit']
        db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    assert candidates.prepare(runtime, **args) == number
    assert candidates.baseline(number)['inputs'] == inputs
    plan = deepcopy(args['validation_plan'])
    plan['validation_cases'] = [dict(plan['validation_cases'][0], name=f'旧检查{i}', execution_group=f'旧组{i}') for i in range(7)]
    with library.store.session() as db:
        inputs['validation_plan'] = None
        db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?', (json.dumps(inputs), number))
    candidates.freeze_plan(number, plan, authorize=lambda db: None)
    assert len(candidates.baseline(number)['inputs']['validation_plan']['validation_cases']) == 7
    assert candidates.prepare(runtime, **(args | {'validation_plan': plan})) == number


@pytest.mark.parametrize('call_limit,expected_state,expected_calls', [(1, 'waiting', 1), (2, 'planned', 2)])
def test_package_plan_capacity_repair_uses_original_metered_allowance(setup, call_limit, expected_state, expected_calls):
    import asyncio
    from copy import deepcopy
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    selection = {'alias': 'fixture'}
    candidates.authorize_execution(number, selection, call_limit, plan_only=True)
    cases = [dict(deepcopy(args['validation_plan']['validation_cases'][0]), name=f'检查{i}', execution_group=f'组{i}') for i in range(7)]
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        assert '最多支持 4 个执行组' in prompt
        selected = cases if len(prompts) == 1 else [dict(case, execution_group='共同草稿') for case in cases]
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': selected})
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['execution']['state'] == expected_state
    assert status['usage']['attempted_dispatches'] == expected_calls == len(prompts)
    assert status['candidate_rounds_used'] == 0 and status['candidate_digest'] is None
    if call_limit == 1:
        assert status['validation_plan'] is None
        assert 'dispatch_budget_exhausted' in status['execution']['error']
    else:
        assert len(status['validation_plan']['validation_cases']) == 7
        assert {case['execution_group'] for case in status['validation_plan']['validation_cases']} == {'共同草稿'}
    with library.store.session() as db:
        saved = list(db.execute('SELECT stage,response FROM skill_package_candidate_calls WHERE candidate=? ORDER BY attempt', (number,)))
        assert len(saved) == expected_calls
        assert all(row['stage'] == 'plan' for row in saved)
        assert len(json.loads(saved[0]['response'])['validation_cases']) == 7


def test_external_materials_default_run_plans_then_resumes_same_revision_after_freeze(setup, replay_sources):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision, generate_package_candidate

    _, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    candidates.authorize_execution(number, None, 3)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return json.dumps(args['validation_plan'])
        if len(calls) == 2:
            return proposal()
        return passing_review(prompt)

    async def execute():
        await execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture'))

    asyncio.run(execute())
    status = candidates.status(number)
    assert status['execution']['state'] == 'planned'
    assert status['execution']['error'] == 'replay_materials_required'
    assert status['candidate_readiness']['state'] == 'awaiting_materials'
    assert status['candidate_digest'] is None
    assert status['candidate_rounds_used'] == 0
    assert status['usage']['attempted_dispatches'] == 1
    with pytest.raises(StateConflict, match='replay_materials_required'):
        asyncio.run(generate_package_candidate(candidates, number, runner=runner, model_id='fixture',
                                              call_limit=3, authorize=lambda db: None))
    candidates.authorize_execution(number, None, 3)
    asyncio.run(execute())
    assert len(calls) == 1
    candidates.freeze_replay_materials(number, sources)
    candidates.authorize_execution(number, None, 3)
    asyncio.run(execute())
    status = candidates.status(number)
    assert status['candidate_readiness']['state'] == 'ready'
    assert status['execution']['state'] == 'reviewed'
    assert status['review']['verdict'] == 'pass'
    assert status['usage']['attempted_dispatches'] == 3
    assert status['candidate_rounds_used'] == 1
    assert status['published'] is False


def test_materials_and_multiple_scenario_bindings_freeze_atomically(setup, replay_sources):
    from copy import deepcopy
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    plan = deepcopy(args['validation_plan'])
    plan['validation_cases'].append(dict(plan['validation_cases'][0], name='另一个场景', delivery='草稿'))
    number = candidates.prepare(runtime, **(args | {'validation_plan': plan}))
    with pytest.raises(StateConflict, match='同时冻结完整场景绑定'):
        candidates.freeze_replay_materials(number, sources)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()[0] == 0
    candidates.freeze_replay_materials(number, sources, adjacent_cases=[{'name': '草稿任务', 'packet': '请交付草稿。'}],
                                      scenario_bindings={'原任务对照': '清晰导读', '草稿任务': '另一个场景'})
    assert candidates.status(number)['candidate_readiness']['state'] == 'ready'


def test_legacy_candidate_without_materials_stops_before_new_model_dispatch(setup, replay_sources):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        db.execute("INSERT INTO skill_package_candidate_calls(candidate,stage,attempt,request_digest,response) VALUES (?,'candidate',1,'old-request','{}')", (number,))
    candidates.authorize_execution(number, None, 4)
    async def runner(_):
        pytest.fail('已有候选但无事前材料时不应新增调用')
    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    status = candidates.status(number)
    assert status['execution']['state'] == 'waiting'
    assert status['execution']['error'] == 'replay_materials_missing_after_candidate'
    assert status['candidate_rounds_used'] == 1
    assert status['usage']['attempted_dispatches'] == 0
    assert status['replay_materials_digest'] is None


def test_materials_cannot_freeze_before_plan_and_can_retry_same_request_after_plan(setup, replay_sources):
    library, runtime, candidates, _, args = setup
    _, sources = replay_sources
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    with pytest.raises(StateConflict, match='先冻结验收计划'):
        candidates.freeze_replay_materials(number, sources)
    with library.store.session() as db:
        for table in ('skill_package_replay_materials', 'skill_package_replay_cases', 'skill_package_scenario_bindings'):
            assert db.execute(f'SELECT count(*) FROM {table} WHERE candidate=?', (number,)).fetchone()[0] == 0
    assert candidates.status(number)['usage']['attempted_dispatches'] == 0
    candidates.freeze_plan(number, args['validation_plan'], authorize=lambda db: None)
    result = candidates.freeze_replay_materials(number, sources)
    assert candidates.freeze_replay_materials(number, sources) == result
    assert candidates.status(number)['candidate_readiness']['state'] == 'ready'


@pytest.mark.parametrize('state', ['planned', 'waiting', 'failed', 'reviewed'])
def test_installed_revision_attention_is_read_only_scoped_and_actionable(setup, replay_sources, tmp_path, state):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 4)
    job = candidates.claim_execution()
    candidates.finish_execution(job, state, 'replay_materials_required')
    before = candidates.status(number)
    inbox = tmp_path / 'inbox'
    inbox.mkdir(exist_ok=True)
    auth = {'Authorization': 'Bearer test-token'}
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        assert client.get('/attention').status_code == 401
        for _ in range(2):
            response = client.get('/attention', headers=auth).raise_for_status().json()
            items = [item for item in response if item['type'] == 'installed_skill_revision']
            assert len(items) == 1
            item = items[0]
            assert item['revision_id'] == number and item['status'] == state
            assert 'freeze-skill-revision-materials' in item['action']
            assert item['inspect'] == f'skill-revision {number} --installed'
            assert item['usage']['attempted_dispatches'] == 0
            assert 'project/main.py' not in json.dumps(item)
            assert args['feedback'] not in json.dumps(item, ensure_ascii=False)
        scoped = client.get('/attention?source=research', headers=auth).raise_for_status().json()
        assert all(item['type'] != 'installed_skill_revision' for item in scoped)
        assert candidates.status(number) == before
        candidates.revoke_execution(number)
        assert all(item['type'] != 'installed_skill_revision' for item in client.get('/attention', headers=auth).json())


def test_installed_revision_attention_hides_superseded_and_no_change(setup):
    _, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    candidates.authorize_execution(first, None, 4)
    candidates.finish_execution(candidates.claim_execution(), 'planned')
    next_id = candidates.prepare(runtime, **(args | {'feedback': '标题也用中文。', 'validation_plan': None}))
    assert candidates.attention() == []
    candidates.authorize_execution(next_id, None, 4)
    candidates.finish_execution(candidates.claim_execution(), 'no_change_required')
    assert candidates.attention() == []


def test_planned_text_only_attention_explains_original_allowance(setup):
    _, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 4)
    candidates.finish_execution(candidates.claim_execution(), 'planned')
    item, = candidates.attention()
    assert '--call-limit 4' in item['action']
    assert 'freeze-skill-revision-materials' not in item['action']


def test_package_budget_extension_is_idempotent_and_resumes_original_metering(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 1)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return proposal() if '独立的经验 Agent' in prompt else passing_review(prompt)
    def run():
        asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    run()
    assert candidates.status(number)['execution']['state'] == 'waiting'
    expected = {'base_limit': 1, 'additional_calls': 1, 'total_limit': 2, 'used': 1}
    assert candidates.extend_budget(number, expected_total=1, total_limit=2) == expected
    assert candidates.extend_budget(number, expected_total=1, total_limit=2) == expected
    assert candidates.status(number)['execution']['state'] == 'waiting'
    assert len(calls) == 1
    with pytest.raises(StateConflict, match='已变化'):
        candidates.extend_budget(number, expected_total=1, total_limit=3)
    candidates.authorize_execution(number, None, 1)
    run()
    status = candidates.status(number)
    assert status['execution']['state'] == 'reviewed'
    assert status['dispatch_budget'] == expected | {'used': 2}
    assert status['candidate_rounds_used'] == 1
    assert len(calls) == 2
    assert not status['published']


@pytest.mark.parametrize('revoke_before_extension', [False, True])
def test_package_budget_api_requires_exhaustion_and_preserves_authorization(setup, tmp_path, revoke_before_extension):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 1)
    candidates.finish_execution(candidates.claim_execution(), 'waiting', 'dispatch_budget_exhausted')
    inbox = tmp_path / 'inbox'; inbox.mkdir(exist_ok=True)
    library.store.set_automatic_daily_limit(10)

    async def runner(_):
        pytest.fail('额度用完时不应派发')

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner=runner, model_id='fixture')) as client:
        endpoint = f'/skill-library/revisions/{number}'
        path = endpoint + '/budget'
        auth = {'Authorization': 'Bearer test-token'}
        body = {'expected_total': 1, 'total_limit': 2}
        assert client.put(path, json=body).status_code == 401
        assert client.put(path, headers=auth, json=body | {'total_limit': True}).status_code == 422
        assert client.put(path, headers=auth, json=body).status_code == 409
        with library.store.session() as db:
            db.execute("INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket) VALUES ('skill_package_revision',?,1,'','fixture','candidate',?,'validation')", (number, number))
        if revoke_before_extension:
            candidates.revoke_execution(number)
        before = candidates.status(number)['execution']
        rejection = client.post(endpoint + '/run', headers=auth, json={'allow_model_revision': True, 'call_limit': 1})
        assert rejection.status_code == 409
        assert '修订派发额度已耗尽' in rejection.json()['detail']
        assert candidates.status(number)['execution'] == before
        assert client.put(path, headers=auth, json=body).raise_for_status().json()['total_limit'] == 2
        assert candidates.status(number)['execution'] == before
        assert candidates.claim_execution() is None
        candidates.revoke_execution(number)
        assert client.put(path, headers=auth, json={'expected_total': 2, 'total_limit': 3}).status_code == 409


def test_package_budget_follows_feedback_cycle_without_changing_base_allowance(setup):
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    candidates.authorize_execution(first, None, 1)
    candidates.finish_execution(candidates.claim_execution(), 'waiting')
    with library.store.session() as db:
        db.execute("INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket) VALUES ('skill_package_revision',?,1,'','fixture','plan',?,'validation')", (first, first))
    candidates.extend_budget(first, expected_total=1, total_limit=3)
    second = candidates.prepare(runtime, **(args | {'feedback': '标题也用中文。', 'validation_plan': None}))
    assert candidates.status(second)['dispatch_budget'] == {'base_limit': 1, 'additional_calls': 2, 'total_limit': 3, 'used': 1}
    candidates.authorize_execution(second, None, 1)
    with library.store.session() as db:
        candidates.require_cycle_budget(db, second, 1)
    with pytest.raises(StateConflict):
        candidates.extend_budget(first, expected_total=3, total_limit=4)


def test_package_budget_concurrent_retries_add_once_and_keep_three_rounds(setup):
    from concurrent.futures import ThreadPoolExecutor
    from personal_ai.agents.experience import SkillPatchError
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 1)
    candidates.finish_execution(candidates.claim_execution(), 'waiting')
    with library.store.session() as db:
        db.execute("INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket) VALUES ('skill_package_revision',?,1,'','fixture','plan',?,'validation')", (number, number))
        for attempt in (1, 2, 3):
            db.execute("INSERT INTO skill_package_candidate_calls(candidate,stage,attempt,request_digest,response) VALUES (?,'candidate',?,'old','{}')", (number, attempt))
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(candidates.extend_budget, number, expected_total=1, total_limit=3) for _ in range(2)]
        assert all(f.result()['additional_calls'] == 2 for f in futures)
    with library.store.session() as db:
        with pytest.raises(SkillPatchError, match='三轮'):
            candidates.require_cycle_budget(db, number, 1, candidate_proposal=True)
        candidates.require_cycle_budget(db, number, 1)


def test_budget_history_keeps_receipts_across_feedback_and_does_not_invent_old_records(setup):
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    candidates.authorize_execution(first, None, 1)
    candidates.finish_execution(candidates.claim_execution(), 'waiting')
    with library.store.session() as db:
        db.execute("INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket) VALUES ('skill_package_revision',?,1,'','fixture','plan',?,'validation')", (first, first))
    candidates.extend_budget(first, expected_total=1, total_limit=3)
    candidates.extend_budget(first, expected_total=1, total_limit=3)
    history = candidates.status(first)['budget_history']
    assert len(history['changes']) == 1
    assert history['changes'][0]['candidate'] == first
    assert (history['changes'][0]['expected_total'], history['changes'][0]['total_limit']) == (1, 3)
    assert history['unrecorded_additional_calls'] == 0
    second = candidates.prepare(runtime, **(args | {'feedback': '标题也用中文。', 'validation_plan': None}))
    assert candidates.status(second)['budget_history'] == history
    with library.store.session() as db:
        library.store.add_dispatch_budget(db, 'skill_package_revision', first, 2)
    historical = candidates.status(second)['budget_history']
    assert historical['changes'] == history['changes']
    assert historical['unrecorded_additional_calls'] == 2


def test_budget_equal_target_without_matching_receipt_is_not_claimed_success(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 1)
    candidates.finish_execution(candidates.claim_execution(), 'waiting')
    with library.store.session() as db:
        library.store.add_dispatch_budget(db, 'skill_package_revision', number, 2)
    with pytest.raises(StateConflict, match='没有对应追加回执'):
        candidates.extend_budget(number, expected_total=1, total_limit=3)
    assert candidates.status(number)['dispatch_budget']['additional_calls'] == 2


def test_merged_legacy_budget_roots_preserve_sum_and_history(setup):
    library, runtime, candidates, _, args = setup
    first = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (first,)).fetchone()[0])
        inputs['feedback'] = '补充风险。'
        inputs.pop('feedback_history')
        legacy = db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
            ('legacy-budget-request', candidates.status(first)['parent'], json.dumps(inputs, ensure_ascii=False))).lastrowid
    candidates = PackageCandidates(SkillLibrary(Store(library.store.path)))
    for number, added in ((first, 2), (legacy, 3)):
        candidates.authorize_execution(number, None, 1)
        candidates.finish_execution(candidates.claim_execution(), 'waiting')
        with library.store.session() as db:
            db.execute("INSERT INTO model_calls(kind,owner,attempt,arm,model,stage,budget_owner,budget_bucket) VALUES ('skill_package_revision',?,1,'','fixture','plan',?,'validation')", (number, number))
        candidates.extend_budget(number, expected_total=1, total_limit=1 + added)
    latest = candidates.prepare(runtime, **(args | {'feedback': '标题中文。', 'validation_plan': None}))
    status = candidates.status(latest)
    assert status['dispatch_budget'] == {'base_limit': 1, 'additional_calls': 5, 'total_limit': 6, 'used': 2}
    assert [row['candidate'] for row in status['budget_history']['changes']] == [first, legacy]
    assert status['budget_history']['unrecorded_additional_calls'] == 0
    assert candidates.prepare(runtime, **(args | {'feedback': '标题中文。', 'validation_plan': None})) == latest
    assert candidates.status(latest)['dispatch_budget'] == status['dispatch_budget']


def test_added_revision_budget_does_not_bypass_daily_shared_limit(setup):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, _, args = setup
    library.store.set_automatic_daily_limit(1)
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 1)
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return proposal() if '独立的经验 Agent' in prompt else passing_review(prompt)
    def run():
        asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=lambda _: (runner, 'fixture')))
    run()
    candidates.extend_budget(number, expected_total=1, total_limit=2)
    candidates.authorize_execution(number, None, 1)
    run()
    status = candidates.status(number)
    assert status['execution']['state'] == 'waiting'
    assert 'daily_dispatch_budget_exhausted' in status['execution']['error']
    assert status['dispatch_budget']['used'] == 1 and len(calls) == 1
    assert len(status['budget_history']['changes']) == 1
    library.store.set_automatic_daily_limit(2)
    candidates.authorize_execution(number, None, 1)
    run()
    assert candidates.status(number)['execution']['state'] == 'reviewed'
    assert len(calls) == 2


def test_unplanned_revision_guidance_requires_plan_before_materials(setup, replay_sources):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    candidates.authorize_execution(number, None, 4)
    candidates.finish_execution(candidates.claim_execution(), 'waiting', 'service_interrupted')
    before = candidates.status(number)
    notice = before['candidate_readiness']['notice']
    assert '--plan-only' in notice
    assert f'run-installed-skill-revision {number}' in notice
    item, = candidates.attention()
    assert item['action'] == notice
    assert candidates.status(number) == before
    candidates.freeze_plan(number, args['validation_plan'], authorize=lambda db: None)
    notice = candidates.status(number)['candidate_readiness']['notice']
    assert 'freeze-skill-revision-materials' in notice
    assert '--plan-only' not in notice


def test_consistency_review_preserves_merged_feedback_and_reuses_saved_review(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate, review_package_candidate
    library, runtime, candidates, _, args = setup
    candidates.prepare(runtime, **args)
    new_args = args | {'feedback': '改为表格，但保留主题分组。', 'validation_plan': None}
    number = candidates.prepare(runtime, **new_args)
    inputs = candidates.baseline(number)['inputs']
    assert candidates.prepare(runtime, **new_args) == number
    assert candidates.baseline(number)['inputs'] == inputs
    plan = json.loads(json.dumps(args['validation_plan']))
    plan['validation_cases'][0]['sources'] = [
        {'source': 'feedback', 'feedback_index': index, 'quote': text}
        for index, text in enumerate(inputs['feedback_history'])]
    candidates.freeze_plan(number, plan, authorize=lambda db: None)
    async def writer(prompt):
        return proposal()
    seen = []
    async def reviewer(prompt):
        seen.append(prompt)
        feedback = json.loads(prompt.rsplit('\n', 1)[1])['feedback']
        assert feedback == inputs['feedback']
        assert feedback.index(args['feedback']) < feedback.index(new_args['feedback'])
        assert '第 1 次明确反馈' in feedback and '第 2 次明确反馈' in feedback
        return passing_review(prompt)
    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='fixture',
        call_limit=3, authorize=lambda db: None))
    options = dict(runner=reviewer, model_id='fixture', authorize=lambda db: None)
    asyncio.run(review_package_candidate(candidates, number, **options))
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    asyncio.run(review_package_candidate(restarted, number, **options))
    assert len(seen) == 1


@pytest.mark.parametrize('revoke_before_resume', [False, True])
def test_planning_error_survives_budget_wait_and_resume_preserves_request(setup, revoke_before_resume):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    candidates.authorize_execution(number, None, 1, plan_only=True)
    seen = []
    async def planner(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            return '{}'
        assert '上一轮计划响应无效' in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
            {'name': '清晰导读', 'condition': '分点讲解', 'delivery': '正式稿', 'sources': ['R1']}]})
    def execute(service):
        asyncio.run(execute_package_revision(service, service.claim_execution(), resolve_runner=lambda _: (planner, 'fixture')))
    execute(candidates)
    waiting = candidates.status(number)
    assert waiting['execution']['error'] == 'dispatch_budget_exhausted'
    assert len(waiting['plan_errors']) == 1
    assert waiting['plan_errors'][0]['attempt'] == 1
    assert 'missing' in waiting['plan_errors'][0]['error']
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.status(number)['plan_errors'] == waiting['plan_errors']
    if revoke_before_resume:
        restarted.revoke_execution(number)
    stopped = restarted.status(number)
    with pytest.raises(StateConflict, match='派发额度已耗尽'):
        restarted.authorize_execution(number, None, 1, plan_only=True)
    assert restarted.status(number) == stopped
    assert restarted.claim_execution() is None
    restarted.extend_budget(number, expected_total=1, total_limit=2)
    restarted.authorize_execution(number, None, 1, plan_only=True)
    execute(restarted)
    final = restarted.status(number)
    assert final['execution']['state'] == 'planned'
    assert final['plan_errors'] == waiting['plan_errors']
    assert final['dispatch_budget']['used'] == 2
    assert len(seen) == 2
    assert final['candidate_rounds_used'] == 0


@pytest.mark.parametrize('script_grant', [False, True])
def test_script_replay_gap_stops_default_revision_before_model_dispatch(setup, script_grant):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision, generate_package_candidate

    library, runtime, candidates, _, args = setup
    with library.store.session() as db:
        db.execute("UPDATE runtime_permissions SET capabilities=?,skill_scripts=? WHERE task_id=?",
                   (json.dumps(['document.read', 'shell.command']), script_grant, args['task_id']))
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    assert candidates.replay_conditions(number)['tool_scope']['skill_scripts'] is script_grant
    candidates.authorize_execution(number, None, 3)

    def unexpected_runner(_):
        pytest.fail('不支持的回放环境不应派发模型')

    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=unexpected_runner))
    status = candidates.status(number)
    assert status['execution']['state'] == 'waiting'
    assert status['execution']['error'] == 'replay_script_environment_unavailable'
    assert status['usage']['attempted_dispatches'] == 0
    assert status['candidate_rounds_used'] == 0
    assert status['validation_plan'] is None
    assert status['candidate_digest'] is None
    with library.store.session() as db:
        db.execute("UPDATE runtime_permissions SET capabilities='[\"document.read\"]',skill_scripts=0 WHERE task_id=?", (args['task_id'],))
    assert candidates.prepare(runtime, **(args | {'validation_plan': None})) == number
    assert candidates.candidate_readiness(number)['reason'] == 'replay_script_environment_unavailable'
    candidates.freeze_plan(number, args['validation_plan'], authorize=lambda db: None)
    with pytest.raises(StateConflict, match='replay_script_environment_unavailable'):
        asyncio.run(generate_package_candidate(candidates, number, runner=unexpected_runner,
            model_id='fixture', call_limit=3, authorize=lambda db: None))
    assert candidates.status(number)['usage']['attempted_dispatches'] == 0


@pytest.mark.parametrize('defect', [None, 'cache_missing', 'mount_missing', 'unauthorized_resource', 'environment_changed'])
def test_single_turn_script_candidate_checks_original_evidence_before_generation(setup, tmp_path, monkeypatch, defect):
    import asyncio
    from base64 import b64encode
    from pathlib import Path

    from fastapi.testclient import TestClient

    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.agents.executor import runtime_skill_prompt
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.application.package_revision_service import execute_package_revision
    from personal_ai.artifacts.script_environment import ScriptEnvironmentCache
    from personal_ai.artifacts.script_inputs import capture_script_inputs
    from personal_ai.artifacts.script_outputs import capture_script_outputs
    from personal_ai.domain.calls import ToolCall
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget

    library, runtime, candidates, item, args = setup
    document = library.trial_document(item['version'])
    selection = {'alias': 'fixture', 'endpoint': 'fixture', 'provider': 'fixture', 'model': 'fixture',
                 'configuration': sha256(b'pi-direct:fixture/fixture').hexdigest()}
    task, session = runtime.create_submission('解释项目', '解释项目',
        system_messages=lambda _: (runtime_skill_prompt(item['version'], document['markdown']),),
        mode='interactive', skill_scope='installed', skill_version=item['version'], project_key='项目甲',
        skill_trial={'version': item['version'], 'digest': item['digest'],
                     'rules_digest': item['acceptance_rules']['digest']}, model_selection=selection)
    read_scope = [str(tmp_path / 'other.txt')] if defect == 'unauthorized_resource' else None
    with library.store.session() as db:
        db.execute('UPDATE runtime_permissions SET capabilities=?,skill_scripts=1,read_files=? WHERE task_id=?',
                   (json.dumps(['document.read', 'shell.command']), json.dumps(read_scope) if read_scope else None, task))
    source = tmp_path / 'runtime-fixture'
    source.write_text('用于核对缓存身份的合成材料')
    cache = ScriptEnvironmentCache(tmp_path / 'script-environments')
    mounts = {source: source}
    if defect != 'mount_missing':
        mounts[Path('/lib')] = source
    digest = '0' * 64 if defect == 'cache_missing' else cache.capture(mounts).digest
    launcher = {'fixture': '隔离器身份'}
    monkeypatch.setattr('personal_ai.runtime.script_environment.script_launcher_identity', lambda: launcher)
    manifest = {'fixture': '运行实现'}
    environment = {'manifest': manifest, 'digest': sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()}
    monkeypatch.setattr('personal_ai.evaluation.read_replay.replay_environment',
                        lambda: {'digest': 'changed'} if defect == 'environment_changed' else environment)
    model_call = runtime.start_model_call(task, session, 1)
    script = runtime.record_tool_call(task, session, ToolCall('script', 'bash', {}), status='dispatched',
        script_workspace=(None, [], None), script_inputs=capture_script_inputs([]),
        script_environment=environment | {'script_runtime': {'digest': digest, 'launcher': launcher,
                            'runtimes': [{'name': 'node', 'executable': str(source), 'libraries': []}]}})
    runtime.finish_tool_call(script, status='ok')
    artifact = runtime.finish_model_call(model_call, status='completed', final_text='一大段源码讲解。')
    number = candidates.prepare(runtime, **(args | {'task_id': task, 'artifact_id': artifact['id']}))
    assert candidates.baseline(number)['inputs']['plan_execution_limit'] == 1
    assert candidates.candidate_readiness(number)['state'] == 'pending_verification'
    candidates.authorize_execution(number, selection, 6)
    candidate_prompts = []

    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            candidate_prompts.append(prompt)
            return proposal('按主题逐项说明。' if len(candidate_prompts) > 1 else '按主题分点。')
        return passing_review(prompt)

    def resolve_runner(_):
        assert defect is None, '预检失败前不得解析模型'
        return runner, 'fixture'

    asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=resolve_runner))
    status = candidates.status(number)
    if defect:
        assert status['execution']['state'] == 'waiting'
        assert status['usage']['attempted_dispatches'] == 0
        assert status['candidate_digest'] is None
    else:
        assert status['execution']['state'] == 'reviewed'
        assert status['usage']['attempted_dispatches'] == 2
        comparisons = PackageComparisons(candidates, Evaluations(library.store))
        manifest_path = cache.root / digest / 'manifest.json'
        moved_manifest = manifest_path.with_suffix('.offline')
        manifest_path.rename(moved_manifest)

        class Runner(PiRunner):
            async def budget(self, **kwargs):
                return ContextBudget(32000, 4096)

            async def run(self, *args, **kwargs):
                pytest.fail('缓存缺失不得调用模型')

        inbox = tmp_path / 'inbox'
        inbox.mkdir()
        app = create_app(tmp_path, inbox, 'test-token', Runner(tmp_path, 'fixture', 'fixture', None),
                         model_id='fixture', runtime_service=RuntimeService(runtime, lambda: None))
        with TestClient(app) as client:
            response = client.post(f'/skill-library/revisions/{number}/original-comparison',
                                   headers={'Authorization': 'Bearer test-token'},
                                   json={'allow_model_evaluation': True, 'call_limit': 4})
            assert response.status_code == 409, response.text
            assert '无法复用原脚本运行环境' in response.text
        assert comparisons.linked(number) == []
        with library.store.session() as db:
            assert db.execute('SELECT 1 FROM skill_package_trial_versions WHERE candidate=?', (number,)).fetchone() is None
            assert db.execute('SELECT 1 FROM evaluations').fetchone() is None
        moved_manifest.rename(manifest_path)
        assert comparisons.snapshot(number)['case'].shell

        budget = ContextBudget(32000, 4096)
        evaluation = comparisons.submit(number, inbox, 'fixture', budget, 8)
        outputs = tmp_path / 'frozen-sample'
        outputs.mkdir()
        bundles = {}
        for label, body in {'a': '脚本产出的失败正文', 'b': '基线正文'}.items():
            (outputs / 'report.md').write_text(body)
            (outputs / 'figure.bin').write_bytes(b'\x00\xff')
            raw, files, failure = capture_script_outputs(outputs)
            assert failure is None
            bundles[label] = [{'archive_base64': b64encode(raw).decode(), 'files': files, 'sha256': sha256(raw).hexdigest()}]
        with library.store.session() as db:
            request = json.loads(db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        case = {'shell': True, 'mapping': {'a': 'candidate', 'b': 'baseline'}, 'script_artifacts': bundles,
                'artifacts': {'a': '助手回复', 'b': '基线回复'},
                'reviews': {'a': {'verdict': 'revise', 'findings': ['须分点。']}, 'b': {'verdict': 'pass'}}}
        payload = {'package_comparison_request': request, 'versions': request['versions'],
                   'package_digests': request['signature']['packages'], 'cases': [case]}

        def finish_with(value):
            with library.store.session() as db:
                db.execute("UPDATE evaluations SET status='succeeded',payload=?,request=NULL WHERE id=?",
                           (json.dumps(value), evaluation))

        finish_with(payload | {'cases': [case | {'script_artifacts': {'a': bundles['a']}}]})
        with pytest.raises(StateConflict, match='缺少双侧冻结交付文件'):
            comparisons.queue_sample_repair(number, evaluation)
        corrupt = bundles | {'b': [bundles['b'][0] | {'sha256': 'changed'}]}
        finish_with(payload | {'cases': [case | {'script_artifacts': corrupt}]})
        with pytest.raises(StateConflict, match='冻结脚本产物归档或清单不完整'):
            comparisons.queue_sample_repair(number, evaluation)
        assert candidates.repair_history(number) == []
        finish_with(payload)
        with library.store.session() as db:
            original = db.execute('SELECT content FROM runtime_script_inputs WHERE tool_record_id=?', (script,)).fetchone()[0]
            db.execute('UPDATE runtime_script_inputs SET content=? WHERE tool_record_id=?', (b'changed', script))
        with pytest.raises(StateConflict, match='脚本输入快照摘要不匹配'):
            comparisons.queue_sample_repair(number, evaluation)
        assert candidates.repair_history(number) == []
        with library.store.session() as db:
            db.execute('UPDATE runtime_script_inputs SET content=? WHERE tool_record_id=?', (original, script))

        assert comparisons.queue_sample_repair(number, evaluation)
        assert not comparisons.queue_sample_repair(number, evaluation)
        asyncio.run(execute_package_revision(candidates, candidates.claim_execution(), resolve_runner=resolve_runner))
        prompt = candidate_prompts[-1]
        assert '脚本产出的失败正文' in prompt and 'binary_not_inspected' in prompt and '须分点。' in prompt
        assert 'archive_base64' not in prompt
        assert candidates.status(number)['usage']['attempted_dispatches'] == 4
        followup = comparisons.resume_sample_comparison(number)
        assert followup is not None and followup != evaluation
        with library.store.session() as db:
            assert json.loads(comparisons.evaluations.read(db, evaluation)['payload']) == payload
            recheck = json.loads(comparisons.evaluations.read(db, followup)['request'])
        assert recheck['signature']['materials'] == request['signature']['materials']
        assert recheck['signature']['dialogues']['baseline'] == request['signature']['dialogues']['baseline']
        assert recheck['call_limit'] == request['call_limit']
        with pytest.raises(StateConflict, match='脚本修订发布仍需专项证据验收'):
            comparisons.publish(number, followup, expected_policy_revision=1)


def _record_original_script_evidence(library, runtime, args, *, missing=False, call_id='original-script'):
    from personal_ai.domain.calls import ToolCall
    session = runtime.latest_session(args['task_id'])['id']
    with library.store.session() as db:
        db.execute("UPDATE runtime_permissions SET capabilities=?,skill_scripts=1 WHERE task_id=?",
                   (json.dumps(['document.read', 'shell.command']), args['task_id']))
    environment = {'digest': 'saved-before-execution', 'manifest': {'node': 'original'}}
    snapshot = (b'frozen-workspace', [], None)
    call = runtime.record_tool_call(args['task_id'], session, ToolCall(call_id, 'bash', {}),
        status='dispatched', script_environment=None if missing else environment,
        script_workspace=None if missing else snapshot)
    runtime.finish_tool_call(call, status='ok')
    artifact = runtime.complete_reply(args['task_id'], session, '完成原任务', turn_detail={})
    return call, args | {'artifact_id': artifact['id']}, environment


def test_revision_freezes_original_script_evidence_without_reading_current_environment(setup, monkeypatch):
    library, runtime, candidates, _, args = setup
    call, args, environment = _record_original_script_evidence(library, runtime, args)
    monkeypatch.setattr('personal_ai.evaluation.environment.replay_environment',
                        lambda: pytest.fail('创建反馈不能用当前环境替代原证据'))
    number = candidates.prepare(runtime, **args)
    frozen = candidates.replay_conditions(number)
    assert [item['tool_record_id'] for item in frozen['script_evidence']['calls']] == [call]
    evidence, = candidates.script_replay_evidence(number)
    assert evidence['environment'] == environment
    assert evidence['initial_workspace']['content'] == b'frozen-workspace'
    assert candidates.candidate_readiness(number)['reason'] == 'replay_script_environment_unavailable'
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    assert restarted.script_replay_evidence(number) == [evidence]
    assert restarted.prepare(runtime, **args) == number


@pytest.mark.parametrize('change', ['environment', 'workspace', 'manifest', 'failure', 'task', 'time'])
def test_frozen_script_reference_rejects_changed_or_reassigned_records(setup, change):
    library, runtime, candidates, _, args = setup
    call, args, _ = _record_original_script_evidence(library, runtime, args)
    number = candidates.prepare(runtime, **args)
    with library.store.session() as db:
        if change == 'environment':
            db.execute("UPDATE runtime_script_environments SET environment='{}' WHERE tool_record_id=?", (call,))
        elif change == 'workspace':
            db.execute('UPDATE runtime_script_workspaces SET content=? WHERE tool_record_id=?', (b'changed', call))
        elif change == 'manifest':
            db.execute("UPDATE runtime_script_workspaces SET manifest='[{}]' WHERE tool_record_id=?", (call,))
        elif change == 'failure':
            db.execute("UPDATE runtime_script_workspaces SET failure='changed' WHERE tool_record_id=?", (call,))
        elif change == 'task':
            # 外键保持有效，改为同任务另一会话也不能通过原会话引用核验。
            other_session = db.execute("INSERT INTO runtime_sessions(task_id,attempt,role,created_at,updated_at) VALUES (?,1,'executor','now','now') RETURNING id", (args['task_id'],)).fetchone()[0]
            db.execute('UPDATE runtime_tool_calls SET session_id=? WHERE id=?', (other_session, call))
        else:
            db.execute("UPDATE runtime_tool_calls SET created_at='9999-01-01' WHERE id=?", (call,))
    with pytest.raises(StateConflict, match='脚本'):
        candidates.script_replay_evidence(number)


def test_missing_historical_script_evidence_stays_missing_after_feedback(setup):
    library, runtime, candidates, _, args = setup
    call, args, _ = _record_original_script_evidence(library, runtime, args, missing=True)
    number = candidates.prepare(runtime, **args)
    evidence, = candidates.script_replay_evidence(number)
    assert evidence['environment'] is None and evidence['initial_workspace'] is None
    with library.store.session() as db:
        db.execute('INSERT INTO runtime_script_environments VALUES (?,?)', (call, '{"digest":"late"}'))
    assert candidates.prepare(runtime, **args) == number
    with pytest.raises(StateConflict):
        candidates.script_replay_evidence(number)


def test_original_script_evidence_excludes_later_calls(setup):
    from personal_ai.domain.calls import ToolCall
    library, runtime, candidates, _, args = setup
    first, args, _ = _record_original_script_evidence(library, runtime, args)
    session = runtime.latest_session(args['task_id'])['id']
    later = runtime.record_tool_call(args['task_id'], session, ToolCall('later', 'bash', {}), status='dispatched',
                                    script_environment={'digest': 'after-artifact'})
    number = candidates.prepare(runtime, **args)
    assert [item['tool_record_id'] for item in candidates.script_replay_evidence(number)] == [first]
    assert later != first


@pytest.mark.parametrize('change', [None, 'bytes', 'manifest', 'failure'])
def test_original_script_input_reference_is_frozen_and_verified(setup, tmp_path, change):
    from personal_ai.artifacts.script_inputs import capture_script_inputs
    library, runtime, candidates, _, args = setup
    call, args, _ = _record_original_script_evidence(library, runtime, args)
    source = tmp_path / 'approved-input'
    source.write_bytes(b'original-input')
    raw, manifest, failure = capture_script_inputs([source])
    with library.store.session() as db:
        db.execute('INSERT INTO runtime_script_inputs VALUES (?,?,?,?,?)',
                   (call, json.dumps(manifest), raw, sha256(raw).hexdigest(), failure))
    number = candidates.prepare(runtime, **args)
    source.unlink()
    if change:
        with library.store.session() as db:
            if change == 'bytes':
                db.execute('UPDATE runtime_script_inputs SET content=? WHERE tool_record_id=?', (b'changed', call))
            elif change == 'manifest':
                db.execute("UPDATE runtime_script_inputs SET manifest='[]' WHERE tool_record_id=?", (call,))
            else:
                db.execute("UPDATE runtime_script_inputs SET failure='unreadable' WHERE tool_record_id=?", (call,))
        with pytest.raises(StateConflict):
            candidates.script_replay_evidence(number)
    else:
        evidence, = candidates.script_replay_evidence(number)
        assert evidence['inputs']['content'] == raw
        assert evidence['inputs']['manifest'] == manifest
        assert candidates.candidate_readiness(number)['reason'] == 'replay_script_environment_unavailable'


def test_legacy_script_reference_does_not_acquire_later_input_evidence(setup):
    from personal_ai.artifacts.script_inputs import capture_script_inputs
    from personal_ai.skills.script_evidence import freeze_script_evidence, read_script_evidence

    library, runtime, _, _, args = setup
    call, args, _ = _record_original_script_evidence(library, runtime, args)
    with library.store.session() as db:
        artifact = db.execute('SELECT * FROM runtime_artifacts WHERE id=?', (args['artifact_id'],)).fetchone()
        frozen = freeze_script_evidence(db, artifact)
        del frozen['calls'][0]['inputs_digest']  # 输入快照功能加入之前的引用格式。
        raw, manifest, failure = capture_script_inputs([])
        db.execute('INSERT INTO runtime_script_inputs VALUES (?,?,?,?,?)',
                   (call, json.dumps(manifest), raw, sha256(raw).hexdigest(), failure))
        evidence, = read_script_evidence(db, dict(artifact), frozen)
    assert evidence['inputs'] is None
    assert 'inputs_digest' not in evidence


@pytest.mark.parametrize('missing_start', [False, True])
def test_script_replay_start_uses_first_dispatch_after_frozen_user_boundary(setup, missing_start):
    from personal_ai.domain.calls import ToolCall
    from personal_ai.domain.session import Message

    library, runtime, candidates, _, args = setup
    before, args, _ = _record_original_script_evidence(library, runtime, args)
    session = runtime.latest_session(args['task_id'])['id']
    runtime.append_message(session, Message('user', '根据现有草稿继续交付'))
    denied = runtime.record_tool_call(args['task_id'], session, ToolCall('denied', 'bash', {}), status='denied')
    first, args, _ = _record_original_script_evidence(library, runtime, args, missing=missing_start, call_id='first-after-user')
    last, args, _ = _record_original_script_evidence(library, runtime, args, call_id='last-after-user')
    number = candidates.prepare(runtime, **args)
    frozen = candidates.replay_conditions(number)['script_evidence']
    assert frozen['start_tool_record_id'] == first
    evidence = candidates.script_replay_evidence(number)
    assert [item['tool_record_id'] for item in evidence] == [before, denied, first, last]
    start, = [item for item in evidence if item['is_replay_start']]
    assert start['tool_record_id'] == first
    if missing_start:
        assert start['environment'] is None and start['initial_workspace'] is None
    assert candidates.candidate_readiness(number)['reason'] == 'replay_script_environment_unavailable'


@pytest.mark.parametrize('dispatched', [False, True])
def test_script_replay_evidence_distinguishes_cancelled_proposals_from_unconfirmed_calls(setup, dispatched):
    from personal_ai.domain.calls import ToolCall
    from personal_ai.domain.session import Message
    from personal_ai.skills.script_evidence import script_replay_options

    library, runtime, candidates, _, args = setup
    task = args['task_id']
    session = runtime.latest_session(task)['id']
    runtime.append_message(session, Message('user', '生成交付'))
    interrupted = runtime.record_tool_call(task, session, ToolCall('interrupted-bash', 'bash'))
    runtime.record_tool_call(task, session, ToolCall('interrupted-read', 'read'))
    if dispatched:
        runtime.dispatch_tool_call(interrupted, side_effect='process')
    assert runtime.reconcile_interrupted_tools(task, session) is dispatched
    first, args, _ = _record_original_script_evidence(library, runtime, args)
    number = candidates.prepare(runtime, **args)
    frozen = candidates.replay_conditions(number)['script_evidence']
    evidence = candidates.script_replay_evidence(number)
    assert frozen['reads'] == []
    assert frozen['start_tool_record_id'] == (interrupted if dispatched else first)
    assert evidence[0]['tool_record_id'] == interrupted
    if dispatched:
        assert evidence[0]['status'] == 'unknown'
        with pytest.raises(StateConflict, match='未确认结果'):
            script_replay_options(evidence)
    else:
        assert evidence[0]['status'] == 'cancelled'
        assert evidence[0]['reason'] == 'tool_dispatch_interrupted'


@pytest.mark.parametrize('change', ['content', 'created_at', 'status'])
def test_script_replay_boundary_and_dispatch_state_cannot_drift(setup, change):
    library, runtime, candidates, _, args = setup
    call, args, _ = _record_original_script_evidence(library, runtime, args)
    number = candidates.prepare(runtime, **args)
    frozen = candidates.replay_conditions(number)['script_evidence']
    with library.store.session() as db:
        if change == 'status':
            db.execute("UPDATE runtime_tool_calls SET status='denied' WHERE id=?", (call,))
        elif change == 'content':
            db.execute("UPDATE runtime_messages SET content='changed' WHERE id=?",
                       (frozen['context_boundary']['message_id'],))
        else:
            db.execute("UPDATE runtime_messages SET created_at='2099-01-01' WHERE id=?",
                       (frozen['context_boundary']['message_id'],))
    with pytest.raises(StateConflict):
        candidates.script_replay_evidence(number)


def test_legacy_script_evidence_does_not_infer_a_replay_start(setup):
    from personal_ai.skills.script_evidence import freeze_script_evidence, read_script_evidence

    library, runtime, _, _, args = setup
    _, args, _ = _record_original_script_evidence(library, runtime, args)
    with library.store.session() as db:
        artifact = db.execute('SELECT * FROM runtime_artifacts WHERE id=?', (args['artifact_id'],)).fetchone()
        frozen = freeze_script_evidence(db, artifact)
        for item in frozen['calls']:
            del item['status']
        item, = read_script_evidence(db, dict(artifact), frozen)
    assert 'is_replay_start' not in item


def test_script_replay_without_dispatch_after_boundary_does_not_reuse_old_workspace(setup):
    from personal_ai.domain.session import Message

    library, runtime, candidates, _, args = setup
    _, args, _ = _record_original_script_evidence(library, runtime, args)
    session = runtime.latest_session(args['task_id'])['id']
    runtime.append_message(session, Message('user', '只解释已有结果'))
    artifact = runtime.complete_reply(args['task_id'], session, '已有结果说明', turn_detail={})
    number = candidates.prepare(runtime, **(args | {'artifact_id': artifact['id']}))
    frozen = candidates.replay_conditions(number)['script_evidence']
    assert frozen['start_tool_record_id'] is None
    assert not any(item['is_replay_start'] for item in candidates.script_replay_evidence(number))


@pytest.mark.parametrize('comparison_ready', [{'unlimited': True}, {'unlimited': True, 'unlimited_model': True}], indirect=True)
def test_original_comparison_preserves_optional_limits_without_treating_them_as_missing(setup, comparison_ready, tmp_path):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    snapshot = comparisons.snapshot(number)
    assert snapshot['limits'] == {'tool_calls': None, 'tool_proposals': None}
    assert candidates.replay_conditions(number)['limits']['context_chars_limit'] is None
    evaluation = comparisons.submit(number, tmp_path / 'inbox', 'fixture', ContextBudget(32000, 4096), 4)
    assert comparisons.submit(number, tmp_path / 'inbox', 'fixture', ContextBudget(32000, 4096), 4) == evaluation
    with pytest.raises(StateConflict, match='额度已冻结'):
        comparisons.submit(number, tmp_path / 'inbox', 'fixture', ContextBudget(32000, 4096), 5)


@pytest.mark.parametrize('plan_only', [False, True])
@pytest.mark.parametrize('reason', ['output_limit', 'provider_connection'])
def test_incomplete_package_dispatch_is_not_replayed_and_output_limit_stays_distinct(setup, plan_only, reason):
    import asyncio
    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.application.package_revision_service import execute_package_revision

    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **(args | {'validation_plan': None} if plan_only else args))
    candidates.authorize_execution(number, None, 4, plan_only=plan_only)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        raise WorkerError('供应商停止', reason=reason, tokens=5868,
                          token_usage={'input': 1772, 'output': 4096, 'reasoning': 4096},
                          partial_text='{"verdict":')

    def run(service):
        asyncio.run(execute_package_revision(service, service.claim_execution(),
                                            resolve_runner=lambda _: (runner, 'fixture')))

    run(candidates)
    before = candidates.status(number)
    assert before['execution']['error'] == reason
    assert before['usage']['attempted_dispatches'] == 1
    assert before['dispatch_budget']['used'] == 1
    restarted = PackageCandidates(SkillLibrary(Store(library.store.path)))
    restarted.authorize_execution(number, None, 4, plan_only=plan_only)
    run(restarted)
    after = restarted.status(number)
    assert len(calls) == 1
    assert after['execution']['state'] == 'waiting'
    assert after['candidate_digest'] is None
    assert after['usage'] == before['usage']
    assert after['dispatch_budget'] == before['dispatch_budget']
    assert after['candidate_rounds_used'] == before['candidate_rounds_used']
    if reason == 'output_limit':
        assert after['execution']['error'] == 'output_limit'
        assert after['output_diagnostic'] == before['output_diagnostic']
        item, = restarted.attention()
        assert item['action'] == f"{after['output_diagnostic']['summary']}{after['output_diagnostic']['next_action']}"
        assert restarted.status(number) == after
    else:
        assert '结果未保存' in after['execution']['error']
        assert after['output_diagnostic'] is None


@pytest.mark.parametrize('candidate,expected', [
    ('交付结论：已完成核对。', 'passed'),
    ('交付结论：仅供参考。', 'failed'),
    ('已完成核对。', 'failed'),
    ('交付结论：已完成。\n```\n仅供参考\n```', 'failed'),
])
def test_package_literal_checks_do_not_require_invented_layout(candidate, expected):
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [{'name': '指定措辞', 'condition': '保留交付结论且不写仅供参考', 'delivery': '正式稿',
        'text_checks': [{'mode': 'contains', 'text': '交付结论'}, {'mode': 'not_contains', 'text': '仅供参考'}]}]}
    payload = {'cases': [{'mapping': {'a': 'baseline', 'b': 'candidate'},
                         'artifacts': {'a': '旧稿仅供参考', 'b': candidate}}]}
    result = package_format_checks(payload, plan)
    assert result['status'] == expected
    assert result['scope'] == 'explicit_layout_and_text'
    assert result['cases'][0]['baseline']
    assert bool(result['cases'][0]['candidate']) == (expected == 'failed')
    assert package_format_checks({'cases': []}, plan)['status'] == 'not_checked'


@pytest.mark.parametrize('publication_ready', ['semantic'], indirect=True)
@pytest.mark.parametrize('blocker', [None, 'missing', 'wrong_name', 'plan', 'rules', 'candidate', 'quality'])
def test_semantic_publication_needs_matching_review_and_sample_quality(setup, publication_ready, blocker):
    library, _, _, original, _ = setup
    comparisons, number, evaluation, version = publication_ready
    with library.store.session() as db:
        row = db.execute('SELECT * FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
        review = json.loads(row['review'])
        if blocker in {'missing', 'wrong_name'}:
            if blocker == 'missing':
                review.pop('semantic_only_cases')
            else:
                review['semantic_only_cases'][0]['name'] = '别的要求'
            db.execute('UPDATE skill_package_candidate_reviews SET review=? WHERE candidate=?', (json.dumps(review), number))
        elif blocker in {'plan', 'rules', 'candidate'}:
            column = {'plan': 'plan_digest', 'rules': 'rules_digest', 'candidate': 'digest'}[blocker]
            db.execute(f'UPDATE skill_package_candidate_reviews SET {column}=? WHERE candidate=?', ('changed', number))
        elif blocker == 'quality':
            db.execute("UPDATE evaluations SET payload=json_set(payload,'$.cases[0].reviews.a.verdict','revise') WHERE id=?", (evaluation,))
    if blocker:
        with pytest.raises(StateConflict):
            comparisons.publish(number, evaluation, expected_policy_revision=1)
        assert library.bindings('项目甲')[0]['version'] == original['version']
    else:
        assessment = comparisons.assessments(number)[str(evaluation)]
        assert assessment['program_checks']['status'] == 'not_applicable'
        assert assessment['program_checks']['reason'] == 'independent_semantic_review'
        comparisons.publish(number, evaluation, expected_policy_revision=1)
        assert library.bindings('项目甲')[0]['version'] == version


def test_grouped_semantic_checks_need_every_original_assertion_reviewed():
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [
        {'name': name, 'condition': name, 'delivery': '正式稿', 'execution_group': '同一稿件'}
        for name in ['表达自然', '解释连贯']]}
    payload = {'cases': [{'mapping': {'a': 'candidate', 'b': 'baseline'}, 'artifacts': {'a': '新稿', 'b': '旧稿'}}]}
    reviews = [{'name': name, 'reason': '结合上下文独立审查'} for name in ['表达自然', '解释连贯']]
    assert package_format_checks(payload, plan, semantic_reviews=reviews[:1])['status'] == 'not_checked'
    assert package_format_checks(payload, plan, semantic_reviews=reviews)['status'] == 'not_applicable'


def test_semantic_exemption_does_not_skip_other_scenario_literal_checks():
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [
        {'name': '语气', 'condition': '表达自然', 'delivery': '草稿'},
        {'name': '指定措辞', 'condition': '不写仅供参考', 'delivery': '正式稿',
         'text_checks': [{'mode': 'not_contains', 'text': '仅供参考'}]}]}
    payload = {'cases': [{'name': name, 'mapping': {'a': 'candidate', 'b': 'baseline'},
                         'artifacts': {'a': text, 'b': '旧稿'}}
                        for name, text in [('草稿任务', '自然的表述'), ('正式任务', '仅供参考')]]}
    result = package_format_checks(payload, plan, bindings={'草稿任务': '语气', '正式任务': '指定措辞'},
                                   semantic_reviews=[{'name': '语气', 'reason': '需要语义审查'}])
    assert result['status'] == 'failed'
    assert result['scope'] == 'explicit_checks_with_semantic_exemptions'


@pytest.mark.parametrize('corrected', [True, False])
def test_fresh_review_missing_semantic_confirmation_retries_with_same_budget(setup, corrected):
    import asyncio
    from personal_ai.agents.experience import SkillReviewFormatError
    from personal_ai.application.package_revision_service import generate_package_candidate, review_package_candidate

    library, runtime, candidates, _, args = setup
    args['feedback'] = '让讲解语气自然。'
    case = args['validation_plan']['validation_cases'][0]
    case['condition'] = '讲解语气自然'
    case['sources'][0]['quote'] = args['feedback']
    number = candidates.prepare(runtime, **args)
    frozen_plan = candidates.baseline(number)['inputs']['validation_plan']
    prompts = []

    async def writer(prompt):
        return proposal('自然讲解源码。')

    async def reviewer(prompt):
        prompts.append(prompt)
        result = {'verdict': 'pass', 'findings': [], 'validation_cases': []}
        if corrected and len(prompts) == 2:
            result['semantic_only_cases'] = [{'name': '清晰导读', 'reason': '语气需结合全文判断，无固定布局或字句。'}]
        return json.dumps(result, ensure_ascii=False)

    asyncio.run(generate_package_candidate(candidates, number, runner=writer, model_id='writer',
                                          call_limit=3, authorize=lambda db: None))
    operation = review_package_candidate(candidates, number, runner=reviewer, model_id='reviewer',
                                        authorize=lambda db: None)
    if corrected:
        assert asyncio.run(operation)['verdict'] == 'pass'
    else:
        with pytest.raises(SkillReviewFormatError, match='缺少无机械断言要求的独立确认'):
            asyncio.run(operation)
    assert len(prompts) == 2
    assert 'format_error' in prompts[1] and '应返回 clarify' in prompts[1]
    assert library.store.automatic_usage()['used'] == 3
    assert candidates.baseline(number)['inputs']['validation_plan'] == frozen_plan
    with library.store.session() as db:
        saved = db.execute('SELECT review FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
    assert (saved is not None) == corrected


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('confirmed', [False, True])
@pytest.mark.parametrize('forbidden_text', [False, True])
def test_grouped_semantic_requirement_is_not_hidden_by_literal_check(bound, confirmed, forbidden_text):
    from personal_ai.application.package_evaluation import package_format_checks
    plan = {'validation_cases': [
        {'name': '语气', 'condition': '表达自然', 'delivery': '正式稿', 'execution_group': '同一稿件'},
        {'name': '禁用措辞', 'condition': '不写仅供参考', 'delivery': '正式稿', 'execution_group': '同一稿件',
         'text_checks': [{'mode': 'not_contains', 'text': '仅供参考'}]}]}
    payload = {'cases': [{'name': '原任务', 'mapping': {'a': 'candidate', 'b': 'baseline'},
                         'artifacts': {'a': '仅供参考' if forbidden_text else '修改后的说明', 'b': '原说明'}}]}
    result = package_format_checks(payload, plan, bindings={'原任务': '语气'} if bound else None,
                                   semantic_reviews=[{'name': '语气', 'reason': '语气需结合全文判断'}] if confirmed else [])
    assert result['status'] == ('not_checked' if not confirmed else 'failed' if forbidden_text else 'passed')
    if confirmed:
        assert result['scope'] == 'explicit_checks_with_semantic_exemptions'


@pytest.mark.parametrize('publication_ready', ['mixed'], indirect=True)
@pytest.mark.parametrize('missing', [False, True])
def test_grouped_publication_rechecks_each_original_semantic_requirement(setup, publication_ready, missing):
    library, _, _, original, _ = setup
    comparisons, number, evaluation, version = publication_ready
    if missing:
        with library.store.session() as db:
            db.execute("UPDATE skill_package_candidate_reviews SET review=json_remove(review,'$.semantic_only_cases') WHERE candidate=?", (number,))
    checks = comparisons.assessments(number)[str(evaluation)]['program_checks']
    if missing:
        assert checks['status'] == 'not_checked'
        with pytest.raises(StateConflict):
            comparisons.publish(number, evaluation, expected_policy_revision=1)
        assert library.bindings('项目甲')[0]['version'] == original['version']
    else:
        assert checks['status'] == 'passed'
        assert checks['scope'] == 'explicit_checks_with_semantic_exemptions'
        comparisons.publish(number, evaluation, expected_policy_revision=1)
        assert library.bindings('项目甲')[0]['version'] == version


@pytest.mark.parametrize('read_case', [
    'none', 'original', 'other_path', 'changed_text', 'tampered', 'missing_result', 'unbound_result',
])
def test_script_replay_options_use_frozen_database_evidence_after_source_deletion(setup, tmp_path, read_case):
    from personal_ai.artifacts.script_inputs import capture_script_inputs
    from personal_ai.artifacts.script_outputs import capture_script_outputs

    library, runtime, candidates, _, args = setup
    call, args, _ = _record_original_script_evidence(library, runtime, args)
    material = tmp_path / '原始输入.csv'
    material.write_bytes(b'original\r\n')
    raw, manifest, failure = capture_script_inputs([material])
    manifest = [item | {'mount_source': 'snapshot'} for item in manifest]
    workspace = tmp_path / 'script-workspace'
    workspace.mkdir()
    (workspace / 'seed.txt').write_text('原工作区')
    work_raw, work_manifest, work_failure = capture_script_outputs(workspace, include_directories=True)
    if read_case != 'none':
        from personal_ai.domain.calls import ToolCall

        session = runtime.latest_session(args['task_id'])['id']
        original_path = material if read_case != 'other_path' else tmp_path / '其他输入.csv'
        read = runtime.record_tool_call(args['task_id'], session,
            ToolCall('original-read', 'read', {'path': str(original_path)}), status='dispatched')
        summary = '读取时内容不同' if read_case == 'changed_text' else 'original\r\n'
        content = json.dumps({'status': 'ok', 'summary': summary})
        runtime.finish_tool_call(read, status='ok',
                                 content=None if read_case in {'missing_result', 'unbound_result'} else content)
        if read_case == 'unbound_result':
            from personal_ai.domain.session import Message
            runtime.append_message(session, Message('tool', content, 'read', 'original-read'))
        artifact = runtime.complete_reply(args['task_id'], session, '完成原任务', turn_detail={})
        args = args | {'artifact_id': artifact['id']}
    environment = {'digest': 'fixture', 'script_runtime': {'digest': 'frozen-runtime'}}
    with library.store.session() as db:
        db.execute('UPDATE runtime_script_environments SET environment=? WHERE tool_record_id=?',
                   (json.dumps(environment), call))
        db.execute('UPDATE runtime_script_workspaces SET content=?,manifest=?,sha256=?,failure=? WHERE tool_record_id=?',
                   (work_raw, json.dumps(work_manifest), sha256(work_raw).hexdigest(), work_failure, call))
        db.execute('INSERT INTO runtime_script_inputs VALUES (?,?,?,?,?)',
                   (call, json.dumps(manifest), raw, sha256(raw).hexdigest(), failure))
    number = candidates.prepare(runtime, **args)
    material.unlink()
    (workspace / 'seed.txt').write_text('当前已经变化')
    if read_case == 'tampered':
        with library.store.session() as db:
            db.execute("UPDATE runtime_messages SET content='{}' WHERE tool_call_id='original-read'")
    failures = {'other_path': '参数未匹配', 'changed_text': '与冻结全文不一致',
                'tampered': '冻结的原 read 记录已变化', 'missing_result': '缺少唯一、成功的返回结果',
                'unbound_result': '缺少唯一、成功的返回结果'}
    if read_case in failures:
        with pytest.raises(StateConflict, match=failures[read_case]):
            candidates.script_replay_options(number)
        return
    options = candidates.script_replay_options(number)
    assert options['script_environment'] == environment
    assert options['input_snapshot']['content'] == raw
    assert options['initial_workspace']['content'] == work_raw
    assert options['input_paths'] == {str(material): 'inputs/0001/原始输入.csv'}
    assert candidates.candidate_readiness(number)['reason'] == 'replay_script_environment_unavailable'


@pytest.mark.parametrize(('delivery', 'expected'), [
    ('valid', 'passed'), ('bad_layout', 'failed'), ('multiple', 'not_checked'),
    ('binary_markdown', 'not_checked'), ('missing', 'not_checked'),
    ('missing_both', 'not_checked'), ('corrupt', 'not_checked'), ('no_markdown', 'not_checked'),
])
def test_package_format_checks_use_frozen_script_markdown(tmp_path, delivery, expected):
    from base64 import b64encode

    from personal_ai.application.package_evaluation import package_format_checks
    from personal_ai.artifacts.script_outputs import capture_script_outputs

    valid = '## 技术栈\n- Python\n- TypeScript\n'
    invalid = '## 技术栈\n一段描述\n'

    def bundle(arm, files):
        folder = tmp_path / arm
        folder.mkdir()
        for name, data in files.items():
            (folder / name).write_bytes(data)
        raw, manifest, failure = capture_script_outputs(folder)
        assert failure is None
        return {'archive_base64': b64encode(raw).decode(), 'files': manifest, 'sha256': sha256(raw).hexdigest()}

    files = {'报告.MARKDOWN': (invalid if delivery == 'bad_layout' else valid).encode(), '图.bin': b'\0\xff'}
    if delivery == 'multiple':
        files['附件.md'] = valid.encode()
    if delivery == 'binary_markdown':
        files['报告.MARKDOWN'] = b'\0\xff'
    if delivery == 'no_markdown':
        del files['报告.MARKDOWN']
    new = bundle('new', files)
    if delivery == 'corrupt':
        new['sha256'] = 'wrong'
    old = bundle('old', {'旧稿.md': invalid.encode()})
    case = {'shell': True, 'mapping': {'b': 'baseline', 'a': 'candidate'},
            'artifacts': {'a': valid if delivery == 'bad_layout' else invalid, 'b': valid},
            'script_artifacts': {'b': [old], 'a': [old, new]}}
    if delivery == 'missing':
        del case['script_artifacts']['a']
    if delivery == 'missing_both':
        del case['script_artifacts']
    plan = {'validation_cases': [{'name': '结构', 'condition': '按主题列出条目', 'delivery': '正式稿',
                                  'sections': [{'heading': '技术栈', 'structure': '列表', 'columns': [],
                                                'allow_empty': False}]}]}
    result = package_format_checks({'cases': [case]}, plan)
    assert result['status'] == expected
    if expected == 'not_checked':
        reason = {'missing': 'script_delivery_missing', 'missing_both': 'script_delivery_missing',
                  'corrupt': 'script_delivery_invalid'}.get(delivery, 'script_delivery_markdown_unresolved')
        assert result['reason'] == reason
    if expected in {'passed', 'failed'}:
        assert result['cases'][0]['baseline']
        assert bool(result['cases'][0]['candidate']) is (expected == 'failed')


@pytest.mark.parametrize('scope', ['script', 'ungranted', 'extra_tool', 'environment_changed', 'history'])
def test_original_comparison_passes_frozen_script_options_to_evaluation(setup, comparison_ready, tmp_path, monkeypatch, scope):
    import asyncio
    from pathlib import Path
    from types import SimpleNamespace

    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.artifacts.script_environment import ScriptEnvironmentCache
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.runtime.context import ContextBudget

    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    conditions = candidates.replay_conditions(number)
    # 通用比较夹具保留历史。脚本样例只取系统消息和一次用户输入。
    conditions['context'] = [message for message in conditions['context'][:-1] if message['role'] == 'system'] + conditions['context'][-1:]
    conditions['tool_scope']['skill_scripts'] = scope != 'ungranted'
    conditions['tool_scope']['capabilities'] = ['document.read', 'shell.command']
    conditions['tool_scope']['read_roots'] = ['/original', str(tmp_path / 'skill-resources')]
    if scope == 'extra_tool':
        conditions['tool_scope']['capabilities'].append('document.write')
    manifest = {'fixture': '原脚本运行环境'}
    environment = {'manifest': manifest, 'digest': sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()}
    source = tmp_path / 'runtime-fixture'
    source.write_text('用于核对缓存身份的合成材料')
    cache = ScriptEnvironmentCache(Path(library.store.path).parent / 'script-environments')
    frozen = cache.capture({Path('/lib'): source, source: source})
    launcher = {'fixture': '隔离器身份'}
    monkeypatch.setattr('personal_ai.runtime.script_environment.script_launcher_identity', lambda: launcher)
    binding = {'digest': frozen.digest, 'launcher': launcher,
               'runtimes': [{'name': 'node', 'executable': str(source), 'libraries': []}]}
    options = {'script_environment': environment | {'script_runtime': binding},
               'initial_workspace': {'content': b'workspace'},
               'input_snapshot': {'content': b'frozen bytes', 'sha256': sha256(b'frozen bytes').hexdigest()},
               'input_paths': {'/original/report.csv': 'inputs/0001/report.csv'}}
    monkeypatch.setattr(candidates, 'replay_conditions', lambda _: conditions)
    monkeypatch.setattr(candidates, 'script_replay_options', lambda _: options)
    monkeypatch.setattr(candidates, 'replay_materials', lambda _: pytest.fail('脚本对照使用原调用快照'))
    current_environment = environment.copy()
    monkeypatch.setattr('personal_ai.evaluation.read_replay.replay_environment', lambda: current_environment)
    budget = ContextBudget(32000, 4096)
    if scope == 'history':
        conditions['context'].insert(-1, {'role': 'tool', 'content': '原分支生成的脚本结果'})
        monkeypatch.setattr(candidates, 'script_replay_options', lambda _: pytest.fail('历史对话不能使用单轮快照'))
        with pytest.raises(StateConflict, match='脚本对照需要独立单轮上下文'):
            comparisons.submit(number, tmp_path, 'fixture', budget, 4)
        assert comparisons.linked(number) == []
        return
    if scope == 'environment_changed':
        current_environment['digest'] = 'changed'
        monkeypatch.setattr(candidates, 'prepare_trial_version', lambda _: pytest.fail('环境变化不得准备试跑版本'))
        with pytest.raises(StateConflict, match='脚本回放执行环境与冻结条件不一致'):
            comparisons.submit(number, tmp_path, 'fixture', budget, 4)
        assert comparisons.linked(number) == []
        return
    if scope != 'script':
        with pytest.raises(StateConflict, match='工具范围'):
            comparisons.submit(number, tmp_path, 'fixture', budget, 4)
        assert comparisons.linked(number) == []
        return
    with pytest.raises(StateConflict, match='独立的脚本回放证据'):
        comparisons.submit(number, tmp_path, 'fixture', budget, 4, include_adjacent=True)
    evaluation = comparisons.submit(number, tmp_path, 'fixture', budget, 4)
    assert comparisons.submit(number, tmp_path, 'fixture', budget, 4) == evaluation
    with library.store.session() as db:
        row = db.execute('SELECT request FROM evaluations WHERE id=?', (evaluation,)).fetchone()
        assert '/original/report.csv' not in row['request']
        request = json.loads(row['request'])
        db.execute("UPDATE evaluations SET status='running' WHERE id=?", (evaluation,))

    seen = []

    async def compare(_evaluation, inputs, *_args, **kwargs):
        seen.append(kwargs['script_replays'])
        case, _ = inputs[0]
        assert case.shell and case.read_files == {}
        assert kwargs['manifest']['tools'][0]['case_tools'] == {'1': ['read', 'bash']}
        assert kwargs['replay_limits'] == {'tool_calls': 2, 'tool_proposals': 3, 'context_chars_limit': 24000}
        assert kwargs['allow_artifact_revision'] is False

    async def budget_for_runner():
        return budget

    monkeypatch.setattr(comparisons.evaluations, 'compare', compare)
    resolve_runner = lambda _: (SimpleNamespace(budget=budget_for_runner), 'fixture')
    asyncio.run(comparisons.execute(evaluation, request, resolve_runner=resolve_runner))
    assert seen == [[options]]
    options['input_paths']['/original/report.csv'] = 'changed/report.csv'
    with pytest.raises(StateConflict, match='已变化'):
        asyncio.run(comparisons.execute(evaluation, request, resolve_runner=resolve_runner))
    assert len(seen) == 1
    options['input_paths']['/original/report.csv'] = 'inputs/0001/report.csv'
    current_environment['digest'] = 'changed'
    with pytest.raises(StateConflict, match='脚本回放执行环境与冻结条件不一致'):
        asyncio.run(comparisons.execute(evaluation, request, resolve_runner=lambda _: pytest.fail('环境变化不得探测模型')))
    current_environment.update(environment)
    mount = cache.root / frozen.digest / 'mounts' / str(frozen.targets.index(str(source)))
    mount.write_text('冻结挂载内容被替换')
    with pytest.raises(StateConflict, match='无法复用原脚本运行环境'):
        asyncio.run(comparisons.execute(evaluation, request, resolve_runner=lambda _: pytest.fail('挂载变化不得探测模型')))
    assert len(seen) == 1


def test_experience_is_project_bound_and_uses_actual_version(setup,publication_ready):
    from personal_ai.rsi.experience import project_experience
    library, _, _, item, _ = setup
    comparisons, number, evaluation, version = publication_ready
    comparisons.publish(number, evaluation, expected_policy_revision=1)
    assert project_experience(library.store,'项目乙') == []
    record, = project_experience(library.store,'项目甲')
    assert record['revision']==number and record['evaluation']==evaluation
    assert record['version']['state']=='active'
    assert '项目使用的技能版本已变化' not in record['recheck']
    library.rollback_binding('项目甲',item['version'],expected_version=version)
    assert project_experience(library.store,'项目甲')[0]['version']['state']=='rolled_back'
    assert '项目使用的技能版本已变化' in project_experience(library.store,'项目甲')[0]['recheck']


@pytest.mark.parametrize('revoked',[True,False])
def test_focused_task_preempts_revision_after_save(setup,revoked):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library,runtime,candidates,_,args=setup
    number=candidates.prepare(runtime,**args)
    candidates.authorize_execution(number,None,4)
    steps=[]
    async def runner(prompt):
        if '独立的经验 Agent' in prompt:
            steps.append('candidate')
            return proposal()
        steps.append('review')
        return passing_review(prompt)
    resolver=lambda _: (runner,'fixture')
    asyncio.run(execute_package_revision(candidates,candidates.claim_execution(),resolve_runner=resolver,should_yield=lambda:bool(steps)))
    status=candidates.status(number)
    assert status['execution']['state']=='queued' and status['candidate_digest']
    assert status['execution']['error']=='foreground_pending' and steps==['candidate']
    resumed=PackageCandidates(SkillLibrary(Store(library.store.path)))
    if revoked:
        resumed.revoke_execution(number)
        assert resumed.claim_execution() is None
    else:
        asyncio.run(execute_package_revision(resumed,resumed.claim_execution(),resolve_runner=resolver))
        assert steps==['candidate','review'] and resumed.status(number)['review']['verdict']=='pass'


def test_pause_after_new_authorization_is_rejected(setup):
    from personal_ai.rsi.experience import revision_targets
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 3)
    epoch = candidates.status(number)['execution']['epoch']
    assert revision_targets(library.store,'项目乙','stop') == []
    assert revision_targets(library.store,'项目甲','stop')[0]['id'] == number
    candidates.revoke_execution(number, expected_epoch=epoch)
    assert revision_targets(library.store,'项目甲','stop') == []
    candidates.authorize_execution(number, None, 3)
    with pytest.raises(StateConflict):
        candidates.revoke_execution(number, expected_epoch=epoch)
    assert candidates.status(number)['execution']['authorized']


def test_restore_project_revision_from_natural_language(setup,publication_ready):
    from personal_ai.rsi.experience import revision_targets
    from personal_ai.interfaces.cli.rsi import manage_revision
    from personal_ai.rsi.queries import change_request
    library, _, candidates, item, _ = setup
    comparisons, number, evaluation, version = publication_ready
    comparisons.publish(number, evaluation, expected_policy_revision=1)
    def api(path, **kwargs):
        if path.startswith('/rsi/targets?'):
            return revision_targets(library.store,'项目甲','rollback')
        if path.startswith('/skill-library/revisions/'):
            return candidates.status(number)
        assert path=='/installed-skill-bindings/rollback' and kwargs['method']=='POST'
        return library.rollback_binding(**kwargs['body'])
    request=change_request('撤销上次优化。')
    assert '没有更改' in manage_revision(request,'项目甲',[],api,lambda *a,**kw:0)
    assert '已恢复' in manage_revision(request,'项目甲',[],api,lambda *a,**kw:1)
    assert not revision_targets(library.store,'项目甲','rollback')
    assert candidates.status(number)['version_state']['state']=='rolled_back'


@pytest.mark.parametrize('comparison_ready', [
    {'inline':'整理成一句话','internal_only':True,'no_snapshot':True},
    {'inline':'整理成一句话','internal_only':False,'no_snapshot':True}], indirect=True)
def test_plain_text_comparison_needs_no_external_files(setup, comparison_ready):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons=PackageComparisons(candidates, Evaluations(library.store))
    if candidates.replay_conditions(number)['tool_scope']['read_roots']:
        with pytest.raises(StateConflict):
            comparisons.snapshot(number)
    else:
        snapshot=comparisons.snapshot(number)
        assert snapshot['case'].read_files=={}
        assert not snapshot['invocation_files']


@pytest.mark.parametrize('comparison_ready', [
    {'inline':'整理成一句话','internal_only':True,
     'bindings':{'原任务对照':'清晰导读','相近任务':'边界说明'},
     'adjacent':[{'name':'相近任务','packet':'说明限制。','skill_arguments':'说明限制。'}]}], indirect=True)
def test_plain_text_comparison_with_frozen_adjacent_case(setup, comparison_ready):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    comparisons=PackageComparisons(candidates, Evaluations(library.store))
    snapshot=comparisons.snapshot(number,include_adjacent=True)
    assert len(snapshot['cases'])==2 and all(not c.read_files for c in snapshot['cases'])
    assert snapshot['scenario_bindings']['相近任务']=='边界说明'
    with pytest.raises(StateConflict):
        comparisons.snapshot(number)


def test_saved_feedback_visible_before_dispatch(setup):
    from personal_ai.rsi.engine import task_progress_text
    from personal_ai.interfaces.cli.rsi import explanation_text
    library, runtime, candidates, _, args=setup
    number=candidates.prepare(runtime,**(args|{'validation_plan':None}))
    with library.store.session() as db:
        message=task_progress_text(db,args['task_id'],'all')
        assert '已记录改进建议' in message and args['feedback'] not in message
        assert '没有等你确认' in task_progress_text(db,args['task_id'],'pending')
    assert args['feedback'] in explanation_text(candidates.status(number))


def test_first_run_cannot_restart_a_revoked_revision(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6, first_run_only=True)
    candidates.revoke_execution(number)
    with pytest.raises(StateConflict,match='没有重新启动'):
        candidates.authorize_execution(number, None, 6, first_run_only=True)
    assert candidates.claim_execution() is None
    assert candidates.status(number)['execution']['state']=='revoked'


def test_rsi_sample_excludes_unlinked_or_unreviewed_version(publication_ready):
    comparisons, number, evaluation, _ = publication_ready
    with comparisons.store.session() as db:
        data=json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?',(evaluation,)).fetchone()[0])
        data['manifest']={'real_holdouts':False}
        data['cases'][0].update(split='regression',name='原任务对照')
        db.execute('UPDATE evaluations SET payload=? WHERE id=?',(json.dumps(data),evaluation))
        db.execute("UPDATE skill_package_candidate_reviews SET rules_digest='wrong' WHERE candidate=?",(number,))
    result=comparisons.assessments(number,include_metrics=True)[str(evaluation)]
    assert result['sample_choice']=='unverified_review'
    with comparisons.store.session() as db:
        db.execute("UPDATE skill_package_comparisons SET digest='wrong' WHERE candidate=?",(number,))
    result=comparisons.assessments(number,include_metrics=True)[str(evaluation)]
    assert result['status']=='evidence_mismatch' and 'sample_choice' not in result

@pytest.mark.parametrize('publication_ready, comparison_ready', [
    ('explicit', {'deferred': '原案入口', 'internal_only': True,
                  'adjacent': [{'name': '关联案', 'packet': '核对边界。', 'skill_arguments': '关联入口'}]}),
], indirect=True)
def test_alternative_confirmation_is_atomic(publication_ready, comparison_ready, monkeypatch):
    comparisons, number, evaluation, _ = publication_ready
    store = comparisons.store
    store.set_automatic_daily_limit(100)
    with store.session() as db:
        request = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?',(evaluation,)).fetchone()[0])['package_comparison_request']
    result = {'current_candidate':True, 'sample_choice':'improved', 'case_count':2, 'metrics':{'candidate':{'tokens':100}}}
    monkeypatch.setattr(comparisons,'assessments',lambda *a, **kw: {str(evaluation):result})
    def attempt(stamp=None):
        return comparisons.alternative(number,evaluation,request['scope'],request['model'],objective='tokens',confirmation=stamp)
    before = comparisons.candidates.candidate(number).digest
    stamp = attempt()['confirmation']
    store.set_automatic_daily_limit(1)
    with pytest.raises(StateConflict,match='额度不足'):
        attempt(stamp)
    store.set_automatic_daily_limit(100)
    with store.session() as db:
        db.execute('UPDATE skill_package_revision_controls SET epoch=epoch+1 WHERE candidate=?',(number,))
    with pytest.raises(StateConflict,match='已变化'):
        attempt(stamp)
    assert comparisons.candidates.candidate(number).digest == before
    stamp = attempt()['confirmation']
    assert attempt(stamp)['state']=='queued'
    with pytest.raises(StateConflict,match='授权'):
        attempt(stamp)
    assert comparisons.candidates.repair_history(number)[0]['alternative']['objective']=='tokens'
    with store.session() as db:
        assert db.execute('SELECT digest FROM skill_package_candidate_history WHERE candidate=?',(number,)).fetchone()[0]==before
        assert db.execute('SELECT count(*) FROM skill_package_alternatives').fetchone()[0]==1


def test_holdout_preview_consistency(setup):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, PackageReplayCase
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    cases = [PackageReplayCase(name='独立甲', packet='全新核验甲'), PackageReplayCase(name='独立乙', packet='全新核验乙')]
    for change in ({'name':'独立甲'}, {'packet':'全新核验甲'}, {'packet':'　全新核验甲。  '}, {'skill_arguments':'不匹配的调用'}):
        bad = [cases[0], cases[1].model_copy(update=change)]
        result = comparisons.check_holdouts(number, bad)
        assert not result['ready'] and [r['index'] for r in result['issues']] == [2]
        assert '全新核验' not in str(result)
        with pytest.raises(StateConflict, match='第 2 份材料'):
            comparisons.freeze_holdouts(number, bad)
    assert comparisons.check_holdouts(number, cases)['ready']
    with library.store.session() as db:
        assert candidates.frozen_holdouts(db, number) is None
    receipt = comparisons.freeze_holdouts(number, cases)
    assert not comparisons.check_holdouts(number, cases)['ready']
    assert comparisons.freeze_holdouts(number, cases) == receipt


@pytest.mark.parametrize('invalid,reason', [({'shell':True},'命令'), ({'mcp_tools':['mcp:a:b']},'外部工具'),
    ({'output_files':['new.md']},'写入文件'), ({'followups':['再确认']},'单轮'),
    ({'read_files':{'../bad.md':'私有数据'}},'读取')])
def test_holdout_unsupported_before_lock(setup, invalid, reason):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, PackageReplayCase
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    cases = [PackageReplayCase(name='独立任务甲', packet='任务甲的新要求'),
             PackageReplayCase(name='独立任务乙', packet='任务乙的新要求', **invalid)]
    result = comparisons.check_holdouts(number, cases)
    assert not result['ready'] and [r['index'] for r in result['issues']] == [2]
    assert reason in result['issues'][0]['reason'] and '私有数据' not in str(result)
    with pytest.raises(StateConflict, match=reason):
        comparisons.freeze_holdouts(number, cases)
    with library.store.session() as db:
        assert candidates.frozen_holdouts(db, number) is None


@pytest.mark.parametrize('comparison_ready', [{'prepare_only': True}], indirect=True)
def test_holdout_excludes_earlier_revision_regression_and_output(setup, comparison_ready, replay_sources):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, PackageReplayCase
    library, runtime, candidates, _, args = setup
    old, _ = comparison_ready
    source, sources = replay_sources
    candidates.freeze_replay_materials(old, sources, adjacent_cases=[{'name':'原回归','packet':'先前用于测试的任务'}])
    detail = candidates.status(old)
    new = candidates.prepare(runtime, **(args | dict(task_id=detail['task_id'],artifact_id=detail['artifact_id'],
                              feedback='同时概述限制',validation_plan=None)))
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    cases = [PackageReplayCase(name='甲',packet='全新的独立材料'), PackageReplayCase(name='乙',packet='另一份独立材料')]
    assert comparisons.check_holdouts(new, cases)['ready']
    for text in ['先前用于测试的任务', source.read_text(), '入口说明。']:
        pair = [cases[0], cases[1].model_copy(update={'packet':text})]
        checked = comparisons.check_holdouts(new, pair)
        assert not checked['ready'] and [i['index'] for i in checked['issues']] == [2]
        with pytest.raises(StateConflict, match='重复'):
            comparisons.freeze_holdouts(new, pair)


def test_project_experience_keeps_older_active_version(setup, publication_ready):
    from personal_ai.rsi.experience import project_experience
    library, _, _, item, _ = setup
    comparisons, number, evaluation, version = publication_ready
    comparisons.publish(number, evaluation, expected_policy_revision=1)
    with library.store.session() as db:
        for index in range(10):
            newer = db.execute('''INSERT INTO skill_package_candidates(request_digest,parent,inputs,candidate_digest)
                SELECT ?,parent,inputs,? FROM skill_package_candidates WHERE id=?''',
                (f'newer-{index}', f'proposal-{index}', number)).lastrowid
            db.execute('INSERT INTO skill_package_revision_lineage(candidate,root) VALUES (?,?)',(newer,newer))
    entries = project_experience(library.store,'项目甲')
    assert [entry['revision'] for entry in entries if entry['version']['state']=='active'] == [number]
    assert len(entries) == 11
    assert not project_experience(library.store,'项目乙')
    library.rollback_binding('项目甲',item['version'],expected_version=version)
    assert len(project_experience(library.store,'项目甲')) == 10


@pytest.mark.parametrize('before_first', [True, False])
def test_preempt_planning_before_dispatch_and_resume(setup, before_first):
    import asyncio
    from personal_ai.application.package_revision_service import execute_package_revision
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **(args | {'validation_plan': None}))
    candidates.authorize_execution(number, None, 2, plan_only=True)
    seen = []
    async def planner(prompt):
        seen.append(prompt)
        if len(seen) == 1:
            return '{}'
        assert '上一轮计划响应无效' in prompt
        return json.dumps({'verdict': 'pass', 'findings': [], 'validation_cases': [
            {'name': '清晰导读', 'condition': '分点讲解', 'delivery': '正式稿', 'sources': ['R1']}]})
    def execute(service, busy=None):
        return asyncio.run(execute_package_revision(service, service.claim_execution(),
            resolve_runner=lambda _: (planner, 'fixture'), should_yield=busy))

    assert execute(candidates, lambda: before_first or bool(seen)) == 'yielded'
    assert candidates.status(number)['execution']['error'] == 'foreground_pending'
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == len(seen) == int(not before_first)
    resumed = PackageCandidates(SkillLibrary(Store(library.store.path)))
    execute(resumed)
    assert len(seen) == 2 and resumed.status(number)['execution']['state'] == 'planned'



def test_interrupted_resume_checks_epoch_budget_and_mode(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6, plan_only=True)
    candidates.claim_execution()
    candidates.recover_executions()
    digest = candidates.status(number)['execution']['resume_digest']
    with pytest.raises(StateConflict):
        candidates.authorize_execution(number, None, 6, resume_digest=digest)
    with pytest.raises(StateConflict, match='尚未用完'):
        candidates.extend_budget(number, expected_total=6, total_limit=7)
    with library.store.session() as db:
        library.store.add_dispatch_budget(db, 'skill_package_revision', number, 1)
    with pytest.raises(StateConflict):
        candidates.authorize_execution(number, None, 6, resume_digest=digest, plan_only=True)
    fresh = candidates.status(number)['execution']['resume_digest']
    candidates.authorize_execution(number, None, 6, resume_digest=fresh, plan_only=True)
    with pytest.raises(StateConflict):
        candidates.authorize_execution(number, None, 6, resume_digest=fresh, plan_only=True)
    assert candidates.claim_execution()['plan_only']
    candidates.recover_executions()
    with library.store.session() as db:
        db.execute("INSERT INTO skill_package_candidate_calls VALUES (?, 'plan', 1, 'digest', NULL)", (number,))
    assert 'resume_digest' not in candidates.status(number)['execution']


def test_cancelled_execution_drops_authorization_and_rejects_late_results(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6, plan_only=True)
    job = candidates.claim_execution()
    candidates.finish_execution(job, 'waiting', 'service_interrupted')
    state = candidates.status(number)['execution']
    assert not state['authorized'] and state['epoch'] > job['epoch']
    candidates.authorize_execution(number, None, 6, plan_only=True, resume_digest=state['resume_digest'])
    next_job = candidates.claim_execution()
    candidates.finish_execution(job, 'waiting', 'service_interrupted')
    assert candidates.status(number)['execution']['state'] == 'running'
    candidates.revoke_execution(number)
    candidates.finish_execution(next_job, 'waiting', 'service_interrupted')
    candidates.recover_executions()
    stopped = candidates.status(number)['execution']
    assert stopped['state'] == 'revoked' and 'resume_digest' not in stopped


def test_legacy_interrupted_execution_is_recovered_once(setup):
    library, runtime, candidates, _, args = setup
    number = candidates.prepare(runtime, **args)
    candidates.authorize_execution(number, None, 6, plan_only=True)
    job = candidates.claim_execution()
    candidates.finish_execution(job, 'waiting', 'dispatch_budget_exhausted')
    candidates.recover_executions()
    assert candidates.status(number)['execution']['authorized']
    with library.store.session() as db:
        db.execute("UPDATE skill_package_revision_controls SET error='service_interrupted' WHERE candidate=?", (number,))
    candidates.recover_executions()
    control = candidates.status(number)['execution']
    assert not control['authorized'] and control['epoch'] == job['epoch'] + 1
    assert control['resume_digest']
    candidates.recover_executions()
    assert candidates.status(number)['execution'] == control


@pytest.mark.parametrize('comparison_ready', [{'prepare_only': True, 'inline': '原案入口'}], indirect=True)
@pytest.mark.parametrize('independent_first', [False, True])
def test_formal_holdouts_require_adjacent_before_irreversible_freeze(setup, comparison_ready, replay_sources, independent_first):
    from personal_ai.application.package_evaluation import PackageComparisons
    from personal_ai.evaluation.runner import Evaluations, PackageReplayCase
    library, _, candidates, _, _ = setup
    number, _ = comparison_ready
    _, sources = replay_sources
    comparisons = PackageComparisons(candidates, Evaluations(library.store))
    cases = [PackageReplayCase(name=name, packet=name+'的新任务', skill_arguments=name+'的要求') for name in ('甲', '乙')]
    if independent_first:
        comparisons.freeze_holdouts(number, cases)
        with pytest.raises(StateConflict, match='相近任务'):
            candidates.freeze_replay_materials(number, sources)
        assert candidates.status(number)['replay_materials_digest'] is None
        candidates.freeze_replay_materials(number, sources, adjacent_cases=[
            {'name':'回归题', 'packet':'一份相近的任务', 'skill_arguments':'按要求核对'}])
        assert candidates.candidate_readiness(number)['state'] == 'ready'
    else:
        candidates.freeze_replay_materials(number, sources)
        preview = comparisons.check_holdouts(number, cases)
        assert not preview['ready'] and '相近任务' in preview['notice']
        with pytest.raises(StateConflict, match='相近任务'):
            comparisons.freeze_holdouts(number, cases)
        with library.store.session() as db:
            assert candidates.frozen_holdouts(db, number) is None


@pytest.mark.parametrize('comparison_ready', [{'prepare_only': True, 'inline': '原案入口'}], indirect=True)
@pytest.mark.parametrize('change', ['revoke', 'budget', 'reuse', 'material'])
def test_planned_generation_confirmation_is_current(setup, comparison_ready, replay_sources, change):
    library, _, candidates, _, _ = setup
    number, selection = comparison_ready
    _, sources = replay_sources
    candidates.authorize_execution(number, selection, 6, plan_only=True)
    job = candidates.claim_execution()
    candidates.finish_execution(job, 'planned')
    if change != 'material':
        candidates.freeze_replay_materials(number, sources)
    control = candidates.status(number)['execution']
    if change == 'material':
        assert 'generation_digest' not in control
        return
    digest = control['generation_digest']
    if change == 'revoke':
        candidates.revoke_execution(number)
    elif change == 'budget':
        with library.store.session() as db:
            library.store.add_dispatch_budget(db,'skill_package_revision',number,1)
    else:
        candidates.authorize_execution(number, selection, 6, resume_digest=digest)
    with pytest.raises(StateConflict):
        candidates.authorize_execution(number, selection, 6, resume_digest=digest)


@pytest.mark.parametrize('comparison_ready', [{
    'adjacent': [{'name':'关联问题','packet':'核对读取边界。'}],
    'holdouts': [{'name':'留出一','packet':'检查另一项目交付条件。'},
                 {'name':'留出二','packet':'解释另一项目发布条件。'}],
}], indirect=True)
def test_chat_blind_queue_preview_and_confirmation(setup, comparison_ready, tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.interfaces.cli.rsi import manage_revision
    from personal_ai.rsi.queries import change_request
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget
    library,runtime,candidates,_,_=setup
    number,_=comparison_ready
    library.store.set_automatic_daily_limit(40)
    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000,4096)
    inbox=tmp_path/'inbox';inbox.mkdir(exist_ok=True)
    app=create_app(tmp_path,inbox,'test-token',Runner(tmp_path,'fixture','fixture',None),
        model_id='fixture',runtime_service=RuntimeService(runtime,lambda:None))
    with TestClient(app,headers={'Authorization':'Bearer test-token'}) as client:
        base=f'/skill-library/revisions/{number}'
        path=base+'/blind-comparison'
        assert client.get(path,params={'project_key':'项目乙'}).status_code==409
        def api(route,method='GET',body=None):
            response=client.request(method,route,json=body)
            assert response.is_success,response.text
            return response.json()
        def run(yes):
            def choose(title,choices,details):
                assert '暂不' in choices[0] and '16 次' in str(details) and '不会自动发布' in str(details)
                return yes
            return manage_revision(change_request('开始正式盲评'),'项目甲',[str(number)],api,choose)
        preview=api(path+'?project_key=项目甲')
        assert preview['call_limit']==16 and '另一项目' not in str(preview)
        assert '没有启动' in run(0) and '没有启动' in run(None)
        payload=dict(project_key='项目甲',confirmation=preview['confirmation'],allow_model_evaluation=True)
        library.store.set_automatic_daily_limit(42)
        assert client.post(path,json=payload).status_code==409
        with library.store.session() as db:
            assert not db.execute('SELECT 1 FROM evaluations').fetchone()
            assert not db.execute('SELECT 1 FROM skill_package_trial_versions').fetchone()
        saved=api(path+'?project_key=项目甲')
        payload['confirmation']=saved['confirmation']
        with library.store.session() as db:
            db.execute('update skill_package_revision_controls set authorized=0,epoch=epoch+1 where candidate=?',(number,))
        assert client.post(path,json=payload).status_code==409
        with library.store.session() as db:
            db.execute('update skill_package_revision_controls set authorized=1,epoch=epoch+1 where candidate=?',(number,))
        assert client.post(path,json=payload).status_code==409
        assert '已提交盲评' in run(1)
        assert '重复提交' in run(1)
        with library.store.session() as db:
            row,=db.execute('select request from evaluations').fetchall()
            request=json.loads(row[0])
            assert request['call_limit']==16 and request['include_holdouts'] and request['include_adjacent']
            assert request['stop_on_review_failure'] and not db.execute('select 1 from skill_package_releases').fetchone()


def test_package_preference_rechecked_before_save_and_after_restart(setup):
    import asyncio
    from personal_ai.application.package_revision_service import generate_package_candidate
    library, runtime, candidates, _, args = setup
    with library.store.session() as db:
        db.execute("UPDATE runtime_tasks SET preference_ids='[1]',memory_chars_used=10 WHERE id=?", (args['task_id'],))
    with pytest.raises(StateConflict, match='项目偏好'):
        candidates.prepare(runtime, **args)
    permitted = True
    def verify(task, selection, *, replay_context):
        assert task['preference_ids']=='[1]' and replay_context
        return permitted
    candidates = PackageCandidates(library, preferences_authorized=verify)
    number = candidates.prepare(runtime, **args)
    async def runner(prompt):
        nonlocal permitted
        permitted = False
        return proposal()
    with pytest.raises(StateConflict, match='项目偏好'):
        asyncio.run(generate_package_candidate(candidates, number, runner=runner, model_id='fixture',
                                              call_limit=3, authorize=lambda db: None))
    reopened = PackageCandidates(library, preferences_authorized=verify)
    assert reopened.status(number)['status']=='planned'
    with pytest.raises(StateConflict, match='项目偏好'):
        reopened.baseline(number)
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_candidate_files').fetchone()[0]==0
    permitted = True
    assert reopened.baseline(number)['id']==number


def test_one_off_revision_rejected_before_creating_request(setup):
    library, runtime, candidates, _, args = setup
    with pytest.raises(StateConflict, match='临时限制'):
        candidates.prepare(runtime, **(args | dict(feedback='先列清单。只限这次，不要记住。')))
    with library.store.session() as db:
        assert not db.execute('SELECT * FROM skill_package_candidates').fetchall()


def test_updated_rules_pause_stale_publication(setup,publication_ready,tmp_path):
    lib,runtime,candidates,item,args=setup
    comparisons,number,evaluation,version=publication_ready
    (tmp_path/'rules.md').write_text('新标准')
    assert '验收规则已更新' in candidates.status(number)['rules_notice']
    with pytest.raises(StateConflict,match='验收规则已更新'):comparisons.publish(number,evaluation,expected_policy_revision=1)
    assert not lib.detail(version)['publication']
    with pytest.raises(StateConflict,match='验收规则已更新'):candidates.prepare(runtime,**args)


def test_rule_version_restart_keeps_budget(setup,tmp_path):
    lib,runtime,candidates,item,args=setup
    n=candidates.prepare(runtime,**args)
    (tmp_path/'rules.md').write_text('新标准')
    new=lib.install_local(tmp_path/'skill',personal=True)
    task,session=runtime.create_submission('再试','再试',system_messages=lambda _: (),mode='interactive',skill_scope='installed',skill_version=new['version'],project_key='项目甲',skill_trial={'version':new['version'],'digest':new['digest'],'rules_digest':new['acceptance_rules']['digest'],'criteria':'核对'})
    call=runtime.start_model_call(task,session,1)
    artifact=runtime.finish_model_call(call,status='completed',final_text='新说明')
    current=candidates.prepare(runtime,**(args|dict(task_id=task,artifact_id=artifact['id'],feedback='添加小标题',validation_plan=None)))
    assert candidates.revision_cycle(current)['root']==n
    assert candidates.baseline(current)['inputs']['feedback_history']==['添加小标题']
    assert candidates.baseline(current)['inputs']['rules']=='新标准'


def test_confirm_checks_follow_next_revision(setup,publication_ready):
    lib,runtime,candidates,item,args=setup
    comparisons,n,evaluation,version=publication_ready
    before=candidates.baseline(n)['inputs']; stamp=candidates.status(n)['checks_confirmation']
    with pytest.raises(StateConflict):candidates.confirm_checks(n,'项目乙',stamp)
    with pytest.raises(StateConflict):candidates.confirm_checks(n,'项目甲','0'*64)
    assert candidates.confirm_checks(n,'项目甲',stamp)['saved']
    with pytest.raises(StateConflict):candidates.confirm_checks(n,'项目甲',stamp)
    assert candidates.baseline(n)['inputs']==before
    comparisons.publish(n,evaluation,expected_policy_revision=1)
    new=lib.detail(version)
    task,session=runtime.create_submission('再试','再试',system_messages=lambda _: (),mode='interactive',skill_scope='installed',skill_version=version,project_key='项目甲',skill_trial={'version':version,'digest':new['digest'],'rules_digest':new['acceptance_rules']['digest'],'criteria':'核对'})
    call=runtime.start_model_call(task,session,1)
    artifact=runtime.finish_model_call(call,status='completed',final_text='新说明')
    current=candidates.prepare(runtime,**(args|dict(task_id=task,artifact_id=artifact['id'],feedback='添加小标题',validation_plan=None)))
    after=candidates.baseline(current)['inputs']
    assert '用户确认的本项目补充验收要求' in after['rules']
    assert after['replay_conditions']['project_checks']
    with lib.store.session() as db:assert not candidates._project_checks(db,sha256('项目乙'.encode()).hexdigest(),item['skill_id'],after['rules_digest'])


def test_save_project_checks_after_release(setup,publication_ready):
    lib,runtime,candidates,item,args=setup
    comparisons,n,evaluation,version=publication_ready
    comparisons.publish(n,evaluation,expected_policy_revision=1)
    stamp=candidates.status(n)['checks_confirmation']
    assert candidates.confirm_checks(n,'项目甲',stamp)['saved']
    assert lib.bindings('项目甲')[0]['version']==version
