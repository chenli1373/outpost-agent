"""整包对照的运行实现标识；不复制凭据、环境变量或业务材料。"""

from hashlib import sha256
from importlib.metadata import distributions
import json
from pathlib import Path
import subprocess
import sys

from ..adapters.pi.runner import ROOT
from ..persistence.database import StateConflict


def replay_environment(root=ROOT):
    root = Path(root)
    files = sorted(path for path in (root / 'src').rglob('*')
                   if path.is_file() and path.suffix in {'.py', '.mts'})
    if not files:
        raise StateConflict('无法识别对照执行的 Runtime 源码')
    files.extend(root / name for name in ('pyproject.toml', 'uv.lock', 'package.json', 'package-lock.json'))
    files.append(root / 'node_modules/@earendil-works/pi-coding-agent/package.json')
    try:
        hashes = {str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest() for path in files}
        node = subprocess.run([str(root / 'node_modules/.bin/node'), '--version'],
                              check=True, capture_output=True, text=True, timeout=5).stdout.strip()
        executables = {}
        for name, executable in (('node', root / 'node_modules/.bin/node'), ('python', Path(sys.executable))):
            target = executable.resolve(strict=True)
            digest = sha256()
            with target.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            executables[name] = {'path': str(target), 'sha256': digest.hexdigest()}
    except (OSError, subprocess.SubprocessError) as error:
        raise StateConflict('无法核对对照 Runtime 的源码、依赖或 Node 版本') from error
    value = {'python': sys.version, 'platform': sys.platform, 'node': node,
             'executables': executables,
             'python_packages': sorted([item.metadata['Name'], item.version] for item in distributions()),
             'files': hashes}
    return {'digest': sha256(json.dumps(value, sort_keys=True).encode()).hexdigest(), 'manifest': value}
