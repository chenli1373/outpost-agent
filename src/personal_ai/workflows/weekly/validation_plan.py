"""Freeze validation requirements separately from candidate executions."""

from hashlib import sha256
import json

from ...agents.experience import SkillClarificationRequired, SkillReviewFormatError, SkillValidationCase, merge_section_checks, merge_text_checks
from ...domain.skill_repair import INCOMPATIBLE_VALIDATION_GROUP


def validation_input_digest(baseline, feedback, rules):
    return sha256(json.dumps([baseline, feedback, rules], ensure_ascii=False).encode()).hexdigest()


def compile_validation_plan(assertions):
    """Only explicitly co-planned, compatible requirements share an execution."""
    scenarios = []
    groups = {}
    for raw in assertions:
        assertion = SkillValidationCase.model_validate({key: value for key, value in raw.items() if key != 'sources'}).model_dump(exclude_none=True)
        group = assertion.get('execution_group')
        key = ('group', group) if group else ('assertion', assertion['name'])
        if key not in groups:
            scenario = {k: v for k, v in assertion.items() if k != 'execution_group'}
            scenario['assertion_names'] = [assertion['name']]
            groups[key] = scenario
            scenarios.append(scenario)
        else:
            scenario = groups[key]
            if (scenario['delivery'], scenario.get('sections')) != (assertion['delivery'], assertion.get('sections')):
                raise SkillReviewFormatError(INCOMPATIBLE_VALIDATION_GROUP)
            if scenario.get('section_checks') or assertion.get('section_checks'):
                try:
                    scenario['section_checks'] = merge_section_checks(
                        scenario.get('section_checks') or [], assertion.get('section_checks') or [])
                except ValueError as error:
                    raise SkillReviewFormatError(str(error)) from error
            if scenario.get('text_checks') or assertion.get('text_checks'):
                try:
                    scenario['text_checks'] = merge_text_checks(
                        scenario.get('text_checks') or [], assertion.get('text_checks') or [])
                except ValueError as error:
                    raise SkillReviewFormatError(str(error)) from error
            scenario['condition'] += '\n' + assertion['condition']
            scenario['assertion_names'].append(assertion['name'])
    if not scenarios or len({a['name'] for a in assertions}) != len(assertions):
        raise SkillClarificationRequired('验收计划须包含名称唯一的非空验证要求。')
    return scenarios
