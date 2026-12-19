import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_settings_reuse_proactive_contract(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token'); calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector,request.method,request.data))
        data={'enabled':True,'paused':False,'pause_reason':'none','min_hours':2,'max_hours':4,'next_due_at':'2026-12-18T12:00:00','generation_status':'idle','unread':False}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1];origin=url.split('/#')[0]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/settings',headers={'X-Preview':key});r=c.getresponse();assert r.status==200 and b'"min_hours"' in r.read()
            body=json.dumps({'operation':'pause'}).encode();c.request('POST','/settings/action',body,{'X-Preview':key,'Origin':origin,'Content-Length':str(len(body))});r=c.getresponse();assert r.status==200
        finally:server.shutdown();t.join()
    assert calls[-1][0]=='/proactive-chat' and json.loads(calls[-1][2])=={'paused':True}
