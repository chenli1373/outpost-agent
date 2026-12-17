from personal_ai.rsi.arbitration import compare_reviews


def test_frozen_review_differences_are_advisory_only():
    def review(verdict,*lines):
        return {'verdict':verdict,'findings':['问题']*len(lines),'evidence':[
            {'draft':{'start_line':line,'end_line':line},'basis':{'start_line':1,'end_line':1,'source':'packet'},
             'kind':'statement'} for line in lines]}
    a=review('revise',2,3)
    b=review('revise',3,4)
    res=compare_reviews(a,b)
    assert res['kind']=='locations_changed' and res['advisory_only']
    assert res['shared_locations']==res['first_only']==res['second_only']==1
    assert compare_reviews(a,a)['kind']=='same_locations'
    assert compare_reviews(a,review('pass'))['kind']=='verdict_conflict'
    assert compare_reviews(review('pass'),review('pass'))['kind']=='both_passed'
    assert compare_reviews(a,{'verdict':'revise','findings':['需要核对']})['kind']=='unverified'


def test_cost_peers_require_same_conditions_and_quality():
    from personal_ai.rsi.comparison import compare_samples, sample_conditions
    from copy import deepcopy
    payload={'manifest':{'real_holdouts':False},'runtime_environment':{'digest':'1'},'dispatch_conditions':{'tools':[], 'contexts':[{'baseline':'b','candidate':'x'}]},'cases':[{'name':'one'}], 'package_comparison_request':{'model':'m','budget':{'a':1},'call_limit':4,'signature':{'materials':'s','rules':'r','plan':'p','conditions':'c','packages':{'baseline':'b','candidate':'x'},'dialogues':{'baseline':'b','candidate':'x'}}}}
    key=sample_conditions(payload)
    payload['dispatch_conditions']['contexts'][0]['candidate']='y'
    assert key and key==sample_conditions(payload)
    payload['runtime_environment']={'digest':'2'}
    assert key!=sample_conditions(payload)
    payload['manifest']['real_holdouts']=True
    assert sample_conditions(payload) is None
    cost={'attempted_dispatches':2,'tokens':500,'elapsed_call_seconds':1.2,'rejected':0}
    result={'verified_review':True,'metrics':{'candidate':cost,'baseline':cost.copy(),'cases':[{'change':'both_passed'}]},'status':'no_demonstrated_improvement','program_checks':{'status':'passed'}}
    rows={i:deepcopy(result) for i in '1234'}
    rows['2']['metrics']['candidate']['tokens']=300
    rows['3']['metrics']['candidate']['rejected']=1
    compare_samples(rows,dict.fromkeys('123',key))
    assert rows['1']['peer_costs']=={'2':'higher'} and rows['2']['peer_costs']=={'1':'lower'}
    assert rows['3']['sample_choice']=='failed' and 'peer_costs' not in rows['4']
    rows['3']['metrics']['candidate'].update(rejected=0,elapsed_call_seconds=0.9)
    rows['4']['status']='review_compliance_improved'
    rows['4']['metrics']['baseline']['tokens']=None
    compare_samples(rows,dict.fromkeys('1234',key))
    assert rows['4']['sample_choice']=='incomplete_cost' and 'peer_costs' not in rows['4']
    assert [k for k,v in rows.items() if v.get('cost_frontier')]==['2','3']
    compare_samples(rows,{'1':key})
    assert rows['2']['sample_choice']=='unverified_conditions'
    assert all('cost_frontier' not in v and 'peer_costs' not in v for v in rows.values())


def test_reasons_follow_mapping_without_showing_passed_notes():
    from personal_ai.rsi.comparison import sample_metrics
    from personal_ai.interfaces.cli.rsi import comparison_text, explanation_query
    case={'split':'regression','name':'测试','mapping':{'a':'candidate','b':'baseline'},'reviews':{
        'a':{'verdict':'revise','findings':['遗漏\x1b\n事实']},'b':{'verdict':'pass','findings':['private']}}}
    payload={'manifest':{'real_holdouts':False},'cases':[case]}
    result={'metrics':sample_metrics(payload,{'case_usage':{}}),'status':'candidate_failed','current_candidate':True,'case_count':1}
    text='\n'.join(comparison_text({'comparison_assessments':{'1':result}}))
    assert '新方法退回原因' in text and '原方法退回原因' not in text and 'private' not in text and '\x1b' not in text
    assert explanation_query('为什么没通过？',['1'])==['1'] and not explanation_query('哪里没过',[])
    payload['manifest']['real_holdouts']=True
    assert sample_metrics(payload,{'case_usage':{}}) is None


