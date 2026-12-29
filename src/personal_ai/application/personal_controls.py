"""桌面个人记忆操作。控制提案只定位本轮原文，不授予写入或跨会话共享权限。"""
import json
import re

from . import desktop_approval as approval
from .conversation_hardening import ConversationLedger
from .memory_dialogue import personal_targets, preference_correction, remember_request, validate_memory_quote
from ..domain.preference import chat_preference
from ..persistence.database import StateConflict
from ..personalization.memory import MemoryValue
from ..personalization.privacy import ensure_memory_safe
from ..personalization.retirement import SourceFilter, revision


_LABELS = {'memory.remember': '保存个人记忆', 'memory.delete': '删除个人记忆',
           'memory.correct': '更正个人偏好'}
CONTROLS = tuple(_LABELS)
_CONFIRM = {'确认' + label: action for action, label in _LABELS.items()}
_LAST = r'(?:刚才(?:保存|记住)的)?这(?:件事|个(?:偏好|习惯)?|一?条(?:记忆|记录)?)'
_FORGET_LAST = re.compile(rf'(?:麻烦|请|你|帮我|把|将|从记忆里|\s)*(?:(?:忘掉|忘了|忘记|删除|删掉){_LAST}|{_LAST}(?:给我|帮我)?(?:忘掉|忘了|忘记|删除|删掉))[了吧。！!\s]*')


def confirmation(prompt):
    return _CONFIRM.get(prompt.strip().rstrip('。！!'))


def _save_plan(memory, db, prompt, target):
    validate_memory_quote(prompt, target)
    payload = remember_request(prompt)
    if not payload or payload['scope'] != 'global':
        raise StateConflict('没有保存。请单独说明希望记住的个人偏好；项目或渠道要求不能转为全局记忆。')
    value = MemoryValue(**payload)
    ensure_memory_safe(value.key, value.text)
    current = db.execute("""SELECT id,value,expires_at IS NULL OR expires_at>unixepoch() AS active
        FROM memories WHERE key=? AND scope='global' AND status='confirmed'""", (value.key,)).fetchone()
    if current and current['active']:
        raise StateConflict('已存在相同的个人记忆。' if current['value'] == value.text else
                            '已存在不同的偏好，没有覆盖。请先核对要更正的记忆。')
    duration = f"，有效至 {value.expires_at.astimezone():%Y-%m-%d %H:%M}" if value.expires_at else '，长期有效'
    retention = '，并标记为固定记忆，不因低频使用而自然衰减' if value.pinned else ''
    text = f'将保存为全局个人记忆{duration}{retention}：\n{value.text}\n沿用已有共享设置，不会开启新共享或后台学习；若当前会话未开启个人记忆共享，模型不会读取这条记忆。'
    return text, value, [value.model_dump(mode='json'), current['id'] if current else None]


def _delete_plan(memory, db, prompt, target):
    if not target:
        raise StateConflict('请说清要忘掉的个人偏好或记忆编号，没有删除任何记录。')
    rows = db.execute("""SELECT id,key,value FROM memories WHERE scope='global'
        AND kind IN ('user','preference','feedback') AND status IN ('confirmed','disabled')""")
    matches = personal_targets(rows, target)
    if len(matches) != 1:
        raise StateConflict('有多条匹配，请用记忆编号指定其中一条。' if matches else '未找到匹配的全局个人记忆，没有删除。')
    row = matches[0]
    plan = memory.personal_removal(row['id'], db=db)
    text = (f"将仅删除这条全局个人记忆（#{row['id']}）：\n{row['value']}\n"
            '确认后停止引用该版本，屏蔽可核对的旧来源并清理相关派生记录。'
            f"关联技能版本 {plan['selected_skill_count']} 个；其他记忆版本 {len(plan['items'])-1} 条不变。"
            '保留原对话，不清除备份或已发送的外部副本。')
    return text, row['id'], plan['revision']


def _correct_plan(memory, db, prompt, target):
    validate_memory_quote(prompt, target)
    correction = preference_correction(prompt)
    if not correction:
        raise StateConflict('无法核对旧偏好和更正范围；请说明“以前喜欢什么，现在不再喜欢什么”。')
    expected = correction['slot'], correction['old']
    matches = [row for row in memory.active_for('global', db=db)
               if row['kind'] in ('user', 'preference', 'feedback') and chat_preference(row['value']) == expected]
    if len(matches) != 1:
        raise StateConflict('没有找到唯一的当前旧偏好；未停用任何记忆，也没有保存近期状态。')
    row = matches[0]
    plan = memory.personal_removal(row['id'], db=db)
    recent = f"近期状态“{correction['recent']}”不会写入长期记忆。" if correction['recent'] else '本轮没有新的长期偏好写入。'
    text = (f"将停用这条已确认的全局偏好（#{row['id']}）：\n{row['value']}\n"
            '确认后立即停止当前召回，并屏蔽该版本可核对的旧来源。' + recent +
            '原对话保留，其他记忆版本不变。')
    return text, row['id'], plan['revision']


_PLANS = {'memory.remember': _save_plan, 'memory.delete': _delete_plan, 'memory.correct': _correct_plan}


