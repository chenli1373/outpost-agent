"""Public web data and the default verified article protocol."""
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from .contracts import Source
from .profiles import packaged_document, standard_tech_weekly, weekly_sections, web_execution

SHANGHAI = ZoneInfo('Asia/Shanghai')


def match_web(text, *_):
    if re.search(r'联网|搜索|查阅公开|公开资料|新闻|资讯|技术周报|行业周报|科技周报|(?:ai|人工智能)\s*(?:技术动态|周报)', text, re.I):
        return {}
    return None


def preview_web(text, options, *, custom):
    if not custom and standard_tech_weekly(text):
        yield ('确认后安装并固定 ai-technology-weekly · 动态速览和技术精讲。')
    yield ('材料范围 公开网页 · DeepSeek 搜索和读取 · ' + ('上一自然周' if options['period_days'] == 7 else '昨天'))


class PublicWeb:
    label = '公开资料'

    def prepare(self, spec, due, now):
        end = datetime.fromtimestamp(due, SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
        if spec['period_days'] == 7:
            end -= timedelta(days=end.weekday())
        first = end - timedelta(days=spec['period_days'])
        return {'first': first.isoformat(), 'end': end.isoformat(), 'require_date': True}

    def prompt(self, spec, inputs):
        return (f"用户的定时任务：{spec['text']}\n"
                f"统计北京时间 {inputs['first']}（含）到 {inputs['end']}（不含）的公开事件。按用户要求组织中文报告，合并重复事件。\n"
                f"最多 {spec['model_calls']} 次模型请求、{spec['tool_calls']} 次工具调用。")

    def render(self, spec, inputs, data, pages, verify):
        status, text = verify(data, pages, inputs['first'], inputs['end'], 12, label_sources=True,
                              require_date=inputs.get('require_date', False))
        return status, f"统计区间（北京时间，右端不含） `{inputs['first']}` 至 `{inputs['end']}`\n\n{text}"


WEB = Source('web', PublicWeb.label, lambda _: PublicWeb(), match_web, preview_web, web_execution, network=True)


class WebResearch(PublicWeb):
    """Compatibility facade for direct pre-registry callers."""
    def prompt(self, spec, inputs):
        return super().prompt(spec, inputs) + packaged_document(web_execution(spec).protocol).strip()

    def render(self, spec, inputs, data, pages, verify):
        render = web_execution(spec).render
        return (render and render(spec, inputs, data, pages, verify)) or super().render(spec, inputs, data, pages, verify)

    _weekly_sections = staticmethod(weekly_sections)
