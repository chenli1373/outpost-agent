"""Task cards for the local calendar."""

import re
from datetime import datetime, timedelta
from uuid import uuid4
from urllib.parse import urlencode

from ...skills.scheduled.repository_counts import MAX_REQUESTS, PAGES
from ...skills.scheduled.catalog import SOURCES, report_options, preview_options
from ...skills.scheduled.profiles import weekly_request, combined, report_title
from ...application.legacy_reports import REPORT_MODULES, SHANGHAI, WEEKLY_TITLE, next_weekly


HELP = ('用「明天 09:00 提醒我交材料」「每天 09:00 帮我整理今日计划」或'
        '「每周一上午九点帮我用 $brief 整理计划」。说“有没有漏掉的任务”查进度，'
        '也可以说“查看计划 1”“暂停计划 1”或“恢复计划 1”。')
_ORDER = re.compile(r'^(?:请)?\s*(今天|明天|后天|下周[一二三四五六日天]|每天|每周[一二三四五六日天]|\d{4}-\d{2}-\d{2})\s*'
                    r'(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?\s*[，,]?\s*(提醒我|帮我)(\S.*)$')
_CONTROL = re.compile(r'^(查看(?:记录)?|暂停|恢复|取消|立即运行)\s*(?:定时任务|计划)\s*[#＃]?\s*(\d{1,12})$')
_STATES = {'active': '有效', 'paused': '已暂停', 'cancelled': '已取消', 'pending': '排队', 'running': '执行中',
           'reminded': '已记录提醒', 'missed': '已错过', 'partial': '部分完成', 'failed': '失败', 'completed': '完成'}


_REASONS = {'source_unavailable': '数据源已变更或不可用，请重新确认计划。',
            'source_failed': '读取材料失败，请检查数据源后再试。',
            'waiting_for_parent': '等待前置计划当期完成', 'script_failed': '脚本执行失败，请检查版本、沙箱和输出',
            'skill_unavailable': '原 Skill 不再可用，请重新确认版本', 'waiting_for_source': '等待本期数据采集',
            'waiting_for_budget': '自动任务额度不足，等待可用额度。可说“查看定时任务额度”',
            'window_elapsed_waiting_for_budget': '补跑窗口内未取得自动模型额度',
            'window_elapsed': '已过允许补做的时间，本次跳过', 'authorization_expired': '授权已过期',
            'offline_occurrences_coalesced': '有多期到期，旧的已跳过，只安排最近一期', 'delayed': '已延迟',
            'model_unavailable': '原模型不可用', 'plan_cancelled': '计划已取消',
            'cancelled': '执行已停止，未自动重做。请先核对已有结果，以免重复操作。',
            'interrupted': '执行中断，未自动重做。请先核对已有结果，以免重复操作。', 'report_save_failed': '保存报告失败',
            'time_limit_or_plan_revoked': '达到执行时限或计划已暂停、撤回'}


_NUMBER = r'(?:[0-9]{1,4}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])'
_DAILY = re.compile(r'^(?:请)?每天(?:第一次|首次)?(?:开机|启动|打开)(?:\s*Outpost)?\s*(?:后|时)[，, ]*(提醒我|帮我)\s*(\S.*)$', re.I)
_RELATIVE = re.compile(rf'^(?:请)?({_NUMBER})\s*(秒|分钟|小时)后[，, ]*(提醒我|帮我)\s*(\S.*)$')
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


def _report_options(text):
    return report_options(text, _NUMBER, _number)


