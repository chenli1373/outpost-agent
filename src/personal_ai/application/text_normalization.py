"""Conservative text preparation shared by all conversation entry points.

This module deliberately does *not* rewrite user intent. It only performs
lossless-ish formatting cleanup and exposes lexical candidates as hints for a
later semantic classifier. The original input must always remain available to
callers and persistence layers.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from unicodedata import normalize


@dataclass(frozen=True)
class TextPreparation:
    raw_text: str
    safe_text: str
    candidates: tuple[str, ...] = ()


_SPACE = re.compile(r"[ \t\r\f\v]+")
_MARKS = re.compile(r"([。！？!?，,；;：:])\1{1,}")

# These are hints only. They must never be used as an execution decision.
_CANDIDATE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("wechat", ("微信", "微x", "微聊")),
    ("connection", ("连接", "连着", "连上", "掉线", "在线", "能用", "收消息")),
    ("bind", ("绑定", "接入", "接上", "连上", "连接")),
    ("unbind", ("解绑", "断开", "断掉", "关掉", "取消连接")),
    ("status", ("状态", "情况", "还在吗", "有没有", "是否", "能不能")),
    ("work", ("工作", "任务", "项目", "报告", "产物")),
)


def prepare(text: str) -> TextPreparation:
    """Return safe formatting cleanup plus non-authoritative lexical hints.

    No words are deleted, no negation is removed, and likely typos are not
    silently corrected. This makes the function safe to run before a model
    classifier while preserving the exact user wording for audit and display.
    """
    raw = "" if text is None else str(text)
    safe = normalize("NFKC", raw).strip()
    safe = _SPACE.sub(" ", safe)
    safe = _MARKS.sub(r"\1", safe)
    candidates: list[str] = []
    for label, terms in _CANDIDATE_GROUPS:
        if any(term in safe for term in terms):
            candidates.append(label)
    return TextPreparation(raw, safe, tuple(candidates))
