"""工作总会话只路由和展示摘要，执行及权限留给 Runtime。"""
import json
import re

from datetime import datetime, timedelta

from .intent import parse


ACTIONS = {
    'pause': ('暂停', {'running', 'pending'}),
    'resume': ('继续', {'paused'}),
    'retry': ('重试', {'failed', 'interrupted'}),
    'cancel': ('取消', {'paused', 'running', 'pending', 'blocked', 'awaiting_user'}),
    'update': ('补充要求', {'completed', 'running'}),
    'focus': ('设为当前工作', {'running', 'paused', 'pending', 'blocked', 'awaiting_user', 'failed', 'interrupted'}),
}
TERMINAL = {'completed', 'cancelled', 'succeeded'}


def project_name(text):
    # 仅识别明确项目称呼，不从文件路径或普通讨论推断目录权限。
    found = re.match(r'^(?:请|帮我|麻烦)?(?:给|为|在|把它放到|放到|归到)?[「“《]?([\w -]{1,36}?)[」”》]?项目(?:里|中|下|的|[，,：: ]|写|做|创建|新建|整理|准备|生成|起草)', text.strip())
    if found and found[1].strip() not in ('这个', '那个', '当前', '上个', '其他', '本', '新建', '创建', '一个'):
        return found[1].strip() or None
    return None


def classify(text):
    shared = parse(text)
    if re.search('先别|不想|别再|暂不|假如|如果|要不要|怎么做|如何|只讨论|是否应该|(?:不|别|不要|不用|先不)(?:再)?(?:创建|新建|继续|取消|暂停|执行|恢复|开始|重试|批准)', text) or shared.action == 'hold':
        return 'discuss'
    if re.search('暂时搁置|先搁置|先放一放|先放一下|先放下', text):
        return 'pause'
    if re.search('回到之前|切回|设为当前|作为当前|回到刚才|先看另一项', text):
        return 'focus'
    if project_name(text) and re.search('写|创建|新建|整理|准备|生成|起草|制作', text) and not re.search('查看|进度|有哪些|暂停|取消|修改', text):
        return 'create'
    if re.search('审批|批准|同意|等我确认|待我处理|待处理事项|待确认|需要我确认', text):
        return 'approve'
    if re.search('改成|改为|补充一下|补充要求|追加要求|再加上|新增要求|加一条|还要加|改一下要求|修改目标|调整范围|改一下|改短|再短|缩短|精简一下|改长|换个说法', text) and not re.search('怎么|如何|是否|能否', text):
        return 'update'
    if re.search('汇总|总结所有|合并结果|整体结果', text):
        return 'summarize'
    if re.search('交接|交过来', text):
        return 'handoff'
    if re.search('进展|搁置|做到哪|上次做到|还有什么没|未完成|什么任务|哪些工作|有哪些|什么工作|当前工作|工作状态|进度|查看|看看|在哪|怎么样|到哪|完成了吗|产物|交付|来源|哪些任务|做完了没|结果|状态|有什么|怎么办', text) or shared.action == 'history':
        return 'inspect'
    for intent, words in [('pause', '暂停|先停|停一下'), ('cancel', '取消|停止这项'),
                          ('retry', '重试|再试一次'),
                          ('resume', '恢复|继续|接着做|接着干'),
                          ('create', '创建|新建|开始做|帮我做|请做|整理|写一份|开发|生成|起草|制作')]:
        if re.search(words, text):
            return intent
    return 'create' if shared.action == 'work' else 'route'


