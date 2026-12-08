"""周报工单与 RSI 样稿共用的既有格式检查。"""

import re

from ...artifacts.markdown_layout import (
    ACTION, ACTION_WITHOUT_PRIORITY, _layout_lines, _table_headers, layout_findings,
)

HEADINGS = ('摘要', '项目状态', '本周进展', '风险', '下一步')


def format_findings(draft, layout=None, *, allow_missing_priority=False, section_checks=None, text_checks=None):
    findings = layout_findings(draft, layout, allow_missing_priority=allow_missing_priority,
                               section_checks=section_checks, text_checks=text_checks)
    if layout is None:
        findings = _weekly_findings(draft, allow_missing_priority=allow_missing_priority) + findings
    return findings


def _weekly_findings(draft, *, allow_missing_priority=False):
    action = f'(?:{ACTION}|{ACTION_WITHOUT_PRIORITY})' if allow_missing_priority else ACTION
    sections = re.split(r'^##[ \t]+([^\n]+)\n?', '\n'.join(_layout_lines(draft)), flags=re.MULTILINE)
    headings = tuple(title.strip() for title in sections[1::2])
    if headings != HEADINGS:
        return ['五个中文二级标题须保持规定顺序。']
    summary, status, progress, risks, steps = [body.strip() for body in sections[2::2]]
    findings = []
    if not summary or any(not line.startswith('- ') for line in summary.splitlines() if line.strip()):
        findings.append('摘要须使用短横线列表。')
    if not any({'项目', '状态'}.issubset(columns) for columns in _table_headers(status.splitlines())):
        findings.append('项目状态须使用包含项目和状态的表格。')
    if progress and not re.search(r'^###\s+\S', progress, re.MULTILINE):
        findings.append('本周进展须按工作事项使用三级标题。')
    if risks and ['风险', '优先级', '影响'] not in _table_headers(risks.splitlines()):
        findings.append('风险表头依次为风险、优先级、影响。')
    if steps and any(not re.match(action, line) for line in steps.splitlines() if line.strip()):
        findings.append('下一步须使用「- **行动总结**（P0）：具体行动」格式。')
    return findings


