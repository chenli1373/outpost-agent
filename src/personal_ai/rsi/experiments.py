"""解释隔离回放的证据边界，不改变验证和审批结论。"""


def probe(record):
    before = record.get('baseline') or {}
    original, candidate = before.get('verdict'), record.get('verdict')
    if candidate == 'running':
        return 'active', '隔离测试还没有返回最终结果。'
    if candidate == 'interrupted':
        return 'blocked', '验证被中断，请先核对原任务和运行环境。'
    if 'timeout' in (original, candidate):
        return 'blocked', '隔离测试超时，尚无法判断效果。'
    if original not in ('pass', 'fail') or candidate not in ('pass', 'fail'):
        return 'blocked', '缺少完整的原版与候选测试结果，暂时无法判断改动效果。'
    if record.get('same_executed_cases') is False:
        return 'blocked', '两版实际运行的测试不同，请先核对跳过或缺失的用例。'
    if candidate == 'fail':
        if original == 'pass':
            return 'blocked', '原版通过，候选未通过。请检查改动是否引入了新问题。'
        return 'blocked', '两版都未通过。还需核对失败原因是否相同。'
    if record.get('same_executed_cases') is not True or record.get('fixed_test_passed') is not True:
        return 'blocked', '候选测试通过，但记录不足以确认两版运行了相同的固定测试。'
    if original == 'pass':
        return 'tested', '两版都通过了相同测试。原问题没有在这些测试中复现。'
    failures = before.get('failed_reports') or {}
    if failures.get('setup') or failures.get('teardown'):
        return 'blocked', '原版在准备或清理测试时出现错误，请先核对测试环境。'
    return 'tested', '同一组测试中原版未通过、候选通过。实际任务仍需复验。'


def harness_progress(status, history, acknowledged):
    final = {
        'rolled_back': ('rolled_back', '已回退，此次改动已撤销。'),
        'applied': ('applied', '已应用改动，尚需核对实际任务结果。'),
        'cli_replay_failed': ('attention', '应用后的任务复验未通过，请核对原因和回退方案。'),
        'cli_replay_passed': ('tested', '应用后的任务复验通过，仍需核对独立任务。'),
    }
    if status in final:
        return final[status]
    if status != 'needs_review':
        return None
    for entry in reversed(history):
        stage = entry.get('stage')
        if stage == 'isolated_replay':
            state, message = probe(entry)
            if state == 'tested' and not acknowledged:
                state = 'attention'
            return state, message + ' 尚未应用。'
        if stage == 'verification' and entry.get('verdict') != 'pass':
            return 'blocked', '结构检查未通过，尚未应用。'
        if stage == 'proposal':
            attempts = entry.get('history') or []
            proposal = attempts[-1].get('candidate') if attempts else None
            if proposal and proposal.get('change_kind') == 'not_repairable':
                return 'unchanged', '根据现有证据，不建议修改程序。'
            if proposal:
                return ('seen' if acknowledged else 'attention'), '已有修订方案，尚无隔离测试结论。'
    return None
