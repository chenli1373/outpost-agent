from pathlib import Path
import sqlite3
import pytest
from personal_ai.persistence.database import Store, database_connection, connection_settings
from personal_ai.observability.diagnostics import doctor, backup, restore
from personal_ai.personalization.memory import Memory
from personal_ai.skills.registry import SkillVersions
from personal_ai.evaluation import Evaluations


def test_settings_and_busy(tmp_path):
    store = Store(tmp_path / 'tickets.sqlite3')
    with database_connection(store.path, readonly=True) as db:
        settings = connection_settings(db)
        assert settings['query_only'] == settings['foreign_keys'] == 1
        assert settings['busy_timeout'] == 2000
        with pytest.raises(sqlite3.OperationalError):
            db.execute('delete from tickets')
    with store.session() as writer:
        assert connection_settings(writer)['busy_timeout'] == 5000
        writer.execute('BEGIN EXCLUSIVE')
        assert doctor(tmp_path)['confirmed']['database']['status'] == 'busy'


def test_invalid_keeps_original(tmp_path):
    path = tmp_path / 'tickets.sqlite3'
    path.write_bytes(b'bad data' * 1024)
    assert doctor(tmp_path)['confirmed']['database']['status'] == 'invalid'
    assert path.read_bytes() == b'bad data' * 1024


def test_restore_requires_reauthorizing_dreaming(tmp_path):
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    store = Store(state / 'tickets.sqlite3')
    Memory(store)
    SkillVersions(store)
    Evaluations(store)
    (state / 'service.lock').touch(mode=0o600)
    archive, target = tmp_path / 'backup', tmp_path / 'restored'
    with store.session() as db:
        db.execute('create table daily_dream_policy(owner integer primary key, identity text not null, idle integer not null)')
        db.execute("insert into daily_dream_policy values(1,'model',300)")
    backup(state, archive)
    assert restore(archive, target)['dreaming'] == 'off'
    with sqlite3.connect(target / 'tickets.sqlite3') as db:
        assert db.execute('select * from daily_dream_policy').fetchall() == []


def test_history_order_and_title(tmp_path):
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    records = ProactiveChatRecords(Store(tmp_path/'db'))
    with records.store.session() as db:
        db.executemany('insert into daily_chat_sessions(id,archived) values(?,?)', [(1,0),(2,0),(3,1),(4,0)])
        db.execute('update proactive_chat_state set session_id=1')
        db.executemany("insert into daily_chat_messages(session_id,role,content,source,created_at) values(?,?,?,'reply',?)",
                       [(1,'assistant','开场','03'),(1,'user','第一条','01'),(1,'user','后来','02'),
                        (2,'assistant','通知','02'),(3,'user','旧记录','04')])
    assert records.current_session_title() == '第一条'
    assert records.sessions() == [dict(id=1,title='第一条',updated_at='03'),dict(id=2,title='通知',updated_at='02')]
    assert records.sessions(archived=True)==[dict(id=3,title='旧记录',updated_at='04')]


@pytest.mark.parametrize('missing',[False,True])
def test_manifest_detects_missing_or_changed_page(tmp_path,missing):
    from personal_ai.persistence.database import StateConflict
    state=tmp_path/'state';state.mkdir(mode=0o700)
    store=Store(state/'tickets.sqlite3');Memory(store);SkillVersions(store);Evaluations(store)
    (state/'service.lock').touch()
    page=Path('wiki/0000000000000000/sample/00000001.md')
    (state/page).parent.mkdir(parents=True)
    (state/page).write_text('# Title\n<!-- {"slug":"sample","version":1} -->\nOriginal')
    archive=tmp_path/'backup';target=tmp_path/'target'
    backup(state,archive)
    if missing:
        (archive/page).unlink()
    else:
        (archive/page).write_text((state/page).read_text()+' changed')
    with pytest.raises(StateConflict,match='备份文件缺失'):
        restore(archive,target)
    assert not target.exists() and archive.exists()


