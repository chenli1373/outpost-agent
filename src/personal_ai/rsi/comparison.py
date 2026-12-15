"""对已核实的非盲样稿统计审查与调用用量，保留原始判定。"""


def sample_metrics(payload, usage):
    if (payload.get('manifest', {}).get('real_holdouts') is not False
            or payload.get('package_comparison_request', {}).get('include_holdouts')
            or not payload.get('cases') or any(case.get('split') != 'regression' for case in payload['cases'])):
        return None
    summary = {'cases': []}
    for index, case in enumerate(payload['cases']):
        if set(case['mapping']) != {'a','b'} or set(case['mapping'].values()) != {'baseline','candidate'}:
            return None
        verdicts = {side: case['reviews'][label]['verdict'] for label, side in case['mapping'].items()}
        comparison = {('revise','pass'): 'improved', ('pass','revise'): 'regressed',
                      ('pass','pass'): 'both_passed', ('revise','revise'): 'both_failed'}
        summary['cases'].append({'name': case.get('name') or f'案例 {index + 1}',
                                 'change': comparison.get((verdicts['baseline'], verdicts['candidate']), 'unknown')})
        reasons = {}
        for label, side in case['mapping'].items():
            if verdicts[side] not in ('revise', 'missing_evidence'):
                continue
            findings = case['reviews'][label].get('findings')
            if isinstance(findings, list):
                notes = [' '.join(text.split())[:180] for text in findings if isinstance(text, str) and text.strip()]
                if notes:
                    reasons[side] = {'verdict': verdicts[side], 'note': notes[0]}
        if reasons:
            summary['cases'][-1]['reasons'] = reasons
    for side in ('baseline', 'candidate'):
        calls = []
        verdicts = []
        for index, case in enumerate(payload['cases'], 1):
            labels = [label for label, name in case['mapping'].items() if name == side]
            if len(labels) != 1:
                return None
            label = labels[0]
            verdicts.append(case['reviews'][label]['verdict'])
            calls.append(usage['case_usage'].get(str(index), {}).get(label, {}))
        totals = {'passed': verdicts.count('pass'), 'rejected': verdicts.count('revise'),
                  'unknown': sum(v not in ('pass', 'revise') for v in verdicts)}
        for metric in ('attempted_dispatches', 'tokens', 'elapsed_call_seconds'):
            values = [call.get(metric) for call in calls]
            totals[metric] = None if None in values else round(sum(values), 3)
        summary[side] = totals
    if usage.get('calls'):
        stages = stage_costs(payload['cases'], usage['calls'])
        if stages:
            summary['stages'] = stages
    return summary


def stage_costs(cases, calls):
    groups = {}
    for row in calls:
        index = row['attempt']
        if not index:
            continue
        if (row['stage'] not in ('Execution', 'Review') or row['tokens_partial'] or row['tokens'] is None
                or row['elapsed_seconds'] is None or index < 1 or index > len(cases)):
            return None
        side = cases[index - 1]['mapping'].get(row['arm'])
        if not side:
            return None
        group = groups.setdefault((side, row['stage'], index), [])
        group.append(row)
    results = {}
    for side in ('baseline', 'candidate'):
        results[side] = {}
        for stage in ('Execution', 'Review'):
            costs = []
            for index in range(1, len(cases)+1):
                rows = groups.get((side, stage, index))
                if not rows:
                    return None
                costs.append(dict(attempted_dispatches=len(rows), tokens=sum(r['tokens'] for r in rows),
                                  elapsed_call_seconds=round(sum(r['elapsed_seconds'] for r in rows), 3)))
            results[side][stage] = costs
    return results


