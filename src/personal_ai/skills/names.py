"""Stable Skill source namespaces and user-facing qualified names."""

import re
from urllib.parse import urlsplit


_SAFE = re.compile(r'[^a-z0-9]+')


def repository_namespace(repository: str | None) -> str | None:
    """Return the stable storage/display namespace for ``owner/repository``."""
    if not isinstance(repository, str):
        return None
    value = repository.strip().lower().removesuffix('.git').strip('/')
    if value.startswith('https://') or value.startswith('http://'):
        parsed = urlsplit(value)
        if parsed.netloc:
            value = parsed.path.strip('/').removesuffix('.git')
    if value.startswith('git@github.com:'):
        value = value.removeprefix('git@github.com:').strip('/').removesuffix('.git')
    parts = [part for part in value.split('/') if part]
    if len(parts) != 2:
        return None
    owner, name = (_SAFE.sub('-', part).strip('-') for part in parts)
    if not owner or not name:
        return None
    return f'{owner}-{name}'


def qualified_alias(alias: str, category: str, source: dict | None = None) -> str:
    """Build the stable name shown to users and the model skill router."""
    if category == 'builtin':
        return alias
    source = source or {}
    namespace = source.get('storage_namespace') or repository_namespace(source.get('repository'))
    if not namespace:
        namespace = 'personal' if category == 'personal' else 'external'
    return f'{namespace}::{alias}'
