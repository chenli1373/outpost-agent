import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_artifact_revision_creates_followup(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token'); calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector,request.method,request.data));return BytesIO(b'{"task_id":4,"status":"running"}')
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1];origin=url.split('/#')[0];body=json.dumps({'task_id':4,'artifact_id':9,'text':'把结论提前'}).encode()
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('POST','/artifact-revise',body,{'X-Preview':key,'Origin':origin,'Content-Length':str(len(body))});r=c.getresponse();assert r.status==202
        finally:server.shutdown();t.join()
    assert calls[0][0]=='/runtime/tasks/4/followup' and json.loads(calls[0][2])['existing_material_only'] is True
