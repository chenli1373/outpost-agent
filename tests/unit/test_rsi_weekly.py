import json
from datetime import date
from hashlib import sha256
from personal_ai.rsi.weekly import project_week, record_feedback, weekly_text
from personal_ai.rsi.queries import progress_query
from personal_ai.persistence.database import Store


def test_boundaries(tmp_path):
    store=Store(tmp_path/'state.sqlite3')
    project=sha256(b'p').hexdigest()
    with store.session() as db:
        db.executescript('''CREATE TABLE rsi_weekly_cache(project PRIMARY KEY,since,latest,total,summary); CREATE TABLE rsi_feedback_events(candidate PRIMARY KEY,project,version,rules,signature,created_at DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE skill_package_candidates(id PRIMARY KEY,inputs);
            CREATE TABLE skill_package_releases(candidate,project_digest,created_at);
            CREATE TABLE skill_package_revision_lineage(candidate,superseded_by);
            CREATE TABLE skill_package_revision_controls(candidate,state,error);
            CREATE TABLE skill_package_candidate_reviews(candidate,review);
            INSERT INTO skill_package_revision_lineage VALUES(5,NULL);''')
        for number,(task,version,rules) in enumerate([(1,'a','x'),(1,'a','x'),(2,'a','y'),(2,'b','x'),(2,'a','x')],1):
            record_feedback(db,number,project,version,rules,'保留时间')
            db.execute('INSERT INTO skill_package_candidates VALUES(?,?)',(number,json.dumps(dict(project_digest=project,origin=dict(task_id=task),feedback_history=['保留时间']))))
        db.execute("UPDATE rsi_feedback_events SET created_at='2025-03-03 12:00:00'")
        db.execute("UPDATE rsi_feedback_events SET created_at='2025-03-01 12:00:00' WHERE candidate=5")
    monday=date(2025,3,3)
    from personal_ai.rsi.weekly import _since
    boundary = _since(monday, 0)[1]
    with store.session() as db:
        db.execute('UPDATE rsi_feedback_events SET created_at=? WHERE candidate=1', (boundary,))
        db.execute("UPDATE rsi_feedback_events SET created_at=datetime(?, '-1 second') WHERE candidate=5", (boundary,))
        db.execute("INSERT INTO skill_package_releases VALUES(5,?,datetime(?, '-1 second'))", (project,boundary))
        db.execute('INSERT INTO skill_package_releases VALUES(1,?,?)', (project,boundary))
    last = project_week(store, 'p', period='previous', today=monday)
    assert (last['total'],last['releases']) == (1,1)
    assert '2025-02-24 至 2025-03-02' in weekly_text(last)
    assert progress_query('上周哪些问题反复出现？') == 'previous_week'
    assert progress_query('上个星期我反复提的问题都改了吗') == 'previous_week'
    assert progress_query('上周哪些问题反复出现，发给大家') is None
    assert project_week(store,'p',today=date(2025,3,2))['total']==1
    with store.session() as db:
        db.execute("DELETE FROM skill_package_releases")
    week=project_week(store,'p',today=monday)
    assert (week['total'],week['groups'],week['repeats'])==(4,3,0)
    recent=project_week(store,'p',period='recent',today=monday)
    assert recent['repeats']==1 and '2 个任务' in weekly_text(recent)
    assert project_week(store,'q',today=monday)['total']==0
    assert progress_query('这周哪些问题反复出现？')=='week'
    assert progress_query('最近一周有哪些重复反馈？')=='recent_week'
    assert progress_query('这周哪些问题反复出现，发给大家') is None
    from personal_ai.rsi.weekly import prepare_week
    with store.session() as db:
        db.execute('UPDATE rsi_feedback_events SET created_at=CURRENT_TIMESTAMP')
    assert prepare_week(store) and not prepare_week(store)
    assert project_week(store,'p')['repeats']==1
    assert '还没有开始修订' in weekly_text(project_week(store,'p'))
    with store.session() as db:
        db.execute("INSERT INTO skill_package_revision_controls VALUES(5,'running',NULL)")
    assert '正在处理' in weekly_text(project_week(store,'p'))
    assert progress_query('这周我反复提的问题都改了吗？')=='week'
    assert progress_query('近七天我提过好几次的建议处理得怎么样了')=='recent_week'
    assert progress_query('这周我反复提的问题都改了吗，发给大家') is None
    with store.session() as db:
        assert '保留时间' not in db.execute('SELECT summary FROM rsi_weekly_cache').fetchone()[0]
        db.execute('DELETE FROM rsi_feedback_events WHERE candidate=5')
    assert not project_week(store,'p')['repeats']
    assert prepare_week(store) and not prepare_week(store)


def test_week_selection():
    from personal_ai.interfaces.cli.rsi import weekly_selection
    items=[dict(latest=11,feedback='先给结论'),dict(latest=7,feedback='保留日期')]
    assert weekly_selection('看看第二条',items,None)==['7']
    assert weekly_selection('第一条改了吗？',items,None)==['11']
    assert weekly_selection('进度怎么样了',items[:1],None)==['11']
    assert weekly_selection('看看第二条',[],None) is None
    assert weekly_selection('看看第二条，然后发出去',items,None) is None
    assert weekly_selection('第九条',items,lambda title,labels:0)==[]
    assert weekly_selection('进度怎么样',items,lambda title,labels:2)==['7']
