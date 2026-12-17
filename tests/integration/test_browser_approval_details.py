import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_pending_approval_keeps_safe_request_summary(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        if request.selector == '/runtime/tasks': data=[]
        elif request.selector == '/runtime/todo': data=[{'task_id':3,'type':'runtime_web_approval','missing':'联网请求等待确认','request_id':'a'*32,'tool':'web_search','query':'AI agent memory','need_content':True}]
        else: data=[]
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/activity',headers={'X-Preview':key});r=c.getresponse();body=r.read();assert r.status==200 and b'AI agent memory' in body and b'web_search' in body
        finally:server.shutdown();t.join()
