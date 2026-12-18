"""按项目和当前模型授权选择记忆，并解释原任务的冻结快照。"""

from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from secrets import token_hex
from sqlite3 import OperationalError

from ..persistence.database import StateConflict
from ..personalization.retrieval import search_terms
from ..personalization.profile import context_subject


logger = logging.getLogger(__name__)


class ProjectMemory:
    def __init__(self, memory):
        self.memory = memory

    def sharing_policy(self, inbox, digest, identity, configuration, *, enabled=None, expected=None,
                       setup=False, consent=False, daily_limit=None):
        """项目对话独立授权。显式关闭优先于收件箱共享，授权绑定模型配置与执行授权轮次。"""
        key = self.memory.project_sharing_prefix(inbox) + digest
        store = self.memory.store
        with store.session() as db:
            db.execute('BEGIN IMMEDIATE' if enabled is not None else 'BEGIN')
            epoch = store.authorization_epoch(inbox, identity, db=db)
            initial = None
            if setup and epoch is None:
                source = db.execute('SELECT epoch FROM inbox_policies WHERE source=? AND model IS NULL '
                                    "AND paused=0 AND workflow='research'", (str(inbox),)).fetchone()
                if source:
                    initial = dict(source=str(inbox), epoch=source[0], limit=store.daily_budget(db)['limit'])
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            inherited = db.execute('SELECT 1 FROM settings WHERE key=? AND value=?',
                                   ('memory_sharing:' + str(inbox), identity)).fetchone() is not None
            def grant_for(number):
                return sha256(json.dumps([key, identity, configuration, number]).encode()).hexdigest()

            grant = grant_for(epoch)
            saved = row[0] if row else None
            def revision_for(value):
                return sha256(json.dumps([grant, value, inherited, initial]).encode()).hexdigest()
            shared = epoch is not None and (saved.partition(':')[0] == grant if row else inherited)
            if enabled is not None:
                if expected != revision_for(saved):
                    raise StateConflict('模型或共享设置已变化，请重新查看项目记忆共享。')
                if consent:
                    if not enabled or not initial or inherited:
                        raise StateConflict('来源授权已变化，请重新查看项目记忆共享。')
                    if initial['limit'] is None:
                        if type(daily_limit) is not int or not 1 <= daily_limit <= 2**63 - 1:
                            raise StateConflict('请设置每日自动调用上限。')
                        db.execute("INSERT INTO settings VALUES ('auto_daily_limit',?)", (str(daily_limit),))
                    elif daily_limit is not None:
                        raise StateConflict('已有每日调用上限，不会覆盖。')
                    db.execute('UPDATE inbox_policies SET model=?,intake_enabled=0,epoch=epoch+1 WHERE source=?',
                               (identity, str(inbox)))
                    epoch = store.authorization_epoch(inbox, identity, db=db)
                    grant = grant_for(epoch)
                    initial = None
                if enabled and epoch is None:
                    raise StateConflict('模型或共享设置已变化，请重新查看项目记忆共享。')
                saved = (grant if enabled else 'off') + ':' + token_hex(16)
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, saved))
                shared = enabled
            return dict(model=identity, setup=initial, authorized=epoch is not None, enabled=shared, revision=revision_for(saved))

    def context(self, inbox, project_digest, identity, packet=None, *, preferences_only=False,
                presentation_only=False, configuration=None):
        if not project_digest:
            return []
        if presentation_only:
            if not self.sharing_policy(inbox, project_digest, identity, configuration)['enabled']:
                return []
        elif not self.memory.store.auto_enabled(inbox, identity) or not self.memory.sharing(inbox, identity):
            return []
        scope = self.memory.project_scope(inbox, project_digest)
        try:
            rows = self.memory.active_for(scope, include_global=False)
        except OperationalError:
            if preferences_only:
                raise
            if packet is None:
                logger.warning('冻结的项目记忆读取失败，无法复核当前快照')
            else:
                logger.warning('项目记忆读取失败，新任务使用空记忆快照')
            return []
        if packet is not None:
            query = packet.casefold()
            rows = [row for row in rows if not (subject := context_subject(row['value'])[1])
                    or subject.casefold() in query]
        if preferences_only or presentation_only:
            return [row for row in rows if row['kind'] in {'user', 'feedback', 'preference'}]
        if packet is None:
            # Rechecks validate the frozen IDs against current authorization; they do not re-rank by a new query.
            return rows
        stable = [row for row in rows if row.get('category', row['kind']) in {'user', 'feedback', 'preference'}]
        terms = search_terms(packet[:2000])
        ranked = []
        for row in rows:
            if row.get('category', row['kind']) not in {'project', 'reference'}:
                continue
            overlap = terms & search_terms(f"{row['key']} {row['value']}")
            if overlap:
                ranked.append((-len(overlap), row['id'], row))
        stable.sort(key=lambda row: row['id'])
        ranked.sort(key=lambda item: (item[0], item[1]))
        return stable + [row for _, _, row in ranked[:max(0, 5 - len(stable))]]

    def diagnostics(self, task, inbox, identity):
        frozen_ids = json.loads(task.get('preference_ids') or '[]')
        source = task.get('observation_scope') or str(inbox)
        scope = self.memory.project_scope(source, task.get('project_digest'))
        original = task.get('project_preference_source')
        if original is not None and original != source:
            shared = False
        elif task.get('project_digest') and (original is not None or task.get('skill_scope') in (None, 'installed')):
            configuration = (task.get('model_selection') or {}).get('configuration')
            shared = self.sharing_policy(source, task['project_digest'], identity, configuration)['enabled']
        else:
            shared = self.memory.sharing(source, identity)
        authorized = self.memory.store.auto_enabled(source, identity)
        now = int(datetime.now(timezone.utc).timestamp())
        eligible, filtered = [], []
        rows = self.memory.diagnostic_metadata(scope)
        frozen = set(frozen_ids)
        current = set()
        if frozen and shared and authorized and task.get('project_digest') and task.get('observation_scope'):
            current = {row['id'] for row in self.memory.active_for(scope, include_global=False)}
        for row in rows:
            if row['scope'] != scope:
                reason = '不属于当前任务项目偏好范围'
            elif not task.get('project_digest') or not task.get('observation_scope'):
                reason = '任务未绑定项目偏好范围'
            elif row['status'] == 'deleted':
                reason = '记忆已逻辑删除'
            elif row['status'] != 'confirmed':
                reason = '状态不是已确认'
            elif row['expires_at'] is not None and row['expires_at'] <= now:
                reason = '已过期'
            elif row['category'] not in {'user', 'feedback', 'project', 'reference'}:
                reason = '类别不属于任务上下文'
            elif row['id'] not in frozen:
                reason = '不在任务启动快照中'
            elif not authorized:
                reason = '当前来源模型未获执行授权'
            elif not shared:
                reason = '当前模型未获共享授权'
            elif row['id'] not in current:
                reason = '来源或适用条件已变化，暂不使用'
            else:
                eligible.append(row['id'])
                continue
            filtered.append({'id': row['id'], 'reason': reason})
        present = {row['id'] for row in rows}
        filtered.extend({'id': number, 'reason': '冻结记录已不存在或不在当前范围中'}
                        for number in frozen_ids if number not in present)
        return {'scope': scope, 'sharing': shared, 'source_authorized': authorized,
                'frozen_ids': frozen_ids, 'currently_eligible_ids': eligible, 'filtered': filtered,
                'memory_tokens': task.get('memory_token_estimate'),
                'memory_token_status': ('estimated' if task.get('memory_token_estimate') is not None else 'unknown'),
                'memory_chars_used': task.get('memory_chars_used'),
                'context_chars_used': task.get('context_chars_used'),
                'context_chars_limit': task.get('context_chars_limit'),
                'note': ('这是当前状态复核，不是历史派发证明；记忆 Token 为本地估算，供应商实际 Token 单独记录。'
                         if task.get('memory_token_estimate') is not None else
                         '这是当前状态复核，不是历史派发证明；记忆专属 Token 尚无可用估算。')}
