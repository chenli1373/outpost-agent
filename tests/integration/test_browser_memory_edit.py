import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_memory_correction_uses_existing_memory_contract(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token'); calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector,request.method,request.data));return BytesIO(b'{"id":2}')
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1]
    body=json.dumps({'id':2,'operation':'correct','key':'reply_style','text':'先给结论','scope':'global','kind':'preference','expires_at':'2023-11-14T22:13:20Z'}).encode()
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('POST','/memory/action',body,{'X-Preview':key,'Origin':url.split('/#')[0],'Content-Length':str(len(body))});r=c.getresponse();assert r.status==200
        finally:server.shutdown();t.join()
    assert calls[0][0]=='/memories/2' and calls[0][1]=='PUT' and json.loads(calls[0][2])['text']=='先给结论' and json.loads(calls[0][2])['expires_at']=='2023-11-14T22:13:20Z'
