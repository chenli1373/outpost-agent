"""桌面总会话的空闲整理控制：模型提议，原会话下一条用户消息确认。"""
import json

from . import desktop_approval as approval
from ..persistence.database import StateConflict
from ..persistence.repositories import work_dreams as dreams


# 确认短语由服务端给出，不能接受模型生成的批准字段或泛指的“可以”。
_LABELS = {
    'dream_on': '开启空闲整理', 'dream_off': '关闭空闲整理',
    'dream_private': '禁止学习本会话', 'dream_resume': '恢复本会话学习',
    'dream_retry': '重新整理工作摘要', 'dream_undo': '撤销上次整理',
}
CONTROLS = tuple('conversation.' + key for key in ('dream_status', 'dream_history', *_LABELS))
_CONFIRM = {'确认' + label: key for key, label in _LABELS.items()}


def confirmation(prompt):
    return _CONFIRM.get(prompt.strip().rstrip('。！!'))


def _revision(db, owner, identity, action, state):
    # 不把工作正文、模型配置或历史消息拷贝进授权记录。
    policy = db.execute('SELECT identity,idle FROM main_dream_policy WHERE owner=?', (owner,)).fetchone()
    session = db.execute('SELECT model_selection FROM main_conversation_sessions WHERE id=?', (owner,)).fetchone()
    sources = list(map(tuple, db.execute('SELECT origin,through FROM main_work_sources WHERE owner=? ORDER BY origin', (owner,))))
    queue = list(map(tuple, db.execute('''SELECT i.number,i.state,i.revision,q.stamp FROM main_work_items i
        LEFT JOIN main_dream_queue q USING(owner,number) WHERE i.owner=? ORDER BY i.number''', (owner,))))
    return approval.digest(json.dumps([owner, identity, action, session[0], tuple(policy) if policy else None,
                               state['private'], state['source_private'], state['budget']['limit'], sources, queue]))


def _preview(action, state):
    if action == 'dream_on':
        if state['private'] or state['source_private']:
            return '这段对话或接续来源已禁止学习，无法开启空闲整理。', False
        if state['matches']:
            return '当前会话已开启空闲整理，原进度不变。', False
        budget = state['background']
        text = (f"空闲 5 分钟后，会将本会话及接续会话中的工作文字分批发送给 {state['model']} 整理，"
                '包括已有记录和归档工作。切换会话后仍会整理，不附带图片、文件或工具权限。'
                f"每批使用一次共享自动额度，按当前设置每天最多整理 {budget['limit']} 次。")
        if not budget['remaining']:
            text += '目前没有可用整理额度，开启后只排队，不会自动增加额度。'
        if state['enabled']:
            text += '重新绑定模型会清除旧模型生成的摘要。'
        return text, True
    if action == 'dream_off':
        if not state['enabled']:
            return '当前会话的空闲整理已关闭。', False
        return '停止本会话的空闲整理，清除后台摘要和待整理进度。原聊天、任务和已保存偏好保留。', True
    if action == 'dream_private':
        if state['private']:
            return '当前会话已禁止学习。', False
        return '停止从本会话及接续它的会话归纳做法并清除相关后台摘要。原聊天和单独保存的偏好保留。', True
    if action == 'dream_resume':
        if state['source_private']:
            return '接续来源仍禁止学习，请先在原会话恢复学习。', False
        if not state['private']:
            return '本会话没有禁止学习。', False
        return '允许从本会话归纳重复做法，不会同时开启空闲整理。', True
    if not state['matches']:
        return '当前模型尚未获准整理本会话。', False
    if not state['activity']['works']:
        return '当前会话还没有关联的工作。', False
    if not state['target']:
        return '当前会话有多项工作，请先选择要操作的话题。', False
    title = state['target']['title']
    if state['target']['status'] == 'running':
        return f'「{title}」正在整理，请稍后再试。', False
    if action == 'dream_undo' and not state['snapshot']:
        return '当前工作没有可撤销的后台摘要。', False
    if action == 'dream_undo':
        return f"撤销「{title}」的第 {state['snapshot']['version']} 版摘要，保留原始记录。", True
    return f'重新整理「{title}」会占用自动额度。上次请求若已发出但结果未知，重试可能再次计费。', True


def save_reply(records, action, model, identity, origin, db, owner, receipt):
    """与回复同事务保存展示内容及授权依据，模型输出不能代替该记录。"""
    request, _ = approval.pair(db, owner, origin=origin, receipt=receipt)
    # 输入时焦点关联仅用于理解指代。设置请求不属于业务原文，也不能重新激活已暂停的工作。
    db.execute('DELETE FROM main_work_members WHERE message=?', (origin,))
    required = False
    if action == 'dream_status':
        from .work_dreams import describe_status
        text = describe_status(records, model, identity, db=db)
    else:
        state = dreams.manage(records, 'dream_status', model, identity, None, db=db)
        if action == 'dream_history':
            text = _history(records, state, db)
        else:
            text, required = _preview(action, state)
    if required:
        text = approval.offer(records, db, owner, 'dream', action, request, receipt, text, _LABELS[action],
                              _revision(db, owner, identity, action, state))
    records.local_control_pair(db, origin, receipt, request['content'], text)


def confirm(records, owner, action, model, identity, prompt):
    with records.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        records.require_main_session(owner, db=db)
        if records._current(db) != owner or confirmation(prompt) != action:
            raise StateConflict('请在原总会话确认。')
        state = dreams.manage(records, 'dream_status', model, identity, None, db=db)
        try:
            approval.consume(records, db, owner, 'dream', action,
                             revision=_revision(db, owner, identity, action, state))
        except StateConflict:
            text = '确认已过期、已处理或操作范围有变化，未执行。请重新提出要求。'
        else:
            result = dreams.manage(records, action, model, identity, state['confirmation'], db=db)
            text = {'dream_on': '本会话已开启空闲整理。', 'dream_off': '本会话已关闭空闲整理，后台摘要已清除。',
                    'dream_private': '已禁止本会话及接续它的会话学习，相关后台摘要已清除。',
                    'dream_resume': '已恢复本会话学习，空闲整理仍未开启。',
                    'dream_retry': '已排队，等待空闲和可用额度。', 'dream_undo': '已撤销上次整理，原聊天保留。'}[action]
            if action == 'dream_on' and not result['background']['remaining']:
                text += '目前没有可用的整理额度，不会自动增加额度。'
        return records.record_control_history(prompt, text, session_id=owner, db=db)


def _history(records, state, db):
    if not state['matches'] or state['private'] or state['source_private']:
        return '当前模型尚未获准整理本会话。'
    if not state['target'] and state['activity']['works']:
        return '当前会话有多项工作，请先选择要比较的话题。'
    versions = dreams.history(records, db=db)
    current = versions['current']
    if not current:
        return '当前工作还没有后台摘要。'
    if not versions['previous']:
        return f"当前工作是第 {current['version']} 版摘要，包含 {len(current['facts'])} 条记录，暂无上一版可比较。"
    lines = [f"第 {versions['previous']['version']} 版 → 第 {current['version']} 版"]
    for key, label in (('added', '新增'), ('removed', '移出摘要')):
        if versions[key]:
            lines.append(f"{label} {len(versions[key])} 条：" + '、'.join(dict.fromkeys(f['section'] for f in versions[key])))
    return '\n'.join(lines) if len(lines) > 1 else lines[0] + '，摘要内容没有变化。'
