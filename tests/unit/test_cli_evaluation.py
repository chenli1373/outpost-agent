from http.client import IncompleteRead
from io import BytesIO
import json
from shlex import split as shell_split
import sys
from urllib.error import HTTPError

import pytest

from personal_ai import __main__ as cli
from personal_ai.artifacts import exports


def test_freeze_skill_correction_submits_manifest_to_selected_source(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('fixture-token')
    manifest = tmp_path / 'trial.json'
    body = {'ticket_ids': [1, 2], 'explicit_change': '按工单原文核对交接条件', 'regression_ticket_ids': [1, 2],
            'cases': [{'name': '留出甲', 'packet': '甲'}, {'name': '留出乙', 'packet': '乙'}],
            'real_holdouts': True, 'allow_public_evaluation': True}
    manifest.write_text(json.dumps(body, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), '--port', '8766',
                                      '--source', 'weekly', 'freeze-skill-correction', str(manifest)])

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == 'http://127.0.0.1:8766/skills/observation-batches/corrections?source=weekly'
            assert req.get_method() == 'POST' and req.get_header('Authorization') == 'Bearer fixture-token'
            assert json.loads(req.data) == body
            return BytesIO(b'{"batch_id":4}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


def test_score_evaluation_uses_selected_state_port_and_case(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('fixture-token')
    score = tmp_path / 'scores.json'
    body = {'a': {'edits': '补充已确认的交接结果'}, 'b': {'edits': '无需修改'}}
    score.write_text(json.dumps(body, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), '--port', '8766',
                                      'score-evaluation', '4', '2', str(score)])

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == 'http://127.0.0.1:8766/evaluations/4/cases/2'
            assert req.get_method() == 'PUT' and req.get_header('Authorization') == 'Bearer fixture-token'
            assert json.loads(req.data) == body
            return BytesIO(b'{"id":4}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


@pytest.mark.parametrize(('command', 'label'), [
    (['score-evaluation', '4', '2'], '评分文件'),
    (['suggest-skill-holdouts'], '留出材料清单'),
    (['freeze-skill-trial', '4'], '评测清单'),
    (['freeze-skill-correction'], '纠正批次清单'),
])
@pytest.mark.parametrize(('contents', 'message'), [(None, '无法读取'), (b'\xff', '检查路径和 UTF-8 编码'),
                                                   (b'{\n  "a":', '第 2 行、第 7 列'),
                                                   (b'{"a": {"packet": "first", "packet": "second"}}',
                                                    '字段重复.*packet')])
def test_evaluation_cli_reports_local_file_errors_before_connecting(tmp_path, monkeypatch, command, label,
                                                                   contents, message):
    manifest = tmp_path / 'manifest.json'
    if contents is not None:
        manifest.write_bytes(contents)
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *command, str(manifest)])
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: pytest.fail('invalid file sent to API'))
    with pytest.raises(SystemExit, match=message) as failure:
        cli.main()
    assert label in str(failure.value) and str(manifest) in str(failure.value)


