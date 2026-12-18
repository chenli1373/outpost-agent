import pytest
from personal_ai.domain.session import Message
from personal_ai.persistence.database import Store
from personal_ai.runtime import RuntimeStore, ToolCall
from personal_ai.rsi.diagnosis import delivery_issue


@pytest.mark.parametrize('tool,reason,category', [
    ('read','path_outside_authorized_files','permission_required'),
    ('read','read_path_not_found','input_required'),
    ('write','path_outside_authorized_write_roots','permission_required'),
])
def test_uses_only_current_turn_and_no_unnecessary_permission(tmp_path,tool,reason,category):
    runtime=RuntimeStore(Store(tmp_path/'db'))
    task,session=runtime.create_submission('整理文件','整理文件',system_messages=lambda _: ())
    runtime.record_tool_call(task,session,ToolCall('t1',tool),status='denied',reason=reason)
    runtime.append_message(session,Message('tool','拒绝操作',name=tool,tool_call_id='t1'))
    assert delivery_issue(runtime.current_file_operations(session))['category']==category
    runtime.append_message(session,Message('user','换个话题'))
    assert delivery_issue(runtime.current_file_operations(session)) is None


def test_subsequent_success_suppresses_blanket_warning():
    calls=[dict(tool='read',status='denied',reason='path_outside_authorized_files')]
    for tool in ('write','read'):
        assert delivery_issue(calls+[dict(tool=tool,status='ok')]) is None


def test_diagnosis_retries_only_with_a_changed_proposal_or_new_evidence():
    from personal_ai.rsi.diagnosis import RevisionLoop, decision, feedback_kind
    cycle = RevisionLoop('package:1', 'candidate_failure')
    assert cycle.after_failure('a', 'x')['route'] == 'continue'
    assert cycle.after_failure('b', 'x')['route'] == 'continue'
    assert cycle.after_failure('a', 'x')['route'] == 'keep_original'
    assert cycle.after_failure('a', 'y')['route'] == 'continue'
    assert decision('runtime:1', 'external_condition', 'skill')['route'] == 'wait'
    assert feedback_kind('这次只列结论') == 'temporary'
    assert feedback_kind('以后先写结论') == 'preference'
    assert feedback_kind('每次都漏掉附件') == 'investigate'
