from personal_ai.interfaces.http.api import WorkLink
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.personalization.memory import Memory
from personal_ai.runtime import RuntimeStore


def test_visible_accepted_preferences(tmp_path):
    store = Store(tmp_path/'db')
    chat, memory, runtime = ProactiveChatRecords(store), Memory(store), RuntimeStore(store)
    def add(name, ids=(), *, scope='inbox', project='/a', accept=True, linked=True, chars=20):
        if linked:
            chat.work_action('start',text=name)
            if not ids:
                chat.user_activity(content='最有用的是先列清单。')
        callback = chat.link_input(WorkLink(**chat.work_link())) if linked else None
        task,session = runtime.create_submission(name,name,system_messages=lambda _: [],record_input=callback,
            project_directory=project,project_key=project,observation_scope=scope,preference_ids=ids,memory_chars_used=chars)
        call = runtime.start_model_call(task,session,1)
        artifact = runtime.finish_model_call(call,status='completed',final_text='成果')
        if accept:
            runtime.accept_artifact(task,artifact['id'])
        return dict(task=task,artifact=artifact['id'])
    def preference():
        return chat.work_pattern_report(inbox='inbox')['items'][0]['preference']
    add('甲');add('乙')
    group, = chat.work_patterns()
    mid = memory.accept_method('inbox','/a',group['revision'],None)
    assert 'latest' not in preference()
    first = add('丙',[mid])
    assert preference()['latest']==first
    add('外部',[mid],project='/b')
    add('不同来源',[mid],scope='other')
    add('未带入',[mid],chars=0)
    add('未关联',[mid],linked=False)
    assert preference()['latest']==first
    pending = add('丁',[mid],accept=False)
    chat.work_action('focus',text='丙')
    assert preference()['latest']==first
    runtime.accept_artifact(pending['task'],pending['artifact'])
    assert preference()['latest']==pending
    with store.session() as db:
        msg = db.execute('select receipt from daily_work_tasks where task=?',(pending['task'],)).fetchone()[0]
    chat.work_action('remove',number=msg)
    assert preference()['latest']==first
    memory.disable(mid)
    assert preference()==dict(id=mid,status='disabled')
