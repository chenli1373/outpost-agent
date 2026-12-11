"""Extract readable text from static HTML without executing page code."""

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit


class PageText(HTMLParser):
    _ignored = frozenset({'head', 'script', 'style', 'template', 'noscript', 'svg', 'iframe',
                          'nav', 'footer', 'form', 'button', 'object', 'embed'})
    _void = frozenset({'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
                       'param', 'source', 'track', 'wbr'})
    _blocks = frozenset({'address', 'article', 'blockquote', 'div', 'dl', 'dt', 'dd', 'h1', 'h2', 'h3',
                         'h4', 'h5', 'h6', 'li', 'main', 'ol', 'p', 'pre', 'section', 'table', 'tr', 'ul'})

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.page = []
        self.main = []
        self.in_main = False
        self.hidden_tag = None
        self.hidden_depth = 0
        self.link = None
        self.preformatted = False

    def _append(self, text):
        self.page.append(text)
        if self.in_main:
            self.main.append(text)

    def handle_starttag(self, tag, attrs):
        if self.hidden_tag is not None:
            if tag == self.hidden_tag:
                self.hidden_depth += 1
            return
        attrs = dict(attrs)
        if (tag in self._ignored or 'hidden' in attrs or (attrs.get('aria-hidden') or '').strip().lower() == 'true'
                or re.search(r'(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\s*(?:!important\s*)?(?:;|$)',
                             attrs.get('style') or '', re.IGNORECASE)):
            if tag not in self._void:
                self.hidden_tag = tag
                self.hidden_depth = 1
            return
        if tag == 'main':
            self.in_main = True
        if tag in self._blocks or tag in {'br', 'hr'}:
            self._append('\n')
        if tag == 'li':
            self._append('- ')
        if tag == 'pre':
            self.preformatted = True
        if tag == 'a':
            self.link = (attrs.get('href'), len(self.page))

    def handle_startendtag(self, tag, attrs):
        if tag in self._void:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.hidden_tag is not None:
            if tag == self.hidden_tag:
                self.hidden_depth -= 1
                if not self.hidden_depth:
                    self.hidden_tag = None
            return
        if tag == 'a' and self.link is not None:
            href, start = self.link
            self.link = None
            if href and not href.startswith('#') and start < len(self.page):
                try:
                    url = urljoin(self.url, href)
                    target = urlsplit(url)
                    if target.scheme in {'http', 'https'} and target.hostname and '@' not in target.netloc:
                        self._append(f' ({url})')
                except ValueError:
                    pass  # A malformed link should not prevent reading the page.
        if tag == 'pre':
            self.preformatted = False
        if tag in self._blocks:
            self._append('\n')
        elif tag in {'td', 'th'}:
            self._append(' | ')
        if tag == 'main':
            self.in_main = False

    def handle_data(self, data):
        if self.hidden_tag is None:
            self._append(data if self.preformatted else re.sub(r'\s+', ' ', data))

    def text(self):
        content = ''.join(self.main).strip() or ''.join(self.page)
        return re.sub(r'\n(?:[ \t]*\n){2,}', '\n\n', content).strip()
