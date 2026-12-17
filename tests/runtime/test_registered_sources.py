import asyncio
import time
from types import SimpleNamespace
from dataclasses import replace
from pathlib import Path
import pytest
from personal_ai.application.calendar_tasks import CalendarTasks
from personal_ai.application.scheduled_reports import bind_source, model_request
from personal_ai.skills.scheduled.contracts import Source, Execution, registry
from personal_ai.skills.scheduled.catalog import SOURCES, report_options
from personal_ai.persistence.database import Store
from personal_ai.runtime import RuntimeStore

class Inventory:
    def prepare(self, spec, due, now): return {'payload': {'quantity': 4}}
    def transform_result(self,spec,inputs,result):return {'count':result['quantity']}
    def prompt(self,spec,inputs): return str(inputs['count'])

entry=Source('inventory','库存',lambda _:Inventory(),lambda *a: {},lambda *a: [],lambda _:Execution(transform='convert',markdown=True))

def test_registry_permissions():
    with pytest.raises(ValueError):registry(entry,entry)
    with pytest.raises(ValueError):registry(replace(entry,key='../bad'))
    with pytest.raises(ValueError):entry.check(True,1,None)
    with pytest.raises(ValueError):entry.check(False,1,None)
    with pytest.raises(ValueError):entry.check(False,0,SimpleNamespace(script=True))
    assert report_options('按以下材料整理：GitHub 周报需要联网',r'\d+',int)=={'report_source':'provided'}
    assert 'provided' in SOURCES

@pytest.mark.parametrize('mode',['ready','missing','revision','broken','removed','revoked'])
def test_extension(tmp_path,mode):
    store=Store(tmp_path/'db');RuntimeStore(store);now=time.time();called=[]
    async def execute(binding,payload,authorize):
        assert authorize();called.append(binding)
        if mode=='broken':raise ValueError()
        return payload
    skills=SimpleNamespace(execute=execute,install_template=lambda name:dict(alias=name,script=True))
    cal=CalendarTasks(store,tmp_path,skills=skills,catalog=registry(entry))
    spec=dict(kind='task',text='inventory',title='库存',repeat_seconds=None,expires=now+600,window=300,time_limit=30,report_source='inventory',network=False)
    bind_source(skills,entry,spec)
    plan=cal.create(spec,now,'a')['id']
    if mode=='revision':cal.catalog[entry.key]=replace(entry,revision=2)
    if mode=='removed':cal.catalog.clear()
    if mode=='missing':cal.sources[entry.key].prepare=lambda *_:{'missing':'没有材料'}
    if mode=='revoked':cal.control(plan,'pause')
    async def run():
        await cal.tick(None,now,free=False,validate_model=None)
        await asyncio.gather(*cal.jobs.values())
    asyncio.run(run());history=cal.history(plan)
    if mode=='ready':
        assert called==[spec['transform']]
        import json
        row=cal._enqueue(now)[0];spec=json.loads(row['spec'])
        assert model_request(skills,spec,cal.sources[entry.key],entry,spec['inputs'])=='4'
        files,partial,_=cal._task_report(row,spec,'共 4 件',{})
        assert not partial and '共 4 件' in Path(files['markdown']).read_text()
    elif mode=='revoked':assert not history and not called
    elif mode=='broken':assert history[0]['reason']=='script_failed'
    elif mode=='missing':assert history[0]['status']=='partial' and not called
    else:assert history[0]['reason']=='source_unavailable' and not called


def test_removed_source_does_not_block_reminder(tmp_path):
    store=Store(tmp_path/'db'); RuntimeStore(store); now=time.time()
    cal=CalendarTasks(store,tmp_path,skills=object(),catalog=registry(entry))
    spec=dict(kind='task',text='t',title='t',repeat_seconds=None,expires=now+600,window=300,time_limit=30)
    first=cal.create(spec|{'report_source':'inventory'},now,'first')['id']
    second=cal.create(spec|{'kind':'reminder'},now,'second')['id']
    cal.catalog.clear()
    asyncio.run(cal.tick(None,now,free=False,validate_model=None))
    assert cal.history(first)[0]['reason']=='source_unavailable'
    assert cal.history(second)[0]['status']=='reminded'
