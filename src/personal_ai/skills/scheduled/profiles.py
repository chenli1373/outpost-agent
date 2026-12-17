"""Trusted routing and presentation for optional scheduled Skills."""
from functools import lru_cache
from pathlib import Path
import re

from ..package import read_package
from ...runtime.report_search import passages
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
    if spec.get('skill'):
        return spec['skill']['alias']
    if spec.get('profile_resolved'):
        return None
    if spec.get('report_source') == 'github_stars':
        return 'github-growth-weekly'
    if spec.get('report_source') == 'web' and standard_tech_weekly(spec.get('text', '')):
        return 'ai-technology-weekly'
    return None


def bind_profile(skills, spec):
    if spec.get('skill'):
        return
    name = profile_for(spec)
    spec['profile_resolved'] = True
    if name:
        spec['skill'] = skills.install_template(name, script=False)


def sectioned(spec):
    return profile_for(spec) == 'ai-technology-weekly'


report_title = r'(?i:github|ai)\s*(?:技术|增长)?周报'


def combined(text):
    return re.search(r'(?i:github)\s*(?:增长)?(?:周报|榜)?\s*[与和、&+]\s*(?:ai|人工智能)\s*(?:技术)?周报|(?:ai|人工智能)\s*(?:技术)?周报\s*[与和、&+]\s*github', text, re.I)


def weekly_request(body):
    if not re.search(r'github|ai\s*(?:技术|周报)|人工智能', body, re.I):
        return False
    if not re.search(r'周报|增长|涨星|涨得|涨粉|新增.*星|技术动态', body):
        return False
    return True


def report_options(text, number_pattern, parse_number):
    if re.search(r'不要联网|无需联网|禁止联网|不联网|仅本地|离线|搜索本地|搜索我的', text):
        return None
    if re.search(r'github', text, re.I) and re.search(r'star|增长|涨星|涨得|新增.*星|增星|github\s*周报', text, re.I):
        count = re.search(rf'(?:top\s*|前\s*|最快的?\s*|最多的?\s*)({number_pattern})(?![0-9十])', text, re.I)
        limit = parse_number(count[1]) if count else 5
        if not 1 <= limit <= 20:
            raise ValueError('请选择 1 至 20 个仓库。')
        return {'report_source': 'github_stars', 'limit': limit, 'wait_seconds': 1200}
    if re.search(r'联网|搜索|查阅公开|公开资料|新闻|资讯|技术周报|行业周报|科技周报|(?:ai|人工智能)\s*(?:技术动态|周报)', text, re.I):
        return {'report_source': 'web'}
    return None


def preview_options(text, options, *, custom):
    if options['report_source'] == 'web':
        if not custom and standard_tech_weekly(text):
            yield ('确认后安装并固定 ai-technology-weekly · 动态速览和技术精讲。')
        yield ('材料范围 公开网页 · DeepSeek 搜索和读取 · ' + ('上一自然周' if options['period_days'] == 7 else '昨天'))
    else:
        yield ('确认后安装并固定 github-growth-weekly 和 github-star-tracker，断网沙箱生成分页范围、计算排名，首次使用保存本地版本。')
        yield ("GitHub 公开仓库 · 每日首次运行采集，最多 60 次请求，保留 14 天日快照，优先使用 GITHUB_TOKEN。")
        yield (f"按已覆盖仓库的 Star 净增长取前 {options['limit']} 名，和 {options['period_days']} 天前比较，最多等 {options['wait_seconds'] // 60} 分钟。")
        if options['period_days'] == 7:
            yield ('首次采集没有历史数据时，先积累数据。缺七天前的记录时会尝试八天或六天，并注明实际跨度。')
        yield ('将任务要求、入榜仓库名称和公开简介提供给模型，不使用网页工具。')


def weekly_sections(inputs, items, pages, verify):
    first, end = inputs['first'], inputs['end']
    sections = [f'统计区间（北京时间）{first[:10]} 至 {end[:10]} 零点前，仅覆盖本次查到并核对的资料。']
    accepted = {'brief': [], 'deep_dive': []}
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get('kind')
        if kind not in ('brief', 'deep_dive') or not isinstance(item.get('url'), str):
            continue
        url = item['url']
        if '#' not in url and url not in pages:
            candidates = [key for key in pages if key.partition('#')[0] == url]
            if len(candidates) == 1 and re.fullmatch(r'[0-9]+', candidates[0].partition('#')[2]):
                url = candidates[0]
                item = item | {'url': url}
        if url in seen or len(accepted[kind]) >= (5 if kind == 'brief' else 2):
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
                              label_sources=True, require_date=True)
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
    for kind, title in [('brief', '动态速览'), ('deep_dive', '技术精讲')]:
        sections.append(f'## {title}')
        sections.extend(accepted[kind] or ['本次资料不足，无法确认符合要求的内容。'])
    if len(seen) < len(items):
        sections.append('已略去重复、超出数量上限或未通过原文核对的条目。')
    complete = all(accepted.values()) and len(seen) == len(items)
    return ('completed' if complete else 'insufficient'), '\n\n'.join(sections)
