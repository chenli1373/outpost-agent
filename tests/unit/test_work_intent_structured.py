from personal_ai.application.work_intent import _decision


def test_structured_model_decision_is_constrained_to_candidates():
    candidates = [{'number': 1}, {'number': 2}]
    result = _decision('{"action":"focus","object_id":2,"missing":[],"confidence":"high","reason":"名称和上下文一致"}', candidates)
    assert result['object_id'] == 2 and result['action'] == 'focus'
    invalid = _decision('{"action":"focus","object_id":99}', candidates)
    assert invalid['action'] == 'ambiguous' and invalid['object_id'] is None
