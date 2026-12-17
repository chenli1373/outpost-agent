import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_task_details_preserve_failure_explanation(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        if request.selector == '/runtime/tasks': data=[{'id':9,'title':'失败任务','status':'failed','has_artifacts':False}]
        else: data={'status':'failed','usage':{},'model_selection':{},'document_error':'PDF 读取被拒绝','artifacts':[],'accepted_artifact_ids':[],'delivery_summary':[],'steps':[]}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/activity/9',headers={'X-Preview':key});r=c.getresponse();body=r.read();assert r.status==200 and b'PDF' in body
        finally:server.shutdown();t.join()
