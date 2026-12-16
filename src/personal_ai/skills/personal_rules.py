"""个人技能未提供专用标准时使用的本地基础检查项。"""

from hashlib import sha256


AUTO = 'outpost:personal-rules:v1'
_TEXT = ('个人技能基础验收要求\n'
         '1. 对照本次要求和技能说明，逐项核对交付内容、格式及适用条件。\n'
         '2. 关键结论应有材料或实际执行结果支持。缺少依据时明确说明，不编造。\n'
         '3. 核对交付物可用性，区分已完成、未完成和未验证的事项，不把计划当成结果。')
DEFAULT_RULES = (AUTO, _TEXT.encode(), sha256(_TEXT.encode()).hexdigest())