def test_retry_evaluation_uses_selected_state_port_and_source(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('fixture-token')
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), '--port', '8766',
                                      '--source', 'weekly', 'retry-evaluation', '5'])

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == 'http://127.0.0.1:8766/evaluations/5/retry?source=weekly'
            assert req.get_method() == 'POST' and req.get_header('Authorization') == 'Bearer fixture-token'
            return BytesIO(b'{"id":6,"status":"queued"}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()


@pytest.mark.parametrize('command', ['retry-evaluation', 'score-evaluation', 'freeze-skill-trial',
                                     'freeze-skill-correction'])
@pytest.mark.parametrize('failure', ['timeout', 'truncated', 'invalid_json', '429', '503', '409'])
def test_evaluation_mutation_reports_uncertain_outcome_without_resending(tmp_path, monkeypatch, failure, command):
    state = tmp_path / 'review state'
    state.mkdir()
    (state / 'api.token').write_text('fixture-token')
    options = ['--state', str(state), '--port', '8766', '--source', 'weekly']
    if command == 'retry-evaluation':
        extra = ['--extra-calls', '2']
        expected = ('POST', 'http://127.0.0.1:8766/evaluations/5/retry?extra_calls=2&source=weekly')
    elif command == 'score-evaluation':
        score = tmp_path / 'scores.json'
        score.write_text('{}')
        extra = ['2', str(score)]
        expected = ('PUT', 'http://127.0.0.1:8766/evaluations/5/cases/2?source=weekly')
    else:
        manifest = tmp_path / 'trial.json'
        manifest.write_text('{}')
        if command == 'freeze-skill-trial':
            extra = [str(manifest), '--project-key', 'weekly demo']
            expected = ('POST', 'http://127.0.0.1:8766/skills/observation-batches/5/trial?project_key=weekly+demo&source=weekly')
        else:
            extra = [str(manifest)]
            expected = ('POST', 'http://127.0.0.1:8766/skills/observation-batches/corrections?source=weekly')
    ids = [] if command == 'freeze-skill-correction' else ['5']
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, command, *ids, *extra])
    requests = []

    class Opener:
        def open(self, req, *, timeout):
            requests.append((req.get_method(), req.full_url))
            if failure == 'timeout':
                raise TimeoutError('fixture timeout')
            if failure == 'truncated':
                raise IncompleteRead(b'{"id":', 2)
            if failure == 'invalid_json':
                return BytesIO(b'{"id":')
            raise HTTPError(req.full_url, int(failure), 'fixture rejection', {}, BytesIO(b'{"detail":"rejected"}'))

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert requests == [expected]
    if failure == '409':
        assert str(error.value) == 'API error 409: rejected'
    else:
        lookup = ['evaluation', '5']
        if command == 'retry-evaluation':
            assert '续跑结果未确认' in str(error.value)
            assert 'continued_by' in str(error.value)
        elif command == 'score-evaluation':
            assert '评分提交结果未确认' in str(error.value)
            assert 'scored' in str(error.value) and '案例 2' in str(error.value)
        else:
            assert '冻结结果未确认' in str(error.value)
            lookup = ['skill-observations']
            if command == 'freeze-skill-trial':
                assert '批次 5' in str(error.value)
                lookup += ['--project-key', 'weekly demo']
            else:
                assert 'trial.correction_ticket_ids' in str(error.value)
        assert shell_split(str(error.value).splitlines()[-1]) == [
            'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', *options, *lookup,
        ]


