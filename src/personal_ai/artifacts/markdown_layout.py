"""按显式规则检查 Markdown 布局，不预设业务模板。"""

import re

ACTION = r'- \*\*.+?\*\*（P[012]）：\S'
ACTION_WITHOUT_PRIORITY = r'- \*\*.+?\*\*[：:]\s*\S'


def _table_cells(line):
    text = line.strip()
    cells = re.split(r'(?<!\\)\|', text)
    if len(cells) == 1:
        return cells
    if not cells[0]:
        cells = cells[1:]
    if not cells[-1]:
        cells = cells[:-1]
    return [cell.strip() for cell in cells]


def _layout_lines(markdown):
    fence = None
    for line in markdown.splitlines():
        marker = re.fullmatch(r' {0,3}(`{3,}|~{3,})(.*)', line)
        if fence is not None:
            if marker and marker[1].startswith(fence) and not marker[2].strip(' \t'):
                fence = None
            continue
        if marker and (marker[1][0] == '~' or '`' not in marker[2]):
            fence = marker[1]
            # 保留块边界，避免把围栏两侧的内容拼成表格或把代码段当成空章节。
            yield fence
        else:
            yield line


def _table_headers(lines):
    for header, separator in zip(lines, lines[1:]):
        if '|' not in header or not separator.strip():
            continue
        columns, delimiters = _table_cells(header), _table_cells(separator)
        if columns and len(columns) == len(delimiters) and all(re.fullmatch(r':?-+:?', cell) for cell in delimiters):
            yield columns


def layout_findings(draft, layout=None, *, allow_missing_priority=False, section_checks=None, text_checks=None):
    findings = _document_findings(draft, layout, allow_missing_priority=allow_missing_priority)
    for check in text_checks or []:
        present = check['text'] in draft
        if check['mode'] == 'contains' and not present:
            findings.append(f'正文缺少指定原文片段「{check["text"]}」。')
        elif check['mode'] == 'not_contains' and present:
            findings.append(f'正文包含禁用原文片段「{check["text"]}」。')
    if not section_checks:
        return findings
    action = f'(?:{ACTION}|{ACTION_WITHOUT_PRIORITY})' if allow_missing_priority else ACTION
    sections = re.split(r'^##[ \t]+([^\n]+)\n?', '\n'.join(_layout_lines(draft)), flags=re.MULTILINE)
    bodies = {heading.strip(): body for heading, body in zip(sections[1::2], sections[2::2])}
    for check in section_checks:
        body = bodies.get(check['heading'])
        if body is None:
            findings.append(f'缺少待核对章节「{check["heading"]}」。')
            continue
        lines = body.strip().splitlines()
        if check['structure'] != '表格':
            lines = [line for line in lines if line.strip()]
        if not lines and check['allow_empty']:
            continue
        if not lines or not _matches_structure(lines, check, action):
            findings.append(f'「{check["heading"]}」未满足局部章节的{check["structure"]}要求。')
    return findings


def _document_findings(draft, layout, *, allow_missing_priority=False):
    action = f'(?:{ACTION}|{ACTION_WITHOUT_PRIORITY})' if allow_missing_priority else ACTION
    text = '\n'.join(_layout_lines(draft))
    sections = re.split(r'^##[ \t]+([^\n]+)\n?', text, flags=re.MULTILINE)
    headings = tuple(title.strip() for title in sections[1::2])
    if layout is not None:
        if headings != tuple(section['heading'] for section in layout):
            return ['二级标题须符合本次审查确认的章节名称和顺序。']
        findings = []
        for section, body in zip(layout, sections[2::2]):
            lines = body.strip().splitlines()
            if section['structure'] != '表格':
                lines = [line for line in lines if line.strip()]
            if not lines and section['allow_empty']:
                continue
            if not lines or not _matches_structure(lines, section, action):
                findings.append(f'「{section["heading"]}」须使用指定的{section["structure"]}结构。')
        return findings
    return []


def _matches_structure(lines, section, action):
    match section['structure']:
        case '列表':
            return all(line.startswith('- ') for line in lines)
        case '编号列表':
            return all(re.match(r'\d+\. ', line) for line in lines)
        case '表格':
            columns = next(_table_headers(lines[:2]), None)
            if columns is None:
                return False
            required = section['columns']
            return any(columns[i:i + len(required)] == required for i in range(len(columns)))
        case '小标题':
            return any(re.match(r'###\s+\S', line) for line in lines)
        case '段落':
            return all(not re.match(r'(?:[-*+] |\d+\. |#|\|)', line) for line in lines)
        case '行动列表':
            return all(re.match(action, line) for line in lines)


