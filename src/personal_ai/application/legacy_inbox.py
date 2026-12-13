"""从同一状态库的历史工单定位原件。只在电脑确认清单后复制。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from .intake import MAX_BYTES


def _read(path, digest):
    if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('原件路径已变化')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('只接收普通文件')
        data = stream.read(MAX_BYTES + 1)
    if not data.strip() or len(data) > MAX_BYTES or sha256(data).hexdigest() != digest:
        raise ValueError('内容与历史工单不符')
    return data


def preview(archive):
    with archive.store.session() as db:
        roots = {Path(r['source']): r['workflow'] for r in db.execute(
            "SELECT source,workflow FROM inbox_policies WHERE workflow IN ('weekly','research')")}
        rows = db.execute('''SELECT t.id,t.source,t.digest FROM tickets t
            LEFT JOIN inbox_materials m ON m.legacy_ticket=t.id WHERE m.id IS NULL ORDER BY t.id''').fetchall()
    items = []
    skipped = set()
    for row in rows:
        path = Path(row['source'])
        if path.is_relative_to(archive.root) or not path.is_absolute() or path.suffix.lower() != '.md':
            continue
        root = next((parent for parent in path.parents if parent in roots), None)
        if root is None or any(part.startswith('.') for part in path.relative_to(root).parts):
            continue
        if not str(path).isprintable():
            continue
        try:
            _read(path, row['digest'])
        except (OSError, ValueError, RuntimeError):
            skipped.add(str(path))
            continue
        items.append({'id': row['id'], 'path': str(path), 'digest': row['digest'], 'workflow': roots[root]})
        if len(items) >= 50:
            break
    token = sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
    return {'items': items, 'token': token, 'skipped': len(skipped.difference(i['path'] for i in items))}


def migrate(archive, token):
    plan = preview(archive)
    if not plan['items'] or token != plan['token']:
        raise ValueError('材料清单已变化，请重新查看旧收件箱')
    copied = failed = 0
    for item in plan['items']:
        path = Path(item['path'])
        try:
            data = _read(path, item['digest'])
            with NamedTemporaryFile(dir=archive.root, prefix='.legacy-', delete=False) as stream:
                temp = Path(stream.name)
                try:
                    stream.write(data)
                    stream.flush()
                    if archive.receive(temp, original_name=path.name, legacy_ticket=item['id']):
                        copied += 1
                finally:
                    temp.unlink(missing_ok=True)
        except (OSError, ValueError, RuntimeError):
            failed += 1
    return {'copied': copied, 'failed': failed}
