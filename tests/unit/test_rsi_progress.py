import pytest
from fastapi.testclient import TestClient
from personal_ai.interfaces.http.api import create_app
from personal_ai.interfaces.cli.rsi import progress_query, progress_text
from personal_ai.persistence.database import Store

@pytest.mark.parametrize('prompt,expected', [('你最近学到了什么？','all'),('你最近优化了什么','all'),('自我优化进行到哪了','all'),('哪些改进还在等我确认？','pending'),('帮我优化这段文字',None),('撤销上次优化',None),('你最近优化了什么？再帮我处理文件',None)])
def test_queries(prompt,expected):
    assert progress_query(prompt)==expected


def test_snapshot(tmp_path):
    state=tmp_path/'state'; state.mkdir(); inbox=tmp_path/'inbox'; inbox.mkdir()
    with TestClient(create_app(state,inbox,'test'),headers={'Authorization':'Bearer test'}) as client:
        store=Store(state/'tickets.sqlite3')
        with store.session() as db:
            db.execute("INSERT INTO skill_auto_revisions(scope,project,skill,parent,model,feedback,status,diagnostic) VALUES ('private','private','private','private','private','private','waiting','sample_required')")
            for outcome in ['verdict_mismatch','no_change_needed']:
                db.execute("INSERT INTO repair_runs(kind,scope,status,max_rounds,history,error) VALUES ('harness_review_format','private','failed',3,json_array(json_object('outcome',?)),'review_format_failure_not_reproduced')",(outcome,))
        data=client.get('/rsi').json()
        assert 'private' not in str(data)
        assert [r['state'] for r in data['items']]==['attention','unchanged','disputed']
        assert '需要你提供' in progress_text(data,False)
        assert client.get('/rsi?pending=true').json()['total']==1
        assert client.get('/rsi',headers={'Authorization':'Bearer wrong'}).status_code in (401,403)


def test_resumed_evaluation(tmp_path):
    from personal_ai.rsi.engine import snapshot
    import json
    state=tmp_path/'state'; state.mkdir(); inbox=tmp_path/'inbox'; inbox.mkdir()
    with TestClient(create_app(state,inbox,'test')):
        store=Store(state/'tickets.sqlite3')
        with store.session() as db:
            for i,data in enumerate([{'continued_by':2},{'resumed_from':1,'cases':[{'reviews':{'a':{'verdict':'revise'},'b':{'verdict':'missing_evidence'}}}]}],1):
                db.execute('INSERT INTO evaluations(id,payload,status) VALUES (?,?,?)',(i,json.dumps(data),'succeeded' if i==2 else 'interrupted'))
                db.execute("INSERT INTO model_calls(kind,owner,arm,model,attempt,stage,stop_reason,tokens) VALUES ('evaluation',?,'a','private',1,'draft','completed',?)",(i,100 if i==1 else None))
        data=snapshot(store)
        assert data['total']==1 and data['items'][0]['id']=='evaluation:2'
        assert 'private' not in str(data)
        for text in ['无需为发布补评分','接续评测 #1','累计发起 2 次','已知用量 100 Token']:
            assert text in data['items'][0]['message']
        assert snapshot(store,pending=True)['total']==0


def test_quality_counts_without_contents(tmp_path):
    from personal_ai.interfaces.cli.rsi import quality_text
    from personal_ai.rsi.quality import review_quality
    import sqlite3,contextlib
    class Sample:
        @contextlib.contextmanager
        def session(self):
            with sqlite3.connect(':memory:') as db:
                db.row_factory=sqlite3.Row
                db.executescript('''CREATE TABLE runtime_reply_reviews(verdict,suggestions);
                INSERT INTO runtime_reply_reviews VALUES ('pass','["private"]'),('revise','["private"]'),('missing_evidence','[]');
                CREATE TABLE runtime_file_reviews(artifact_id,result);
                INSERT INTO runtime_file_reviews VALUES (1,'{"verdict":"pass"}');
                CREATE TABLE runtime_file_review_comparisons(artifact_id,result);
                INSERT INTO runtime_file_review_comparisons VALUES (1,'{"verdict":"revise"}');''')
                yield db
    data=review_quality(Sample()); assert 'private' not in str(data)
    assert data['reply']==dict(total=3,passed=0,advice=1,revise=1,missing=1,unknown=0)
    assert data['file']['total']==data['comparison']['disagreements']==1
    assert '通过并附建议 1' in quality_text(data)
    assert progress_query('最近审核情况怎么样？')=='recent_quality'
    assert not progress_query('帮我审核报告')


