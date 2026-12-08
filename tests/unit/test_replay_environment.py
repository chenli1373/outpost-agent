import json
from types import SimpleNamespace

from personal_ai.evaluation.environment import replay_environment


def test_environment_fingerprint_covers_code_locks_and_versions_without_credentials(tmp_path, monkeypatch):
    (tmp_path / 'src').mkdir()
    source = tmp_path / 'src/runtime.py'
    source.write_text('value = 1')
    for name in ('pyproject.toml', 'uv.lock', 'package.json', 'package-lock.json'):
        (tmp_path / name).write_text('fixed')
    pi = tmp_path / 'node_modules/@earendil-works/pi-coding-agent'
    pi.mkdir(parents=True)
    (pi / 'package.json').write_text('{"version":"fixture"}')
    (tmp_path / '.env').write_text('PRIVATE_KEY=not-for-evaluation')
    node = tmp_path / 'node_modules/.bin/node'
    node.parent.mkdir(parents=True)
    node.write_bytes(b'node-binary-fixture')
    monkeypatch.setattr('personal_ai.evaluation.environment.subprocess.run',
                        lambda *args, **kwargs: SimpleNamespace(stdout='v24.fixture\n'))
    monkeypatch.setattr('personal_ai.evaluation.environment.distributions',
                        lambda: [SimpleNamespace(metadata={'Name': 'fixture-package'}, version='1.0')])
    original = replay_environment(tmp_path)
    assert original == replay_environment(tmp_path)
    assert json.loads(json.dumps(original)) == original
    assert '.env' not in original['manifest']['files']
    source.write_text('value = 2')
    assert replay_environment(tmp_path)['digest'] != original['digest']
    source.write_text('value = 1')
    (tmp_path / 'uv.lock').write_text('changed')
    assert replay_environment(tmp_path)['digest'] != original['digest']


def test_environment_detects_replaced_binary_even_with_unchanged_version(tmp_path, monkeypatch):
    from hashlib import sha256
    import pytest
    from personal_ai.persistence.database import StateConflict
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/runtime.py').write_text('runtime')
    for name in ('pyproject.toml', 'uv.lock', 'package.json', 'package-lock.json'):
        (tmp_path / name).write_text('fixed')
    pi = tmp_path / 'node_modules/@earendil-works/pi-coding-agent'
    pi.mkdir(parents=True)
    (pi / 'package.json').write_text('{}')
    node = tmp_path / 'node_modules/.bin/node'
    node.parent.mkdir(parents=True)
    node.write_bytes(b'node-original')
    python = tmp_path / 'python'
    python.write_bytes(b'python-original')
    monkeypatch.setattr('personal_ai.evaluation.environment.sys.executable', str(python))
    monkeypatch.setattr('personal_ai.evaluation.environment.subprocess.run',
                        lambda *args, **kwargs: SimpleNamespace(stdout='v24.same\n'))
    monkeypatch.setattr('personal_ai.evaluation.environment.distributions', lambda: [])
    original = replay_environment(tmp_path)
    assert original['manifest']['executables']['node']['sha256'] == sha256(b'node-original').hexdigest()
    node.write_bytes(b'node-modified')
    assert replay_environment(tmp_path)['digest'] != original['digest']
    node.write_bytes(b'node-original')
    python.write_bytes(b'python-modified')
    assert replay_environment(tmp_path)['digest'] != original['digest']
    python.unlink()
    with pytest.raises(StateConflict):
        replay_environment(tmp_path)