def sample_conditions(payload):
    """Keep the shared experiment inputs, stripping only the candidate-specific hashes."""
    request = payload.get('package_comparison_request') or {}
    if (request.get('include_holdouts') or (payload.get('manifest') or {}).get('real_holdouts') is not False
            or not payload.get('runtime_environment') or not payload.get('dispatch_conditions')):
        return None
    if (not all(request.get(key) for key in ('model', 'budget', 'call_limit'))
            or not payload['runtime_environment'].get('digest')
            or not payload['dispatch_conditions'].get('contexts')
            or 'tools' not in payload['dispatch_conditions']
            or not payload.get('cases') or any(not case.get('name') for case in payload['cases'])):
        return None
    signature = dict(request.get('signature') or {})
    if not all(signature.get(k) for k in ('materials', 'rules', 'plan', 'conditions', 'packages', 'dialogues')):
        return None
    conditions = dict(payload['dispatch_conditions'])
    for group, keys in [(signature, ('packages', 'dialogues', 'invocations', 'case_dialogues', 'case_invocations')),
                        (conditions, ('contexts', 'invocations'))]:
        for key in keys:
            if key not in group:
                continue
            pairs = group[key] if isinstance(group[key], list) else [group[key]]
            if not pairs or any(not isinstance(pair, dict) or not pair.get('baseline') for pair in pairs):
                return None
            group[key] = [pair['baseline'] for pair in pairs]
    return (signature, conditions, payload['runtime_environment'], payload['manifest'],
            request.get('model'), request.get('budget'), request.get('call_limit'),
            [case.get('name') for case in payload['cases']])


def sample_choice(assessment):
    """仅给出样稿观察，不能参与评分、发布或替换版本。"""
    metrics = assessment['metrics']
    checks = assessment['program_checks']['status']
    if (checks == 'failed' or metrics['candidate']['rejected']
            or any(case['change'] in ('regressed', 'both_failed') for case in metrics['cases'])):
        return 'failed'
    if assessment.get('verified_review') is not True:
        return 'unverified_review'
    if (checks not in ('passed', 'not_applicable') or not metrics['cases']
            or assessment.get('case_count', len(metrics['cases'])) != len(metrics['cases'])
            or any(case['change'] not in ('improved', 'both_passed') for case in metrics['cases'])):
        return 'unknown'
    relation = cost_relation(metrics['baseline'], metrics['candidate'])
    if relation == 'incomplete_cost':
        return relation
    if assessment['status'] == 'review_compliance_improved':
        return 'improved'
    if assessment['status'] != 'no_demonstrated_improvement':
        return 'unknown'
    return relation


def cost_relation(original, candidate):
    fields = ('attempted_dispatches', 'tokens', 'elapsed_call_seconds')
    if any(row.get(field) is None for field in fields for row in (original, candidate)):
        return 'incomplete_cost'
    less = any(candidate[field] < original[field] for field in fields)
    more = any(candidate[field] > original[field] for field in fields)
    if less and more:
        return 'tradeoff'
    if less:
        return 'lower'
    return 'higher' if more else 'equal'


def compare_samples(results, conditions):
    """Compare only eligible methods under identical conditions, including all earlier peers."""
    eligible = {}
    for number, result in results.items():
        for field in ('peer_costs', 'cost_frontier', 'sample_choice', 'round_comparison', 'dominated_by', 'objective_result', 'combination_result'):
            result.pop(field, None)
        if 'metrics' not in result:
            continue
        choice = result['sample_choice'] = sample_choice(result)
        if choice == 'unverified_review':
            continue
        if not conditions.get(number) and choice not in ('failed', 'unknown'):
            result['sample_choice'] = 'unverified_conditions'
        elif choice not in ('failed', 'unknown', 'incomplete_cost'):
            eligible[number] = result['metrics']['candidate']
    def comparable(left, right):
        if not conditions.get(left) or conditions[left] != conditions.get(right):
            return False
        def names(key):
            return [case.get('name') for case in results[key]['metrics']['cases']]
        return names(left) == names(right)

    rounds = sorted((row['round'], number) for number, row in results.items()
                    if row.get('round') and 'metrics' in row)
    for (before, prior), (after, number) in zip(rounds, rounds[1:]):
        if before >= after:
            continue
        outcome = 'unverified'
        if comparable(number, prior):
            outcome = repair_outcome(results[prior], results[number])
        results[number]['round_comparison'] = {'previous': before, 'outcome': outcome}
    for number, costs in eligible.items():
        peers = {other: cost_relation(values, costs) for other, values in eligible.items()
                 if other != number and comparable(number, other)}
        if peers:
            results[number]['peer_costs'] = peers
            better = [other for other, relation in peers.items() if relation == 'higher']
            results[number]['cost_frontier'] = not better
            if better:
                results[number]['dominated_by'] = better


def repair_outcome(previous, current):
    """只核对逐题审查变化，不能用通过总数掩盖原本通过的案例退化。"""
    if any(row['program_checks']['status'] not in ('passed', 'not_applicable') for row in (previous, current)):
        return 'unverified'
    passed = {'both_passed', 'improved'}
    changes = []
    for old, new in zip(previous['metrics']['cases'], current['metrics']['cases'], strict=True):
        if 'unknown' in (old['change'], new['change']):
            return 'unverified'
        changes.append((old['change'] in passed, new['change'] in passed))
    if (True, False) in changes:
        return 'regressed'
    if (False, True) in changes:
        return 'improved' if all(after for _, after in changes) else 'partial'
    return 'unchanged'


