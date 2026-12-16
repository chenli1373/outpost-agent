"""本人私聊内的材料选择。只允许最近一次已经送达的菜单接收序号。"""

import json
from pathlib import Path
import re
from time import time

from ..application import inbox_dialogue as dialogue
from ..application.inbox_mentions import has_inbox_filename, inbox_input_text, inbox_requests


def history(db, row):
    return db.execute("""SELECT t.id,t.status FROM runtime_events e JOIN runtime_tasks t ON t.id=e.task_id
        JOIN json_each(e.detail,'$.inbox_paths') p WHERE e.type IN ('user_message','wechat_inbox_material')
        AND t.session_deleted_at IS NULL AND p.value=? GROUP BY t.id ORDER BY max(e.created_at) DESC,t.id DESC""", (row['path'],)).fetchall()


def received_ids(db, item):
    return [row[0] for row in db.execute('''SELECT id FROM inbox_materials
        WHERE instr(wechat_source,?)=1 ORDER BY id''', (f"{item['generation']}:{item['source_id']}:",))]


def batch_notice(connector, db, item, original):
    """同一会话连续收到文件时合并尚未发出的询问。已发送消息保留原样。"""
    inbox = getattr(connector.documents, 'inbox', None)
    if not inbox or inbox.store.path != connector.store.path or '接收失败' in original:
        return original
    ids = received_ids(db, item)
    if not ids:
        return original
    now = time()
    prior = db.execute('''SELECT i.id,i.selection,i.inbox_menu,o.status FROM wechat_private_inputs i
        LEFT JOIN wechat_private_outbox o ON o.input_id=i.id WHERE i.generation=? AND i.id<?
        ORDER BY i.id DESC LIMIT 1''', (item['generation'], item['id'])).fetchone()
    if prior and prior['selection'] == item['selection'] and prior['inbox_menu']:
        previous = json.loads(prior['inbox_menu'])
        if previous.get('batch_until', 0) > now and len(previous['ids']) + len(ids) <= 10:
            ids = previous['ids'] + ids
            if prior['status'] is None:
                db.execute("UPDATE wechat_private_inputs SET status='merged' WHERE id=? AND status='notice'", (prior['id'],))
    records = {r['id']: r for r in inbox.for_chat(db, item['generation'], ids=ids)}
    ids = [i for i in ids if i in records and not records[i]['deferred'] and not history(db, records[i])]
    if not ids:
        return original
    menu = {'ids': ids, 'instruction': '', 'expires': now + 300, 'batch_until': now + 30}
    db.execute('UPDATE wechat_private_inputs SET inbox_menu=? WHERE id=?', (json.dumps(menu), item['id']))
    if len(ids) == 1:
        return original
    lines = [f"{n}. {Path(records[i]['path']).name}" for n, i in enumerate(ids, 1)]
    db.execute('UPDATE wechat_private_inputs SET attachment_hint=NULL WHERE id=?', (item['id'],))
    return f'已收到 {len(ids)} 份材料。\n' + '\n'.join(lines) + '\n可以说“第二个，总结一下”或“这几份先留着”。'


def document_job(text):
    # 收到单个文档后，用户往往直接描述想知道的内容，不必先学习固定命令。
    # 这里仅识别“确实在交办”的自然语言，具体走云端阅读还是本机办公由模型判断。
    from ..application.intent import parse as parse_intent
    intent = parse_intent(text)
    if intent.action != 'work':
        return False
    return len(text) <= 400 and re.search(
        r'算一下|统计|重算|清洗|去重|求和|平均|拆分|旋转|改成|改一下|修改|做成|转成|另存|'
        r'图里|图中|图表|曲线|趋势|为什么|讲了什么|说了什么|什么意思|有哪些风险|主要内容|'
        r'帮我看看|帮我分析|帮我总结|帮我提取|帮我找出|请看看|请分析|请总结', text)


