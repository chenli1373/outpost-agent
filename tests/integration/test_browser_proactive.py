import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_proactive_messages_read_contract(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token'); calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector,request.method,request.data))
        if request.selector=='/proactive-chat/session': data={'id':8,'unread':True}
        elif request.selector=='/proactive-chat/session/8' and request.method=='POST': data={'message_id':12,'messages':[{'id':11,'role':'assistant','content':'请查看任务'},{'id':12,'role':'user','content':'好的'}]}
        elif request.selector=='/proactive-chat/session/8': data={'messages':[{'id':11,'role':'assistant','content':'请查看任务','created_at':'now'}]}
        else: data={'read':True}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1];origin=url.split('/#')[0]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/proactive',headers={'X-Preview':key});r=c.getresponse();assert r.status==200 and json.loads(r.read())['messages'][0]['content']=='请查看任务'
            body=json.dumps({'session_id':8,'through':11}).encode();c.request('POST','/proactive-read',body,{'X-Preview':key,'Origin':origin,'Content-Length':str(len(body))});r=c.getresponse();assert r.status==200
            body=json.dumps({'session_id':8,'prompt':'好的'}).encode();c.request('POST','/proactive-send',body,{'X-Preview':key,'Origin':origin,'Content-Length':str(len(body))});r=c.getresponse();assert r.status==200
        finally:server.shutdown();t.join()
    assert calls[-1][0]=='/proactive-chat/session/8'
