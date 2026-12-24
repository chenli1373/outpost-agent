"""统一的持久定时工作定义与结果契约。

Scheduler 只负责触发；本模块负责描述一次 Background Attempt 应完成什么，
以及判断 Agent Loop 的输出是否满足用户目标。业务 Skill 负责内容，不能改变
这里的生命周期和交付边界。
"""
from dataclasses import dataclass
from typing import Any


JOB_MODES = frozenset({'reminder', 'answer', 'report', 'action'})


@dataclass(frozen=True)
class JobManifest:
    title: str
    objective: str
    mode: str
    skill: dict[str, Any] | None
    source: str | None
    success: dict[str, Any]
    delivery: dict[str, Any]
    limits: dict[str, Any]

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> 'JobManifest':
        mode = spec.get('job_mode')
        if mode not in JOB_MODES:
            raise ValueError(f'unknown scheduled job mode: {mode}')
        objective = str(spec.get('objective') or '').strip()
        title = str(spec.get('title') or '').strip()
        if not title or not objective:
            raise ValueError('scheduled job requires title and objective')
        source = spec.get('source')
        if source is not None:
            source = str(source)
        success = dict(spec.get('success_contract') or {})
        if mode == 'report':
            success.setdefault('requires_sources', True)
            success.setdefault('allow_partial', True)
            success.setdefault('minimum_verified_items', 1)
            success.setdefault('format', 'markdown_report')
        elif mode == 'answer':
            success.setdefault('non_empty', True)
            success.setdefault('format', 'text')
        elif mode == 'action':
            success.setdefault('non_empty', True)
            success.setdefault('format', 'artifact')
        else:
            success.setdefault('format', 'reminder')
        return cls(title=title, objective=objective, mode=mode,
                   skill=spec.get('skill'), source=source, success=success,
                   delivery=dict(spec.get('delivery') or {'type': 'local_artifact'}),
                   limits={'model_calls': spec.get('model_calls', 4),
                           'tool_calls': spec.get('tool_calls', 0),
                           'time_limit': spec.get('time_limit', 300)})


def prepare_agent_prompt(manifest: JobManifest, base_prompt: str) -> str:
    """把任务目标和成功条件交给 Pi Agent Loop，不在 Scheduler 里执行判断。"""
    return ('任务目标：\n' + manifest.objective +
            '\n\n执行类型：' + manifest.mode +
            '\n成功条件：\n' + _success_text(manifest.success) +
            '\n\n执行要求：请完成任务后只返回最终结果，不要把执行过程当成结果。\n' +
            base_prompt.strip())


def _success_text(contract: dict[str, Any]) -> str:
    parts = []
    for key, value in contract.items():
        parts.append(f'- {key}: {value}')
    return '\n'.join(parts) or '- 以用户目标完成为准'


def evaluate_answer(manifest: JobManifest, reply: str) -> tuple[str, str]:
    """通用结果评估，不把 answer/action 误判为报告证据不足。"""
    text = str(reply or '').strip()
    if manifest.mode == 'reminder':
        return 'reminded', text or manifest.objective
    if not text:
        return 'failed', '模型没有返回可交付结果。'
    if manifest.mode in {'answer', 'action'}:
        return 'completed', text
    return 'completed', text
