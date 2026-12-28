"""共用会话目标、请求封装和幂等决策账本。

这里不做自然语言分类，也不授予权限。它只负责把入口状态标准化，
保存一次请求的决策证据，并在重放、并发和状态变化时阻止重复副作用。
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from typing import Any, Iterable, Mapping
from uuid import uuid4

from ..persistence.database import StateConflict

_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")


@dataclass(frozen=True)
class VisibleTaskSnapshot:
    """The task candidates actually visible to this request."""

    task_id: int
    title: str = ''
    status: str = ''
    project_key: str | None = None
    session_id: int | None = None
    revision: str | None = None
    visibility_scope: str = 'current_user'

    def __post_init__(self):
        if self.task_id <= 0:
            raise ValueError('task_id must be positive')

    def dump(self) -> dict[str, Any]:
        return asdict(self)


def normalize_visible_tasks(items: Iterable[Any] | None) -> tuple[VisibleTaskSnapshot, ...]:
    result: list[VisibleTaskSnapshot] = []
    for item in items or ():
        if isinstance(item, VisibleTaskSnapshot):
            result.append(item)
        elif isinstance(item, Mapping):
            try:
                result.append(VisibleTaskSnapshot(
                    task_id=int(item['task_id']),
                    title=str(item.get('title') or ''),
                    status=str(item.get('status') or ''),
                    project_key=item.get('project_key'),
                    session_id=(int(item['session_id']) if item.get('session_id') is not None else None),
                    revision=(str(item['revision']) if item.get('revision') is not None else None),
                    visibility_scope=str(item.get('visibility_scope') or 'current_user'),
                ))
            except (KeyError, TypeError, ValueError):
                continue
    return tuple(result)


def visible_task_digest(items: Iterable[Any] | None) -> str:
    rows = [item.dump() for item in normalize_visible_tasks(items)]
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return sha256(raw.encode()).hexdigest()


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




@dataclass(frozen=True)
class ExecutionAdmission:
    """短生命周期的 Runtime 执行许可。

    用户入口必须由 ConversationLedger 签发；内部调度器使用 internal admission，
    但不能把内部许可暴露给用户请求。RuntimeService 在真正创建/追加会话前再次核验。
    """

    request_id: str
    operation: str
    entry: str = 'internal'
    task_id: int | None = None
    internal: bool = False

    @classmethod
    def system(cls, operation: str, *, task_id: int | None = None):
        return cls(f'system:{uuid4().hex}', operation, 'system', task_id, True)

    def validate(self, ledger: 'ConversationLedger', *, operation: str, task_id: int | None = None):
        if self.internal:
            if self.operation != operation:
                raise StateConflict('内部执行许可与操作不匹配。')
            return
        if self.operation != operation or (self.task_id is not None and self.task_id != task_id):
            raise StateConflict('执行许可与当前 Runtime 操作不匹配，请重新发送。')
        row = ledger.get(self.request_id)
        if not row or row.get('status') != 'running':
            raise StateConflict('执行许可已失效，请重新发送。')

def normalize_request_id(value: str | None) -> str:
    value = (value or '').strip()
    if not value:
        return uuid4().hex
    if not _REQUEST_ID.fullmatch(value):
        raise StateConflict('请求编号格式无效，请重新发送。')
    return value


def resolve_target(*, proactive: bool = False, conversation_id: int | None = None,
                   task_reference: int | None = None, source: str = 'default',
                   explicit: bool = False, visible_task_ids: set[int] | None = None,
                   visible_tasks: Iterable[Any] | None = None) -> ConversationTarget:
    """Normalize an entry target; task is an execution reference, never a chat space."""
    snapshots = normalize_visible_tasks(visible_tasks)
    if snapshots:
        visible_task_ids = {item.task_id for item in snapshots}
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
                 transcription: str | None = None, previous_context: Any = None) -> str:
    payload = {
        'entry': entry, 'prompt': prompt, 'target': target.dump(),
        'quoted_content': quoted_content, 'attachments': attachments,
        'transcription': transcription, 'previous_context': previous_context,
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
    visible_tasks_digest: str | None = None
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
        result['visible_tasks'] = [item.dump() if isinstance(item, VisibleTaskSnapshot) else item
                                   for item in self.visible_tasks]
        return result

    @property
    def local_chat(self):
        return self.entry in ('desktop', 'cli') and self.target.conversation_id is not None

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
            'visible_tasks': [item.dump() if isinstance(item, VisibleTaskSnapshot) else item
                              for item in self.visible_tasks],
            'visible_tasks_digest': self.visible_tasks_digest or visible_task_digest(self.visible_tasks),
            'pending_confirmation': self.pending_confirmation,
            'pending_question': self.pending_question,
            'model_capabilities': self.model_capabilities,
            'received_at': self.received_at,
        }

    @property
    def digest(self) -> str:
        return input_digest(entry=self.entry, prompt=self.user_current_text, target=self.target,
                            quoted_content=self.quoted_content, attachments=self.attachments,
                            transcription=self.transcription, previous_context=self.previous_context)


def make_request(*, request_id: str | None, entry: str, target: ConversationTarget,
                 text: str, attachments: tuple[Any, ...] = (), quoted_content: Any = None,
                 transcription: str | None = None, previous_context: Any = None,
                 visible_tasks: tuple[Any, ...] = (), pending_confirmation: Any = None,
                 pending_question: Any = None, model_capabilities: Any = None) -> ConversationRequest:
    normalized_tasks = normalize_visible_tasks(visible_tasks) or tuple(visible_tasks)
    return ConversationRequest(normalize_request_id(request_id), entry, target, text, quoted_content,
                               attachments, transcription, previous_context, normalized_tasks,
                               visible_task_digest(normalized_tasks), pending_confirmation, pending_question,
                               model_capabilities,
                               datetime.now(timezone.utc).isoformat())


class ForegroundExecutionRegistry:
    """统一登记可被用户控制的短生命周期会话执行。

    它只管理请求的生命周期控制，不扩大可中断范围。调用方仍必须显式
    指定入口；因此桌面普通聊天可以中断，微信、主动聊天和后台任务不会
    因为共用同一个 Agent Loop 而被误取消。
    """

    def __init__(self):
        self._active: dict[str, dict[str, Any]] = {}

    def register(self, *, scope: str, request_id: str, task: Any, entry: str):
        current = self._active.get(scope)
        if current is not None and not current['task'].done():
            raise StateConflict('当前普通聊天仍在处理中')
        self._active[scope] = {
            'request_id': request_id,
            'task': task,
            'entry': entry,
        }

    def unregister(self, *, scope: str, task: Any):
        current = self._active.get(scope)
        if current is not None and current['task'] is task:
            self._active.pop(scope, None)

    def interrupt(self, *, scope: str, request_id: str | None = None, entry: str = 'desktop'):
        current = self._active.get(scope)
        if current is None or current['task'].done():
            raise StateConflict('当前没有可中断的普通聊天')
        if request_id and request_id != current['request_id']:
            raise StateConflict('当前运行编号已变化，请重新读取状态')
        if current['entry'] != entry:
            raise StateConflict('只能中断指定入口的普通聊天')
        current['task'].cancel()
        return {'request_id': current['request_id'], 'status': 'cancelling'}


class ConversationLedger:
    """SQLite-backed idempotency and evidence ledger.

    ``begin`` is the only admission point for a side-effecting conversation
    request. Existing completed requests return their cached response; pending
    requests are rejected instead of being executed twice.
    """

    def __init__(self, store):
        self.store = store

    @staticmethod
    def chat_receipt(response):
        """对话正文只保留在原会话。重试按原消息窗口读取，不能缓存一份可绕开删除的历史。"""
        if not isinstance(response, dict) or response.get('recovered') or not response.get('messages'):
            return response
        receipt = dict(response)
        messages = receipt.pop('messages')
        receipt['history_window'] = [messages[0]['id'], messages[-1]['id'], len(messages)]
        if 'session_title' in receipt:
            receipt['session_title'] = None
        route = receipt.get('delegation')
        if isinstance(route, dict) and str(route.get('target', '')).startswith('memory.'):
            receipt.pop('delegation')
        return receipt

    @classmethod
    def _minimize_chat(cls, record):
        response = record.get('response')
        target = record.get('target')
        if (record.get('entry') not in ('desktop', 'cli') or not isinstance(response, dict)
                or response.get('session_kind') not in ('main_conversation', 'proactive_message')
                or not isinstance(target, dict) or not target.get('conversation_id')):
            return False
        request = record.get('request')
        if isinstance(request, dict):
            request.pop('user_current_text', None)
            request.pop('transcription', None)
        decision = record.get('decision')
        if isinstance(decision, dict):
            decision.pop('final_reply', None)
        record['response'] = cls.chat_receipt(response)
        return True

    @classmethod
    def compact_page(cls, db, cursor, *, limit=24):
        """旧账本从最近一页开始，按字节和行数让路，不碰 Runtime 受理与外部渠道。"""
        before = int(cursor) if cursor and cursor.isdecimal() and len(cursor) <= 19 else 2**63-1
        rows = db.execute("""SELECT rowid,entry,target_json,request_json,decision_json,response_json
            FROM conversation_decisions NOT INDEXED WHERE rowid<? AND entry IN ('desktop','cli')
            AND status='completed' ORDER BY rowid DESC LIMIT ?""", (min(before, 2**63-1), limit))
        size = 0
        fields = ('request', 'decision', 'response')
        for count, row in enumerate(rows, 1):
            size += len(row['response_json'] or '')
            try:
                record = {key: json.loads(row[key+'_json'] or 'null') for key in ('target', *fields)}
                record['entry'] = row['entry']
                if cls._minimize_chat(record):
                    values = [json.dumps(record[key], ensure_ascii=False) if record[key] is not None else None
                              for key in fields]
                    db.execute('''UPDATE conversation_decisions SET request_json=?,decision_json=?,response_json=?
                        WHERE rowid=?''', (*values, row['rowid']))
            except (ValueError, KeyError, TypeError):
                # 格式未知时不重写既有证据，也不影响其他记录。
                pass
            if count == limit or size >= 512_000:
                return row['rowid']
        return 0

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
                    response = json.loads(row['response_json'])
                    return 'completed', self.chat_receipt(response) if request.local_chat else response
                if row['status'] in {'pending', 'running'}:
                    raise StateConflict('这条消息正在处理中，请勿重复提交。')
                if row['status'] in {'failed', 'cancelled'}:
                    # A failed request may be retried only by sending a new id.
                    raise StateConflict('这条消息此前处理失败，请重新发送。')
            audit = request.audit_dump()
            if request.local_chat:
                # 幂等校验已有 input_digest。原话和转录不是额外审计副本的授权。
                audit.pop('user_current_text', None)
                audit.pop('transcription', None)
            db.execute('''INSERT INTO conversation_decisions
                (request_id,input_digest,target_json,entry,status,idempotency_key,request_json,created_at)
                VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)''',
                       (key, request.digest, json.dumps(request.target.dump(), ensure_ascii=False),
                        request.entry, 'running', key,
                        json.dumps(audit, ensure_ascii=False)))
            return 'new', None

    def admit(self, request_id: str, *, operation: str, task_id: int | None = None, entry: str = 'http') -> ExecutionAdmission:
        row = self.get(request_id)
        if not row or row.get('status') != 'running':
            raise StateConflict('会话请求尚未受理或执行许可已失效。')
        return ExecutionAdmission(request_id, operation, entry, task_id, False)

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
        self._minimize_chat(result)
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
                       expected_revision: str | None = None, ttl_seconds: int = 300,
                       candidate_snapshot_digest: str | None = None,
                       source_message_id: str | None = None, db=None):
        if kind not in {'question', 'approval', 'choice', 'handoff'}:
            raise ValueError('invalid pending context kind')
        with (self.store.session() if db is None else nullcontext(db)) as db:
            db.execute('''INSERT OR REPLACE INTO conversation_pending_context
                (context_id,owner,conversation_id,kind,candidates,prompt_digest,expected_revision,
                 created_at,expires_at,status)
                VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP,datetime('now', ?), 'active')''',
                       (context_id, str(owner), conversation_id, kind,
                        json.dumps({'items': candidates,
                                    'candidate_snapshot_digest': candidate_snapshot_digest,
                                    'source_message_id': source_message_id}, ensure_ascii=False), prompt_digest,
                        expected_revision, f'+{int(ttl_seconds)} seconds'))

    @staticmethod
    def _check_pending_snapshot(row, candidate_snapshot_digest):
        if candidate_snapshot_digest is None:
            return
        try:
            value = json.loads(row['candidates'])
            actual = value.get('candidate_snapshot_digest') if isinstance(value, dict) else None
        except (TypeError, ValueError):
            actual = None
        if actual != candidate_snapshot_digest:
            raise StateConflict('待处理候选已变化，请重新查看后确认。')

    def peek_pending(self, context_id: str, *, expected_revision: str | None = None,
                     candidate_snapshot_digest: str | None = None):
        with self.store.session() as db:
            row = db.execute('''SELECT * FROM conversation_pending_context
                WHERE context_id=? AND status='active' AND expires_at>CURRENT_TIMESTAMP''', (context_id,)).fetchone()
            if row is None:
                return None
            if expected_revision is not None and row['expected_revision'] != expected_revision:
                raise StateConflict('待处理上下文已变化，请重新确认。')
            self._check_pending_snapshot(row, candidate_snapshot_digest)
            return row

    def consume_pending(self, context_id: str, *, expected_revision: str | None = None,
                        candidate_snapshot_digest: str | None = None, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT * FROM conversation_pending_context
                WHERE context_id=? AND status='active' AND expires_at>CURRENT_TIMESTAMP''', (context_id,)).fetchone()
            if row is None:
                return None
            if expected_revision is not None and row['expected_revision'] != expected_revision:
                raise StateConflict('待处理上下文已变化，请重新确认。')
            self._check_pending_snapshot(row, candidate_snapshot_digest)
            db.execute("UPDATE conversation_pending_context SET status='consumed',consumed_at=CURRENT_TIMESTAMP WHERE context_id=? AND status='active'", (context_id,))
            return row
