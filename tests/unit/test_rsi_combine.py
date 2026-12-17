from personal_ai.rsi.queries import change_request
from personal_ai.rsi.comparison import assess_objectives, compare_samples, complementary_rounds


def test_scope():
    for query in ('把这两种方案的优点结合起来试试','两套方法合并一下','将前两轮做法合起来'):
        assert change_request(query,revision_context=True)==('combine',None)
        assert change_request(query) is None
    assert change_request('把两份文件合并一下',revision_context=True) is None


def test_combine():
    def row(n,tokens,elapsed):
        cost=dict(attempted_dispatches=4,tokens=tokens,elapsed_call_seconds=elapsed,rejected=0)
        return dict(round=n,verified_review=True,program_checks=dict(status='passed'),status='no_demonstrated_improvement',
                    metrics=dict(candidate=cost,baseline=cost.copy(),cases=[dict(change='both_passed')]))
    a,b=row(1,100,2),row(2,120,1)
    results={'4':a,'5':b}
    compare_samples(results,dict.fromkeys(results,'same'))
    assert complementary_rounds(a,b,'4')
    assert not complementary_rounds(a,b,'7')
    assert not complementary_rounds(dict(a,verified_review=False),b,'4')
    trials=[dict(evaluation=4,next_evaluation=5,objective='time'),dict(evaluation=5,next_evaluation=6,objective='combine')]
    for tokens,elapsed,expected in [(95,1,'improved'),(105,1,'mixed'),(None,1,'unverified')]:
        results['6']=row(3,tokens,elapsed)
        compare_samples(results,dict.fromkeys(results,'same'))
        assess_objectives(results,iter(trials))
        assert results['6']['combination_result']['status']==expected
    results['6']['metrics']['candidate']['rejected']=1
    compare_samples(results,dict.fromkeys(results,'same'))
    assess_objectives(results,trials)
    assert results['6']['combination_result']['status']=='failed'
    b['metrics']['candidate']['tokens']=99
    compare_samples(results,dict.fromkeys(results,'same'))
    assert not complementary_rounds(a,b,'4')


def test_stage_costs_and_crossing_strengths():
    from personal_ai.rsi.comparison import stage_costs
    cases=[dict(mapping=dict(a='candidate',b='baseline')),dict(mapping=dict(a='baseline',b='candidate'))]
    calls=[dict(attempt=i,arm=arm,stage=stage,tokens=i*10,elapsed_seconds=1,tokens_partial=False)
           for i in [1,2] for arm in 'ab' for stage in ['Execution','Review']]
    data=stage_costs(cases,calls)
    assert data['candidate']['Execution'][0]['tokens']==10
    assert stage_costs(cases,calls[:-1]) is None
    assert stage_costs(cases,[dict(calls[0],tokens_partial=True),*calls[1:]]) is None
    a=dict(round=1,verified_review=True,metrics=dict(stages=data,candidate={}))
    calls[0]['tokens']=15
    calls[6]['tokens']=12
    b=dict(round=2,verified_review=True,peer_costs={'7':'lower'},metrics=dict(stages=stage_costs(cases,calls),candidate={}))
    assert complementary_rounds(a,b,'7')
    assert not complementary_rounds(a,b,'8')


def test_repeated_regression_requires_match():
    from personal_ai.rsi.comparison import repeated_regression
    def case(name,verdict,baseline='pass'):
        return dict(name=name,split='regression',mapping=dict(a='candidate',b='baseline'),
                    reviews=dict(a=dict(verdict=verdict),b=dict(verdict=baseline)))
    def run(a,b):
        return dict(cases=[a,b],manifest=dict(real_holdouts=False),runtime_environment=dict(digest='v'),
                    dispatch_conditions=dict(tools=[],contexts=[dict(baseline='b',candidate='c')]),
                    package_comparison_request=dict(model='m',budget={'limit':2},call_limit=20,
                    signature=dict(materials='m',rules='r',plan='p',conditions='c',packages=dict(baseline='b'),dialogues=dict(baseline='b'))))
    first=run(case('a','revise'),case('b','pass'))
    assert repeated_regression(first,first)
    assert not repeated_regression(first,run(case('a','pass'),case('b','revise')))
    assert not repeated_regression(first,run(case('a','revise','revise'),case('b','pass')))
    assert not repeated_regression(first,run(case('a','missing_evidence'),case('b','pass')))
    assert not repeated_regression(first,dict(first,runtime_environment=dict(digest='other')))
    assert not repeated_regression(first,dict(first,manifest=dict(real_holdouts=True)))


def test_combination_reason_matches_decision():
    from personal_ai.rsi.comparison import combination_assessment
    def row(n,tokens,seconds):
        return dict(round=n,verified_review=True,cost_frontier=True,
                    metrics=dict(candidate=dict(tokens=tokens,elapsed_call_seconds=seconds,attempted_dispatches=4)))
    first=row(1,5977,7.372)
    second=dict(row(2,6463,10.346),peer_costs={'1':'higher'})
    ok, reason=combination_assessment(first,second,'1')
    assert not ok and '多用了 486 Token' in reason and '耗时多了 2.974 秒' in reason
    ok, reason=combination_assessment(first,dict(row(2,5800,9),peer_costs={'1':'tradeoff'}),'1')
    assert ok and '少用了 177 Token' in reason and '耗时多了 1.628 秒' in reason
    ok, reason=combination_assessment(first,second,'3')
    assert not ok and '还缺少' in reason and 'Token' not in reason
