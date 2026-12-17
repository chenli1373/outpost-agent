"""Bounded selection over trusted observations. Scripts only return IDs and a baseline index."""
from datetime import datetime
import re


def snapshot_inputs(current, baselines, limit):
    if not any(current.keys() & previous.keys() for previous in baselines):
        return None
    payload = dict(current=[(key, str(row['finish'])) for key, row in current.items()], limit=limit,
                   baselines=[[(key, str(v[0])) for key, v in items.items()] for items in baselines])
    return dict(current=current, baselines=baselines, payload=payload)


def selected(inputs, result, limit):
    current = inputs['current']
    index = result.get('index') if isinstance(result, dict) else None
    if type(index) is not int or not 0 <= index < len(inputs['baselines']):
        raise ValueError('无效的比较日期')
    previous = inputs['baselines'][index]
    common = previous.keys() & current.keys()
    coverage = len(common)
    ids = result.get('ids')
    if (not coverage or not isinstance(ids, list) or len(ids) != min(limit, coverage)
            or not all(isinstance(key, str) and key in common for key in ids) or len(set(ids)) != len(ids)):
        raise ValueError('无效的脚本选择结果')
    return dict(coverage=coverage, missing_start=len(current)-coverage, missing_end=len(previous)-coverage,
                top=[current[key] | dict(start=previous[key][0], first_at=previous[key][1]) for key in ids])


def render_observations(spec, inputs, data, *, zone, link):
    profile = spec['delivery_profile']
    unit = profile.get('unit', '')
    lines = [f"两次都有记录 {inputs['coverage']:,} 项，缺期初 {inputs['missing_start']:,} 项，缺期末 {inputs['missing_end']:,} 项。仅覆盖实际观测范围。"]
    complete = True
    for rank, row in enumerate(inputs['top'], 1):
        name = row['name']
        detail = data.get(name)
        if not isinstance(detail, str) or not detail.strip() or re.search(r'[<>\[\]\r\n]|https?:', detail, re.I):
            detail = '暂无可核对的说明。'
            complete = False
        start, end = (datetime.fromtimestamp(row[k], zone) for k in ('first_at', 'last_at'))
        days = (end.date() - start.date()).days
        lines.append(f"### {rank}. {link(name)} · {row['finish']-row['start']:+,} {unit}\n\n"
                     f"{start:%Y-%m-%d %H:%M:%S} → {end:%Y-%m-%d %H:%M:%S}（{zone}，相隔 {days} 天）"
                     f" · {row['start']:,} → {row['finish']:,}\n\n{detail[:400]}")
    return 'completed' if complete else 'insufficient', '\n\n'.join(lines)
