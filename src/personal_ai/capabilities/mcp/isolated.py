from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path

from .adapter import McpClient, McpError, McpToolGateway
from .remote import McpRemoteClient
from .registry import McpToolSnapshot


def selected_servers(names):
    servers = {}
    for name in sorted(names):
        if name.startswith('mcp:'):
            _, server, tool = name.split(':', 2)
            servers.setdefault(server, set()).add(tool)
    return servers


def isolated_client(registry, server, workspace, *, expected=None, event_sink=None):
    if registry is None:
        raise McpError('未配置本地 MCP 回放 Server')
    spec = registry.get(server)
    if spec.endpoint:
        return McpRemoteClient(spec, expected_snapshot=expected, event_sink=event_sink), 'remote:' + spec.endpoint
    command = Path(spec.command)
    mounts = spec.replay_mounts
    if not mounts:
        # A deliberately registered external stdio server is a runtime capability,
        # not a replay fixture. Keep the launch contract narrow: absolute command,
        # no injected environment or cwd, and no credentials in the command line.
        if not command.is_absolute() or spec.env or spec.cwd is not None:
            raise McpError('MCP stdio Server 必须使用绝对启动程序，且不得注入环境或工作目录')
        identity = sha256(json.dumps([spec.command, spec.args], ensure_ascii=False).encode()).hexdigest()
        return McpClient(spec, expected_snapshot=expected, event_sink=event_sink), identity
    if (not command.is_absolute() or spec.env or spec.cwd is not None
            or any(not path.is_absolute() or path.resolve() == Path('/') for path in mounts)
            or not any(command.resolve().is_relative_to(path.resolve()) for path in mounts)):
        raise McpError('MCP 回放需显式挂载本地程序及依赖，并使用无凭据的启动配置')
    identity = sha256(json.dumps([spec.command, spec.args, [str(path) for path in mounts]],
                                 ensure_ascii=False).encode()).hexdigest()
    frozen = None
    if expected is not None:
        if identity != expected['launch_digest'] or spec.version != expected['version']:
            raise McpError('MCP 回放注册配置已变化')
        frozen = McpToolSnapshot(server, expected['version'], (), expected['fingerprint'])
    bindings = tuple(arg for path in mounts for arg in ('--ro-bind', str(path), str(path)))
    isolated = replace(spec, command='/usr/bin/bwrap', args=(
        '--unshare-all', '--die-with-parent', '--cap-drop', 'ALL', '--clearenv',
        *bindings, '--proc', '/proc', '--ro-bind', str(workspace), '/workspace', '--chdir', '/workspace',
        '--', spec.command, *spec.args,
    ))
    return McpClient(isolated, expected_snapshot=frozen, event_sink=event_sink), identity


@asynccontextmanager
async def open_mcp_tools(registry, names, manifest, workspace, event_sink, *, require_frozen=True):
    clients = {}
    bindings = []
    identities = {}
    async with AsyncExitStack() as stack:
        for server, tools in selected_servers(names).items():
            try:
                expected = manifest[server] if require_frozen else manifest.get(server)
                client, identity = isolated_client(registry, server, workspace, expected=expected, event_sink=event_sink)
                await stack.enter_async_context(client)
            except (OSError, KeyError) as error:
                raise McpError('无法启动已登记的本地 MCP Server') from error
            selected = [binding for binding in client.bindings() if binding.target in tools]
            if {binding.target for binding in selected} != tools:
                raise McpError('缺少已授权的 MCP 工具')
            clients[server] = client
            bindings.extend(selected)
            identities[server] = {'version': client.snapshot.version, 'fingerprint': client.snapshot.fingerprint,
                                  'launch_digest': identity}
        yield tuple(bindings), McpToolGateway(clients) if clients else None, identities
