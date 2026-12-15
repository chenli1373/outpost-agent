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
    if record.get('same_executed_cases') is not True:
        return 'blocked', '记录不足以确认两版运行了相同的固定测试，请先核对测试范围。'
    for label, item in [('原版', before), ('候选', record)]:
        reports = item.get('failed_reports')
        if reports is None and item['verdict'] == 'pass':
            continue
        if not isinstance(reports, dict) or any(type(reports.get(k)) is not int or reports[k] < 0
                                                for k in ('setup', 'call', 'teardown')):
            return 'blocked', f'{label}缺少失败阶段记录，无法确认问题是否出在实际检查中。'
        if reports['setup'] or reports['teardown']:
            return 'blocked', f'{label}在准备或清理测试时出现错误，请先核对测试环境。'
        if bool(reports['call']) != (item['verdict'] == 'fail'):
            return 'blocked', f'{label}的检查记录与结论不一致，暂时无法判断效果。'
    if candidate == 'fail':
        if original == 'pass':
            return 'blocked', '原版通过，候选未通过。请检查改动是否引入了新问题。'
        prior, current = before.get('failed_case_ids'), record.get('failed_case_ids')
        if (prior and current and len(set(prior)) == before['failed_reports']['call']
                and len(set(current)) == record['failed_reports']['call']):
            old, new = set(prior), set(current)
            if new - old:
                return 'blocked', (f'候选仍未通过。原有 {len(old & new)} 项仍失败，{len(old - new)} 项不再失败，'
                                   f'新增 {len(new - old)} 项失败。请先核对新增问题。')
            if old - new:
                return 'blocked', f'原有 {len(old - new)} 项不再失败，仍有 {len(new)} 项失败，暂不能采用。'
        if before.get('failed_cases_digest') and before['failed_cases_digest'] == record.get('failed_cases_digest'):
            return 'blocked', '两版失败的检查项相同。仅凭检查项无法确认具体原因是否相同。'
        return 'blocked', '两版都未通过。还需核对失败原因是否相同。'
    if record.get('fixed_test_passed') is not True:
        return 'blocked', '候选测试通过，但记录不足以确认两版运行了相同的固定测试。'
    if original == 'pass':
        return 'tested', '两版都通过了相同测试。原问题没有在这些测试中复现。'
    return 'tested', f"同一组测试中原版有 {before['failed_reports']['call']} 项检查失败，候选通过。实际任务仍需复验。"


def composition_outcome(result, parents):
    """逐项核对单独回放时失败的检查，避免用另一项的改善代替。"""
    outcome, note = probe(result)
    if outcome != 'tested' or result['baseline']['verdict'] != 'fail':
        return False, note

    def failures(record):
        baseline = record.get('baseline') or {}
        ids = baseline.get('failed_case_ids')
        if (not isinstance(ids, list) or not ids or not all(isinstance(item, str) and item for item in ids)
                or len(set(ids)) != len(ids) or len(ids) != (baseline.get('failed_reports') or {}).get('call')):
            return None
        return set(ids)

    observed = failures(result)
    required = [failures(parent) for parent in parents]
    if not observed or len(required) != 2 or not all(required):
        return False, '组合版通过了检查，但缺少完整的失败明细。请重新分别测试两项修复，再一起验证。'
    expected = set.union(*required)
    missing = expected - observed
    if missing:
        return False, f'组合版通过了检查，但原版有 {len(missing)} 项先前失败的检查未能复现，暂时无法确认两项修复都有效。'
    extra = observed - expected
    if extra:
        return False, f'组合版通过了检查，但原版比单独测试时多出 {len(extra)} 项失败。请先核对测试条件，再判断改动效果。'
    return True, note


def _matching_digest(original, restored):
    return (isinstance(original, str) and len(original) == 64 and original == restored
            and all(c in '0123456789abcdef' for c in original))


def rollback_notice(history):
    applied = None
    restored = None
    for entry in history:
        if entry.get('stage') == 'applied':
            applied, restored = entry, None
        elif entry.get('stage') == 'rolled_back':
            restored = entry
    if not applied or not restored:
        return '记录显示已回退，但缺少修改前后的记录，无法确认恢复结果。'
    if (not _matching_digest(applied.get('before_digest'), restored.get('digest'))
            or not applied.get('target') or applied['target'] != restored.get('target')
            or not applied.get('task_id') or applied['task_id'] != restored.get('task_id')
            or restored.get('verification_kind') != 'controlled_rollback'):
        return '回退记录与原改动无法核对，请先检查程序文件和原任务。'
    byte_fields = ('before_bytes', 'after_bytes', 'original_newline')
    if 'restored_bytes' not in restored and not any(key in applied for key in byte_fields):
        return '旧记录只能确认文字内容一致，无法确认换行格式是否恢复。原任务仍需验证。'
    if not _matching_digest(applied.get('before_bytes'), restored.get('restored_bytes')):
        return '回退记录不完整或不一致，无法确认文件已完整恢复。请先核对程序文件，再验证原任务。'
    return '回退时，程序文件内容已恢复到修改前。原任务是否恢复仍需验证。'


def harness_progress(status, history, acknowledged):
    if status == 'rolled_back':
        return 'rolled_back', rollback_notice(history) + ' 已发出的消息和已写入的业务文件不会自动撤销。'
    final = {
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


def replay_history(history, *, explain=False):
    """只核对最近一份提案的重复回放，不从多次通过推断实际任务已恢复。"""
    runs = []
    for entry in reversed(history):
        if entry.get('stage') == 'proposal':
            break
        if entry.get('stage') == 'isolated_replay':
            if entry.get('verdict') == 'running':
                if not runs:
                    return '本次测试还没结束，暂时无法判断结果是否稳定。' if explain else None
                continue
            runs.append(entry)
    if len(runs) < 2:
        if not explain:
            return None
        if not runs:
            return '还没有隔离测试结果，暂时无法判断是否稳定。'
        return '目前只有一次隔离测试记录，无法判断是否稳定。'
    first_key = None
    outcomes, failures = set(), set()
    for entry in runs:
        baseline = entry.get('baseline') or {}
        patch = entry.get('patch') or {}
        if entry.get('verdict') not in ('pass', 'fail') or baseline.get('verdict') not in ('pass', 'fail'):
            return '有隔离测试没能完成，暂时无法判断结果是否稳定。'
        key = (entry.get('candidate_digest'), patch.get('original_digest'), patch.get('patched_digest'),
               entry.get('test_digests'), entry.get('tests'), entry.get('isolation_mode'), entry.get('executed_cases_digest'))
        if (not all(key) or entry.get('same_executed_cases') is not True
                or baseline.get('executed_cases_digest') != key[-1]):
            return '多次测试的版本或实际检查范围无法核实，不能直接比较。'
        if first_key is not None and first_key != key:
            return '多次测试的版本、隔离方式或检查范围有变化，结果需要分开看。'
        first_key = key
        failures.add(tuple(item.get('failed_cases_digest') if item['verdict'] == 'fail' else 'pass'
                           for item in (baseline, entry)))
        outcomes.add((baseline['verdict'], entry['verdict']))
    if len(outcomes) > 1:
        return '相同版本和测试下，前后结果不一致。请先核对运行环境和失败记录。'
    if any(None in pair for pair in failures):
        return '多次测试都有失败，旧记录不足以核对失败的是不是同一项。'
    if len(failures) > 1:
        return '虽然通过和失败的结论相同，但失败的检查项或阶段有变化。请先核对差异。'
    return f'同一方案和测试下，{len(runs)} 次检查结果一致。实际任务是否恢复还要单独验证。'
