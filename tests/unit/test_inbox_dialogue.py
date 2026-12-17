import asyncio
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from personal_ai.application import inbox_dialogue as talk
from personal_ai.application.inbox_archive import InboxArchive
from personal_ai.adapters.wechat import ClawBot
from personal_ai.interfaces.cli.chat import runtime_chat
from personal_ai.interfaces.wechat import WeChatConnector, WeChatInbound
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.runtime import RuntimeStore, RuntimeService, ModelTurn


@pytest.fixture
def box(tmp_path):
    root = tmp_path / 'inbox'
    root.mkdir()
    return InboxArchive(root, Store(tmp_path/'test.sqlite3'))


def test_wechat_expiry_only_removes_transport_authority(box):
    box.receive_wechat('文件.pdf', b'original', 'binding:1:0')
    box.defer([1])
    box.expire_wechat(now=datetime.now().astimezone()+timedelta(days=8))
    with pytest.raises(ValueError):
        box.wechat_copy('binding', '文件.pdf', max_bytes=40)
    assert Path(box.list(None)[0]['path']).read_bytes()==b'original'
    assert box.document_copy('binding', 1, '文件.pdf', max_bytes=30)==b'original'
    with pytest.raises(ValueError):
        box.document_copy('other', 1, '文件.pdf', max_bytes=30)


@pytest.mark.parametrize('text', ['刚才那个文件', '上周我发给你的那个机器人实验数据还在吗？','昨天微信发给你的那个表格','帮我把刚才电脑上放进去的几个表格合并一下','有哪些待处理的文件','看看收件箱'])
def test_find(text):
    assert talk.lookup(text)


@pytest.mark.parametrize('text', ['把刚才的比较结果修改一下，加上两个月的总额和环比，保留原报告。','优化收件箱功能','怎么用收件箱','帮我写个报告','微信登录','今天的天气怎么样','昨天的文件管理系统怎么设计'])
def test_ignore(text):
    assert not talk.lookup(text)


def test_keywords():
    data = [{'name':'机器人实验数据.xlsx'}, {'name':'其他.xlsx'}, {'name':'机器人.pdf'}]
    assert talk.narrow('上周我发给你的那个机器人实验数据还在吗？',data) == data[:1]
    assert talk.narrow('帮我把刚才电脑上放进去的几个表格合并一下',data) == data[:2]
    assert talk.selection('第二个，帮我总结一下') == (1,'帮我总结一下')
    assert talk.action('先别总结')=='show'
    assert talk.action('总结结果在哪')=='history'


def test_cli_choices(box,monkeypatch,capsys):
    for name in ['甲.txt','乙.txt']:
        path=box.root/name
        path.write_text('材料')
        box.receive(path)
    prompts=iter(['看看收件箱','第三个','第二个','先留着','看看收件箱','第一个，总结一下','取消','/exit'])
    monkeypatch.setattr('builtins.input',lambda _: next(prompts))
    def api(path, **kw):
        if path=='/runtime/inbox':return box.list(None)
        if path=='/runtime/inbox/defer':return box.defer(kw['body']['ids'])
        if path=='/runtime/models':return {'current':{'endpoint':'relay'}}
        pytest.fail(path)
    runtime_chat(api,unified_inbox=True)
    assert [r['deferred'] for r in box.list(None)]==[0,1]
    assert '乙.txt' in capsys.readouterr().out.split('模型端点')[-1]


@pytest.mark.parametrize('approve',['/wechat files approve 12','批准微信文件申请 12'])
def test_cli_approval(approve,monkeypatch,capsys):
    prompts=iter(['查看微信文件申请',approve,'允许上传','/exit'])
    monkeypatch.setattr('builtins.input',lambda _: next(prompts))
    writes=[]
    def api(path,**kw):
        if path=='/integrations/wechat/files':
            return {'requests':[dict(input_id=12, name='文档.pdf',purpose='test',question='总结',digest='fake',bytes=4,
                                     path='/test/文档.pdf',source='电脑',received_at='2026-12-13')]}
        writes.append((path,kw['body']))
    runtime_chat(api,unified_inbox=True)
    assert writes==[('/integrations/wechat/files/12',dict(approved=True,digest='fake'))]
    assert '/test/文档.pdf' in capsys.readouterr().out


