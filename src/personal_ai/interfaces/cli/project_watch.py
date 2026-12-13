"""把口语化的项目跟进请求整理成可核对的安排。识别本身不调用模型。"""

from datetime import datetime
from pathlib import Path
import re
from urllib.parse import urlencode

from .calendar import _number


_ENDPOINT = '/runtime/project-watches'
_WATCH = r'(?:盯(?:住|紧|着)?(?:一下|一点|下|点)?|跟进|追踪|跟踪|留意|关注|监控|看着点|看着|看住|照看|留心|把把关|帮我看紧)'
_CHANGE = r'(?:有|一有|如果有|只要有)(?:什么|任何|新|了|重要|新的)?(?:进展|进度|变化|更新|消息|动静|结果|问题|阻塞|情况)'
_ALERTS = {'important': '重要进展或需要你处理时提醒', 'blocked': '只在需要你处理时提醒', 'silent': '只留简报，不提醒进展'}
_ACTIONS = {'pause': '暂停跟进', 'resume': '恢复跟进', 'cancel': '停止跟进，保留历史',
            'close': '生成结案简报后结束跟进', 'correct': '更正判断，遇到新证据再核对',
            'interval': '调整检查频率', 'alerts': '调整提醒方式'}
_DURATION = re.compile(r'(?:每隔?|隔|改成|改为)?\s*(半|[零一二两三四五六七八九十0-9]{1,7})\s*(个?小时|分钟|秒钟?|天)')
_FILE = re.compile(r'[「“"]([^」”"\n]+\.(?:md|txt|csv|json|log|rst))[^\S\n]*[」”"]|(?:^|[\s、，,：:@])([^\s、，,。！？：:]+\.(?:md|txt|csv|json|log|rst))', re.I)


def intent(text):
    if not text or text.startswith(('/', '$')) or '\n' in text or len(text) > 360:
        return None
    s = re.sub(r'\s+', '', text).rstrip('。！？!?~～')
    if re.search(r'提醒我.{0,8}(?:跟进|盯|关注)|新闻|股价|天气|快递|(?:设计|优化|开发|实现|测试).{0,12}(?:跟进|监控)', s):
        return None
    if re.search(r'怎么(?:用|做|实现|开发)|如何|是什么意思|(?:写|设计|实现|开发).{0,6}跟进功能|(?:不要|不用|别)再?跟进.*(?:功能|代码)', s):
        return None
    if re.search(r'提醒我(?:去|要|记得)?跟进|(?:不要|别|不用)(?:暂停|取消|停止|恢复)|跟进(?:这个)?功能|(?:写|生成|翻译|解释).*(?:跟进|盯)', s):
        return None
    if re.fullmatch(r'(?:请)?(?:帮我)?(?:看看|查一下)?(?:开机后|重启后|关机后)?[，,]?(?:你)?(?:之前|原来)?(?:的)?(?:项目)?跟进(?:还在吗|还在继续吗|还有效吗|正常吗|还在运行吗|停了吗|恢复了吗|有没有中断|有没有漏掉)', s):
        return 'list'
    if re.search(r'(?:查看|打开|读一下|看看|给我看|最新的?)(?:项目|跟进|第?[#＃]?\d+号?)*简报|跟进(?:到哪了|得怎么样|情况如何)', s):
        return 'report'
    if re.search(r'(?:有哪些|查查|查一下|查看|看看|列出|显示|什么|正在|还在).{0,10}跟进|跟进(?:列表|有哪些|了什么|哪些|什么项目)|在盯(?:着)?(?:什么|哪些)', s):
        return 'list'
    if re.fullmatch(r'(?:这个项目|项目|这次)?验收(?:已经)?结束了?|(?:项目)?跟进(?:任务|计划|列表|情况)', s):
        return 'close' if '结束' in s else 'list'
    if re.fullmatch(r'(?:[a-zA-Z0-9一-龥]{1,20}的?)?验收(?:已经)?结束了?', s) and not re.search('是否|什么时候|是不是|如果|等到|还没', s):
        return 'close'
    if re.search(_WATCH, s):
        for pattern, action in ((r'暂停|先停|暂时别|先别|停一下|先不.{0,3}(?:盯|跟进)', 'pause'),
                                (r'恢复跟进|恢复.{0,12}的跟进|继续(?:帮我)?(?:跟进|盯)|重新开始', 'resume'),
                                (r'纠正|更正', 'correct'), (r'结案|收口|验收结束', 'close'),
                                (r'(?:取消|停止|结束|不再|不用|不要|别再).{0,12}(?:盯|跟进|跟踪|关注)|别盯|别跟进|不跟进了', 'cancel'),
                                (r'修改提醒|改提醒|改成静默|跟进[#＃]?\d+只.{0,8}提醒|这(?:个|项)跟进.{0,8}(?:提醒|通知)', 'alerts'),
                                (r'改成|改为|调整为|改到', 'interval')):
            if re.search(pattern, s):
                return 'alerts' if action == 'interval' and re.search('提醒|静默', s) else action
    if re.search(r'(?:提醒我|通知我|告诉我).{0,6}(?:去|要|记得)?跟进|(?:不要|不用|别).{0,3}(?:盯|关注|看着|留意)', s):
        return None
    if re.search(r'(?:定期|隔一段时间|隔一会儿|时不时|每.{0,5}(?:小时|分钟|天)).{0,10}(?:看|查|汇报).{0,10}(?:进度|进展|项目|验收)|(?:项目|验收).{0,12}(?:卡住|有变|出问题|进展).{0,6}(?:告诉我|喊我|通知我|提醒我)', s):
        return 'start'
    if re.search(_CHANGE + r'.{0,7}(?:叫我|跟我说|和我说|告诉我|提醒我|通知我|说一声|跟我讲|喊我)', s):
        return 'start'
    if re.search(r'跟进(?:一下|下)?.*(?:进度|进展|怎么样|如何|到哪了)$', s) and not re.search(
            r'持续|定期|一直|自动|长期|每|以后|接下来|随时', s):
        return None
    if re.search(r'(?:关注|留意|留心|看着|跟踪|监控|追踪)', s) and not re.search(
            r'项目|验收|任务|进度|进展|开发|目录|发布|文件|定期|持续|每|更新|里程碑', s):
        return None
    if re.search(r'(?:帮我|麻烦你|替我|给我|请你|你帮忙|帮忙|持续|长期|一直|定期|随时|自动|接下来|以后|你来)' +
                 r'(?:持续|长期|一直|定期|多|再|继续|顺便|好好|帮我|随时|自动)?' + _WATCH, s):
        return 'start'
    if re.match(r'^(?:请|你|能不能|能帮我)?' + _WATCH, s) or (re.search(_WATCH, s) and re.search(r'每|项目|验收|进度', s)):
        return 'start'
    return None