def _memory_identity(db, owner):
    row = db.execute('SELECT model_selection FROM main_conversation_sessions WHERE id=?', (owner,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        selection = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if not selection.get('protocol') or not selection.get('provider') or not selection.get('model'):
        return None
    identity = f"{selection['provider']}/{selection['model']}"
    configuration = selection.get('configuration')
    return f'{identity}:{configuration}' if configuration else identity


def _saved_memory_receipt(memory, db, owner):
    if memory.chat_policy(_memory_identity(db, owner))['enabled']:
        return ('已保存这条个人记忆。当前总会话已开启个人记忆共享；主动聊天只读取单独授权的通用偏好。')
    return ('已保存这条个人记忆。共享设置未改变；若当前会话未开启个人记忆共享，模型不会读取这条记忆。')


def _saved_revision(db, number):
    row = db.execute("""SELECT id,key,value,recorded_at,expires_at FROM memories WHERE id=?
        AND status='confirmed' AND scope='global' AND (expires_at IS NULL OR expires_at>unixepoch())""", (number,)).fetchone()
    return approval.digest(json.dumps(list(row))) if row else None


def _last_saved(records, db, owner, origin):
    """指代只认紧邻的本地保存回执，不让模型猜最近的全局记忆。"""
    last = db.execute('''SELECT m.id,l.content FROM main_conversation_messages m
        LEFT JOIN local_reply_receipts l ON l.message=m.id
        WHERE m.session_id=? AND m.id<? AND m.source!='work_notice' ORDER BY m.id DESC LIMIT 1''',
        (owner, origin)).fetchone()
    if not last or not last['content'] or SourceFilter.load(db).isolated_message(last['id']):
        return None
    pending = ConversationLedger(records.store).consume_pending(
        f'memory-focus:desktop:{owner}', expected_revision=str(last['id']), db=db)
    if not pending or pending['owner'] != 'desktop' or pending['conversation_id'] != owner or pending['kind'] != 'choice':
        return None
    data = json.loads(pending['candidates'])
    number = data['items']['memory_id']
    if (pending['prompt_digest'] == approval.digest(last['content']) and data['candidate_snapshot_digest']
            and data['candidate_snapshot_digest'] == _saved_revision(db, number)):
        return number


def _plan(memory, db, owner, action, prompt, start, length, resolved):
    target = str(resolved) if resolved else prompt[start:start+length]
    text, value, state = _PLANS[action](memory, db, prompt, target)
    model = db.execute('SELECT model_selection FROM main_conversation_sessions WHERE id=?', (owner,)).fetchone()[0]
    snapshot = approval.digest(json.dumps([owner, model, action, start, length, resolved, state, revision(db)]))
    return text, value, state, snapshot


def save_reply(records, memory, route, origin, db, owner, receipt):
    request, _ = approval.pair(db, owner, origin=origin, receipt=receipt)
    prompt = request['content']
    target = str(route.reference or route.quote or '')
    start = prompt.index(target)
    resolved = None
    try:
        if route.target == 'memory.delete' and _FORGET_LAST.fullmatch(prompt):
            resolved = _last_saved(records, db, owner, origin)
            if not resolved:
                raise StateConflict('无法核对你指的是哪条记忆。请说出具体偏好或记忆编号，没有删除任何记录。')
        text, value, _, snapshot = _plan(memory, db, owner, route.target, prompt, start, len(target), resolved)
    except (StateConflict, ValueError) as error:
        text = str(error)
    else:
        # 明确的全局“请记住”已经包含了保存授权，不再让用户重复确认。
        # 仍使用同一受控路由、原文核对、敏感信息检查和事务；仅把二次确认
        # 保留给删除、更正、局部范围或无法唯一核对的操作。
        if route.target == 'memory.remember' and value.scope == 'global':
            saved = memory.remember(value, db=db)
            text = _saved_memory_receipt(memory, db, owner)
            db.execute('UPDATE main_conversation_messages SET content=? WHERE id=?', (text, receipt))
            records.local_control_pair(db, origin, receipt, prompt, text)
            ConversationLedger(records.store).record_pending(
                context_id=f'memory-focus:desktop:{owner}', owner='desktop', conversation_id=owner, kind='choice',
                candidates=dict(memory_id=saved), prompt_digest=approval.digest(text),
                expected_revision=str(receipt), candidate_snapshot_digest=_saved_revision(db, saved), db=db)
            return
        text = approval.offer(records, db, owner, 'memory', route.target, request, receipt, text,
                              _LABELS[route.target], snapshot, start=start, length=len(target), resolved=resolved)
    records.local_control_pair(db, origin, receipt, prompt, text)


def confirm(records, memory, owner, action, prompt):
    with records.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        records.require_main_session(owner, db=db)
        if records._current(db) != owner or confirmation(prompt) != action:
            raise StateConflict('请在原总会话确认。')
        saved = None
        try:
            original, target, expected = approval.consume(records, db, owner, 'memory', action)
            _, value, state, snapshot = _plan(memory, db, owner, action, original, target['start'], target['length'], target.get('resolved'))
            if expected != snapshot:
                raise StateConflict('操作范围已变化。')
        except (StateConflict, ValueError):
            text = '确认已过期、已处理或记忆已变化，未执行。请重新提出要求。'
        else:
            if action == 'memory.remember':
                saved = memory.remember(value, db=db)
                text = _saved_memory_receipt(memory, db, owner)
            elif action == 'memory.correct':
                memory.disable(value, db=db)
                text = '已停用这条个人偏好，不再作为当前偏好使用。历史版本保留。'
            elif action == 'memory.delete':
                memory.personal_removal(value, confirmation=state, db=db)
                text = '已删除这条个人记忆，停止引用该版本。原对话和备份仍保留。'
            else:
                raise StateConflict('不支持的个人记忆操作。')
        result = records.record_control_history(prompt, text, session_id=owner, db=db)
        records.local_control_pair(db, result['user_message_id'], result['reply_message_id'], prompt, text)
        if saved:
            ConversationLedger(records.store).record_pending(
                context_id=f'memory-focus:desktop:{owner}', owner='desktop', conversation_id=owner, kind='choice',
                candidates=dict(memory_id=saved), prompt_digest=approval.digest(text),
                expected_revision=str(result['reply_message_id']), candidate_snapshot_digest=_saved_revision(db, saved), db=db)
        return result
