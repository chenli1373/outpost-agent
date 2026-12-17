import asyncio
from time import time
import pytest
from personal_ai.application.desktop_documents import Upload,snapshot
from personal_ai.application.inbox_archive import InboxArchive
from personal_ai.adapters.wechat import ClawBot
from personal_ai.interfaces.wechat import WeChatConnector, WeChatInbound
from personal_ai.runtime import RuntimeService, RuntimeStore, ModelTurn
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.policy import PermissionBroker
from personal_ai.policy.tool_review import PolicyReview


def test_desktop(tmp_path,monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY','fake')
    state=tmp_path/'state';state.mkdir();path=tmp_path/'报告.pdf';path.write_bytes(b'fake')
    calls=[]
    class Model:
        async def send(self,messages,tools):
            assert any('来自文档' in message.content for message in messages)
            return ModelTurn(text='ok')
    class Client:
        async def upload(self,*args):
            calls.append('upload');return 'file-test',int(time())+3600,1
        async def answer(self,*args):
            calls.append('answer');return '来自文档',{'total_tokens':10}
        async def delete(self,*args):calls.append('delete')
    async def run():
        rt=RuntimeStore(Store(state/'db'));service=RuntimeService(rt,Model,policy_factory=PolicyReview,permission_factory=PermissionBroker)
        service.documents.client=Client()
        req=Upload(confirmed=True,path=str(path),question='总结',purpose='text_recognition',digest=snapshot(path)[1]);opts={'upload':req,'references':[str(path)]}
        handle=await service.submit('总结',**opts);await service.wait(handle.task_id)
        assert calls==['upload','answer'];assert rt.model_call_progress(handle.session_id)==(2,1)
        await service.followup(handle.task_id,'总结',**opts);await service.wait(handle.task_id);assert len(calls)==2
        req.question='细节';await service.followup(handle.task_id,'细节',**opts);await service.wait(handle.task_id);assert calls[-2:]==['answer','answer']
        await service.documents.delete(service.documents.files()[0]['id']);assert not service.documents.files();assert path.read_bytes()==b'fake'
        path.write_bytes(b'changed');handle=await service.submit('总结',**opts)
        with pytest.raises(StateConflict):await service.wait(handle.task_id)
        assert calls[-1]=='delete'
        with pytest.raises(StateConflict):await service.submit('会议纪要',**opts)
        req.digest=snapshot(path)[1]
        async def timeout(*args):calls.append('timeout');raise TimeoutError()
        service.documents.client.upload=timeout
        for _ in range(2):
            handle=await service.submit('总结',**opts)
            with pytest.raises(StateConflict):await service.wait(handle.task_id)
        assert calls.count('timeout')==1
    asyncio.run(run())


def test_wechat_routes(tmp_path):
    async def run():
        store=Store(tmp_path/'db');root=tmp_path/'inbox';root.mkdir();archive=InboxArchive(root,store)
        service=RuntimeService(RuntimeStore(store),None,inbox_archive=archive)
        bot=ClawBot(tmp_path/'wechat'/'account',inbox=archive);calls=[]
        async def runner(prompt):
            calls.append(prompt);return 'OFFICE' if len(calls)==1 else 'VISUAL'
        wx=WeChatConnector(service,bot,documents=bot,document_runner=lambda _:(runner,'test'));g=wx.bind('me','me')
        for i,(name,q) in enumerate([('明细.xlsx','整理一下'),('资料.pdf','总结一下'),('会议纪要.docx','提取重点'),('文件.pdf','')],1):
            archive.receive_wechat(name,b'private-data',f'{g}:{i}:0');wx.receive(WeChatInbound(str(i),'me','me',q,intake_notice='收到',attachment=('document',name)));await wx.process_document()
        local,cloud=wx.document_requests();assert len(calls)==2 and 'private-data' not in str(calls)
        assert local['purpose']=='office' and cloud['purpose']=='rich_layout_recognition'
        with pytest.raises(StateConflict):wx.decide_document(local['input_id'],approved=True,digest=local['digest'])
        record=wx.office_receipt(local['input_id'],local['digest'],local['path'],local['question'])
        with store.session() as db:record(db,1,1,1)
        assert wx.document_requests()==[cloud]
        with pytest.raises(StateConflict),store.session() as db:record(db,1,1,1)
    asyncio.run(run())


def test_two_messages(tmp_path):
    async def run():
        store = Store(tmp_path/'db')
        root = tmp_path/'inbox'
        root.mkdir()
        archive = InboxArchive(root, store)
        service = RuntimeService(RuntimeStore(store), None, inbox_archive=archive)
        bot = ClawBot(tmp_path/'wechat'/'account', inbox=archive)
        calls = []
        async def send(*args, **kwargs):
            return 'test'
        async def runner(prompt):
            calls.append(prompt)
            return 'VISUAL'
        bot.send_text = send
        wx = WeChatConnector(service, bot, documents=bot, document_runner=lambda _:(runner,'test'))
        g = wx.bind('me','me')
        for i, question in enumerate(['帮我看看第二页蓝色曲线为什么突然下降', '不要修改', '不要上传，只在本机处理']):
            name = f'{i}.pdf'
            archive.receive_wechat(name, b'test', f'{g}:{i}-file:0')
            wx.receive(WeChatInbound(f'{i}-file','me','me','',context_token='test',intake_notice='收到',attachment=('document',name)))
            await wx.sync_replies()
            wx.receive(WeChatInbound(str(i),'me','me',question,context_token='test'))
            await wx.process_document()
            await wx.sync_replies()
        assert len(calls) == 1
        assert [r['purpose'] for r in wx.document_requests()] == ['rich_layout_recognition']
    asyncio.run(run())
