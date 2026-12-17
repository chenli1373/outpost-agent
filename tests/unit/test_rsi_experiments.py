import pytest
from personal_ai.rsi.experiments import probe,harness_progress

@pytest.mark.parametrize('before,after,same,phrase',[
    ('pass','pass',True,'没有在这些测试中复现'),('fail','pass',True,'实际任务仍需复验'),
    ('fail','fail',True,'失败原因是否相同'),('pass','fail',True,'新问题'),('fail','pass',False,'测试不同'),
    ('fail','pass',None,'不足以确认'),('unavailable','pass',None,'缺少完整'),('fail','timeout',None,'超时')])
def test_probe(before,after,same,phrase):
    entry={'stage':'isolated_replay','baseline':{'verdict':before},'verdict':after,'same_executed_cases':same,'fixed_test_passed':after=='pass'}
    for item in (entry,entry['baseline']):
        if item['verdict']=='fail':
            item['failed_reports']=dict(setup=0,call=1,teardown=0)
    assert phrase in probe(entry)[1]
    assert '尚未应用' in harness_progress('needs_review',[entry],False)[1]
    assert harness_progress('rolled_back',[entry],False)[0]=='rolled_back'


def test_repair_display():
    from personal_ai.interfaces.cli.rsi import repair_text, repair_query
    assert repair_query('流程修复 1 修好了吗？') == '1'
    assert repair_query('查看流程修复1并修改') is None
    plan = {'summary':'测试\x1b\n建议', 'new_text':'秘密', 'falsifier':'复现'}
    detail = dict(id=1,kind='runtime_harness',trigger={'task_id':2},status='needs_review',history=[
        {'stage':'verification','verdict':'pass'}, {'stage':'proposal','history':[{'candidate':plan}]}])
    text = repair_text(detail)
    assert '暂无结果' in text and '复现' in text and '秘密' not in text and '\x1b' not in text

@pytest.mark.parametrize('reports,phrase',[(None,'缺少失败阶段'),({'setup':1,'call':0,'teardown':0},'准备或清理'),
    ({'setup':0,'call':0,'teardown':0},'不一致'),({'setup':0,'call':False,'teardown':0},'缺少失败阶段')])
def test_probe_requires_failure_in_actual_check(reports,phrase):
    result=probe({'verdict':'pass','fixed_test_passed':True,'same_executed_cases':True,
                  'baseline':{'verdict':'fail','failed_reports':reports}})
    assert result[0]=='blocked' and phrase in result[1]


def test_repair_context_only_queries_one_previous_result():
    from personal_ai.interfaces.cli.rsi import repair_followup
    question='刚才那个问题修好了吗？'
    assert repair_followup(question,[],None) is None
    assert repair_followup(question,['17'],None)=='17'
    assert repair_followup('修好了吗，帮我重跑',['17'],None) is None
    assert repair_followup(question,['17','8'],lambda *args:2)=='8'
    assert repair_followup(question,['17','8'],lambda *args:None)==''


def test_repeated_replays_separate_different_versions_and_interruption():
    from personal_ai.rsi.experiments import replay_history
    row = dict(stage='isolated_replay',verdict='pass',candidate_digest='c',patch=dict(original_digest='o',patched_digest='p'),
               test_digests={'test':'t'},tests=['test'],isolation_mode='bubblewrap',executed_cases_digest='a',
               same_executed_cases=True,baseline=dict(verdict='fail',executed_cases_digest='a',failed_cases_digest='f'))
    assert replay_history([dict(row,verdict='running'),row]) is None
    assert replay_history([row,dict(stage='proposal'),row]) is None
    assert '2 次' in replay_history([row,row])
    assert '不一致' in replay_history([row,dict(row,verdict='fail')])
    assert '分开' in replay_history([row,dict(row,tests=['other'])])
    assert '核实' in replay_history([row,dict(row,candidate_digest=None)])
    assert '没能完成' in replay_history([row,dict(row,verdict='interrupted')])
    assert '阶段有变化' in replay_history([row,dict(row,baseline=dict(row['baseline'],failed_cases_digest='e'))])
    assert '旧记录' in replay_history([row,dict(row,baseline=dict(row['baseline'],failed_cases_digest=None))])


def test_stability_needs_multiple_finished_results():
    from personal_ai.rsi.experiments import replay_history
    row = dict(stage='isolated_replay',verdict='pass')
    assert '还没有' in replay_history([],explain=True)
    assert '只有一次' in replay_history([row],explain=True)
    assert '还没结束' in replay_history([row,dict(row,verdict='running')],explain=True)


def test_rollback_not_equivalent_to_business_recovery():
    from personal_ai.interfaces.cli.rsi import repair_text,repair_followup
    event = dict(stage='applied',before_digest='a'*64,target='x',task_id=1)
    restored = dict(stage='rolled_back',digest='a'*64,target='x',task_id=1,verification_kind='controlled_rollback')
    detail = dict(id=1,kind='runtime_harness',trigger={'task_id':1},status='rolled_back',history=[
        dict(stage='proposal'),event,dict(stage='cli_replay_finished',task_status='completed'),restored])
    text=repair_text(detail)
    assert '回退前的任务复验' in text and '不会自动撤销' in text and '仍需验证' in text
    assert repair_followup('已经恢复了吗？',['1'],None)=='1'
    for key in ['digest','target','task_id']:
        assert '无法核对' in repair_text(dict(detail,history=[event,dict(restored,**{key:'other'})]))


