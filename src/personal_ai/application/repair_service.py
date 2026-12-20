from .agent_execution import execute_agent
import asyncio

from ..adapters.pi.runner import WorkerError
from ..agents.experience import (
    SelfRepairFailed, SkillClarificationRequired, SkillEvidenceInsufficient, draft_skill_with_repair, review_skill_revision,
)
from ..domain.calls import ModelAuthenticationError
from ..domain.skill_repair import SKILL_REPAIR_MAX_ROUNDS


class SkillRepairNeedsReview(Exception):
    def __init__(self, repair_id):
        self.repair_id = repair_id
        super().__init__(f'Skill repair {repair_id} needs review')


class SkillRepairModelError(Exception):
    def __init__(self, repair_id, reason):
        self.repair_id = repair_id
        self.reason = reason
        super().__init__(reason)


async def propose_skill_with_repair(skills, scope, parent, evidence, memory_ids, preferences, *,
                                    runner, model_id, authorize, manifest):
    store = skills.store
    repair_id = store.start_repair('skill_candidate', scope, max_rounds=SKILL_REPAIR_MAX_ROUNDS)
    attempt = 1

    async def run(prompt, stage='Skill candidate'):
        return await execute_agent(store, runner, prompt, kind='repair', owner=repair_id,
                                   attempt=attempt, model=model_id, stage=stage, authorize=authorize)

    async def record_attempt(record):
        nonlocal attempt
        store.record_repair_attempt(repair_id, record)
        attempt += 1

    async def review(candidate):
        await review_skill_revision(lambda prompt: run(prompt, 'Skill consistency review'),
                                    parent['markdown'], candidate, evidence)

    try:
        text = await draft_skill_with_repair(run, parent['markdown'], evidence, preferences,
                                             on_attempt=record_attempt, max_rounds=SKILL_REPAIR_MAX_ROUNDS, review=review)
        authorize()
        version = skills.propose(scope, parent['id'], text, evidence | {'trial_manifest': manifest},
                                 memory_ids, repair_id=repair_id)
    except SelfRepairFailed as error:
        store.finish_repair(repair_id, 'needs_review', error=str(error))
        raise SkillRepairNeedsReview(repair_id) from error
    except SkillClarificationRequired as error:
        store.finish_repair(repair_id, 'needs_review', error=str(error))
        raise
    except SkillEvidenceInsufficient as error:
        store.finish_repair(repair_id, 'failed', error=error.reason)
        raise
    except asyncio.CancelledError:
        store.finish_repair(repair_id, 'failed', error='cancelled')
        raise
    except WorkerError as error:
        reason = error.reason if error.reason in {ModelAuthenticationError.reason, 'timeout'} else 'WorkerError'
        store.finish_repair(repair_id, 'failed', error=reason)
        raise SkillRepairModelError(repair_id, reason) from error
    except Exception as error:
        store.finish_repair(repair_id, 'failed', error=type(error).__name__)
        raise
    return skills.get(version) | {'repair_id': repair_id}
