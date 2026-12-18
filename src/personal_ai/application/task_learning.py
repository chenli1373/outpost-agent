"""当前稿意见、项目偏好和 Skill 修订各有明确入口，互不自动升级。"""

from hashlib import sha256

from ..persistence.database import StateConflict
from ..personalization.learning import record
from ..personalization.memory import Memory, MemoryValue
from ..personalization.privacy import ensure_memory_safe


class TaskLearning:
    def __init__(self, runtime):
        self.runtime = runtime

    def notes(self, task_id, artifact_id):
        with self.runtime.store.session() as db:
            db.execute('BEGIN')
            source = self.runtime.feedback_source(db, task_id, artifact_id)
            return source | {'notes': self.runtime.artifact_notes(db, artifact_id)}

    def comment(self, task_id, artifact_id, text, choices=()):
        ensure_memory_safe('comment', text)
        with self.runtime.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            source = self.runtime.feedback_source(db, task_id, artifact_id)
            number = self.runtime.add_artifact_note(db, artifact_id, text)
            if not db.execute("""SELECT 1 FROM runtime_events WHERE task_id=? AND type='artifact_feedback'
                        AND json_extract(detail,'$.note_id')=?""", (task_id, number)).fetchone():
                task = self.runtime.task(task_id, db=db)
                self.runtime._event(db, task_id, source['session_id'], 'artifact_feedback', {
                    'space': 'work', 'scope': 'task', 'project_id': task['project_digest'],
                    'artifact_id': artifact_id, 'version': source['artifact_version'], 'note_id': number})
            location = self.runtime.feedback_scope(db, task_id)
            scope = Memory.project_scope(*location) if location else ''
            outcome = record(db, scope, number, text, choices)
            return source | {'note_id': number, 'improvement': outcome, 'project_available': bool(scope)}

    def prefer(self, memory, task_id, artifact_id, key, text):
        if memory.store.path != self.runtime.store.path:
            raise StateConflict('项目记忆与任务不在同一个运行库')
        with self.runtime.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            source = self.runtime.feedback_source(db, task_id, artifact_id)
            scope = self.runtime.feedback_scope(db, task_id)
            if not scope:
                raise StateConflict('此任务没有可用的项目记忆范围，未写入全局记忆')
            value = MemoryValue(scope=Memory.project_scope(*scope), key=key, text=text, kind='preference')
            number = memory.remember(value, db=db)
            self.runtime.link_preference(db, source, number)
            return source | {'memory_id': number}

    def weekly_source(self, task_id, artifact_id, inbox, project_key):
        return self.revision_source(task_id, artifact_id, inbox, project_key, 'weekly')

    def revision_source(self, task_id, artifact_id, inbox, project_key, scope):
        """冻结原稿与原执行尝试，修订流程继续独立核对评测和发布条件。"""
        with self.runtime.store.session() as db:
            db.execute('BEGIN')
            task = self.runtime.task(task_id, db=db)
            if (task['status'] != 'completed' or task['project_digest'] != sha256(project_key.encode()).hexdigest()
                    or task['skill_scope'] != scope or task.get('session_deleted_at')):
                raise StateConflict('请选择同一项目下已完成的对应任务')
            if task['observation_scope'] not in (None, str(inbox)):
                raise StateConflict('只能关联当前来源下的任务回复')
            if artifact_id is None:
                return task['model_selection'], None
            if not task['observation_scope']:
                raise StateConflict('只能关联当前来源下的任务回复')
            source = self.runtime.feedback_source(db, task_id, artifact_id)
            artifact = self.runtime.read_artifact(task_id, artifact_id)
            if (artifact['id'] != artifact_id or artifact['version'] != source['artifact_version']
                    or any(artifact[k] != source[k] for k in ('task_id', 'session_id', 'attempt_id', 'kind'))):
                raise StateConflict('当前成果与修订来源不匹配，请重新核对版本')
            content = artifact['content']
            origin = source | {'content': content, 'goal_sha256': sha256(task['goal'].encode()).hexdigest(),
                               'content_sha256': sha256(content.encode()).hexdigest()}
            return task['model_selection'], origin
