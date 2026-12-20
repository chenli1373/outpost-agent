"""总会话即时工具桥：复用统一的联网能力，不创建持久 Runtime 任务。"""

import asyncio
import json
import re
from pathlib import Path

from ..capabilities.network import DEEPSEEK_SEARCH_TOOL, WEB_FETCH_TOOL, search_model_view, web_display_url
from ..domain.calls import ToolCall


class ConversationToolBridge:
    """为一个 Pi turn 提供短生命周期的受控工具审查服务。"""

    def __init__(self, root: Path, gateway=None, *, on_tool=None):
        self.root = root.resolve()
        self.gateway = gateway
        self.on_tool = on_tool
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, '127.0.0.1', 0)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    def _inside(self, value):
        try:
            Path(value).resolve().relative_to(self.root)
            return True
        except (OSError, ValueError):
            return False

    def _review(self, tool, args):
        if tool == 'read':
            path = args.get('path')
            if not isinstance(path, str) or not path.strip() or not self._inside(path):
                return False, 'path_outside_authorized_root'
        elif tool == 'bash':
            command = args.get('command')
            cwd = args.get('cwd', str(self.root))
            if not isinstance(command, str) or not command.strip():
                return False, 'command_required'
            if not self._inside(cwd) or re.search(r'[;|&><`$]', command):
                return False, 'command_not_authorized'
            if command.strip().split()[0] not in {'ls', 'find', 'grep', 'cat', 'head', 'tail', 'pwd'}:
                return False, 'command_not_authorized'
        elif tool == 'web_search':
            query = args.get('query')
            if not isinstance(query, str) or not 2 <= len(query.strip()) <= 200:
                return False, 'query_invalid'
        elif tool == 'web_fetch':
            urls = args.get('urls')
            if not isinstance(urls, list) or not urls or len(urls) > 5:
                return False, 'urls_invalid'
        else:
            return False, 'unsupported_tool'
        return True, None

    async def _execute_network(self, tool, call_id, args):
        if self.gateway is None:
            return {'allowed': False, 'reason': 'network_unavailable', 'status': 'failed'}
        binding = DEEPSEEK_SEARCH_TOOL if tool == 'web_search' else WEB_FETCH_TOOL
        try:
            result = await self.gateway.execute(ToolCall(call_id, tool, args), binding)
        except (OSError, ValueError, TimeoutError):
            return {'allowed': False, 'reason': 'network_unavailable', 'status': 'failed'}
        data = result.data or {}
        summary = search_model_view(result.summary).encode()[:12000].decode(errors='ignore')
        urls = list(dict.fromkeys(args.get('urls', []))) if tool == 'web_fetch' else []
        for hit in (data.get('results') or []):
            if isinstance(hit, dict) and hit.get('url'):
                try:
                    urls.append(web_display_url(hit['url']))
                except ValueError:
                    pass
        if self.on_tool is not None:
            self.on_tool({'tool': tool, 'status': result.status, 'urls': urls, 'summary': summary[:512]})
        return {'allowed': result.status == 'completed', 'status': 'ok' if result.status == 'completed' else 'failed',
                'text': summary or result.summary or '联网工具没有返回内容。'}

    async def _handle(self, reader, writer):
        try:
            line = await reader.readline()
            request = json.loads(line)
            request_id = request.get('id')
            tool = request.get('tool')
            args = request.get('arguments') if isinstance(request.get('arguments'), dict) else {}
            allowed, reason = self._review(tool, args)
            if not allowed:
                result = {'allowed': False, 'reason': reason, 'status': 'denied'}
            elif tool in {'web_search', 'web_fetch'}:
                result = await self._execute_network(tool, request.get('tool_call_id', request_id), args)
            else:
                # read/bash 的真实执行仍由 Pi 原生工具完成；本端只提供统一权限审查。
                result = {'allowed': True, 'status': 'ok'}
            writer.write((json.dumps({'id': request_id, 'result': result}, ensure_ascii=False) + '\n').encode())
            await writer.drain()
        except Exception:
            try:
                writer.write(b'{"id":null,"error":"tool_bridge_failure"}\n')
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            await writer.wait_closed()