def test_repair_outcome_catches_reversed_failures():
    from personal_ai.rsi.comparison import repair_outcome
    def row(*values):
        return {'metrics':{'cases':[{'change':v} for v in values]},'program_checks':{'status':'passed'}}
    first=row('both_failed','both_passed')
    assert repair_outcome(first,row('both_passed','both_failed'))=='regressed'
    assert repair_outcome(first,row('improved','both_passed'))=='improved'
    assert repair_outcome(first,row('unknown','both_passed'))=='unverified'


def test_objective_is_relative_to_selected_candidate():
    from personal_ai.rsi.comparison import assess_objectives
    rows={str(i):{'metrics':{'candidate':{'tokens':100+i,'elapsed_call_seconds':10-i}}} for i in [1,2,3]}
    rows['3']['peer_costs']={'1':'tradeoff'}
    trial={'evaluation':1,'next_evaluation':3,'objective':'tokens'}
    assess_objectives(rows,[trial])
    assert rows['3']['objective_result']['difference']==2
    assess_objectives(rows,[dict(trial,objective='time')])
    assert rows['3']['objective_result']['difference']==-2
    assess_objectives(rows,[dict(trial,evaluation=2)])
    assert rows['3']['objective_result']['status']=='unverified'


def test_only_comparable_passed_samples_can_dominate():
    from personal_ai.rsi.comparison import compare_samples
    def row(tokens, seconds, change='both_passed'):
        costs={'attempted_dispatches':1,'tokens':tokens,'elapsed_call_seconds':seconds,'rejected':0}
        return {'status':'no_demonstrated_improvement','program_checks':{'status':'passed'},
                'verified_review':True,'metrics':{'cases':[{'change':change}],
                'baseline':costs.copy(),'candidate':costs}}
    rows={'1':row(100,1), '2':row(120,2), '3':row(90,1.5), '4':row(80,.5,'regressed'), '5':row(50,.2)}
    compare_samples(rows,dict.fromkeys('1234','A') | {'5':'B'})
    assert rows['1']['cost_frontier'] and rows['3']['cost_frontier']
    assert rows['2']['dominated_by']==['1','3']
    assert rows['4']['sample_choice']=='failed'
    assert all('cost_frontier' not in rows[k] for k in ('4','5'))
    compare_samples(rows,{})
    assert not any('dominated_by' in r for r in rows.values())


def test_missing_review_and_different_samples_are_not_ranked():
    from copy import deepcopy
    from personal_ai.rsi.comparison import compare_samples
    cost = dict(attempted_dispatches=1, tokens=11, elapsed_call_seconds=1, rejected=0)
    record = dict(status='no_demonstrated_improvement', verified_review=True, program_checks=dict(status='passed'),
                  metrics=dict(candidate=cost, baseline=cost, cases=[dict(name='A', change='both_passed')]))
    rows = {str(i):dict(deepcopy(record), round=i) for i in range(1,4)}
    del rows['1']['verified_review']
    rows['3']['metrics']['cases'].append(dict(name='B', change='improved'))
    compare_samples(rows, dict.fromkeys(rows, 'same'))
    assert rows['1']['sample_choice'] == 'unverified_review'
    assert rows['3']['round_comparison']['outcome'] == 'unverified'
    assert not any('peer_costs' in item for item in rows.values())


