"""Pi 标准化 Token 分类；缺失值不能按零计。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

TokenField = Literal['input', 'output', 'cache_read', 'cache_write', 'reasoning']
TokenCount = Annotated[int, Field(ge=0, strict=True)]
TOKEN_FIELDS = ('input', 'output', 'cache_read', 'cache_write', 'reasoning')


class TokenUsage(BaseModel):
    model_config = ConfigDict(extra='forbid')

    input: TokenCount | None = None
    output: TokenCount | None = None
    cache_read: TokenCount | None = None
    cache_write: TokenCount | None = None
    reasoning: TokenCount | None = None
    partial_fields: list[TokenField] = Field(default_factory=list)


def aggregate_token_usage(records):
    result = {}
    for field in TOKEN_FIELDS:
        values = [row[field] for row in records if row is not None and row.get(field) is not None]
        status = ('unknown' if not values else
                  'known' if len(values) == len(records) and all(
                      field not in row['partial_fields'] for row in records) else 'partial')
        result[field] = {'tokens': sum(values) if values else None, 'status': status}
    return result
