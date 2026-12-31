import json
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from secrets import token_hex
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from ..domain.preference import chat_preference, overridden_id, overrides, preference_slot
from ..persistence.database import StateConflict, Store
from ..persistence.memory_schema import initialize_memory_schema
from .privacy import ensure_memory_safe
from .retirement import require_fresh_ticket, retire
from .retrieval import search_terms


def canonical_memory_kind(kind):
    return {'preference': 'user', 'project_fact': 'project',
            'temporary_constraint': 'project'}.get(kind, kind)


class MemoryValue(BaseModel):
    key: str = Field(min_length=1, max_length=80, pattern=r'^[a-z][a-z0-9_-]*$')
    text: str = Field(min_length=1, max_length=2000, pattern=r'\S')
    scope: str = Field(min_length=1, max_length=4096)
    kind: Literal[
        'user', 'feedback', 'project', 'reference',
        'preference', 'project_fact', 'temporary_constraint',
    ]
    expires_at: AwareDatetime | None = None
    # 固定只表示保留策略，不改变共享权限，也不绕过删除、撤权和过期。
    pinned: bool = False


class Memory:
    def __init__(self, store: Store):
        self.store = store
        with store.session() as db:
            initialize_memory_schema(db)

    @staticmethod
    def project_scope(inbox, project_digest):
        return f'{inbox}:project:{project_digest}' if project_digest else str(inbox)

    def propose_observation_preference(self, batch_id, key, text):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self.store.require_observation_sources(batch_id, db=db)
            batch = db.execute('''SELECT b.scope,b.project_key,b.task_type FROM skill_observation_batches b
                JOIN skill_observation_trials t ON t.batch_id=b.id
                WHERE b.id=? AND t.status='running'
                ''', (batch_id,)).fetchone()
            if batch is None:
                raise StateConflict('当前批次不可登记偏好')
            scope = self.project_scope(batch['scope'], batch['project_key'])
            value = MemoryValue(key=key, text=text, scope=scope, kind='preference')
            matching = db.execute("""SELECT id,status,source_batch FROM memories WHERE scope=? AND key=? AND value=?
                AND status IN ('candidate','confirmed')""", (scope, key, text)).fetchall()
            has_current_match = False
            for row in matching:
                if (row['source_batch'] is not None
                        and self.store.observation_sources_deleted(db, row['source_batch'])):
                    db.execute("UPDATE memories SET status='disabled' WHERE id=?", (row['id'],))
                else:
                    has_current_match = True
            if not has_current_match:
                self.insert(db, value, 'candidate', None, source_batch=batch_id)
            db.execute("""UPDATE skill_observation_trials SET status='no_change', diagnostic='preference_routed'
                WHERE batch_id=?""", (batch_id,))
            self.store.refresh_observation_batch(db, batch['scope'], batch['task_type'], batch['project_key'])

    @staticmethod
    def insert(db, value, status, source_ticket, replaced_id=None, *, source_batch=None):
        ensure_memory_safe(value.key, value.text)
        if value.kind == 'temporary_constraint' and value.expires_at is None:
            raise StateConflict('Temporary memory requires an expiry')
        if status == 'confirmed':
            existing = db.execute("""SELECT id FROM memories
                WHERE scope=? AND key=? AND status='confirmed' AND id!=COALESCE(?, -1)
                LIMIT 1""", (value.scope, value.key, replaced_id)).fetchone()
            if existing is not None:
                raise StateConflict('同一范围已有生效值，请先明确更正、停用或替代关系。')
        expiry = int(value.expires_at.timestamp()) if value.expires_at else None
        if (parent := overridden_id(value.key)) is not None:
            base = db.execute("""SELECT key,value FROM memories WHERE id=? AND scope=? AND kind='user'
                AND status='confirmed' AND expires_at IS NULL""", (parent if parent < 2**63 else 0, value.scope)).fetchone()
            if (not base or not base['key'].startswith('natural_') or not expiry
                    or expiry <= datetime.now(timezone.utc).timestamp() or value.kind != 'user'
                    or not preference_slot(value.text) or preference_slot(base['value']) != preference_slot(value.text)):
                raise StateConflict('原偏好或有效期已变化，请重新核对。')
        # 已删除编号仍可能存在于任务快照和审计中，不能分配给新记忆。
        next_id = db.execute("""SELECT COALESCE(MAX(id),0)+1 FROM (
            SELECT id FROM memories UNION ALL SELECT memory_id AS id FROM memory_deletion_audit
            UNION ALL SELECT memory_id FROM memory_source_exclusions
        )""").fetchone()[0]
        recorded_at = int(datetime.now(timezone.utc).timestamp())
        return db.execute("""INSERT INTO memories(id,key,value,scope,kind,expires_at,status,source_ticket,replaced_id,source_batch,recorded_at,pinned)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (next_id, value.key, value.text, value.scope, canonical_memory_kind(value.kind), expiry,
                                             status, source_ticket, replaced_id, source_batch, recorded_at, int(value.pinned))).lastrowid

    def propose(self, value: MemoryValue, source_ticket: int):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            require_fresh_ticket(db, value.scope, value.text, source_ticket)
            ticket = db.execute('SELECT status,feedback FROM tickets WHERE id=?', (source_ticket,)).fetchone()
            if ticket is None:
                raise KeyError(source_ticket)
            if ticket['status'] != 'accepted' and not (ticket['status'] == 'returned' and ticket['feedback']):
                raise StateConflict('Memory proposals require accepted work or explicit feedback')
            existing = db.execute("""SELECT id FROM memories WHERE source_ticket=? AND scope=? AND key=?
                                     AND value=? AND replaced_id IS NULL AND status!='deleted'""",
                                  (source_ticket, value.scope, value.key, value.text)).fetchone()
            if existing:
                return existing['id']
            return self.insert(db, value, 'candidate', source_ticket)

    def remember(self, value: MemoryValue, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            existing = db.execute("""SELECT id,expires_at,kind,value FROM memories
                WHERE status='confirmed' AND scope=? AND key=?""", (value.scope, value.key)).fetchone()
            if existing:
                if (existing['expires_at'] is None or existing['expires_at'] > datetime.now(timezone.utc).timestamp()
                        or (existing['value'] != value.text and not value.key.startswith('natural_'))
                        or canonical_memory_kind(existing['kind']) != canonical_memory_kind(value.kind)):
                    raise StateConflict('A confirmed value exists; correct or disable it explicitly')
                db.execute("UPDATE memories SET status='disabled' WHERE id=?", (existing['id'],))
            memory_id = self.insert(db, value, 'confirmed', None, replaced_id=existing['id'] if existing else None)
            self._record_confirmation(db, memory_id, value)
            return memory_id

    @staticmethod
    def _record_confirmation(db, memory_id, value, *, source_digest=None, now=None):
        """记录用户确认的独立证据；检索、复述和 Dreaming 不调用此方法。"""
        timestamp = int(now if now is not None else datetime.now(timezone.utc).timestamp())
        digest = source_digest or sha256(
            json.dumps({'key': value.key, 'text': value.text, 'scope': value.scope},
                       ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        db.execute("""INSERT OR IGNORE INTO memory_evidence
            (memory_id,kind,source_digest,recorded_at) VALUES (?, 'user_confirmation', ?, ?)""",
                   (memory_id, digest, timestamp))

    def evidence(self, memory_id, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN')
            row = db.execute("""SELECT COUNT(*) AS count, MAX(recorded_at) AS last_confirmed_at
                FROM memory_evidence WHERE memory_id=? AND kind='user_confirmation'""", (memory_id,)).fetchone()
            return dict(row)

    def preference_priority(self, memory_id):
        """仅比较已获准的偏好，不把原文或来源带入共享投影。"""
        with self.store.session() as db:
            row = db.execute("""SELECT key,scope,recorded_at,
                (SELECT MAX(recorded_at) FROM memory_evidence
                 WHERE memory_id=memories.id AND kind='user_confirmation') AS confirmed
                FROM memories WHERE id=? AND status='confirmed'""", (memory_id,)).fetchone()
            if not row:
                return False, 0
            local = row['scope'] != 'global' or overridden_id(row['key']) is not None
            return local, max(row['confirmed'] or 0, row['recorded_at'] or 0)

    def sharing(self, source, model):
        with self.store.session() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', ('memory_sharing:' + str(source),)).fetchone()
            return row is not None and row[0] == model

    @staticmethod
    def project_sharing_prefix(source):
        return 'memory_sharing:project:' + sha256(str(source).encode()).hexdigest() + ':'

    def set_sharing(self, source, model, enabled, *, companion_ids=(), selected_only=False):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            key = 'memory_sharing:' + str(source)
            if source == 'main-conversation':
                # 版本编号不可复用。更正、新增、重新开启均不能继承旧的共享范围。
                ids = set(companion_ids)
                if selected_only and not ids:
                    raise StateConflict('请至少选择一条共享偏好。')
                if ids and (not enabled or not ids <= {r['id'] for r in self.chat_preferences(db=db)}):
                    raise StateConflict('共享偏好已变化或不适用于主动聊天，请重新核对。')
                db.execute("DELETE FROM settings WHERE key='companion_preference_grant'")
                revision = token_hex(16)
                db.execute("INSERT OR REPLACE INTO settings VALUES ('chat_grant_revision',?)", (revision,))
                if ids:
                    grant = dict(model=model, ids=sorted(ids), revision=revision, selected_only=selected_only)
                    db.execute("INSERT INTO settings VALUES ('companion_preference_grant',?)", (json.dumps(grant),))
                # 限定版本的授权不能产生全局共享开关，旧客户端也应默认不可读。
                if selected_only:
                    db.execute('DELETE FROM settings WHERE key=?', (key,))
                    return
            if enabled:
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, model))
            else:
                db.execute('DELETE FROM settings WHERE key=?', (key,))
                db.execute("UPDATE settings SET value='off:' || hex(randomblob(16)) WHERE key GLOB ?", (self.project_sharing_prefix(source) + '*',))

    def list(self, *, scope=None, status=None):
        conditions, params = [], []
        for column, value in (('scope', scope), ('status', status)):
            if value is not None:
                conditions.append(column + '=?')
                params.append(value)
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        with self.store.session() as db:
            db.execute('BEGIN')
            items = []
            for row in db.execute('SELECT * FROM memories' + where + ' ORDER BY id', params):
                item = dict(row, category=canonical_memory_kind(row['kind']),
                            source='observation' if row['source_batch'] is not None else
                            'user' if row['source_ticket'] is None else 'ticket')
                evidence = db.execute("""SELECT COUNT(*) AS count, MAX(recorded_at) AS last_confirmed_at
                    FROM memory_evidence WHERE memory_id=? AND kind='user_confirmation'""", (row['id'],)).fetchone()
                item['evidence_count'] = evidence['count']
                item['last_confirmed_at'] = evidence['last_confirmed_at']
                if row['key'].startswith('learned_') and row['status'] in ('candidate', 'confirmed'):
                    from .learning import valid, origin, evidence
                    if not valid(db, row):
                        continue
                    item.update(origin(db, evidence(db, row['id'])), source='observation')
                items.append(item)
            return items

    def search(self, query='', *, scope=None, kind=None, status=None):
        """Search management history, including expired and disabled entries."""
        terms = search_terms(query)
        if query.strip() and not terms:
            return []
        category = canonical_memory_kind(kind) if kind is not None else None
        rows = []
        for item in self.list(scope=scope, status=status):
            if category is not None and item['category'] != category:
                continue
            if status is None and item['status'] == 'deleted':
                continue
            overlap = terms & search_terms(f"{item['key']} {item['value']}") if terms else set()
            if terms and not overlap:
                continue
            item['match_terms'] = sorted(overlap)
            rows.append(item)
        if terms:
            rows.sort(key=lambda row: (-len(row['match_terms']), row['id']))
        return rows

    def personal_check(self):
        """只核对本机个人偏好。诊断不输出原文，也不改动记忆。"""
        now = int(datetime.now(timezone.utc).timestamp())
        findings, values, slots = [], {}, {}
        with self.store.session() as db:
            db.execute('BEGIN')
            rows = {r['id']: dict(r) for r in db.execute("""SELECT * FROM memories
                WHERE scope IN ('global','channel:wechat') AND kind IN ('user','feedback','preference')
                AND status='confirmed' ORDER BY id""")}
            covered = overrides(rows.values(), now)
            for number, row in rows.items():
                scope = row['scope']

                def note(kind, *others):
                    findings.append(dict(kind=kind, scope=scope, ids=[number, *others]))

                if row['expires_at'] is not None and row['expires_at'] <= now:
                    note('已过期')
                    continue
                if row['source_batch'] is not None:
                    try:
                        self.store.require_observation_sources(row['source_batch'], db=db)
                    except StateConflict:
                        note('观察依据已失效')
                if row['source_ticket'] is not None and not db.execute("""SELECT 1 FROM tickets WHERE id=?
                        AND (status='accepted' OR (status='returned' AND length(feedback)>0))""",
                        (row['source_ticket'],)).fetchone():
                    note('原工单需要核对')
                if row['replaced_id'] is not None and not db.execute("""SELECT 1 FROM memories
                        WHERE id=? AND scope=? AND key=? AND status='disabled'""",
                        (row['replaced_id'], scope, row['key'])).fetchone():
                    note('上一版已无法核对')
                if parent := overridden_id(row['key']):
                    base = rows.get(parent)
                    if (not base or base['scope'] != scope or not row['expires_at']
                            or base['expires_at'] is not None and base['expires_at'] <= now):
                        note('限时偏好的原记录已失效')
                    else:
                        note('限时生效，暂时代替原偏好', parent)
                    continue
                if number in covered:
                    continue
                text = row['value'].strip().rstrip('。')
                key = (scope, text)
                if key in values:
                    note('内容重复', values[key])
                    continue
                values[key] = number
                if slot := preference_slot(text):
                    key = (scope, slot)
                    if key in slots:
                        note('同一偏好有不同说法', slots[key])
                    else:
                        slots[key] = number
        return {'checked': len(rows), 'items': findings}

    def personal_history(self, memory_id: int, *, db=None):
        """Follow personal revisions in one snapshot, stopping at missing or hidden links."""
        if not 0 < memory_id < 2**63:
            return []
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN')
            query = """SELECT id,key,value,scope,status,recorded_at,expires_at,replaced_id,source_ticket,source_batch
                       FROM memories WHERE scope IN ('global','channel:wechat') AND kind IN ('user','preference','feedback')
                       AND status IN ('confirmed','disabled')"""
            anchor = db.execute(query + ' AND id=?', (memory_id,)).fetchone()
            if anchor is None:
                return []
            earlier, later = [], []
            current = anchor
            while current['replaced_id'] is not None and current['replaced_id'] < current['id']:
                parent = db.execute(query + ' AND scope=? AND key=? AND id=?', (anchor['scope'], anchor['key'], current['replaced_id'])).fetchone()
                if parent is None or parent['status'] != 'disabled':
                    break
                earlier.append(parent)
                current = parent
            current = anchor
            while current['status'] == 'disabled':
                children = db.execute(query + ' AND scope=? AND key=? AND replaced_id=? AND id>? LIMIT 2',
                                      (anchor['scope'], anchor['key'], current['id'], current['id'])).fetchall()
                if len(children) != 1:
                    break
                current = children[0]
                later.append(current)
            result = []
            for row in [*reversed(earlier), anchor, *later]:
                item = dict(row)
                del item['key']
                parent_id = item.pop('replaced_id')
                item['origin'] = ('correction' if result else 'unknown' if parent_id is not None else
                                  'observation' if item['source_batch'] is not None else
                                  'ticket' if item['source_ticket'] is not None else 'user')
                if item['origin'] in ('unknown', 'correction'):
                    item['source_ticket'] = item['source_batch'] = None
                result.append(item)
            return result

    def personal_details(self, memory_id):
        """只在详情查询时统计已保留的发送记录，不影响删除确认摘要。"""
        with self.store.session() as db:
            db.execute('BEGIN')
            items = self.personal_history(memory_id, db=db)
            if not items or items[0]['scope'] != 'global':
                return items
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='main_conversation_memory_recall'").fetchone():
                return items
            wanted = {item['id'] for item in items}
            stats = {}
            reason_labels = {
                'exact': '与本轮问题直接匹配',
                'keyword': '与本轮关键词匹配',
                'condition': '适用条件与本轮问题匹配',
                'topic': '与本轮主题相关',
                'core': '属于基础沟通偏好',
                'interest': '与主动聊天兴趣相关',
                'legacy': '按历史兼容规则保留',
            }
            for recall in db.execute("""SELECT m.created_at,r.memory_ids,r.diagnostics
                    FROM main_conversation_memory_recall r JOIN main_conversation_messages m ON m.id=r.message
                    WHERE json_extract(r.diagnostics, '$.channel') IS NULL ORDER BY m.id DESC"""):
                try:
                    ids = json.loads(recall['memory_ids'] or '[]')
                    reasons = json.loads(recall['diagnostics'] or '{}').get('sent_reasons', [])
                except (TypeError, ValueError):
                    continue
                for number in ids:
                    if number in wanted:
                        stats.setdefault(number, dict(sent=0, latest=recall['created_at'],
                                                      reason=None, reason_text='本轮已提供但未记录具体命中原因'))
                        stats[number]['sent'] += 1
                for number, reason in zip(ids, reasons):
                    if number in wanted and stats[number]['reason'] is None:
                        stats[number]['reason'] = reason
                        stats[number]['reason_text'] = reason_labels.get(reason, '本轮相关记忆')
            for item in items:
                row = stats.get(item['id'])
                item.update(sent=row['sent'] if row else 0, last_sent=row['latest'] if row else None,
                            last_reason=row['reason'] if row else None,
                            last_reason_text=row['reason_text'] if row else None)
            return items

    def personal_removal(self, memory_id, *, confirmation=None, all_versions=False, db=None):
        """Preview the exact local revisions and recheck them under the write lock."""
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE' if confirmation is not None else 'BEGIN')
            items = self.personal_history(memory_id, db=db)
            if not items:
                raise StateConflict('这条个人记忆已不可用，请重新查看个人记忆。')
            dependencies = []
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_memory_dependencies'").fetchone():
                for item in items:
                    dependencies.extend((item['id'], row[0]) for row in db.execute(
                        'SELECT version FROM skill_memory_dependencies WHERE memory=? ORDER BY version', (item['id'],)))
            digest = sha256(repr((memory_id, items, dependencies)).encode()).hexdigest()
            if confirmation is None:
                return {'items': items, 'revision': digest, 'skill_count': len({v for _, v in dependencies}),
                        'selected_skill_count': sum(mid == memory_id for mid, _ in dependencies)}
            if confirmation != digest:
                raise StateConflict('记忆或关联的技能已变化，未删除。请重新核对。')
            ids = [row['id'] for row in items] if all_versions else [memory_id]
            for number in ids:
                retire(db, number)
            db.executemany("UPDATE memories SET status='deleted',value='[已逻辑删除]' WHERE id=?",
                           [(number,) for number in ids])
            return {'deleted_ids': ids}

    def status(self, *, scope=None):
        query = 'SELECT status, kind, count(*) AS total FROM memories'
        with self.store.session() as db:
            rows = db.execute(query + (' WHERE scope=?' if scope is not None else '') + ' GROUP BY status,kind',
                              (scope,) if scope is not None else ()).fetchall()
        counts = {state: 0 for state in ('candidate', 'confirmed', 'disabled', 'deleted')}
        categories = {kind: 0 for kind in ('user', 'feedback', 'project', 'reference', 'legacy')}
        for row in rows:
            counts[row['status']] = counts.get(row['status'], 0) + row['total']
            category = canonical_memory_kind(row['kind'])
            categories[category if category in categories else 'legacy'] += row['total']
        return {'total': sum(counts.values()), 'by_status': counts, 'by_category': categories}

    def accept_method(self, inbox, project_key, revision, rule):
        from ..application.memory_dialogue import remember_request
        from ..persistence.repositories import work_items
        from ..persistence.repositories.work_context import WorkContext

        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            owner = WorkContext._current(db)
            number = work_items.focus(db, owner)
            report = WorkContext.patterns_for(db, owner, number)
            digest = sha256(project_key.encode()).hexdigest()
            group = next((item for item in report['items'] if item['revision'] == revision), None)
            if not group or report['project'] != digest:
                raise StateConflict('工作、项目或反馈已变化，请重新查看建议。')
            from ..domain.work_events import needs_condition
            if needs_condition(group, rule):
                raise StateConflict('这条做法也有反例，请说明适用条件。')
            text = (rule or group['method']).strip()
            payload = remember_request('记住，只在当前项目里，' + text, project_key=project_key)
            if not payload or payload['scope'] != project_key or payload['text'] != text or payload['expires_at']:
                raise StateConflict('请写明适用于当前项目的长期要求。')
            scope = self.project_scope(inbox, digest)
            keys = (row[0] for row in db.execute("SELECT key FROM memories WHERE scope=? AND key GLOB 'work_method_*'", (scope,)))
            if WorkContext.method_reviewed(keys, digest, group):
                raise StateConflict('这条建议已经处理过，请查看项目记忆。')
            slot = preference_slot(text)
            for row in db.execute("SELECT value FROM memories WHERE scope=? AND status='confirmed'", (scope,)):
                if row['value'] == text or slot and preference_slot(row['value']) == slot:
                    raise StateConflict('已有相关项目偏好，请先核对。')
            value = MemoryValue(key=f'work_method_{owner}_{number}_{revision}', scope=scope, kind='feedback', text=text)
            return self.remember(value, db=db)

    @staticmethod
    def _method_current(db, row, reports):
        from ..persistence.repositories.work_context import WorkContext

        parts = row['key'].split('_')
        if len(parts) != 5 or not all(v.isascii() and v.isdigit() and len(v) <= 19 for v in parts[2:4]):
            return False
        key = int(parts[2]), int(parts[3])
        if max(key) >= 2**63:
            return False
        origin, focus = key
        current = WorkContext._current(db)
        owners = [origin]
        if current != origin and db.execute('SELECT 1 FROM main_work_sources WHERE owner=? AND origin=?',
                                             (current, origin)).fetchone():
            owners.append(current)
        for owner in owners:
            if (owner, focus) not in reports:
                reports[owner, focus] = WorkContext.patterns_for(db, owner, focus)
            report = reports[owner, focus]
            project = report.get('project')
            if not project or not row['scope'].endswith(':project:' + project):
                return False
            if not any(WorkContext.method_revision(origin, project, group) == parts[4] for group in report['items']):
                return False
        return True

    @classmethod
    def source_current(cls, db, row, reports, invalid_batches):
        """在同一读取事务内检查记忆及其衍生技能的原始依据。"""
        if row['key'].startswith('learned_'):
            from .learning import valid
            return valid(db, row)
        if row['key'].startswith('work_method_') and not cls._method_current(db, row, reports):
            return False
        if row['source_ticket'] is not None and not cls._ticket_valid(db, row['source_ticket']):
            return False
        batch = row['source_batch']
        if batch is not None:
            if batch in invalid_batches:
                return False
            if Store.observation_sources_deleted(db, batch):
                invalid_batches.add(batch)
                return False
        return True

    def diagnostic_metadata(self, scope):
        with self.store.session() as db:
            return [dict(row) | {'category': canonical_memory_kind(row['kind'])}
                    for row in db.execute("""SELECT id,scope,status,kind,expires_at FROM memories
                        WHERE scope IN ('global',?) ORDER BY id""", (scope,))]

    def active_for(self, project_scope: str, now: datetime | None = None, *, include_global=True, db=None):
        now = int((now or datetime.now(timezone.utc)).timestamp())
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN')
            # A project-specific value wins over the same global key.
            if include_global and project_scope != 'global':
                rows = db.execute("""SELECT * FROM memories WHERE status='confirmed'
                   AND scope IN ('global',?) AND (expires_at IS NULL OR expires_at>?)
                   ORDER BY (scope='global') DESC, id""", (project_scope, now))
            else:
                rows = db.execute("""SELECT * FROM memories WHERE scope=? AND status='confirmed'
                   AND (expires_at IS NULL OR expires_at>?) ORDER BY id""", (project_scope, now))
            available = {}
            invalid_batches = set()
            reports = {}
            for row in rows:
                if not self.source_current(db, row, reports, invalid_batches):
                    continue
                available[row['id']] = dict(row)
            active = overrides(available.values(), now)
            # 同一 scope + key 的多个 confirmed 值不能靠 dict 的迭代顺序静默覆盖。
            # 正常更正会停用旧值；遗留数据、导入或并发写入产生的歧义全部退出默认召回，
            # 由记忆管理页和冲突诊断显式处理。
            grouped = {}
            for row in available.values():
                if row['id'] in active or (overridden_id(row['key']) is not None
                                           and overridden_id(row['key']) in available):
                    continue
                grouped.setdefault((row['scope'], row['key']), []).append(row)
            ambiguous = {key for key, values in grouped.items() if len(values) > 1}
            current = {}
            for row in available.values():
                if row['id'] in active or (row['scope'], row['key']) in ambiguous:
                    continue
                if overridden_id(row['key']) is not None and overridden_id(row['key']) in available:
                    continue
                # 项目范围覆盖同 key 的 global 值；这是显式 scope 优先级，不是冲突。
                if row['key'] not in current or (current[row['key']]['scope'] == 'global'
                                                 and row['scope'] != 'global'):
                    current[row['key']] = row
            if not include_global or project_scope == 'global':
                return list(current.values())
            local_slots = {preference_slot(row['value']) for row in current.values()
                           if row['scope'] != 'global' and row['key'].startswith('natural_')}
            local_slots.discard(None)
            return [row for row in current.values() if not (local_slots and row['scope'] == 'global'
                    and row['key'].startswith('natural_') and preference_slot(row['value']) in local_slots)]

    def active_conflicts(self, project_scope: str = 'global', now: int | None = None, *, include_global=True, db=None):
        """返回默认召回会排除的同 key 冲突，不返回已删除内容。"""
        now = now or int(datetime.now(timezone.utc).timestamp())
        with (self.store.session() if db is None else nullcontext(db)) as db:
            rows = db.execute("""SELECT * FROM memories WHERE status='confirmed'
                AND scope IN (SELECT value FROM json_each(?))
                AND (expires_at IS NULL OR expires_at>?) ORDER BY id""",
                (json.dumps(['global', project_scope] if include_global and project_scope != 'global'
                            else [project_scope]), now)).fetchall()
            groups = {}
            for row in rows:
                groups.setdefault((row['scope'], row['key']), []).append(dict(row))
            return [dict(scope=scope, key=key, values=values,
                         reason='同一范围存在多个未明确替代的有效值')
                    for (scope, key), values in groups.items() if len(values) > 1]

    def chat_preferences(self, *, db=None, allowed=None):
        items = []
        for row in self.active_for('global', db=db):
            if allowed is not None and row['id'] not in allowed:
                continue
            if (row['kind'] != 'user' or row['source_ticket'] is not None or row['source_batch'] is not None
                    or not row['key'].startswith('natural_')):
                continue
            if pair := chat_preference(row['value']):
                slot, value = pair
                items.append(dict(id=row['id'], scope='global', key=slot, value=f'{slot}：{value}'))
        return items

    def historical_context(self, model, *, db=None):
        """返回已被新版本替代、但仍可核查的个人记忆；只用于明确历史查询。"""
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN')
            broad, _, _ = self._chat_policy(db, model)
            if not broad:
                return []
            rows = []
            # 停用不等于删除：更正后的旧偏好仍可在明确历史查询中出现，
            # 但必须显式标为过去版本，不能重新进入默认召回或当前画像。
            for row in db.execute("""SELECT id,key,value,scope,status,recorded_at,expires_at,
                    replaced_id,source_ticket,source_batch,pinned
                FROM memories
                WHERE scope='global' AND kind IN ('user','feedback','preference')
                  AND status='disabled' AND value!='[已逻辑删除]'
                ORDER BY id"""):
                item = dict(row)
                item['historical'] = True
                item['current_id'] = None
                # 旧版本本身的 ``replaced_id`` 通常为空；替代关系记录在新版本上。
                # 因此必须从子版本反查，而不能用旧版本自己的 replaced_id 作为门槛。
                children = db.execute("""SELECT id FROM memories
                    WHERE replaced_id=? AND scope=? AND key=?
                      AND kind IN ('user','feedback','preference')
                      AND status='confirmed'
                    ORDER BY id DESC LIMIT 1""",
                                      (item['id'], item['scope'], item['key'])).fetchone()
                item['current_id'] = children['id'] if children else None
                rows.append(item)
            return rows

    def main_context(self, model):
        return self.chat_snapshot(model, companion=False)[1]

    def companion_context(self, model):
        return self.chat_snapshot(model, companion=True)[1]

    @staticmethod
    def _chat_policy(db, model):
        settings = dict(db.execute("""SELECT key,value FROM settings WHERE key IN
            ('memory_sharing:main-conversation','companion_preference_grant','chat_grant_revision')"""))
        broad = bool(model) and settings.get('memory_sharing:main-conversation') == model
        revision = settings.get('chat_grant_revision', 'legacy') if broad else None
        if 'companion_preference_grant' not in settings:
            return broad, revision, set()
        try:
            grant = json.loads(settings['companion_preference_grant'])
            if (model and grant['model'] == model and isinstance(grant['selected_only'], bool)
                    and grant['selected_only'] != broad
                    and grant['revision'] == settings['chat_grant_revision'] and grant['revision']
                    and isinstance(grant['ids'], list) and all(type(n) is int for n in grant['ids'])):
                return broad, grant['revision'], set(grant['ids'])
        except (TypeError, KeyError, ValueError):
            pass
        return broad, revision, set()

    def agent_access_projection(self, model):
        """返回三个 Agent 的真实记忆投影摘要，不包含记忆正文。"""
        with self.store.session() as db:
            broad, revision, ids = self._chat_policy(db, model)
            main_rows = ([r for r in self.active_for('global', db=db)
                          if canonical_memory_kind(r['kind']) in {'user', 'feedback'}]
                         if broad else [])
            companion_rows = self.chat_preferences(db=db, allowed=ids) if ids else []
        return {
            'revision': revision,
            'agents': {
                'main': {'mode': 'authorized_global_projection', 'can_read': bool(broad),
                         'memory_ids': [r['id'] for r in main_rows],
                         'summary': '读取已授权且与当前请求相关的全局个人偏好；不读取 Companion 私聊原文'},
                'companion': {'mode': 'shared_preferences_only', 'can_read': bool(companion_rows),
                              'memory_ids': [r['id'] for r in companion_rows],
                              'summary': '只读取用户明确共享的通用互动偏好；不读取工作记忆和 Main 原文'},
                'worker': {'mode': 'task_snapshot_only', 'can_read': False, 'memory_ids': [],
                           'summary': '不直接读取全局个人记忆，只接收任务授权的工作/偏好快照'},
            },
            'global_controls': ['主动聊天开关', '免打扰设置', '跨入口共享授权'],
        }

    def chat_policy(self, model):
        with self.store.session() as db:
            broad, _, ids = self._chat_policy(db, model)
            return dict(enabled=broad or bool(ids), selected_only=not broad and bool(ids))

    def chat_snapshot(self, model, *, companion, db=None):
        """同一快照读取授权版本和偏好，旧的全局授权仅适用于 Main。"""
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN')
            broad, revision, ids = self._chat_policy(db, model)
            if broad and not companion:
                return revision, [r for r in self.active_for('global', db=db)
                                  if canonical_memory_kind(r['kind']) in {'user', 'feedback'}]
            return revision, self.chat_preferences(db=db, allowed=ids) if ids else []

    def shared_context(self, model, binding, session_id):
        if (not session_id or not binding or not binding['active'] or binding['main_session_id'] != session_id
                or binding['memory_identity'] != model or binding['memory_mode'] not in ('combined', 'channel')):
            return []
        include_global = binding['memory_mode'] == 'combined'
        rows = self.active_for('channel:wechat', include_global=include_global)
        return [row for row in rows if canonical_memory_kind(row['kind']) in {'user', 'feedback'}]

    def _check_suggestion(self, db, row):
        require_fresh_ticket(db, row['scope'], row['value'], row['source_ticket'], memory_id=row['id'])
        ensure_memory_safe(row['key'], row['value'])
        if row['expires_at'] is not None and row['expires_at'] <= datetime.now(timezone.utc).timestamp():
            raise StateConflict('这条建议已经过期。')
        if row['key'].startswith('learned_'):
            if not self.source_current(db, row, {}, set()):
                raise StateConflict('依据已变化，请重新查看记忆建议。')
            return
        if row['source_batch'] is not None:
            self.store.require_observation_sources(row['source_batch'], db=db)
        if row['source_ticket'] is not None:
            if not self._ticket_valid(db, row['source_ticket']):
                raise StateConflict('原任务的验收或反馈已变化，请重新核对。')
        elif row['source_batch'] is None:
            raise StateConflict('无法确认这条建议的来源。')

    @staticmethod
    def _ticket_valid(db, number):
        return db.execute("""SELECT 1 FROM tickets WHERE id=? AND
            (status='accepted' OR (status='returned' AND length(feedback)>0))""", (number,)).fetchone() is not None

    def _valid_suggestions(self, db, scopes, before=None):
        query = """SELECT * FROM memories WHERE status='candidate'
                   AND scope IN (SELECT value FROM json_each(?))"""
        args = [json.dumps(list(scopes))]
        if before is not None:
            query += ' AND id<?'
            args.append(before)
        for row in db.execute(query + ' ORDER BY id DESC', args):
            try:
                self._check_suggestion(db, row)
            except StateConflict:
                continue
            yield row

    def suggestion_count(self, scopes):
        with self.store.session() as db:
            db.execute('BEGIN')
            return sum(1 for _ in self._valid_suggestions(db, scopes))

    def suggestion_page(self, labels, *, before=None):
        with self.store.session() as db:
            db.execute('BEGIN')
            items = []
            for row in self._valid_suggestions(db, labels, before):
                if len(items) == 20:
                    return {'items': items, 'next_before': items[-1]['id']}
                item = {key: row[key] for key in ('id', 'value', 'source_ticket', 'source_batch', 'expires_at')}
                if row['key'].startswith('learned_'):
                    from .learning import evidence, origin
                    item.update(origin(db, evidence(db, row['id'])))
                if labels[row['scope']]:
                    item['label'] = labels[row['scope']]
                items.append(item)
            return {'items': items}

    def suggestions(self, scope):
        return self.suggestion_page({scope: None})['items']

    def confirm(self, memory_id: int):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
            if row is None:
                raise KeyError(memory_id)
            if row['status'] != 'candidate':
                raise StateConflict('这条建议已经处理过了。可以说“查看个人记忆”核对最新状态。')
            self._check_suggestion(db, row)
            if db.execute("SELECT 1 FROM memories WHERE status='confirmed' AND scope=? AND key=?",
                          (row['scope'], row['key'])).fetchone():
                raise StateConflict('A confirmed value exists; correct or disable it explicitly')
            if row['key'].startswith('learned_'):
                from .learning import conflict
                if conflict(db, row['scope'], row['value']):
                    raise StateConflict('已有相关偏好，请先核对后再修改。')
                db.execute("UPDATE memories SET expires_at=NULL WHERE id=?", (memory_id,))
                db.execute("UPDATE learned_preferences SET decided=strftime('%s','now'),reason='confirm' WHERE memory_id=?", (memory_id,))
            db.execute("UPDATE memories SET status='confirmed' WHERE id=?", (memory_id,))
            self._record_confirmation(db, memory_id, MemoryValue(
                key=row['key'], text=row['value'], scope=row['scope'], kind=row['kind'],
                pinned=bool(row['pinned']) if 'pinned' in row.keys() else False))

    def correct(self, memory_id: int, value: MemoryValue):
        with self.store.session() as db:
            row = db.execute("""UPDATE memories SET status='disabled' WHERE id=? AND status='confirmed'
                RETURNING key,scope,source_ticket,source_batch,pinned""", (memory_id,)).fetchone()
            if row is None:
                raise StateConflict('Only a confirmed memory can be corrected')
            if (value.key, value.scope) != (row['key'], row['scope']):
                raise StateConflict('A correction must preserve the key and scope')
            retire(db, memory_id)
            if 'pinned' in row.keys() and not value.pinned:
                value = value.model_copy(update={'pinned': bool(row['pinned'])})
            updated = self.insert(db, value, 'confirmed', row['source_ticket'], replaced_id=memory_id,
                                  source_batch=row['source_batch'])
            self._record_confirmation(db, updated, value)
            if value.key.startswith('learned_'):
                db.execute('''INSERT INTO learned_preferences SELECT ?,scope,slot,setting,evidence,decided,'correct'
                              FROM learned_preferences WHERE memory_id=?''', (updated, memory_id))
            return updated

    def delete(self, memory_id: int):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            retire(db, memory_id)
            changed = db.execute("""UPDATE memories
                SET status='deleted', value='[已逻辑删除]'
                WHERE id=? AND status IN ('candidate','confirmed','disabled')""",
                (memory_id,)).rowcount
            if not changed:
                raise StateConflict('没有可逻辑删除的记忆')

    def purge(self, memory_id: int, confirmation: str):
        expected = f'DELETE MEMORY {memory_id}'
        if confirmation != expected:
            raise StateConflict(f'物理删除需要输入：{expected}')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,key,scope,status FROM memories WHERE id=?', (memory_id,)).fetchone()
            if row is None:
                raise KeyError(memory_id)
            dependency_count = 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_memory_dependencies'").fetchone():
                dependency_count = db.execute('SELECT COUNT(*) FROM skill_memory_dependencies WHERE memory=?', (memory_id,)).fetchone()[0]
            replacement_count = db.execute('SELECT COUNT(*) FROM memories WHERE replaced_id=?', (memory_id,)).fetchone()[0]
            if dependency_count or replacement_count:
                raise StateConflict(f'无法物理删除：仍有 {dependency_count} 个 Skill 依赖和 {replacement_count} 条替代历史')
            retire(db, memory_id)
            db.execute('''INSERT INTO memory_deletion_audit(memory_id,key_digest,scope_digest,dependency_count)
                          VALUES (?,?,?,?)''', (memory_id, sha256(row['key'].encode()).hexdigest(),
                                                  sha256(row['scope'].encode()).hexdigest(), dependency_count))
            db.execute('DELETE FROM memory_evidence WHERE memory_id=?', (memory_id,))
            db.execute('DELETE FROM memories WHERE id=?', (memory_id,))
            return {'id': memory_id, 'deleted': True, 'mode': 'physical', 'dependency_count': dependency_count,
                    'status_before': row['status'], 'impact': {
                        'memory_record': '正文已从 memories 删除',
                        'tickets_wiki_evaluations': '不修改既有工单、Wiki 或评测记录',
                        'skill_dependencies': '已检查；存在依赖时不会删除',
                        'backups': '不清理既有备份副本',
                        'external_model_data': '无法收回已经发送给外部模型的数据',
                    }}

    def dismiss_suggestion(self, memory_id: int):
        with self.store.session() as db:
            if not db.execute("UPDATE memories SET status='disabled' WHERE id=? AND status='candidate'",
                              (memory_id,)).rowcount:
                raise StateConflict('这条建议已经处理过了。没有修改记忆，可以说“查看个人记忆”核对最新状态。')

            if db.execute("SELECT 1 FROM memories WHERE id=? AND key GLOB 'learned_*'", (memory_id,)).fetchone():
                db.execute("UPDATE learned_preferences SET decided=strftime('%s','now'),reason='dismiss' WHERE memory_id=?", (memory_id,))

    def disable(self, memory_id: int, *, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT status FROM memories WHERE id=? AND status IN ('candidate','confirmed')",
                             (memory_id,)).fetchone()
            if row is None:
                raise StateConflict('No active or candidate memory to disable')
            # 停用不是删除：保留可审计的旧版本，但和删除一样立即
            # 写入来源排除，防止历史原文、摘要或在途 Dreaming 重新注入。
            retire(db, memory_id)
            db.execute("UPDATE memories SET status='disabled' WHERE id=?", (memory_id,))
