import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_artifact_payload_keeps_feedback_notes(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        if request.selector == '/runtime/tasks': data=[{'id':4,'title':'任务','status':'completed','has_artifacts':True}]
        elif request.selector == '/runtime/tasks/4': data={'status':'completed','usage':{},'model_selection':{},'artifacts':[{'id':9,'kind':'runtime_response','version':1}],'accepted_artifact_ids':[],'delivery_summary':[],'steps':[]}
        elif request.selector.endswith('/feedback'): data={'items':[{'text':'把结论提前','created_at':'now'}]}
        else: data={'content':'正文'}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234);key=url.split('/#')[1]
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address);c.request('GET','/activity/4',headers={'X-Preview':key});r=c.getresponse();body=json.loads(r.read());assert r.status==200 and body['files'][0]['feedback'][0]['text']=='把结论提前'
        finally:server.shutdown();t.join()


def test_preview_artifact_payload_keeps_delivery_states(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        if request.selector == '/runtime/tasks': data=[{'id':4,'title':'任务','status':'completed','has_artifacts':True}]
        elif request.selector == '/runtime/tasks/4':
            data={'status':'completed','usage':{},'model_selection':{},
                  'artifacts':[{'id':9,'kind':'runtime_response','version':1}],
                  'accepted_artifact_ids':[],
                  'delivery_summary':[{'artifact_id':9,'channel':'wechat','channel_text':'微信',
                                       'status':'unknown','status_text':'暂时无法确认是否送达',
                                       'target':'本人','artifact_location':'/tmp/should-not-show.txt'}], 'steps':[]}
        elif request.selector.endswith('/feedback'): data={'items':[]}
        else: data={'content':'正文'}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server, url = preview_server(tmp_path, tmp_path, 1234)
    key = url.split('/#')[1]
    with server:
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            c = HTTPConnection(*server.server_address)
            c.request('GET', '/activity/4', headers={'X-Preview': key})
            r = c.getresponse()
            body = json.loads(r.read())
            assert r.status == 200
            assert body['files'][0]['delivery'] == [{'channel':'wechat','channel_text':'微信',
                'status':'unknown','status_text':'暂时无法确认是否送达','target':'本人'}]
        finally:
            server.shutdown()
            t.join()


def test_preview_artifact_payload_exposes_local_save_location(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    def respond(self, request, **kwargs):
        from io import BytesIO
        if request.selector == '/runtime/tasks': data=[{'id':4,'title':'任务','status':'completed','has_artifacts':True}]
        elif request.selector == '/runtime/tasks/4':
            data={'status':'completed','usage':{},'model_selection':{},
                  'artifacts':[{'id':9,'kind':'runtime_response','version':1}],
                  'accepted_artifact_ids':[],
                  'delivery_summary':[{'artifact_id':9,'channel':'local','channel_text':'本机',
                                       'status':'sent','status_text':'已发送',
                                       'artifact_location':'/tmp/result.txt'}], 'steps':[]}
        elif request.selector.endswith('/feedback'): data={'items':[]}
        else: data={'content':'正文'}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server, url = preview_server(tmp_path, tmp_path, 1234)
    key = url.split('/#')[1]
    with server:
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            c = HTTPConnection(*server.server_address)
            c.request('GET', '/activity/4', headers={'X-Preview': key})
            r = c.getresponse()
            body = json.loads(r.read())
            assert r.status == 200
            assert body['files'][0]['delivery'][0]['location'] == '/tmp/result.txt'
        finally:
            server.shutdown()
            t.join()
