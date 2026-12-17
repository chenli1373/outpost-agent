import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, AsyncMock

import pytest

from personal_ai.adapters.pi.runner import WorkerResult
from personal_ai.application.calendar_tasks import CalendarTasks, ScheduledNetworkGateway, SHANGHAI
from personal_ai.capabilities.network import NetworkGateway, WEB_FETCH_TOOL
from personal_ai.domain.calls import ToolCall, ToolResult
from personal_ai.persistence.database import Store
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import PiModelAdapter, RuntimeService, RuntimeStore
from personal_ai.runtime.report_search import ReportSearch
from personal_ai.runtime.web_evidence import complete_excerpts, web_sources

URL='https://example.org/p?a=1#original'
DAY='2026-12-06'


def receipt(hits):
    return '外部参考资料\n'+json.dumps({'results': hits})


def test_priority_keeps_rank_and_all_original_urls():
    hits=[dict(url=URL+str(i),title='misc',content='x'*6000,summary='other') for i in range(11)]
    hits[2]={'duplicate_of_rank':1}
    hits[-1].update(title='Example-123',content='y'*3800)
    hits[1].update(content='',summary='title only')
    raw=receipt(hits)
    shown=json.loads(ReportSearch('A'*80+' Example-123').view(raw,'query').split('\n')[1])['results']
    assert [h.get('url') for h in shown]==[h.get('url') for h in hits]
    assert shown[2]==hits[2] and shown[1]['summary']=='title only'
    assert shown[-1]['content']==hits[-1]['content'] and 'summary' not in shown[-1]
    assert sum(len(h.get('content','')) for h in shown)<=18000
    assert hits[0]['content'].startswith(shown[0]['content']) and shown[0]['正文节选']


def test_task_cache_checks_authorization_limits_and_exact_versions():
    body='材料'*1800
    cache=ReportSearch('topic')
    raw=receipt([dict(url=URL,content=body),dict(url=URL+'2',content='x'*6000)])
    cache.view(raw,'q')
    assert ReportSearch('').expand(URL,10000) is None
    assert cache.expand(URL[:-1],10000) is None
    upstream=Mock(execute=AsyncMock(return_value=ToolResult('ok','fresh')))
    gate=ScheduledNetworkGateway(upstream,Mock(),1,1,lambda:False,report_search=cache)
    def fetch(**args):
        return asyncio.run(gate.execute(ToolCall('id','web_fetch',args),WEB_FETCH_TOOL))
    assert fetch(url=URL).status=='denied'
    gate.authorized=lambda:True
    assert fetch(urls=[URL,'https://example.org/other']).status=='failed'
    result=fetch(url=URL)
    assert result.data['from_search'] and body in result.summary
    assert list(web_sources('web_fetch',result.summary,result.data))==[(URL,body,'')]
    upstream.execute.assert_not_called()
    assert fetch(url=URL).summary=='fresh'
    assert fetch(url=URL+'2',max_bytes=1024).summary=='fresh'
    for replacement in [receipt([dict(url=URL,content='new')]),receipt([dict(url=URL,content='a'*6000),dict(url=URL,content='b'*6000)])]:
        cache=ReportSearch('')
        cache.view(raw,'q');cache.view(replacement,'q')
        assert cache.expand(URL,10000) is None


@pytest.mark.parametrize('bad',['. Other model: 32B',' 132B',' 32B. Model size reported 32B',' not 32B',' 32B'])
def test_reject_unrelated_numbers_and_cross_version(bad):
    q='Model size reported';date='Published on '+DAY
    pages=[q+bad,date] if bad==' 32B' else [date+' '+q+bad]
    assert not complete_excerpts([date,q],'32B',pages,event_date=DAY,window=None)


def test_partial_preserves_good_items_and_repairs_only_adjacent_evidence():
    q='Published on';m='Model size reported';title='Model size reported 32B'
    pages={URL:[q+' '+DAY+' '+title],URL+'2':[q+' '+DAY]}
    items=[dict(date=DAY,url=URL,evidence=[q,m],markdown='实测 32B'),
           dict(date=DAY,url=URL+'2',evidence=q+' '+DAY,markdown='合格条目'),
           dict(date=DAY,url=URL+'3',evidence=q+' '+DAY,markdown='错误 660B')]
    state,text=CalendarTasks._ai_module(dict(status='completed',items=items),pages,'2026-11-30','2026-12-07',12,require_date=True)
    assert state=='insufficient' and '32B' in text and '合格条目' in text
    assert '660B' not in text and text.count('复核引文')==1


