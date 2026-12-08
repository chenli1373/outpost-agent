import pytest

from personal_ai.personalization.memory import Memory
from personal_ai.adapters.pi.runner import ROOT
from personal_ai.skills.registry import SkillVersions
from personal_ai.persistence.database import Store
from personal_ai.capabilities import ToolRegistry
from personal_ai.workflows.research import SPEC as RESEARCH_WORKFLOW
from personal_ai.workflows.weekly import SPEC as WEEKLY_WORKFLOW
from personal_ai.workflows import Workflow


def test_v4_package_boundaries_expose_core_contracts(tmp_path):
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store)
    skills = SkillVersions(store, 'project-weekly-v1')

    assert skills.get('project-weekly-v1')['id'] == 'project-weekly-v1'
    assert (ROOT / 'src' / 'personal_ai').is_dir()
    assert [binding.pi_name for binding in ToolRegistry().list()] == ['read', 'bash', 'edit', 'write']
    assert RESEARCH_WORKFLOW.name == 'research'
    assert WEEKLY_WORKFLOW.name == 'weekly'
    assert WEEKLY_WORKFLOW.recursive_input is True
    assert WEEKLY_WORKFLOW.output_format == 'markdown'

    workflow = Workflow(WEEKLY_WORKFLOW, type('Wiki', (), {'search': lambda self, query, pending=False: []})())
    assert workflow.checks == WEEKLY_WORKFLOW.checks
    assert workflow.intake_options() == {'recursive': True, 'output_format': 'markdown'}
    assert workflow.context('weekly report', [])[2]['memory_ids'] == []


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")
