import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_task_details_explain_service_and_sharing(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        path=request.selector
        if path=='/runtime/tasks': data=[{'id':4,'title':'材料任务','status':'completed','has_artifacts':True,'pending_action':'first_prompt'}]
        elif path=='/runtime/tasks/4': data={'status':'completed','usage':{'reported_tokens':12},'model_selection':{'alias':'relay','model':'DeepSeek-V4.1'},'project_directory':'/tmp/project','references':['private.pdf'],'permission':{'state':'authorized','capabilities':['document.read']},'artifacts':[],'accepted_artifact_ids':[],'delivery_summary':[],'steps':[]}
        else: data=[]
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/activity/4',headers={'X-Preview':key});r=c.getresponse();body=r.read();assert r.status==200
            assert b'DeepSeek-V4.1' in body and b'private.pdf' in body and b'document.read' in body
            assert b'project_label' in body and b'project' in body
            c.request('GET','/activity',headers={'X-Preview':key}); listing=c.getresponse(); listing_body=listing.read(); assert listing.status==200
            assert b'\"needs_attention\": false' in listing_body
            assert b'/tmp/project' not in body
        finally:server.shutdown();t.join()
