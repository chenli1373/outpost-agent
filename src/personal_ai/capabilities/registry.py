from dataclasses import dataclass

from .schemas import validate_tool_call


@dataclass(frozen=True)
class PiToolBinding:
    """The small contract Personal AI needs before exposing a Pi tool."""

    pi_name: str
    capability: str
    risk_level: str
    side_effect: str
    default_approval: str
    adapter: str = 'pi'
    target: str | None = None
    server: str | None = None
    input_schema: dict | None = None
    description: str = ''


PROJECT_CHECK_TOOL = PiToolBinding('project_check', 'project.check', 'analyze', 'process', 'policy_required')

PI_TOOL_BINDINGS = (
    PiToolBinding('read', 'document.read', 'read', 'none', 'automatic_if_authorized'),
    PiToolBinding('bash', 'shell.command', 'analyze', 'process', 'policy_required'),
    PiToolBinding('edit', 'artifact.edit', 'write_local', 'filesystem', 'task_authorization'),
    PiToolBinding('write', 'artifact.write', 'write_local', 'filesystem', 'task_authorization'),
)


class ToolRegistry:
    def __init__(self, bindings=PI_TOOL_BINDINGS):
        self._bindings = {}
        self._names = {}
        self._extras = {}
        for binding in bindings:
            self.register(binding)

    def get(self, name):
        """Resolve either Personal AI capability or the original Pi tool name."""
        try:
            return self._bindings[name]
        except KeyError:
            return self._names[name]

    def list(self):
        return tuple((*self._bindings.values(), *self._extras.values()))

    def register(self, binding: PiToolBinding):
        if binding.pi_name in self._names:
            raise ValueError(f'Tool is already registered: {binding.pi_name}')
        self._names[binding.pi_name] = binding
        if binding.capability in self._bindings:
            self._extras[binding.pi_name] = binding
        else:
            self._bindings[binding.capability] = binding

    def validate(self, call, binding):
        """Validate the small argument contract before policy sees a tool call."""
        return validate_tool_call(call.arguments, binding)