def test_version_questions_are_scoped_and_do_not_switch_methods():
    from personal_ai.interfaces.cli.rsi import explanation_query, version_answer
    for question in ('试用成功了吗？', '现在用的是哪一版？', '那现在换成新版了吗'):
        assert explanation_query(question, ['1']) == ['1']
        assert explanation_query(question, []) == []
    assert explanation_query('把这个换成新版', ['1']) == []
    result=version_answer(dict(id=1,version_state=dict(state='trial',completed_tasks=2,failed_tasks=1,binding='original')))
    assert '2 次试用' in result and '1 次试用未能完成' in result and '仍在用修改前' in result


def test_try_one_round_keeps_material_and_never_implicitly_submits():
    from personal_ai.interfaces.cli.rsi import trial_request, try_round
    calls = []
    def api(path, **kw):
        calls.append((path, kw['body']))
        return {'model': 'm', 'change': '分段', 'confirmation': 'f'} if len(calls)==1 else {'task_id': 9}
    for invalid in ['还是用第一种', '发布第一种', '试试第四版', '这次不要用第一版']:
        assert trial_request(invalid) is None
    assert trial_request('帮我用第二种方案试一下：一，二\n三') == (2, '一，二\n三')
    cancel = lambda *a, **kw: None
    for text in ['试试第一版', '试试第一版：/exit']:
        assert try_round(trial_request(text), 'p', ['1'], api, cancel) is None
    request = trial_request('试一下第 1 轮：文字')
    assert try_round(request, 'p', ['1','2'], api, cancel) is None
    assert not calls
    assert try_round(request, 'p', ['1'], api, cancel) is None
    assert len(calls) == 1 and 'confirmation' not in calls[0][1]
    calls.clear()
    assert try_round(request, 'p', ['1'], api, lambda *a, **kw: 1) == 9
    assert calls[1] == ('/skill-library/revisions/1/try-once', dict(calls[0][1], confirmation='f'))


def test_release_questions_require_revision_context_and_are_read_only():
    from personal_ai.interfaces.cli.rsi import explanation_query, release_query
    for question in ('为什么还没生效？', '新版怎么还不能发布', '离发布还差什么', '能正式用了吗'):
        assert release_query(question)
        assert explanation_query(question, ['1']) == ['1']
        assert not explanation_query(question, [])
    for request in ('发布新版', '帮我启用', '可以发布了'):
        assert not release_query(request)


def test_previous_trial_counts_are_not_assigned_to_current_candidate():
    from personal_ai.rsi.versions import version_answer
    result = version_answer(dict(id=2, version_state=dict(state='trial', attempt=2, completed_tasks=1,
        previous_trials=[dict(attempt=1, total=3, completed=2, failed=1)])))
    assert '第 2 轮 · 已完成 1 次试用' in result and '第 1 轮 · 共试用 3 次，完成 2 次，失败 1 次' in result


def test_trial_usage_incomplete_cannot_be_ranked():
    from personal_ai.interfaces.cli.rsi import explanation_query
    from personal_ai.rsi.versions import trial_usage_answer
    assert explanation_query('每轮试用用了多少 Token？',['3'])==['3']
    assert explanation_query('试用花了多少',[])==[]
    text=trial_usage_answer({'version_state':{'trial_usage':[dict(attempt=1,total=2,tokens=None,incomplete=2)]}})
    assert '用量未知' in text and '2 次试用记录不全' in text and '0 Token' not in text


def test_experience_separates_active_trial_and_rolled_back():
    from personal_ai.interfaces.cli.rsi import experience_text, progress_query
    def item(n,state):
        return dict(version=dict(state=state,completed_tasks=1),revision=n,previous=[],superseded=n==3,
                    evaluation=None,published_at='a' if state!='trial' else None)
    text=experience_text([item(1,'rolled_back'),item(2,'trial'),item(3,'active')])
    assert text.index('正在使用')<text.index('只试用过')<text.index('已停止使用')
    assert '当前项目正在使用这个版本 · 已有更新的要求' in text
    assert progress_query('这个项目有哪些改进生效了？')=='active_experience'


