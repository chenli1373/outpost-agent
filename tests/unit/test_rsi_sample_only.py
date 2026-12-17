import pytest, json
from test_package_candidates import setup, comparison_ready, replay_sources, failed_sample, publication_ready

@pytest.mark.parametrize('comparison_ready', [{'adjacent': [{'name':'另一种情况','packet':'核对另一项要求。'}]}], indirect=True)
def test_chat_sample_queue_preview_and_confirmation(setup, comparison_ready, tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.interfaces.cli.rsi import manage_revision
    from personal_ai.interfaces.cli.rsi import plan_request
    from personal_ai.runtime import RuntimeService
    from personal_ai.runtime.context import ContextBudget
    library,runtime,candidates,_,_=setup
    number,_=comparison_ready
    library.store.set_automatic_daily_limit(40)
    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000,4096)
    inbox=tmp_path/'inbox';inbox.mkdir(exist_ok=True)
    app=create_app(tmp_path,inbox,'test-token',Runner(tmp_path,'fixture','fixture',None),
        model_id='fixture',runtime_service=RuntimeService(runtime,lambda:None))
    with TestClient(app,headers={'Authorization':'Bearer test-token'}) as client:
        base=f'/skill-library/revisions/{number}'
        from personal_ai.interfaces.cli.rsi import revision_api
        for route in (base, base+'/release-check'):
            assert revision_api(client.get, '项目甲')(route).is_success
            denied=revision_api(client.get, '项目乙')(route)
            assert denied.status_code == 409 and set(denied.json()) == {'detail'}
            assert client.get(route).is_success
        from personal_ai.interfaces.cli.rsi import progress_path
        for pending in (False, True):
            local=client.get(progress_path('项目甲',pending)).json()
            foreign=client.get(progress_path('项目乙',pending)).json()
            assert any(item['id']==f'package:{number}' for item in local['items'])
            assert foreign['total']==0 and not foreign['items']
        path=base+'/sample-comparison'
        assert client.get(path,params={'project_key':'项目乙'}).status_code==409
        def api(route,method='GET',body=None):
            response=client.request(method,route,json=body)
            assert response.is_success,response.text
            return response.json()
        def run(yes):
            def choose(title,choices,details):
                assert '暂不' in choices[0] and '8 次' in str(details) and '不会自动发布' in str(details)
                return yes
            return manage_revision(plan_request('对比一下新旧做法',[str(number)]),'项目甲',[str(number)],api,choose)
        preview=api(path+'?project_key=项目甲')
        assert preview['call_limit']==8 and '另一项目' not in str(preview)
        assert '没有启动' in run(0) and '没有启动' in run(None)
        payload=dict(project_key='项目甲',confirmation=preview['confirmation'],allow_model_evaluation=True)
        library.store.set_automatic_daily_limit(42)
        assert client.post(path,json=payload).status_code==409
        with library.store.session() as db:
            assert not db.execute('SELECT 1 FROM evaluations').fetchone()
            assert not db.execute('SELECT 1 FROM skill_package_trial_versions').fetchone()
        saved=api(path+'?project_key=项目甲')
        payload['confirmation']=saved['confirmation']
        with library.store.session() as db:
            db.execute('update skill_package_revision_controls set authorized=0,epoch=epoch+1 where candidate=?',(number,))
        assert client.post(path,json=payload).status_code==409
        with library.store.session() as db:
            db.execute('update skill_package_revision_controls set authorized=1,epoch=epoch+1 where candidate=?',(number,))
        assert client.post(path,json=payload).status_code==409
        assert '已提交样稿对照' in run(1)
        assert '重复提交' in run(1)
        with library.store.session() as db:
            row,=db.execute('select request from evaluations').fetchall()
            request=json.loads(row[0])
            assert request['call_limit']==8 and request['sample_only'] and not request.get('include_holdouts') and request['include_adjacent']
            assert request['stop_on_review_failure'] and not db.execute('select 1 from skill_package_releases').fetchone()


def test_sample_no_automatic_retry_on_recovery(failed_sample):
    from personal_ai.application.package_evaluation import _digest
    comparisons, number, evaluation, payload = failed_sample
    request = payload['package_comparison_request']
    request['sample_only'] = True
    with comparisons.store.session() as db:
        db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload),evaluation))
        db.execute('UPDATE skill_package_comparisons SET request_digest=? WHERE evaluation=?', (_digest(request),evaluation))
    assert comparisons.assessments(number)[str(evaluation)]['status']=='candidate_failed'
    assert not comparisons.advance_sample_repair(number)
    assert comparisons.candidates.status(number)['execution']['state']=='reviewed'
    assert not comparisons.candidates.repair_history(number)


