"""V1–V3 工作流回归使用合成的旧个人 Skill 数据。"""

import pytest


@pytest.fixture(autouse=True)
def legacy_workflow_state(legacy_personal_skills):
    pass
