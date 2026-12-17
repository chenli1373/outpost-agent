import pytest
from personal_ai.interfaces.http.api import WorkLink
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.runtime import RuntimeStore
from personal_ai.interfaces.cli.handoff import handoff_intent, handle_handoff


def test_links(tmp_path):
    store = Store(tmp_path/'db')
    chat = ProactiveChatRecords(store)
    runtime = RuntimeStore(store)
    chat.user_activity(content='新工作：展会安排')
    reply = chat.complete(chat.reserve(source='reply'), '交办', work_route=True)
    callback = chat.link_input(WorkLink(**chat.work_link(reply)))
    task, session = runtime.create_submission('展会', '排期', system_messages=lambda _: [], record_input=callback,
        reference_entries=[('/private/行程.csv', None)])
    with pytest.raises(StateConflict):
        runtime.create_submission('展会','排期', system_messages=lambda _: [], record_input=callback)
    with store.session() as db:
        assert db.execute('select count(*) from runtime_tasks').fetchone()[0]==1
    for i in range(2):
        item = runtime.record_artifact(task, session, kind='runtime_file', format='text/plain', content_ref=f'test{i}')
        runtime.record_project_archive(task, item['id'], '/outputs/日程.txt')
    chat.work_action('continue', source=chat.active_session_id(), last=reply)
    rows = chat.work_outputs()
    assert len(rows)==1 and rows[0]['inputs'][0]['names']==['行程.csv'] and 'private' not in str(rows)
    shown=[]
    for prompt in ['刚才做的文件在哪？','这次用了哪些材料？','这项工作做得怎么样了？','查看工作成果']:
        handle_handoff(lambda _: {'tasks': rows}, handoff_intent(prompt), display=shown.append, choose=None, confirm=None)
    assert '日程.txt' in str(shown) and '行程.csv' in str(shown)
    link = WorkLink(**chat.work_link())
    chat.user_activity(content='新工作：假期')
    assert not chat.work_outputs()
    with pytest.raises(StateConflict):
        runtime.create_submission('过期','误交办', system_messages=lambda _: [], record_input=chat.link_input(link))
    other, _ = runtime.create_submission('假期','旅行', system_messages=lambda _: [], record_input=chat.link_input(WorkLink(**chat.work_link())))
    assert [t['id'] for t in chat.work_outputs()]==[other]
    chat.work_action('focus', number=link.number)
    assert chat.work_outputs()==rows
    chat.work_action('remove', number=reply)
    assert not chat.work_outputs()


def test_first_direct_submission(tmp_path):
    store = Store(tmp_path/'db')
    chat = ProactiveChatRecords(store)
    runtime = RuntimeStore(store)
    callback = chat.link_input(WorkLink(**chat.work_link()))
    task, session = runtime.create_submission('任务', '排期', system_messages=lambda _: [], record_input=callback)
    assert chat.work_outputs()[0]['id'] == task
    assert chat.work_action('overview')['works'][0]['state']=='当前'
    with pytest.raises(StateConflict):
        runtime.create_submission('任务','重复', system_messages=lambda _: [],record_input=callback)


def test_draft_scope_and_revision(tmp_path):
    from personal_ai.domain.work_versions import version_request
    from personal_ai.interfaces.cli.handoff import select_version
    chat = ProactiveChatRecords(Store(tmp_path/'db'))
    chat.user_activity(content='新工作：写作')
    for title in ['甲','乙','丙']:
        chat.user_activity(content='写一篇随笔')
        last = chat.complete(chat.reserve(source='reply'), title+'\n'+'长文'*300)
    chat.work_action('continue', source=chat.active_session_id(), last=last)
    viewed, shown = {}, []
    def api(path):
        return chat.work_results() if path.endswith('outputs') else chat.work_draft(int(path.split('/')[-1]))
    def select(text):
        return select_version(api,version_request(text),viewed=viewed,display=shown.append,choose=lambda *_:1)
    select('看看初稿')
    assert '乙' in shown[0] and shown[0].count('长文')>=300
    shown.clear(); select('看看另外两份')
    assert len(shown)==2 and '乙' not in str(shown)
    base=select('帮我润色一下第一版')
    chat.user_activity(content='帮我润色一下第一版')
    last=chat.complete(chat.reserve(source='reply'), '修订', draft_base=base)
    assert chat.work_draft(last)['version']==2 and chat.work_draft(last)['base']==base
    chat.work_action('remove', number=base)
    with pytest.raises(StateConflict):chat.work_draft(base)
    chat.work_action('start',text='其他工作')
    assert not chat.work_results()['drafts']
    with pytest.raises(StateConflict):chat.work_draft(last)
