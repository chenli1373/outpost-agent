import asyncio
from pathlib import Path
import time
import pytest

from personal_ai.application.calendar_tasks import CalendarTasks
from personal_ai.application.scheduled_skills import ScheduledSkills
from personal_ai.interfaces.cli.calendar import calendar_intent,show_calendar
from personal_ai.persistence.database import Store,StateConflict
from personal_ai.runtime.docker_sandbox import DockerSandbox
from personal_ai.skills.library import SkillLibrary
from personal_ai.runtime import RuntimeStore


def make(tmp_path):
    store=Store(tmp_path/'db');RuntimeStore(store)
    skills=ScheduledSkills(SkillLibrary(store), DockerSandbox.from_environment(state=tmp_path))
    return CalendarTasks(store,tmp_path,skills=skills)


def test_alias_and_dependency():
    for prefix in ('用技能 brief','用 $brief','用脚本 brief','调用脚本 $brief'):
        plans=[]
        def api(path, **kwargs):
            if 'body' in kwargs:plans.append(kwargs['body'])
            if '/skill?' in path:
                assert 'alias=brief' in path
                return dict(script='script=True' in path,digest='a'*64,alias='brief')
            return {'current':{'alias':'relay'},'limit':3,'used':0,'id':9}
        show_calendar(api,calendar_intent('每天上午九点帮我等计划2完成后'+prefix+' 整理摘要'),display=lambda *_:None,confirm=lambda:True)
        assert plans[0]['after_plan']==2 and plans[0]['skill']['script']==('脚本' in prefix)
        assert plans[0]['text']=='整理摘要' and not plans[0]['network']
        assert (plans[0]['model_alias'] is None)==('脚本' in prefix)


def test_user_skill_revocation_and_version_change(tmp_path):
    cal=make(tmp_path);src=tmp_path/'brief';src.mkdir();f=src/'SKILL.md';f.write_text('---\nname: brief\ndescription: 提纲\n---\n生成提纲')
    lib=cal.skills.library;lib.install_local(src)
    binding,_=cal.skills.resolve('brief');assert '生成提纲' in cal.skills.prompt(binding,'工作')
    with pytest.raises(StateConflict):cal.skills.resolve('brief',True)
    f.write_text(f.read_text()+'和正文');lib.install_local(src)
    with pytest.raises(StateConflict):cal.skills.check(binding)
    other,_=cal.skills.resolve('brief');lib.uninstall(other['version'])
    with pytest.raises(StateConflict):cal.skills.check(other)


def test_script_lifecycle_wait_dedupe_state_and_cancel(tmp_path):
    cal=make(tmp_path);now=time.time();called=[]
    async def execute(binding,payload,authorize):
        assert authorize();called.append(payload['state']);return {'markdown':'# 完成','state':42}
    cal.skills.execute=execute
    spec=dict(kind='task',repeat_seconds=None,window=3600,time_limit=30,expires=now+1000,skill={'script':True},title='训练',text='训练')
    with pytest.raises(StateConflict):cal.create(spec|dict(after_plan=100),now,'x')
    parent=cal.create(spec|dict(kind='reminder',skill=None),now+1,'a')['id']
    child=cal.create(spec|dict(after_plan=parent),now,'b')['id']
    async def run():
        async def tick(ts):await cal.tick(None,ts,free=False,validate_model=None)
        await tick(now);assert cal.history(child)[0]['reason']=='waiting_for_parent'
        await tick(now+2);await tick(now+3);await tick(now+4)
        await asyncio.gather(*cal.jobs.values());assert called==[None]
        row=cal.history(child)[0];assert row['status']=='completed' and row['model_calls']==0
        assert Path(row['files']['markdown']).read_text()=='# 完成'
        cal.run_now(child,now+5,'manual');await tick(now+6);await asyncio.gather(*cal.jobs.values())
        assert called==[None,42]
        cal.control(child,'cancel')
        with cal.store.session() as db:assert not db.execute('SELECT * FROM calendar_state').fetchall()
    asyncio.run(run())


