"""Bounded, offline checks of frozen output bytes. Never open a path or execute a file."""
import csv
from hashlib import sha256
from io import BytesIO, StringIO
from zipfile import BadZipFile, ZipFile
import json
from pathlib import PurePosixPath

from .file_evidence import FILE_EVIDENCE_LIMIT


# Office Open XML 必须是对应类型的文档包，不能把 XML 或其他 ZIP 改名交付。
OFFICE_PACKAGES = {'.xlsx': 'xl/workbook.xml', '.docx': 'word/document.xml', '.pptx': 'ppt/presentation.xml'}


def _office_package(data, document):
    # 只核对容器和必要部件，不解压用户内容。限制目录规模，避免大量小条目撑大内存。
    if not data.startswith(b'PK\x03\x04') or data.count(b'PK\x01\x02') > 16384:
        return False
    try:
        with ZipFile(BytesIO(data)) as package:
            for name in ('[Content_Types].xml', '_rels/.rels', document):
                entry = package.getinfo(name)
                if not entry.file_size or not entry.compress_size or entry.flag_bits & 1:
                    return False
                with package.open(entry):
                    pass  # 核对本地文件头与目录的一致性。
            return True
    except (BadZipFile, KeyError, ValueError, OSError, RuntimeError, EOFError):
        return False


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
    if suffix in OFFICE_PACKAGES:
        return None if _office_package(data, OFFICE_PACKAGES[suffix]) else 'invalid_format'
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
