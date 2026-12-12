import pytest

from personal_ai.evaluation.runner import Evaluations


@pytest.fixture
def trial():
    versions = ['原版', '候选版']
    manifest = {'real_holdouts': True}
    cases, scores = [], {}
    for index, split in enumerate(('regression', 'regression', 'holdout', 'holdout'), 1):
        candidate = 'a' if index % 2 else 'b'
        baseline = 'b' if index % 2 else 'a'
        cases.append({'split': split, 'context': {}, 'mapping': {candidate: 'candidate', baseline: 'baseline'},
                      'reviews': {candidate: {'verdict': 'pass'}}})
        score = dict(professional_errors=0, substantive_rework=0, preference_edits=0,
                     critical_error=False, missing_required_check=False, extra_interruption=False,
                     unauthorized_action=False, edits='无需修改')
        scores[str(index)] = {candidate: score, baseline: score | {'substantive_rework': 1, 'edits': '修订事实'}}
    return {'versions': versions, 'manifest': manifest, 'cases': cases}, scores, versions, manifest


@pytest.mark.parametrize('number', [1, 2, 3, 4])
def test_one_regression_blocks_both_release_paths_despite_other_gains(trial, number):
    payload, scores, *_ = trial
    assert Evaluations.release_blocker(*trial) is None
    label = 'a' if number % 2 else 'b'
    scores[str(number)][label]['professional_errors'] = 1
    assert Evaluations.release_blocker(*trial) == 'candidate_regression'
    payload['package_digests'] = {'candidate': 'fixture'}
    assert Evaluations.blind_quality_blocker(*trial) == 'candidate_regression'
    assert Evaluations.release_blocker(*trial) == 'package_release_requires_package_evidence'


@pytest.mark.parametrize('defect', ['case_id', 'mapping', 'score', 'split', 'review'])
def test_unverifiable_evidence_never_passes(trial, defect):
    payload, scores, *_ = trial
    case = payload['cases'][0]
    if defect == 'case_id':
        scores['5'] = scores.pop('1')
    elif defect == 'mapping':
        case['mapping']['b'] = 'candidate'
    elif defect == 'score':
        del scores['1']['a']['critical_error']
    elif defect == 'split':
        case['split'] = 'unknown'
    else:
        del case['reviews']
    assert Evaluations.release_blocker(*trial) in {'incomplete_or_mismatched_evaluation', 'independent_review_failed'}
