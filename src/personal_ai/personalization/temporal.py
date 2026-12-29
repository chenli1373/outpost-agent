"""为历史资料中的相对时间保留来源时区；不更改原话或当前指令。"""
from datetime import datetime, timedelta
import re

_RELATIVE = re.compile(r'今天|今日|今晚|今早|明天|昨天|这周|本周|最近|近期|这段时间|这几天')
_REVIEW = re.compile(r'最近|近期|这段时间|这几天')
_REVIEW_INTERVAL = timedelta(days=7)


def history_item(row, now=None):
    item = {key: row[key] for key in ('role', 'source', 'content')}
    if now is None or not _RELATIVE.search(row['content']):
        return item
    try:
        sent = datetime.fromisoformat(row['created_at'])
    except (KeyError, TypeError, ValueError):
        sent = None
    if sent is None or sent.utcoffset() is None or now.utcoffset() is None:
        item['时间依据'] = '原始时间或时区未知，不据此判断当前状态。'
        return item
    local = now.astimezone(sent.tzinfo)
    hints = {'发言时间': sent.isoformat(timespec='minutes'), '同一时区当前日期': local.date().isoformat()}
    if local.date() != sent.date():
        hints['日期边界'] = '相对日期以发言日为准，当天的状态不能当作当前事实。'
    if _REVIEW.search(row['content']):
        hints['复核时间'] = (sent + _REVIEW_INTERVAL).isoformat(timespec='minutes')
        hints['时效'] = ('需要重新核实' if local >= sent + _REVIEW_INTERVAL else '近期陈述') + '，复核时间不是截止日；明确期限以原话为准。'
    item['时间依据'] = hints
    return item
