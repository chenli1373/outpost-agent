"""Trusted scheduler extension points. Never import code named by a request or Skill."""
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol
import re


class ReportState:
    """Explicit states for scheduled reports; only COMPLETED is a full, verified delivery."""
    COMPLETED = 'completed'
    PARTIAL = 'partial'
    INSUFFICIENT = 'insufficient'
    WAITING = 'waiting'
    COLLECTION_FAILED = 'collection_failed'
    FAILED = 'failed'
    EMPTY = 'empty'


REPORT_STATES = frozenset({ReportState.COMPLETED, ReportState.PARTIAL, ReportState.INSUFFICIENT,
                           ReportState.WAITING, ReportState.COLLECTION_FAILED, ReportState.FAILED,
                           ReportState.EMPTY})

# Data sources name the kind of gap when preparing; unknown kinds stay insufficient evidence.
GAPS = {'baseline': ReportState.WAITING, 'collection': ReportState.COLLECTION_FAILED}


def gap_state(inputs):
    """Return the explicit state for missing inputs, or None when inputs are usable."""
    if not isinstance(inputs, dict) or 'missing' not in inputs:
        return None
    return GAPS.get(inputs.get('gap'), ReportState.INSUFFICIENT)


class DataSource(Protocol):
    def prepare(self, spec: dict, due: float, now: float) -> dict | None:
        """None waits, {'missing': reason, 'gap': 'baseline'|'collection'} delivers a gap."""
        ...

    def prompt(self, spec: dict, inputs: dict) -> str: ...


@dataclass(frozen=True)
class Collection:
    """Per-source capabilities, scoped to the current calendar and grant."""
    active: Callable[[float], bool]
    binding: Callable[[float], dict | None]
    execute: Callable

    def authorized(self, now):
        return self.active(now)


@dataclass(frozen=True)
class Execution:
    indexed: bool = False
    protocol: str | None = None
    render: Callable | None = None
    title: str | None = None
    layout: Callable | None = None
    markdown: bool = False


def default_execution(spec):
    return Execution(markdown=True)


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    factory: Callable[[Path], DataSource]
    match: Callable
    preview: Callable
    execution: Callable[[dict], Execution] = default_execution
    network: bool = False
    custom_skill: bool = True
    revision: int = 1
    collector: bool = False

    def check(self, network, tools, skill):
        if network != self.network or (tools and not self.network):
            raise ValueError('网页工具授权与所选数据源不符')
        if skill and (not self.custom_skill or skill.script):
            raise ValueError('这个数据源与所选技能不兼容，请重新选择。')


def registry(*entries):
    result = {}
    for entry in entries:
        if not re.fullmatch('[a-z][a-z0-9_-]{0,63}', entry.key) or entry.key in result:
            raise ValueError('数据源名称无效或重复')
        result[entry.key] = entry
    return result
