import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_decisions_keep_runtime_routes_separate(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token'); calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector,request.method,request.data))
        return BytesIO(b'{}')
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234); key=url.split('/#')[1]
    def send(body):
        c=HTTPConnection(*server.server_address);raw=json.dumps(body).encode();c.request('POST','/decision',raw,{'X-Preview':key,'Origin':url.split('/#')[0],'Content-Length':str(len(raw))});r=c.getresponse();return r.status
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            assert send({'kind':'web','task_id':4,'request_id':'a'*32,'approved':True})==200
            assert send({'kind':'confirmation','task_id':5,'tool_record_id':7,'resolution':'failed'})==200
            assert send({'kind':'write','task_id':6,'tool_record_id':8})==200
            assert send({'kind':'pause','task_id':7})==200
            assert send({'kind':'retry','task_id':8})==200
            assert send({'kind':'web','task_id':4,'request_id':'a'*32,'approved':'false'})==400
            assert send({'kind':'local','task_id':4,'request_id':'b'*32,'approved':False})==200
            assert send({'kind':'reject-write','task_id':6,'tool_record_id':8})==200
            assert send({'kind':'recover','task_id':7})==200
        finally:server.shutdown();t.join()
    assert [c[0] for c in calls]==['/runtime/tasks/4/web-approval','/runtime/tasks/5/resolve','/runtime/tasks/6/approve-write/8','/runtime/tasks/7/pause','/runtime/tasks/8/retry',
        '/runtime/tasks/4/local-approval','/runtime/tasks/6/reject-write/8','/runtime/tasks/7/recover']
