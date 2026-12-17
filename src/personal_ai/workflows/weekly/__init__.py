"""Project weekly report workflow requirements."""

from .. import WorkflowSpec
from .format import format_findings

DRAFT_STATUS_SOURCES = '草稿可以增加依据列。'

PRIORITY_CHECKS = ('风险表和下一步均采用以下优先级规则。原记录明确给出优先级时保留原值。未明确给出时，允许根据材料中的紧迫性、阻塞关系和影响判断建议优先级：'
                   'P0 为需优先解除的紧急阻塞，P1 为当前主要推进事项，P2 为可后置改进，不得仅因事项存在就全部赋 P0。'
                   '这是报告排序建议，不冒充用户、mentor 或团队已确认的决定，无需逐条写防御性解释。'
                   '保留原状态和严重程度。比较各项已记录的紧迫性、受阻依赖及后果后再分级。'
                   '审查优先级与这些依据是否相符。原文未给分级时，可以有多个事项同档。'
                   '不得仅因原文没有 P0/P1/P2 就判定缺少证据。'
                   '允许排序不授权编造行动、事实、状态、负责人、期限或承诺。')

_CHECKS_PREFIX = (
    '严格按以下顺序写作：摘要、项目状态、本周进展、风险、下一步。标题和主体使用中文，必要的状态值、代码标识、路径、API 名称和 Skill 名称可以保留英文。'
    '五个章节使用二级标题（##），本周进展内的工作事项使用三级标题（###）。'
    '摘要使用 Markdown 短横线列表，每个摘要点都以“- ”开头，不得写成一个段落。项目状态使用表格，清晰包含项目和状态字段。'
    f'{DRAFT_STATUS_SOURCES}'
    '本周进展按完整工作事项组织，每个小标题先说明做了什么，再展开细节。风险使用表格，列顺序固定为：风险、优先级、影响。')
_ACTION_FORMAT_CHECKS = (
    '下一步的每一项都使用 Markdown 短横线列表，格式为“- **行动总结**（P0）：具体行动内容”，其他优先级可使用 P1 或 P2；不得使用编号列表，也不能只写“待审批”。'
    '括号内只写优先级值。')
_CHECKS_SUFFIX = (
    f'冒号后写有记录支撑的具体行动，保留原记录中的触发条件和验收标准。{PRIORITY_CHECKS}'
    '把原文中的已完成、进行中和未开始区分开，后续行动须对应记录中的计划或待办。缺少依据时省略该行动或验收细节。'
    '原文没有任何计划或待办时，「下一步」只保留标题。此时空节符合要求，复审应继续核对其他内容。'
    '不同操作的触发条件、结果和副作用分别核对，不得把一种操作的行为归给另一种操作。'
    '陈述根因、修复效果和验证结果时保留原文的确定程度。原文仅提出排查方向、候选修复或条件性验证时，保持相应限定。'
    '按原始记录中的项目名称或编号逐项核对状态和风险。合并同类风险时，仍写清各项目分别对应的问题和状态，保留各自影响。'
    '原文有状态总览时，项目状态表沿用其统计范围，范围外的通过项另作说明。'
    '风险表的影响列写原记录支持的具体后果。只有进度说明且未记载后果的事项留在进展中。'
    '缺少优先级、负责人等管理信息本身不构成风险或影响。'
    '草稿可以保留必要的来源引用，本周进展无需逐项标注依据。摘要和下一步的来源引用放在对应列表项内，不另起独立段落。'
    '没有已观察到的风险时，风险章节可保持空节或仅保留表头，不编造风险，也不改成说明段落。'
    '正式稿不得机械地添加依据。不得写防御性说明或管理信息缺口。'
    '所有事实以原始记录为准，不得编造事实或承诺')
CHECKS = _CHECKS_PREFIX + _ACTION_FORMAT_CHECKS + _CHECKS_SUFFIX
FILE_REVIEW_CHECKS = (
    _CHECKS_PREFIX
    + '下一步的每一项都使用 Markdown 短横线列表，禁止编号列表或只写“待审批”。优先级的具体写法按本轮冻结 Skill 核对。'
    + _CHECKS_SUFFIX
)



def revision_policy():
    from .revision import validate_weekly_revision, validation_contract
    return validate_weekly_revision, validation_contract


SPEC = WorkflowSpec('weekly', 'project-weekly-v1', CHECKS,
                    ('weekly', 'report'), True, 'markdown',
                    review_evidence='input', artifact_checks=format_findings, description='阶段进展与项目周报',
                    file_checks=FILE_REVIEW_CHECKS, revision=revision_policy, reviewed_materials=True)

__all__ = ['CHECKS', 'FILE_REVIEW_CHECKS', 'SPEC']
