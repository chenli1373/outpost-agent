"""正式桌面工作台的 loopback bridge；永不向页面暴露 Runtime 凭据。"""
import base64
import binascii
import hmac
import stat
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from datetime import datetime, timezone
import re
from secrets import token_urlsafe, compare_digest
from hashlib import sha256
from uuid import uuid4
from urllib.request import build_opener, ProxyHandler, Request
from urllib.parse import parse_qs, quote, urlsplit
import mimetypes
from urllib.error import HTTPError
from threading import Lock

from ...domain.preference import preference_slot
from ...personalization.memory_profile import profile_records
from ...domain.session import protected_project_path


def desktop_server(directory, state, port, *, mode='product', desktop=True, workspace_roots=None):
    key = token_urlsafe(32)
    runtime = f'http://127.0.0.1:{port}'
    lock = Lock()

    class WorkspaceConflict(Exception):
        pass

    def error_payload(code, message, *, retryable=False, state='known', request_id=None):
        return {'error': message, 'error_code': code, 'retryable': bool(retryable),
                'state': state, **({'request_id': request_id} if request_id else {})}

    def workspace_revision(path):
        raw = path.read_bytes()
        return 'sha256:' + sha256(raw).hexdigest()

    def record_workspace_operation(action, path, *, outcome='succeeded', old_revision=None, new_revision=None, error_code=None, request_id=None):
        operation_id = uuid4().hex
        record = {'operation_id': operation_id, 'request_id': request_id, 'action': action,
                  'path': path, 'outcome': outcome, 'old_revision': old_revision,
                  'new_revision': new_revision, 'error_code': error_code,
                  'created_at': datetime.now(timezone.utc).isoformat()}
        try:
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (state / 'workspace-operations.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError:
            pass
        # Keep a local fallback audit record, but also attach direct desktop
        # edits to the Runtime TraceStore when the Runtime is available.
        try:
            trace = call('/workspace-operations', 'POST', record)
            record['trace_id'] = trace.get('trace_id')
            record['trace_operation_id'] = trace.get('operation_id')
        except Exception:
            pass
        return operation_id
    configured_roots = {name: Path(value).expanduser().resolve(strict=False)
                        for name, value in (workspace_roots or {}).items()
                        if value and name in {'project', 'artifacts', 'inbox'}}
    file_roots = {name: configured_roots.get(name) for name in ('artifacts', 'inbox')}
    # Initialize only explicitly exposed data roots, matching the workspace
    # contract. Never create or recursively scan the project source directory.
    for root in file_roots.values():
        if root is not None:
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    def call(path, method='GET', body=None):
        request = Request(runtime + path, method=method,
                          data=json.dumps(body).encode() if body is not None else None,
                          headers={'Authorization': 'Bearer ' + (state / 'api.token').read_text(),
                                   'Content-Type': 'application/json'})
        with build_opener(ProxyHandler({})).open(request, timeout=100) as response:
            return json.load(response)

    def selected_references(items):
        if not isinstance(items, list) or len(items) > 16:
            raise ValueError('引用文件数量无效')
        paths = []
        for entry in items:
            if not isinstance(entry, dict) or not isinstance(entry.get('path'), str):
                raise ValueError('请通过系统选择器引用文件')
            path = Path(entry['path'])
            expires = entry.get('expires')
            if (type(expires) is not int or expires < time.time() or not path.is_absolute()
                    or protected_project_path(path) or path.is_relative_to(state)):
                raise ValueError('文件引用无效或已过期')
            info = path.lstat()
            identity = ['desktop-file-v1', str(path), expires, info.st_dev, info.st_ino,
                        info.st_size, info.st_mtime_ns, info.st_ctime_ns]
            expected = hmac.digest((state / 'api.token').read_bytes(), json.dumps(identity).encode(), 'sha256').hex()
            if (not stat.S_ISREG(info.st_mode) or path.resolve() != path
                    or not compare_digest(expected.encode(), str(entry.get('proof')).encode())):
                raise ValueError('文件已改变，请重新选择')
            paths.append(str(path))
        return paths

    def owner():
        return call('/main-conversation/state')['owner']

    def memory_expiry(value):
        if value is None or value == '':
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z')
        return value

    def project_label(value):
        if not value:
            return None
        clean = str(value).rstrip('/\\')
        return clean.rsplit('/', 1)[-1].rsplit('\\', 1)[-1] or clean

    def delivery_label(row):
        if row['channel'] == 'local' and row['status'] == 'sent':
            return '已保存到本机'
        return row['channel_text'] + ' · ' + row['status_text']

    def schedules(path='/schedules'):
        parsed = urlsplit(path)
        if parsed.path in {'/schedules/options', '/schedules/history'}:
            return call('/runtime' + path)
        if parsed.path == '/schedules':
            return call('/runtime/schedules')
        match = re.fullmatch(r'/schedules/([1-9][0-9]*)', parsed.path)
        if match:
            return call(f'/runtime/schedules/{match.group(1)}')
        raise ValueError('invalid schedule path')

    def schedule_artifacts():
        # This is a read-only view assembled from the same Runtime schedule
        # list and occurrence ledger used by the schedule screen.  The bridge
        # does not scan the output directory or invent paths; occurrences()
        # already validates each document against Runtime's configured output
        # root before returning it.
        plans = schedules('/schedules')
        plan_rows = plans.get('schedules', plans) if isinstance(plans, dict) else plans
        plan_by_id = {int(row['id']): row for row in (plan_rows or []) if row.get('id') is not None}
        runs = []
        before = cursor_id = None
        for _ in range(50):
            query = '/schedules/history?days=3650'
            if before is not None:
                query += f'&before={quote(str(before), safe="")}&cursor_id={cursor_id}'
            page = schedules(query)
            batch = page.get('runs', []) if isinstance(page, dict) else []
            if not batch:
                break
            runs.extend(batch)
            if not page.get('more') or len(runs) >= 1500:
                break
            last = batch[-1]
            before, cursor_id = last.get('due'), last.get('plan_id')
            if before is None or cursor_id is None:
                break

        grouped = {}
        for run in runs:
            documents = []
            for kind, relative_path in (run.get('documents') or {}).items():
                if not relative_path:
                    continue
                path = str(relative_path).replace('\\', '/').lstrip('/')
                name = path.rsplit('/', 1)[-1]
                documents.append({'path': path, 'name': name, 'kind': kind})
            if not documents:
                continue
            plan_id = run.get('plan_id')
            plan = plan_by_id.get(int(plan_id)) if plan_id is not None else None
            if not plan:
                continue
            group = grouped.setdefault(int(plan_id), {'plan_id': int(plan_id),
                'title': (plan.get('spec') or {}).get('title') or '未命名定时任务', 'runs': []})
            group['runs'].append({
                'run_id': f"{plan_id}:{run.get('due')}",
                'due': run.get('due'),
                'status': run.get('status'),
                'documents': documents,
            })
        for group in grouped.values():
            group['runs'].sort(key=lambda row: (row.get('due') or 0), reverse=True)
            group['latest_at'] = group['runs'][0].get('due') if group['runs'] else None
        return {'groups': sorted(grouped.values(), key=lambda row: (row.get('latest_at') or 0), reverse=True)}

    def console_data(section, body):
        if section == 'sandbox':
            return call('/runtime/sandbox')
        if section == 'recovery':
            return call('/runtime/background/recovery')
        if section == 'system':
            result = {}
            for name, path in [('workers', '/runtime/background'), ('sandbox', '/runtime/sandbox'),
                               ('diagnostics', '/runtime/doctor?storage=true')]:
                try:
                    data = call(path)
                except (OSError, ValueError):
                    continue
                if name == 'diagnostics':
                    checks = data['confirmed']
                    db = checks.get('database', {})
                    result.update(database=db.get('status'), automatic=db.get('storage', {}).get('automatic'),
                                  backup=(db.get('last_backup') or {}).get('created_at'),
                                  failure=(db.get('last_backup_failure') or {}).get('created_at'),
                                  models=checks.get('model_catalog_size'))
                else:
                    result[name] = data.get('summary' if name == 'workers' else 'status')
            return result
        if section.startswith('trace/'):
            number = int(section.split('/')[1])
            return call(f'/runtime/tasks/{number}/timeline')
        if section.startswith('save/'):
            number = int(section.split('/')[1])
            task = call(f'/runtime/tasks/{number}')
            failures = task.get('delivery_failures') or []
            if not failures or task['status'] != 'completed' or any(item.get('conflict') for item in failures):
                raise ValueError('请刷新状态')
            result = call(f'/runtime/tasks/{number}/delivery/retry', 'POST', {})
            return {'saved': not result.get('delivery_failures')}
        if section == 'budget':
            return call('/model-budget', 'PUT', body) if body is not None else call('/model-budget')
        if section == 'connections':
            servers = call('/mcp/servers')['servers']
            tools = call('/runtime/mcp')
            events = call('/mcp/events')['events']
            return {'servers': [{key: row.get(key) for key in ('name', 'version', 'updated_at', 'status')}
                                for row in servers], 'tools': tools,
                    'events': [{key: row.get(key) for key in ('server', 'status', 'created_at')} for row in events]}
        if section == 'revoke':
            name = body['name']
            if not re.fullmatch(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]*', name):
                raise ValueError('invalid name')
            call('/mcp/servers/' + name + '/revoke', 'POST', {})
            return {'ok': True}
        if section == 'skills':
            project = configured_roots.get('project')
            query = '?project_key=' + quote(str(project), safe='') if project else ''
            bindings = call('/installed-skill-bindings' + query)['items'] if project else []
            versions = {row['version'] for row in bindings}
            return [{'name': row.get('alias') or row.get('name'), 'version': row.get('version'),
                     'scope': row.get('scope'), 'bound': row.get('version') in versions}
                    for row in call('/runtime/skills' + query) if row.get('alias') or row.get('name')]
        if section == 'quality':
            return {'quality': call('/rsi/quality?recent=true'),
                    'cases': [row['status'] for row in call('/bad-cases')['cases']],
                    'feedback': [row['status'] for row in call('/bad-cases/observations')['observations']]}
        if section == 'feedback':
            return call('/bad-cases/observations', 'POST', body)
        raise ValueError(section)

    def activity(path):
        # 总览和详情共用工作清单，不能用最近 20 个后台任务判断可见性。
        tasks = call('/runtime/work-progress')['tasks']
        if path == '/activity':
            try:
                watches = call('/runtime/project-watches')
            except HTTPError as error:
                if error.code not in (404, 405):
                    raise
                watches = []
            except KeyError:
                watches = []
            pending_fields = ('task_id','type','missing','request_id','tool_record_id','tool','url','urls','query',
                              'need_content','side_effect','otherwise','reason','scope','capability',
                              'capabilities','expires_at','artifact_id','channel','state','title')
            pending = call('/runtime/todo')
            attention = {item['task_id'] for item in pending if item.get('task_id')}
            recovery = {}
            if any(item['type'] == 'runtime_recovery' for item in pending):
                recovery = {item['id']: item.get('recovery_block_message') for item in call('/runtime/tasks')}
            for row in pending:
                if row.get('type') == 'runtime_web_approval' and not row.get('tool'):
                    detail = call(f"/runtime/tasks/{int(row['task_id'])}").get('pending_web_approval')
                    if detail and detail['id'] == row.get('request_id'):
                        row.update({k: detail[k] for k in ('tool','query','url','urls','need_content') if k in detail})
            return {'tasks': [{
                        'id': row.get('id'),
                        'title': row.get('title'),
                        'status': row.get('status'),
                        'created_at': row.get('created_at'),
                        'updated_at': row.get('updated_at'),
                        'project_label': row.get('project_label'),
                        'pinned': row['pinned'],
                        'collapsed': row['collapsed'],
                        'has_artifacts': row.get('has_artifacts'),
                        # Keep the desktop workbench's task list consistent with
                        # the detail endpoint: failed work must expose the same
                        # readable reason before the user opens the task.
                        'failure_reason_text': row.get('failure_reason_text'),
                        'needs_attention': row['id'] in attention,
                        'recovery_message': recovery.get(row['id']),
                    } for row in tasks],
                    'pending': [{k: row.get(k) for k in pending_fields if k in row}
                                for row in pending],
                    'watches': watches}
        _, _, number, *version = path.split('/')
        if not any(row['id'] == int(number) for row in tasks):
            return None
        base = '/runtime/tasks/' + number
        task = call(base)
        files = []
        for item in task['artifacts']:
            if item['kind'] not in ('runtime_response', 'runtime_file'):
                continue
            if version:
                if str(item['id']) == version[0]:
                    return {'content': call(base + '/artifacts/' + version[0])['content']}
                continue
            location = item.get('file_path') if item['kind'] == 'runtime_file' else None
            # Feedback requires a completed task and execution round; older files remain readable.
            feedback = None
            if task['status'] == 'completed':
                try:
                    feedback = call(base + '/artifacts/' + str(item['id']) + '/feedback')
                except HTTPError as error:
                    if error.code != 409:
                        raise
                    error.close()
            files.append(dict(id=item['id'], name=Path(location).name if location else '任务结果',
                              feedback_available=feedback is not None, published=bool(item.get('archive_path')),
                              file_url=(f'/artifact-file/{number}/{item["id"]}' if location else None),
                              version=item['version'], accepted=item['id'] in task.get('accepted_artifact_ids', ()),
                              feedback=feedback.get('notes', feedback.get('items', [])) if isinstance(feedback, dict) else [],
                              delivery=[dict({'channel': d.get('channel'), 'channel_text': d.get('channel_text'),
                                                  'status': d.get('status'), 'status_text': d.get('status_text'),
                                                  'target': d.get('target')}, **(
                                                  {'location': d.get('artifact_location')}
                                                  if d.get('channel') == 'local' and d.get('artifact_location')
                                                  and d.get('artifact_location') != 'runtime-message' else {}))
                                        for d in task['delivery_summary'] if d['artifact_id'] == item['id']]))
        if version:
            return None
        model = task.get('model_selection') or {}
        plan = task.get('resume_plan') or {}
        actions = {'running': ['pause', 'cancel'], 'paused': ['resume', 'cancel'],
                   'pending': ['cancel'], 'scheduled': ['cancel'], 'failed': ['retry'],
                   'interrupted': ['retry']}.get(task['status'], [])
        if task.get('recovery_required'):
            actions = [] if task.get('recovery_block_message') else ['recover']
        if any(task.get(key) for key in ('pending_web_approval', 'pending_local_approval',
                                         'pending_write_approval', 'pending_confirmation', 'recovery_block_message')):
            actions = ['review']
        attempts = [{key: row.get(key) for key in ('channel', 'status', 'started_at', 'finished_at')}
                    for row in task.get('delivery_attempts', [])]
        failures = task.get('delivery_failures') or []
        if failures and not any(row.get('conflict') for row in failures) and task['status'] == 'completed':
            actions.append('save')
        return dict(status=task['status'], files=files, actions=actions, deliveries=attempts,
                    # The desktop bridge is the actual frontend backend in desktop
                    # mode; do not drop the human-readable execution failure here.
                    failure_reason_text=task.get('failure_reason_text'),
                    resume={'total': plan.get('total_count'), 'done': plan.get('completed_count'),
                            'next': (plan.get('next_step') or {}).get('title')},
                    tokens=task.get('usage', {}).get('reported_tokens'),
                    steps=[{'title': row.get('title'), 'status': row.get('status')} for row in task['steps']],
                    pending_write_approval=task.get('pending_write_approval'),
                    activity=task.get('activity', []),
                    service={'name': model.get('model') or model.get('alias') or '当前模型',
                             'version': model.get('model') or model.get('alias')},
                    sharing={'project_label': project_label(task.get('project_directory')),
                             'shared_inputs': bool(task.get('shared_inputs')),
                             'references': task.get('references', []) if isinstance(task.get('references'), list) else []},
                    permissions={'state': (task.get('permission') or {}).get('state'),
                                 'capabilities': sorted((task.get('permission') or {}).get('capabilities', []))},
                    issue=('部分文件未能保存，请核对已有文件。' if failures else None) or task.get('document_error') or task.get('recovery_block_message') or
                          ('结果暂时无法确认，请核对交付记录。' if task.get('delivery_issue') else None))

    def _workspace_parts(relative):
        requested = str(relative or '').strip().replace('\\', '/').strip('/')
        parts = [part for part in requested.split('/') if part]
        if any(part in ('.', '..') or not part for part in parts):
            raise ValueError('invalid workspace path')
        return parts

    def _workspace_path(relative, *, require_file=False):
        parts = _workspace_parts(relative)
        project = configured_roots.get('project')
        if not parts or project is None:
            raise FileNotFoundError(relative)
        if parts == ['AGENTS.md']:
            path = project / 'AGENTS.md'
        else:
            root = file_roots.get(parts[0])
            if root is None:
                raise ValueError('workspace path is not an exposed root')
            path = root.joinpath(*parts[1:])
        path = path.resolve(strict=False)
        allowed_roots = [root for root in file_roots.values() if root]
        agents_path = project / 'AGENTS.md' if project else None
        if path != agents_path and not any(path == root or root in path.parents for root in allowed_roots):
            raise ValueError('workspace path escaped exposed root')
        if any(part.startswith('.') for part in parts):
            raise ValueError('hidden workspace path')
        if require_file and (not path.is_file() or path.is_symlink()):
            raise FileNotFoundError(relative)
        return path, parts

    def _workspace_root_for(parts):
        project = configured_roots.get('project')
        if parts and file_roots.get(parts[0]) is not None:
            return file_roots[parts[0]], parts[1:]
        return project, parts

    def _workspace_virtual(path):
        path = path.resolve(strict=False)
        for name, root in file_roots.items():
            if root and (path == root or root in path.parents):
                suffix = path.relative_to(root).as_posix()
                return f'{name}/{suffix}' if suffix != '.' else name
        project = configured_roots.get('project')
        if project and (path == project or project in path.parents):
            suffix = path.relative_to(project).as_posix()
            return '' if suffix == '.' else suffix
        raise ValueError('workspace path escaped root')

    def workspace_scope(relative=''):
        """List the local workspace without turning a missing directory into a read error."""
        project = configured_roots.get('project')
        parts = _workspace_parts(relative)
        if not project:
            return {'directory': '', 'items': [], 'rules': {}}
        # The project directory is an execution boundary, not a file-browser root.
        # Only the four explicitly exposed virtual entries may be listed.
        if parts == ['knowledge']:
            return {'items': workspace_memories(project)}
        if parts and parts[0] not in file_roots:
            raise ValueError('workspace path is not an exposed root')
        target, child_parts = _workspace_root_for(parts)
        if target is None:
            return {'directory': str(project), 'items': [], 'rules': {}}
        target = target.joinpath(*child_parts).resolve(strict=False)
        allowed_roots = [root for root in file_roots.values() if root]
        if parts and not any(target == root or root in target.parents for root in allowed_roots):
            raise ValueError('workspace path escaped exposed root')
        if not target.is_dir():
            return {'directory': str(project), 'items': [], 'rules': {}}

        def visible(path):
            return not path.name.startswith('.') and not path.is_symlink()
        def list_directory(base, prefix):
            try:
                children = sorted(base.iterdir(), key=lambda path: (not path.is_dir(), path.name.casefold()))
            except (OSError, ValueError):
                return []
            result = []
            for child in children:
                if not visible(child):
                    continue
                kind = 'directory' if child.is_dir() else 'file' if child.is_file() else None
                if not kind:
                    continue
                virtual = f'{prefix}/{child.name}' if prefix else child.name
                result.append({'name': child.name, 'path': virtual, 'kind': kind,
                               'status': '可编辑' if kind == 'file' else '可写'})
            return result

        if not parts:
            # Never enumerate the physical project directory. It may contain source,
            # credentials, build files, and development materials. The root is a
            # virtual allowlist containing only AGENTS.md and configured data roots.
            items = workspace_contract()['roots']
        else:
            items = list_directory(target, '/'.join(parts))
        return {'directory': str(project), 'items': items, 'rules': {}}

    def workspace_contract():
        entries = []
        project = configured_roots.get('project')
        agents = project / 'AGENTS.md' if project else None
        if agents and agents.is_file() and not agents.is_symlink():
            entries.append({'name': 'AGENTS.md', 'path': 'AGENTS.md', 'kind': 'file',
                            'available': True, 'editable': True, 'status': '可编辑'})
        for name, label in [('artifacts', '产物'), ('knowledge', '记忆库'), ('inbox', '收件箱')]:
            root = file_roots.get(name)
            virtual = name == 'knowledge'
            available = bool(project) if virtual else bool(root and root.is_dir())
            entries.append({'name': label, 'path': name, 'kind': 'directory',
                            'available': available, 'editable': available and not virtual,
                            'status': '已授权' if available else '不可用'})
        return {'contract': 'workspace.v1', 'display_name': '工作目录', 'roots': entries}

    def memory_scopes(project):
        return [('scope=global', '全局'), ('current_scope=true', '当前工作区'),
                ('project_key=' + quote(str(project), safe=''), '当前项目')]

    def memory_profile(project):
        records = []
        now = datetime.now(timezone.utc).timestamp()
        for query, label in memory_scopes(project):
            result = call('/memories?' + query)
            if not result.get('scope'):
                raise ValueError('missing memory scope')
            for row in profile_records(result['items'], result['scope'], now):
                records.append({**memory_entry(row), 'scope_label': label,
                                **{k: row[k] for k in ('group', 'state', 'field', 'conflict', 'conflict_reason', 'source')},
                                'history': [{'text': old['value'], 'created_at': memory_expiry(old['recorded_at'])}
                                            for old in row['history']]})
        try:
            access = call('/main-conversation/memories/access')
        except (OSError, HTTPError, KeyError, TypeError, ValueError):
            access = None
        return {'items': sorted(records, key=lambda row: row['id'], reverse=True),
                'agent_access': access}

    def workspace_memories(project):
        # The runtime resolves scopes. Never enumerate the physical knowledge folder.
        groups = [('user', '关于我'), ('feedback', '偏好与习惯'), ('project', '项目记忆'), ('reference', '参考信息')]
        records = {kind: [] for kind, _ in groups}
        now = datetime.now(timezone.utc).timestamp()
        for query, label in memory_scopes(project):
            result = call('/memories?status=confirmed&' + query)
            for item in result['items']:
                if item['scope'] != result['scope'] or item['status'] != 'confirmed':
                    continue
                expiry = item.get('expires_at')
                if expiry is not None and expiry <= now:
                    continue
                kind = item['category']
                if item['kind'] == 'preference' or (kind == 'user' and preference_slot(item['value'])):
                    kind = 'feedback'
                if kind not in records:
                    continue
                records[kind].append({**memory_entry(item), 'scope_label': label})
        return [{'name': label, 'path': 'knowledge/' + kind, 'kind': 'memory',
                 'records': sorted(records[kind], key=lambda row: row['id'], reverse=True)}
                for kind, label in groups if records[kind]]

    def memory_entry(item):
        return {'id': item['id'], 'project': item.get('project'), 'tasks': item.get('tasks', []),
                'key': item['key'], 'text': item['value'], 'kind': item['kind'],
                'scope': item['scope'], 'status': item['status'],
                'created_at': item.get('created_at') or memory_expiry(item.get('recorded_at')),
                'updated_at': item.get('updated_at'), 'expires_at': memory_expiry(item.get('expires_at'))}

    def workspace_file(relative):
        path, parts = _workspace_path(relative, require_file=True)
        if path.stat().st_size > 16 * 1024 * 1024:
            raise FileNotFoundError(relative)
        raw = path.read_bytes()
        mime_type = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        virtual = '/'.join(parts)
        if mime_type == 'application/pdf' or path.suffix.casefold() == '.pdf':
            return {'name': path.name, 'path': virtual, 'mime_type': 'application/pdf',
                    'preview_type': 'pdf', 'content_base64': base64.b64encode(raw).decode('ascii'),
                    'editable': False, 'revision': 'sha256:' + sha256(raw).hexdigest(),
                    'modified_at': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(), 'size': len(raw)}
        if mime_type.startswith('image/'):
            return {'name': path.name, 'path': virtual, 'mime_type': mime_type,
                    'preview_type': 'image', 'content_base64': base64.b64encode(raw).decode('ascii'),
                    'editable': False, 'revision': 'sha256:' + sha256(raw).hexdigest(),
                    'modified_at': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
        try:
            content = raw.decode('utf-8')
        except UnicodeDecodeError:
            return {'name': path.name, 'path': virtual, 'mime_type': mime_type,
                    'preview_type': 'binary', 'size': len(raw), 'editable': False,
                    'revision': 'sha256:' + sha256(raw).hexdigest(),
                    'modified_at': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
        preview_type = 'html' if path.suffix.casefold() in {'.html', '.htm'} else 'text'
        return {'name': path.name, 'path': virtual, 'mime_type': mime_type,
                'preview_type': preview_type, 'content': content, 'editable': preview_type == 'text',
                'revision': 'sha256:' + sha256(raw).hexdigest(),
                'modified_at': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
                'size': len(raw)}

    def workspace_action(payload):
        if not isinstance(payload, dict):
            raise ValueError('invalid workspace action')
        action = str(payload.get('action') or '')
        raw_path = str(payload.get('path') or '')
        if action == 'save':
            path, parts = _workspace_path(raw_path, require_file=True)
            content = payload.get('content')
            if not isinstance(content, str) or len(content.encode('utf-8')) > 16 * 1024 * 1024:
                raise ValueError('invalid file content')
            expected_revision = payload.get('revision')
            old_revision = workspace_revision(path)
            if expected_revision and expected_revision != old_revision:
                record_workspace_operation(action, '/'.join(parts), outcome='rejected', old_revision=old_revision,
                                           error_code='revision_conflict', request_id=payload.get('_request_id'))
                raise WorkspaceConflict('文件已被其他窗口修改，请重新读取后再保存')
            try:
                path.write_text(content, encoding='utf-8', newline='')
            except OSError as error:
                raise ValueError('文件保存失败') from error
            new_revision = workspace_revision(path)
            operation_id = record_workspace_operation(action, '/'.join(parts), old_revision=old_revision,
                                                      new_revision=new_revision, request_id=payload.get('_request_id'))
            return {'ok': True, 'action': action, 'path': '/'.join(parts), 'name': path.name,
                    'revision': new_revision, 'operation_id': operation_id}

        parts = _workspace_parts(raw_path)
        if action in {'create-folder', 'create-file'}:
            name = str(payload.get('name') or '').strip()
            if not name or '/' in name or '\\' in name or name in {'.', '..'} or name.startswith('.'):
                raise ValueError('invalid name')
            if not raw_path:
                raise ValueError('不能直接在工作目录根部创建文件，请先选择产物、记忆库或收件箱')
            parent = _workspace_path(raw_path)[0]
            if parent is None or not parent.is_dir():
                raise FileNotFoundError(raw_path)
            target = (parent / name).resolve(strict=False)
            if target.parent != parent.resolve(strict=False) or target.exists():
                raise ValueError('目标已存在或路径无效')
            if action == 'create-folder':
                target.mkdir()
            else:
                target.write_text('', encoding='utf-8')
            operation_id = record_workspace_operation(action, _workspace_virtual(target), request_id=payload.get('_request_id'))
            return {'ok': True, 'action': action, 'path': _workspace_virtual(target), 'name': name, 'operation_id': operation_id}

        path, parts = _workspace_path(raw_path)
        exposed_roots = {root.resolve(strict=False) for root in configured_roots.values()
                         if root and root != configured_roots.get('project')}
        agents_path = (configured_roots.get('project') / 'AGENTS.md'
                       if configured_roots.get('project') else None)
        if action == 'rename':
            name = str(payload.get('name') or '').strip()
            if (not path.exists() or path in exposed_roots or path == agents_path
                    or not name or '/' in name or '\\' in name or name.startswith('.')):
                raise ValueError('invalid rename')
            target = (path.parent / name).resolve(strict=False)
            if target.parent != path.parent or target.exists():
                raise ValueError('目标已存在或路径无效')
            path.rename(target)
            operation_id = record_workspace_operation(action, _workspace_virtual(target), request_id=payload.get('_request_id'))
            return {'ok': True, 'action': action, 'path': _workspace_virtual(target), 'name': name, 'operation_id': operation_id}
        if action == 'delete':
            if not path.exists() or path in exposed_roots or path == agents_path:
                raise ValueError('invalid delete')
            if path.is_dir():
                if any(path.iterdir()):
                    raise ValueError('文件夹不为空')
                path.rmdir()
            else:
                path.unlink()
            operation_id = record_workspace_operation(action, '/'.join(parts), request_id=payload.get('_request_id'))
            return {'ok': True, 'action': action, 'path': '/'.join(parts), 'operation_id': operation_id}
        raise ValueError('unknown workspace action')

    def environment_scope(task_id, relative=''):
        """Return only files covered by the task's persisted read grant.

        The bridge never walks a project just because it is the launch directory.
        A directory is listed only when the Runtime permission record covers it or
        when it contains an explicitly granted file/root. Paths returned to the
        browser are relative to the project root; the absolute root is not used
        for any subsequent client-side path expansion.
        """
        task = call(f'/runtime/tasks/{int(task_id)}')
        root_value = task.get('project_directory')
        permission = task.get('permission') or {}
        if (not root_value or permission.get('state') != 'authorized'
                or 'document.read' not in set(permission.get('capabilities') or ())):
            return {'directory': root_value, 'items': [], 'rules': {}}
        try:
            root = Path(root_value).resolve(strict=True)
            if not root.is_dir():
                return {'directory': str(root), 'items': [], 'rules': {}}
        except (OSError, RuntimeError, ValueError):
            return {'directory': root_value, 'items': [], 'rules': {}}

        def resolve_grant(value):
            try:
                path = Path(value).expanduser().resolve(strict=False)
            except (OSError, RuntimeError, ValueError, TypeError):
                return None
            return path if path == root or root in path.parents else None

        roots = {path for value in permission.get('read_roots') or () if (path := resolve_grant(value)) is not None}
        files = {path for value in permission.get('read_files') or () if (path := resolve_grant(value)) is not None}
        granted = roots | files

        def relative_path(path):
            return path.relative_to(root).as_posix()

        def visible_path(path):
            if protected_project_path(path.relative_to(root)) or any(part.startswith('.') for part in path.relative_to(root).parts):
                return False
            return True

        def has_granted_descendant(path):
            return any(path == candidate or path in candidate.parents for candidate in granted)

        def permitted(path):
            return any(path == grant or grant in path.parents for grant in roots) or path in files

        requested = str(relative or '').strip().replace('\\', '/')
        if requested in ('.', './'):
            requested = ''
        parts = [part for part in requested.split('/') if part]
        if any(part in ('.', '..') for part in parts):
            raise ValueError('invalid relative path')
        target = (root.joinpath(*parts)).resolve(strict=False)
        if ((target != root and root not in target.parents)
                or not target.is_dir() or not (permitted(target) or has_granted_descendant(target))):
            return {'directory': str(root), 'items': [], 'rules': {}}

        items = []
        try:
            children = sorted(target.iterdir(), key=lambda path: (not path.is_dir(), path.name.casefold()))
        except OSError:
            children = []
        for child in children:
            if child.is_symlink() or not visible_path(child):
                continue
            if child.is_dir():
                if not (permitted(child) or has_granted_descendant(child)):
                    continue
                kind = 'directory'
            elif child.is_file():
                if not permitted(child):
                    continue
                kind = 'file'
            else:
                continue
            rel = relative_path(child)
            items.append({'name': child.name, 'path': rel, 'kind': kind,
                          'status': '已授权' if kind == 'directory' else '只读'})

        agents = root / 'AGENTS.md'
        agents_visible = agents.is_file() and not agents.is_symlink() and visible_path(agents) and permitted(agents)
        return {'directory': str(root), 'items': items,
                'rules': {'present': agents_visible, 'loaded': False}}

    def environment_file(task_id, relative):
        data = environment_scope(task_id, '')
        root_value = data.get('directory')
        if not root_value:
            raise FileNotFoundError(relative)
        root = Path(root_value).resolve(strict=True)
        permission = call(f'/runtime/tasks/{int(task_id)}').get('permission') or {}
        if (permission.get('state') != 'authorized'
                or 'document.read' not in set(permission.get('capabilities') or ())):
            raise FileNotFoundError(relative)
        requested = str(relative or '').replace('\\', '/').strip('/')
        parts = [part for part in requested.split('/') if part]
        if not parts or any(part in ('.', '..') for part in parts):
            raise FileNotFoundError(relative)
        path = (root.joinpath(*parts)).resolve(strict=True)
        if path == root or root not in path.parents or path.is_symlink() or protected_project_path(path.relative_to(root)):
            raise FileNotFoundError(relative)
        def grant_path(value):
            try:
                candidate = Path(value).expanduser().resolve(strict=False)
            except (OSError, RuntimeError, ValueError, TypeError):
                return None
            return candidate if candidate == root or root in candidate.parents else None

        allowed = set()
        for value in permission.get('read_files') or ():
            candidate = grant_path(value)
            if candidate == path:
                allowed.add(candidate)
        for value in permission.get('read_roots') or ():
            candidate = grant_path(value)
            if candidate is not None and (candidate == path or candidate in path.parents):
                allowed.add(candidate)
        if not path.is_file() or not allowed or path.stat().st_size > 1024 * 1024:
            raise FileNotFoundError(relative)
        content = path.read_bytes().decode('utf-8', errors='replace')
        return {'name': path.name, 'path': path.relative_to(root).as_posix(),
                'mime_type': mimetypes.guess_type(path.name)[0] or 'text/plain', 'content': content}

    class Preview(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, mime='application/json', status=200):
            try:
                self.send_response(status)
                self.send_header('Content-Type', mime + '; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; frame-src 'self' data: blob:; child-src 'self' data: blob:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # 客户端取消请求时，连接断开是正常的，不要污染启动终端。
                return

        def send_artifact_file(self, content, *, name, download):
            if len(content) > 128 * 1024 * 1024:
                return self.send_error(413)
            mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
            disposition = 'attachment' if download else 'inline'
            clean_name = name.replace('\\', '_').replace('"', '_').replace('\r', '_').replace('\n', '_')
            suffix = Path(clean_name).suffix
            safe_name = ''.join(character for character in clean_name if ord(character) < 128) or ('artifact' + suffix)
            encoded_name = quote(clean_name, safe='')
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Disposition', f'{disposition}; filename="{safe_name}"; filename*=UTF-8\'\'{encoded_name}')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def console_request(self, *, write=False):
            try:
                body = None
                if write:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 65536:
                        return self.send_error(413)
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict):
                        return self.send_error(400)
                if self.path.startswith('/console/'):
                    result = console_data(self.path[9:], body)
                else:
                    result = call(self.path, 'POST' if write else 'GET', body)
                return self.reply(json.dumps(result).encode())
            except HTTPError as error:
                return self.reply(json.dumps({'error': self.upstream_error(error)}).encode(), status=error.code)
            except (OSError, KeyError, ValueError, TypeError):
                return self.reply(b'{}', status=502)

        def workbench_data(self, *, write=False):
            # 精确白名单之外仍由原入口处理；不把任意路径或文件系统暴露给页面。
            if self.headers.get('Host') != host or (write and self.headers.get('Origin') != 'http://' + host):
                return self.send_error(403)
            try:
                body = None
                if write:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 1024 * 1024:
                        return self.send_error(413)
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict):
                        return self.send_error(400)
                if write and urlsplit(self.path).path == '/runtime/project-permissions':
                    from urllib.parse import urlencode
                    session_id = body.get('session_id')
                    if session_id is not None and (not isinstance(session_id, int) or session_id <= 0):
                        return self.send_error(400)
                    mode = body.get('mode')
                    if mode == 'ask' and set(body) <= {'mode', 'session_id'}:
                        query = {'mode': 'interactive'}
                    elif (mode in ('auto', 'full') and set(body) <= {'mode', 'fingerprint', 'session_id'}
                          and isinstance(body['fingerprint'], str) and re.fullmatch('[0-9a-f]{64}', body['fingerprint'])):
                        query = {'mode': 'smart', 'project_checks': True, 'desktop_mode': mode,
                                 'delegated': mode == 'auto', 'fingerprint': body['fingerprint']}
                    else:
                        return self.send_error(400)
                    if session_id is not None:
                        query['session_id'] = session_id
                    call(urlsplit(self.path).path + '?' + urlencode(query), 'PUT')
                    get_query = {'session_id': session_id} if session_id is not None else {}
                    data = call('/runtime/project-permissions' + ('?' + urlencode(get_query) if get_query else ''))
                else:
                    data = call(self.path, 'POST' if write else 'GET', body)
                return self.reply(json.dumps(data, ensure_ascii=False).encode())
            except HTTPError as error:
                return self.reply(json.dumps({'error': self.upstream_error(error)}).encode(), status=error.code)
            except (OSError, ValueError, TypeError):
                return self.reply(b'{}', status=502)

        def do_GET(self):
            if self.headers.get('Host') != host:
                return self.send_error(403)
            if self.path in {'/state/work.js', '/components/work.js', '/panels/work.js',
                              '/renderers/message.js', '/components/work.css'}:
                mime = 'text/css' if self.path.endswith('.css') else 'text/javascript'
                return self.reply((directory / self.path[1:]).read_bytes(), mime)
            if self.path not in ('/', '/workspace.js') and not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                return self.send_error(403)
            if self.path == '/runtime/background':
                return self.workbench_data()
            if re.fullmatch(r'/(?:main-conversation|proactive-chat/session|runtime/tasks)/[1-9][0-9]{0,18}/usage'
                            r'|/main-conversation/[1-9][0-9]{0,18}/tasks/[1-9][0-9]{0,18}/requirements'
                            r'|/runtime/(?:project-permissions(?:\?.*)?|smart-trust\?desktop_mode=(?:auto|full))'
                            r'|/runtime/work-notices(?:/preferences|\?before=[1-9][0-9]{0,18})?', self.path):
                return self.workbench_data()
            if re.fullmatch(r'/conversation-models(?:/(?:main|work|proactive)/[0-9]{1,18})?|/conversations/work(?:/[1-9][0-9]{0,17})?|/console/(?:sandbox|system|recovery|trace/[1-9][0-9]*|budget|skills|connections|quality)|/model-connections', self.path):
                return self.console_request()
            workspace = urlsplit(self.path)
            if workspace.path == '/workspace-contract':
                return self.reply(json.dumps(workspace_contract(), ensure_ascii=False).encode())
            explanation = re.fullmatch(r'/memory-explanation/([1-9][0-9]*)', workspace.path)
            if explanation:
                try:
                    data = call('/main-conversation/memories/%s/explanation' % explanation.group(1))
                    return self.reply(json.dumps(data, ensure_ascii=False).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            if workspace.path == '/memory-profile':
                try:
                    data = memory_profile(configured_roots['project'])
                    return self.reply(json.dumps(data, ensure_ascii=False).encode())
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=503)
            if workspace.path == '/workspace-tree':
                try:
                    path = parse_qs(workspace.query).get('path', [''])[0]
                    return self.reply(json.dumps(workspace_scope(path), ensure_ascii=False).encode())
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=404)
            if workspace.path == '/workspace-file':
                try:
                    path = parse_qs(workspace.query).get('path', [''])[0]
                    return self.reply(json.dumps(workspace_file(path), ensure_ascii=False).encode())
                except (OSError, KeyError, TypeError, ValueError, FileNotFoundError):
                    return self.send_error(404)
            environment_match = re.fullmatch(r'/environment/([1-9][0-9]*)', self.path)
            if environment_match:
                try:
                    result = call(f'/runtime/tasks/{environment_match.group(1)}/project-files')
                    return self.reply(json.dumps(result).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            environment_file = urlsplit(self.path)
            file_match = re.fullmatch(r'/environment-file/([1-9][0-9]*)', environment_file.path)
            if file_match:
                values = parse_qs(environment_file.query).get('path', [])
                if len(values) != 1 or not values[0]:
                    return self.send_error(400)
                try:
                    result = call(f'/runtime/tasks/{file_match.group(1)}/project-file?path={quote(values[0], safe="")}')
                    return self.reply(json.dumps(result).encode())
                except HTTPError as error:
                    return self.reply(json.dumps({'error': f'HTTP {error.code}'}).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            if self.path.startswith('/artifact-file/'):
                if not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                    return self.send_error(403)
                parsed = urlsplit(self.path)
                match = re.fullmatch(r'/artifact-file/([1-9][0-9]{0,18})/([1-9][0-9]{0,18})', parsed.path)
                if not match:
                    return self.send_error(404)
                try:
                    task_id, artifact_id = (int(value) for value in match.groups())
                    task = call(f'/runtime/tasks/{task_id}')
                    item = next((row for row in task.get('artifacts', [])
                                 if row.get('id') == artifact_id and row.get('kind') == 'runtime_file'), None)
                    location = item.get('file_path') if item else None
                    if not location:
                        return self.send_error(404)
                    # Deliver the exact bytes checked by the Runtime, never a mutable working copy.
                    suffix = '?published=true' if item.get('archive_path') else ''
                    result = call(f'/runtime/tasks/{task_id}/artifacts/{artifact_id}{suffix}')
                    return self.send_artifact_file(result['content'].encode('utf-8'), name=Path(location).name,
                                                   download=parsed.query == 'download=1')
                except HTTPError as error:
                    return self.reply(json.dumps({'error': self.upstream_error(error)},
                                                 ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.send_error(404)
            parsed = urlsplit(self.path)
            if match := re.fullmatch(r'/environment/([1-9][0-9]*)', parsed.path):
                try:
                    path = parse_qs(parsed.query).get('path', [''])[0]
                    self.reply(json.dumps(environment_scope(int(match.group(1)), path), ensure_ascii=False).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    self.send_error(404)
                return
            if match := re.fullmatch(r'/environment-file/([1-9][0-9]*)', parsed.path):
                try:
                    path = parse_qs(parsed.query).get('path', [''])[0]
                    self.reply(json.dumps(environment_file(int(match.group(1)), path), ensure_ascii=False).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError, FileNotFoundError):
                    self.send_error(404)
                return
            if self.path == '/':
                self.reply((directory / 'index.html').read_bytes().replace(
                    b'<html ', f'<html data-live="true" data-mode="{mode}" data-desktop="{str(desktop).lower()}" '.encode(), 1), 'text/html')
            elif self.path == '/workspace.js':
                self.reply((directory / 'workspace.js').read_bytes(), 'text/javascript')
            elif self.path == '/settings':
                self.chat(None)
            elif (self.path in ('/proactive', '/proactive-sessions')
                  or re.fullmatch(r'/proactive-session/[1-9][0-9]*', self.path)
                  or re.fullmatch(r'/proactive-access\?session_id=[1-9][0-9]*', self.path)):
                self.chat(None)
            elif self.path == '/memory':
                self.chat(None)
            elif self.path in ('/integrations/wechat', '/integrations/wechat/sessions', '/integrations/wechat/files') or re.fullmatch(r'/integrations/wechat/reports/[1-9][0-9]*', self.path):
                try:
                    self.reply(json.dumps(call(self.path)).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    self.reply(b'{}', status=502)
            elif urlsplit(self.path).path in {'/schedules', '/schedules/options', '/schedules/history', '/schedule-artifacts'} or re.fullmatch(r'/schedules/[1-9][0-9]*', urlsplit(self.path).path):
                try:
                    result = schedule_artifacts() if urlsplit(self.path).path == '/schedule-artifacts' else schedules(self.path)
                    payload = {'schedules': result} if self.path == '/schedules' and isinstance(result, list) else result
                    self.reply(json.dumps(payload, ensure_ascii=False).encode())
                except HTTPError as error:
                    self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    self.reply(json.dumps(error_payload('upstream_unavailable', '定时任务暂时无法读取', retryable=True, state='unknown'), ensure_ascii=False).encode(), status=502)
            elif self.path == '/navigation-summary':
                try:
                    self.reply(json.dumps(call('/navigation-summary')).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    self.reply(b'{}', status=502)
            elif (trace_match := re.fullmatch(r'/trace/([A-Za-z0-9_-]+)', self.path)):
                try:
                    self.reply(json.dumps(call(f'/traces/{trace_match.group(1)}'), ensure_ascii=False).encode())
                except HTTPError as error:
                    self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    self.reply(json.dumps(error_payload('upstream_unavailable', '本轮过程暂时无法读取', retryable=True, state='unknown'), ensure_ascii=False).encode(), status=502)
            elif (trace_request_match := re.fullmatch(r'/trace-request/([A-Za-z0-9._:%-]+)', self.path)):
                try:
                    request_id = trace_request_match.group(1)
                    result = call('/traces?request_id=' + quote(request_id, safe=''))
                    self.reply(json.dumps(result, ensure_ascii=False).encode())
                except HTTPError as error:
                    self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    self.reply(json.dumps(error_payload('upstream_unavailable', '本轮过程暂时无法读取', retryable=True, state='unknown'), ensure_ascii=False).encode(), status=502)
            elif parsed.path == '/chat' or re.fullmatch(r'/activity(?:/[1-9][0-9]{0,18}){0,2}', self.path):
                self.chat(None)
            else:
                self.send_error(404)

        def do_PATCH(self):
            if (not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode())
                    or self.headers.get('Host') != host
                    or self.headers.get('Origin') != 'http://' + host):
                return self.send_error(403)
            match = re.fullmatch(r'/schedules/([1-9][0-9]*)', urlsplit(self.path).path)
            if not match:
                return self.send_error(404)
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 65536:
                    return self.send_error(413)
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    return self.send_error(400)
                result = call(f'/runtime/schedules/{match.group(1)}', 'PATCH', payload)
                return self.reply(json.dumps(result, ensure_ascii=False).encode())
            except HTTPError as error:
                return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                return self.reply(json.dumps({'error':'定时任务更新失败'}, ensure_ascii=False).encode(), status=502)

        def do_POST(self):
            if not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                return self.send_error(403)
            if re.fullmatch(r'/runtime/background/[a-z][a-z-]{0,47}/restart', self.path):
                return self.workbench_data(write=True)
            if re.fullmatch(r'/main-conversation/[1-9][0-9]{0,18}/(?:work-snapshot|tasks/[1-9][0-9]{0,18}/'
                            r'(?:requirements|choice|initial-authorization))|/runtime/project-permissions|/runtime/work-notices/(?:read|preferences)|/runtime/work-observations/control|/runtime/schedules/library/(?:query|read)', self.path):
                return self.workbench_data(write=True)
            if self.path == '/proactive-access':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    session_id = body.get('session_id'); mode = body.get('mode')
                    if not isinstance(session_id, int) or session_id <= 0 or mode not in {'autonomous','on_request','offline'}:
                        return self.send_error(400)
                    result = call(f'/proactive-chat/session/{session_id}/access', 'PUT', {'mode': mode})
                    return self.reply(json.dumps(result, ensure_ascii=False).encode())
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            allowed = ('/runtime/work-progress/dialogue', '/runtime/work-progress/confirm', '/chat', '/switch', '/task', '/clipboard-image', '/memory/action', '/decision',
                       '/settings/action', '/proactive-read', '/proactive-send', '/proactive-create', '/chat/stop', '/conversation-fork', '/artifact-action',
                       '/artifact-feedback', '/artifact-revise', '/workspace-action',
                       '/integrations/wechat/binding', '/integrations/wechat/binding/poll', '/integrations/wechat/sessions/main',
                       '/conversation-prediction')
            wechat_match = re.fullmatch(r'/integrations/wechat/(?:files/([1-9][0-9]*)|sessions/([1-9][0-9]*)|reports/([1-9][0-9]*))', self.path)
            proactive_send_match = re.fullmatch(r'/proactive-session/([1-9][0-9]*)/send', self.path)
            start = re.fullmatch(r'/runtime/work-progress/[1-9][0-9]{0,18}/start', self.path)
            schedule_create = self.path in {'/schedules', '/schedules/preview', '/schedules/suggestions'}
            schedule_action = re.fullmatch(r'/schedules/([1-9][0-9]*)/(pause|resume|cancel|hide|run|retry)', urlsplit(self.path).path)
            console_action = re.fullmatch(r'/conversation-models/(?:main|work|proactive)/[0-9]{1,18}|/conversations/(?:work|(?:work|proactive)/[1-9][0-9]{0,17}/manage)|/main-conversation/sessions/[1-9][0-9]{0,17}/manage|/console/(?:budget|revoke|feedback|save/[1-9][0-9]*)', self.path)
            if ((self.path not in allowed and not console_action and not start and not wechat_match and not proactive_send_match and not schedule_create and not schedule_action)
                    or self.headers.get('Host') != host
                    or self.headers.get('Origin') != 'http://' + host):
                return self.send_error(403)
            if console_action:
                return self.console_request(write=True)
            if schedule_create:
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 65536:
                        return self.send_error(413)
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        return self.send_error(400)
                    result = call('/runtime' + self.path, 'POST', payload)
                    return self.reply(json.dumps(result, ensure_ascii=False).encode())
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps({'error': '定时任务创建失败'}, ensure_ascii=False).encode(), status=502)
            if schedule_action:
                plan_id, action = schedule_action.groups()
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    payload = json.loads(self.rfile.read(size)) if size else {}
                    if not isinstance(payload, dict):
                        return self.send_error(400)
                    if action == 'run':
                        upstream = f'/runtime/schedules/{plan_id}/run'
                    else:
                        upstream = f'/runtime/schedules/{plan_id}/{action}'
                    result = call(upstream, 'POST', payload)
                    return self.reply(json.dumps(result, ensure_ascii=False).encode())
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps(error_payload('upstream_unavailable', '定时任务操作暂时无法确认', retryable=True, state='unknown'), ensure_ascii=False).encode(), status=502)
            model_connection_match = re.fullmatch(r'/model-connections(?:/([a-f0-9]{16})(?:/discover|/models/([^/]+)(?:/(?:probe|activate))?)?)?', self.path)
            if model_connection_match:
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    payload = json.loads(self.rfile.read(size)) if size else {}
                    if not isinstance(payload, dict): return self.send_error(400)
                    connection_id, model_name = model_connection_match.groups()
                    if self.path.endswith('/discover'):
                        upstream = f'/model-connections/{connection_id}/discover'
                    elif self.path.endswith('/probe'):
                        upstream = f'/model-connections/{connection_id}/models/{model_name}/probe'
                    elif self.path.endswith('/activate'):
                        upstream = f'/model-connections/{connection_id}/models/{model_name}/activate'
                    elif connection_id and model_name:
                        upstream = f'/model-connections/{connection_id}/models/{model_name}'
                    else:
                        upstream = '/model-connections'
                    result = call(upstream, 'POST', payload)
                    return self.reply(json.dumps(result, ensure_ascii=False).encode(), status=201 if upstream == '/model-connections' else 200)
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps({'error': '模型连接操作失败'}, ensure_ascii=False).encode(), status=502)
            if self.path == '/conversation-prediction':
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 65536:
                        return self.send_error(413)
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        return self.send_error(400)
                    result = call('/conversation-prediction', 'POST', payload)
                    return self.reply(json.dumps(result, ensure_ascii=False).encode())
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps({'error': '预测暂时无法确认'}, ensure_ascii=False).encode(), status=502)
            if self.path == '/conversation-fork':
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    payload = json.loads(self.rfile.read(size)) if size else {}
                    result = call('/main-conversation/fork', 'POST', payload if isinstance(payload, dict) else {})
                    return self.reply(json.dumps(result, ensure_ascii=False).encode(), status=201)
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps({'error': '会话分支创建失败'}, ensure_ascii=False).encode(), status=502)
            if self.path == '/chat/stop':
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    payload = json.loads(self.rfile.read(size)) if size else {}
                    result = call('/main-conversation/interrupt', 'POST', payload if isinstance(payload, dict) else {})
                    return self.reply(json.dumps(result, ensure_ascii=False).encode(), status=202)
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps({'error': '中断请求暂时无法确认'}, ensure_ascii=False).encode(), status=502)
            if self.path == '/workspace-action':
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 16 * 1024 * 1024:
                        return self.send_error(413)
                    payload = json.loads(self.rfile.read(size))
                    if isinstance(payload, dict): payload['_request_id'] = self.headers.get('X-Request-ID')
                    result = workspace_action(payload)
                    return self.reply(json.dumps(result, ensure_ascii=False).encode())
                except WorkspaceConflict as error:
                    return self.reply(json.dumps({'ok': False, **error_payload('revision_conflict', str(error), retryable=False)}, ensure_ascii=False).encode(), status=409)
                except FileNotFoundError as error:
                    return self.reply(json.dumps({'ok': False, **error_payload('not_found', str(error) or '工作区文件不存在')}, ensure_ascii=False).encode(), status=404)
                except PermissionError as error:
                    return self.reply(json.dumps({'ok': False, **error_payload('permission_denied', str(error) or '没有权限操作工作区')}, ensure_ascii=False).encode(), status=403)
                except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                    return self.reply(json.dumps({'ok': False, **error_payload('invalid_request', str(error) or '工作区操作失败')}, ensure_ascii=False).encode(), status=400)

            if self.path.startswith('/runtime/work-progress/'):
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 65536:
                        return self.send_error(413)
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        return self.send_error(400)
                    self.chat(payload)
                except ValueError:
                    return self.send_error(400)
                return
            if self.path.startswith('/integrations/wechat/'):
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 <= size <= 65536:
                        return self.send_error(413)
                    payload = json.loads(self.rfile.read(size)) if size else None
                    result = call(self.path, 'POST', payload)
                    return self.reply(json.dumps(result).encode())
                except HTTPError as error:
                    return self.reply(json.dumps({'error': self.upstream_error(error)}).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                    return self.reply(json.dumps({'error':'微信操作暂时无法确认'}).encode(), status=502)
            if proactive_send_match or self.path in ('/proactive-create', '/memory/action', '/decision', '/settings/action', '/proactive-read',
                             '/proactive-send', '/artifact-action', '/artifact-feedback', '/artifact-revise'):
                self.chat(None)
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= (14 * 1024 * 1024 if self.path == '/clipboard-image' else 65536):
                    return self.send_error(413)
                raw = self.rfile.read(size)
                if self.path == '/clipboard-image':
                    self.store_clipboard_image(raw)
                    return
                if self.headers.get('Content-Type', '').split(';', 1)[0].lower() == 'application/json':
                    payload = json.loads(raw)
                    if not isinstance(payload, dict) or not str(payload.get('prompt', '')).strip():
                        return self.send_error(400)
                    self.chat({'prompt': str(payload['prompt']).strip(), 'images': payload.get('images', []),
                               'skill_version': payload.get('skill_version') if self.path == '/chat' else None,
                               'thread_id': payload.get('thread_id'), 'references': payload.get('references', [])})
                else:
                    prompt = raw.decode().strip()
                    if not prompt:
                        return self.send_error(400)
                    self.chat(prompt)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                return self.send_error(400)

        def _wechat_mutation(self, method):
            if not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                return self.send_error(403)
            if self.headers.get('Host') != host or self.headers.get('Origin') != 'http://' + host:
                return self.send_error(403)
            allowed = {
                'PUT': ('/integrations/wechat/sessions/main/share',),
                'DELETE': ('/integrations/wechat/binding', '/integrations/wechat/sessions/main/share'),
            }
            match = re.fullmatch(r'/integrations/wechat/(?:sessions/([1-9][0-9]*)|reports/([1-9][0-9]*))(?:/share)?', self.path)
            if self.path not in allowed.get(method, ()) and not match:
                return self.send_error(403)
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 <= size <= 65536:
                    return self.send_error(413)
                payload = json.loads(self.rfile.read(size)) if size else None
                result = call(self.path, method, payload)
                return self.reply(json.dumps(result).encode())
            except HTTPError as error:
                return self.reply(json.dumps({'error': self.upstream_error(error)}).encode(), status=error.code)
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                return self.reply(json.dumps({'error':'微信操作暂时无法确认'}).encode(), status=502)

        def do_PUT(self):
            return self._wechat_mutation('PUT')

        def do_DELETE(self):
            if not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                return self.send_error(403)
            match = re.fullmatch(r'/model-connections/([a-f0-9]{16})', self.path)
            if match:
                try:
                    result = call(self.path, 'DELETE', None)
                    return self.reply(json.dumps(result, ensure_ascii=False).encode())
                except HTTPError as error:
                    return self.reply(json.dumps(self.upstream_payload(error), ensure_ascii=False).encode(), status=error.code)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(json.dumps({'error': '模型连接删除失败'}, ensure_ascii=False).encode(), status=502)
            return self._wechat_mutation('DELETE')

        def store_clipboard_image(self, raw):
            if not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                return self.send_error(403)
            try:
                payload = json.loads(raw)
                mime = payload.get('mime_type')
                encoded = payload.get('data')
                if mime not in {'image/png', 'image/jpeg', 'image/webp', 'image/bmp'} or not isinstance(encoded, str):
                    raise ValueError
                data = base64.b64decode(encoded, validate=True)
                if not 1 <= len(data) <= 10 * 1024 * 1024:
                    raise ValueError
                signatures = {'image/png': data.startswith(b'\x89PNG\r\n\x1a\n'),
                              'image/jpeg': data.startswith(b'\xff\xd8\xff'),
                              'image/webp': len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP',
                              'image/bmp': data.startswith(b'BM')}
                if not signatures[mime]:
                    raise ValueError
                directory = Path(tempfile.mkdtemp(prefix='outpost-clipboard-'))
                directory.chmod(0o700)
                suffix = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp', 'image/bmp': '.bmp'}[mime]
                path = directory / ('image' + suffix)
                path.write_bytes(data)
                path.chmod(0o600)
                self.reply(json.dumps({'path': str(path), 'mime_type': mime}).encode())
            except (ValueError, KeyError, binascii.Error, json.JSONDecodeError):
                self.send_error(400, '图片格式或内容无效')

        def upstream_payload(self, error, default='本机服务暂时无法确认'):
            status = getattr(error, 'code', 502)
            message = self.upstream_error(error) if isinstance(error, HTTPError) else default
            if status == 404:
                code, state, retryable = 'not_found', 'known', False
            elif status == 409:
                code, state, retryable = 'state_conflict', 'known', False
            elif status == 422:
                code, state, retryable = 'invalid_request', 'known', False
            elif status >= 500:
                code, state, retryable = 'upstream_unavailable', 'unknown', True
            else:
                code, state, retryable = 'upstream_error', 'known', False
            return error_payload(code, message, retryable=retryable, state=state)

        @staticmethod
        def upstream_error(error):
            try:
                raw = error.read(4096).decode('utf-8', errors='replace')
                body = json.loads(raw) if raw else {}
                detail = body.get('detail') if isinstance(body, dict) else None
                if isinstance(detail, str) and detail.strip():
                    return detail.strip()[:500]
            except (OSError, ValueError, TypeError):
                pass
            return f'本机服务返回 HTTP {error.code}'

        def chat(self, data):
            proactive_send_match = re.fullmatch(r'/proactive-session/([1-9][0-9]*)/send', self.path)
            if not compare_digest(self.headers.get('X-Preview', '').encode(), key.encode()):
                return self.send_error(403)
            if self.path == '/proactive':
                try:
                    state = call('/proactive-chat/session')
                    session_id = state.get('id')
                    messages = call(f'/proactive-chat/session/{session_id}')['messages'] if session_id else []
                    return self.reply(json.dumps({'session': state, 'messages': [
                        {'id': m['id'], 'role': m['role'], 'content': m['content'], 'created_at': m.get('created_at')}
                        for m in messages if m.get('role') in ('user', 'assistant')] }).encode())
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            if self.path == '/proactive-sessions':
                try:
                    result = call('/proactive-chat/sessions')
                    current = call('/proactive-chat/session')
                    return self.reply(json.dumps({**result, 'current_session_id': current.get('id')}).encode())
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            history_match = re.fullmatch(r'/proactive-session/([1-9][0-9]*)', self.path)
            if history_match:
                try:
                    return self.reply(json.dumps(call(f'/proactive-chat/session/{history_match.group(1)}')).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            access_match = re.fullmatch(r'/proactive-access\?session_id=([1-9][0-9]*)', self.path)
            if access_match:
                try:
                    return self.reply(json.dumps(call(f'/proactive-chat/session/{access_match.group(1)}/access')).encode())
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
            if self.path == '/settings':
                try:
                    result = call('/proactive-chat')
                    budget = result.get('shared_budget') or {}
                    session = call('/proactive-chat/session')
                    fields = ('pause_reason', 'quiet_until', 'unanswered_count', 'max_unanswered', 'min_idle_minutes',
                              'earliest_check_at', 'generation_status', 'generated_count', 'daily_limit')
                    result = {'enabled': bool(result.get('enabled')), 'paused': bool(result.get('paused')),
                              **{field: result.get(field) for field in fields},
                              'shared_budget': {k: budget.get(k) for k in ('used', 'limit')},
                              'unread': bool(session.get('unread'))}
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
                return self.reply(json.dumps(result).encode())
            if self.path == '/memory':
                try:
                    result = call('/memories?status=confirmed')
                    learning = call('/learning/preferences')
                    result = {'suggestions': learning.get('items', []), 'improvements': learning.get('improvements', []),
                              'items': [memory_entry(item) for item in result.get('items', [])]}
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
                return self.reply(json.dumps(result).encode())
            if self.path == '/artifact-revise':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    path = f"/runtime/tasks/{int(body['task_id'])}/artifacts/{int(body['artifact_id'])}/revise"
                    result = call(path, 'POST', {'text': body['text']})
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode(), status=202)
            if self.path == '/artifact-feedback':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    result = call(f"/runtime/tasks/{int(body['task_id'])}/artifacts/{int(body['artifact_id'])}/feedback", 'POST', {'text': body['text'], **({'choices': body['choices']} if 'choices' in body else {})})
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode())
            if self.path == '/artifact-action':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    result = call(f"/runtime/tasks/{int(body['task_id'])}/artifacts/{int(body['artifact_id'])}/accept", 'POST')
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode())
            if self.path == '/proactive-create':
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 1024 or json.loads(self.rfile.read(size)) != {}:
                        return self.send_error(400)
                    return self.reply(json.dumps(call('/proactive-chat/sessions', 'POST', {})).encode(), status=201)
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
            if proactive_send_match:
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    result = call(f'/proactive-chat/session/{proactive_send_match.group(1)}', 'POST', {'prompt': body['prompt']})
                    return self.reply(json.dumps(result).encode(), status=202)
                except (OSError, HTTPError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
            if self.path == '/proactive-send':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    result = call(f"/proactive-chat/session/{int(body['session_id'])}", 'POST', {'prompt': body['prompt']})
                    result = {'message_id': result.get('message_id'), 'messages': [
                        {'id': m['id'], 'role': m['role'], 'content': m['content'], 'created_at': m.get('created_at')}
                        for m in result.get('messages', []) if m.get('role') in ('user', 'assistant')],
                              'conversation_space': result.get('conversation_space', 'proactive'),
                              'session_kind': result.get('session_kind', 'proactive_message')}
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode())
            if self.path == '/proactive-read':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    result = call(f"/proactive-chat/session/{int(body['session_id'])}/read/{int(body['through'])}", 'PUT')
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode())
            if self.path == '/settings/action':
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    operation = body['operation']
                    if operation == 'on': payload = {'enabled': True}
                    elif operation == 'off': payload = {'enabled': False}
                    elif operation == 'pause': payload = {'paused': True}
                    elif operation == 'resume': payload = {'paused': False}
                    else: return self.send_error(400)
                    result = call('/proactive-chat', 'PUT', payload)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode())
            if self.path in ('/memory/action', '/decision'):
                try:
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    if self.path == '/memory/action':
                        memory_id = int(body['id']); operation = body['operation']
                        routes = {'confirm': ('/memories/%d/confirm' % memory_id, 'POST'),
                                  'dismiss': ('/memories/%d/dismiss' % memory_id, 'POST'),
                                  'disable': ('/memories/%d/disable' % memory_id, 'POST'),
                                  'delete': ('/memories/%d/delete' % memory_id, 'POST')}
                        if operation == 'correct':
                            result = call('/memories/%d' % memory_id, 'PUT', {
                                'key': body['key'], 'text': body['text'], 'scope': body['scope'], 'kind': body['kind'],
                                'expires_at': body.get('expires_at')})
                        else:
                            if operation not in routes: return self.send_error(400)
                            result = call(routes[operation][0], 'POST', {})
                    else:
                        task_id = int(body['task_id']); kind = body['kind']
                        if kind in ('web', 'local'):
                            if type(body.get('approved')) is not bool:
                                return self.send_error(400)
                            path = f'/runtime/tasks/{task_id}/{kind}-approval'
                            payload = {'request_id': body['request_id'], 'approved': body['approved'], 'once': True}
                        elif kind == 'confirmation':
                            path = f'/runtime/tasks/{task_id}/resolve'
                            payload = {'resolution': body['resolution'], 'tool_record_id': body['tool_record_id']}
                        elif kind in ('write', 'reject-write'):
                            action = 'approve-write' if kind == 'write' else 'reject-write'
                            path = f'/runtime/tasks/{task_id}/{action}/{int(body["tool_record_id"])}'
                            payload = None
                        elif kind in ('pause', 'resume', 'cancel', 'retry', 'recover'):
                            path = f'/runtime/tasks/{task_id}/{kind}'
                            payload = None
                        else: return self.send_error(400)
                        result = call(path, 'POST', payload)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=409)
                return self.reply(json.dumps(result).encode())
            if self.path.startswith('/activity'):
                try:
                    result = activity(self.path)
                except (OSError, KeyError, TypeError, ValueError):
                    return self.reply(b'{}', status=502)
                return self.reply(json.dumps(result).encode(), status=200 if result else 404)
            # Older workbenches do not have a cursor UI; keep their full history contract.
            limit = self.headers.get('X-History-Limit')
            if limit is not None and not re.fullmatch(r'[1-9][0-9]?|100', limit):
                return self.send_error(400)
            query = urlsplit(self.path).query
            if query and (not limit or not re.fullmatch(r'before_id=[1-9][0-9]{0,18}', query)):
                return self.send_error(400)
            writing = data is not None
            if writing and not lock.acquire(blocking=False):
                payload = error_payload('session_busy', '已有桌面操作正在处理，请稍后重试', retryable=True, state='known')
                return self.reply(json.dumps(payload, ensure_ascii=False).encode(), status=409)
            try:
                if data is not None:
                    if self.path.startswith('/runtime/work-progress/'):
                        result = call(self.path, 'POST', data)
                        if self.path.endswith('/start'):
                            result = {'task_id': result['task_id']}
                        return self.reply(json.dumps(result).encode())
                    active = owner()
                    suffix = f'&session_id={active}' if active else ''
                    last = call('/main-conversation?limit=1' + suffix)['messages']
                    expected_session = f"{active}:{last[-1]['id'] if last else 0}"
                    stamp = self.headers.get('X-Session', '')
                    current = stamp == expected_session
                    # 工作通知不进入对话上下文。只有在原会话中找到客户端锚点、且其后全是
                    # 通知时才接受发送；真实新对话、未知锚点和切换会话仍须先刷新。
                    if (not current and self.path == '/chat' and active and stamp.startswith(f'{active}:')
                            and last and last[-1].get('source') == 'work_notice'):
                        recent = call('/main-conversation?limit=100' + suffix)['messages']
                        for message in reversed(recent):
                            if stamp == f"{active}:{message['id']}":
                                current = True
                                break
                            if message.get('role') != 'assistant' or message.get('source') != 'work_notice':
                                break
                    if not current:
                        payload = error_payload(
                            'session_stale', '会话已更新，当前消息尚未发送，请重新读取会话',
                            retryable=False, state='known')
                        payload['current_session'] = expected_session
                        return self.reply(json.dumps(payload).encode(), status=409)
                    prompt = data.get('prompt') if isinstance(data, dict) else data
                    images = data.get('images', []) if isinstance(data, dict) else []
                    try:
                        references = selected_references(data.get('references', [])) if isinstance(data, dict) else []
                    except (OSError, ValueError, RuntimeError):
                        return self.reply(json.dumps({'error': '引用文件已变更、不可访问或已过期，请移除后重新选择。'}).encode(), status=422)
                    if self.path == '/task':
                        task_payload = dict(prompt=prompt, mode='background', from_work_progress=True,
                                            tool_call_limit=0, notify_completion=False)
                        if isinstance(data, dict):
                            thread = data.get('thread_id')
                            if type(thread) is int and thread > 0:
                                selected = call(f'/conversation-models/work/{thread}')
                                if selected['models']:
                                    task_payload['model_alias'] = selected['current']
                            task_payload['images'] = data.get('images', [])
                            task_payload['references'] = references
                            if task_payload['images'] or task_payload['references']:
                                task_payload['tool_call_limit'] = 8
                        result = call('/runtime/tasks', 'POST', task_payload)
                        return self.reply(json.dumps({'id': result['task_id']}).encode(), status=202)
                    if self.path == '/switch':
                        if prompt == 'new':
                            change = {'action': 'new'}
                        elif prompt.isascii() and prompt.isdecimal() and 0 < int(prompt) < 2**63:
                            change = {'action': 'open', 'session_id': int(prompt)}
                        else:
                            return self.send_error(400)
                        call('/main-conversation/session', 'PUT', change)
                        data = None
                request = ({'prompt': prompt, 'images': images, 'references': references, 'entry': 'desktop', 'client_controls': True,
                            **({'skill_version': data['skill_version']} if data.get('skill_version') else {}),
                            **({'request_id': data['request_id']} if data.get('request_id') else {})}
                           if isinstance(data, dict) and data else ({'prompt': prompt, 'images': images} if data else None))
                request_id = self.headers.get('X-Request-ID')
                if request is not None and request_id and 'request_id' not in request:
                    request['request_id'] = request_id
                if request:
                    if limit:
                        request['history_limit'] = int(limit)
                    result = call('/main-conversation', 'POST', request)
                else:
                    # Pin each poll to one owner, after any requested switch.
                    active = owner()
                    params = [part for part in (f'session_id={active}' if active else '',
                              f'limit={limit}' if limit else '', query) if part]
                    result = call('/main-conversation' + ('?' + '&'.join(params) if params else ''))
                messages = [{'role': m['role'], 'content': m['content'], 'id': m['id'],
                             **{k: m[k] for k in ('blocks_version', 'blocks', 'session_id', 'source', 'created_at', 'reference_names') if k in m},
                             **({'image_count': m['image_count']} if m.get('image_count') else {})}
                            for m in result['messages'] if m['role'] in ('user', 'assistant')]
                if query or self.headers.get('X-History-Only') == '1':
                    return self.reply(json.dumps(dict(messages=messages, owner=active,
                        history_has_more=bool(result.get('history_has_more'))), ensure_ascii=False).encode())
                rows = call('/runtime/sessions?picker=true&include_main_conversation=true')
                sessions = [{'id': int(row['session_id'].split(':')[1]), 'title': row['title'],
                             **({'updated_at': row['updated_at']} if row.get('updated_at') else {})}
                            for row in rows if str(row['session_id']).startswith('main-conversation:')]
                payload = dict(messages=messages, reply=result.get('message_id'), owner=active,
                               history_has_more=bool(result.get('history_has_more')),
                               sessions=sessions, tokens=(result.get('usage') or {}).get('reported_tokens'),
                               model=result.get('model_alias') or (result.get('session_model') or {}).get('model'),
                               trace_id=result.get('trace_id'),
                               conversation_space=result.get('conversation_space', 'main'),
                               session_kind=result.get('session_kind', 'main_conversation'))
            except HTTPError as error:
                status = error.code if 400 <= error.code <= 599 else 502
                return self.reply(json.dumps({'error': self.upstream_error(error)}, ensure_ascii=False).encode(), status=status)
            except (OSError, KeyError, TypeError, ValueError):
                return self.reply(json.dumps(error_payload('upstream_unavailable', '暂时无法读取本机服务结果', retryable=True, state='unknown'), ensure_ascii=False).encode(), status=502)
            finally:
                if writing:
                    lock.release()
            self.reply(json.dumps(payload).encode())

    server = ThreadingHTTPServer(('127.0.0.1', 0), Preview)
    host = f'127.0.0.1:{server.server_port}'
    return server, f'http://{host}/#{key}'
