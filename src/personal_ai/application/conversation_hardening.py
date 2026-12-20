"""共用会话目标、请求封装和幂等决策账本。

这里不做自然语言分类，也不授予权限。它只负责把入口状态标准化，
保存一次请求的决策证据，并在重放、并发和状态变化时阻止重复副作用。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from typing import Any, Mapping
from uuid import uuid4

from ..persistence.database import StateConflict

_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")


@dataclass(frozen=True)
class ConversationTarget:
    conversation_kind: str
    conversation_id: int | None = None
    source: str = 'default'
    confidence: str = 'inferred'
    task_reference: int | None = None
    resolution: str = 'resolved'

    def __post_init__(self):
        if self.conversation_kind not in {'main', 'proactive'}:
            raise ValueError('conversation_kind must be main or proactive')
        if self.source not in {'binding', 'explicit_reference', 'context', 'default'}:
            raise ValueError('invalid target source')
        if self.confidence not in {'explicit', 'inferred'}:
            raise ValueError('invalid target confidence')
        if self.resolution not in {'resolved', 'ambiguous', 'missing', 'forbidden', 'expired'}:
            raise ValueError('invalid target resolution')
        if self.conversation_kind == 'proactive' and self.task_reference is not None:
            raise ValueError('proactive conversation cannot carry an executable task reference')

    def dump(self) -> dict[str, Any]:
        return asdict(self)


def normalize_request_id(value: str | None) -> str:
    value = (value or '').strip()
    if not value:
        return uuid4().hex
    if not _REQUEST_ID.fullmatch(value):
        raise StateConflict('请求编号格式无效，请重新发送。')
    return value


def target_from_selection(selection: str | None, *, visible_task_ids: set[int] | None = None) -> ConversationTarget:
    """Normalize legacy binding values at the adapter boundary only."""
    value = (selection or 'main').strip()
    if value == 'proactive':
        return ConversationTarget('proactive', None, 'binding', 'explicit')
    if value == 'main':
        return ConversationTarget('main', None, 'binding', 'explicit')
    match = re.fullmatch(r'main:([1-9][0-9]{0,18})', value)
    if match:
        return ConversationTarget('main', int(match[1]), 'binding', 'explicit')
    match = re.fullmatch(r'task:([1-9][0-9]{0,18})', value)
    if match:
        task_id = int(match[1])
        return resolve_target(task_reference=task_id, visible_task_ids=visible_task_ids)
    # Old daily values are read-only migration input. They normalize to main;
    # callers must never write them back or route them as a task conversation.
    match = re.fullmatch(r'daily(?::([1-9][0-9]{0,18}))?', value)
    if match:
        return ConversationTarget('main', int(match[1]) if match[1] else None, 'binding', 'explicit')
    return ConversationTarget('main', None, 'binding', 'explicit', resolution='missing')


def resolve_target(*, proactive: bool = False, conversation_id: int | None = None,
                   task_reference: int | None = None, source: str = 'default',
                   explicit: bool = False, visible_task_ids: set[int] | None = None) -> ConversationTarget:
    """Normalize an entry target; task is an execution reference, never a chat space."""
    if proactive and task_reference is not None:
        return ConversationTarget('proactive', conversation_id, source, 'explicit' if explicit else 'inferred',
                                  None, 'forbidden')
    if task_reference is not None:
        if task_reference <= 0 or (visible_task_ids is not None and task_reference not in visible_task_ids):
            return ConversationTarget('main', conversation_id, 'explicit_reference', 'explicit', task_reference, 'missing')
        return ConversationTarget('main', conversation_id, 'explicit_reference', 'explicit', task_reference, 'resolved')
    return ConversationTarget('proactive' if proactive else 'main', conversation_id, source,
                              'explicit' if explicit else 'inferred', None, 'resolved')


def input_digest(*, entry: str, prompt: str, target: ConversationTarget,
                 quoted_content: Any = None, attachments: Any = None,
                 transcription: str | None = None) -> str:
    payload = {
        'entry': entry, 'prompt': prompt, 'target': target.dump(),
        'quoted_content': quoted_content, 'attachments': attachments,
        'transcription': transcription,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class ConversationRequest:
    request_id: str
    entry: str
    target: ConversationTarget
    user_current_text: str
    quoted_content: Any = None
    attachments: tuple[Any, ...] = ()
    transcription: str | None = None
    previous_context: Any = None
    visible_tasks: tuple[Any, ...] = ()
    pending_confirmation: Any = None
    pending_question: Any = None
    model_capabilities: Any = None
    received_at: str = ''

    def __post_init__(self):
        if self.entry not in {'cli', 'desktop', 'wechat_text', 'wechat_voice', 'background'}:
            raise ValueError('invalid conversation entry')

    def dump(self) -> dict[str, Any]:
        result = asdict(self)
        result['target'] = self.target.dump()
        result['attachments'] = list(self.attachments)
        return result

    def audit_dump(self) -> dict[str, Any]:
        """Return replay evidence without persisting attachment contents."""
        materials = []
        for item in self.attachments:
            if isinstance(item, Mapping):
                raw = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                materials.append({
                    'kind': item.get('kind'),
                    'name': item.get('name'),
                    'mime_type': item.get('mime_type'),
                    'digest': sha256(raw.encode('utf-8')).hexdigest(),
                })
            else:
                raw = str(item)
                materials.append({'kind': 'unknown', 'digest': sha256(raw.encode('utf-8')).hexdigest()})
        return {
            'request_id': self.request_id,
            'entry': self.entry,
            'target': self.target.dump(),
            'user_current_text': self.user_current_text,
            'quoted_content_digest': sha256(json.dumps(self.quoted_content, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
                if self.quoted_content is not None else None,
            'attachments': materials,
            'transcription': self.transcription,
            'previous_context': self.previous_context,
            'visible_tasks': list(self.visible_tasks),
            'pending_confirmation': self.pending_confirmation,
            'pending_question': self.pending_question,
            'model_capabilities': self.model_capabilities,
            'received_at': self.received_at,
        }

    @property
    def digest(self) -> str:
        return input_digest(entry=self.entry, prompt=self.user_current_text, target=self.target,
                            quoted_content=self.quoted_content, attachments=self.attachments,
                            transcription=self.transcription)


def make_request(*, request_id: str | None, entry: str, target: ConversationTarget,
                 text: str, attachments: tuple[Any, ...] = (), quoted_content: Any = None,
                 transcription: str | None = None, previous_context: Any = None,
                 visible_tasks: tuple[Any, ...] = (), pending_confirmation: Any = None,
                 pending_question: Any = None, model_capabilities: Any = None) -> ConversationRequest:
    return ConversationRequest(normalize_request_id(request_id), entry, target, text, quoted_content,
                               attachments, transcription, previous_context, visible_tasks,
                               pending_confirmation, pending_question, model_capabilities,
                               datetime.now(timezone.utc).isoformat())


class ConversationLedger:
    """SQLite-backed idempotency and evidence ledger.

    ``begin`` is the only admission point for a side-effecting conversation
    request. Existing completed requests return their cached response; pending
    requests are rejected instead of being executed twice.
    """

    def __init__(self, store):
        self.store = store

    def begin(self, request: ConversationRequest):
        key = request.request_id
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM conversation_decisions WHERE request_id=? OR idempotency_key=?',
                             (key, key)).fetchone()
            if row:
                if row['input_digest'] != request.digest:
                    raise StateConflict('请求编号已用于另一条消息，请重新发送。')
                if row['status'] == 'completed' and row['response_json']:
                    return 'completed', json.loads(row['response_json'])
                if row['status'] in {'pending', 'running'}:
                    raise StateConflict('这条消息正在处理中，请勿重复提交。')
                if row['status'] == 'failed':
                    # A failed request may be retried only by sending a new id.
                    raise StateConflict('这条消息此前处理失败，请重新发送。')
            db.execute('''INSERT INTO conversation_decisions
                (request_id,input_digest,target_json,entry,status,idempotency_key,request_json,created_at)
                VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)''',
                       (key, request.digest, json.dumps(request.target.dump(), ensure_ascii=False),
                        request.entry, 'running', key,
                        json.dumps(request.audit_dump(), ensure_ascii=False)))
            return 'new', None

    def get(self, request_id: str):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM conversation_decisions WHERE request_id=?', (request_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for field in ('target_json', 'request_json', 'decision_json', 'response_json'):
            value = result.get(field)
            if value:
                try:
                    result[field.removesuffix('_json')] = json.loads(value)
                except (TypeError, ValueError):
                    result[field.removesuffix('_json')] = None
            result.pop(field, None)
        return result

    def finish(self, request_id: str, *, status: str, decision: Mapping[str, Any] | None = None,
               response: Mapping[str, Any] | None = None):
        if status not in {'completed', 'failed', 'cancelled'}:
            raise ValueError('invalid decision status')
        with self.store.session() as db:
            db.execute('''UPDATE conversation_decisions
                SET status=?, decision_json=?, response_json=?, completed_at=CURRENT_TIMESTAMP
                WHERE request_id=? AND status='running' ''',
                       (status, json.dumps(decision or {}, ensure_ascii=False),
                        json.dumps(response, ensure_ascii=False) if response is not None else None,
                        request_id))

    def record_pending(self, *, context_id: str, owner: str, conversation_id: int | None,
                       kind: str, candidates: Any, prompt_digest: str,
                       expected_revision: str | None = None, ttl_seconds: int = 300):
        if kind not in {'question', 'approval', 'choice', 'handoff'}:
            raise ValueError('invalid pending context kind')
        with self.store.session() as db:
            db.execute('''INSERT OR REPLACE INTO conversation_pending_context
                (context_id,owner,conversation_id,kind,candidates,prompt_digest,expected_revision,
                 created_at,expires_at,status)
                VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP,datetime('now', ?), 'active')''',
                       (context_id, str(owner), conversation_id, kind,
                        json.dumps(candidates, ensure_ascii=False), prompt_digest,
                        expected_revision, f'+{int(ttl_seconds)} seconds'))

    def peek_pending(self, context_id: str, *, expected_revision: str | None = None):
        with self.store.session() as db:
            row = db.execute('''SELECT * FROM conversation_pending_context
                WHERE context_id=? AND status='active' AND expires_at>CURRENT_TIMESTAMP''', (context_id,)).fetchone()
            if row is None:
                return None
            if expected_revision is not None and row['expected_revision'] != expected_revision:
                raise StateConflict('待处理上下文已变化，请重新确认。')
            return row

    def claim_pending(self, context_id: str, *, expected_revision: str | None = None):
        """Atomically reserve a pending context before any side effect starts."""
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT * FROM conversation_pending_context
                WHERE context_id=? AND status='active' AND expires_at>CURRENT_TIMESTAMP''', (context_id,)).fetchone()
            if row is None:
                return None
            if expected_revision is not None and row['expected_revision'] != expected_revision:
                raise StateConflict('待处理上下文已变化，请重新确认。')
            changed = db.execute("UPDATE conversation_pending_context SET status='claimed' WHERE context_id=? AND status='active'", (context_id,)).rowcount
            return row if changed else None

    def release_pending(self, context_id: str):
        with self.store.session() as db:
            db.execute("UPDATE conversation_pending_context SET status='active' WHERE context_id=? AND status='claimed'", (context_id,))

    def consume_pending(self, context_id: str, *, expected_revision: str | None = None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT * FROM conversation_pending_context
                WHERE context_id=? AND status IN ('active','claimed') AND expires_at>CURRENT_TIMESTAMP''', (context_id,)).fetchone()
            if row is None:
                return None
            if expected_revision is not None and row['expected_revision'] != expected_revision:
                raise StateConflict('待处理上下文已变化，请重新确认。')
            db.execute("UPDATE conversation_pending_context SET status='consumed',consumed_at=CURRENT_TIMESTAMP WHERE context_id=? AND status IN ('active','claimed')", (context_id,))
            return row
