import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_activity_includes_project_followups(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        data = [] if request.selector == '/runtime/tasks' else [{'task_id': 4, 'topic': '项目进度', 'reason': None, 'last_check': {'type': 'project_watch_started', 'created_at': '2026-12-18T10:00:00'}}]
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/activity',headers={'X-Preview':key});r=c.getresponse();body=r.read();assert r.status==200 and b'project_watch_started' in body
        finally:server.shutdown();t.join()
