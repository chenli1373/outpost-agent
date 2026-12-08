"""审查输入必须来自冻结归档；不执行HTML/脚本，不把二进制冒充已检查。"""
import base64
from hashlib import sha256
import json

import pytest

from personal_ai.artifacts.script_outputs import capture_script_outputs
from personal_ai.evaluation.script_artifacts import render_script_artifact
from personal_ai.persistence.database import StateConflict


@pytest.fixture
def artifact(tmp_path):
    (tmp_path / 'report.md').write_text('# 结果\n\n完整正文\n')
    (tmp_path / 'page.html').write_text('<script>do_not_execute()</script>')
    (tmp_path / 'image.bin').write_bytes(b'\0\xff')
    raw, manifest, failure = capture_script_outputs(tmp_path)
    assert failure is None
    return {'archive_base64': base64.b64encode(raw).decode(), 'files': manifest, 'sha256': sha256(raw).hexdigest()}


def test_review_uses_full_text_and_identifies_uninspected_binary(artifact):
    rendered = render_script_artifact(artifact)
    files = json.loads(rendered[rendered.index('[\n'):])
    by_name = {item['path']: item for item in files}
    assert by_name['report.md']['text'] == '# 结果\n\n完整正文\n'
    assert by_name['page.html']['text'] == '<script>do_not_execute()</script>'
    assert by_name['image.bin'] == {'path': 'image.bin', 'bytes': 2, 'review_status': 'binary_not_inspected'}
    assert artifact['archive_base64'] not in rendered


@pytest.mark.parametrize('change', ['base64', 'digest', 'manifest', 'missing'])
def test_corrupt_or_incomplete_artifact_cannot_enter_review(artifact, change):
    if change == 'base64':
        artifact['archive_base64'] = 'not base64!'
    elif change == 'digest':
        artifact['sha256'] = 'wrong'
    elif change == 'manifest':
        artifact['files'][0]['sha256'] = 'wrong'
    else:
        del artifact['files']
    with pytest.raises(StateConflict, match='不能交付审查'):
        render_script_artifact(artifact)