def test_read_only_composition(monkeypatch, tmp_path):
    from personal_ai.application import harness_repair as h
    from personal_ai.interfaces.cli.rsi import composition_query
    from hashlib import sha256
    assert composition_query('流程修复1和2能一起用吗？',[])==('1','2')
    assert composition_query('这两项能一起用吗？',['2','3'])==('2','3')
    assert composition_query('这两项能一起用吗？',[]) is None
    assert composition_query('流程修复1和2能一起用吗，直接执行',[]) is None
    source='abcd'
    candidates={1:dict(old_text='a',new_text='A'),2:dict(old_text='b',new_text='B')}
    baseline=dict(verdict='fail',failed_reports=dict(call=1,setup=0,teardown=0),executed_cases_digest='x')
    def records(store,n,*,require_strong_isolation):
        assert require_strong_isolation
        c=candidates[n]
        patched=source.replace(c['old_text'],c['new_text'])
        return {'trigger':{'task_id':n}},c,dict(verdict='pass',baseline=baseline,same_executed_cases=True,
            executed_cases_digest='x',fixed_test_passed=True,patch=dict(patched_digest=sha256(patched.encode()).hexdigest()))
    monkeypatch.setattr(h,'_runtime_repair_candidate',records)
    monkeypatch.setattr(h,'check_runtime_apply_evidence',lambda store,n:(tmp_path/'file',source,candidates[n],n))
    assert not h.composition_check(None,1,1)['ready_for_experiment']
    assert h.composition_check(None,1,2)['ready_for_experiment']
    candidates[2]['old_text']='ab'
    assert not h.composition_check(None,1,2)['ready_for_experiment']
    candidates[2]['old_text']='b'
    baseline.update(verdict='pass',failed_reports=None)
    assert not h.composition_check(None,1,2)['ready_for_experiment']
    assert not list(tmp_path.iterdir())


def test_composed_checks_must_reproduce_both_failures():
    from personal_ai.rsi.experiments import composition_outcome
    def record(*ids):
        return dict(verdict='pass',fixed_test_passed=True,same_executed_cases=True,
                    baseline=dict(verdict='fail',failed_case_ids=list(ids),
                                  failed_reports=dict(call=len(ids),setup=0,teardown=0)))
    parents=[record('one'),record('two')]
    assert composition_outcome(record('two','one'),parents)[0]
    improved, notice = composition_outcome(record('one','two','extra'),parents)
    assert not improved and '多出 1 项' in notice
    assert not composition_outcome(record('one','other'),parents)[0]
    assert not composition_outcome(record('one','one'),parents)[0]
    parents[1]['baseline']['failed_reports']['call']=2
    assert not composition_outcome(record('one','two'),parents)[0]
    del parents[1]['baseline']['failed_case_ids']
    assert not composition_outcome(record('one','two'),parents)[0]


def test_spoken_pair_actions_are_scoped():
    from personal_ai.interfaces.cli.rsi import composition_trial, composition_query
    viewed = ['2','3']
    for request in ('把这两个修复合并验证', '放一起测一下', '把两个修复一起跑一遍', '帮我把这两项合起来试试', '合并验证'):
        assert composition_trial(request, viewed) == tuple(viewed)
        assert composition_trial(request, []) is None
        assert composition_query(request, viewed) is None
    assert composition_trial('请把流程修复 4 和 5 放在一起测试一下', viewed) == ('4', '5')
    for question in ('这两项能一起用吗？', '这两个修复可不可以一起跑一遍？', '流程修复2和3可以合并验证吗？'):
        assert composition_trial(question, viewed) is None
        assert composition_query(question, viewed) == tuple(viewed)
    for request in ('不用一起测一下', '这两项一起', '把这两个文件合并验证', '一起试试然后上线', '一起测一下？'):
        assert composition_trial(request, viewed) is None


def test_rollback_notice_checks_file_bytes():
    from personal_ai.rsi.experiments import rollback_notice
    event = dict(stage='applied', before_digest='a'*64, target='x', task_id=1)
    restored = dict(stage='rolled_back', digest='a'*64, target='x', task_id=1, verification_kind='controlled_rollback')
    before = dict(event, before_bytes='b'*64)
    after = dict(restored, restored_bytes='b'*64)
    for first, last in [(before, restored), (event, after), (before, dict(after, restored_bytes='c'*64)),
                        (dict(event, after_bytes='b'*64), restored)]:
        assert '无法确认' in rollback_notice([first, last])
    for invalid in [None, 42, 'z'*64, 'a'*63]:
        assert '无法确认' in rollback_notice([dict(event, before_bytes=invalid), dict(restored, restored_bytes=invalid)])
        assert '无法核对' in rollback_notice([dict(before, before_digest=invalid), dict(after, digest=invalid)])
    assert '只能确认文字' in rollback_notice([event, restored])
    assert '已恢复到修改前' in rollback_notice([before, after])


def test_direct_and_followup_repair_questions():
    from personal_ai.interfaces.cli.rsi import repair_query, repair_followup
    for question in ('已经恢复了吗', '现在回退了吗', '结果稳定吗', '怎么验证的', '验证通过了吗', '修好了没'):
        assert repair_query('请帮我看看流程修复 # 12，' + question + '？') == '12'
        assert repair_followup(question, ['12'], None) == '12'
    for question in ('流程修复 1 2 恢复了吗', '流程修复1，直接回退', '流程修复 3 恢复了吗，顺便重跑',
                     '流程修复9223372036854775808', '流程修复1和2一起试试'):
        assert repair_query(question) is None