def test_scheduler_pi_bridge_and_local_expansion(tmp_path):
    async def run():
        store=Store(tmp_path/'state.sqlite3');store.set_automatic_daily_limit(5)
        runtime=RuntimeStore(store);calendar=CalendarTasks(store,tmp_path)
        now=datetime.now(SHANGHAI);day=(now-timedelta(days=1)).date().isoformat()
        date='Published on '+day
        quote='Training was accelerated by'
        body='x'*9300+' '+date+' '+quote+' 3.23x.'
        client=Mock();client.search.return_value={'results':[dict(url=URL,content=body,title='Study')]}
        seen=[]
        class Runner:
            async def run(self,prompt,on_dispatch=None,*,extra_env=None,on_event=None):
                for tool,args in [('web_search',dict(query='study',need_content=True)),('web_fetch',dict(url=URL))]:
                    reader,writer=await asyncio.open_connection(extra_env['PERSONAL_AI_TOOL_HOST'],int(extra_env['PERSONAL_AI_TOOL_PORT']))
                    try:
                        msg=dict(id='bridge',tool_call_id=tool,tool=tool,arguments=args,token=extra_env['PERSONAL_AI_MCP_TOKEN'])
                        writer.write((json.dumps(msg)+'\n').encode());await writer.drain()
                        result=json.loads(await asyncio.wait_for(reader.readline(),timeout=5))['result']
                        seen.append(result)
                    finally:
                        writer.close();await writer.wait_closed()
                item=dict(date=day,url=URL,source_type='primary',kind='brief',evidence=[date,quote],markdown='训练提速 3.23 倍')
                return WorkerResult(text=json.dumps(dict(status='completed',items=[item])),tokens=12)
        service=RuntimeService(runtime,lambda:PiModelAdapter(Runner()),gateway_factory=lambda:NetworkGateway(deepseek=client),
                               policy_factory=PolicyReview,permission_factory=PermissionBroker)
        spec=dict(kind='task',title='test',text='查阅论文 Study',period_days=1,report_source='web',repeat_seconds=None,
                  window=3600,expires=now.timestamp()+5000,time_limit=300,network=True,model=None,model_calls=4,tool_calls=2)
        number=calendar.create(spec,now.timestamp()-1,'web')['id']
        await calendar.tick(service,now.timestamp(),free=True,validate_model=lambda _:None)
        task=calendar.history(number)[0]['task_id'];await service.wait(task)
        await calendar.tick(service,now.timestamp(),free=True,validate_model=lambda _:None)
        run=calendar.history(number)[0]
        assert len(seen)==2 and quote not in seen[0]['text'] and quote in seen[1]['text'],seen
        assert run['status']=='completed' and run['tool_calls']==2
        client.fetch.assert_not_called();client.search.assert_called_once()
        assert body in calendar._read_sources(runtime.latest_session(task)['id'])[URL]
        for path in run['files'].values():
            text=Path(path).read_text();assert '3.23' in text and '复核引文' in text
    asyncio.run(run())


def test_split_only_verbatim_contiguous_long_quote():
    q='Published on 2026-12-06 ' + 'x'*55+' 3.23x'
    parts=complete_excerpts(q,'3.23倍',[q],event_date=DAY,window=None)
    assert len(parts)==2 and all(12<=len(v)<=80 for v in parts)
    assert not complete_excerpts(q,'3.23倍',[' something else '.join(parts)],event_date=DAY,window=None)
    assert not complete_excerpts(q,'3.23倍',parts,event_date=DAY,window=None)
    assert not complete_excerpts(q,'3.23倍',[q.replace('3.23x','3.16x')],event_date=DAY,window=None)


def test_split_must_not_hide_negation():
    quote='Published on 2026-12-06 '+'x'*20+' not open source '+ 'y'*35
    assert not complete_excerpts(quote,'已开源',[quote],event_date=DAY,window=None)


