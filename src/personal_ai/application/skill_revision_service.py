"""Coordinate low-risk Skill validation, recovery, and project publication."""
from .agent_execution import execute_agent


import asyncio
from difflib import unified_diff
from hashlib import sha256
import json
import logging

from pydantic import ValidationError

from ..rsi.diagnosis import decision
from ..adapters.pi.runner import PiRunner, WorkerError
from ..agents.experience import (
    SkillClarificationRequired,
    SkillConsistencyConflict,
    SkillEvidenceInsufficient,
    SkillPatchError,
    SkillReviewFormatError,
)
from ..domain.skill_repair import VALIDATION_RULES_CHANGED
from ..persistence.database import DispatchBudgetReached, StateConflict
from ..runtime.context import ContextLimit
from ..runtime.context.limits import REQUEST_OVERHEAD
from ..workflows.weekly.revision import validate_weekly_revision, validation_contract
from .repair_service import SKILL_REPAIR_MAX_ROUNDS

logger = logging.getLogger(__name__)


async def run_skill_revision(store, auto_revisions, skills, job, *, resolve_runner, context_budget=None, policy=None):
    # Pre-registry callers still use the original validator.
    validate, contract_digest = policy() if policy else (validate_weekly_revision, validation_contract)
    checkpoint = job['checkpoint']
    checkpoint.pop('context_limit', None)
    checkpoint.pop('failure_kind', None)
    role_models = job['model_plan'].get('roles', {})

    def authorize(db):
        if checkpoint.get('validation_contract') != contract_digest():
            raise StateConflict(VALIDATION_RULES_CHANGED)
        if auto_revisions.verify(db, skills, job) != packet:
            raise StateConflict('验证材料已变化')

    def save_checkpoint(state):
        state.pop('completed_call', None)
        auto_revisions.save(job, state)

    async def call(stage, prompt):
        checkpoint['stage'] = stage
        role = {'Skill validation plan': 'review', 'Skill coverage review': 'review', 'Skill candidate': 'candidate', 'Skill consistency review': 'review',
                'Weekly validation draft': 'sample', 'Weekly validation review': 'review'}[stage]
        selected_runner, identity = runners[role]
        selection = role_models.get(role)

        def check_model_selection():
            if selection is not None and 'protocol' not in selection:
                resolve_runner(selection)

        budget = budgets[identity]
        if budget is not None and not budget.fits(prompt):
            checkpoint['context_limit'] = {
                'stage': stage, 'prompt_bytes': len(prompt.encode('utf-8')),
                'input_budget_bytes': budget.context_window - budget.output_reserve - REQUEST_OVERHEAD,
                'context_window': budget.context_window, 'output_reserve': budget.output_reserve,
                'estimate': 'utf8_byte_upper_bound',
            }
            raise ContextLimit(stage)
        if isinstance(selected_runner, PiRunner) and budget is not None and budget.thinking_level is not None:
            selected_runner = selected_runner.for_evaluation(budget.thinking_level)
        request = {'stage': stage, 'model': identity, 'prompt_sha256': sha256(prompt.encode()).hexdigest()}
        completed = checkpoint.get('completed_call')
        if completed is not None and completed['request'] == request:
            check_model_selection()
            with store.session() as db:
                db.execute('BEGIN')
                authorize(db)
            return completed['text']
        # Keep the previous reply until a new one is saved, including when dispatch is blocked.
        auto_revisions.save(job, checkpoint)

        review_requests = None

        def save_result(db, text):
            nonlocal review_requests
            saved = checkpoint | {'completed_call': {'request': request, 'text': text}}
            if stage == 'Weekly validation review':
                case = checkpoint['sample_review_case']
                review_requests = dict(checkpoint.get('sample_review_requests', {}))
                review_requests[case] = [*review_requests.get(case, ()), request['prompt_sha256']]
                saved['sample_review_requests'] = review_requests
            auto_revisions.save(job, saved, db=db)

        def save_cancelled(db):
            auto_revisions.save(job, checkpoint, status='waiting', diagnostic='service_interrupted', db=db)

        text = await execute_agent(store, selected_runner, prompt, kind='skill_auto_revision', owner=job['id'],
                                   attempt=1 + checkpoint.get('repairs', 0), model=identity, stage=stage,
                                   authorize=check_model_selection, authorize_in_transaction=authorize,
                                   automatic=True, save_result=save_result,
                                   save_cancelled=save_cancelled,
                                   dispatch_budget=(job['id'], 'validation', auto_revisions.validation_limit(checkpoint)))
        if review_requests is not None:
            checkpoint['sample_review_requests'] = review_requests
        return text

    try:
        with store.session() as db:
            packet = auto_revisions.verify(db, skills, job)
            baseline = skills.read(db, job['parent'])['markdown']
        sample_digest = sha256(packet.encode()).hexdigest()
        if checkpoint.setdefault('sample_digest', sample_digest) != sample_digest:
            raise StateConflict('冻结的验证材料已变化')
        contract = contract_digest()
        validation_fields = ('validation_plan', 'plan_error', 'reviewed_candidate_digest', 'consistency_review', 'validation_cases', 'samples', 'sample_reviews', 'verified',
                             'sample_review_errors', 'sample_review_requests', 'sample_review_case', 'redraft_case',
                             'consistency_review_error', 'completed_call', 'coverage_review', 'coverage_review_error', 'no_change_proposed')
        if checkpoint.get('validation_contract') != contract:
            if checkpoint.pop('revalidate_rules', False):
                previous_limit = auto_revisions.validation_limit(checkpoint)
                previous = {key: checkpoint[key] for key in validation_fields if key in checkpoint}
                previous.pop('completed_call', None)
                previous.update(reason='validation_contract_changed', validation_contract=checkpoint.get('validation_contract'),
                                candidate=checkpoint.get('candidate'), sample_digest=checkpoint.get('sample_digest'))
                checkpoint.setdefault('validation_history', []).append(previous)
                for key in validation_fields:
                    checkpoint.pop(key, None)
                checkpoint['validation_limit_override'] = previous_limit
            elif any(key in checkpoint for key in validation_fields if key != 'completed_call'):
                raise StateConflict(VALIDATION_RULES_CHANGED)
            checkpoint['validation_contract'] = contract
        else:
            checkpoint.pop('revalidate_rules', None)
        if checkpoint.pop('coverage_recheck', False):
            checkpoint['no_change_proposed'] = True
        runners = {role: resolve_runner(role_models.get(role)) for role in ('candidate', 'sample', 'review')}
        budgets = {}
        for selected, identity in runners.values():
            if identity not in budgets:
                budgets[identity] = await selected.budget() if isinstance(selected, PiRunner) else context_budget
        role_budgets = {}
        for role, (_, identity) in runners.items():
            budget = budgets[identity]
            role_budgets[role] = [budget.context_window, budget.output_reserve, budget.thinking_level] if budget else None
        frozen_budgets = checkpoint.setdefault('model_budgets', role_budgets)
        if frozen_budgets != role_budgets:
            raise StateConflict('冻结的修订模型预算或推理级别已变化')
        auto_revisions.save(job, checkpoint)
        while True:
            checkpoint.pop('failure_kind', None)
            try:
                verdict, findings = await validate(
                    call, baseline, job['feedback'], packet, checkpoint,
                    save_checkpoint,
                    candidate_budget=budgets[runners['candidate'][1]], review_budget=budgets[runners['review'][1]],
                    **({'runtime_origin': job['runtime_origin']} if job.get('runtime_origin') else {}))
            except SkillPatchError as error:
                checkpoint['failure_kind'] = 'skill' if isinstance(error, SkillConsistencyConflict) else 'candidate'
                verdict, findings = 'revise', [str(error)]
            if verdict == 'pass':
                if checkpoint['validation_contract'] != contract_digest():
                    raise StateConflict(VALIDATION_RULES_CHANGED)
                auto_revisions.publish(skills, job, checkpoint, packet)
                return
            if verdict == 'missing_evidence':
                checkpoint['failure_kind'] = 'input'
                auto_revisions.save(job, checkpoint, status='waiting', diagnostic='；'.join(findings) or 'sample_required')
                return
            checkpoint.setdefault('failure_kind', 'execution' if verdict == 'redraft' else 'skill')
            if checkpoint.get('repairs', 0) >= SKILL_REPAIR_MAX_ROUNDS:
                auto_revisions.save(job, checkpoint, status='failed', diagnostic='；'.join(findings))
                return
            diagnostic = {'error': '；'.join(findings)[:2000], 'stage': checkpoint.get('stage'),
                          'failure_kind': checkpoint['failure_kind']}
            if 'coverage_review' in checkpoint:
                diagnostic['coverage_review'] = checkpoint['coverage_review']
            if verdict == 'redraft':
                diagnostic.update(case=checkpoint['redraft_case'], repair_target='sample')
            elif checkpoint.get('stage') == 'Weekly validation review' and 'sample_review_case' in checkpoint:
                mode = checkpoint['sample_review_case']
                diagnostic.update(case=mode, repair_target=checkpoint['sample_reviews'][mode].get('repair_target'))
            if verdict != 'redraft' and checkpoint.get('candidate'):
                diagnostic['candidate_digest'] = sha256(checkpoint['candidate'].strip().encode()).hexdigest()
                diagnostic['sample_digest'] = checkpoint['sample_digest']
                outcome = decision(f"revision:{job['id']}", 'candidate_failure',
                                   unchanged=diagnostic in checkpoint.get('history', []))
                if outcome['route'] == 'keep_original':
                    checkpoint['history'].append(diagnostic)
                    auto_revisions.save(job, checkpoint, status='failed', diagnostic='repeated_invalid_proposal')
                    return
            history = [*checkpoint.get('history', []), diagnostic]
            repair = {'repairs': checkpoint.get('repairs', 0) + 1, 'history': history,
                      'sample_digest': checkpoint['sample_digest'], 'model_budgets': frozen_budgets,
                      'validation_contract': checkpoint['validation_contract'],
                      'validation_history': checkpoint.get('validation_history', []),
                      'decision_history': checkpoint.get('decision_history', []),
                      **{key: checkpoint[key] for key in ('validation_plan', 'validation_cases') if key in checkpoint}}
            if verdict == 'redraft':
                mode = checkpoint.pop('redraft_case')
                repair['validation_history'] = [*repair['validation_history'], {
                    'reason': 'sample_redraft', 'stage': checkpoint.get('stage'), 'case': mode,
                    'generation': job['generation'], 'repairs': checkpoint.get('repairs', 0),
                    'candidate_digest': sha256(checkpoint['candidate'].encode()).hexdigest(),
                    'plan_digest': sha256(json.dumps(checkpoint['validation_plan'], ensure_ascii=False,
                                                    sort_keys=True).encode()).hexdigest(),
                    'sample_digest': checkpoint['sample_digest'],
                    'sample': checkpoint['samples'].pop(mode),
                    'review': checkpoint.get('sample_reviews', {}).pop(mode, None), 'findings': findings,
                    'review_requests': checkpoint.get('sample_review_requests', {}).pop(mode, []),
                }]
                repair['previous_planned_calls'] = checkpoint.get('previous_planned_calls', 0) + 2
                checkpoint.update(repair)
            else:
                repair['previous_planned_calls'] = auto_revisions.validation_limit(checkpoint)
                if 'candidate' in checkpoint:
                    repair['validation_history'] = [*repair['validation_history'], {'reason': 'candidate_revision', **{
                        key: checkpoint[key] for key in (
                            'candidate', 'reviewed_candidate_digest', 'consistency_review', 'validation_plan', 'validation_cases',
                            'samples', 'sample_reviews', 'sample_review_requests', 'verified', 'repairs', 'stage') if key in checkpoint}}]
                    repair['rejected_candidate_diff'] = '\n'.join(unified_diff(
                        baseline.splitlines(), checkpoint['candidate'].splitlines(),
                        fromfile='基线', tofile='退回的候选', n=0, lineterm=''))
                checkpoint = repair
            auto_revisions.save(job, checkpoint)
    except DispatchBudgetReached as error:
        checkpoint['failure_kind'] = 'external'
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic=error.reason)
    except WorkerError as error:
        checkpoint['failure_kind'] = 'external'
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic=error.reason)
    except SkillEvidenceInsufficient as error:
        checkpoint.pop('completed_call', None)
        if error.reason == 'covered_by_baseline':
            auto_revisions.save(job, checkpoint, status='no_change', diagnostic=error.reason)
        else:
            checkpoint['failure_kind'] = 'input'
            checkpoint['clarification_required'] = True
            auto_revisions.save(job, checkpoint, status='waiting', diagnostic=str(error))
    except SkillClarificationRequired as error:
        checkpoint['failure_kind'] = 'input'
        checkpoint.pop('completed_call', None)
        checkpoint['clarification_required'] = True
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic=str(error))
    except SkillReviewFormatError as error:
        checkpoint.pop('completed_call', None)
        checkpoint['failure_kind'] = 'protocol'
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic=str(error))
    except StateConflict as error:
        checkpoint['failure_kind'] = 'state'
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic=str(error))
    except ContextLimit:
        checkpoint['failure_kind'] = 'external'
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic='ContextLimit')
    except (ValidationError, KeyError) as error:
        checkpoint['failure_kind'] = 'harness'
        auto_revisions.save(job, checkpoint, status='waiting', diagnostic=type(error).__name__)
    except asyncio.CancelledError:
        checkpoint['failure_kind'] = 'external'
        auto_revisions.save(job, checkpoint, status='queued', diagnostic='service_stopped')
        raise
    except Exception as error:
        checkpoint['failure_kind'] = 'harness'
        logger.error('Skill auto revision %s failed: %s', job['id'], type(error).__name__)
        auto_revisions.save(job, checkpoint, status='failed', diagnostic=type(error).__name__)