def test_holdout_followup_requires_context_and_respects_closed_windows():
    from personal_ai.interfaces.cli.rsi import explanation_query, holdout_answer
    for text in ['还来得及做独立验证吗？', '要准备几份没用过的材料？', '需要准备哪些材料', '材料锁定了吗']:
        assert explanation_query(text, ['3']) == ['3']
        assert not explanation_query(text, [])
    assert not explanation_query('帮我准备几份材料', ['3'])
    assert '2 份' in holdout_answer({'holdout_window_closed': False})
    assert '不能再补交' in holdout_answer({'holdout_window_closed': True})
    assert '已锁定' in holdout_answer({'holdouts': {'case_count': 2}, 'holdout_window_closed': True})
    assert '最新' in holdout_answer({'status': 'superseded'})
    assert '无需另找' in holdout_answer({'presentation_only': True})


def test_holdout_collection_explicit_confirmation_and_project_scope():
    from hashlib import sha256
    from personal_ai.interfaces.cli.rsi import collect_holdouts, holdout_request
    assert holdout_request('检查独立验证材料') and holdout_request('帮我准备两份盲评任务')
    assert holdout_request('帮我准备正式验证材料')
    assert holdout_request('先收集两份独立任务')
    assert holdout_request('录入两份没用过的案例')
    assert holdout_request('准备两份正式测试材料')
    assert holdout_request('帮我添加两个独立样例')
    assert not holdout_request('不要锁定独立验证材料')
    assert not holdout_request('先别准备正式验证材料')
    calls=[]
    def api(path, **kwargs):
        if not kwargs:
            return dict(project_digest=sha256(b'p').hexdigest(), task_id=1, holdout_text_only=True, holdout_explicit_skill=True)
        calls.append((path,kwargs['body']))
        return {'ready':True} if path.endswith('-check') else {'case_count':2}
    def run(choice, project='p', texts=('独立甲','要求甲','独立乙','要求乙')):
        items=iter(texts)
        return collect_holdouts('1',project,api,lambda _:next(items),lambda *args,**kwargs:choice)
    assert '所属' in run(1,'q',()) and not calls
    assert '取消' in run(1,texts=('独立甲',None)) and not calls
    for choice in [None,0]:
        assert '没有锁定' in run(choice)
    assert all(route.endswith('-check') and 'real_holdouts' not in data for route,data in calls)
    assert '已锁定' in run(1)
    assert calls[-1][1]==dict(calls[-2][1],real_holdouts=True)
    assert calls[-1][1]['cases'][1]['skill_arguments']=='要求乙'


def test_holdout_collection_keeps_task_and_skill_arguments_separate():
    from hashlib import sha256
    from personal_ai.interfaces.cli.rsi import collect_holdouts
    answers = iter(['任务甲', '技能要求甲', '任务乙', '技能要求乙'])
    requests = []
    def api(path, **kwargs):
        if not kwargs:
            return {'project_digest': sha256(b'p').hexdigest(), 'task_id': 1,
                    'holdout_text_only': True, 'holdout_explicit_skill': True}
        requests.append((path, kwargs['body']))
        return {'ready': True} if path.endswith('-check') else {'case_count': 2}
    result = collect_holdouts('1', 'p', api, lambda label: next(answers), lambda *args, **kwargs: 1)
    assert '已锁定 2 份' in result
    body = requests[-1][1]
    assert body['cases'][0]['packet'] == '任务甲'
    assert body['cases'][0]['skill_arguments'] == '技能要求甲'


def test_holdout_retry_rechecks_both_and_needs_fresh_confirmation():
    from hashlib import sha256
    from personal_ai.interfaces.cli.rsi import collect_holdouts

    def run(choices, texts):
        calls = []
        answers = iter(texts)
        menus = iter(choices)

        def api(path, **kwargs):
            if not kwargs:
                return dict(project_digest=sha256(b'p').hexdigest(), task_id=1,
                            holdout_text_only=True, holdout_explicit_skill=False)
            batch = kwargs['body']['cases']
            calls.append([case['packet'] for case in batch])
            if path.endswith('/holdouts'):
                assert kwargs['body']['real_holdouts']
                return {'case_count': 2}
            issues = [{'index': i, 'reason': '重复'} for i, case in enumerate(batch, 1)
                      if case['packet'].startswith('旧')]
            return dict(ready=not issues, issues=issues, notice='检查结果')

        result = collect_holdouts('1', 'p', api, lambda _: next(answers), lambda *a, **kw: next(menus))
        return result, calls

    first = ['旧甲', '新乙']
    assert run([None], first)[1] == [first]
    assert run([1], first + ['取消'])[1] == [first]
    result, calls = run([1, 1, 0], first + ['旧丙', '新甲'])
    assert '没有锁定' in result and calls == [first, ['旧丙', '新乙'], ['新甲', '新乙']]
    result, calls = run([1, 1], ['旧甲', '旧乙', '新甲', '新乙'])
    assert '已锁定' in result and calls == [['旧甲', '旧乙'], ['新甲', '新乙'], ['新甲', '新乙']]


