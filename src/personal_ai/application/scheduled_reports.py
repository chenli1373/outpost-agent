"""Source adapters for user-defined scheduled reports. No plan is installed by default."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..skills.scheduled.repository_counts import GithubStars, StarChanges
from ..skills.scheduled.weekly_reader import weekly_reader
from ..skills.scheduled.profiles import packaged_document, sectioned, weekly_sections

SHANGHAI = ZoneInfo('Asia/Shanghai')


class WebResearch:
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
                f"最多 {spec['model_calls']} 次模型请求、{spec['tool_calls']} 次工具调用。"
                + packaged_document('indexed-research' if sectioned(spec) else 'web-research').strip())

    def presentation(self, spec, title):
        if sectioned(spec):
            return 'AI 技术周报', weekly_reader
        return title, None

    def render(self, spec, inputs, data, pages, verify):
        if sectioned(spec) and data.get('status') == 'completed':
            items = data.get('items')
            if isinstance(items, list):
                return self._weekly_sections(inputs, items, pages, verify)
        status, text = verify(data, pages, inputs['first'], inputs['end'], 12, label_sources=True,
                              require_date=inputs.get('require_date', False))
        return status, f"统计区间（北京时间，右端不含） `{inputs['first']}` 至 `{inputs['end']}`\n\n{text}"

    _weekly_sections = staticmethod(weekly_sections)


def report_sources(directory):
    return {'web': WebResearch(), 'github_stars': StarChanges(GithubStars(directory / 'github-stars.sqlite3'))}
