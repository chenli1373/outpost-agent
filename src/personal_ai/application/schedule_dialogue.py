"""Normalize time only after the conversation Agent selects a scheduling operation."""
import re
from datetime import datetime, timedelta

from .calendar_tasks import CalendarTasks, SHANGHAI
from ..skills.scheduled.profiles import weekly_request, report_title

HELP = ('用「明天 09:00 提醒我交材料」「每天 09:00 帮我整理今日计划」或「每隔 10 分钟提醒我看进度」或'
        '「每周一上午九点帮我用 $brief 整理计划」。说“有没有漏掉的任务”查进度，'
        '也可以说“查看计划 1”“暂停计划 1”或“恢复计划 1”。')
_ORDER = re.compile(r'^(?:请)?\s*(今天|明天|后天|下周[一二三四五六日天]|每天|每周[一二三四五六日天]|\d{4}-\d{2}-\d{2})\s*'
                    r'(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?\s*[，,]?\s*(提醒我|帮我)(\S.*)$')
_NUMBER = r'(?:[0-9]{1,4}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])'
_DAILY = re.compile(r'^(?:请)?每天(?:第一次|首次)?(?:开机|启动|打开)(?:\s*Outpost)?\s*(?:后|时)[，, ]*(提醒我|帮我)\s*(\S.*)$', re.I)
_RELATIVE = re.compile(rf'^(?:请)?({_NUMBER})\s*(秒|分钟|小时)后[，, ]*(提醒我|帮我)\s*(\S.*)$')
_INTERVAL = re.compile(rf'^(?:请)?每(?:隔)?\s*({_NUMBER})?\s*(秒|分钟|小时)[，, ]*(提醒我|帮我)\s*(\S.*)$')
_CLOCK = re.compile(rf'^(?:请)?(今天|明天|后天|下周[一二三四五六日天]|每天|每周[一二三四五六日天])\s*'
                    rf'(早上|上午|下午|晚上)?\s*({_NUMBER})(?:点(半|\d{{1,2}}分?)?|[:：](\d{{2}}))'
                    r'[，, ]*(提醒我|帮我)\s*(\S.*)$')


def _number(text):
    if text.isdecimal():
        return int(text)
    digits = '零一二三四五六七八九'
    text = text.replace('两', '二')
    if '十' in text:
        tens, units = text.split('十')
        return digits.index(tens or '一') * 10 + digits.index(units or '零')
    return digits.index(text)


def _normalize(text):
    if match := _CLOCK.fullmatch(text):
        day, period, hour, minute, digital, action, content = match.groups()
        hour = _number(hour)
        if period and not 1 <= hour <= 12:
            raise ValueError('时段与小时不符')
        if period:
            hour = hour % 12 + (12 if period in ('下午', '晚上') else 0)
        minute = 30 if minute == '半' else int((minute or digital or '0').rstrip('分'))
        return f'{day} {hour:02}:{minute:02} {action}{content}'
    return text


def _weekly_order(text):
    # Complete common weekly requests only when the user has supplied no other time.
    match = re.fullmatch(r'(?:请|麻烦)?(?:你)?(?:帮我|给我)?每(?:周|星期)([一二三四五六日天]?)'
                         r'(早上|上午)?[，, ]*(?:都)?(?:帮我|给我|为我|发我)?\s*(.+)', text)
    if not match:
        return text
    day, period, body = match.groups()
    if body.startswith(('末', '内', '日后')):
        return text
    if not weekly_request(body) and not re.search(r'周报|简报|动态|进展|整理|汇总', body):
        return text
    if re.search(r'提醒|取消|暂停|不想|不用|不要|别再|如何|怎么|\?|？|定时任务|下午|晚上|凌晨|中午|周末|工作日|星期|礼拜|小时|分钟|每周', body):
        return text
    deadline = re.fullmatch(rf'(.+?)[，, ]+(?:在)?((?:上午|早上)?{_NUMBER}(?:点半?|[:：]\d{{2}}))(?:之)?前(?:给我|做好|完成|交给我|发我)?(?:就行|即可)?', body)
    if deadline:
        body, clock = deadline.groups()
    elif re.search(r'点|[:：]|之前|以后|早上|上午|明天|今天|周[一二三四五六日天]', body):
        return text
    else:
        clock = (period or '上午') + '九点'
    return '每周' + (day or '一') + clock + '帮我' + ('截止前交付 ' if deadline else '') + body


