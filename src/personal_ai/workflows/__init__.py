"""Task-specific workflows built on the shared Runtime."""

from collections.abc import Callable
from dataclasses import dataclass

from ..runtime.context import select_context


@dataclass(frozen=True)
class WorkflowSpec:
    name: str
    skill_baseline: str
    checks: str
    task_terms: tuple[str, ...]
    recursive_input: bool
    output_format: str
    review_evidence: str | None = None
    description: str = ''
    file_checks: str | None = None
    revision: Callable | None = None
    reviewed_materials: bool = False
    artifact_checks: Callable[[str], list[str]] | None = None


@dataclass
class Workflow:
    """Runtime-facing behavior for one configured workflow source."""

    spec: WorkflowSpec
    wiki: object

    @property
    def name(self):
        return self.spec.name

    @property
    def skill_baseline(self):
        return self.spec.skill_baseline

    @property
    def checks(self):
        return self.spec.checks

    @property
    def task_terms(self):
        return self.spec.task_terms

    @property
    def recursive_input(self):
        return self.spec.recursive_input

    @property
    def output_format(self):
        return self.spec.output_format

    @property
    def review_evidence(self):
        return self.spec.review_evidence

    @property
    def artifact_checks(self):
        return self.spec.artifact_checks

    def context(self, packet, memories):
        return select_context(packet, memories, self.wiki, task_terms=self.task_terms)

    def intake_options(self):
        return {'recursive': self.recursive_input, 'output_format': self.output_format}


__all__ = ['Workflow', 'WorkflowSpec']