def test_reflection_follow_up_is_bound_to_view():
    from personal_ai.interfaces.cli.rsi import explanation_query,explanation_text
    assert explanation_query('为什么要改？',[])==[]
    assert explanation_query('这次为什么要改？',['2'])==['2']
    assert explanation_query('这次为什么要改？',['1','2'])==['1','2']
    assert explanation_query('查看技能修订3',[])==['3']
    assert not explanation_query('帮我修改技能修订3',[])
    assert '尚未发布' in explanation_text({'id':2,'review':{'verdict':'pass'}})


def test_costs_show_unknowns_and_count_retries():
    from personal_ai.interfaces.cli.rsi import revision_usage_text, explanation_query
    rows=revision_usage_text({'calls':[{'stage':'Skill package consistency:1','tokens':48,'elapsed_seconds':2},
                                      {'stage':'Skill package consistency:2','tokens':None},
                                      {'stage':'Skill package plan','elapsed_seconds':1.32,'tokens':4100}]})
    assert rows[1]=='  独立审查  2 次 · 耗时未记全 · 已知 48 Token'
    assert rows[2]=='  制定方案  1 次 · 1.3 秒 · 4,100 Token'
    assert explanation_query('这次为什么这么慢？',['3'])==['3']


def test_sample_metrics_follow_reversed_arms_and_preserve_blindness():
    from personal_ai.rsi.comparison import sample_metrics
    payload={'manifest':{'real_holdouts':False},'cases':[
        {'split':'regression','mapping':dict(zip('ab', pair)), 'reviews':{'a':{'verdict':'revise'},'b':{'verdict':'pass'}}}
        for pair in [('candidate','baseline'),('baseline','candidate')]]}
    usage={'case_usage':{'1':{'a':{'tokens':20},'b':{'tokens':30}},'2':{'a':{'tokens':40},'b':{'tokens':None}}}}
    result=sample_metrics(payload,usage)
    assert [row['change'] for row in result['cases']]==['regressed','improved']
    assert result['baseline']['tokens']==70 and result['candidate']['tokens'] is None
    assert result['baseline']['passed']==result['candidate']['passed']==1
    payload['manifest']['real_holdouts']=True
    assert sample_metrics(payload,usage) is None
    payload['manifest']['real_holdouts']=False
    payload['cases'][1]['split']='holdout'
    assert sample_metrics(payload,usage) is None


@pytest.mark.parametrize('prompt',['只限这次，先写结论','以后也这样做吗？','他希望以后也这样做','不要记住，以后也这样','下次你能不能先问问我'])
def test_skip_ambiguous_feedback(prompt):
    from personal_ai.rsi.queries import long_term_feedback
    assert long_term_feedback(prompt) is None


def test_verify_is_explicit_and_never_resets_limit():
    from personal_ai.interfaces.cli.rsi import manage_revision
    from personal_ai.rsi.queries import change_request
    from hashlib import sha256
    revision={'id':5,'project_digest':sha256(b'project').hexdigest(),'task_id':4,'status':'prepared',
              'revision_model':'model','feedback_history':['test'],'dispatch_budget':{'base_limit':4,'total_limit':4,'used':2}}
    calls=[]
    def api(path, **kw):
        if kw:
            calls.append(kw['body'])
            return {'execution':{'state':'queued'}}
        return revision
    request=change_request('验证刚才的建议', revision_context=True)
    assert request==('verify',None)
    assert '保留' in manage_revision(request,'project',['5'],api,lambda *a,**kw:0)
    assert not calls
    assert '已安排' in manage_revision(request,'project',['5'],api,lambda *a,**kw:1)
    assert calls==[{'allow_model_revision':True,'call_limit':4,'first_run_only':True}]
    revision['execution']={'state':'revoked'}
    assert '没有重复' in manage_revision(request,'project',['5'],api,lambda *a,**kw:1)
    assert len(calls)==1


