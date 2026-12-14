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