def test_migration_contract_is_stable_and_explicit(tmp_path):
    from personal_ai.persistence.migration import migration_contract, schema_snapshot
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    store = Store(tmp_path/'db')
    with store.session() as db:
        assert 'memories' in migration_contract(db)['issues']
    Memory(store)
    ProactiveChatRecords(store)
    with store.session() as db:
        contract = migration_contract(db)
        assert contract['status'] == 'source_checks_passed'
        assert contract['postgresql_instance_tested'] is False
        assert any(i['name']=='active_memory_key' and i['unique'] and i['partial'] for i in schema_snapshot(db)['indexes'])
        db.execute("insert into daily_chat_messages(role,source,content,created_at) values('assistant','reply','x','2026')")
        db.execute("insert into daily_memory_recall values(1,1,1,'bad',3,NULL)")
        damaged = migration_contract(db)
        assert damaged['schema_digest'] == contract['schema_digest']
        assert 'memory_ids' in damaged['issues']['daily_memory_recall'][0]
        db.execute('alter table daily_memory_recall drop column diagnostics')
        db.execute('drop table daily_learning_exclusions')
        db.execute('create table daily_learning_exclusions(owner integer primary key)')
        changed = migration_contract(db)
        assert changed['schema_digest'] != contract['schema_digest']
        assert 'daily_learning_exclusions' in changed['issues']
        assert '缺少字段 diagnostics' in changed['issues']['daily_memory_recall']


def test_killed_backup_cannot_be_restored_as_legacy(tmp_path):
    import os, signal, multiprocessing
    from personal_ai.observability import diagnostics
    from personal_ai.persistence.database import StateConflict
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    store = Store(state/'tickets.sqlite3')
    Memory(store); SkillVersions(store); Evaluations(store)
    (state/'service.lock').touch()
    archive = tmp_path/'backup'
    def interrupted():
        diagnostics.backup_files = lambda path: os.kill(os.getpid(),signal.SIGKILL)
        backup(state,archive)
    child = multiprocessing.get_context('fork').Process(target=interrupted)
    child.start(); child.join(10)
    assert child.exitcode == -signal.SIGKILL and (archive/'tickets.sqlite3').exists()
    with pytest.raises(StateConflict,match='尚未完成'):
        restore(archive,tmp_path/'target')
    assert not (tmp_path/'target').exists()


def test_backup_does_not_restore_wechat_access(tmp_path):
    from types import SimpleNamespace
    from personal_ai.interfaces.wechat import WeChatConnector
    from personal_ai.runtime import RuntimeStore
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    store = Store(state / 'tickets.sqlite3')
    Memory(store); SkillVersions(store); Evaluations(store)
    runtime=RuntimeStore(store)
    connector=WeChatConnector(SimpleNamespace(runtime=runtime),None)
    generation=connector.bind('fake_chat','fake_account')
    task, session=runtime.create_submission('example','example',system_messages=lambda _: [])
    with store.session() as db:
        db.execute('UPDATE wechat_private_binding SET daily_session_id=4')
        db.execute("INSERT INTO wechat_private_inputs(generation,source_id,selection,text,context_token,status) VALUES (?,'test','main','example','fake','queued')",(generation,))
        db.executemany("INSERT INTO runtime_input_queue(task_id,session_id,source,request_id) VALUES (?,?,'external',?)",[(task,session,'wechat:1'),(task,session,'other:1')])
    connector.set_memory_access('combined',epoch=generation,identity='fake_model')
    (state/'service.lock').touch(mode=0o600)
    archive, target = tmp_path/'backup', tmp_path/'restored'
    backup(state,archive)
    result=restore(archive,target)
    assert connector.binding()['memory_mode']=='combined'
    with sqlite3.connect(target/'tickets.sqlite3') as db:
        assert db.execute('select active,daily_session_id,memory_mode,memory_identity,memory_epoch from wechat_private_binding').fetchone()==(0,None,None,None,None)
        assert db.execute('select request_id from runtime_input_queue').fetchall()==[('other:1',)]
    assert '微信' in result['memory_notice']


