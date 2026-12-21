from dataclasses import dataclass, field
from hashlib import sha256
import json
from urllib.parse import urlsplit
from pathlib import Path


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    command: str
    args: tuple[str, ...] = ()
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    version: str = 'unknown'
    tool_risks: tuple[tuple[str, str], ...] = ()
    replay_mounts: tuple[Path, ...] = ()
    endpoint: str | None = None
    auth_env: str | None = None

    def __post_init__(self):
        if not self.name.strip() or ':' in self.name or (not self.command.strip() and not self.endpoint):
            raise ValueError('MCP server name and command or endpoint are required')
        if self.auth_env is not None and (not self.auth_env.isidentifier() or self.auth_env.upper() != self.auth_env):
            raise ValueError('MCP auth_env must be an uppercase environment variable name')
        if self.endpoint is not None:
            parsed = urlsplit(self.endpoint)
            if parsed.scheme not in {'http', 'https'} or not parsed.netloc or parsed.username or parsed.password or parsed.fragment:
                raise ValueError('MCP server endpoint must use HTTP(S) without embedded credentials or fragments')
        if self.cwd is not None and not self.cwd.is_absolute():
            raise ValueError('MCP server cwd must be absolute')
        if (len(dict(self.tool_risks)) != len(self.tool_risks)
                or any(risk not in {'read', 'analyze'} for _, risk in self.tool_risks)):
            raise ValueError('MCP local tool configuration accepts unique read/analyze tools only')


@dataclass(frozen=True)
class McpTool:
    server: str
    name: str
    description: str = ''
    input_schema: dict = field(default_factory=dict)
    risk_level: str = 'unclassified'
    capability: str = ''


@dataclass(frozen=True)
class McpToolSnapshot:
    server: str
    version: str
    tools: tuple[McpTool, ...]
    fingerprint: str

    @classmethod
    def from_tools(cls, spec: McpServerSpec, tools: list[McpTool]):
        risks = dict(spec.tool_risks)
        tools = [McpTool(spec.name, tool.name, tool.description, tool.input_schema,
                         risks.get(tool.name, 'unclassified'), f'mcp:{spec.name}:{tool.name}')
                 for tool in sorted(tools, key=lambda tool: tool.name)]
        payload = [
            {'name': tool.name, 'description': tool.description, 'inputSchema': tool.input_schema,
             'riskLevel': tool.risk_level, 'capability': tool.capability}
            for tool in tools
        ]
        fingerprint = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return cls(spec.name, spec.version, tuple(tools), fingerprint)


class McpRegistry:
    """Explicit registry for local, short-lived MCP servers."""

    def __init__(self):
        self._servers: dict[str, McpServerSpec] = {}

    def register(self, spec: McpServerSpec):
        if spec.name in self._servers:
            raise ValueError(f'MCP server already registered: {spec.name}')
        self._servers[spec.name] = spec

    def get(self, name: str) -> McpServerSpec:
        try:
            return self._servers[name]
        except KeyError as error:
            raise KeyError(f'MCP server is not registered: {name}') from error

    def list(self):
        return tuple(self._servers.values())