def _spoken_time(text):
    """保留原任务和提醒的区别，只有时间与动作都明确时才打开确认卡。"""
    match = re.fullmatch(
        rf'(?:麻烦你?|请你?)?\s*(过|再过|等)?\s*(半|{_NUMBER})\s*(秒钟?|分钟|个?小时)'
        r'(以后|之后|后|再)?[，, ]*(?:再)?(提醒我|提醒一下我|帮我|替我|给我)\s*(\S.*)', text)
    if not match:
        return text
    prefix, amount, unit, suffix, action, body = match.groups()
    if not (prefix or suffix) or body.startswith(('不要', '不用', '别')):
        return text
    if action == '给我' and not re.match('写|整理|列|生成|总结|做|准备|算', body):
        return text
    unit = unit.replace('秒钟', '秒').replace('个小时', '小时')
    if amount == '半':
        if unit != '小时':
            return text
        amount, unit = '30', '分钟'
    return amount + unit + '后' + ('提醒我' if action.startswith('提醒') else '帮我') + body


def _normalize_order(text):
    match = re.fullmatch(
        rf'((?:请)?(?:今天|明天|后天|下周[一二三四五六日天]|每天|每周[一二三四五六日天])\s*(?:早上|上午|下午|晚上)?\s*'
        rf'{_NUMBER}(?:点(?:半|\d{{1,2}}分?)?|[:：]\d{{2}}))\s*(之前|前)?[，, ]*'
        r'(?:给我|为我|帮我)?\s*((?:生成|整理|制作|汇总|收集|写|出一份|一份|联网|看看|找出|列出|查一下|' + report_title + r').*)', text)
    if not match:
        return text
    return match[1] + '帮我' + ('截止前交付 ' if match[2] else '') + match[3]


def schedule_order(text):
    """仅为已选定的创建操作规范化时间，不把消息改派为其他操作。"""
    text = _normalize_order(_weekly_order(_spoken_time(text.strip().rstrip('。'))))
    if repeated_order(text, datetime.now(SHANGHAI)) or any(pattern.fullmatch(text) for pattern in (_CLOCK, _RELATIVE, _INTERVAL, _DAILY, _ORDER)):
        return text
    return None


def execution_summary(rows, *, titles=True, desktop=True):
    """Present actual occurrences, not the current plan state or inferred receipt."""
    labels = {'completed': '已完成', 'failed': '失败', 'partial': '部分完成', 'missed': '错过',
              'reminded': '已记录提醒', 'pending': '等待', 'running': '执行中', 'cancelled': '已取消'}
    notices = {'pending': '待通知', 'queued': '正在通知', 'suppressed': '未弹窗',
               'failed': '桌面通知失败', 'unknown': '通知结果未知', 'unavailable': '桌面通知不可用',
               'shown': '已提交通知', 'not_requested': '未请求桌面通知'}
    lines = []
    for row in rows:
        status = labels.get(row['status'], '待核对')
        if row['status'] == 'pending' and row['reason'] == 'waiting_for_previous_occurrence':
            status = '已排队，等待同一计划的前一期结束'
        parts = [datetime.fromtimestamp(row['due'], SHANGHAI).strftime('%m-%d %H:%M')]
        if titles:
            parts.append(' '.join((row.get('title') or '未命名计划').split()))
        parts.append(status)
        if desktop and (row['status'] == 'reminded' or row.get('notice') not in (None, 'not_requested')):
            parts.append(notices.get(row.get('notice'), '通知结果待核对'))
        lines.append(' · '.join(parts))
    return ('执行记录 · 北京时间\n' + '\n'.join(lines)) if lines else '暂无执行记录。'


def schedule_request(control, prompt):
    action = control['target'].partition('.')[2]
    if action == 'create':
        request = schedule_order(prompt)
        if request is None:
            raise ValueError(HELP)
        return request
    if action == 'list':
        return ''
    if action in ('recovery', 'budget', 'recent'):
        return action
    command = 'budget' if action == 'limit' else action
    return f"{command} {control['reference']}" + (' ' + control['quote'] if control.get('quote') else '')


def _due(match, now):
    day, hour, minute, second, _, _ = match.groups()
    due = now.replace(hour=int(hour), minute=int(minute), second=int(second or 0), microsecond=0)
    if day in ('今天', '明天', '后天'):
        return due + timedelta(days=('今天', '明天', '后天').index(day)), None
    if day.startswith('下周'):
        target = '一二三四五六日'.index(day[-1].replace('天', '日'))
        days = (target - now.weekday()) % 7 or 7
        return due + timedelta(days=days), None
    if day == '每天':
        return due + timedelta(days=due <= now), 86400
    if day.startswith('每周'):
        target = '一二三四五六日'.index(day[-1].replace('天', '日'))
        due += timedelta(days=(target - now.weekday()) % 7)
        return due + timedelta(days=7 if due <= now else 0), 604800
    return datetime.fromisoformat(day).replace(hour=due.hour, minute=due.minute, second=due.second, tzinfo=SHANGHAI), None


