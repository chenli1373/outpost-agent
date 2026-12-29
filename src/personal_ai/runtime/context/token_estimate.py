"""统一的本地 token 估算。

这不是供应商账单，也不试图替代模型返回的 usage；它只用于在发送前做预算和诊断。
估算规则集中在这里，避免记忆、Runtime 和界面各自把字节数称为 token。
"""
import json
import math
from typing import Any

# Outpost 当前没有为所有本地模型统一提供 tokenizer。对多语言文本采用保守的
# UTF-8 字节估算，并把规则显式标记为 estimated，方便以后替换为模型 tokenizer。
BYTES_PER_ESTIMATED_TOKEN = 3
ESTIMATOR_NAME = 'utf8_bytes_v1'


def estimate_tokens(text: str | bytes) -> int:
    """返回非负的本地估算 token 数；空文本为 0。"""
    if isinstance(text, str):
        data = text.encode('utf-8')
    else:
        data = bytes(text)
    return math.ceil(len(data) / BYTES_PER_ESTIMATED_TOKEN) if data else 0


def estimate_json_tokens(value: Any) -> tuple[int, int]:
    """估算 JSON 序列化内容，返回 (bytes, estimated_tokens)。"""
    payload = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return len(payload), estimate_tokens(payload)


def token_budget_to_bytes(tokens: int) -> int:
    if tokens < 0:
        raise ValueError('token budget must be non-negative')
    return tokens * BYTES_PER_ESTIMATED_TOKEN


__all__ = [
    'BYTES_PER_ESTIMATED_TOKEN', 'ESTIMATOR_NAME', 'estimate_tokens',
    'estimate_json_tokens', 'token_budget_to_bytes',
]