def test_backup_receipt_and_recovery_history(tmp_path):
    from personal_ai.interfaces.cli.memory import storage_fields
    from personal_ai.application.memory_dialogue import intent
    state = tmp_path / 'state'; state.mkdir(mode=0o700)
    store = Store(state / 'tickets.sqlite3')
    Memory(store); SkillVersions(store); Evaluations(store)
    (state/'service.lock').touch(mode=0o600)
    def report(where):
        return doctor(where)['confirmed']['database']
    for question in ('最近备份成功了吗？','能恢复到什么时候？','还剩多少空间？'):
        assert intent(question)==('storage','','')
    assert not intent('帮我恢复备份')
    assert '暂无成功记录' in str(storage_fields(report(state)))
    archive=tmp_path/'backup'; target=tmp_path/'target'
    backup(state,archive)
    receipt=report(state)['last_backup']
    assert receipt['size_bytes'] > 0 and str(archive) not in str(receipt)
    with pytest.raises(FileExistsError):backup(state,archive)
    assert report(state)['last_backup']==receipt
    failed=report(state)
    assert failed['last_backup_failure']['reason']=='exists'
    assert str(archive) not in str(failed['last_backup_failure'])
    assert '换个新文件夹名' in str(storage_fields(failed))
    assert intent('备份失败了怎么办？')==('storage','','')
    retry=tmp_path/'retry'
    backup(state,retry)
    assert 'last_backup_failure' not in report(state)
    restore(retry,tmp_path/'retried')
    assert 'last_backup_failure' not in report(tmp_path/'retried')
    restore(archive,target)
    recovered=report(target)
    assert 'last_backup' not in recovered
    assert recovered['last_restore']['created_at']==receipt['created_at']
    assert '恢复检查通过' in str(storage_fields(recovered))


def test_storage_details_are_local_and_optional(tmp_path):
    from personal_ai.interfaces.cli.memory import storage_fields
    from personal_ai.application.memory_dialogue import intent
    from personal_ai.observability.diagnostics import _directory_size
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store); SkillVersions(store); Evaluations(store)
    images = tmp_path / 'wechat' / 'images'
    images.mkdir(parents=True)
    (images / 'sample').write_bytes(bytes(2048))
    (images / 'link').symlink_to(tmp_path)
    (images / 'duplicate').hardlink_to(images / 'sample')
    (tmp_path / 'script-environments').symlink_to(tmp_path)
    assert _directory_size(tmp_path, 'wechat', 'images', limit=1) is None
    assert 'storage' not in doctor(tmp_path)['confirmed']['database']
    report = doctor(tmp_path, storage=True)['confirmed']['database']
    details = report['storage']
    assert details['wechat_image_bytes'] == 2048 and details['wiki_bytes'] == 0
    assert details['script_cache_bytes'] is None
    assert 0 < details['index_bytes'] < report['size_bytes']
    assert dict(storage_fields(report))['微信图片附件'] == '2.0 KB'
    for question in ('占了多少空间？','缓存占用多少空间？','微信图片占多大空间？'):
        assert intent(question) == ('storage','','')
    assert not intent('帮我清理缓存')


def test_memory_upgrade_rolls_back_after_process_exit(tmp_path):
    import os, multiprocessing
    from personal_ai.persistence import memory_schema
    store = Store(tmp_path/'db')
    with store.session() as db:
        db.executescript(memory_schema._BASELINE)
        db.execute("INSERT INTO memories(id,key,value,scope,kind,status) VALUES(5,'a','b','local','user','confirmed')")
    def interrupted():
        with store.session() as db:
            db.set_trace_callback(lambda sql: os._exit(47) if 'ADD COLUMN recorded_at' in sql else None)
            memory_schema.initialize_memory_schema(db)
    process=multiprocessing.get_context('fork').Process(target=interrupted)
    process.start();process.join(5)
    assert process.exitcode==47
    with store.session() as db:
        assert memory_schema.memory_version(db)==0
        assert 'source_batch' not in {r['name'] for r in db.execute('pragma table_info(memories)')}
    Memory(store);Memory(store)
    with store.session() as db:
        assert memory_schema.memory_version(db)==3
        assert tuple(db.execute('select id,value,recorded_at from memories').fetchone())==(5,'b',None)
        assert [r[0] for r in db.execute('select result from memory_schema_versions order by version')]==['adopted','applied','applied']
        db.execute("UPDATE memory_schema_versions SET checksum='wrong' WHERE version=2")
    with pytest.raises(memory_schema.StateConflict,match='升级记录不匹配'):
        Memory(store)


