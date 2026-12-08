from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ..capabilities.mcp.isolated import isolated_client, open_mcp_tools, selected_servers
from ..capabilities.mcp import McpError


async def freeze_mcp_replay(registry, names, state):
    result = {}
    with TemporaryDirectory(prefix='mcp-discovery-', dir=state) as folder:
        for server, tools in selected_servers(names).items():
            client, identity = isolated_client(registry, server, Path(folder))
            async with client:
                snapshot = client.snapshot
                if not tools <= {binding.target for binding in client.bindings()}:
                    raise McpError('清单包含未注册或未授权的 MCP 工具')
                result[server] = {'version': snapshot.version, 'fingerprint': snapshot.fingerprint,
                                  'launch_digest': identity}
    return result


@asynccontextmanager
async def open_mcp_replay(registry, names, manifest, workspace, event_sink):
    async with open_mcp_tools(registry, names, manifest, workspace, event_sink) as (bindings, gateway, _):
        yield bindings, gateway
