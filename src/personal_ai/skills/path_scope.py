"""Match Skill activation patterns against project-relative POSIX paths."""

from fnmatch import fnmatchcase
from functools import lru_cache
import re


# A leading ] is a literal member, including after a negation marker.
_GROUP_SYNTAX = r'\[(?:[!^]?\])?(?:\\[^/]|[^\]\\/])*\]'
_CHARACTER_GROUP = re.compile(_GROUP_SYNTAX)
_PATTERN_SYNTAX = re.compile(r'\\[\s\S]|' + _GROUP_SYNTAX + r'|([{},])')


def skill_path_patterns(value):
    if isinstance(value, str):
        parts = []
        start = depth = 0
        for token in _PATTERN_SYNTAX.finditer(value):
            character = token[1]
            if character == '{':
                depth += 1
            elif character == '}' and depth:
                depth -= 1
            elif character == ',' and depth == 0:
                parts.append(value[start:token.start()])
                start = token.end()
        value = [*parts, value[start:]]
    if not isinstance(value, list):
        return []
    return [pattern.strip() for pattern in value if isinstance(pattern, str) and pattern.strip()]


def _brace_group(pattern):
    groups = []
    for token in _PATTERN_SYNTAX.finditer(pattern):
        character = token[1]
        if character == '{':
            groups.append([token.start()])
        elif character == ',' and groups:
            groups[-1].append(token.start())
        elif character == '}' and groups:
            boundaries = groups.pop()
            if len(boundaries) > 1:
                boundaries.append(token.start())
                return boundaries
    return ()


@lru_cache(maxsize=256)
def _expand(patterns):
    expanded = []
    count, size = 0, 0
    for pattern in patterns:
        pending = [pattern]
        results = []
        while pending:
            item = pending.pop()
            boundaries = _brace_group(item)
            if not boundaries:
                results.append(item)
                continue
            if count + len(pending) + len(results) + len(boundaries) - 1 > 1000:
                break
            prefix, suffix = item[:boundaries[0]], item[boundaries[-1] + 1:]
            pending.extend(prefix + item[left + 1:right] + suffix
                           for left, right in zip(boundaries, boundaries[1:]))
        else:
            if results == [pattern]:
                expanded.append(pattern)
                continue
            expanded_size = sum(len(result.encode()) for result in results)
            if size + expanded_size <= 4 * 1024 * 1024:
                expanded.extend(results)
                size += expanded_size
                count += len(results)
    return expanded


def _segment_pattern(segment):
    result = []
    i = 0
    while i < len(segment):
        char = segment[i]
        if char == '\\' and i + 1 < len(segment):
            i += 1
            char = segment[i]
            result.append(f'[{char}]' if char in '*?[' else char)
        elif char == '[':
            match = _CHARACTER_GROUP.match(segment, i)
            if match is None:
                return None
            end = match.end() - 1
            group = segment[i + 1:end]
            if not group:
                return None
            if group.startswith('^'):
                if group == '^':
                    return None
                group = '!' + group[1:]
            result.append(f'[{group}]')
            i = end
        else:
            result.append(char)
        i += 1
    return ''.join(result)


def _matches(path, pattern):
    anchored = pattern.startswith('/')
    segments = pattern.removeprefix('/').split('/')
    if not anchored and len(segments) == 1:
        segments.insert(0, '**')
    compiled = [_segment_pattern(segment) for segment in segments]
    if any(segment is None for segment in compiled):
        return False
    offsets = {0}
    for raw, segment in zip(segments, compiled):
        if raw == '**' and offsets:
            offsets = set(range(min(offsets), len(path) + 1))
        else:
            offsets = {offset + 1 for offset in offsets if offset < len(path) and fnmatchcase(path[offset], segment)}
    return len(path) in offsets


def matches_skill_path(path, patterns):
    return any(_matches(path.parts, pattern) for pattern in _expand(tuple(patterns)))