def assess_objectives(results, trials):
    """只比较用户确认时指定的方案和复验结果，不以其他轮次替代。"""
    trials = list(trials)
    for trial in trials:
        start, end = str(trial['evaluation']), str(trial['next_evaluation'])
        previous, current = results.get(start), results.get(end)
        if not previous or not current or 'metrics' not in current or 'metrics' not in previous:
            continue
        objective = trial['objective']
        if objective == 'combine':
            first = next((str(t['evaluation']) for t in trials if str(t['next_evaluation']) == start), None)
            summary = current['combination_result'] = {'status': 'unverified'}
            if current.get('sample_choice') == 'failed':
                summary['status'] = 'failed'
            elif first and {first, start} <= current.get('peer_costs', {}).keys():
                relations = [current['peer_costs'][key] for key in (first, start)]
                summary['status'] = 'improved' if relations == ['lower', 'lower'] else 'mixed'
            continue
        if objective not in ('tokens', 'time'):
            continue
        summary = current['objective_result'] = {'objective': objective, 'previous': start}
        if start not in current.get('peer_costs', {}):
            summary['status'] = 'failed' if current.get('sample_choice') == 'failed' else 'unverified'
            continue
        field = 'tokens' if objective == 'tokens' else 'elapsed_call_seconds'
        delta = current['metrics']['candidate'][field] - previous['metrics']['candidate'][field]
        summary.update(status='improved' if delta < 0 else 'unchanged' if not delta else 'worse',
                       difference=round(delta, 3))


def combination_assessment(first, second, first_id):
    """用同一份证据决定是否组合，并说明这两轮各自的长处。"""
    if (not first or first.get('round') != 1 or second.get('round') != 2
            or first_id not in second.get('peer_costs', {})
            or not all(item.get('verified_review') for item in (first, second))):
        return False, '还缺少两轮在相同条件下通过独立审查的记录。'
    if all('stages' in item['metrics'] for item in (first, second)):
        left, right = (item['metrics']['stages']['candidate']['Execution'] for item in (first, second))
        outcomes = [cost_relation(a, b) for a, b in zip(left, right, strict=True)]
        if 'higher' in outcomes and 'lower' in outcomes:
            return True, (f"只看生成过程，第一轮在第 {outcomes.index('higher') + 1} 份样稿上更省，"
                          f"第二轮在第 {outcomes.index('lower') + 1} 份上更省。")
    a, b = (item['metrics']['candidate'] for item in (first, second))
    tokens = a['tokens'] - b['tokens']
    seconds = round(a['elapsed_call_seconds'] - b['elapsed_call_seconds'], 3)
    calls = a['attempted_dispatches'] - b['attempted_dispatches']
    complementary = bool(second['peer_costs'][first_id] == 'tradeoff' and first.get('cost_frontier')
                         and second.get('cost_frontier') and tokens * seconds < 0)
    changes = []
    if tokens:
        changes.append(f"{'少用' if tokens > 0 else '多用'}了 {abs(tokens):,} Token")
    if seconds:
        changes.append(f"耗时{'少' if seconds > 0 else '多'}了 {abs(seconds):.3f} 秒")
    if calls:
        changes.append(f"{'少' if calls > 0 else '多'}调用了 {abs(calls)} 次模型")
    detail = '第二轮比第一轮' + '，'.join(changes) if changes else '两轮用量、耗时和调用次数相同'
    return complementary, '这组样稿算上审核，' + detail + '。'


def complementary_rounds(first, second, first_id):
    return combination_assessment(first, second, first_id)[0]


def repeated_regression(previous, current):
    """同一冻结样稿连续两轮从通过变为退回。证据不足和双侧失败单独处理。"""
    conditions = sample_conditions(previous)
    if not conditions or sample_conditions(current) != conditions:
        return False
    def losses(payload):
        metrics = sample_metrics(payload, {'case_usage': {}})
        if not metrics:
            return set()
        return {i for i, case in enumerate(metrics['cases']) if case['change'] == 'regressed'}
    return bool(losses(previous) & losses(current))