def calendar_intent(text):
    text = text.strip().rstrip('。')
    if re.fullmatch(r'(?:请)?(?:帮我)?(?:创建|订阅|开启)\s*github\s*[与和、&+]\s*ai\s*(?:技术)?周报', text, re.I):
        return 'weekly'
    if match := re.fullmatch(r'(?:请)?(?:帮我)?(?:订阅|创建|开启)\s*((?!每周).{1,60}周报)', text, re.I):
        return '每周一上午九点帮我生成' + match[1]
    text = _normalize_order(_weekly_order(_spoken_time(text)))
    if match := re.fullmatch(r'(开启|关闭)周报\s*[#＃]?(\d{1,12})\s*的?\s*github\s*采集', text, re.I):
        return f'github {"on" if match[1] == "开启" else "off"} {match[2]}'
    if re.fullmatch(r'(?:查看)?github\s*(?:采集状态|增长榜状态)', text, re.I):
        return 'github'
    if match := re.fullmatch(r'(?:请)?(?:帮我)?(?:把)?(?:每天的?|每日的?)?(?:自动任务|定时任务)(?:的)?额度(?:设为|设置为|改为|改成|调到)\s*([1-9]\d{0,8})\s*次?', text):
        return f'budget {match[1]}'
    if text in ('查看定时任务额度', '查看自动任务额度'):
        return 'budget'
    if _CLOCK.fullmatch(text) or _RELATIVE.fullmatch(text) or _DAILY.fullmatch(text):
        return text
    query = re.sub(r'\s+', '', text).rstrip('。？?!！')
    query = re.sub(r'^(?:麻烦|请)?(?:你)?(?:帮我|给我)?(?:看看|看一下|查查|查一下|查看|列出|显示)?', '', query)
    if re.fullmatch(r'(?:我的|我有哪些|有哪些)?(?:定时任务|定时计划|定时提醒)(?:列表|有哪些|都有哪些|执行情况|怎么样了|进度)?', query):
        return ''
    if re.fullmatch(r'(?:刚刚?|今天)?(?:开机|重启|关机|离线)?(?:后|期间)?[，,]?(?:有没有|有|有哪些|哪些|都有哪些)?'
                    r'(?:什么|哪些)?(?:漏掉|遗漏|错过|没做完|没执行|没完成|补做|补跑|延迟|没跑)了?的?(?:定时)?(?:任务|计划|提醒)(?:吗|了没)?'
                    r'|(?:定时任务|任务|计划|提醒)(?:有没有|有)?(?:漏掉|错过|补做|补跑|没执行|没完成)的?(?:吗|了没)?'
                    r'|(?:重启|开机)后[，,]?(?:定时)?任务(?:都)?(?:怎么样了|执行了吗|做完了吗)', query):
        return 'recovery'
    if match := re.fullmatch(r'(?:第)?(?:计划|定时任务|定时提醒)[#＃]?(\d{1,12})号?(?:执行了吗|做完了吗|怎么没执行|怎么样了|的?执行记录|的?进度)', query):
        return f'history {match[1]}'
    if match := re.fullmatch(r'(?:请)?(?:帮我)?(?:现在|马上|立即)?(?:执行|运行|重跑|重新执行|再跑一次)(?:一下)?(?:计划|定时任务)[#＃]?(\d{1,12})', text.replace(' ', '')):
        return f'run {match[1]}'
    if match := _CONTROL.fullmatch(text):
        action = {'查看': 'history', '查看记录': 'history', '暂停': 'pause', '恢复': 'resume', '取消': 'cancel', '立即运行': 'run'}[match[1]]
        return f'{action} {match[2]}'
    if _ORDER.fullmatch(text) or text.rstrip('。') in ('创建 ' + WEEKLY_TITLE, '创建' + WEEKLY_TITLE):
        return text.rstrip('。')
    if match := re.fullmatch(r'补做(?:技术)?周报\s*[#＃]?([0-9]{1,12})\s+(\d{4}-\d{2}-\d{2})\s+(GitHub 增长榜|AI 动态速览|AI 前沿技术精讲)', text):
        module = next(key for key, title in REPORT_MODULES.items() if title == match[3])
        return f'supplement {match[1]} {match[2]} {module}'
    if match := re.fullmatch(r'补做(?:技术)?周报\s*[#＃]?([0-9]{1,12})\s+(\d{4}-\d{2}-\d{2})', text):
        return f'run {match[1]} {match[2]}'
    if match := re.fullmatch(r'修改(?:定时任务|计划)\s*[#＃]?([0-9]{1,12})\s*的?\s*(时间|内容)\s*(?:为|成)\s*(.+)', text):
        return f'{"time" if match[2] == "时间" else "text"} {match[1]} {match[3]}'
    return None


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


def _preview(call_api, due, display):
    info = call_api('/runtime/schedules/weekly-preview?' + urlencode({'due': due.isoformat()}))
    display(f"统计 {info['first'][:10]} 00:00 至 {info['end'][:10]} 00:00（北京时间，不含结束时刻）")
    coverage = '；'.join(info['problems']) or f"两端可核对 {info['coverage']} 个仓库"
    display(f'GitHub 增长榜 · {coverage}')
    if not info['coverage']:
        display('生成时仍无可比数据将跳过排名，AI 动态与技术精讲照常检索。')


