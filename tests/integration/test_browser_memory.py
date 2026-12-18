import json
from http.client import HTTPConnection
from threading import Thread
from personal_ai.interfaces.cli.preview import preview_server

def test_preview_memory_is_limited_and_mutations_are_explicit(tmp_path, monkeypatch):
    (tmp_path/'api.token').write_text('token')
    calls=[]
    def respond(self, request, **kwargs):
        from io import BytesIO
        calls.append((request.selector, request.method, request.data))
        if request.selector.startswith('/memories?'):
            data={'items':[{'id':2,'value':'偏好先给结论','kind':'preference','scope':'global','status':'confirmed','recorded_at':1699999940,'expires_at':1700000000}]}
        else: data={'id':2,'status':'disabled'}
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234); origin,key=url.split('/#')
    def request(method,path,body=None):
        c=HTTPConnection(*server.server_address);c.request(method,path,body,{'X-Preview':key,'Origin':origin,'Content-Length':str(len(body or b''))});r=c.getresponse();return r.status,r.read()
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            status, memory_body = request('GET','/memory'); assert status==200 and b'2023-11-14T22:13:20Z' in memory_body
            assert json.loads(memory_body)['items'][0]['created_at']=='2023-11-14T22:12:20Z'
            status,body=request('POST','/memory/action',json.dumps({'id':2,'operation':'disable'}).encode())
            assert status==200 and b'disabled' in body and calls[-1][0]=='/memories/2/disable'
        finally:server.shutdown();t.join()


def test_project_suggestions_are_separate_and_dismissed_explicitly(tmp_path, monkeypatch):
    (tmp_path/"api.token").write_text("token")
    from io import BytesIO
    seen = []
    def respond(self, request, **kwargs):
        seen.append(request.selector)
        rows = [{'id':7,'text':'先说结论','project':'测试','tasks':[1,2]}] if request.selector=='/learning/preferences' else []
        return BytesIO(json.dumps({'items':rows}).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',respond)
    server,url=preview_server(tmp_path,tmp_path,1234)
    origin,key=url.split('/#')
    with server:
        t=Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            c=HTTPConnection(*server.server_address)
            headers={'X-Preview':key,'Origin':origin}
            c.request('GET','/memory',headers=headers)
            data=json.loads(c.getresponse().read())
            assert not data['items'] and data['suggestions'][0]['tasks']==[1,2]
            c.request('POST','/memory/action',json.dumps({'id':7,'operation':'dismiss'}),headers)
            assert c.getresponse().status==200 and seen[-1]=='/memories/7/dismiss'
        finally:
            server.shutdown();t.join()
