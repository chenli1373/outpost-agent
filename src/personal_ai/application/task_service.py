from hashlib import sha256
from pathlib import Path

from ..agents.reviewer import ReviewFormat, assess_artifact
from ..persistence.database import Store
from ..runtime.context import fit_context
from ..adapters.pi.runner import WorkerError


async def run_ticket(store: Store, ticket: dict, runner, *, skill, selected, budget, checks=None,
                     persona='', review_format=(None, ReviewFormat()), recovery=None, observation=None,
                     evidence_packet=None, artifact_checks=None):
    ticket_id = ticket['id']
    repair_id, behavior = review_format
    checkpoint = None
    if recovery:
        stage = recovery['stage']
        if stage != 'Execution':
            checkpoint = (stage, ticket['revision' if stage == 'Re-review' else 'draft'])
            if stage == 'Revision':
                checkpoint += (ticket['review'],)

    async def send(stage, render):
        (prompt,), context = fit_context(Path(ticket['source']).name, ticket['input'], selected, budget, [render], stage)
        provenance = context[2]
        if repair_id is not None and stage in ('Review', 'Re-review'):
            provenance = provenance | {'review_format_repair_id': repair_id}
        if recovery and stage == recovery['stage']:
            if not recovery.get('budget_pause'):
                provenance = {key: value for key, value in provenance.items() if key != 'review_format_repair_id'}
            prompt_digest = recovery.get('prompt_digest')
            if (provenance != recovery['provenance']
                    or prompt_digest is not None and prompt_digest != sha256(prompt.encode()).hexdigest()):
                raise WorkerError('恢复审查时上下文已变化', reason='review_context_changed')
        if repair_id is not None and stage in ('Review', 'Re-review'):
            provenance = provenance | {'review_format_repair_id': repair_id}
        store.record_context(ticket, stage, provenance | {'prompt_sha256': sha256(prompt.encode()).hexdigest()})
        return await runner(prompt, provenance, stage)

    def save(detail, **fields):
        store.change(ticket_id, 'running', 'running', detail=detail, **fields)

    draft, assessment = await assess_artifact(send, skill, save=save, checks=checks, persona=persona,
                                          review_format=behavior, checkpoint=checkpoint,
                                          evidence_packet=evidence_packet,
                                          artifact_checks=artifact_checks)
    status = {'pass': 'ready', 'revise': 'needs_review', 'missing_evidence': 'needs_input'}[assessment.verdict]
    if artifact_checks and assessment.verdict == 'pass' and (findings := artifact_checks(draft)):
        store.change(ticket_id, 'running', 'needs_review', observation=observation,
                     error='产物格式检查未通过：' + '；'.join(findings))
    else:
        store.change(ticket_id, 'running', status, observation=observation)
