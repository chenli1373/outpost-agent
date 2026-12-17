"""Trusted routing and presentation for optional scheduled Skills."""
from functools import lru_cache
from pathlib import Path
import re

from ..package import read_package
from .contracts import Execution
from .weekly_reader import weekly_reader
from ...runtime.report_search import passages
from ...runtime.web_evidence import _dates
from ...agents.executor import runtime_skill_prompt


@lru_cache(maxsize=4)
def _package(name):
    return read_package(Path(__file__).parent / name)


def packaged_document(name):
    return _package(name).document.markdown


def packaged_prompt(name):
    package = _package(name)
    return runtime_skill_prompt(package.digest, package.document.markdown)


def standard_tech_weekly(text):
    return bool(re.fullmatch(
        r'(?:帮我|给我|来|做|出|写|生成|整理|制作|汇总|联网|一份|一篇|看看|最新的?|上周的?|\s)*(?:AI|人工智能)\s*(?:技术)?周报',
        text, re.I))


def profile_for(spec):
    """Compatibility lookup for old callers. Source registrations own the defaults."""
    if spec.get('skill'):
        return spec['skill']['alias']
    if not spec.get('profile_resolved'):
        from .catalog import SOURCES
        entry = SOURCES.get(spec.get('report_source'))
        if entry:
            return entry.execution(spec).writer
    return None


def web_execution(spec):
    if profile := spec.get('delivery_profile'):
        if profile['sections']:
            return Execution(indexed=True, protocol='indexed-research', title=profile['title'],
                             layout=weekly_reader, render=render_sections)
        return Execution(protocol='web-research', title=profile['title'])
    if spec.get('declaration_version'):
        return Execution(protocol='web-research')
    # Historical plans retain their old interpretation until explicitly recreated.
    binding = spec.get('skill')
    selected = (binding['alias'] == 'ai-technology-weekly' if binding else
                not spec.get('profile_resolved') and standard_tech_weekly(spec.get('text', '')))
    if selected:
        return Execution(writer='ai-technology-weekly', indexed=True, protocol='indexed-research',
                         title='AI 技术周报', layout=weekly_reader, render=render_weekly)
    return Execution(protocol='web-research')


def render_sections(spec, inputs, data, pages, verify):
    if data.get('status') != 'completed' or not isinstance(data.get('items'), list):
        return 'insufficient', '本期没有取得能核对的资料。'
    return article_sections(inputs, data['items'], pages, verify, spec['delivery_profile']['sections'],
                            locate_date=bool(spec.get('declaration_version')),
                            curated=spec['delivery_profile'].get('selection') == 'curated')


def render_weekly(spec, inputs, data, pages, verify):
    if data.get('status') == 'completed' and isinstance(data.get('items'), list):
        return weekly_sections(inputs, data['items'], pages, verify)
    return None


report_title = r'(?!提醒|暂停|取消)[\w ]{1,36}(?:周报|日报|简报|报告)'


def combined(text):
    return re.search(r'(?i:github)\s*(?:增长)?(?:周报|榜)?\s*[与和、&+]\s*(?:ai|人工智能)\s*(?:技术)?周报|(?:ai|人工智能)\s*(?:技术)?周报\s*[与和、&+]\s*github', text, re.I)


def weekly_request(body):
    # 周期由用户表达决定，具体业务由已安装 Skill 或注册数据源匹配。
    if re.search(r'提醒|取消|暂停|不想|不用|不要|如何|怎么|定时任务|下午|晚上|凌晨|中午|工作日', body):
        return False
    return bool(re.search(r'周报|简报|动态|进展|整理|汇总|总结|报告|观察|看看|增长榜|排名|趋势', body, re.I))


def weekly_sections(inputs, items, pages, verify):
    return article_sections(inputs, items, pages, verify, {
        'brief': dict(title='动态速览', min=1, max=5),
        'deep_dive': dict(title='技术精讲', min=1, max=2, primary=True)})


