"""Shared Skill repair limits and recorded validation outcomes."""

SKILL_REPAIR_MAX_ROUNDS = 3
REPEATED_CANDIDATE = '这次生成的方案与已被退回的方案完全相同。已保留原版，请补充新的要求或失败例子后再试。'
REPEATED_REGRESSION = '同一项原本能通过的检查连续两轮被退回，已暂停自动修改，保留原版。请先核对两轮意见和原要求。'
PACKAGE_COMPARISON_MAX_CASES = 4
VALIDATION_RULES_CHANGED = 'validation_rules_changed'
INCOMPATIBLE_VALIDATION_GROUP = '同一执行组的交付阶段或章节结构不一致，请明确验证条件。'


def failed_skill_validations(history):
    return [record for record in history
            if record['validation'] in ('skill_patch', 'skill_consistency') and record['status'] == 'failed']


# 类别只描述修复对象，不授予执行权限或额外次数。
SKILL_FAILURE_ROUTES = {
    'candidate': ('candidate_failure', None, '按原反馈修正候选表达或补丁定位，不追加业务规则。'),
    'skill': ('skill_rule_failure', 'skill', '依据明确反馈修订冲突的Skill规则，沿用独立审查与原验证门槛。'),
    'execution': ('execution_failure', None, '保留原Skill，在剩余额度和轮次内修正该次执行，重新核验原要求。'),
    'protocol': ('protocol_failure', None, '保留原计划和候选，在原预算内恢复当前响应；不把响应格式或引用错误写入Skill。'),
    'external': ('external_condition', None, '先核对供应商、worker、容量或额度条件，不靠修改Skill规则恢复。'),
    'state': ('state_conflict', None, '核对冻结输入、授权与版本变化，从原正式入口处理冲突，不自动重放。'),
    'input': ('input_required', None, '补齐明确反馈或获准材料，不让Agent编造缺失信息。'),
    'harness': ('harness_failure', 'harness', '核查原阶段的程序异常；须有正式交接入口、隔离与具体授权才可修复程序。'),
}
