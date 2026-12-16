from hashlib import sha256
from urllib.error import HTTPError

import pytest
from personal_ai.interfaces.cli.blind_scoring import score_next
from personal_ai.rsi.queries import change_request
from personal_ai.evaluation.release_gate import PairScores


@pytest.fixture
def review():
    assessment = dict(current_candidate=True, evaluation_status='succeeded',
                      blind=dict(total=2, done=2, scored=1, blocked=False))
    info = dict(project_digest=sha256(b'project').hexdigest(), status='reviewed', comparison_assessments={'9': assessment})
    case = dict(packet='核实\x1b\u202e日期', artifacts={'a':'周五','b':'周四'}, output_files=['output.md'],
                tool_traces={'a':[dict(calls=[dict(tool='read',status='ok',call_id='HIDDEN')])]},
                followups=['日期？'], prior_replies={'a':['第一版'], 'b':['第一版']})
    result = dict(cases=[{},case], status='succeeded', complete=False, scored={'1':{}}, manifest={'real_holdouts':True},
                  case_files={'2':{'记录.md':'原始材料'}}, case_checks=['','核实原文'])
    writes, shown = [], []
    def call(path, **kw):
        if path == '/skill-library/revisions/4':return info
        if path == '/evaluations/9?include_case_files=true':return result
        assert path == '/evaluations/9/cases/2' and kw['method']=='PUT'
        writes.append(PairScores.model_validate(kw['body']))
        if result.get('conflict'):raise HTTPError(path,409,'changed',None,None)
        return {'complete':True}
    def run(answers=(), text=(), project='project', viewed=(4,)):
        choices, values = iter(answers), iter(text)
        return score_next(project, viewed, call, lambda *a,**kw:next(choices),lambda _:next(values),shown.append)
    return run, writes, shown, result, assessment


def test_details(review):
    run,writes,shown,*_=review
    assert '全部评分' in run([2,1,2,1,1,1,1],['-1','0','1','0','需要核对'])
    assert len(writes)==1 and writes[0].a.missing_required_check and writes[0].a.substantive_rework==1
    assert writes[0].b.edits=='无需修改'
    text=''.join(shown)
    assert all(word in text for word in ('2/2','非负整数','原始材料','核实原文','第一版','周五','周四','read','output.md'))
    assert not any(word in text for word in ('HIDDEN','\x1b','\u202e'))


@pytest.mark.parametrize('choices,values', [([0],[]),([1,0],[]),([1,1,0],[]),([2],['a',''])])
def test_cancel(review,choices,values):
    run,writes,*_=review
    assert '没有提交' in run(choices,values) and not writes


def test_rejected(review):
    run,writes,shown,result,assessment=review
    assert '查看' in run(viewed=()) and '切换' in run(project='other')
    assessment['blind']['blocked']=True
    assert '无需继续' in run()
    assessment['blind']['blocked']=False
    result['cases'][1]['shell']=True
    assert '导出' in run()
    result['cases'][1]['mapping']={}
    assert '已变化' in run()
    assert not writes and not shown


def test_concurrent(review):
    run,_,_,result,_=review
    result['conflict']=True
    assert '未提交' in run([1,1,1])


def test_intent():
    for phrase in ['给盲评打分','继续盲评打分','开始盲评评分','给这轮盲评打个分吧',
                   '我想核对盲评结果','我想核对盲评结果？','两份结果都出来了，开始评分','帮我继续看盲评！']:
        assert change_request(phrase)==('score',None)
    assert not change_request('帮我写一份盲评评分要求')
