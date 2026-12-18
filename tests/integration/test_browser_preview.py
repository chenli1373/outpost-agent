from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from threading import Event, Thread

from personal_ai.interfaces.cli.preview import preview_server


def test_preview_limits_access_and_rejects_stale_windows(tmp_path, monkeypatch):
    started, release = Event(), Event()
    submitted = []
    (tmp_path / 'api.token').write_text('private-runtime-token')

    def respond(self, request, **options):
        from io import BytesIO
        assert request.get_header('Authorization') == 'Bearer private-runtime-token'
        path = request.selector
        if path == '/runtime/tasks' and request.data:
            submitted.append(json.loads(request.data))
            started.set()
            assert release.wait(5)
            data = {'task_id': 3, 'private': 'hidden'}
        else:
            data = {
                '/daily-chat/work-link': {'work_link': {'owner': 4}},
                '/daily-chat?limit=1': {'messages': [{'id': 2}]},
                '/runtime/tasks': [{'id': 3, 'title': '测试', 'status': 'completed', 'private': 'hidden'}],
                '/runtime/todo': [{'task_id': 3, 'missing': '等待核对', 'action': 'hidden'}],
            }[path]
        return BytesIO(json.dumps(data).encode())

    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server, url = preview_server(tmp_path, tmp_path, 12345)
    origin, key = url.split('/#')

    def send(path='/task', **headers):
        conn = HTTPConnection(*server.server_address, timeout=5)
        post = path == '/task'
        try:
            conn.request('POST' if post else 'GET', path, b'work' if post else None,
                         {'Origin': origin, 'X-Session': '4:2', 'X-Preview': key, **headers})
            reply = conn.getresponse()
            return reply.status, reply.read()
        finally:
            conn.close()

    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert send(Host='other')[0] == send(Origin='null')[0] == 403
            assert send('/activity', **{'X-Preview': ''})[0] == 403
            assert send('/activity/3/../4')[0] == send('/activity/5')[0] == 404
            assert send(**{'X-Session': '4:1'})[0] == 409
            assert not submitted
            with ThreadPoolExecutor(1) as pool:
                first = pool.submit(send)
                try:
                    assert started.wait(3)
                    assert send()[0] == 409
                    status, body = send('/activity')
                    assert status == 200 and b'hidden' not in body
                finally:
                    release.set()
                assert first.result() == (202, b'{"id": 3}')
            assert submitted == [dict(prompt='work', mode='background', from_work_hub=True, tool_call_limit=0, notify_completion=False)]
        finally:
            server.shutdown()
            thread.join()


