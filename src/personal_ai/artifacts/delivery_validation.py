"""Bounded, offline checks of frozen output bytes. Never open a path or execute a file."""
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import PurePosixPath

from .file_evidence import FILE_EVIDENCE_LIMIT


def _non_json_constant(_):
    raise ValueError('invalid JSON constant')


def _json(text):
    json.loads(text, parse_constant=_non_json_constant)


def _json_lines(text):
    for line in text.splitlines():
        _json(line)


def _table(text, delimiter):
    rows = csv.reader(StringIO(text, newline=''), delimiter=delimiter, strict=True)
    widths = {len(row) for row in rows if row}
    if len(widths) != 1:
        raise ValueError('inconsistent columns')


_CHECKS = {'.json': _json, '.jsonl': _json_lines, '.ndjson': _json_lines,
           '.csv': lambda text: _table(text, ','), '.tsv': lambda text: _table(text, '\t')}
_TEXT = {'.txt', '.md', '.markdown', '.html', '.htm', '.css', '.js', '.py', '.xml', '.svg'} | _CHECKS.keys()


def content_issue(path, data, *, digest=None):
    if digest is not None and sha256(data).hexdigest() != digest:
        return 'snapshot_mismatch'
    if not data:
        return 'empty'
    suffix = PurePosixPath(path).suffix.lower()
    # Script bundles can include binary documents and large datasets. Don't infer
    # a schema for those or feed unbounded input to a parser under a DB lock.
    if suffix not in _TEXT or len(data) > FILE_EVIDENCE_LIMIT:
        return None
    try:
        text = data.decode('utf-8-sig')
        if not text.strip() or '\0' in text:
            return 'empty_or_binary'
        if check := _CHECKS.get(suffix):
            check(text)
    except (ValueError, RecursionError, csv.Error):
        return 'invalid_format'
    return None
