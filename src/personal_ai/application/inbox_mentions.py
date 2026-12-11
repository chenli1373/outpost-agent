"""Resolve filenames in explicit Inbox requests before material authorization."""

import re
from pathlib import Path

_SUFFIX = r'\.(?:md|txt|pdf|docx|xlsx|csv|pptx|png|jpe?g|zip)(?![a-z0-9_.-])'
_EXTENSION = re.compile(_SUFFIX, re.I)
_OUTPUT = re.compile(
    r'(?:写成|整理成|总结成|汇总成|转换成|保存为|另存为|导出为|输出为|生成(?:一份)?(?:名为|叫)?)\s*'
    r'(?:「[^」\n]+」|“[^”\n]+”|"[^"\n]+"|`[^`\n]+`|[^，,。；;\n]+?' + _SUFFIX + r')', re.I,
)
_FILENAME_START = re.compile(r'收件箱(?:里|内)?(?:的)?|\binbox\b\s*(?:里|内)?(?:的)?|[「」“”"`，,。；;、\n]', re.I)
_LEADING_ACTION = re.compile(r'^(?:(?:请|帮我|再|把|将|对比|比较|比对|总结|整理|分析|看看|查看|和|与|及)\s*)+')


def inbox_input_text(text):
    return _OUTPUT.sub(' ', text)


def has_inbox_filename(text):
    return _EXTENSION.search(text) is not None


def inbox_names(item):
    return {item['name'], Path(item['path']).name}


def inbox_requests(text, items):
    """Return ordered (requested name, candidates) pairs, including missing inputs."""
    matches = {}
    for item in items:
        for name in inbox_names(item):
            for match in re.finditer(re.escape(name), text, re.I):
                # Avoid a registered A.md matching inside BA.md or A.md.bak.
                if (match.start() and re.fullmatch(r'[a-z0-9_.-]', text[match.start()-1], re.I)
                        or re.match(r'[a-z0-9_.-]', text[match.end():], re.I)):
                    continue
                previous = matches.get(match.end())
                if previous is None or match.start() < previous[0]:
                    previous = matches[match.end()] = (match.start(), name, {})
                if match.start() == previous[0]:
                    previous[2][item['id']] = item
    start = 0
    for extension in _EXTENSION.finditer(text):
        end = extension.end()
        if not any(first <= end < last for last, (first, _, _) in matches.items()):
            pieces = _FILENAME_START.split(text[start:extension.start()])
            fragment = pieces[-1].strip()
            stem = _LEADING_ACTION.sub('', fragment)
            if stem:
                name = stem + extension[0]
                exact_context = start or len(pieces) > 1 or stem != fragment
                previous = matches.get(end)
                if previous is None or (exact_context and name.casefold().endswith(previous[1].casefold())
                                        and not any(char.isspace() for char in name[:-len(previous[1])])
                                        and len(name) > len(previous[1])):
                    matches[end] = (end - len(name), name, {})
        start = end
    result = {}
    for _, (_, name, candidates) in sorted(matches.items()):
        result.setdefault(name.casefold(), (name, list(candidates.values())))
    return list(result.values())
