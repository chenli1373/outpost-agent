"""CLI compatibility for authorized legacy reports and collection status."""
import re
from datetime import datetime
from urllib.parse import urlencode

from ...application.legacy_reports import REPORT_MODULES, SHANGHAI
from ...skills.scheduled.repository_counts import MAX_REQUESTS, PAGES


def _preview(call_api, due, display):
    info = call_api('/runtime/schedules/weekly-preview?' + urlencode({'due': due.isoformat()}))
    display(f"统计 {info['first'][:10]} 00:00 至 {info['end'][:10]} 00:00（北京时间，不含结束时刻）")
    coverage = '；'.join(info['problems']) or f"两端可核对 {info['coverage']} 个仓库"
    display(f'GitHub 增长榜 · {coverage}')
    if not info['coverage']:
        display('生成时仍无可比数据将跳过排名，AI 动态与技术精讲照常检索。')


def intent(text):
    if re.fullmatch(r'(?:请)?(?:帮我)?(?:创建|订阅|开启)\s*github\s*[与和、&+]\s*ai\s*(?:技术)?周报', text, re.I):
        return 'weekly'
    if match := re.fullmatch(r'(开启|关闭)周报\s*[#＃]?(\d{1,12})\s*的?\s*github\s*采集', text, re.I):
        return f'github {"on" if match[1] == "开启" else "off"} {match[2]}'
    if re.fullmatch(r'(?:查看)?github\s*(?:采集状态|增长榜状态)', text, re.I):
        return 'github'
    if match := re.fullmatch(r'补做(?:技术)?周报\s*[#＃]?([0-9]{1,12})\s+(\d{4}-\d{2}-\d{2})\s+(GitHub 增长榜|AI 动态速览|AI 前沿技术精讲)', text):
        module = next(key for key, title in REPORT_MODULES.items() if title == match[3])
        return f'supplement {match[1]} {match[2]} {module}'
    if match := re.fullmatch(r'补做(?:技术)?周报\s*[#＃]?([0-9]{1,12})\s+(\d{4}-\d{2}-\d{2})', text):
        return f'run {match[1]} {match[2]}'


def handle(call_api, request, display, confirm, states, _time):
    path = '/runtime/schedules'
    if match := re.fullmatch(r'github (on|off) (\d{1,12})', request):
        enabled, number = match[1] == 'on', match[2]
        label = '开启' if enabled else '关闭'
        display(f'{label}周报 #{number} 的 GitHub 采集 · 不改动其他周报授权')
        if enabled:
            display('在计划有效期内每日最多 60 次查询（优先用 GITHUB_TOKEN，未配置时匿名），保留 8 周快照和长期上榜依据。')
        if confirm():
            result = call_api(f'{path}/{number}/github', method='PUT', body={'enabled': enabled, 'confirmed': True})
            display(f"周报 #{number} · {states[result['state']]} · 已{label}采集授权")
        return True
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
        display('说“查看定时任务”核对编号，再说“暂停计划 1”或“恢复计划 1”。请换成实际编号。')
        display('独立任务在每天首次启动服务时采集。旧版组合周报仍使用周一零点快照。')
        return True
    if match := re.fullmatch(r'supplement ([0-9]{1,12}) (\d{4}-\d{2}-\d{2}) (github|news|deep_dive)', request):
        number, date, module = match.groups()
        due = datetime.fromisoformat(date).replace(hour=9, tzinfo=SHANGHAI)
        _preview(call_api, due, display)
        display(f'补做周报 #{number} · {date} · {REPORT_MODULES[module]} · 沿用该期剩余额度')
        if confirm():
            result = call_api(f'{path}/{number}/supplement', method='POST', body={
                'due': due.isoformat(), 'module': module, 'confirmed': True})
            display(f"{REPORT_MODULES[result['module']]} · {states.get(result['status'], result['status'])}")
        return True
    return False