def test_wechat_choices(box,tmp_path):
    class Echo:
        async def send(self,messages,tools):return ModelTurn(text='完成')
    class Transport:
        sent=[]
        async def send_text(self,chat_id,text,**kw): self.sent.append(text)
    async def run():
        service=RuntimeService(RuntimeStore(box.store),Echo,inbox_archive=box,project_archive_root=tmp_path/'outputs')
        transport=Transport()
        bot=ClawBot(tmp_path/'dummy',inbox=box)
        connector=bot.connector=WeChatConnector(service,transport,documents=bot)
        generation=connector.bind('owner','owner')
        box.receive_wechat('旧绑定.pdf',b'old','old:1:0')
        pdf=box.root/'同名.pdf';pdf.write_bytes(b'pc');box.receive(pdf)
        box.receive_wechat('同名.pdf',b'chat',f'{generation}:11:0')
        async def ask(n,text,**kw):
            assert connector.receive(WeChatInbound(str(n),'owner','owner',text,context_token='ctx',**kw)).status=='notice'
            await connector.sync_replies()
            return transport.sent[-1]
        response=await ask(1,'看看收件箱')
        assert '旧绑定' not in response and '电脑' in response and str(box.root) not in response
        await ask(2,'第二个')
        await ask(3,'总结一下')
        request,=connector.document_requests()
        assert request['digest']==sha256(b'pc').hexdigest() and request['source']=='电脑'
        Path(request['path']).write_bytes(b'changed')
        with pytest.raises(StateConflict):connector.decide_document(request['input_id'],approved=True,digest=request['digest'])
        await ask(4,'微信上发的文件')
        await ask(5,'先留着')
        assert box.list(None)[0]['deferred']
        box.receive_wechat('新文件.pdf',b'new',f'{generation}:6:0')
        await ask(6,'总结一下',intake_notice='已保存到 Inbox · 新文件.pdf',attachment=('document','新文件.pdf'))
        assert connector.document_requests()[-1]['digest']==sha256(b'new').hexdigest()
        request = connector.document_requests()[-1]
        connector.decide_document(request['input_id'],approved=True,digest=request['digest'])
        async def answer(item):
            assert item['material_id'] == 4
            return '核对已完成'
        bot.answer_document = answer
        await connector.process_document()
        receipt, = await connector.process_pending()
        await service.wait(receipt.task_id)
        material = box.list(service.runtime)[0]
        assert material['tasks'][0]['task_id']==receipt.task_id
        assert material['tasks'][0]['status']=='completed'
        await service.shutdown()
    asyncio.run(run())


