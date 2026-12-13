from ..domain.usage import aggregate_token_usage
from ..runtime.context import runtime_context_bytes


def runtime_usage(runtime, task_id, *, default_model_limit=None):
    task = runtime.task(task_id)
    model_calls = runtime.model_calls(task_id)
    reviews = runtime.approval_calls(task_id)
    all_calls = model_calls + reviews
    tool_calls = runtime.tool_calls(task_id)
    model_limit = task['model_call_limit']
    if model_limit is None:
        model_limit = default_model_limit
    session_id = runtime.latest_session(task_id)['id'] if model_limit is not None or model_calls else None
    session_turns = runtime.model_call_progress(session_id)[0] if session_id is not None else 0
    reported_tokens = [row['tokens'] for row in all_calls if row['tokens'] is not None]
    if not reported_tokens:
        token_status = 'unknown'
    elif len(reported_tokens) == len(all_calls) and not any(row['tokens_partial'] for row in all_calls):
        token_status = 'known'
    else:
        token_status = 'partial'
    limit = task['tool_call_limit']
    used = task['tool_calls']
    proposal_limit = task['tool_proposal_limit']
    proposals = task['tool_proposals']
    context_limit = task.get('context_chars_limit')
    context_used = task.get('context_chars_used')
    if context_limit is None and context_used is not None:
        context_limit = runtime_context_bytes(task['model_selection'])
    pi_context = None
    if model_calls and model_calls[-1]['session_id'] == session_id:
        pi_context = runtime.latest_pi_context_view(task_id, model_calls[-1]['id'])
    return {
        'model_calls': len(all_calls),
        **({'approval_reviews': len(reviews)} if reviews else {}),
        'model_turns': session_turns,
        'model_turn_limit': model_limit,
        'model_turns_remaining': None if model_limit is None else max(model_limit - session_turns, 0),
        'reported_tokens': sum(reported_tokens) if reported_tokens else None,
        'token_breakdown': aggregate_token_usage([row['token_usage'] for row in all_calls]),
        'token_status': token_status,
        'tool_calls': used,
        'tool_call_records': len(tool_calls),
        'tool_call_limit': limit,
        'tool_calls_remaining': None if limit is None else max(limit - used, 0),
        'tool_proposals': proposals,
        'tool_proposal_limit': proposal_limit,
        'tool_proposals_remaining': None if proposal_limit is None else max(proposal_limit - proposals, 0),
        'pi_context_view': pi_context,
        'context_chars_used': context_used,
        'context_chars_limit': context_limit,
        'context_chars_remaining': (None if context_limit is None or context_used is None
                                    else max(context_limit - context_used, 0)),
        'memory_chars_used': task.get('memory_chars_used'),
        'memory_tokens': task.get('memory_token_estimate'),
        'memory_token_status': ('estimated' if task.get('memory_token_estimate') is not None else 'unknown'),
        'account_balance': {'status': 'unavailable'},
    }