@pytest.mark.parametrize('turns', ['single', 'multi', 'mismatched'])
@pytest.mark.parametrize('purpose', [None, 'original_package_comparison', 'package_comparison'])
def test_export_evaluation_keeps_service_and_paths_in_score_and_report_commands(tmp_path, monkeypatch, turns, purpose):
    multi_turn = turns != 'single'
    state = tmp_path / 'review state'
    state.mkdir()
    (state / 'api.token').write_text('fixture-token')
    destination = tmp_path / 'blind review'
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(state), '--port', '8766', '--source', 'weekly',
                                      'export-evaluation', '4', '--destination', str(destination)])

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == 'http://127.0.0.1:8766/evaluations/4?source=weekly'
            case = {'name': '留出', 'artifacts': {'a': '稿件甲', 'b': '稿件乙'}}
            if multi_turn:
                case['prior_replies'] = {'a': ['甲首轮', '甲次轮'], 'b': ['乙首轮', '乙次轮']}
                case['packet'] = '首轮问题'
                case['followups'] = ['次轮问题', '末轮问题']
                if turns == 'mismatched':
                    case['followups'].pop()
            return BytesIO(json.dumps({'id': 4, 'status': 'succeeded', 'cases': [case],
                                      'manifest': {'purpose': purpose},
                                      'required_checks': '保留未验收状态。\n核对完成范围。' if turns != 'single' else None}).encode())

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    packet = destination / 'evaluation-4-readable'
    readme = (packet / 'README.md').read_text()
    assert ('模型审查结论对应本案例绑定场景的末轮稿件' in readme) is (multi_turn and purpose is not None)
    assert 'A/B 身份仍未揭晓' in readme
    assert '启动使用原状态目录和来源配置的 Personal AI 服务' in readme
    assert '同步修改命令中的 `--port`' in readme
    checks = packet / 'required-checks.md'
    if multi_turn:
        assert f'[冻结的必查项]({checks.name})' in readme
        assert checks.read_text() == '保留未验收状态。\n核对完成范围。'
    else:
        assert not checks.exists()
    line, = [line for line in readme.splitlines() if 'score-evaluation' in line]
    assert shell_split(line.split('`')[1]) == [
        'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', '--state', str(state),
        '--port', '8766', '--source', 'weekly', 'score-evaluation', '4', '1', str(packet / 'case-1/scores.json'),
    ]
    report_line, = [line for line in readme.splitlines() if 'export-evaluation-report' in line]
    assert shell_split(report_line.split('`')[1]) == [
        'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', '--state', str(state),
        '--port', '8766', '--source', 'weekly', 'export-evaluation-report', '4', '--destination', str(destination),
    ]

    for turn, question in enumerate(('首轮问题', '次轮问题', '末轮问题'), 1):
        relative = f'case-1/user-turn-{turn}.md'
        if turns == 'multi' and purpose is not None:
            assert relative in readme
            assert (packet / relative).read_text() == question
        else:
            assert not (packet / relative).exists()

    for label, prefix in [('a', '甲'), ('b', '乙')]:
        for turn, suffix in enumerate(('首轮', '次轮'), 1):
            relative = f'case-1/reply-{label}-turn-{turn}.md'
            if multi_turn:
                assert relative in readme
                assert (packet / relative).read_text() == prefix + suffix
            else:
                assert not (packet / relative).exists()


@pytest.mark.parametrize('include_inputs', [False, True])
def test_export_evaluation_includes_frozen_case_inputs_only_on_request(tmp_path, monkeypatch, include_inputs):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'api.token').write_text('fixture-token')
    destination = tmp_path / 'blind'
    command = ['personal-ai', '--state', str(state), 'export-evaluation', '4', '--destination', str(destination)]
    if include_inputs:
        command.append('--include-case-inputs')
    monkeypatch.setattr(sys, 'argv', command)
    frozen_input = '原记录\r\n保留结尾空行。\r\n\r\n'
    frozen_arguments = '材料参数\r\n保留原始换行。\r\n'
    frozen_source = '绝对不能从当前宿主路径重读。\r\n'
    frozen_checks = ['留出仅核对来源事实。', '回归核对已批准的要求。']

    class Opener:
        def open(self, req, *, timeout):
            assert ('include_case_files=true' in req.full_url) is include_inputs
            return BytesIO(json.dumps({'id': 4, 'status': 'succeeded',
                'manifest': {'purpose': 'package_comparison'}, 'case_checks': frozen_checks,
                'case_files': {'1': {'materials/source.md': frozen_source}}, 'cases': [
                {'name': '留出', 'packet': frozen_input, 'skill_arguments': frozen_arguments,
                 'artifacts': {'a': '稿件甲', 'b': '稿件乙'}},
                {'name': '历史', 'artifacts': {'a': '旧稿甲', 'b': '旧稿乙'}},
            ]}).encode())

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    packet = destination / 'evaluation-4-readable'
    readme = (packet / 'README.md').read_text()
    manifest = json.loads((packet / 'evaluation-4-readable.json').read_text())
    input_file = packet / 'case-1/case-input.md'
    assert input_file.exists() is include_inputs
    assert not (packet / 'case-2/case-input.md').exists()
    assert 'A/B 身份仍未揭晓' in readme
    assert all(not {'mapping', 'packet', 'skill_arguments'} & case.keys() for case in manifest['cases'])
    arguments_file = packet / 'case-1' / 'skill-arguments.txt'
    assert arguments_file.exists() is include_inputs
    source_file = packet / 'case-1' / 'source-1.txt'
    assert source_file.exists() is include_inputs
    assert 'case_files' not in manifest
    assert ('case-1/skill-arguments.txt' in readme) is include_inputs
    for number, (case, expected) in enumerate(zip(manifest['cases'], frozen_checks, strict=True), 1):
        relative = f'case-{number}/required-checks.md'
        assert case['required_checks_file'] == relative
        assert (packet / relative).read_text() == expected
        assert f'[Markdown]({relative})' in readme
    if include_inputs:
        assert input_file.read_bytes() == frozen_input.encode()
        assert arguments_file.read_bytes() == frozen_arguments.encode()
        assert source_file.read_bytes() == frozen_source.encode()
        assert manifest['cases'][0]['source_files'] == {'materials/source.md': 'case-1/source-1.txt'}
        assert '[文本](case-1/source-1.txt)' in readme
        assert manifest['cases'][0]['case_input_file'] == 'case-1/case-input.md'
        assert '[Markdown](case-1/case-input.md)' in readme
        assert '本案例没有已保存的共同输入' in readme
    else:
        assert 'case_input_file' not in manifest['cases'][0]


