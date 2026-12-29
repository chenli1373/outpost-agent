"""桌面总会话：提案绑定原文、回执和操作版本，不能从模型回复推断授权。"""
from hashlib import sha256
import json

from .conversation_hardening import ConversationLedger
from ..persistence.database import StateConflict


def digest(value):
    return sha256(value.encode()).hexdigest()


def pair(db, owner, *, origin=None, receipt=None):
    rows = db.execute("""SELECT m.id,m.source,m.role,CASE WHEN m.content='' THEN coalesce(l.content,'') ELSE m.content END AS content
        FROM main_conversation_messages m LEFT JOIN local_reply_receipts l ON l.message=m.id
        WHERE m.session_id=? AND m.source!='work_notice' ORDER BY m.id DESC LIMIT 2""", (owner,)).fetchall()
    if (len(rows) != 2 or rows[0]['source'] != 'reply' or rows[0]['role'] != 'assistant'
            or rows[1]['source'] != 'user' or rows[1]['role'] != 'user'
            or origin is not None and rows[1]['id'] != origin or receipt is not None and rows[0]['id'] != receipt):
        raise StateConflict('原请求或回执已变化。')
    return rows[1], rows[0]


def offer(records, db, owner, group, action, request, receipt, text, label, revision, **target):
    text += f'\n如同意，请在 5 分钟内直接回复「确认{label}」。'
    ConversationLedger(records.store).record_pending(
        context_id=f'{group}:desktop:{owner}', owner='desktop', conversation_id=owner, kind='approval',
        candidates=dict(action=action, receipt=digest(text), **target), source_message_id=str(request['id']),
        prompt_digest=digest(request['content']), expected_revision=str(receipt),
        candidate_snapshot_digest=revision, db=db)
    return text


def consume(records, db, owner, group, action, *, revision=None):
    request, last = pair(db, owner)
    pending = ConversationLedger(records.store).consume_pending(
        f'{group}:desktop:{owner}', expected_revision=str(last['id']), candidate_snapshot_digest=revision, db=db)
    proposal = json.loads(pending['candidates']) if pending else {}
    target = proposal.get('items', {})
    if (not pending or pending['owner'] != 'desktop' or pending['conversation_id'] != owner
            or pending['kind'] != 'approval' or pending['prompt_digest'] != digest(request['content'])
            or proposal.get('source_message_id') != str(request['id']) or target.get('action') != action
            or target.get('receipt') != digest(last['content'])):
        raise StateConflict('未找到本次操作的有效确认请求。')
    return request['content'], target, proposal['candidate_snapshot_digest']