def test_schema_drift_and_future_version_are_not_silently_accepted(tmp_path):
    from personal_ai.persistence.migration import migration_contract
    from personal_ai.persistence.database import StateConflict
    store = Store(tmp_path/'db')
    Memory(store)
    with store.session() as db:
        db.execute('DROP TRIGGER end_memory_override')
        assert 'memory_schema_versions' in migration_contract(db)['issues']
    with pytest.raises(StateConflict,match='结构与版本'):
        Memory(store)
    with store.session() as db:
        db.execute("INSERT INTO memory_schema_versions(version,checksum,result) VALUES(4,'future','applied')")
    with pytest.raises(StateConflict,match='更新版本'):
        Memory(store)


def test_automatic_snapshots_preserve_manual_and_modified_copies(tmp_path):
    from datetime import date, timedelta
    from personal_ai.observability import automatic_backup as auto
    from personal_ai.application.memory_dialogue import intent
    state = tmp_path/'state'; state.mkdir(mode=0o700)
    store = Store(state/'tickets.sqlite3'); Memory(store); SkillVersions(store); Evaluations(store)
    assert auto.run_due(state)=='off'
    for request in ('帮我每天自动备份','开启自动备份','请每天备份我的记忆'):
        assert intent(request)==('backup_on','','')
    assert intent('别再自动备份了')==('backup_off','','')
    assert not intent('怎么开启自动备份')
    auto.configure(state,True)
    first=date(2026,1,5)
    assert auto.run_due(state,first)=='saved'
    assert auto.run_due(state,first)=='current'
    root=state/'automatic-backups'; initial=next(root.iterdir())
    (root/'manual').mkdir(); (initial/'my-notes').write_text('keep')
    for i in range(1,16):
        assert auto.run_due(state,first+timedelta(days=i))=='saved'
    assert (initial/'my-notes').read_text()=='keep'
    assert (root/'manual').is_dir()
    assert len(list(root.iterdir())) < 15
    last=next(root.glob('2026-01-20-*'))
    restore(last,tmp_path/'restored')
    assert auto.run_due(tmp_path/'restored')=='off'
    auto.configure(state,False)
    assert auto.run_due(state,date(2026,1,21))=='off'
    assert last.exists()


def test_automatic_snapshot_concurrent_change_and_space(tmp_path,monkeypatch):
    from personal_ai.observability import automatic_backup as auto
    state=tmp_path/'state';state.mkdir(mode=0o700)
    store=Store(state/'tickets.sqlite3');Memory(store);SkillVersions(store);Evaluations(store)
    auto.configure(state,True)
    original=auto.write_snapshot
    def modified(state,destination,**options):
        result=original(state,destination,**options)
        with store.session() as db:
            db.execute("INSERT INTO settings VALUES ('test','new')")
        return result
    monkeypatch.setattr(auto,'write_snapshot',modified)
    assert auto.run_due(state)=='retry'
    assert not list((state/'automatic-backups').iterdir())
    monkeypatch.setattr(auto,'write_snapshot',original)
    from types import SimpleNamespace
    with monkeypatch.context() as m:
        m.setattr(auto.shutil,'disk_usage',lambda _:SimpleNamespace(free=0))
        assert auto.run_due(state)=='failed'
    assert doctor(state)['confirmed']['database']['last_backup_failure']['reason']=='full'
    assert auto.run_due(state)=='saved'
    assert 'last_backup_failure' not in doctor(state)['confirmed']['database']


