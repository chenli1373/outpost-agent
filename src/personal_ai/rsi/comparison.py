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
    return summary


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
    if checks == 'failed' or metrics['candidate']['rejected']:
        return 'failed'
    if checks not in ('passed', 'not_applicable') or any(case['change'] == 'unknown' for case in metrics['cases']):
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
        for field in ('peer_costs', 'cost_frontier', 'sample_choice'):
            result.pop(field, None)
        if 'metrics' not in result:
            continue
        choice = result['sample_choice'] = sample_choice(result)
        if not conditions.get(number) and choice not in ('failed', 'unknown'):
            result['sample_choice'] = 'unverified_conditions'
        elif choice not in ('failed', 'unknown', 'incomplete_cost'):
            eligible[number] = result['metrics']['candidate']
    for number, costs in eligible.items():
        peers = {other: cost_relation(values, costs) for other, values in eligible.items()
                 if other != number and conditions[number] == conditions[other]}
        if peers:
            results[number]['peer_costs'] = peers
            results[number]['cost_frontier'] = 'higher' not in peers.values()