def test_rank_real_sandbox(tmp_path):
    cal=make(tmp_path);binding=cal.skills.install_template('github-star-tracker')
    prev=[['2','9007199254740993'],['1','9007199254740992'],['3','5']]
    data=dict(limit=2,baselines=[[],prev],current=[['1','9007199254740993'],['2','9007199254740995'],['3','6']])
    result=asyncio.run(cal.skills.execute(binding,data,lambda:True))
    assert result=={'index':1,'ids':['2','1']}


def test_daily_first_online_offline_restart(tmp_path):
    from datetime import datetime
    from personal_ai.application.calendar_tasks import SHANGHAI
    created=[]
    def api(path,**kwargs):
        created.append(kwargs['body']);return {'id':1}
    intent=calendar_intent('每天首次启动 Outpost 后提醒我查看计划')
    show_calendar(api,intent,display=lambda _:None,confirm=lambda:True)
    spec=created[0];due=datetime.fromisoformat(spec['due']).timestamp()
    assert spec['daily_available'] and spec['repeat_seconds']==spec['window']==86400
    assert datetime.fromtimestamp(due,SHANGHAI).hour==0
    spec.update(expires=due+864000,title='查看计划')
    cal=make(tmp_path);plan=cal.create(spec,due,'daily')['id']
    for day in (0,0,3,3):
        cal=CalendarTasks(cal.store,tmp_path)
        asyncio.run(cal.tick(None,due+day*86400+35000,free=False,validate_model=None))
    assert [r['status'] for r in cal.history(plan)]==['reminded','missed','reminded']


def test_cancel_during_script(tmp_path):
    cal=make(tmp_path);now=time.time()
    spec=dict(kind='task',repeat_seconds=None,window=3600,time_limit=30,expires=now+1000,skill={'script':True},title='训练',text='训练')
    number=cal.create(spec,now,'a')['id']
    async def execute(binding,payload,authorize):
        assert authorize();cal.control(number,'cancel');assert not authorize()
        return {'markdown':'未授权结果','state':42}
    cal.skills.execute=execute
    async def run():
        await cal.tick(None,now,free=False,validate_model=None)
        await asyncio.gather(*cal.jobs.values())
    asyncio.run(run());assert cal.history(number)[0]['status']=='cancelled'
    assert not (tmp_path/'scheduled').exists()


def test_last_reserved_page_is_not_complete_until_committed(tmp_path,monkeypatch):
    from personal_ai.skills.scheduled import repository_counts as counts
    monkeypatch.setattr(counts,'MAX_REQUESTS',2)
    stars=counts.GithubStars(tmp_path/'counts.db');now=1797216550
    allow=lambda _:True
    def fetch(day,index):
        if index==1 and day.day==14:
            assert stars.comparison(now+10,7,5,wait=False)==(False,None)
        return [(index+1, 'org/name'+str(index), day.day*index+10,'')]
    for moment in [now-604800,now-604790,now,now+10]:
        stars.step(allow,clock=lambda:moment,fetch=fetch,sample_authorized=allow,legacy_authorized=lambda _:False)
    ready,report=stars.comparison(now+11,7,5,wait=True)
    assert ready and report['coverage']==2 and report['top'][0]['id']==2


def test_sampling_is_offline_and_bounded(tmp_path):
    cal=make(tmp_path);source=cal.sources['github_stars']
    assert source.sampling_template == source.template == 'github-star-tracker'
    skill=cal.skills.install_template(source.sampling_template)
    result=asyncio.run(cal.skills.execute(skill,{'day':'2026-12-14'},lambda:True))
    validate=cal.sources['github_stars'].validate_pages
    pages=validate(result);assert pages[0]==('>=2026-11-14',1) and pages[-1][1]==10
    for entry in ({'page':11},{'created':'<2026-11-14 private:true'},{'url':'https://example.org'}):
        bad=[result['pages'][0]|entry,*result['pages'][1:]]
        with pytest.raises(ValueError):validate(dict(pages=bad))