def test_automatic_backup_disabled_during_snapshot(tmp_path,monkeypatch):
    from personal_ai.observability import automatic_backup as auto
    from personal_ai.persistence.database import StateConflict
    state=tmp_path/'state';state.mkdir(mode=0o700)
    store=Store(state/'tickets.sqlite3');Memory(store);SkillVersions(store);Evaluations(store)
    auto.configure(state,True)
    original=auto.write_snapshot
    def modified(state,destination,**options):
        result=original(state,destination,**options)
        with pytest.raises(StateConflict,match='尚未完成'):
            restore(destination,tmp_path/'should-not-exist')
        auto.configure(state,False)
        return result
    monkeypatch.setattr(auto,'write_snapshot',modified)
    assert auto.run_due(state)=='retry'
    assert not list((state/'automatic-backups').iterdir())
    assert auto.run_due(state)=='off'


def test_automatic_restore_rechecks_later_changes(tmp_path):
    from personal_ai.observability import automatic_backup as auto
    from personal_ai.personalization.memory import MemoryValue
    state = tmp_path/'state'; state.mkdir(mode=0o700)
    store = Store(state/'tickets.sqlite3'); mem = Memory(store); SkillVersions(store); Evaluations(store)
    def preference(n, text):
        return MemoryValue(key=f'pref{n}',scope='global',kind='user',text=text)
    for i in range(1,6):
        mem.remember(preference(i, f'原始内容{i}'))
    auto.configure(state,True)
    assert auto.run_due(state)=='saved'
    source=next((state/'automatic-backups').iterdir())
    before=auto._fingerprint(source)
    mem.disable(1); mem.correct(2,preference(2,'新内容')); mem.delete(3); mem.purge(4,'DELETE MEMORY 4')
    target=tmp_path/'target'
    result=restore(source,target)
    assert result['memory_review']==dict(checked=True,disabled=2,deleted=2,restricted=0)
    assert auto._fingerprint(source)==before
    with database_connection(target/'tickets.sqlite3',readonly=True) as db:
        assert [tuple(r) for r in db.execute('select status,value from memories order by id')]==[
            ('disabled','原始内容1'),('disabled','原始内容2'),('deleted','[已逻辑删除]'),('deleted','[已逻辑删除]'),('confirmed','原始内容5')]
    with store.session() as db:
        assert db.execute('select value from memories where id=6').fetchone()[0]=='新内容'
        db.execute("delete from settings where key='automatic_snapshots'")
    assert restore(source,tmp_path/'unverified')['memory_review']=={'checked':False}


def test_automatic_restore_preserves_stricter_learning_limits(tmp_path):
    from personal_ai.observability import automatic_backup as auto
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    state=tmp_path/'state'; state.mkdir(mode=0o700)
    store=Store(state/'tickets.sqlite3'); Memory(store); SkillVersions(store); Evaluations(store); ProactiveChatRecords(store)
    with store.session() as db:
        db.execute('INSERT INTO daily_chat_sessions(id) VALUES (1),(2),(3)')
        db.execute('INSERT INTO daily_learning_exclusions VALUES (1)')
    auto.configure(state,True)
    assert auto.run_due(state)=='saved'
    with store.session() as db:
        db.execute('INSERT INTO daily_chat_sessions(id) VALUES (4)')
        db.execute('DELETE FROM daily_learning_exclusions')
        db.execute('INSERT INTO daily_learning_exclusions VALUES (2),(4)')
    result=restore(next((state/'automatic-backups').iterdir()),tmp_path/'recovered')
    assert result['memory_review']['restricted']==1
    with database_connection(tmp_path/'recovered/tickets.sqlite3',readonly=True) as db:
        assert [r[0] for r in db.execute('SELECT owner FROM daily_learning_exclusions ORDER BY owner')]==[1,2]