def test_holdout_status_explains_missing_adjacent_and_estimates_calls():
    from personal_ai.interfaces.cli.rsi import holdout_answer, holdout_query
    assert holdout_query('盲评还差什么')
    assert holdout_query('正式盲评大概要调用几次模型')
    assert '相近任务' in holdout_answer({'holdouts': {'case_count': 2}, 'replay_materials_digest': 'x',
                                           'replay_adjacent_cases': 0})
    estimate = holdout_answer({'holdouts': {'case_count': 2}, 'replay_adjacent_cases': 1}, '正式盲评大概要调用几次模型')
    assert '约 16 次模型调用' in estimate and '未申请额度' in estimate
    frozen = {'holdouts': {'case_count': 2}}
    assert '原评测进度' in holdout_answer(frozen | {'comparisons': [3]}, '盲评要调用几次')
    assert '无法再补交' in holdout_answer(frozen | {'candidate_digest': 'x'})
    assert '相近任务' in holdout_answer(frozen)
    assert '约 20 次' in holdout_answer(frozen | {'replay_adjacent_cases': 2}, '盲评要调用几次')
    assert not holdout_query('盲评还差什么，直接替我开始')


def test_adjacent_chat_only_freezes_confirmed_current_revision():
    from hashlib import sha256
    from personal_ai.interfaces.cli.rsi import adjacent_request, collect_adjacent
    assert adjacent_request('补一份类似的任务') and adjacent_request('再加一个同类例子')
    assert not adjacent_request('不要添加类似任务') and not adjacent_request('补一份类似的任务然后发布')
    scenarios = [dict(name=name, condition='核对'+name, delivery='正式稿') for name in ['正常', '异常']]
    info = dict(project_digest=sha256(b'p').hexdigest(), task_id=4, holdout_text_only=True,
                holdout_explicit_skill=True, candidate_rounds_used=1, candidate_started=False,
                validation_plan={'validation_cases': scenarios})
    writes = []
    def api(path, **kw):
        if not kw:
            return info
        assert path.endswith('/replay-materials')
        writes.append(kw['body'])
    def run(choices, project='p'):
        values = iter(['材料', '要求'])
        menu = iter(choices)
        return collect_adjacent('3', project, api, lambda _:next(values), lambda *a, **kw:next(menu))
    assert '所属' in run([], 'other')
    assert '取消' in run([0]) and '取消' in run([1, None]) and not writes
    assert '已锁定' in run([2, 1])
    assert writes[0]['scenario_bindings'] == {'原任务对照': '异常', '相近任务 1': '正常'}
    assert writes[0]['adjacent_cases'][0]['skill_arguments'] == '要求'
    info.update(candidate_started=True)
    assert '不能再补交' in run([]) and len(writes)==1


def test_blind_request_needs_revision_and_no_implicit_permission():
    from personal_ai.interfaces.cli.rsi import manage_revision
    from personal_ai.rsi.queries import change_request
    for text in ('开始盲评','帮我开始独立验证','现在跑一次正式盲评吧'):
        assert change_request(text,revision_context=True)==('blind',None)
        assert '先查看' in manage_revision(change_request(text,revision_context=True),'甲',[],None,None)
    assert change_request('开始技能修订12的正式盲评')==('blind','12')
    for text in ('先别开始盲评','开始盲评了吗？','开始盲评并自动发布','解释一下如何开始盲评'):
        assert not change_request(text,revision_context=True)
