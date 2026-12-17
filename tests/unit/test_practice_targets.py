import pytest
from hashlib import sha256
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.rsi.practices import targets, require_practice
from personal_ai.skills.library import SkillLibrary
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.persistence.repositories import work_dreams
from personal_ai.interfaces.http.api import WorkLink
from personal_ai.runtime import RuntimeStore


def test_skill_target_requires_two_receipts_and_preserves_scope(tmp_path):
    store = Store(tmp_path/'db')
    SkillLibrary(store)
    chat = ProactiveChatRecords(store)
    runtime = RuntimeStore(store)
    project = sha256(b'/a').hexdigest()
    with store.session() as db:
        db.execute("INSERT INTO skill_library(id,alias,category,source_kind,source_locator) VALUES ('x','简报','personal','local','x')")
        db.execute("INSERT INTO skill_versions(id,markdown,scope) VALUES ('v','x',?)", (str(tmp_path),))
        db.execute("INSERT INTO skill_installations(version,skill_id,digest,source,status) VALUES ('v','x','d','{}','verified')")
        db.execute("INSERT INTO skill_acceptance_rules(version,content,digest,source_path) VALUES ('v','x','d','local')")
    def add(title, feedback):
        chat.work_action('start', text=title)
        chat.user_activity(content=feedback)
        task, session = runtime.create_submission(title, '要求', system_messages=lambda _: [],
            record_input=chat.link_input(WorkLink(**chat.work_link())), project_directory='/a')
        artifact = runtime.complete_reply(task, session, '成果', turn_detail={})
        runtime.accept_artifact(task, artifact['id'])
        with store.session() as db:
            db.execute("UPDATE runtime_tasks SET skill_scope='installed',skill_version='v',project_digest=? WHERE id=?",(project,task))
            db.execute("INSERT INTO runtime_model_calls(task_id,session_id,turn,status,started_at) VALUES (?,?,1,'completed',CURRENT_TIMESTAMP)",(task,session))
        return task, artifact['id']
    add('甲','最有用的是先列清单。')
    assert not chat.work_patterns()
    task, artifact = add('乙','有效的做法：先列清单。')
    group, = chat.work_patterns()
    with store.session() as db:
        args = [db, project, group['revision'], task, artifact, 'v', '先列清单']
        assert len(list(targets(db, project, group))) == 2
        require_practice(*args)
        for index, value in [(1,'other'), (2,'0'*64), (3,1), (4,1), (5,'other')]:
            changed = args.copy()
            changed[index] = value
            with pytest.raises(StateConflict):
                require_practice(*changed)
        db.execute("UPDATE skill_library SET category='external'")
        assert not list(targets(db,project,group))
        db.execute("UPDATE skill_library SET category='personal'")
    add('丙','不适合的做法是先列清单。')
    now, = chat.work_patterns()
    with store.session() as db:
        args[0] = db
        with pytest.raises(StateConflict):
            require_practice(*args)
        args[2] = now['revision']
        with pytest.raises(StateConflict,match='反例'):
            require_practice(*args)
        args[-1] = '有多个步骤时先列清单'
        require_practice(*args)
    work_dreams.manage(chat, 'dream_private', 'test', 'test', None)
    with store.session() as db, pytest.raises(StateConflict):
        require_practice(db, *args[1:])
