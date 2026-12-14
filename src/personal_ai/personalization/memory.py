import json
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from ..domain.preference import overridden_id, overrides, preference_slot
from ..persistence.database import StateConflict, Store
from .privacy import ensure_memory_safe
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


class Memory:
    def __init__(self, store: Store):
        self.store = store
        with store.session() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY,
                    key TEXT NOT NULL, value TEXT NOT NULL,
                    scope TEXT NOT NULL, kind TEXT NOT NULL,
                    expires_at INTEGER, status TEXT NOT NULL,
                    source_ticket INTEGER REFERENCES tickets(id),
                    replaced_id INTEGER REFERENCES memories(id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_memory_key
                ON memories(scope, key) WHERE status='confirmed';
                CREATE UNIQUE INDEX IF NOT EXISTS ticket_memory_candidate_undeleted
                ON memories(source_ticket, scope, key, value)
                WHERE source_ticket IS NOT NULL AND replaced_id IS NULL AND status!='deleted';
                CREATE INDEX IF NOT EXISTS memory_by_scope ON memories(scope,status,id);
                CREATE INDEX IF NOT EXISTS memory_by_parent ON memories(replaced_id);
                CREATE TRIGGER IF NOT EXISTS end_memory_override AFTER UPDATE OF status ON memories
                WHEN OLD.status='confirmed' AND NEW.status!='confirmed'
                BEGIN
                    UPDATE memories SET status='disabled' WHERE scope=OLD.scope AND status='confirmed'
                        AND key='natural_override_'||OLD.id;
                END;
                DROP INDEX IF EXISTS ticket_memory_candidate;
                CREATE TABLE IF NOT EXISTS memory_deletion_audit (
                    id INTEGER PRIMARY KEY,
                    memory_id INTEGER NOT NULL,
                    key_digest TEXT NOT NULL,
                    scope_digest TEXT NOT NULL,
                    dependency_count INTEGER NOT NULL,
                    deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            if {'source_batch', 'recorded_at'} <= {c['name'] for c in db.execute('PRAGMA table_info(memories)')}:
                return
            db.execute('BEGIN IMMEDIATE')
            columns = {column['name'] for column in db.execute('PRAGMA table_info(memories)')}
            if 'source_batch' not in columns:
                db.execute('ALTER TABLE memories ADD COLUMN source_batch INTEGER REFERENCES skill_observation_batches(id)')
            if 'recorded_at' not in columns:
                # 旧版没有记录时间，保留未知，不能用升级时间代替。
                db.execute('ALTER TABLE memories ADD COLUMN recorded_at INTEGER')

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
        )""").fetchone()[0]
        recorded_at = int(datetime.now(timezone.utc).timestamp())
        return db.execute("""INSERT INTO memories(id,key,value,scope,kind,expires_at,status,source_ticket,replaced_id,source_batch,recorded_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (next_id, value.key, value.text, value.scope, canonical_memory_kind(value.kind), expiry,
                                             status, source_ticket, replaced_id, source_batch, recorded_at)).lastrowid

    def propose(self, value: MemoryValue, source_ticket: int):
        with self.store.session() as db:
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
            return self.insert(db, value, 'confirmed', None, replaced_id=existing['id'] if existing else None)

    def sharing(self, source, model):
        with self.store.session() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', ('memory_sharing:' + str(source),)).fetchone()
            return row is not None and row[0] == model

    def set_sharing(self, source, model, enabled):
        with self.store.session() as db:
            key = 'memory_sharing:' + str(source)
            if enabled:
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, model))
            else:
                db.execute('DELETE FROM settings WHERE key=?', (key,))

    def list(self, *, scope=None, status=None):
        conditions, params = [], []
        for column, value in (('scope', scope), ('status', status)):
            if value is not None:
                conditions.append(column + '=?')
                params.append(value)
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        with self.store.session() as db:
            return [dict(row) | {'category': canonical_memory_kind(row['kind']),
                                'source': ('observation' if row['source_batch'] is not None else
                                             'user' if row['source_ticket'] is None else 'ticket')}
                    for row in db.execute('SELECT * FROM memories' + where + ' ORDER BY id', params)]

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
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_memory_recall'").fetchone():
                return items
            stats = {row['id']: row for row in db.execute("""SELECT ids.value AS id,
                count(*) AS sent, max(m.created_at) AS latest
                FROM daily_memory_recall r JOIN daily_chat_messages m ON m.id=r.message,
                     json_each(r.memory_ids) ids
                WHERE json_extract(r.diagnostics, '$.channel') IS NOT 'wechat'
                  AND ids.value IN (SELECT value FROM json_each(?)) GROUP BY ids.value""",
                (json.dumps([item['id'] for item in items]),))}
            for item in items:
                row = stats.get(item['id'])
                item.update(sent=row['sent'] if row else 0, last_sent=row['latest'] if row else None)
            return items

    def personal_removal(self, memory_id, *, confirmation=None, all_versions=False):
        """Preview the exact local revisions and recheck them under the write lock."""
        with self.store.session() as db:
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

    def active_for(self, project_scope: str, now: datetime | None = None, *, include_global=True):
        now = int((now or datetime.now(timezone.utc)).timestamp())
        with self.store.session() as db:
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
            for row in rows:
                batch = row['source_batch']
                if batch is not None:
                    if batch in invalid_batches:
                        continue
                    if self.store.observation_sources_deleted(db, batch):
                        invalid_batches.add(batch)
                        continue
                available[row['id']] = dict(row)
            active = overrides(available.values(), now)
            current = {row['key']: row for row in available.values() if row['id'] not in active
                       and (overridden_id(row['key']) is None or overridden_id(row['key']) in available)}
            if not include_global or project_scope == 'global':
                return list(current.values())
            local_slots = {preference_slot(row['value']) for row in current.values()
                           if row['scope'] != 'global' and row['key'].startswith('natural_')}
            local_slots.discard(None)
            return [row for row in current.values() if not (local_slots and row['scope'] == 'global'
                    and row['key'].startswith('natural_') and preference_slot(row['value']) in local_slots)]

    def daily_context(self, model):
        if not self.sharing('daily-chat', model):
            return []
        return [row for row in self.active_for('global')
                if canonical_memory_kind(row['kind']) in {'user', 'feedback'}]

    def shared_context(self, model, binding, session_id):
        if (not session_id or not binding or not binding['active'] or binding['daily_session_id'] != session_id
                or binding['memory_identity'] != model or binding['memory_mode'] not in ('combined', 'channel')):
            return []
        include_global = binding['memory_mode'] == 'combined'
        rows = self.active_for('channel:wechat', include_global=include_global)
        return [row for row in rows if canonical_memory_kind(row['kind']) in {'user', 'feedback'}]

    def confirm(self, memory_id: int):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
            if row is None:
                raise KeyError(memory_id)
            if row['status'] != 'candidate':
                raise StateConflict('Only candidate memories can be confirmed')
            ensure_memory_safe(row['key'], row['value'])
            if row['source_batch'] is not None:
                self.store.require_observation_sources(row['source_batch'], db=db)
            if db.execute("SELECT 1 FROM memories WHERE status='confirmed' AND scope=? AND key=?",
                          (row['scope'], row['key'])).fetchone():
                raise StateConflict('A confirmed value exists; correct or disable it explicitly')
            db.execute("UPDATE memories SET status='confirmed' WHERE id=?", (memory_id,))

    def correct(self, memory_id: int, value: MemoryValue):
        with self.store.session() as db:
            row = db.execute("""UPDATE memories SET status='disabled' WHERE id=? AND status='confirmed'
                RETURNING key,scope,source_ticket,source_batch""", (memory_id,)).fetchone()
            if row is None:
                raise StateConflict('Only a confirmed memory can be corrected')
            if (value.key, value.scope) != (row['key'], row['scope']):
                raise StateConflict('A correction must preserve the key and scope')
            return self.insert(db, value, 'confirmed', row['source_ticket'], replaced_id=memory_id,
                               source_batch=row['source_batch'])

    def delete(self, memory_id: int):
        with self.store.session() as db:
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
            db.execute('''INSERT INTO memory_deletion_audit(memory_id,key_digest,scope_digest,dependency_count)
                          VALUES (?,?,?,?)''', (memory_id, sha256(row['key'].encode()).hexdigest(),
                                                  sha256(row['scope'].encode()).hexdigest(), dependency_count))
            db.execute('DELETE FROM memories WHERE id=?', (memory_id,))
            return {'id': memory_id, 'deleted': True, 'mode': 'physical', 'dependency_count': dependency_count,
                    'status_before': row['status'], 'impact': {
                        'memory_record': '正文已从 memories 删除',
                        'tickets_wiki_evaluations': '不修改既有工单、Wiki 或评测记录',
                        'skill_dependencies': '已检查；存在依赖时不会删除',
                        'backups': '不清理既有备份副本',
                        'external_model_data': '无法收回已经发送给外部模型的数据',
                    }}

    def disable(self, memory_id: int):
        with self.store.session() as db:
            if not db.execute("UPDATE memories SET status='disabled' WHERE id=? AND status IN ('candidate','confirmed')",
                              (memory_id,)).rowcount:
                raise StateConflict('No active or candidate memory to disable')
