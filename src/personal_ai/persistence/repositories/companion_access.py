"""陪伴网络能力与消费水位。与消息写回共用 SQLite 事务，不保存搜索原文。"""
import json
from secrets import token_hex

from ..database import StateConflict

MODES = {'offline', 'on_request', 'autonomous'}


def _key(owner):
    return f'companion_access:{int(owner)}'

def policy(db, owner):
    row = db.execute("SELECT value FROM settings WHERE key=?", (_key(owner),)).fetchone()
    return json.loads(row[0]) if row else {'mode': 'autonomous', 'revision': 'initial'}


def configure(db, owner, mode):
    if mode not in MODES:
        raise StateConflict('未知的陪伴联网模式')
    if mode != policy(db, owner)['mode']:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                   (_key(owner), json.dumps(dict(mode=mode, revision=token_hex(12)))))


def usage(db, now):
    row = db.execute("SELECT value FROM settings WHERE key='companion_discovery_usage'").fetchone()
    saved = json.loads(row[0]) if row else {}
    day = now.date().isoformat()
    return dict(day=day, rounds=saved.get('rounds', []) if saved.get('day') == day else [],
                topics={k: v for k, v in saved.get('topics', {}).items() if v > now.timestamp()-86400})


def reserve(db, now, generation, topic):
    # 按实际发起的轮次收费。失败和中断不退还，重启、切会话不重置。
    state = usage(db, now)
    if topic in state['topics']:
        return False
    if generation not in state['rounds']:
        if len(state['rounds']) >= 3:
            return False
        state['rounds'].append(generation)
    state['topics'][topic] = now.timestamp()
    db.execute("INSERT OR REPLACE INTO settings VALUES ('companion_discovery_usage',?)", (json.dumps(state),))
    return True


def mark_lookup(db, owner, message, generation, now):
    """实际调用前固定本轮来源；即使查询失败，也不能将它当成用户主动分享的兴趣。"""
    if not db.execute("""SELECT 1 FROM main_conversation_messages WHERE id=? AND session_id=?
        AND role='user' AND source='user'""", (message, owner)).fetchone():
        raise StateConflict('陪伴查询缺少原始发言')
    db.execute("""INSERT INTO main_conversation_web_reads(message,generation,created_at,detail)
        VALUES (?,?,?,'{}') ON CONFLICT(message) DO NOTHING""", (message, generation, now.isoformat()))
    db.execute("""UPDATE proactive_opportunities SET status='cancelled',reason='restricted',updated=?
        WHERE binding=? AND scope='companion' AND source_message=? AND status IN ('pending','deferred')""",
               (now.timestamp(), owner, message))


def lookup_messages(db, ids):
    return {row[0] for row in db.execute("""SELECT message FROM main_conversation_web_reads
        WHERE message IN (SELECT value FROM json_each(?))""", (json.dumps(list(ids)),))}