@pytest.mark.parametrize('message',['验证刚才的建议','检查建议','试一下这个优化建议','检查建议2'])
def test_generic_suggestion_requires_context(message):
    from personal_ai.rsi.queries import change_request
    assert change_request(message) is None
    assert change_request(message, revision_context=True)[0]=='verify'
    assert change_request('请帮我验证一下技能改进建议 #3 吧')==('verify','3')


def test_approval_query_is_read_only():
    from personal_ai.rsi.queries import approval_query
    assert approval_query('为什么每次都要问我')
    assert approval_query('这次为什么要确认？')
    assert approval_query('查看审批记录')
    assert not approval_query('请批准修改文件')


def test_approval_query_counts_reused_authorization():
    from personal_ai.interfaces.cli.chat import _approval_explanation
    outputs=[]
    status={'counts': {'requests': 2, 'rules': 0, 'model': 0, 'denied': 0, 'human': 1, 'reused': 1},
            'decisions': [], 'usage': {}}
    import builtins
    old=builtins.print
    builtins.print=lambda *args, **kwargs: outputs.append(' '.join(map(str,args)))
    try: _approval_explanation(status)
    finally: builtins.print=old
    assert any('沿用' in line for line in outputs)


def test_interruption_explains_saved_work_without_disclosing_material():
    import sqlite3
    from personal_ai.rsi.interruption import interruption_notice
    from personal_ai.interfaces.cli.rsi import explanation_query, explanation_text
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.executescript('''CREATE TABLE skill_package_candidates(id,candidate_digest);
        CREATE TABLE skill_package_candidate_calls(candidate,stage,attempt,response);
        CREATE TABLE model_calls(id,kind,owner,attempt,stage,stop_reason);
        INSERT INTO skill_package_candidates VALUES(1,'private');
        INSERT INTO skill_package_candidate_calls VALUES(1,'candidate',1,'private'),(1,'consistency:1',1,NULL);''')
    assert not interruption_notice(db,1,'running')
    notice=interruption_notice(db,1,'waiting')
    assert '独立审查' in notice and '已有草稿' in notice and 'private' not in notice
    assert notice in explanation_text({'id':1,'execution':{'interruption_notice':notice}})
    for query in ('草稿还在吗？','停在哪一步了','刚才为什么停了'):
        assert explanation_query(query,['1'])==['1'] and not explanation_query(query,[])
    notice = interruption_notice(db,1,'waiting','service_interrupted')
    assert '回复不完整' in notice and '重新授权' in notice
    db.execute("UPDATE skill_package_candidate_calls SET response='private'")
    notice = interruption_notice(db,1,'waiting','service_interrupted')
    assert '独立审查的回复已保存' in notice and '已有草稿' in notice and 'private' not in notice
    db.execute('DELETE FROM skill_package_candidate_calls')
    assert '尚无模型调用记录' in interruption_notice(db,1,'waiting','service_interrupted')
    assert not interruption_notice(db,1,'waiting')
    db.close()


@pytest.mark.parametrize('error,expected', [('daily_dispatch_budget_exhausted（Review）','今天的自动调用'),
    ('dispatch_budget_exhausted（Skill package revision cycle）','技能修订的调用额度'),
    ('dispatch_budget_exhausted（Skill package comparison cycle）','对照的调用额度')])
def test_stage_budget_notice(error,expected):
    from personal_ai.rsi.engine import progress
    from personal_ai.interfaces.cli.rsi import explanation_text
    row={'status':'waiting','error':error,'kind':'package','released':False}
    assert expected in progress(row)[1]
    text=explanation_text({'id':1,'execution':dict(state='waiting',error=error),'dispatch_budget':{'used':3,'total_limit':6}})
    assert expected in text and '剩余 3 次' in text and error not in text


