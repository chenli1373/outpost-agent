import pytest

from personal_ai.domain.usage import TokenUsage
from personal_ai.observability.diagnostics import package_output_diagnostic
from personal_ai.persistence.database import Store


@pytest.mark.parametrize('usage,partial,expected', [
    ({'output': 4096, 'reasoning': 4096}, False, True),
    ({'output': 4096, 'reasoning': 4000}, False, False),
    ({'output': 4096}, False, None),
    ({'output': 4096, 'reasoning': 4096}, True, None),
    ({'output': 4096, 'reasoning': 4096, 'partial_fields': ['reasoning']}, False, None),
    ({'output': 0, 'reasoning': 0}, False, False),
    (None, False, None),
])
def test_output_diagnostic_uses_reported_complete_usage_only(tmp_path, usage, partial, expected):
    store = Store(tmp_path / 'state.sqlite3')
    call = store.start_call('skill_package_revision', 1, 1, '', 'fixture', 'Skill package plan')
    store.finish_call(call, 'output_limit', 5868, 1, tokens_partial=partial,
                      token_usage=TokenUsage(**usage) if usage is not None else None)
    with store.session() as db:
        result = package_output_diagnostic(db, 1)
        frozen = package_output_diagnostic(db, 1, context_budget=[32000, 4096, 'off'])
        assert package_output_diagnostic(db, 2) is None
    assert result['call_id'] == call
    assert result['stage'] == 'Skill package plan'
    assert result['reported_output_all_reasoning'] is expected
    assert result['usage_complete'] is (expected is not None)
    assert result['frozen_pi_budget'] is None
    assert frozen['frozen_pi_budget'] == {'context_window': 32000, 'output_reserve': 4096, 'thinking_level': 'off'}
    assert '追加派发次数不会提高单次输出额度' in result['next_action']
    assert '默认开启' not in result['summary']
    assert ('全部用于推理' in result['summary']) is (expected is True)
    later = store.start_call('skill_package_revision', 1, 2, '', 'fixture', 'Skill package plan')
    with store.session() as db:
        assert package_output_diagnostic(db, 1) is None
    store.finish_call(later, 'completed', 20, 1)
    with store.session() as db:
        assert package_output_diagnostic(db, 1) is None