def preview(text, tasks, runtime, *, suggestion=None, selection_only=False):
    intent = suggestion or classify(text)
    ids = {int(n) for n in re.findall(r'(?:#|任务编号|任务)\s*([0-9]{1,19})', text)}
    rows = [t for t in tasks if t['id'] in ids] if ids else tasks
    if not ids and '昨天' in text:
        yesterday = datetime.now().date() - timedelta(days=1)
        rows = [t for t in rows if datetime.fromisoformat(t['updated_at']).astimezone().date() == yesterday]
    if intent in ('create', 'discuss', 'approve', 'handoff'):
        rows = []
    elif intent == 'summarize' or ('已完成' in text and '未完成' not in text) or '做完的' in text:
        rows = [t for t in rows if t['status'] == 'completed']
    elif intent == 'inspect' and not (ids or re.search('产物|交付|来源|结果|全部|完成了吗|做完了没', text)):
        rows = [t for t in rows if t['status'] not in TERMINAL]
        for phrase, status in [('暂停', 'paused'), ('运行中', 'running'), ('阻塞', 'blocked'), ('失败', 'failed')]:
            if phrase in text:
                rows = [t for t in rows if t['status'] == status]
                break
    elif intent == 'route':
        rows = [t for t in rows if t['status'] not in TERMINAL]
    # 先定位指代对象再检查状态，避免误把更早的可操作任务当成刚才那项。
    recent = re.fullmatch(r'(?:请|帮我|麻烦|把|先|再|给我|暂停|继续|恢复|取消|重试|接着做|查看|看看)*'
                          r'(?:最近|上次|刚才|上一项|上一个|最新)(?:的|那项|那个|一项|一个|工作|任务|结果|进度|一下|吧|[ ，。！？?])*', text)
    focused = next((row for row in rows if row.get('focused')), None)
    implicit = re.fullmatch(r'(?:请|帮我|先|再|把|给我)*(?:继续|接着做|接着干|暂停|恢复|取消|重试|先放一下|先放一放|先搁置|先停一下)(?:当前的?|这个|这项|工作|任务|一下|吧|[ ，。！？?])*', text)
    if intent == 'focus':
        rows = [row for row in rows if row['status'] not in TERMINAL]
    if rows and not ids and intent == 'focus' and re.fullmatch(r'(?:回到之前|先看另一项|切回之前)(?:的|那项|工作|任务|吧|[。！])*', text):
        rows = [t for t in rows if not t.get('focused')]
        prior = [t for t in rows if t.get('focus_order')]
        if prior:
            rows = [max(prior, key=lambda t: t['focus_order'])]
    elif not ids and focused and (implicit or (intent == 'update' and re.match('^(?:请|帮我)?(?:补充|追加|还要|再加|加一条|把当前)', text))):
        rows = [focused]
    elif rows and not ids and recent:
        rows = rows[:1]
    elif rows and not ids:
        target = re.sub(r'^(?:请|帮我|麻烦|把|先|再|给我|暂停|继续|恢复|取消|重试|接着做|昨天的?|这个|那个|这项|那项|刚才的?|上次的?|切回|回到|设为当前)+', '', text)
        target = re.sub(r'(?:工作|任务|一下|[了吧。！？? ])+$', '', target)
        terms = runtime._reference_terms(target)
        matches = [t for t in rows if any(term in (t['title']+' '+(t['project_label'] or '')).lower() for term in terms)]
        if matches or (intent in {'pause','resume','cancel','retry','focus'} and terms and not re.search('保留|不要|继续|暂停|取消|重试|恢复|接着|最近|上一个|执行|处理', target)):
            rows = matches
    if intent == 'inspect' and '搁置' in text:
        rows = [t for t in rows if t['status'] == 'paused']
    if intent == 'inspect' and not ids and not recent:
        rows.sort(key=lambda t: not t.get('focused'))
    if intent in ACTIONS:
        rows = [t for t in rows if t['status'] in ACTIONS[intent][1]]
    if selection_only:
        return rows[:8]
    with_results = sum(t["has_artifacts"] for t in rows)
    count = len(rows)
    rows = rows[:8]
    for task in rows:
        plan = runtime.resume_plan(task['id'])
        task['resume_state'] = plan['status']
        task['blocker'] = (plan['next_step'] or {}).get('failure_category')
        task['step_count'] = plan['total_count']
        task['completed_steps'] = [step['title'] for step in plan['steps'] if step['status'] == 'completed'][-3:]
        task['steps_done'] = plan['completed_count']
        task['next_step'] = (plan['next_step'] or {}).get('title')
        task['deliveries'] = [{'artifact_id': d['artifact_id'], 'channel': d['channel_text'],
                               'status': '已保存在本机' if d['channel']=='local' and d['status']=='sent' else d['status_text'],
                               'version': d['version'], 'created_at': d['started_at'], 'target': d['target'] if d['channel']=='local' else d['channel_text']}
                              for d in runtime.delivery_summary(task['id'])[-3:]]
    if rows:
        with runtime.store.session() as db:
            for row in rows:
                row['artifacts'] = [dict(a) for a in db.execute('''SELECT id,version,kind,created_at,status FROM runtime_artifacts
                    WHERE task_id=? AND kind IN ('runtime_response','runtime_file') ORDER BY id DESC LIMIT 3''', (row['id'],))]
                row['archived_result'] = row['status'] == 'completed'
                row['task_scope'] = f"task:{row['id']}"
                reason = db.execute('SELECT reason FROM runtime_attempts WHERE task_id=? ORDER BY number DESC LIMIT 1', (row['id'],)).fetchone()
                if reason and row['status'] in ('blocked','failed','interrupted'):
                    row['blocker'] = row['blocker'] or reason[0]
    if rows and (intent == 'summarize' or re.search('结果|完成|产物|做完', text)):
        with runtime.store.session() as db:
            for row in rows:
                if row['status'] == 'completed':
                    answer = db.execute('''SELECT substr(content,1,240) FROM runtime_messages WHERE session_id=?
                        AND role='assistant' AND content<>'' ORDER BY id DESC LIMIT 1''', (row['session_id'],)).fetchone()
                    row['result_summary'] = answer[0] if answer else None
    messages = {'create': '确认后将按这段要求新建工作。', 'approve': '请核对具体操作和影响，再决定是否允许。',
                'discuss': '没有更改任何工作。可以在日常聊天中讨论方案。',
                'route': '这是新工作吗？也可以补充要继续或查看的工作名称。', 'handoff': '请核对从日常聊天交来的要求。',
                'inspect': f'找到 {count} 项工作。', 'summarize': f'已完成 {count} 项，其中 {with_results} 项有产物。'}
    if intent == 'inspect' and not count:
        messages[intent] = ('没有符合这次查询的工作。' if tasks else '目前还没有工作。直接告诉我想做什么，我会在这里跟进。')
        if any(t['status'] == 'completed' for t in tasks):
            messages[intent] += ' 可以到「工作成果」查看已完成的内容。'
    if intent == 'create' and (name := project_name(text)):
        messages[intent] = f'将归入「{name}」项目。只按名称归类，不会获得项目文件权限。'
    if intent in ACTIONS:
        messages[intent] = f'请选择要{ACTIONS[intent][0]}的工作。' if rows else '没有找到当前能这样操作的工作。请查看进度或待处理事项。'
    if intent == 'update' and rows:
        messages[intent] = '请选择要补充的工作。沿用原有权限，新增材料或外发需要另行核对。'
    return dict(space='work', session_role='work_hub', intent=intent, prompt=text, candidates=rows,
                message=messages[intent] + (' 这里只列出最近 8 项。' if count > 8 else ''),
                requires_confirmation=intent in ACTIONS or intent in ('create', 'route', 'approve', 'handoff'))


