from hashlib import sha256
from pathlib import Path
import os
import stat

from ..persistence.database import Store

MAX_BYTES = 128_000


def scan(inbox: Path, store: Store, *, skill_version, auto_model=None,
         recursive=False, output_format='markdown') -> list[int]:
    created = []
    sources = inbox.rglob('*') if recursive else inbox.iterdir()
    for source in sorted(sources):
        if any(part.startswith('.') for part in source.relative_to(inbox).parts):
            continue
        if source.is_dir() and not source.is_symlink():
            continue
        if source.suffix.lower() != '.md':
            store.note_skip(str(source), 'Not a Markdown input')
            continue
        try:
            if not stat.S_ISREG(source.lstat().st_mode):
                store.note_skip(str(source), 'Not a regular file')
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with open(source, 'rb', opener=lambda path, _: os.open(path, flags)) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    store.note_skip(str(source), 'Not a regular file')
                    continue
                data = stream.read(MAX_BYTES + 1)
        except OSError as error:
            store.note_skip(str(source), f'Cannot read packet (errno {error.errno})')
            continue
        if not data.strip() or len(data) > MAX_BYTES:
            store.note_skip(str(source), 'Empty packet or size exceeds limit')
            continue
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            store.note_skip(str(source), 'Packet is not UTF-8')
            continue
        ticket = store.ingest(str(source), sha256(data).hexdigest(), text, skill_version,
                              auto_model=auto_model, inbox=inbox, output_format=output_format)
        if ticket is not None:
            created.append(ticket)
    return created