def article_sections(inputs, items, pages, verify, rules, *, locate_date=False, curated=False):
    first, end = inputs['first'], inputs['end']
    sections = [f'统计区间（北京时间）{first[:10]} 至 {end[:10]} 零点前，仅覆盖本次查到并核对的资料。']
    accepted = {key: [] for key in rules}
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get('kind')
        if not isinstance(kind, str) or kind not in rules or not isinstance(item.get('url'), str):
            continue
        if rules[kind].get('primary') and item.get('source_type') != 'primary':
            continue
        url = item['url']
        if '#' not in url and url not in pages:
            candidates = [key for key in pages if key.partition('#')[0] == url]
            if len(candidates) == 1 and re.fullmatch(r'[0-9]+', candidates[0].partition('#')[2]):
                url = candidates[0]
                item = item | {'url': url}
        if url in seen or len(accepted[kind]) >= rules[kind]['max']:
            continue
        automatic = locate_date and not item.keys() & {'refs', 'date_ref', 'span', 'evidence'}
        if automatic:
            if not isinstance(item.get('date'), str):
                continue
            # Multiple different excerpts for the same URL cannot be combined.
            windows = set()
            for page in pages.get(url, ()):
                parts = list(passages(page))
                hits = [i for i, part in enumerate(parts) if item['date'] in _dates(part)]
                if hits:
                    # Repeated date labels are safe only inside a single bounded excerpt.
                    start = max(0, hits[0] - 1)
                    if hits[-1] >= start + 32:
                        windows.clear()
                        break
                    windows.add(tuple(parts[start:start + 32]))
            if len(windows) != 1:
                continue
            quotes = windows.pop()
            if len(quotes) < 2:
                continue
            item = item | {'evidence': list(quotes)}
        elif 'span' in item or ('date_ref' in item and 'refs' not in item):
            continue
        if 'refs' in item:
            refs = item['refs']
            if (not isinstance(refs, list) or not 2 <= len(refs) <= 12 or
                    not all(type(i) is int and i > 0 for i in refs) or len(set(refs)) != len(refs)):
                continue
            selections = set()
            for page in pages.get(url, ()):
                parts = list(passages(page))
                if len(parts) >= max(refs):
                    selections.add(tuple(parts[i - 1] for i in sorted(refs)))
            if len(selections) != 1:
                continue
            text = item.get('markdown')
            if not isinstance(text, str):
                continue
            # Drop unresolved editorial questions after a complete assertion.
            text = re.sub(r'；[^；。！？\n]+(?:改名|更名|待确认|待核实)[^；。！？\n]*？', '。', text)
            quotes = list(selections.pop())
            if 'date_ref' in item:
                index = item['date_ref']
                if type(index) is not int or index not in refs:
                    continue
                dates = set(_dates(quotes[sorted(refs).index(index)]))
                if 'date' in item:
                    if not isinstance(item['date'], str) or item['date'] not in dates:
                        continue
                elif len(dates) == 1:
                    item = item | {'date': dates.pop()}
                else:
                    continue
            versions = re.findall(r'\b[A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+){0,3} [0-9]+(?:\.[0-9]+)*', text)
            # Only supplement with exact version names from the same receipt.
            missing_version = False
            for version in dict.fromkeys(versions):
                pattern = re.compile(r'(?<![A-Za-z0-9])' + re.escape(version) + r'(?![A-Za-z0-9]|\.\d)')
                if pattern.search(' '.join(quotes)):
                    continue
                matches = {part for page in pages[url] if all(q in page for q in quotes)
                           for part in passages(page) if pattern.search(part)}
                if not matches or len(quotes) >= 12:
                    missing_version = True
                    break
                quotes.append(min(matches, key=lambda part: (part.index(version), part)))
            if missing_version:
                continue
            text = re.sub(r'(?m)^输入 *→ *关键处理 *→ *输出 *\n(?=[^\n]+→)', '', text)
            item = item | {'evidence': quotes, 'markdown': text}
        status, body = verify({'status': 'completed', 'items': [item]}, pages, first, end, 1,
                              label_sources=True, require_date=True, **({'indexed_span': True} if automatic else {}))
        if status == 'completed':
            seen.add(url)
            evidence = item.get('evidence', [])
            quotes = ' '.join(evidence) if isinstance(evidence, list) else evidence
            if re.search(r'last revised', quotes, re.I):
                body += '\n\n> 版本提示 · 请区分论文首发与修订，修订日期本身无法说明改动幅度。'
            if (re.search(r'(?:成本|开销|耗时|代价).{0,20}(?:线性|指数|平方)(?:增长|增加|上升|下降)', item['markdown'])
                    and not re.search(r'linear|exponential|quadratic|线性|指数|平方', quotes, re.I)):
                body += '\n\n> 推断提示 · 上文对成本变化趋势的描述属于推断，所引资料未给出相应实测依据。'
            accepted[kind].append(body)
    for kind, rule in rules.items():
        if not accepted[kind] and not rule.get('min'):
            continue
        title = rule['title']
        sections.append(f'## {title}')
        sections.extend(accepted[kind] or ['本次资料不足，无法确认符合要求的内容。'])
    if len(seen) < len(items):
        sections.append('已略去重复、超出数量上限或未通过原文核对的条目。')
    complete = bool(seen) and (curated or len(seen) == len(items)) and all(
        len(accepted[key]) >= rule.get('min', 0) for key, rule in rules.items())
    return ('completed' if complete else 'insufficient'), '\n\n'.join(sections)
