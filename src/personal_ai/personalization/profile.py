"""按用途生成只读画像。分类只用于展示，不把分类结果写回记忆。"""
import re

from ..domain.preference import overridden_id
from .memory import canonical_memory_kind


_GROUPS = (
    ('明确限制', r'不得|禁止|不要|必须|不能|只允许|不接受'),
    ('沟通习惯', r'称呼|叫我|喊我|昵称|回复|回答|语气|简短|分点|先给结论|措辞|语言'),
    ('时间安排', r'时区|每天|每周|每月|工作日|周末|上午|下午|晚上|作息'),
    ('长期目标', r'长期|目标|希望将来|希望未来|计划在'),
    ('专业背景', r'专业|从事|职业|研究方向|擅长|工作领域'),
    ('决策偏好', r'比较|优先|选择|权衡|决策|对比'),
    ('工具与工作习惯', r'工具|工作|文件|文档|写作|编辑|格式|模板|表格|软件|常用'),
    ('兴趣与喜好', r'爱好|喜欢|兴趣|热爱|偏爱'),
)


def profile_items(rows):
    items = []
    for row in rows:
        if canonical_memory_kind(row['kind']) not in ('user', 'feedback'):
            continue
        group = next((name for name, pattern in _GROUPS if re.search(pattern, row['value'])), '其他已确认信息')
        source = ('用户更正' if row['replaced_id'] else '观察后确认' if row['source_batch'] else
                  '工单反馈' if row['source_ticket'] else '用户直接记录')
        items.append(dict(id=row['id'], text=row['value'], group=group, source=source,
                          scope=row['scope'], expires_at=row['expires_at'], default_id=overridden_id(row['key'])))
    return items