def interval(text):
    if re.search('每小时|每个小时', text):
        return 3600
    if '每天' in text:
        return 86400
    if match := _DURATION.search(text):
        amount, unit = match.groups()
        seconds = 3600 if '小时' in unit else 86400 if unit == '天' else 60 if unit == '分钟' else 1
        value = seconds // 2 if amount == '半' else _number(amount) * seconds
        if not 10 <= value <= 31 * 86400:
            raise ValueError('检查间隔请设在 10 秒到 31 天之间。')
        return value
    return None


def duration(seconds):
    for scale, unit in ((86400, '天'), (3600, '小时'), (60, '分钟'), (1, '秒')):
        if not seconds % scale:
            return f'{seconds // scale} {unit}'


def alert_mode(text):
    if re.search('静默|不用提醒|别提醒|不提醒|只记录', text):
        return 'silent'
    if re.search(r'只.{0,10}(?:阻塞|卡住|卡点|处理|问题)|(?:卡住|有问题)才', text):
        return 'blocked'
    return 'important'


def _topic(text):
    s = re.split(_CHANGE, text)[0]
    s = re.split(r'[，,](?=\s*(?:共|每|只|别|定期|持续|如果|有|一有|检查|不用|卡住|看文件))', s)[0]
    s = _DURATION.sub('', s)
    s = re.sub(r'^(?:每小时|每天|每个小时)?(?:帮我)?(?:看看|看一下|查一下|汇报一下)', '', s)
    s = re.sub(r'(?:一共|共查|共|检查|持续)\s*[零一二两三四五六七八九十0-9]+次|每个?小时|每天|每隔|一次', '', s)
    s = re.sub(r'^(?:麻烦|请|你|帮我|帮忙|替我|给我|能不能|能|持续|定期|长期|一直|以后|接下来|随时|自动|多|再|一下|下|点|看看|查一下|当前目录的?|这个项目的?|' + _WATCH + r'|[\s，,])+', '', s)
    return s.strip(' ，,。！？!?吧呢~～') or ('项目进度' if '项目' in text or '当前目录' in text else '')


