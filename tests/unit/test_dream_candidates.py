import pytest
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.persistence.repositories import work_dreams as d
from personal_ai.interfaces.http.api import WorkLink
from personal_ai.personalization.memory import Memory
from personal_ai.runtime import RuntimeStore

@pytest.mark.parametrize('action',['dream_private','dream_undo','dream_off','handoff'])
def test_frozen_candidate_cleanup(tmp_path,action):
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store); mem=Memory(store)
    def manage(change='dream_status',confirmation=''):
        return d.manage(chat,change,'test','test',confirmation)
    for name in ['甲','乙','丙']:
        chat.work_action('start',text=name)
        chat.user_activity(content='最有用的是先列清单。有效的做法：先写结论。' if name!='丙' else '不适合的做法是先列清单。')
        task,session=runtime.create_submission(name,'要求',system_messages=lambda _: [],record_input=chat.link_input(WorkLink(**chat.work_link())),project_directory='/a')
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
    store.set_automatic_daily_limit(2)
    manage('dream_on',manage()['confirmation']);manage('dream_retry')
    job=d.next_batch(chat)
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE');d.claim(db,job,'claimed')
    job=dict(job,stamp='claimed');keys=d.pending_methods(store,job)
    assert len(keys)==2 and all(len(k)==64 for k in keys)
    d.save(store,job,[],dispatched=True,suggestions=keys)
    chat=ProactiveChatRecords(store)
    current=manage()['queue'][0]
    assert current['candidate_count']==2 and current['conflict_count']==1 and not mem.list()
    if action=='handoff':
        owner=chat.active_session_id()
        with store.session() as db:last=db.execute('SELECT max(id) FROM daily_chat_messages').fetchone()[0]
        chat.work_action('continue',source=owner,last=last);chat.work_action('focus',text='丙')
        assert manage()['queue'][0]['candidate_count']==2
        with store.session() as db:d.exclude(db,owner)
    else:
        manage(action)
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM work_practice_candidates').fetchone()[0]==0
