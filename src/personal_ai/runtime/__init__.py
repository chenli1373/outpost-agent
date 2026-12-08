"""Agent runtime: model execution, sessions and context handling."""

from .contracts import Message, ModelTurn, ToolCall, ToolResult
from .engine import AgentLoop, RunResult
from .hooks import RuntimeHooks
from .recovery import RecoveryPlan, RuntimeRecovery
from .turn import ModelTurnRunner, TurnExecution
from ..persistence.repositories.runtime import RuntimeStore

__all__ = ['AgentLoop', 'Message', 'ModelTurn', 'ModelTurnRunner', 'PiModelAdapter', 'RecoveryPlan', 'RunResult',
           'RuntimeHandle', 'RuntimeHooks', 'RuntimeRecovery', 'RuntimeService', 'RuntimeStore', 'ToolCall',
           'ToolResult', 'TurnExecution']


def __getattr__(name):
    if name in {'PiModelAdapter', 'RuntimeHandle', 'RuntimeService'}:
        if name == 'PiModelAdapter':
            from ..adapters.pi.model import PiModelAdapter

            return PiModelAdapter
        from ..application.runtime_service import RuntimeHandle, RuntimeService

        return {'RuntimeHandle': RuntimeHandle, 'RuntimeService': RuntimeService}[name]
    raise AttributeError(name)
