"""按用途生成只读画像。分类只用于展示，不把分类结果写回记忆。"""
import re

from ..domain.preference import overridden_id
from .memory import canonical_memory_kind


_RELATION = re.compile(r'(?:给|向|和|跟|对|与)([\w·]{2,18}?)(?:交流|沟通|联系|汇报|发消息|写信|写邮件|说话|合作)')
_DOMAIN = re.compile(r'(?:我(?:对|在))([\w+#.]{1,24}?)(?:方面|领域|还不熟|不熟|很熟|是新手|刚入门|比较熟|很擅长)')


def context_subject(text):
    for pattern, group in ((_RELATION, '人物与沟通'), (_DOMAIN, '领域熟悉程度')):
        if match := pattern.search(text):
            return group, match[1]
    return None, None


_GROUPS = (
    ('提醒习惯', r'提醒我|别打扰|主动联系|打扰我'),
    ('近期关注', r'最近|这段时间|近期'),
    ('明确限制', r'不得|禁止|不要|必须|不能|只允许|不接受'),
    ('沟通习惯', r'称呼|叫我|喊我|昵称|回复|回答|语气|简短|分点|先给结论|措辞|语言'),
    ('时间安排', r'时区|每天|每周|每月|工作日|周末|上午|下午|晚上|作息'),
    ('长期目标', r'长期|目标|希望将来|希望未来|计划在'),
    ('专业背景', r'专业|从事|职业|研究方向|擅长|工作领域'),
    ('决策偏好', r'比较|优先|选择|权衡|决策|对比'),
    ('工具与工作习惯', r'工具|工作|文件|文档|写作|编辑|格式|模板|表格|软件|常用'),
    ('兴趣与喜好', r'爱好|喜欢|兴趣|热爱|偏爱'),
)


def profile_group(text):
    category, subject = context_subject(text)
    group = category or next((name for name, pattern in _GROUPS if re.search(pattern, text)), '其他已确认信息')
    return group, subject


def profile_items(rows):
    items = []
    for row in rows:
        if canonical_memory_kind(row['kind']) not in ('user', 'feedback'):
            continue
        group, subject = profile_group(row['value'])
        source = ('用户更正' if row['replaced_id'] else '观察后确认' if row['source_batch'] else
                  '工单反馈' if row['source_ticket'] else '用户直接记录')
        items.append(dict(id=row['id'], subject=subject, text=row['value'], group=group, source=source,
                          scope=row['scope'], expires_at=row['expires_at'], default_id=overridden_id(row['key'])))
    return items