def test_daily_upgrade_atomic_and_verified(tmp_path,monkeypatch):
    from personal_ai.persistence import chat_schema
    from personal_ai.persistence.migration import migration_contract
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    store=Store(tmp_path/'db')
    with store.session() as db:
        db.execute('create table daily_chat_messages(id INTEGER PRIMARY KEY,role TEXT,source TEXT,content TEXT,created_at TEXT)')
        db.execute("insert into daily_chat_messages values (1,'user','user','原文','2026-01-02')")
    with monkeypatch.context() as patch:
        def stop(db, result):
            assert result=='adopted'
            raise InterruptedError()
        patch.setattr(chat_schema,'finish_upgrade',stop)
        with pytest.raises(InterruptedError):ProactiveChatRecords(store)
    with store.session() as db:
        assert chat_schema.chat_version(db)==0
        assert not db.execute('pragma table_info(daily_dream_policy)').fetchall()
        assert tuple(db.execute('select * from daily_chat_messages').fetchone())==(1,'user','user','原文','2026-01-02')
    ProactiveChatRecords(store); ProactiveChatRecords(store)
    with store.session() as db:
        assert migration_contract(db)['chat_version']==1
        db.execute("insert into settings values ('daily_schema_v2','{}')")
    with pytest.raises(StateConflict,match='更新版本'):ProactiveChatRecords(store)
    with store.session() as db:
        db.execute("delete from settings where key='daily_schema_v2'")
        db.execute('drop trigger dream_source_removed')
        assert 'daily_schema_versions' in migration_contract(db)['issues']
    with pytest.raises(StateConflict,match='升级记录'):ProactiveChatRecords(store)


def test_migration_optional_runtime_and_wechat_constraints(tmp_path):
    from types import SimpleNamespace
    from personal_ai.interfaces.wechat import WeChatConnector
    from personal_ai.persistence.migration import migration_contract
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    store = Store(tmp_path/'db')
    Memory(store)
    ProactiveChatRecords(store)
    with store.session() as db:
        minimal = migration_contract(db)
        assert 'runtime_input_queue' in minimal['skipped_tables']
        assert 'wechat_web_approvals' not in minimal['checked_fields']
    runtime = RuntimeStore(store)
    WeChatConnector(SimpleNamespace(runtime=runtime), None)
    with store.session() as db:
        full = migration_contract(db)
        assert not full['skipped_tables'] and not full['issues'], full['issues']
        db.executescript('''
            DROP TABLE wechat_web_approvals;
            CREATE TABLE wechat_web_approvals (
                id INTEGER PRIMARY KEY, input_id INTEGER NOT NULL REFERENCES wechat_private_inputs(id),
                request_id TEXT NOT NULL, delivery_status TEXT NOT NULL);
            CREATE UNIQUE INDEX incomplete ON wechat_web_approvals(request_id) WHERE delivery_status='done';
            CREATE UNIQUE INDEX extra ON wechat_web_approvals(request_id, input_id);
            DROP TABLE runtime_input_queue;
        ''')
        damaged = migration_contract(db)
        assert damaged['issues']['runtime_input_queue'] == ['缺少表']
        assert damaged['issues']['wechat_web_approvals'] == ['缺少完整去重约束 request_id']
        db.execute('CREATE UNIQUE INDEX complete ON wechat_web_approvals(request_id)')
        assert 'wechat_web_approvals' not in migration_contract(db)['issues']


def test_automatic_snapshot_replaces_changed_copy_without_overwriting(tmp_path):
    from personal_ai.observability import automatic_backup as auto
    state = tmp_path/'state'
    state.mkdir(mode=0o700)
    store = Store(state/'tickets.sqlite3')
    Memory(store); SkillVersions(store); Evaluations(store)
    auto.configure(state, True)
    assert auto.run_due(state) == 'saved'
    root = state/'automatic-backups'
    damaged = next(root.iterdir())
    original = damaged/'tickets.sqlite3'
    with original.open('r+b') as handle:
        handle.write(b'broken')
    assert auto.run_due(state) == 'saved'
    assert original.read_bytes().startswith(b'broken')
    replacement, = set(root.iterdir()) - {damaged}
    assert auto.run_due(state) == 'current'
    restore(replacement, tmp_path/'restored')
