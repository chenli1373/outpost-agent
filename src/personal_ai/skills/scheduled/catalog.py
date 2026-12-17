"""Composition root for trusted data sources. No dynamic imports from user input."""
import re

from .contracts import registry
from .materials import PROVIDED
from .repository_counts import REPOSITORIES
from .web import WEB

SOURCES = registry(PROVIDED, REPOSITORIES, WEB)


def report_options(text, number_pattern, parse_number):
    offline = re.search(r'不要联网|无需联网|禁止联网|不联网|仅本地|离线|搜索本地|搜索我的', text)
    for source in SOURCES.values():
        if offline and (source.network or source.collector):
            continue
        if (options := source.match(text, number_pattern, parse_number)) is not None:
            return options | {'report_source': source.key}
    return None


def preview_options(text, options, *, custom):
    return SOURCES[options['report_source']].preview(text, options, custom=custom)
