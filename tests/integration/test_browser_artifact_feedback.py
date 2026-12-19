import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_artifact_feedback_uses_runtime_contract(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token'); calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector,request.method,request.data));return BytesIO(b'{"id":1}')
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1];origin=url.split('/#')[0];body=json.dumps({'task_id':4,'artifact_id':9,'text':'请把结论提前'}).encode()
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('POST','/artifact-feedback',body,{'X-Preview':key,'Origin':origin,'Content-Length':str(len(body))});r=c.getresponse();assert r.status==200
        finally:server.shutdown();t.join()
    assert calls[0][0]=='/runtime/tasks/4/artifacts/9/feedback' and json.loads(calls[0][2])['text']=='请把结论提前'
