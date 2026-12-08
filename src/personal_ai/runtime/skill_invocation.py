"""Read-only materialization for a deferred Skill invocation."""

from hashlib import sha256
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from ..persistence.database import StateConflict
from ..skills.package import MAX_FILE_BYTES


REPLAY_INVOCATION_FILE = '.skill-invocation.md'


def invocation_path(state: Path, digest: str, *, content: bytes | None = None) -> Path:
    path, _ = _invocation(state, digest, content=content)
    return path


def read_invocation(state: Path, digest: str) -> bytes:
    _, raw = _invocation(state, digest)
    return raw


def _invocation(state: Path, digest: str, *, content: bytes | None = None) -> tuple[Path, bytes]:
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise StateConflict('Skill 调用正文摘要无效')
    root = state / 'skill-invocations'
    path = root / f'{digest}.md'
    try:
        if root.is_symlink() or path.is_symlink():
            raise ValueError
        if content is not None and not path.exists():
            root.mkdir(mode=0o700, exist_ok=True)
            with NamedTemporaryFile(dir=root, delete=False) as staging:
                temporary = Path(staging.name)
                try:
                    staging.write(content)
                    staging.close()
                    temporary.chmod(0o400)
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
        if not path.is_file():
            raise ValueError
        with path.open('rb') as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES or sha256(raw).hexdigest() != digest:
            raise ValueError
    except (OSError, ValueError) as error:
        raise StateConflict('Skill 调用正文不可读取或摘要不匹配') from error
    return path, raw