def test_long_term_feedback_offers_general_categories():
    from personal_ai.interfaces.cli.rsi import ask_feedback
    assert ask_feedback(lambda *_: None) is None
    assert ask_feedback(lambda *_: (3,'只保留顺序'))=='只保留顺序'
    assert '补充要求：不要标题' in ask_feedback(lambda *_: (0,'不要标题'))
    assert '处理顺序' in ask_feedback(None, lambda _: '2')
    assert not ask_feedback(None, lambda _: '/exit')
    assert not ask_feedback(None, lambda _: '9')


def test_alternative_request_requires_revision_context():
    from personal_ai.rsi.queries import change_request
    assert change_request('再试个更省的方案') is None
    assert change_request('再试个更快的做法') is None
    assert change_request('再试个更省的方案', revision_context=True)==('tokens', None)
    assert change_request('再试个更快的做法', revision_context=True)==('time', None)


def test_progress_query_accepts_current_task_natural_phrases():
    from personal_ai.rsi.queries import progress_query
    for text in ['这次改进怎么样了？', '当前任务的优化进度', '这个会话的技能改进进行到哪了']:
        assert progress_query(text) == 'task'


def test_spoken_status_requires_improvement_or_recent_revision():
    from personal_ai.interfaces.cli.rsi import explanation_query
    for text in ('这次改进怎么还没弄好？','这个任务的优化卡在哪一步了','刚才的技能改进还在等我吗', '这次改进还需要我做什么吗'):
        assert progress_query(text) == 'task'
    for text in ('怎么还没改完？','还要我确认吗','为什么还没弄好'):
        assert progress_query(text) is None
        assert explanation_query(text, []) == []
        assert explanation_query(text, ['2']) == ['2']
    for text in ('这次改进怎么还没弄好，继续做','这个任务的报告怎么还没改完','还要我确认吗，直接发布'):
        assert progress_query(text) is None
        assert not explanation_query(text, ['2'])


def test_explain_background_wait():
    from personal_ai.interfaces.cli.rsi import explanation_text
    text = explanation_text(dict(id=2,status='prepared',execution=dict(state='queued',error='foreground_pending')))
    assert '空闲后会自动继续' in text and '没有保存修改说明' not in text



def test_resume_language_requires_context_or_skill_reference():
    from personal_ai.rsi.queries import change_request
    assert change_request('继续刚才的优化') == ('resume', None)
    assert change_request('继续技能修订793') == ('resume', '793')
    assert change_request('继续优化') is None
    assert change_request('继续优化', revision_context=True) is None


def test_plan_only_requires_context_and_separate_confirmation():
    from hashlib import sha256
    from personal_ai.interfaces.cli.rsi import plan_request, manage_revision
    request = plan_request('先出个验证计划，暂时别改', ['2'])
    assert request == ('plan', None)
    assert not plan_request('只做验证计划', [])
    assert not plan_request('不要生成验证计划', ['2'])
    assert not plan_request('先做验证计划然后直接发布', ['2'])
    info = dict(project_digest=sha256(b'p').hexdigest(), task_id=1, status='prepared',
                revision_model='relay', feedback_history=['建议'], dispatch_budget=dict(base_limit=4,total_limit=4,used=1))
    writes = []
    def api(path, **kw):
        if not kw:
            return info
        writes.append(kw['body'])
        return {'execution': {'state':'queued'}}
    def run(choice, viewed=['2']):
        def choose(title, labels, details):
            assert '盲评' in str(details) and '上限 3 次' in str(details)
            return choice
        return manage_revision(request, 'p', viewed, api, choose)
    assert '先查看' in run(1, ['1','2'])
    assert '未启动' in run(None) and not writes
    assert '已安排' in run(1)
    assert writes == [dict(allow_model_revision=True, first_run_only=True, call_limit=4, plan_only=True)]
    info['validation_plan'] = {'validation_cases': []}
    assert '已有验证计划' in run(1) and len(writes)==1


