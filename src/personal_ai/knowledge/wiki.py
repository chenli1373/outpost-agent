from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..persistence.database import StateConflict
from ..personalization.retrieval import search_terms


class Topic(BaseModel):
    model_config = ConfigDict(extra='forbid')
    slug: str = Field(pattern=r'^[a-z][a-z0-9-]{0,59}$')
    title: str = Field(min_length=1, max_length=120, pattern=r'^[^\r\n]+$')
    tags: list[str] = Field(max_length=8)
    related: list[str] = Field(max_length=8)
    summary: str = Field(min_length=1, max_length=3000)
    excerpt: str = Field(min_length=16, max_length=1500)


class WikiReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    verdict: Literal['pass', 'conflict', 'reject']
    reason: str = Field(min_length=1, max_length=2000)


class Wiki:
    def __init__(self, root: Path, scope: Path):
        self.root = root / sha256(str(scope).encode()).hexdigest()[:16]

    def current(self, slug):
        return next((page for page in self.search('') if page['slug'] == slug), None)

    def search(self, query, *, pending=True):
        latest = {}
        for file in sorted(self.root.glob('*/*.md')):
            _, metadata, body = file.read_text().split('\n', 2)
            page = json.loads(metadata.removeprefix('<!-- ').removesuffix(' -->'))
            page['summary'] = body.strip()
            latest[page['slug']] = page
        terms = search_terms(query)
        matches = []
        for page in latest.values():
            if not pending and page['status'] != 'published':
                continue
            text = ' '.join([page['slug'], page['title'], *page['tags'], page['summary']]).casefold()
            score = len(terms & search_terms(text))
            if score or not query.strip():
                matches.append((score, page))
        return [page for _, page in sorted(matches, key=lambda match: (-match[0], match[1]['slug']))]

    def write(self, topic, ticket, review):
        if topic.excerpt not in ticket['input'] or not topic.excerpt.strip():
            raise StateConflict('Wiki evidence was not an exact excerpt of the source snapshot')
        if review.verdict == 'reject':
            return {'status': 'rejected', 'reason': review.reason}
        folder = self.root / topic.slug
        folder.mkdir(parents=True, exist_ok=True)
        version = max((int(path.stem) for path in folder.glob('*.md')), default=0) + 1
        metadata = topic.model_dump(exclude={'summary'}) | {
            'status': 'published' if review.verdict == 'pass' else 'pending_review',
            'version': version, 'ticket': ticket['id'], 'source': Path(ticket['source']).name,
            'digest': ticket['digest'], 'review': review.reason,
            'related': [slug for slug in topic.related if re.fullmatch(r'[a-z][a-z0-9-]{0,59}', slug)],
        }
        with NamedTemporaryFile(mode='w', dir=folder, delete=False) as output:
            # Metadata is single-line JSON inside an HTML comment; escape comment delimiters.
            encoded = json.dumps(metadata, ensure_ascii=True).replace('<', r'\u003c').replace('>', r'\u003e').replace('--', r'\u002d\u002d')
            output.write(f'# {topic.title}\n<!-- {encoded} -->\n{topic.summary}\n')
        Path(output.name).replace(folder / f'{version:08d}.md')
        return metadata
