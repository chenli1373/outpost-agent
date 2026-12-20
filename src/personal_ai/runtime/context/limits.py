"""Context size limits shared by builders and external model adapters."""

from dataclasses import dataclass


# Covers the adapter's fixed system prompt and provider message framing.
REQUEST_OVERHEAD = 2048


@dataclass(frozen=True)
class ContextBudget:
    context_window: int
    output_reserve: int
    thinking_level: str | None = None

    def fits(self, prompt):
        # 与 Pi 两个入口及工具桥一致；这是估算，不是账单 token。
        return (len(prompt.encode('utf-8')) + 2) // 3 + REQUEST_OVERHEAD + self.output_reserve <= self.context_window


class ContextLimit(ValueError):
    def __init__(self, stage, *, can_compact_context=False):
        super().__init__(f'{stage}: context limit exceeded (conservative estimate); split or narrow the material')
        self.can_compact_context = can_compact_context


def runtime_context_bytes(selection):
    if selection and 'context_window' in selection and 'max_output_tokens' in selection:
        # Three UTF-8 bytes per token is the local estimate. Pi checks the final serialized request.
        return max(1, selection['context_window'] - selection['max_output_tokens'] - REQUEST_OVERHEAD) * 3
    return None


__all__ = ['ContextBudget', 'ContextLimit', 'REQUEST_OVERHEAD', 'runtime_context_bytes']