def test_preview_marks_desktop_runtime_mode(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('token')

    def respond(self, request, **options):
        from io import BytesIO
        return BytesIO(b'{}')

    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    directory = Path(__file__).resolve().parents[2] / 'frontend' / 'prototypes'
    server, url = preview_server(directory, tmp_path, 12345, mode='daily', desktop=True)
    origin, key = url.split('/#')
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection(*server.server_address)
            connection.request('GET', '/', headers={'X-Preview': key, 'Origin': origin})
            response = connection.getresponse()
            body = response.read()
            assert response.status == 200 and b'data-mode="daily"' in body and b'data-desktop="true"' in body
        finally:
            server.shutdown()
            thread.join()


def test_preview_marks_daily_runtime_mode(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('token')

    def respond(self, request, **options):
        from io import BytesIO
        return BytesIO(b'{}')

    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    directory = Path(__file__).resolve().parents[2] / 'frontend' / 'prototypes'
    server, url = preview_server(directory, tmp_path, 12345, mode='daily')
    origin, key = url.split('/#')
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = HTTPConnection(*server.server_address)
            connection.request('GET', '/', headers={'X-Preview': key, 'Origin': origin})
            response = connection.getresponse()
            body = response.read()
            assert response.status == 200 and b'data-mode="daily"' in body
        finally:
            server.shutdown()
            thread.join()


def test_preview_accepts_controlled_image_and_forwards_it_to_daily_chat(tmp_path, monkeypatch):
    from base64 import b64encode
    from io import BytesIO

    (tmp_path / 'api.token').write_text('token')
    calls = []

    def respond(self, request, **options):
        path = request.selector
        if path == '/daily-chat?limit=1':
            return BytesIO(json.dumps({'messages': [{'id': 2}]}).encode())
        if path == '/daily-chat/work-link':
            return BytesIO(json.dumps({'work_link': {'owner': 4}}).encode())
        if path == '/runtime/sessions?picker=true&include_daily_chat=true':
            return BytesIO(b'[]')
        if path == '/daily-chat':
            body = json.loads(request.data)
            calls.append(body)
            return BytesIO(json.dumps({'messages': [{'id': 3, 'role': 'user', 'content': body['prompt'], 'image_count': 1},
                                                     {'id': 4, 'role': 'assistant', 'content': '已收到'}],
                                      'message_id': 4}).encode())
        raise AssertionError(path)

    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server, url = preview_server(tmp_path, tmp_path, 12345)
    origin, key = url.split('/#')
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def request(path, method='POST', body=b'', content_type='application/json'):
                conn = HTTPConnection(*server.server_address, timeout=5)
                try:
                    conn.request(method, path, body, {'Host': origin.split('//', 1)[1], 'Origin': origin,
                                                       'X-Preview': key, 'X-Session': '4:2',
                                                       'Content-Type': content_type})
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            encoded = b64encode(b'\x89PNG\r\n\x1a\n' + b'fixture-image').decode()
            status, body = request('/clipboard-image', body=json.dumps({'mime_type': 'image/png', 'data': encoded}).encode())
            assert status == 200
            image = json.loads(body)
            image_path = Path(image['path'])
            assert image_path.is_file() and image_path.parent.name.startswith('outpost-clipboard-')
            file_data = b'fake-pdf-content'
            status, body = request('/clipboard-file', body=json.dumps({'name': '报告.pdf', 'mime_type': 'application/pdf',
                                                                        'data': b64encode(file_data).decode()}).encode())
            assert status == 200
            material = json.loads(body)
            material_path = Path(material['path'])
            assert material['name'] == '报告.pdf' and material_path.read_bytes() == file_data
            payload = {'prompt': '看看这些材料', 'images': [image], 'references': [material['path']]}
            status, body = request('/chat', body=json.dumps(payload).encode())
            assert status == 200
            assert calls[0]['prompt'] == '看看这些材料'
            assert calls[0]['images'] == [image]
            assert calls[0]['references'] == [material['path']]
            assert json.loads(body)['messages'][-1]['content'] == '已收到'
        finally:
            server.shutdown()
            thread.join()


def test_preview_routes_material_task_with_references_and_images(tmp_path, monkeypatch):
    from io import BytesIO
    (tmp_path / 'api.token').write_text('token')
    submitted = []

    def respond(self, request, **options):
        if request.selector == '/daily-chat/work-link':
            return BytesIO(b'{"work_link":{"owner":4}}')
        if request.selector == '/daily-chat?limit=1':
            return BytesIO(b'{"messages":[{"id":2}]}')
        if request.selector == '/runtime/tasks':
            submitted.append(json.loads(request.data))
            return BytesIO(b'{"task_id":9}')
        raise AssertionError(request.selector)

    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server, url = preview_server(tmp_path, tmp_path, 12345)
    origin, key = url.split('/#')
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection(*server.server_address, timeout=5)
            body = json.dumps({'prompt':'处理这个文件', 'references':['/tmp/outpost-clipboard-a/report.pdf'],
                               'images':[{'path':'/tmp/outpost-clipboard-a/image.png','mime_type':'image/png'}]}).encode()
            conn.request('POST', '/task', body, {'Host': origin.split('//', 1)[1], 'Origin': origin,
                                                  'X-Preview': key, 'X-Session': '4:2', 'Content-Type':'application/json'})
            response = conn.getresponse()
            assert response.status == 202 and json.loads(response.read()) == {'id':9}
            assert submitted == [{'prompt':'处理这个文件', 'mode':'background', 'from_work_hub':True, 'tool_call_limit':8,
                                  'notify_completion':False, 'images':[{'path':'/tmp/outpost-clipboard-a/image.png','mime_type':'image/png'}],
                                  'references':['/tmp/outpost-clipboard-a/report.pdf']}]
        finally:
            conn.close()
            server.shutdown()
            thread.join()


def test_preview_serves_only_runtime_registered_artifacts(tmp_path, monkeypatch):
    from io import BytesIO

    (tmp_path / 'api.token').write_text('token')
    artifact = tmp_path / '报告.pdf'
    artifact.write_bytes(b'%PDF-1.7 fixture')

    def respond(self, request, **options):
        if request.selector == '/runtime/tasks/3':
            return BytesIO(json.dumps({'id': 3, 'artifacts': [
                {'id': 7, 'kind': 'runtime_file', 'file_path': str(artifact)},
            ]}).encode())
        raise AssertionError(request.selector)

    monkeypatch.setattr('urllib.request.OpenerDirector.open', respond)
    server, url = preview_server(tmp_path, tmp_path, 12345)
    origin, key = url.split('/#')
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def request(path, preview=key):
                connection = HTTPConnection(*server.server_address, timeout=5)
                try:
                    connection.request('GET', path, headers={
                        'Host': origin.split('//', 1)[1],
                        'Origin': origin,
                        'X-Preview': preview,
                    })
                    response = connection.getresponse()
                    return response.status, dict(response.getheaders()), response.read()
                finally:
                    connection.close()

            status, headers, body = request('/artifact-file/3/7')
            assert status == 200 and body == b'%PDF-1.7 fixture'
            assert headers['Content-Type'] == 'application/pdf'
            assert headers['Content-Disposition'].startswith('inline;')
            status, headers, body = request('/artifact-file/3/7?download=1')
            assert status == 200 and body == b'%PDF-1.7 fixture'
            assert headers['Content-Disposition'].startswith('attachment;')
            assert request('/artifact-file/3/8')[0] == 404
            assert request('/artifact-file/3/7', preview='wrong')[0] == 403
            assert request('/artifact-file/3/../7')[0] == 404
        finally:
            server.shutdown()
            thread.join()