def _fixed_rule(due, repeat):
    rule = {'schedule_mode': 'daily' if repeat == 86400 else 'weekly',
            'schedule_time': due.strftime('%H:%M'), 'timezone': SHANGHAI.key}
    if repeat == 604800:
        rule['schedule_weekday'] = due.weekday()
    return rule


def repeated_order(text, now):
    match = re.fullmatch(rf'(?:请)?(工作日|每个工作日|周一至周五|每月({_NUMBER})[日号]|每周[一二三四五六日天](?:[、,，和]?(?:周)?[一二三四五六日天])+)(.+)', text)
    if not match:
        return None
    prefix, day, rest = match.groups()
    clock = _ORDER.fullmatch(_normalize('每天' + rest))
    if not clock or clock[4]:
        return None
    rule = {'timezone': SHANGHAI.key, 'schedule_time': f'{int(clock[2]):02}:{int(clock[3]):02}'}
    if day:
        number = _number(day)
        if not 1 <= number <= 31:
            raise ValueError('请指定 1 到 31 日')
        rule.update(schedule_mode='monthly', schedule_day=number)
    elif prefix.startswith('每周'):
        days = ['一二三四五六日'.index(c) for c in prefix.replace('天','日') if c in '一二三四五六日']
        rule.update(schedule_mode='weekly', schedule_weekdays=sorted(set(days)))
    else:
        rule.update(schedule_mode='weekdays')
    _, due = CalendarTasks.prepare_rule(rule, now.timestamp())
    return rule, datetime.fromtimestamp(due, SHANGHAI), 'reminder' if clock[5]=='提醒我' else 'task', clock[6].strip()


def calendar_order(text, now):
    """把明确的迟到限制交给调度器，而不是交给到期后的执行模型。"""
    window = 3600
    if match := re.fullmatch(
        rf'(.+?)[，, ]+(?:如果)?(?:晚了?|迟到|延迟)(?:超过)?\s*({_NUMBER})\s*(分钟|小时)'
        r'(?:就)?(?:跳过|不用提醒(?:我)?|别提醒(?:我)?|不用执行|不执行)(?:了)?[。！!]?\s*', text
    ):
        text = match[1]
        window = _number(match[2]) * (60 if match[3] == '分钟' else 3600)
        if not 60 <= window <= 7 * 86400:
            raise ValueError('补跑窗口应为一分钟到七天。')
    rule, due, kind, body = conversation_order(text, now)
    return rule, due, kind, body, window


def conversation_order(text, now):
    request = schedule_order(text)
    if not request:
        raise ValueError(HELP)
    if repeated := repeated_order(request, now):
        return repeated
    interval_rule = False
    if match := _INTERVAL.fullmatch(request):
        amount = _number(match[1] or '一') * {'秒':1, '分钟':60, '小时':3600}[match[2]]
        if amount < 60:
            raise ValueError('重复周期至少为一分钟。')
        due, repeat, action, body = now + timedelta(seconds=amount), amount, match[3], match[4]
        interval_rule = True
        count = None
        if limit := re.fullmatch(rf'(.+?)[，, ]+(?:总共|一共|共|只)(?:执行|运行|提醒|做|发|写)?\s*({_NUMBER})\s*次', body):
            body, count = limit[1], _number(limit[2])
            if count < 1:
                raise ValueError('执行次数至少为一次。')
    elif match := _RELATIVE.fullmatch(request):
        amount = _number(match[1]) * {'秒':1, '分钟':60, '小时':3600}[match[2]]
        due, repeat, action, body = now + timedelta(seconds=amount), None, match[3], match[4]
    elif match := _ORDER.fullmatch(_normalize(request)):
        due, repeat = _due(match, now)
        action, body = match[5], match[6]
    else:
        raise ValueError(HELP)
    if due <= now or (not interval_rule and repeat in (86400, 604800) and due.second):
        raise ValueError('请指定未来时间，重复任务请精确到分钟。')
    if interval_rule:
        rule = {'schedule_mode':'interval', 'start_at':due.isoformat(), 'repeat_seconds':repeat}
        if count is not None:
            rule['repeat_count'] = count
    else:
        rule = _fixed_rule(due, repeat) if repeat else {'schedule_mode':'once', 'start_at':due.isoformat()}
    return rule, due, 'reminder' if action=='提醒我' else 'task', body.strip()
