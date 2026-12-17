"""Verify individual articles against the originating run's web receipts."""
from datetime import datetime
import re
from markdown_it import MarkdownIt

from ...runtime.web_evidence import complete_excerpts, supported_item


def verify_articles(data, pages, first, end, limit, *, label_sources=False, require_date=False):
    if not isinstance(data, dict) or data.get('status') == 'failed':
        return 'failed', '本期未得到有效结果，无法判断。'
    if data.get('status') == 'empty':
        urls = data.get('sources')
        if isinstance(urls, list) and urls and all(isinstance(url, str) and url in pages for url in urls):
            note = '本周暂无合适专题。' if limit == 2 else '已读资料中未发现合格动态。'
            return 'empty', note + '\n\n' + '\n'.join(f'- <{url}>' for url in dict.fromkeys(urls))
    items = data.get('items')
    if data.get('status') != 'completed' or not isinstance(items, list) or not items:
        return 'insufficient', '缺少可核对的原文读取记录，本期无法确认结果。'
    kept, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            continue
        day, url, evidence, text = (item.get(k) for k in ('date', 'url', 'evidence', 'markdown'))
        if not all(isinstance(x, str) and x.strip() for x in (day, url, text)):
            continue
        try:
            date = datetime.strptime(day, '%Y-%m-%d').date().isoformat()
        except ValueError:
            continue
        if not first[:10] <= date < end[:10] or url in seen:
            continue
        bodies = pages.get(url, ())
        window = (first[:10], end[:10])
        supplemented = False
        if not supported_item(evidence, text, bodies, event_date=date if require_date else None, window=window):
            if not require_date or not complete_excerpts(evidence, text, bodies, event_date=date, window=window):
                continue
            supplemented = True
        label = ''
        if label_sources:
            primary = item.get('source_type') == 'primary'
            if not primary and (item.get('kind') == 'deep_dive' or '精讲' in text):
                continue
            label = ('一手资料' if primary else '媒体转述' if item.get('source_type') == 'secondary'
                     else '来源性质未确认') + ' · '
        if supplemented:
            label += '已按原文复核引文 · '
        tokens = MarkdownIt('commonmark', {'html': False}).parse(text)
        if re.search(r'(?:https?|file|javascript|data):|\]\s*\(', text, re.I) or any(child.type in ('link_open', 'image')
                for token in tokens for child in token.children or ()):
            continue
        seen.add(url)
        if any(char in url for char in '<>\\'):
            continue
        kept.append(f'{text.strip()}\n\n{date} · {label}[阅读原文](<{url}>)')
        if len(kept) == limit:
            break
    if len(kept) != len(items):
        kept.append('部分条目的日期、原文证据或格式未通过核对，已略去。')
        return 'insufficient', '\n\n'.join(kept)
    return 'completed', '\n\n'.join(kept)