def test_sample_only_preserves_binding_under_project_policy(
        setup, publication_ready, tmp_path, monkeypatch):
    import asyncio
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.evaluation.read_replay import ReadReplay
    from personal_ai.runtime.context import ContextBudget
    library, _, candidates, _, _ = setup
    comparisons, number, evaluation, version = publication_ready
    with library.store.session() as db:
        payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation,)).fetchone()[0])
        from personal_ai.application.package_evaluation import _digest
        frozen = payload['package_comparison_request']
        frozen['sample_only'] = True
        db.execute('UPDATE skill_package_comparisons SET request_digest=? WHERE evaluation=?',(_digest(frozen),evaluation))
        db.execute("UPDATE evaluations SET status='running',request=?,payload=?,progress=0 WHERE id=?",
                   (json.dumps(frozen), json.dumps({'model': 'fixture', 'scope': str(tmp_path), 'total_cases': 1}), evaluation))
    class Runner(PiRunner):
        async def budget(self, **kwargs):
            return ContextBudget(32000, 4096)
        async def run(self, prompt, on_dispatch=None, **kwargs):
            on_dispatch()
            return WorkerResult(text='{"verdict":"pass","findings":[]}')
    async def execute(self, prompt, on_dispatch=None):
        on_dispatch()
        return WorkerResult(text='## 技术栈\n- Python')
    monkeypatch.setattr(ReadReplay, 'run', execute)
    monkeypatch.setattr('personal_ai.evaluation.runner.replay_environment', lambda: {'digest': 'fixture'})
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    asyncio.run(comparisons.execute(evaluation, frozen, resolve_runner=lambda _: (runner, 'fixture')))
    assert comparisons.evaluations.get(evaluation)['status']=='succeeded'
    assert comparisons.assessments(number)[str(evaluation)]['status']=='no_demonstrated_improvement'
    assert not candidates.status(number)['published']
    library.require_binding('项目甲', frozen['versions'][0])
    from hashlib import sha256
    from personal_ai.persistence.database import StateConflict
    digest = sha256('项目甲'.encode()).hexdigest()
    read = comparisons.sample_outputs
    with pytest.raises(StateConflict):
        read(number, evaluation, 'wrong')
    with pytest.raises(StateConflict):
        read(number, evaluation+1, digest)
    with library.store.session() as db:
        payload = json.loads(comparisons.evaluations.read(db, evaluation)['payload'])
    case = payload['cases'][0]
    def save():
        with library.store.session() as db:
            db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation))
    case.update(artifacts={'a':'新稿','b':'旧稿'}, mapping={'a':'candidate','b':'baseline'})
    save()
    assert read(number, evaluation, digest) == {'evaluation':evaluation,'pairs':[{'baseline':'旧稿','candidate':'新稿'}]}
    case['mapping'] = {'a':'baseline','b':'candidate'}
    save()
    assert read(number, evaluation, digest)['pairs']==[{'baseline':'新稿','candidate':'旧稿'}]
    for key, value in [('split','holdout'),('output_files',['draft.txt']),('artifacts',['oops'])]:
        original=dict(case)
        case[key]=value
        save()
        with pytest.raises(StateConflict):
            read(number, evaluation, digest)
        case.clear();case.update(original)
    save()
    monkeypatch.setattr(candidates,'frozen_holdouts',lambda *args: True)
    with pytest.raises(StateConflict,match='盲评'):
        read(number, evaluation, digest)


def test_questions_do_not_start_collection_or_unrelated_actions():
    from personal_ai.interfaces.cli.rsi import holdout_query, holdout_request, plan_request
    from personal_ai.rsi.queries import change_request
    for prompt in ('准备几份独立任务？','准备几个独立样例','要准备多少份正式验证材料？','材料准备好了吗？'):
        assert holdout_query(prompt) and not holdout_request(prompt)
    assert holdout_request('帮我准备2份正式验证材料')
    for prompt in ('现在核对','现在评分','现在开始打分','暂停技能修订1？','开始生成方案？'):
        assert not change_request(prompt,revision_context=True)
    assert not plan_request('对比一下新旧做法',[])
    assert not plan_request('先别对比一下新旧做法',['1'])

def test_outputs_context_and_terminal():
    from hashlib import sha256
    from personal_ai.interfaces.cli.rsi import plan_request, manage_revision
    assert not plan_request('看看新旧样稿', [])
    info = dict(project_digest=sha256(b'p').hexdigest(),status='reviewed',holdouts=True,
                comparison_assessments={'2':dict(current_candidate=True,verified_review=True,text_samples=True,metrics=True)})
    calls=[]
    def api(path):
        calls.append(path)
        return info if '?' not in path else dict(pairs=[dict(baseline='旧\x1b',candidate='新\u202e')])
    request = plan_request('我想看看修改前后的回答',['1'])
    assert '匿名' in manage_revision(request,'p',['1'],api,None) and len(calls)==1
    info['holdouts']=False
    result=manage_revision(request,'p',['1'],api,None)
    assert '原方法  旧' in result and '新方法  新' in result and '\x1b' not in result and '\u202e' not in result

@pytest.mark.parametrize('comparison_ready', [{'prepare_only': True, 'inline': '原案入口'}], indirect=True)
def test_paused_plan_reconfirmation(setup, comparison_ready, replay_sources):
    from personal_ai.persistence.database import StateConflict
    _, _, candidates, _, _ = setup
    number, selection = comparison_ready
    candidates.authorize_execution(number, selection, 6, plan_only=True)
    candidates.finish_execution(candidates.claim_execution(), 'planned')
    candidates.freeze_replay_materials(number, replay_sources[1])
    original=candidates.status(number)['execution']
    candidates.revoke_execution(number,expected_epoch=original['epoch'])
    paused=candidates.status(number)['execution']
    assert not paused['authorized'] and paused['generation_digest'] != original['generation_digest']
    with pytest.raises(StateConflict):
        candidates.authorize_execution(number, selection, 6, resume_digest=original['generation_digest'])
    candidates.authorize_execution(number, selection, 6, resume_digest=paused['generation_digest'])
    with pytest.raises(StateConflict):
        candidates.authorize_execution(number, selection, 6, resume_digest=paused['generation_digest'])
