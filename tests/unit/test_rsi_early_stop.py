import asyncio
import json
import pytest
from personal_ai.evaluation.runner import Evaluations,Case
from personal_ai.persistence.database import Store,StateConflict
from personal_ai.artifacts import export_evaluation_report

@pytest.mark.parametrize('release,both,halt,opt',[(True,True,True,False),(False,True,False,False),(True,False,False,False),(False,True,True,True),(False,False,False,True)])
def test_early_stop(tmp_path,release,both,halt,opt):
    store=Store(tmp_path/'db'); ev=Evaluations(store)
    number=ev.submit({},'m','scope',2);ev.transition(number,'queued','running')
    calls=[]
    async def writer(prompt):
        calls.append(prompt)
        if '你是独立审查 Agent' in prompt:
            if not both and '甲稿' in prompt:
                return '{"verdict":"pass","findings":[]}'
            return '{"verdict":"revise","findings":["缺少依据"]}'
        return '甲稿' if '甲方法' in prompt else '乙稿'
    context=([],[],{'memory_ids':[], 'wiki_versions':[]})
    asyncio.run(ev.compare(number,[(Case(name=str(i),packet=f'材料内容{i}'),'holdout') for i in [1,2]],writer,'m','# 甲方法','# 乙方法',['old','new'],contexts=[context]*2,check_context=lambda *_:None,checks='核对',budget=None,manifest={'real_holdouts':release,'rubric':{},'tools':[]},stop_on_review_failure=opt,allow_artifact_revision=False))
    record=ev.get(number)
    assert record['status']==('review_blocked' if halt else 'succeeded')
    assert len(calls)==(4 if halt else 8)
    assert all('mapping' not in case for case in record['cases'])
    if halt:
        assert record['completed_cases']==1 and not record['complete']
        assert not any('材料内容2' in call for call in calls)
        assert record['diagnostic']['reason']=='independent_review_failed'
        with pytest.raises(StateConflict): ev.retry_source(number)
        with pytest.raises(StateConflict): ev.score(number,1,None)
        report=export_evaluation_report(record,tmp_path/'reports')
        assert '停止后续对照' in (report/'evaluation-report.md').read_text()