def test_plan_generation_requires_saved_plan_and_reuses_frozen_call_limit():
    from personal_ai.rsi.queries import change_request
    from personal_ai.interfaces.cli.rsi import manage_revision
    from hashlib import sha256
    assert change_request('按这个计划生成方案', revision_context=True) == ('generate', None)
    assert change_request('开始生成改法', revision_context=True) == ('generate', None)
    assert change_request('继续生成方案') is None
    info = dict(project_digest=sha256(b'p').hexdigest(), task_id=1, status='planned',
                validation_plan={'validation_cases': [{'name':'x'}]}, revision_model='relay',
                feedback_history=['建议'], candidate_digest=None, published=False,
                execution={'state':'planned','plan_only':1,'generation_digest':'digest'}, dispatch_budget={'base_limit':4,'total_limit':4,'used':1})
    calls=[]
    def api(path, **kw):
        if kw: calls.append((path,kw['body'])); return {'execution':{'state':'queued'}}
        return info
    assert '安排' in manage_revision(('generate',None),'p',['7'],api,lambda *a,**kw:1)
    assert calls == [('/skill-library/revisions/7/run', {'allow_model_revision':True,'call_limit':4,'plan_only':False,'resume_digest':'digest'})]
    info['execution']={'state':'planned','plan_only':0}
    assert '已有处理记录' in manage_revision(('generate',None),'p',['7'],api,lambda *a,**kw:1)


def test_status_followup_accepts_plain_language_progress_questions():
    from personal_ai.rsi.queries import status_followup
    for text in ('现在进行到哪一步了？', '目前做到哪了', '进展到哪了', '目前做到什么程度',
                 '还有哪些部分没做完', '哪些事情还没完成？', '当前状态怎么样？'):
        assert status_followup(text), text
    for text in ('帮我把这段文字改好', '还有哪些事情？', '现在开始执行'):
        assert not status_followup(text), text

def test_revision_query_scope_and_unresolved_session():
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlsplit
    from personal_ai.interfaces.cli.rsi import revision_api
    path='/skill-library/revisions/1'
    scoped=revision_api(lambda url, **kw:url, '项目 + & 甲')
    for suffix in ('','/release-check'):
        assert parse_qs(urlsplit(scoped(path+suffix)).query)=={'project_key':['项目 + & 甲']}
        with pytest.raises(HTTPError):
            revision_api(None,None,unresolved=True)(path+suffix)
    assert scoped(path+'/run',method='POST')==path+'/run'
    assert scoped(path+'/sample-outputs/2?project_key=p')==path+'/sample-outputs/2?project_key=p'


def test_sample_comparison_is_not_presented_as_blind_scoring(tmp_path):
    from personal_ai.rsi.evaluations import _status
    from personal_ai.evaluation.runner import Evaluations
    from personal_ai.artifacts.exports import export_evaluation
    row=dict(status='succeeded',scored=0,error=None,id=1)
    request={'sample_only':True}
    case=dict(split='regression',name='原题',artifacts={'a':'甲','b':'乙'})
    payload=dict(package_comparison_request=request,manifest={'real_holdouts':False},cases=[case],model='fixture')
    assert '无需盲评打分' in _status(row,payload)[1]
    summary=Evaluations.summary(row,payload)
    assert summary['sample_only']
    dest=export_evaluation(dict(summary,cases=[case],scored={}),tmp_path)
    for name in ('README.md','evaluation-report.md'):
        text=(dest/name).read_text()
        assert '无需盲评打分' in text and '提交命令' not in text and '正式盲评' not in text
    for target,key,value in [(request,'include_holdouts',True),(payload['manifest'],'real_holdouts',True),
                             (case,'split','holdout'),(request,'sample_only',False)]:
        old=dict(target);target[key]=value
        assert '评分尚未结束' in _status(row,payload)[1]
        assert 'sample_only' not in Evaluations.summary(row,payload)
        target.clear();target.update(old)
    case['reviews']={key:{'verdict':'revise'} for key in ('a','b')}
    assert _status(row,payload)[0]=='blocked' and '均未通过审核' in _status(row,payload)[1]
