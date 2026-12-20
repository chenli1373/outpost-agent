"""个人包候选的计量生成与已完成回包恢复；不执行发布。"""
from .agent_execution import execute_agent


import asyncio
from hashlib import sha256
import json

from ..adapters.pi.runner import WorkerError
from ..agents.experience import SkillPatchError, SkillEvidenceInsufficient
from ..agents.reviewer import fenced_json
from ..agents.skill_package import draft_package
from ..rsi.diagnosis import RevisionLoop
from ..rsi.reflection import patch_body
from ..domain.skill_repair import SKILL_REPAIR_MAX_ROUNDS
from ..persistence.database import DispatchBudgetReached, StateConflict


async def generate_package_candidate(candidates, number, *, runner, model_id, call_limit,
                                     authorize, budget=None, before_dispatch=None):
    """authorize(db) 由正式服务提供，不能用准备候选时的旧授权代替。"""
    inputs, package, saved = _start_package_run(candidates, number, model_id, call_limit, authorize)
    if inputs['validation_plan'] is None:
        raise StateConflict('必须先冻结验收计划，再生成候选')
    if saved:
        return candidates.candidate(number)

    readiness = candidates.candidate_readiness(number)
    if readiness['reason']:
        raise StateConflict(readiness['reason'])
    if readiness.get('script_replay'):
        await asyncio.to_thread(candidates.verified_script_replay_options, number)

    evidence = {'explicit_user_change': inputs['feedback'], 'approved_workflow_requirements': inputs['rules'],
                'validation_plan': inputs['validation_plan'], 'runtime_diagnostic': inputs['origin']}
    if len(inputs.get('feedback_history', [])) > 1:
        evidence['feedback_history'] = inputs['feedback_history']
        del evidence['explicit_user_change']
    if inputs.get('presentation_only', False):
        evidence['revision_scope'] = '仅调整标题、列表、表格、措辞和布局；不改变专业判断、事实取舍或关键交付步骤。'
    history = candidates.repair_history(number)
    first_attempt = history[-1]['attempt'] + 1 if history else 1
    if first_attempt > SKILL_REPAIR_MAX_ROUNDS:
        raise SkillPatchError('同一修订已用完三轮候选提议，保留原 Skill 和全部审查记录。')
    cycle = RevisionLoop(f'package:{number}', 'candidate_failure')
    for attempt in range(first_attempt, SKILL_REPAIR_MAX_ROUNDS + 1):
        response = None

        async def call(prompt):
            nonlocal response
            response = await _package_call(candidates, number, prompt, stage='candidate', attempt=attempt,
                runner=runner, model_id=model_id, call_limit=call_limit, authorize=authorize, before_dispatch=before_dispatch)
            return response

        try:
            await draft_package(call, package, evidence, editable_paths=inputs['editable_paths'],
                                budget=budget, repair_history=history, report_no_change=inputs.get('coverage_review_enabled', False),
                                guidance_version=inputs.get('revision_guidance_version', 0))
            raw = fenced_json(response)
            patch = patch_body(raw[1] if raw else response, inputs.get('revision_guidance_version', 0))
            candidates.save(number, patch, authorize=authorize, attempt=attempt)
        except SkillPatchError as error:
            history.append({'attempt': attempt, 'error': str(error)})
            outcome = cycle.after_failure(response or '', str(error), exhausted=attempt == SKILL_REPAIR_MAX_ROUNDS)
            if outcome['route'] == 'keep_original':
                raise
            continue
        return candidates.candidate(number)


