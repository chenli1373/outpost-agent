"""Deterministic safety and output constraints.

This module deliberately does not classify what the user wants. Semantic routing
belongs to the unified main-model envelope; these checks only preserve explicit
limits that must survive routing.
"""
from dataclasses import dataclass
import re

@dataclass(frozen=True)
class Constraints:
    prohibitions: tuple[str, ...] = ()
    output_exclusions: tuple[str, ...] = ()
    delivery: str | None = None
    source: str | None = None

    @property
    def local_only(self):
        return 'upload' in self.prohibitions or 'local_only' in self.prohibitions


def extract(text: str) -> Constraints:
    text = text.strip()
    prohibitions = []
    exclusions = []
    if re.search(r'(?:不要|别|不用|无需|不必|禁止|不准)(?:再)?(?:上传|发到云端|传到云端|交给云端|联网)', text):
        prohibitions.extend(('upload', 'local_only'))
    if re.search(r'(?:不要|别|不用|无需|不必|禁止|不准)(?:修改|改动|覆盖|动)(?:原件|原文件|源文件)?', text):
        prohibitions.append('modify_original')
    if re.search(r'(?:不要|别|不用|无需|不必|禁止|不准)(?:做|生成|写|导出|保存|创建)(?:成|为)?(?:表格|表|文件|文档)', text):
        exclusions.append('file_output')
    source_match = re.search(r'(微信|电脑)(?:上|里)?(?:发来|收到|传来|放进|里的)', text)
    source = source_match.group(1) if source_match else None
    if source is None:
        sources = set(re.findall(r'微信|电脑|本机|本地', text))
        if len(sources) == 1:
            source = next(iter(sources))
    delivery = None
    if re.search(r'(?:发给我|发到微信|通过微信|微信里|回传)', text):
        delivery = 'wechat'
    elif re.search(r'(?:只在本机|本地留存|保存到电脑)', text):
        delivery = 'local'
    return Constraints(tuple(dict.fromkeys(prohibitions)), tuple(dict.fromkeys(exclusions)), delivery, source)
