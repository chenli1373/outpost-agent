"""经验 Agent 的可选解释与可执行补丁分离。只复用已有派发记录。"""
import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from ..agents.reviewer import fenced_json


GUIDANCE = (
    '先核对明确反馈、原有做法和实际结果。只针对这次或本次会话的要求不写成长期规则。'
    '明确区分已知事实、原因推测和预期效果。遇到失败历史时，说明新方法能解决哪个已知缺口。'
    '生成补丁时在 patches 同级附 reflection，分别用一句简短的话说明 '
    'problem 问题、evidence 依据、hypothesis 可能原因、change 最小修改、scope 适用条件与例外、'
    'benefit 预期收益、risk 可能副作用、check 如何用另一份材料验证。每项最多 160 字。'
    '不复制原文、个人信息、文件路径或凭据。解释不能加入补丁正文，无法确定的地方明确说明。'
    '无需修改或缺少证据时沿用原返回格式。\n')

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160,
                                       pattern=r'^[^\x00-\x1f\x7f-\x9f]+$')]


class Reflection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    problem: Note
    evidence: Note
    hypothesis: Note
    change: Note
    scope: Note
    benefit: Note
    risk: Note
    check: Note


def patch_body(raw, version):
    """解释不参与补丁校验，也不能把其他额外字段带过校验。"""
    if version < 5:
        return raw
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(data, dict) and 'patches' in data and 'reflection' in data:
        del data['reflection']
        return json.dumps(data, ensure_ascii=False)
    return raw


def saved_reflection(db, row, inputs):
    if not row['candidate_digest'] or inputs.get('revision_guidance_version', 0) < 5:
        return {}
    result = db.execute("""SELECT response FROM skill_package_candidate_calls
        WHERE candidate=? AND stage='candidate' AND attempt=?""", (row['id'], row['candidate_attempt'])).fetchone()
    if not result or not result['response']:
        return {}
    raw = result['response']
    try:
        data = json.loads(fence[1] if (fence := fenced_json(raw)) else raw)
        if not isinstance(data, dict) or 'patches' not in data:
            return {}
        note = Reflection.model_validate(data.get('reflection'))
    except (ValidationError, json.JSONDecodeError):
        return {}
    return {'reflection': note.model_dump()}
