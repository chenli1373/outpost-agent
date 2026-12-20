"""Data-only schedule declarations from frozen personal Skill metadata."""
import re
import unicodedata


def normalized(text):
    return ''.join(unicodedata.normalize('NFKC', text).casefold().split())


def declaration(document, *, sources=None):
    if document['category'] != 'personal':
        return None
    raw = document['metadata'].get('schedule')
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.keys() - {'phrases', 'source', 'title', 'sections', 'unit', 'selection'}:
        raise ValueError('定时技能声明格式有误')
    title = raw.get('title')
    phrases = raw.get('phrases', [])
    source = raw.get('source')
    sections = raw.get('sections', {})
    def label(value):
        return isinstance(value, str) and re.fullmatch(r'[\w\- ·（）()]{1,64}', value) and value.strip()
    if sources is None:
        from .catalog import SOURCES as sources
    if not label(title) or source is not None and (not isinstance(source, str) or source not in sources):
        raise ValueError('请检查技能名称和所需资料类型')
    if not isinstance(phrases, list) or not phrases or len(phrases) > 32 or not all(label(v) and len(normalized(v)) >= 3 for v in phrases):
        raise ValueError('请用简短的自然语言描述技能用途')
    if not isinstance(sections, dict) or len(sections) > 12 or (sections and source != 'web'):
        raise ValueError('请检查报告栏目声明')
    for key, section in sections.items():
        if not re.fullmatch('[a-z][a-z0-9_]{0,39}', key) or not isinstance(section, dict) or (
                section.keys() - {'title', 'min', 'max', 'primary'} or not label(section.get('title'))
                or type(section.get('primary', False)) is not bool
                or type(section.get('min', 0)) is not int or type(section.get('max')) is not int
                or not 0 <= section.get('min', 0) <= section['max'] <= 20 or not section['max']):
            raise ValueError('请检查栏目名称、来源要求和篇数范围')
    profile = dict(title=title, phrases=phrases, source=source, sections=sections)
    if 'selection' in raw:
        if raw['selection'] != 'curated' or not sections or not any(r.get('min') for r in sections.values()):
            raise ValueError('精选模式至少需要一个设有最低篇数的栏目')
        profile['selection'] = 'curated'
    if 'unit' in raw:
        if not source or not sources[source].collector or not label(raw['unit']):
            raise ValueError('请检查采集指标的单位')
        profile['unit'] = raw['unit']
    return profile
