from datetime import date
from io import BytesIO
import json
import sys

import pytest

from personal_ai import __main__ as cli


@pytest.mark.parametrize(('command', 'payload', 'folder', 'filename'), [
    (['--source', 'weekly', 'export', '1'],
     {'id': 1, 'source': '/intern-logs/record.md', 'draft': '周报草稿'},
     ['weekly', '2027', '2027-01-01'], 'ticket-1/draft.md'),
    (['export-evaluation', '2'], {'id': 2, 'status': 'succeeded', 'cases': []},
     ['evaluations'], 'evaluation-2-readable/README.md'),
    (['export-evaluation-report', '2'], {'id': 2, 'status': 'preflight_failed', 'cases': []},
     ['evaluations'], 'evaluation-2-readable/evaluation-report.md'),
    (['--source', 'weekly', 'export-skill-revision', '2'],
     {'id': 2, 'status': 'failed', 'active_version': 'weekly-v1', 'parent': 'weekly-v1',
      'artifacts': {'feedback': [], 'candidate': None}},
     ['skill-revisions'], 'skill-revision-2/README.md'),
    (['export-skill-publication', '2'],
     {'id': 2, 'version': 'installed-new', 'parent': 'installed-old', 'active_version': 'installed-new',
      'evaluation_id': 3, 'diff': 'diff', 'assessment': {}, 'samples': []},
     ['skill-revisions'], 'installed-skill-publication-2/README.md'),
    (['runtime-export', '3', '4'],
     {'task_id': 3, 'id': 4, 'format': 'text/plain', 'content': '工作结果'},
     ['runtime'], 'runtime-3-artifact-4.txt'),
])
@pytest.mark.parametrize('development', [False, True])
@pytest.mark.parametrize('explicit_destination', [False, True])
def test_export_destination(tmp_path, monkeypatch, command, payload, folder, filename, explicit_destination, development):
    class ExportDate(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)

    monkeypatch.setattr(cli, 'date', ExportDate)
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('fixture-token')
    monkeypatch.setattr(cli.Path, 'home', lambda: tmp_path)
    if development:
        (state / 'dev-model-budget').mkdir()
    root = tmp_path / 'outputs' if development else tmp_path / 'personal-ai-data' / 'outputs'
    destination = root.joinpath(*folder)
    argv = ['personal-ai', '--state', str(state), *command]
    if explicit_destination:
        destination = root / 'delivery' if development else tmp_path / 'delivery'
        argv.extend(['--destination', str(destination)])
    monkeypatch.setattr(sys, 'argv', argv)

    class Opener:
        def open(self, req, *, timeout):
            return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    assert (destination / filename).is_file()
    if explicit_destination:
        assert not root.joinpath(*folder).exists()


def test_development_exports_reject_a_destination_outside_the_run(tmp_path, capsys):
    state = tmp_path / 'run' / 'state'
    (state / 'dev-model-budget').mkdir(parents=True)
    with pytest.raises(SystemExit) as failure:
        cli.main(['--state', str(state), 'runtime-export', '3', '4', '--destination', str(tmp_path / 'daily')])
    assert failure.value.code == 2
    assert '开发验收的导出目标须位于' in capsys.readouterr().err


@pytest.mark.parametrize('available', [False, True])
def test_runtime_partial_displays_incomplete_text_without_json_escaping(tmp_path, monkeypatch, capsys, available):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')
    payload = {'task_id': 3, 'available': available, 'complete': False}
    if available:
        payload.update(model_call_id=5, content='第一段\n\n- 第二段')

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url.endswith('/runtime/tasks/3/partial-response')
            assert request.get_method() == 'GET'
            return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'runtime-partial', '3'])
    cli.main()
    output = capsys.readouterr().out
    if available:
        assert '未完成正文' in output and '未验收' in output
        assert '第一段\n\n- 第二段' in output
    else:
        assert '没有已保存' in output


def test_output_continuation_cli_binds_expected_call(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('test-token')

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url.endswith('/runtime/tasks/3/continue-output?expected_model_call_id=5')
            assert request.get_method() == 'POST'
            return BytesIO(b'{"task_id":3,"status":"running"}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), 'runtime-continue-output',
                                    '3', '--expected-model-call-id', '5'])
    cli.main()