async def _package_call(candidates, number, prompt, *, stage, attempt, runner, model_id,
                        call_limit, authorize, candidate_digest=None, before_dispatch=None):
    store = candidates.store
    request_digest = sha256((model_id + '\n' + prompt).encode()).hexdigest()

    def check(db):
        authorize(db)
        row, _, _ = candidates._baseline(db, number)
        if candidate_digest is not None and row['candidate_digest'] != candidate_digest:
            raise StateConflict('待审候选摘要已变化')

    with store.session() as db:
        db.execute('BEGIN')
        check(db)
        previous = db.execute('''SELECT request_digest,response FROM skill_package_candidate_calls
            WHERE candidate=? AND stage=? AND attempt=?''', (number, stage, attempt)).fetchone()
        stopped = None
        if previous is not None and previous['response'] is None:
            stopped = db.execute('''SELECT stop_reason FROM model_calls WHERE kind='skill_package_revision'
                AND owner=? AND stage=? AND attempt=? AND model=? ORDER BY id DESC LIMIT 1''',
                (number, 'Skill package ' + stage, attempt, model_id)).fetchone()
    if previous is not None:
        if previous['request_digest'] != request_digest:
            raise StateConflict('候选提示词或模型已变化，不能复用或重放原派发')
        if previous['response'] is None:
            if stopped is not None and stopped['stop_reason'] == 'output_limit':
                raise WorkerError('该次派发已达到输出上限，不能重放；请查看原调用用量与输出诊断', reason='output_limit')
            raise StateConflict('候选派发已有记录但结果未保存，请先核对原调用；不能自动重放')
        return previous['response']

    def dispatch(db):
        check(db)
        candidates.require_cycle_budget(db, number, call_limit, candidate_proposal=stage == 'candidate')
        if db.execute('''SELECT 1 FROM skill_package_candidate_calls
            WHERE candidate=? AND stage=? AND attempt=?''', (number, stage, attempt)).fetchone():
            raise StateConflict('同轮候选已被其他执行器派发，请查询原结果')
        db.execute('''INSERT INTO skill_package_candidate_calls(candidate,stage,attempt,request_digest)
            VALUES (?,?,?,?)''', (number, stage, attempt, request_digest))

    def save_response(db, text):
        db.execute('''UPDATE skill_package_candidate_calls SET response=?
            WHERE candidate=? AND stage=? AND attempt=?''', (text, number, stage, attempt))

    return await execute_agent(store, runner, prompt, kind='skill_package_revision', owner=number,
        attempt=attempt, model=model_id, stage='Skill package ' + stage,
        authorize=before_dispatch or (lambda: None),
        authorize_in_transaction=dispatch, automatic=True,
        dispatch_budget=(candidates.revision_cycle(number)['root'], 'validation', call_limit), save_result=save_response)


