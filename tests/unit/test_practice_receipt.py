import json
import pytest
from personal_ai.persistence.database import StateConflict,Store
from personal_ai.skills.library import SkillLibrary
from personal_ai.skills.package_revision import PackageCandidates
from personal_ai.interfaces.http.api import WorkLink
from personal_ai.runtime import RuntimeStore
from personal_ai.personalization.memory import Memory
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.persistence.repositories.work_dreams import _unreviewed
from personal_ai.domain.session import Message

@pytest.mark.parametrize('automatic', [True,False])
def test_skill_receipt_handoff_and_recheck(tmp_path,automatic):
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store); memory=Memory(store)
    library=SkillLibrary(store); candidates=PackageCandidates(library)
    folder=tmp_path/'guide';folder.mkdir();(folder/'SKILL.md').write_text('# 讲解\n分段讲解。')
    rule=tmp_path/'rules.md';rule.write_text('符合原文。')
    version=library.install_local(folder,personal=True)['version']
    item=library.attach_acceptance_rules(version,rule)
    project=str(tmp_path); library.bind(project,version)
    catalog=library.model_catalog(project)
    identity={k:next(iter(catalog.values()))[k] for k in ('version','digest','rules_digest')}
    def add(name):
        chat.work_action('start',text=name)
        chat.user_activity(content='最有用的是先列清单。')
        opts=dict(skill_catalog=catalog) if automatic else dict(skill_version=version,skill_scope='installed',skill_trial=dict(identity,criteria='符合原文'))
        task,session=runtime.create_submission(name,name,system_messages=lambda _: [],record_input=chat.link_input(WorkLink(**chat.work_link())),project_directory=project,project_key=project,mode='interactive',**opts)
        call=runtime.start_model_call(task,session,1)
        if automatic:
            runtime.append_message(session,Message('tool',json.dumps({'status':'ok','skill':identity}),'skill','skill-call'))
        artifact=runtime.finish_model_call(call,status='completed',final_text='成果')
        runtime.accept_artifact(task,artifact['id'])
        return task,artifact['id']
    add('甲')
    first=chat.active_session_id()
    with store.session() as db:last=db.execute('SELECT max(id) FROM daily_chat_messages').fetchone()[0]
    chat.work_action('continue',source=first,last=last)
    chat.user_activity(content='不适合的做法是先列清单。')
    chat.change_session('open',first)
    task,aid=add('乙')
    group,=chat.work_patterns()
    args=dict(project_key=project,task_id=task,artifact_id=aid,feedback=group['method'],editable_paths=['SKILL.md'],method_revision=group['revision'])
    def pending():
        link=chat.work_link()
        with store.session() as db:return _unreviewed(db,link['owner'],link['number'])
    assert pending()
    number=candidates.prepare(runtime,**args)
    assert candidates.prepare(runtime,**args)==number and not pending()
    assert chat.work_pattern_report(inbox='inbox')['items'][0]['suggestion']=={'id':number,'state':'unpublished'}
    with pytest.raises(StateConflict,match='已提交'):
        candidates.prepare(runtime,**dict(args,feedback='先分组'))
    with store.session() as db:
        assert db.execute('select count(*) from skill_package_candidates').fetchone()[0]==1
        assert db.execute('select superseded_by from skill_package_revision_lineage').fetchone()[0] is None
    from personal_ai.rsi.practices import confirm_source, pending_source
    from hashlib import sha256
    digest=sha256(project.encode()).hexdigest()
    with store.session() as db:
        db.execute('DELETE FROM skill_practice_sources')
        assert pending_source(db,digest,group)['id']==number
    with pytest.raises(StateConflict, match='核对旧建议来源'):
        candidates.prepare(runtime,**args)
    with pytest.raises(StateConflict, match='已暂停使用'):
        candidates.baseline(number)
    with pytest.raises(StateConflict):confirm_source(store,digest,group['revision'],number+1)
    assert confirm_source(store,digest,group['revision'],number)=={'id':number}
    with pytest.raises(StateConflict):confirm_source(store,digest,group['revision'],number)
    assert candidates.baseline(number)['id'] == number
    add('丙');assert not pending()
    assert candidates.baseline(number)['id'] == number
    owner=chat.active_session_id()
    with store.session() as db:last=db.execute('SELECT max(id) FROM daily_chat_messages').fetchone()[0]
    chat.work_action('continue',source=owner,last=last);chat.work_action('focus',text='乙')
    assert chat.work_patterns()[0]['revision']!=group['revision'] and not pending()
    with pytest.raises(StateConflict,match='已变化'):candidates.prepare(runtime,**args)
    assert candidates.baseline(number)['id'] == number
    followup = dict(args, method_revision=None, feedback='保留原始顺序')
    second = candidates.prepare(runtime,**followup)
    assert candidates.baseline(second)['inputs']['feedback_history'] == ['先列清单','保留原始顺序']
    chat.user_activity(content='不适合的做法是先列清单。')
    child=chat.active_session_id()
    chat.change_session('open',owner)
    with pytest.raises(StateConflict,match='已暂停使用'):
        PackageCandidates(library).baseline(second)
    chat.change_session('open',child)
    reopened = PackageCandidates(library)
    assert 'practice_notice' in reopened.status(second)
    with pytest.raises(StateConflict,match='已暂停使用'):
        reopened.baseline(second)
    with pytest.raises(StateConflict,match='已暂停使用'):
        reopened.authorize_execution(second,None,3)
    third = reopened.prepare(runtime,**dict(followup,feedback='用短句'))
    assert reopened.baseline(third)['inputs']['feedback_history'] == ['保留原始顺序','用短句']
    assert reopened.revision_cycle(third)['root'] == number
    assert pending() and not memory.list()
    assert 'suggestion' not in chat.work_pattern_report(inbox='inbox')['items'][0]
    group,=chat.work_patterns()
    mid=memory.accept_method('inbox',project,group['revision'],'多步骤时先列清单')
    assert chat.work_pattern_report(inbox='inbox')['items'][0]['preference']=={'id':mid,'status':'confirmed'}
    assert 'preference' not in chat.work_pattern_report(inbox='other')['items'][0]
    memory.disable(mid)
    assert chat.work_pattern_report(inbox='inbox')['items'][0]['preference']['status']=='disabled'
    from personal_ai.persistence.repositories.work_dreams import exclude
    with store.session() as db:exclude(db,chat.active_session_id())
    assert chat.work_pattern_report(inbox='inbox')=={'items':[],'reason':'private'}