def inline_prompt(text, previous=None):
    """纯文本请求仅接续上一份可见草稿，不访问任务、项目或工具。"""
    text = text.strip()
    if (len(text) > 2000 or project_name(text) or re.search(
            r'密码|密钥|令牌|凭据|https?://|@|[/\\]|token|secret|api.key|#\d|文件|附件|授权|审批|发给|发送|上传|下载|保存|删除|执行|定时|联网|搜索|查找|工作目录|项目|任务|后台|提醒|发布|交接|取消|暂停|继续工作', text, re.I)):
        return None
    follow = previous and re.match(r'^(?:请|帮我)?(?:再|更|换个|改成|改为|改短|缩短|精简|润色一下|活泼|简短|换一种|语气|把它|把上面)', text)
    if not follow and not re.search(r'直接(?:回复|回答|给我)|只(?:需|要)?(?:回复|回答|给出|输出)|^(?:请|帮我|麻烦你|请帮我)?(?:翻译|解释|润色|改写|写一[段句首条封]|起草一[段封]|什么是)', text):
        return None
    if re.search('使用工具|调用工具', re.sub('(?:不用|不|不要|无需)(?:使用|调用)工具', '', text)):
        return None
    original = previous['original'] if follow else text
    content = dict(原始要求=original)
    if follow:
        content.update(上一稿=previous['draft'], 本次修改=text)
    return original, ('仅在当前对话内回答或修改文字，保留原始要求中的字数、格式和范围限制。只输出答复正文。'
                      '未提供的时间、地点、人物和数字请省略，不自行补全。没有工具，不得声称已执行外部操作。\n' + json.dumps(content, ensure_ascii=False))