@pytest.mark.parametrize('filename', ['evaluation-report.json', 'evaluation-report.md'])
def test_export_evaluation_recovers_report_without_overwriting_scores(tmp_path, monkeypatch, filename):
    state = tmp_path / 'review state'
    state.mkdir()
    (state / 'api.token').write_text('fixture-token')
    destination = tmp_path / 'blind review'
    options = ['--state', str(state), '--port', '8766', '--source', 'weekly']
    monkeypatch.setattr(sys, 'argv', ['personal-ai', *options, 'export-evaluation', '4',
                                      '--destination', str(destination)])

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == 'http://127.0.0.1:8766/evaluations/4?source=weekly'
            return BytesIO(json.dumps({'id': 4, 'status': 'succeeded', 'cases': [
                {'name': '留出', 'artifacts': {'a': '稿件甲', 'b': '稿件乙'}},
            ]}).encode())

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    write = exports._write_atomic

    def fail_report_write(path, text, **kwargs):
        if path.name == filename:
            raise OSError('fixture report write failure')
        write(path, text, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(exports, '_write_atomic', fail_report_write)
        with pytest.raises(SystemExit, match='盲评材料已导出') as failure:
            cli.main()

    packet = destination / 'evaluation-4-readable'
    message = str(failure.value)
    assert str(packet) in message
    assert 'fixture report write failure' in message
    recovery = shell_split(message.splitlines()[-1])
    assert recovery == [
        'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai', *options,
        'export-evaluation-report', '4', '--destination', str(destination),
    ]
    assert (packet / 'README.md').is_file()
    assert (packet / 'case-1/artifact-a.md').read_text() == '稿件甲'
    score_file = packet / 'case-1/scores.json'
    scores = json.loads(score_file.read_text())
    scores['a']['substantive_rework'] = 2
    score_file.write_text(json.dumps(scores))
    score_before = score_file.read_bytes()

    monkeypatch.setattr(sys, 'argv', recovery[6:])
    cli.main()
    assert (packet / 'evaluation-report.md').is_file()
    assert (packet / 'evaluation-report.json').is_file()
    assert score_file.read_bytes() == score_before


def test_export_report_keeps_selected_service_and_does_not_create_blind_packet(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('fixture-token')
    destination = tmp_path / 'reports'
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), '--port', '8766',
                                      '--source', 'weekly', 'export-evaluation-report', '5',
                                      '--destination', str(destination)])

    class Opener:
        def open(self, req, *, timeout):
            assert req.full_url == 'http://127.0.0.1:8766/evaluations/5?source=weekly'
            return BytesIO(json.dumps({'id': 5, 'status': 'preflight_failed', 'cases': [],
                                      'preflight': {'verdict': 'revise', 'findings': ['事实错误']}}).encode())

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    output = destination / 'evaluation-5-readable'
    assert (output / 'evaluation-report.md').is_file()
    assert not (output / 'README.md').exists()
    assert not (output / 'case-1').exists()