def _budget(call_api, display):
    usage = call_api('/model-budget')
    if usage['limit'] is None:
        display('还没设置每天可自动调用模型的次数。需要模型的计划会等待，普通提醒不受影响。可以说“把每天的自动任务额度设为 5 次”。')
    else:
        display(f"今日自动模型调用 {usage['used']} / {usage['limit']} 次 · 所有自动任务共享")


def _local_time(value):
    return datetime.fromtimestamp(value, SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')


def _show_plans(plans, display, *, recovery):
    if not plans:
        display('还没有定时任务。可以说“明天早上九点提醒我交材料”。')
        return
    now = datetime.now(SHANGHAI).timestamp()
    if recovery:
        missed = sum(p.get('last_missed') is not None for p in plans)
        display(f'共 {len(plans)} 项定时安排，其中 {missed} 项曾错过执行时间。' if missed else '没有因错过时间而跳过的记录。')
        attention = sum(p.get('latest', {}).get('status') in ('failed', 'partial', 'pending', 'running') for p in plans)
        if attention:
            display(f'有 {attention} 项还没全部完成，请看下方进度。')
        display('每项显示最近一次结果 · 北京时间')
    else:
        display('定时任务 · 北京时间')
    for plan in plans:
        spec, number, state, due = plan['spec'], plan['id'], plan['state'], plan['due']
        last = plan.get('latest')
        if state == 'cancelled':
            next_step = '已取消'
        elif now >= spec['expires']:
            next_step = '授权已到期，如需继续请重新安排'
        elif state == 'paused':
            next_step = f'已暂停，可说“恢复计划 {number}”'
        elif due is None or due >= spec['expires']:
            next_step = '没有后续安排'
        elif due <= now:
            next_step = '已到时间，等待检查'
        elif spec.get('daily_available'):
            next_step = '每天首次在线时执行'
        else:
            next_step = '下次 ' + _local_time(due)
        display(f"#{number} {spec['title']} · {next_step}")
        if last:
            status = last['status']
            timing = '手动安排' if last['queued_at'] is not None else '原定'
            if last['daily'] and last['queued_at'] is None:
                timing = '首次在线执行 · 日期'
                stamp = _local_time(last['due'])[:10]
            else:
                stamp = _local_time(last['due'])
            details = [f'{timing} {stamp}', _STATES.get(status, status)]
            if last['started'] is not None:
                verb = '记录' if status == 'reminded' else '开始'
                details.append(f"实际{verb} {_local_time(last['started'])}")
            if (last['started'] is not None and not last['daily'] and last['queued_at'] is None
                    and (delay := int(last['started']) - int(last['due'])) >= 5):
                details.append(f'晚了 {delay // 60} 分钟' if delay >= 60 else f'晚了 {delay} 秒')
            if last['delivery'] == 'local':
                details.append('本机已保存')
            if last['notice'] in ('failed', 'unavailable', 'unknown'):
                details.append('通知结果未知' if last['notice'] == 'unknown' else '桌面未能通知')
            display('  ' + ' · '.join(details))
            if (reason := last['reason']) and reason != 'delayed':
                display('  ' + _REASONS.get(reason, '本次没有正常完成，请查看执行记录。'))
                if (reason in ('cancelled', 'interrupted') and status == 'failed' and state == 'active'
                        and spec['kind'] != 'weekly' and now < spec['expires']):
                    display(f'  如需从头再做，可说“重新执行计划 {number}”，确认后才会运行。')
            if recovery and plan.get('last_missed') is not None and plan['last_missed'] != last['due']:
                display(f"  另有错过的安排，最近一次记录在 {_local_time(plan['last_missed'])}")
            if status in ('missed', 'failed', 'partial', 'pending') or recovery:
                display(f'  说“查看计划 {number}”看详细记录。')
        if not recovery:
            if skill := spec.get('skill') or spec.get('transform'):
                display(f"  Skill · {skill['alias']} · {skill['digest'][:12]} · " + ('断网脚本' if skill['script'] else '模型'))
            if parent := spec.get('after_plan'):
                display(f'  等待同日计划 #{parent} 完成')
            if source := spec.get('report_source'):
                display('  本地报告 · ' + (SOURCES[source].label if source in SOURCES else '数据源已不可用'))
            if spec['kind'] == 'weekly':
                display('  GitHub 自动采集 · ' + ('已授权' if spec.get('github_stars') else '未授权'))
    if not recovery:
        display(HELP)


def show_calendar(call_api, request, *, display, confirm):
    path = '/runtime/schedules'
    if match := re.fullmatch(r'github (on|off) (\d{1,12})', request):
        enabled, number = match[1] == 'on', match[2]
        label = '开启' if enabled else '关闭'
        display(f'{label}周报 #{number} 的 GitHub 采集 · 不改动其他周报授权')
        if enabled:
            display('在计划有效期内每日最多 60 次查询（优先用 GITHUB_TOKEN，未配置时匿名），保留 8 周快照和长期上榜依据。')
        if confirm():
            result = call_api(f'{path}/{number}/github', method='PUT', body={'enabled': enabled, 'confirmed': True})
            display(f"周报 #{number} · {_STATES[result['state']]} · 已{label}采集授权")
        return
    if request == 'github':
        info = call_api(path + '/github')
        display('GitHub 采集 · ' + ('启用' if info['active'] else '未启用'))
        if info.get('auth_failed'):
            display('认证失败，已停止采集。请更新 .env 中的 GITHUB_TOKEN 并重启。')
        elif info.get('token_configured'):
            display('已配置 GITHUB_TOKEN · 仅查询公开仓库')
        else:
            display('匿名查询 · 可在 .env 配置 GITHUB_TOKEN 后重启')
        display(f"候选 {info['pool']:,} 个 · 日快照 {info.get('sample_days', 0)} 份 · 旧版周快照 {info['weeks']} 份 · 数据库 {info['size']/1_000_000:.2f} MB")
        run = info['sweep']
        if run:
            display(f"{_time(run['day'])[:10]} · 进度 {run['page']}/{PAGES} 页 · 缺 {run['skipped']} 页 · "
                    f"请求 {run['requests']}/{MAX_REQUESTS} 次")
            if run['error']:
                display(f"最近请求未成功 · {run['error']}")
            if run['requests'] >= MAX_REQUESTS and (run['page'] < PAGES or info['deferred']):
                display('今日请求额度已用完，明天重新采集。')
            elif info['active'] and not info.get('auth_failed') and (run['page'] < PAGES or info['deferred']) and run['error']:
                display(f"下一次请求不早于 {_time(run['next_at'])}")
            if info['active'] and info['deferred'] and run['requests'] < MAX_REQUESTS:
                display(f"常规分页结束后，剩余额度内尝试补采 {info['deferred']} 页。")
        display('用「开启周报 1 的 GitHub 采集」或「关闭周报 1 的 GitHub 采集」管理对应计划。')
        display('独立任务在每天首次启动服务时采集。旧版组合周报仍使用周一零点快照。')
        return
    if match := re.fullmatch(r'budget(?:\s+([1-9]\d{0,8}))?', request):
        _budget(call_api, display)
        if match[1]:
            display(f'将所有自动任务的每日共享额度调整为 {match[1]} 次，等待额度的任务可能立即开始。')
            if confirm():
                call_api('/model-budget', method='PUT', body={'daily_model_limit': int(match[1])})
                _budget(call_api, display)
        return
    if request in ('', 'recovery'):
        _show_plans(call_api(path), display, recovery=request == 'recovery')
        return
    if match := re.fullmatch(r'supplement ([0-9]{1,12}) (\d{4}-\d{2}-\d{2}) (github|news|deep_dive)', request):
        number, date, module = match.groups()
        due = datetime.fromisoformat(date).replace(hour=9, tzinfo=SHANGHAI)
        _preview(call_api, due, display)
        display(f'补做周报 #{number} · {date} · {REPORT_MODULES[module]} · 沿用该期剩余额度')
        if confirm():
            result = call_api(f'{path}/{number}/supplement', method='POST', body={
                'due': due.isoformat(), 'module': module, 'confirmed': True})
            display(f"{REPORT_MODULES[result['module']]} · {_STATES.get(result['status'], result['status'])}")
        return
    if match := re.fullmatch(r'(time|text|run)\s+([0-9]{1,12})(?:\s+(.+))?', request):
        action, number, value = match.groups()
        if action == 'run':
            due = datetime.fromisoformat(value).replace(hour=9, tzinfo=SHANGHAI) if value else None
            plan = next((p for p in call_api(path) if p['id'] == int(number)), None)
            if plan and plan['spec']['kind'] == 'weekly':
                due = due or datetime.fromtimestamp(next_weekly(datetime.now(SHANGHAI).timestamp()) - 604800, SHANGHAI)
                _preview(call_api, due, display)
                _budget(call_api, display)
            if not plan:
                display('没有找到这个计划。说“查看定时任务”核对编号。')
                return
            display(f"运行计划 #{number} · {plan['spec']['title']}")
            if plan['spec']['kind'] != 'weekly' and plan.get('latest', {}).get('reason') in ('interrupted', 'cancelled'):
                display('上次执行中断，请先核对已有结果。确认后会从头执行。')
            display('  ' + (f'指定周报 {_time(due.timestamp())}' if due else '沿用原授权与预算'))
            if confirm():
                result = call_api(f'{path}/{number}/run', method='POST', body={
                    'confirmed': True, 'request_key': uuid4().hex, 'weekly_due': due.isoformat() if due else None})
                display(f"#{number} · {_local_time(result['due'])} · {_STATES.get(result['status'], result['status'])}")
            else:
                display('已取消，没有重新执行。')
            return
        if not value:
            display('请提供新的时间或任务内容。')
            return
        if action == 'time':
            now = datetime.now(SHANGHAI)
            match_time = _ORDER.fullmatch(_normalize(value + ' 提醒我占位'))
            if match_time is None:
                display('请用明确的一次时间，例如「明天 08:30」。周期沿用现有设置。')
                return
            due, repeat = _due(match_time, now)
            if repeat is not None:
                display('请给出下一次的日期和时间。周期沿用现有设置。')
                return
            description, values = _time(due.timestamp()), {'due': due.isoformat()}
        else:
            plan = next((p for p in call_api(path) if p['id'] == int(number)), None)
            if plan and plan['spec']['kind'] == 'task':
                spec = plan['spec']
                proposed = _report_options(value) or {}
                if (spec.get('report_source') != proposed.get('report_source') or
                        ('limit' in proposed and proposed['limit'] != spec['limit'])):
                    display('新要求涉及不同的数据源或排名范围，请创建新计划并核对授权。原计划未修改。')
                    return
            description, values = value, {'text': value}
        display(f'修改未来计划 #{number} · {description} · 数据源、范围及授权保持不变')
        if confirm():
            call_api(f'{path}/{number}', method='PATCH', body=values | {'confirmed': True})
            display(f'计划 #{number} 已更新。')
        return
    if match := re.fullmatch(r'(history|pause|resume|cancel)\s+([0-9]{1,12})', request):
        action, number = match.groups()
        if action != 'history':
            fields = {}
            if action == 'cancel':
                display(f'取消计划 #{number} 的未来调度，保留历史记录。')
                if not confirm():
                    return
                fields = {'body': {'confirmed': True}}
            plan = call_api(f'{path}/{number}/{action}', method='POST', **fields)
            display(f"计划 #{number} · {_STATES[plan['state']]}")
            return
        history = call_api(f'{path}/{number}')
        if not history:
            display(f'计划 #{number} 暂无执行记录。说“查看定时任务”核对编号和时间。')
        for run in history:
            delivery = {'local': '本机已留存', 'pending': '等待交付', 'not_delivered': '未交付'}
            display(f"{_local_time(run['due'])} · {_STATES.get(run['status'], run['status'])} · "
                    f"{delivery.get(run['delivery'], run['delivery'])}")
            if run['reason']:
                display(f"  {_REASONS.get(run['reason'], '未能正常完成，请核对任务记录。')}")
            notice = {'queued': '正在通知', 'shown': '已通知', 'failed': '通知失败',
                      'unknown': '通知结果未知', 'unavailable': '桌面通知不可用'}
            if run['notice'] in notice:
                display(f"  {notice[run['notice']]}")
            if run['started'] is not None:
                display(f"  实际开始 {_local_time(run['started'])}")
            if run['task_id'] is not None:
                display(f"  模型 {run['model_calls']} 次 · 工具 {run['tool_calls']} 次 · /tasks {run['task_id']} 查看记录")
            if run['module']:
                display(f"  补充 {REPORT_MODULES[run['module']]} · 原期次 {_time(run['parent_due'])}")
            if run['modules']:
                labels = _STATES | {'empty': '未发现合格内容', 'insufficient': '数据不足'}
                for key, status in run['modules'].items():
                    display(f'  {REPORT_MODULES.get(key, "任务报告")} · {labels.get(status, status)}')
            if run['files']:
                for filename in run['files'].values():
                    display(f'  {filename}')
        return
    now = datetime.now(SHANGHAI)
    request = _normalize_order(request)
    if request in ('weekly', '创建 ' + WEEKLY_TITLE, '创建' + WEEKLY_TITLE):
        display('旧版组合计划已停止新建。请为每份报告分别创建计划。')
        return
    elif match := _DAILY.fullmatch(request):
        due, repeat = now.replace(hour=0, minute=0, second=0, microsecond=0), 86400
        kind = 'reminder' if match[1] == '提醒我' else 'task'
        text = match[2].strip()
    elif match := _RELATIVE.fullmatch(request):
        seconds = _number(match[1]) * {'秒': 1, '分钟': 60, '小时': 3600}[match[2]]
        due, repeat = now + timedelta(seconds=seconds), None
        kind = 'reminder' if match[3] == '提醒我' else 'task'
        text = match[4].strip()
    elif match := _ORDER.fullmatch(_normalize(request)):
        due, repeat = _due(match, now)
        kind = 'reminder' if match[5] == '提醒我' else 'task'
        text = match[6].strip()
    else:
        display(HELP)
        return
    daily = bool(_DAILY.fullmatch(request))
    if due <= now and not daily:
        display('这个时间已经过去，请重新指定。')
        return
    deadline = None
    if kind == 'task' and text.startswith('截止前交付 '):
        text = text.removeprefix('截止前交付 ')
        deadline = due
        due = max(now + timedelta(seconds=30), deadline - timedelta(minutes=30))
        if due >= deadline:
            display('请再留一点时间确认计划。')
            return
    if kind == 'task' and combined(re.split('[：:]', text, 1)[0]):
        display('这些任务使用不同的数据源，请分开创建，以便独立授权和交付。')
        return
    extra = {'daily_available': True} if daily else {}
    if match := re.fullmatch(r'(?:等|等待)(?:计划|定时任务)\s*[#＃]?(\d{1,12})\s*完成后[，, ]*(.+)', text):
        extra['after_plan'] = int(match[1])
        text = match[2]
    script = False
    if kind == 'task' and (match := re.fullmatch(
            r'(?:使用|用|调用)?\s*(?:(脚本|技能|Skill)\s*\$?|\$)([a-z0-9][a-z0-9_-]{0,99})[，, ]+(.+)', text, re.I)):
        script = match[1] == '脚本'
        extra['skill'] = call_api(path + '/skill?' + urlencode({'alias': match[2], 'script': script}))
        text = match[3].strip()
    elif kind == 'task' and re.search(r'\$[a-zA-Z_]|^(?:用|使用|调用)(?:技能|脚本|Skill)\s*[a-zA-Z]', text):
        display('请把 Skill 放在任务要求前，例如「每天上午九点帮我用 $brief 整理今日计划」。')
        return
    options = _report_options(text) if kind == 'task' and not script else None
    if kind == 'task' and not extra.get('skill'):
        provided = options and options['report_source'] == 'provided'
        request_text = re.split('[：:]', text, 1)[0] if provided else text
        choices = call_api(path + '/suggestions?' + urlencode({'text': request_text})).get('choices', [])
        offline = re.search(r'不要联网|无需联网|禁止联网|不联网|仅本地|离线|搜索本地|搜索我的', text)
        choices = [c for c in choices if (c['source'] == 'provided') == bool(provided)
                   and not (offline and c['source'] and (SOURCES[c['source']].network or SOURCES[c['source']].collector))
                   and (not options or c['source'] == options['report_source'])]
        if len(choices) > 1:
            display('有几种做法，请选一种。全部跳过会取消本次创建。')
            for choice in choices:
                display(f"使用「{choice['title']}」({choice['skill']['alias']})？")
                if confirm():
                    choices = [choice]
                    break
            else:
                display('已取消，没有创建定时任务。')
                return
        if choices:
            match = choices[0]
            extra['skill'] = match['skill']
            display(f"按「{match['title']}」整理，确认前可以取消。")
            if match.get('sections'):
                display('报告栏目 · ' + '、'.join(match['sections']))
            if match['source'] and not options:
                options = {'report_source': match['source']}
    if extra.get('skill') and options and not SOURCES[options['report_source']].custom_skill:
        display('此数据源已有独立处理流程，请单独创建计划。')
        return
    if options and SOURCES[options['report_source']].collector:
        if not extra.get('skill'):
            display('本机没有匹配的采集技能。请先安装，再用刚才的话创建计划。没有启动采集。')
            return
        extra['processor'] = call_api(path + '/skill?' + urlencode({'alias': extra['skill']['alias'], 'script': True}))
        if extra['processor']['version'] != extra['skill']['version']:
            display('技能刚刚更新，请重新确认计划。')
            return
        options.setdefault('limit', 5)
        options.setdefault('wait_seconds', 1200)
    if options:
        options['period_days'] = 1 if '日报' in text or (repeat == 86400 and '周报' not in text) else 7
        if deadline and 'wait_seconds' in options:
            options['wait_seconds'] = max(0, int((deadline - due).total_seconds()) - 600)
    alias = None
    if kind != 'reminder' and not script:
        model = call_api('/runtime/models').get('current') or {}
        alias = model.get('alias')
        if not alias:
            display('请先设置可用模型。')
            return
    expires = due + timedelta(days=30 if repeat else 1)
    network = bool(options and SOURCES[options['report_source']].network)
    window = 86400 if options or daily else 3600
    model_calls = 8 if network else 2
    tool_calls = 8 if network else 0
    display(f'定时任务确认 · {text}')
    if daily:
        display('确认后执行今天这期。以后每天北京时间零点起，Outpost 首次在线时执行一次，整天离线则跳过。')
    else:
        display(f'首次 {_local_time(due.timestamp())} · 北京时间 · '
                + {None: '一次', 86400: '每天', 604800: '每周'}[repeat])
    display(f'授权至 {_local_time(expires.timestamp())} · 结果保存在本机')
    if not daily:
        display(f'关机时不会执行。重新打开 Outpost 时，在原定时间后 {window // 3600} 小时内可补做一次，到期就跳过。')
    if parent := extra.get('after_plan'):
        display(f'等待北京时间同日计划 #{parent} 成功，超出补跑窗口则跳过，不读取前置任务内容。')
    if binding := extra.get('skill'):
        display(f"固定已安装 Skill · {binding['alias']} · {binding['digest'][:12]}")
        if script:
            display('断网沙箱运行 scripts/schedule.cjs，读取任务要求和本计划上期状态，保存新状态和本地报告。无需模型，取消计划时清除状态。')
        elif processor := extra.get('processor'):
            display(f"同时使用该版本的采集和处理脚本 · 断网沙箱 {processor['image'][:19]}")
        else:
            display('向模型提供此版本的技能正文、验收要求和任务要求，不执行包内脚本。')
    if alias:
        display(f'模型 {alias} · 每期最多 {model_calls} 次模型调用、{tool_calls} 次网页工具调用、300 秒')
        _budget(call_api, display)
    if deadline:
        display(f'目标是北京时间 {_local_time(deadline.timestamp())} 前完成。关机或资料不足时，可能推迟。')
    if options:
        display('按期保存 HTML 和 Markdown 到本机，不自动发送报告。')
        for line in preview_options(text, options, custom=bool(extra.get('skill'))):
            display(line)
    elif 'skill' not in extra:
        display('资料与工具范围 无')
    if not confirm():
        display('已取消，没有创建定时任务。')
        return
    plan = call_api(path, method='POST', body={'kind': kind, 'text': text, 'due': due.isoformat(),
                    'repeat_seconds': repeat, 'expires': expires.isoformat(), 'window': window,
                    'model_alias': alias, 'model_calls': model_calls, 'tool_calls': tool_calls,
                    'network': network, **extra, **(options or {}),
                    'creation_key': uuid4().hex, 'confirmed': True})
    display(f"计划 #{plan['id']} 已保存。说“查看计划 {plan['id']}”看结果，或“取消计划 {plan['id']}”停止后续安排。")


def _time(value):
    return datetime.fromtimestamp(value, SHANGHAI).isoformat(timespec='seconds')