def test_cli_finds_older_match(monkeypatch, capsys):
    inputs = iter(['收件箱里的机器人表格还在吗', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _:next(inputs))
    def api(path, **kw):
        if path == '/runtime/inbox':
            return [dict(name='其他.csv', id=i) for i in range(101,1,-1)]
        assert path=='/runtime/inbox?before=2'
        return [dict(name='机器人.xlsx', id=1, source='电脑', path='/old', received_at='2026-12-01', tasks=[])]
    runtime_chat(api, unified_inbox=True)
    assert '机器人.xlsx' in capsys.readouterr().out


def test_consecutive_wechat_files_share_one_unsent_prompt(box, tmp_path):
    class Transport:
        sent = []
        async def send_text(self, chat_id, text, **kw):
            self.sent.append(text)

    async def run():
        service = RuntimeService(RuntimeStore(box.store), None, inbox_archive=box)
        transport = Transport()
        bot = ClawBot(tmp_path/'dummy', inbox=box)
        connector = bot.connector = WeChatConnector(service, transport, documents=bot)
        generation = connector.bind('owner', 'owner')
        for i in [1, 2]:
            name = f'蓝桥{i}.pdf'
            box.receive_wechat(name, b'pdf', f'{generation}:{i}:0')
            connector.receive(WeChatInbound(str(i), 'owner', 'owner', '', context_token='ctx',
                intake_notice='已保存到 Inbox · ' + name, attachment=('document', name)))
        assert await connector.sync_replies() == 1
        assert '1. 蓝桥1.pdf' in transport.sent[-1] and '2. 蓝桥2.pdf' in transport.sent[-1]
        connector.receive(WeChatInbound('3', 'owner', 'owner', '这几份先留着', context_token='ctx'))
        await connector.sync_replies()
        assert [r['deferred'] for r in box.list(None)] == [1,1]
        assert not connector.document_requests()
        await service.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('text', ['昨天那份表格还在吗','刚才那个','我刚发的那份','电脑上放进去的几个表格'])
def test_incomplete_lookup(text):
    assert talk.lookup(text)


def test_vague_order(box, monkeypatch, capsys):
    path = box.root / '报价.txt'
    path.write_text('材料')
    box.receive(path)
    prompts = iter(['看看收件箱','第一个，帮我处理一下','帮我处理一下','先留着','/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    def api(path, **kw):
        if path == '/runtime/inbox': return box.list(None)
        if path == '/runtime/inbox/defer': return box.defer(kw['body']['ids'])
        pytest.fail(path)
    runtime_chat(api, unified_inbox=True)
    assert capsys.readouterr().out.count('提取重点') == 3
    assert box.list(None)[0]['deferred']
    assert talk.followup('帮我总结下')
    assert not talk.followup('总结一下昨天的天气')


def test_swapped_link(box, tmp_path):
    service = RuntimeService(RuntimeStore(box.store), None, inbox_archive=box, policy_factory=lambda: None)
    path = box.root/'报价.txt'
    path.write_text('材料')
    box.receive(path)
    archived = Path(box.list(None)[0]['path'])
    target = tmp_path.parent / (tmp_path.name + '-other.txt')
    target.write_text('其他内容')
    archived.unlink()
    archived.symlink_to(target)
    with pytest.raises(StateConflict, match='材料引用'):
        service._add_references('', object(), [archived])


def test_multiple_selection(box, monkeypatch, capsys):
    assert talk.choices('第一份和第三份一起处理') == ([0,2], '一起处理')
    assert talk.choices('2、1，总结下') == ([1,0], '总结下')
    for name in ['甲.txt','乙.txt','丙.txt']:
        path = box.root / name
        path.write_text('材料')
        box.receive(path)
    prompts = iter(['看看收件箱','第一份和第三份一起处理','对比一下','取消','看看收件箱','第一份和第三份一起处理','这几份先留着','/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(prompts))
    def api(path, **kw):
        if path == '/runtime/inbox': return box.list(None)
        if path == '/runtime/inbox/defer': return box.defer(kw['body']['ids'])
        if path == '/runtime/models': return {'current':{'endpoint':'relay'}}
        pytest.fail(path)
    runtime_chat(api, unified_inbox=True)
    assert '找到几份可能的材料' not in capsys.readouterr().out
    assert [row['deferred'] for row in box.list(None)] == [1,0,1]


@pytest.mark.parametrize('text,fmt', [('把刚才的报告转成 PDF','pdf'),('再导出一份Word版','docx'),('帮我转为pdf','pdf'),('别转成PDF',None),('把刚才上传的报告转成 PDF',None),('怎么转成PDF',None),('导出PDF并发给老板',None)])
def test_report_export(text, fmt):
    assert talk.report_export(text) == fmt
    if fmt:
        assert not talk.lookup(text)


def test_saved_reports():
    files = [dict(kind='runtime_file', archive_path=s) for s in ('a.md','b.txt','a.md','a.csv',None)]
    files.append(dict(kind='runtime_response', archive_path='reply.txt'))
    assert talk.saved_reports(dict(artifacts=files)) == ['a.md','b.txt']


def test_pair():
    text = '帮我把收件箱里的两份表格比一下，生成销售报告.md'
    assert talk.action(text)=='work'
    assert talk.narrow(text,[{'name':'11月.csv'},{'name':'12月.csv'},{'name':'说明.md'}]) == [{'name':'11月.csv'},{'name':'12月.csv'}]


def test_office_delivery(tmp_path):
    import base64
    from io import BytesIO
    from zipfile import ZipFile
    from personal_ai.artifacts.exports import export_runtime_artifact
    data = b'%PDF-1.7\n%%EOF'
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        archive.writestr('销售.pdf', data)
    raw = stream.getvalue()
    item = dict(path='销售.pdf', bytes=len(data), sha256=sha256(data).hexdigest())
    artifact = dict(kind='runtime_script_bundle', format='application/zip', task_id=1, id=5, files=[item],
                    archive_base64=base64.b64encode(raw), sha256=sha256(raw).hexdigest())
    assert export_runtime_artifact(artifact, tmp_path).read_bytes()==raw
    original = export_runtime_artifact(artifact, tmp_path, office=True)
    assert original.name=='销售.pdf' and original.read_bytes()==data
    original.write_bytes(b'user')
    assert export_runtime_artifact(artifact, tmp_path, office=True).name=='销售 (5).pdf'
    assert original.read_bytes()==b'user'
    item['path']='../销售.pdf'
    with pytest.raises(ValueError):
        export_runtime_artifact(artifact, tmp_path, office=True)


def test_same_name_request_binding_and_batch(box,tmp_path):
    async def run():
        service=RuntimeService(RuntimeStore(box.store),lambda:None,inbox_archive=box,project_archive_root=tmp_path/'outputs')
        bot=ClawBot(tmp_path/'dummy',inbox=box)
        connector=bot.connector=WeChatConnector(service,object(),documents=bot)
        generation=connector.bind('owner','owner')
        pdf=box.root/'同名.pdf';pdf.write_bytes(b'pc');box.receive(pdf)
        box.receive_wechat('同名.pdf',b'chat',f'{generation}:11:0')
        connector.receive(WeChatInbound('1','owner','owner','电脑上放的文件帮我总结一下',context_token='ctx'))
        req,=connector.document_requests()
        chat,pc=box.list(None)
        assert 'upload_request' not in chat and talk.pending_material(chat)
        assert pc['upload_request']=={'input_id':req['input_id'],'status':'waiting'} and not talk.pending_material(pc)
        connector.decide_document(req['input_id'],approved=False,digest=req['digest'])
        await connector.process_document()
        for i in range(98):
            file=box.root/f'{i}.txt';file.write_bytes(b'ok');box.receive(file)
        rows=box.list(None)
        assert len(rows)==100 and rows[-1]['upload_request']['status']=='denied'
        with box.store.session() as db:
            traces=[];db.set_trace_callback(traces.append)
            assert list(box.upload_requests(db,rows))==[pc['id']]
            assert sum('FROM wechat_document_questions d' in stmt for stmt in traces)==1
        assert await connector.unbind()
        assert not any('upload_request' in row for row in box.list(None))
        connector.bind('next','next')
        assert not any('upload_request' in row for row in box.list(None))
        assert Path(pc['path']).read_bytes()==b'pc' and Path(chat['path']).read_bytes()==b'chat'
        await service.shutdown()
    asyncio.run(run())
