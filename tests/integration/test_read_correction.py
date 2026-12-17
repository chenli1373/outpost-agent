import pytest
from personal_ai.domain.session import Message
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.runtime import RuntimeStore, ToolCall
from personal_ai.interfaces.cli.chat import _followup_options

@pytest.mark.parametrize('reason',['read_path_not_found','read_target_is_directory','read_path_unresolvable','read_target_not_regular_file','path_outside_authorized_files','project_trust_revoked'])
def test_correct_in_session(tmp_path,reason):
    runtime=RuntimeStore(Store(tmp_path/'runtime.sqlite3'))
    task=runtime.create_task('整理',model_call_limit=3)
    session=runtime.create_session(task)
    runtime.append_message(session,Message('user','请整理'))
    runtime.finish(task,session,'failed',reason=reason)
    eligible=reason.startswith('read_')
    assert (_followup_options(dict(mode='interactive',status='failed',attempts=[dict(reason=reason)])) is None)==eligible
    assert runtime.append_followup(task,'正确文件叫清单.txt',max_turns=3)==(session if eligible else None)