async def review_package_coverage(candidates, number, *, runner, model_id, call_limit, authorize, budget=None, before_dispatch=None):
    from ..agents.experience import review_skill_coverage, SkillReviewFormatError

    with candidates.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        authorize(db)
        _, inputs, package = candidates._baseline(db, number)
        attempt = db.execute("SELECT max(attempt) FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate'", (number,)).fetchone()[0]
        run = db.execute('SELECT review_model FROM skill_package_candidate_runs WHERE candidate=?', (number,)).fetchone()
        if run['review_model'] is not None and run['review_model'] != model_id:
            raise StateConflict('独立审查模型已冻结，不能中途更换')
        db.execute('UPDATE skill_package_candidate_runs SET review_model=? WHERE candidate=?', (model_id, number))
        previous = db.execute('SELECT * FROM skill_package_coverage_reviews WHERE candidate=? AND attempt=?', (number, attempt)).fetchone()
        plan_digest = sha256(json.dumps(inputs['validation_plan'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if previous:
            if (previous['digest'], previous['rules_digest'], previous['plan_digest'], previous['model']) != (
                    package.digest, inputs['rules_digest'], plan_digest, model_id):
                raise StateConflict('覆盖核查与冻结的完整包或规则不一致')
            return json.loads(previous['review'])
    texts, unreadable = {}, []
    for item in package.files:
        try:
            texts[item.path] = item.content.decode('utf-8')
        except UnicodeError:
            unreadable.append(item.path)
    baseline = '\n\n'.join(f'文件：{path}\n{body}' for path, body in texts.items())
    if unreadable:
        baseline += '\n以下非文本资源未审阅内容，涉及其实际内容的反馈不能宣称已覆盖：' + json.dumps(unreadable, ensure_ascii=False)
    error = None
    for review_attempt in (1, 2):
        async def call(prompt):
            return await _package_call(candidates, number, prompt, stage=f'coverage:{attempt}', attempt=review_attempt,
                runner=runner, model_id=model_id, call_limit=call_limit, authorize=authorize, before_dispatch=before_dispatch)
        try:
            history = inputs.get('feedback_history', [inputs['feedback']])
            result = await review_skill_coverage(call, baseline, history, budget=budget, previous_error=error,
                                                ordered_feedback=len(history) > 1,
                                                semantic_coverage=inputs.get('revision_guidance_version', 0) >= 1,
                                                classify_coverage=inputs.get('coverage_review_version', 0) >= 1)
            if any(not any(item['quote'] in text for text in texts.values()) for item in result['coverage']):
                raise SkillReviewFormatError('覆盖引用必须来自文件正文，不能只引用文件名或拼接边界')
        except SkillReviewFormatError as failure:
            error = str(failure)
            if review_attempt == 2:
                raise
            continue
        with candidates.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            authorize(db)
            candidates._baseline(db, number)
            db.execute('INSERT INTO skill_package_coverage_reviews VALUES (?,?,?,?,?,?,?)',
                       (number, attempt, package.digest, inputs['rules_digest'], plan_digest, model_id,
                        json.dumps(result, ensure_ascii=False)))
        return result


async def review_package_candidate(candidates, number, *, runner, model_id, authorize, budget=None, before_dispatch=None):
    from ..agents.experience import SkillReviewFormatError
    from ..agents.skill_package import review_package

    store = candidates.store
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        authorize(db)
        current, inputs, baseline = candidates._baseline(db, number)
        candidate = candidates._candidate(db, number)
        run = db.execute('SELECT * FROM skill_package_candidate_runs WHERE candidate=?', (number,)).fetchone()
        if run is None:
            raise StateConflict('尚无已冻结额度的候选生成流程')
        if run['review_model'] is not None and run['review_model'] != model_id:
            raise StateConflict('独立审查模型已冻结，不能中途更换')
        db.execute('UPDATE skill_package_candidate_runs SET review_model=? WHERE candidate=?', (model_id, number))
        plan_digest = sha256(json.dumps(inputs['validation_plan'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        previous = db.execute('SELECT * FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
        if previous is not None:
            if (previous['digest'], previous['rules_digest'], previous['plan_digest'], previous['model']) != (
                    candidate.digest, inputs['rules_digest'], plan_digest, model_id):
                raise StateConflict('已保存审查与冻结对象不一致')
            return json.loads(previous['review'])
        call_limit = run['call_limit']
    error = None
    for attempt in (1, 2):
        async def call(prompt):
            return await _package_call(candidates, number, prompt, stage=f"consistency:{current['candidate_attempt']}", attempt=attempt,
                runner=runner, model_id=model_id, call_limit=call_limit, authorize=authorize,
                candidate_digest=candidate.digest, before_dispatch=before_dispatch)

        try:
            result = await review_package(call, baseline, candidate, feedback=inputs['feedback'],
                rules=inputs['rules'], validation_plan=inputs['validation_plan'], budget=budget, previous_error=error,
                presentation_only=inputs.get('presentation_only', False),
                prompt_version=inputs.get('review_prompt_version', 0))
        except SkillReviewFormatError as failure:
            error = str(failure)
            if attempt == 2:
                raise
            continue
        with store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            authorize(db)
            candidates._baseline(db, number)
            if candidates._candidate(db, number).digest != candidate.digest:
                raise StateConflict('审查期间候选已变化')
            db.execute('''INSERT OR IGNORE INTO skill_package_candidate_reviews
                VALUES (?,?,?,?,?,?)''', (number, candidate.digest, inputs['rules_digest'], plan_digest, model_id,
                            json.dumps(result, ensure_ascii=False)))
        return result


def _start_package_run(candidates, number, model_id, call_limit, authorize):
    if isinstance(call_limit, bool) or not isinstance(call_limit, int) or call_limit < 1:
        raise ValueError('必须提供有限的正整数派发额度')
    store = candidates.store
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        authorize(db)
        row, inputs, package = candidates._baseline(db, number)
        cycle = candidates.revision_cycle(number, db=db)
        previous_runs = db.execute('''SELECT r.model,r.call_limit FROM skill_package_candidate_runs r
            JOIN skill_package_revision_lineage l ON l.candidate=r.candidate WHERE l.root=?''', (cycle['root'],))
        if any((run['model'], run['call_limit']) != (model_id, call_limit) for run in previous_runs):
            raise StateConflict('同一修订周期的冻结模型或派发额度不一致，追加反馈不能重置')
        run = db.execute('SELECT model,call_limit FROM skill_package_candidate_runs WHERE candidate=?', (number,)).fetchone()
        if run is None:
            db.execute('INSERT INTO skill_package_candidate_runs(candidate,model,call_limit) VALUES (?,?,?)', (number, model_id, call_limit))
        elif (run['model'], run['call_limit']) != (model_id, call_limit):
            raise StateConflict('包修订的冻结模型或派发额度不一致，不能重置预算')
        saved = row['candidate_digest'] is not None
    return inputs, package, saved


async def plan_package_candidate(candidates, number, *, runner, model_id, call_limit, authorize, budget=None,
                                 candidate_model_id=None, before_dispatch=None):
    from ..agents.experience import plan_skill_validation
    from ..agents.skill_package import editable_documents

    inputs, package, saved = _start_package_run(candidates, number, candidate_model_id or model_id, call_limit, authorize)
    with candidates.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        authorize(db)
        candidates._baseline(db, number)
        run = db.execute('SELECT plan_model FROM skill_package_candidate_runs WHERE candidate=?', (number,)).fetchone()
        if run['plan_model'] is not None and run['plan_model'] != model_id:
            raise StateConflict('验收规划模型已冻结，不能中途更换')
        db.execute('UPDATE skill_package_candidate_runs SET plan_model=? WHERE candidate=?', (model_id, number))
    if inputs['validation_plan'] is not None:
        return inputs['validation_plan']
    documents = editable_documents(package, inputs['editable_paths'])
    baseline = '\n'.join(f'{path}\n{body}' for path, body in documents.items())
    attempt = 0

    async def call(prompt):
        nonlocal attempt
        attempt += 1
        return await _package_call(candidates, number, prompt, stage='plan', attempt=attempt,
            runner=runner, model_id=model_id, call_limit=call_limit, authorize=authorize, before_dispatch=before_dispatch)

    def save_error(error):
        with candidates.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            authorize(db)
            candidates._baseline(db, number)
            db.execute('INSERT OR IGNORE INTO skill_package_plan_errors(candidate,attempt,error) VALUES (?,?,?)',
                       (number, attempt, error))

    cases = await plan_skill_validation(call, baseline, inputs.get('feedback_history', [inputs['feedback']]), inputs['rules'],
                                       budget=budget, on_format_error=save_error,
                                       weekly_layout=False, max_execution_groups=inputs.get('plan_execution_limit'),
                                       package_prompt_version=inputs.get('plan_prompt_version', 0),
                                       prior_review_clarification=inputs.get('prior_review_clarification'),
                                       prior_plan_clarification=inputs.get('prior_plan_clarification'))
    return candidates.freeze_plan(number, {'verdict': 'pass', 'findings': [], 'validation_cases': cases},
                                  authorize=authorize)


async def execute_package_revision(candidates, job, *, resolve_runner, context_budget=None, should_yield=None):
    from ..adapters.pi.runner import PiRunner, WorkerError
    from ..runtime.context import ContextLimit

    def authorize(db):
        candidates.require_execution(db, job)
        resolve_runner(job['model_selection'])

    class ForegroundPending(Exception):
        pass

    def check_foreground():
        if should_yield is not None and should_yield():
            raise ForegroundPending

    try:
        readiness = candidates.candidate_readiness(job['candidate'])
        if not job['plan_only'] and readiness['reason'] in {
                'replay_script_environment_unavailable', 'replay_model_skill_history', 'replay_model_skill_tool_scope'}:
            candidates.finish_execution(job, 'waiting', readiness['reason'])
            return
        if not job['plan_only'] and readiness.get('script_replay'):
            try:
                await asyncio.to_thread(candidates.verified_script_replay_options, job['candidate'])
            except StateConflict as error:
                candidates.finish_execution(job, 'waiting', str(error))
                return
        runner, model_id = resolve_runner(job['model_selection'])
        budget = await runner.budget() if isinstance(runner, PiRunner) else context_budget
        candidates.freeze_budget(job, budget)
        if isinstance(runner, PiRunner) and budget is not None and budget.thinking_level is not None:
            runner = runner.for_evaluation(budget.thinking_level)
        options = dict(runner=runner, model_id=model_id, call_limit=job['call_limit'],
                       authorize=authorize, budget=budget, before_dispatch=check_foreground)
        await plan_package_candidate(candidates, job['candidate'], **options)
        if job['plan_only']:
            candidates.finish_execution(job, 'planned')
            return
        readiness = candidates.candidate_readiness(job['candidate'])
        if readiness['reason']:
            candidates.finish_execution(job, 'planned' if readiness['state'] == 'awaiting_materials' else 'waiting',
                                        readiness['reason'])
            return
        while True:
            check_foreground()
            try:
                await generate_package_candidate(candidates, job['candidate'], **options)
            except SkillEvidenceInsufficient as decision:
                if decision.reason != 'covered_by_baseline':
                    raise
                coverage = await review_package_coverage(candidates, job['candidate'], **options)
                if coverage['verdict'] == 'pass':
                    candidates.finish_execution(job, 'no_change_required')
                    break
                if coverage['verdict'] == 'missing_evidence':
                    candidates.finish_execution(job, 'waiting', 'coverage_requires_clarification')
                    break
                continue

            check_foreground()
            review = await review_package_candidate(candidates, job['candidate'], runner=runner, model_id=model_id,
                                                   authorize=authorize, budget=budget, before_dispatch=check_foreground)
            if review['verdict'] != 'revise':
                candidates.finish_execution(job, 'reviewed')
                break
            candidates.retire_rejected_candidate(job['candidate'], authorize=authorize)
    except ForegroundPending:
        candidates.finish_execution(job, 'queued', 'foreground_pending')
        return 'yielded'
    except asyncio.CancelledError:
        candidates.finish_execution(job, 'waiting', 'service_interrupted')
        raise
    except (WorkerError, ContextLimit, StateConflict, DispatchBudgetReached) as error:
        candidates.finish_execution(job, 'failed' if isinstance(error, SkillPatchError) else 'waiting',
                                    getattr(error, 'reason', None) or str(error))
    except Exception as error:
        candidates.finish_execution(job, 'failed', type(error).__name__)
        raise