def handle(connector, db, item, *, attachment=None):
    inbox = getattr(connector.documents, 'inbox', None)
    if inbox is None or inbox.store.path != connector.store.path:
        return False
    text = item['text'].strip()
    generation = item['generation']
    def notify(message, rows=(), instruction=''):
        menu = json.dumps({'ids': [row['id'] for row in rows], 'instruction': instruction,
                           'expires': time() + 300}) if rows else None
        db.execute("UPDATE wechat_private_inputs SET status='notice',text=?,inbox_menu=? WHERE id=?",
                   (message, menu, item['id']))
        return True

    if not text or len(text) > 4000 or text.startswith('/') or re.search('发给我|回传|用.*DeepSeek', text, re.I):
        return False
    previous = db.execute('''SELECT i.inbox_menu,i.selection,o.status FROM wechat_private_inputs i
        LEFT JOIN wechat_private_outbox o ON o.input_id=i.id WHERE i.generation=? AND i.id<?
        ORDER BY i.id DESC LIMIT 1''', (generation, item['id'])).fetchone()
    menu = None
    if previous and previous['selection'] == item['selection'] and previous['status'] == 'sent' and previous['inbox_menu']:
        menu = json.loads(previous['inbox_menu'])
        if menu['expires'] <= time():
            menu = None
    if attachment:
        rows = [row for row in inbox.for_chat(db, generation, ids=received_ids(db, item))
                if Path(row['path']).name == attachment]
        if len(rows) != 1:
            return False
    elif menu and (dialogue.choices(text) or dialogue.followup(text) or document_job(text)):
        ids = menu['ids']
        if choice := dialogue.choices(text):
            positions, instruction = choice
            if any(not 0 <= pos < len(ids) for pos in positions):
                return notify('没有这个编号。请说“看看收件箱”重新选择。')
            ids = [ids[pos] for pos in positions]
            text = instruction or menu['instruction'] or '看看结果'
            if len(ids) > 1:
                text = '这几份一起' + text.removeprefix('一起')
        records = {row['id']: row for row in inbox.for_chat(db, generation, ids=ids)}
        rows = [records[i] for i in ids if i in records]
        if len(rows) != len(ids):
            return notify('文件已经变化，请说“看看收件箱”重新选择。')
        if (menu.get('batch_until') and dialogue.action(text) != 'history'
                and any(row['deferred'] or history(db, row) for row in rows)):
            return notify('这些材料的处理状态有变化。请说“看看收件箱”重新选择。')
    elif dialogue.lookup(text):
        query = inbox_input_text(text)
        rows = list(inbox.for_chat(db, generation, **dialogue.filters(query)))
        if has_inbox_filename(query):
            groups = list(inbox_requests(query, rows))
            if not groups or any(not matches for _, matches in groups):
                return notify('没有找到指定文件，请核对日期、来源和文件名。')
            rows = [row for _, matches in groups for row in matches]
        else:
            if re.search('没处理|未处理|待处理|待交办|还没交办', query):
                pending = inbox.upload_requests(db, rows, generation)
                rows = [row for row in rows if not row['deferred'] and row['id'] not in pending and not history(db, row)]
            rows = dialogue.narrow(query, rows)
    else:
        return False
    if not rows:
        return notify('没有找到符合条件的材料。可以说“看看收件箱”，也可以换个日期或来源。')
    intent = dialogue.action(text)
    if intent == 'hold' and (len(rows) == 1 or re.search('这几|这些|全部|都先', text)):
        db.executemany('UPDATE inbox_materials SET deferred=1 WHERE id=?', ((row['id'],) for row in rows))
        return notify(f'已留好 {len(rows)} 份原件。以后说“看看收件箱”就能找到。')
    if intent == 'work' and len(rows) > 1 and re.search(r'一起|对比|合并|比较|全部', text):
        return notify('微信文档问答目前一次处理一份。多份合并或比较，请在电脑说“看看收件箱”，再说“把这几份合并一下”。')
    caption = (attachment and connector.document_runner and not re.search(r'不要|别再|先别|不用|不需要|暂不|禁止|不想', text))
    if (intent == 'work' or (intent == 'show' and (caption or document_job(text)))) and len(rows) == 1:
        if item['selection'].startswith('daily:') or item['selection'] == 'proactive':
            return notify('文件已保留。请先说“打开微信任务会话”，再说“看看收件箱”选择文件。')
        row = rows[0]
        connector._request_document(db, item, None, row['name'], text, material_id=row['id'])
        return True
    lines = []
    uploads = inbox.upload_requests(db, rows[:10], generation)
    for index, row in enumerate(rows[:10], 1):
        tasks = history(db, row)
        upload = uploads.get(row['id'])
        state = '已留存' if row['deferred'] else '未交办'
        if tasks:
            state = f"已交办 {len(tasks)} 次"
            if intent == 'history' or len(rows) == 1:
                states = {'completed': '已完成', 'failed': '失败', 'running': '处理中', 'blocked': '受阻',
                          'paused': '已暂停', 'awaiting_user': '待确认', 'interrupted': '已中断',
                          'cancelled': '已取消', 'context_limit': '上下文超限', 'output_limit': '输出达上限',
                          'iteration_limit': '回合达上限'}
                state += ' · ' + '、'.join(f"#{t['id']} {states.get(t['status'], '待核对')}" for t in tasks[:5])
        if upload:
            state = (state + ' · ' if tasks else '') + dialogue.upload_label(upload)
        name = ''.join(c for c in row['name'] if c.isprintable())
        lines.append(f"{index}. {name} · {row['source']} · {row['received_at'][:16].replace('T', ' ')} · {state}")
    if len(rows) > 10:
        lines.append('只列最近 10 份。可以按日期、来源或文件名查找。')
    if len(rows) > 1:
        lines.append('可以说“第二个”或“这几份先留着”。')
    elif (upload := uploads.get(rows[0]['id'])) and upload['status'] in {'waiting', 'approved', 'running'}:
        if upload['status'] == 'waiting':
            lines.append('我会自动判断处理方式，需要云端解析时在电脑上核对文件授权。')
    elif intent == 'history' and tasks:
        lines.append('可以在电脑上打开交办时的会话查看详情。')
    elif Path(rows[0]['name']).suffix.lower() in {'.pdf', '.docx', '.pptx', '.xlsx'}:
        lines.append('可以说“总结一下”“提取重点”或“先留着”，我会自动选择合适的处理方式。')
    else:
        lines.append('可以说“先留着”，或在电脑上继续处理。')
    return notify('\n'.join(lines), rows[:10], text if intent in {'work', 'hold'} else '')