def test_missing_numeric_anchor_only_when_unambiguous():
    base = 'https://example.org/page?a=1'
    hit = {'url': base+'#1', 'content': 'z'*9000}
    cache = ReportSearch('')
    cache.view(receipt([hit]), '')
    assert cache.expand(base+'#2', 10000) is None
    assert cache.expand(base.replace('a=1','a=2'), 10000) is None
    result = cache.expand(base, 10000)
    assert result.data['read_urls'] == [hit['url']]
    assert cache.expand(hit['url'], 10000) is None
    cache = ReportSearch('')
    cache.view(receipt([hit,hit | {'url':base+'#2'}]), '')
    assert cache.expand(base,10000) is None


def test_negated_comparison_in_report():
    from personal_ai.runtime.web_evidence import supported_item
    quote = 'The model is competitive with the baseline.'
    assert supported_item(quote,'有竞争力，这不等同于持平或超越。',[quote])
    assert not supported_item(quote,'有竞争力，这不等同于持平或超越。另一个测试中持平。',[quote])


def test_parallel_search_finishes_before_dependent_read():
    from personal_ai.capabilities.network import DEEPSEEK_SEARCH_TOOL
    class Adapter(PiModelAdapter):
        async def _execute_reviewed_mcp(self, request, binding, reader):
            if binding.pi_name == 'web_search':
                await asyncio.sleep(0.01)
                self.report_search.view(receipt([dict(url=URL,content='z'*9000)]),'')
            else:
                assert self.report_search.expand(URL, 10000) is not None
    async def run():
        adapter=Adapter(object());adapter.report_search=ReportSearch('')
        await asyncio.gather(*(adapter._execute_mcp({},tool,None) for tool in (DEEPSEEK_SEARCH_TOOL,WEB_FETCH_TOOL)))
    asyncio.run(run())


def test_discussing_license_scope_does_not_assert_open_source():
    from personal_ai.runtime.web_evidence import supported_item
    quote='We release the model weights.'
    assert supported_item(quote,'不能将开放权重与代码开源混为一谈。',[quote])
    assert not supported_item(quote,'不能将开放权重与代码开源混为一谈。该代码已开源。',[quote])


def test_compact_report_can_still_recover_hidden_content():
    hits=[dict(url=URL+str(i),title='topic',content='z'*6000) for i in range(12)]
    view=ReportSearch('topic',compact=True)
    rows=json.loads(view.view(receipt(hits),'topic').split('\n')[1])['results']
    assert sum(len(row['content']) for row in rows)<=9000
    assert [r['url'] for r in rows]==[r['url'] for r in hits]
    assert 'z'*6000 in view.expand(hits[-1]['url'],16384).summary


def test_quote_count_is_enforced_before_internal_splitting():
    quotes=['Published on 2026-12-06', 'word '*23]+[f'Evidence segment {i}' for i in range(10)]
    page=' '.join(q.strip() for q in quotes)
    assert complete_excerpts(quotes,'数据',[page],event_date=DAY,window=None)
    assert not complete_excerpts(quotes+[quotes[-1]],'数据',[page],event_date=DAY,window=None)


def test_verb_repairs_only_with_unique_exact_suffix():
    date='Published on 2026-12-06'
    suffix='3.2x fewer forward passes than a conventional method'
    def recover(page):
        return complete_excerpts([date,'requiring '+suffix],'3.2倍',[date+' '+page],event_date=DAY,window=None)
    assert recover('steps require '+suffix)[1]=='require '+suffix
    assert not recover('steps do not require '+suffix)
    assert not recover('steps require '+suffix.replace('3.2','2.3'))
    assert not recover(('steps require '+suffix)*2)


def test_contiguous_comparison_requires_same_body_and_positive_claim():
    a='On 2026-12-06 the method achieves stronger results'
    b='than conventional baselines'
    def recover(*pages):return complete_excerpts([a,b],'优于基线',pages,event_date=DAY,window=None)
    assert recover(a+' and better out-of-distribution performance '+b)
    assert not recover(a+' and not better performance '+b)
    assert not recover(a+' and better performance ',b)
    assert not recover(a+'. Other methods have better performance '+b)


def test_changelog_year_bound_to_one_heading_and_entry():
    from personal_ai.runtime.web_evidence import supported_item
    q=['### December, 2026','Dec 6 Feature Launch','subscribed customers receive notifications']
    def accepts(text):return supported_item(q,'通知更新',[text],event_date=DAY)
    assert accepts(' '.join(q))
    assert not accepts(' ### December, 2025 '.join(q))
    assert not accepts(' '.join(q[:2])+' Dec 5 Update '+q[2])
    assert not accepts(' '.join(q).replace('Dec 6','Dec 5'))
