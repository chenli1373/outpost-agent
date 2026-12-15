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
    assert any('复用' in line for line in outputs)