def _yes(answer):
    return answer.strip().lower() in {'确认', '确定', '可以', '好', '好的', '好啊', '就这样', '行', '是', '开始', '开始跟进', '同意', 'y', 'yes', '1'}


def _files(text):
    clean = re.sub(r'^(?:请|你|帮我|麻烦|替我|持续|定期|一下|下|' + _WATCH + r')+', '', text)
    return [quoted or plain for quoted, plain in _FILE.findall(clean)]


def show_watch(api, text, action, *, project, model_alias, display, ask):
    plans = api(_ENDPOINT)
    if action == 'report':
        match = re.search(r'(?:[#＃]|跟进\s*|简报\s*)([0-9]+)', text)
        named = [p for p in plans if p['topic'] in text]
        numbers = {p['task_id'] for p in named or plans if not match or str(p['task_id']) == match[1]}
        reports = [item for item in api('/runtime/project-briefings') if item['task_id'] in numbers]
        if not reports:
            display('暂时没有可看的跟进简报。说“查看跟进”核对检查安排。')
        for report in reports:
            summary = report['summary'].strip()
            if len(report['summary']) >= 240:
                # The API provides a 240-character preview, sometimes ending mid-table.
                first = summary.split('\n\n', 1)[0].strip()
                end = max(summary.rfind('。') + 1, summary.rfind('\n'))
                summary = first if 16 <= len(first) < len(summary) else summary[:end or 239].rstrip() + '…'
            display(f"#{report['task_id']}  {report['title']}\n{summary}\n  完整记录 · /resume {report['session_id']}")
        return
    if action == 'list':
        if not plans:
            display('还没有跟进安排。可以说“帮我盯着这个项目，有进展告诉我”。')
        for plan in plans:
            state = '暂停中' if plan.get('paused') else '已结束' if not plan['remaining'] else (
                '准备结案' if plan.get('closing') else '下次 ' + datetime.fromtimestamp(plan['due_at']).astimezone().strftime('%m-%d %H:%M'))
            display(f"#{plan['task_id']}  {plan['topic']} · {state} · 每 {duration(plan['interval_seconds'])}")
            left = plan.get('paused') or plan['remaining']
            if left:
                display(f'  剩余 {left} 次' + ('检查' if plan.get('count_checks', True) else '简报'))
            display(f"  {plan['directory']} · {_ALERTS[plan['alert']]} · /resume {plan['session_id']}")
            if plan['watch_files']:
                display('  核对 ' + '、'.join(plan['watch_files']))
            if plan.get('correction'):
                display('  已更正 · ' + plan['correction'])
            if check := plan.get('last_check'):
                stamp = datetime.fromisoformat(check['created_at']).astimezone().strftime('%m-%d %H:%M')
                if check['reason'] == 'unchanged':
                    outcome = '与上次相比没有变化，无需新简报'
                elif check['type'] == 'project_schedule_skipped':
                    outcome = '未能核实进度'
                else:
                    outcome = {'completed': '已生成简报', 'running': '正在核对',
                               'paused': '等待继续'}.get(plan['status'], '本次核对尚未完成')
                merged = f" · 合并了 {check['count']} 个到期时段" if (check['count'] or 0) > 1 else ''
                display(f'  最近检查 {stamp} · {outcome}{merged}')
            if plan.get('reason'):
                display('  需要处理 · ' + plan['reason'])
        if plans:
            display('可以说“看看跟进简报”“暂停跟进”或“恢复跟进”。')
        return
    if action != 'start':
        active = [p for p in plans if p['remaining'] or p.get('paused')]
        if match := re.search(r'(?:[#＃]|跟进\s*(?:计划|任务)?\s*)([0-9]+)(?![0-9])', text):
            active = [p for p in active if p['task_id'] == int(match[1])]
        elif len(active) > 1:
            named = [p for p in active if p['topic'] in text]
            active = named or active
        if not active:
            display('没找到相应的跟进。说“查看跟进”可以看到全部安排。')
            return
        if len(active) > 1:
            for p in active:
                display(f"#{p['task_id']}  {p['topic']} · {p['directory']}")
            answer = ask('你指哪一项？输入编号，回车取消 › ').strip().lstrip('#')
            active = [p for p in active if str(p['task_id']) == answer]
            if not active:
                display('没有更改跟进。')
                return
        plan = active[0]
        body = dict(action=action, version=plan['version'], confirmed=True)
        change = _ACTIONS[action]
        if action == 'interval':
            seconds = interval(text) or interval(ask('多久检查一次？比如半小时 › '))
            if not seconds:
                display('未识别间隔，原安排不变。')
                return
            body['interval'] = seconds
            change = '每 ' + duration(seconds) + ' 检查一次'
        elif action == 'correct':
            correction = re.split('[：:]', text, maxsplit=1)[-1] if re.search('[：:]', text) else ask('哪条判断需要更正？ › ')
            if not correction.strip():
                return
            body['correction'] = correction.strip()
            change += ' · ' + correction
        elif action == 'alerts':
            body['alert'] = alert_mode(text)
            change = _ALERTS[body['alert']]
        display(f"{plan['topic']} · {plan['directory']}\n  {change}")
        if _yes(ask('确认更改？输入“确认”，回车取消 › ')):
            api(f"{_ENDPOINT}/{plan['task_id']}", method='PUT', body=body)
            display('已保存 · ' + change)
        else:
            display('原安排不变。')
        return

    path = re.search(r'(?:^|[\s，,]|目录|项目|跟进|盯一下)((?:~/|/)[^\s，,。]+)', text)
    target = path[1] if path and not _files(path[1]) else project or '当前目录'
    topic = _topic(text.replace(target, '') if path and path[1] == target else text)
    if not path and not re.search('当前目录|这个项目|本项目|这边', text):
        candidates = api('/runtime/project-watch-targets')
        matches = [item for item in candidates if any(len(n) >= 2 and n.casefold() in text.casefold() for n in item['names'])]
        if len(matches) == 1:
            target = matches[0]['directory']
        elif len(matches) > 1:
            for index, item in enumerate(matches, 1):
                display(f"{index}. {item['directory']}")
            chosen = ask('有几个项目都符合。选一个编号，回车取消 › ').strip()
            if not chosen.isdecimal() or len(chosen) > 4 or not 1 <= int(chosen) <= len(matches):
                return
            target = matches[int(chosen) - 1]['directory']
    if topic in ('', '它', '这个', '这个事', '这个事儿', '这件事', '一下', '点', '这边'):
        topic = ask('想跟进什么？比如“新版验收”或“整个项目”，回车取消 › ').strip()
        if not topic or topic in {'取消', '算了', '不用了', '不需要'}:
            display('没有开启跟进。')
            return
    seconds = interval(text) or 1800
    count = re.search(r'(?:共查|共检查|共|持续)\s*([零一二两三四五六七八九十0-9]{1,3})\s*次', text)
    if not count:
        count = re.search(r'检查\s*([零一二两三四五六七八九十0-9]{1,3})\s*次', text)
        if count and _number(count[1]) == 1 and re.search('每|隔', text[:count.start()]):
            count = None
    count_checks = bool(count)
    repetitions = _number(count[1]) if count else 48
    files = _files(text) or _files(topic)
    alert = alert_mode(text)
    model = model_alias or (api('/runtime/models').get('current') or {}).get('alias')
    while True:
        access = api('/runtime/project-permissions?' + urlencode({'project_path': target}))
        root = Path(access['directory'])
        if any(Path(f).is_absolute() and not Path(f).is_relative_to(root) for f in files):
            raise ValueError('选择的文件在其他项目里。请先切换到对应项目再跟进。')
        names = [str(Path(f).relative_to(root)) if Path(f).is_absolute() else f for f in files]
        for p in plans:
            if p['directory'] == str(root) and p['topic'] == topic and (p['remaining'] or p.get('paused')):
                display(f"已有跟进 #{p['task_id']} · {topic}，可以说“查看跟进”或“恢复跟进 {p['task_id']}”。")
                return
        if not 2 <= repetitions <= 100:
            raise ValueError('每次安排可以检查 2 到 100 次。')
        limit = f'共 {repetitions} 次检查（含离线时段）' if count_checks else f'最多 {repetitions} 次简报，离线和无变化不扣次数'
        display(f'\n  项目跟进    {topic}\n  项目位置    {root}\n  核对内容    同项目任务状态' +
                ('、' + '、'.join(names) if names else '（未选择文件）') +
                f'\n  检查时间    现在开始，每 {duration(seconds)} 一次，{limit}\n  通知方式    {_ALERTS[alert]}' +
                f'\n  使用模型    {model or "默认模型"} · 首次和有变化时生成简报，每轮最多 3 次模型请求')
        display('  关机期间不检查。重新打开后，会在授权有效时合并核对最新变化。')
        if names:
            display('  只读选中的文本文件，内容会提交给模型。' + ('沿用已有项目信任。' if access['trusted'] else '临时读取授权 30 分钟，到期需重新授权。'))
        else:
            display('  没选文件时只看任务状态。要判断是否通过验收，建议先说“选文件”，加上验收记录。')
        display('  可直接说“每小时一次”“只在卡住时提醒”“选文件”或“换项目”。')
        answer = ask('输入“确认”开始，直接回车取消 › ').strip()
        if _yes(answer):
            result = api(_ENDPOINT, method='POST', body=dict(project_path=str(root), identity=access['identity'],
                topic=topic, watch_files=names, interval_seconds=seconds, repetitions=repetitions,
                count_checks=count_checks, alert=alert, model_alias=model, confirmed=True))
            display(f"{'已有跟进' if result.get('existing') else '已开启跟进'} #{result['task_id']} · {topic}。说“查看跟进”查安排，“看看跟进简报”看摘要，/resume {result['session_id']} 看简报。")
            return
        if not answer or answer in ('取消', '算了', '不用了', 'n', '不'):
            display('没有开启跟进。')
            return
        if answer in ('换项目', '选项目', '换目录'):
            choices = api('/runtime/project-watch-targets')
            for index, item in enumerate(choices, 1):
                display(f"{index}. {item['directory']}")
            chosen = ask('选编号或输入项目位置，回车保留原项目 › ').strip()
            if chosen and chosen.isdecimal():
                if len(chosen) < 5 and 1 <= int(chosen) <= len(choices):
                    target, files = choices[int(chosen) - 1]['directory'], []
            elif chosen:
                target, files = chosen, []
        elif answer in ('选文件', '选择文件', '添加文件', '选材料'):
            if not access['trusted']:
                display('这个项目还没有长期读取权限。可直接输入文件名，或将文件拖进来。')
                name = ask('要核对哪份文件？回车跳过 › ').strip().strip('\'"')
                if name:
                    files = [name]
                continue
            choices = api('/runtime/project-watch-files?' + urlencode({'project_path': str(root)}))
            terms = re.findall(r'[a-z]+[0-9]+|验收|进度|计划|记录', topic.casefold())
            choices.sort(key=lambda name: -sum(term in name.casefold() for term in terms))
            if not choices:
                display('没有找到可选的文本文件。可以直接输入“看文件”加文件名。')
                continue
            for index, item in enumerate(choices, 1):
                display(f'{index}. {item}')
            chosen = ask('选文件编号，多份用逗号隔开，回车保留原选择 › ').strip()
            ids = re.split(r'[,、，\s]+', chosen)
            if chosen and all(i.isdecimal() and len(i) < 4 and 1 <= int(i) <= len(choices) for i in ids):
                files = [choices[int(i) - 1] for i in dict.fromkeys(ids)]
            elif chosen:
                display('没找到对应的编号，保留原选择。')
        elif answer.startswith(('换项目 ', '换目录 ')):
            files = []
            target = answer.split(maxsplit=1)[1]
        elif answer.startswith(('改为跟进 ', '换成跟进 ')):
            topic = answer.split(maxsplit=1)[1]
        elif answer in ('不看文件', '仅看任务', '只看任务'):
            files = []
        elif _files(answer) and not answer.startswith('看文件 '):
            files = _files(answer)
        elif answer.startswith('看文件 '):
            files = [name.strip() for name in re.split('[,，、]', answer[4:]) if name.strip()]
        elif new_interval := interval(answer):
            seconds = new_interval
        elif re.search('提醒|静默|记录', answer):
            alert = alert_mode(answer)
        elif times := re.fullmatch(r'(?:共|检查|共查)?([零一二两三四五六七八九十0-9]{1,3})次', answer):
            count_checks = True
            repetitions = _number(times[1])
        else:
            display('还没保存。可以说“半小时一次”，或者回车取消。')
