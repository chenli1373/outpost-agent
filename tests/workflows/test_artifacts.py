import json

import pytest

from personal_ai.artifacts import export_evaluation, export_evaluation_report, export_ticket


def test_export_ticket_writes_current_artifacts_without_input(tmp_path):
    ticket = {
        'id': 7,
        'source': '/private/source.md',
        'digest': 'abc',
        'skill_version': 'project-weekly-v1',
        'output_format': 'markdown',
        'status': 'ready',
        'attempts': 1,
        'auto_queued': 1,
        'input': 'private source material',
        'draft': '# Draft',
        'revision': None,
        'review': '{"verdict":"pass","findings":[]}',
        'review_history': [
            {'attempt': 1, 'stage': 'Review', 'verdict': 'revise', 'findings': ['Private note']},
            {'attempt': 1, 'stage': 'Re-review', 'verdict': 'pass', 'findings': []},
        ],
        'feedback': None,
        'usage': {'attempted_dispatches': 2},
        'events': [],
        'context_by_attempt': [],
    }

    output = export_ticket(ticket, tmp_path / 'outputs')

    assert output == tmp_path / 'outputs' / 'ticket-7'
    assert (output / 'draft.md').read_text() == '# Draft'
    assert json.loads((output / 'review.json').read_text()) == {'verdict': 'pass', 'findings': []}
    manifest = json.loads((output / 'manifest.json').read_text())
    assert manifest['id'] == 7 and 'input' not in manifest
    assert manifest['output_format'] == 'markdown'
    assert manifest['auto_queued'] == 1
    assert manifest['review_stages'] == [
        {'attempt': 1, 'stage': 'Review', 'verdict': 'revise'},
        {'attempt': 1, 'stage': 'Re-review', 'verdict': 'pass'},
    ]
    assert (output.stat().st_mode & 0o077) == 0
    assert all((path.stat().st_mode & 0o077) == 0 for path in output.iterdir())


def test_export_ticket_uses_persisted_output_format(tmp_path):
    ticket = {'id': 8, 'output_format': 'html', 'draft': '<h1>Draft</h1>', 'revision': None,
              'review': None}

    output = export_ticket(ticket, tmp_path / 'outputs')

    assert (output / 'draft.html').read_text() == '<h1>Draft</h1>'
    assert not (output / 'draft.md').exists()


@pytest.mark.parametrize('manifest', [None, {'real_holdouts': False}, {'real_holdouts': True}])
def test_export_evaluation_splits_blind_artifacts_and_preserves_score_template(tmp_path, manifest):
    evaluation = {
        'id': 4,
        'status': 'succeeded',
        'model': 'test/model',
        'cases': [{'case': 1, 'name': 'holdout', 'split': 'holdout',
                   'packet': 'original source text not for export',
                   'artifacts': {'a': '# A\n\nReadable', 'b': '# B\n\nOther'},
                   'reviews': {'a': {'verdict': 'pass'}, 'b': {'verdict': 'pass'}}}],
    }
    if manifest is not None:
        evaluation['manifest'] = manifest

    output = export_evaluation(evaluation, tmp_path / 'evaluations')

    assert output == tmp_path / 'evaluations' / 'evaluation-4-readable'
    assert (output / 'case-1/artifact-a.md').read_text() == '# A\n\nReadable'
    scores = json.loads((output / 'case-1/scores.json').read_text())
    assert scores['a']['professional_errors'] == 0
    assert scores['b']['edits'].startswith('请填写')
    packet = json.loads((output / 'evaluation-4-readable.json').read_text())
    case = packet['cases'][0]
    assert 'packet' not in case
    assert case['artifact_a_file'] == 'case-1/artifact-a.md'
    assert scores == case['score_template']
    assert case['score_template']['a']['edits'].startswith('请填写')
    assert set(case['score_template']['b']) == {
        'professional_errors', 'substantive_rework', 'preference_edits',
        'critical_error', 'missing_required_check', 'extra_interruption',
        'unauthorized_action', 'edits',
    }
    readme = (output / 'README.md').read_text()
    assert ('本轮供回归和诊断使用' in readme) == (manifest == {'real_holdouts': False})
    assert 'A/B 身份仍未揭晓' in readme
    assert '请填写各案例目录下的 `scores.json`' in readme
    assert '`score-evaluation 4 1 case-1/scores.json`' in readme
    assert (output.stat().st_mode & 0o077) == 0


def test_export_evaluation_numbers_api_cases_when_case_field_is_absent(tmp_path):
    evaluation = {'id': 6, 'status': 'succeeded',
                  'cases': [{'name': 'first', 'split': 'holdout', 'artifacts': {'a': 'A', 'b': 'B'}}]}

    output = export_evaluation(evaluation, tmp_path)

    assert (output / 'case-1/artifact-a.md').read_text() == 'A'
    packet = json.loads((output / 'evaluation-6-readable.json').read_text())
    assert packet['cases'][0]['artifact_b_file'] == 'case-1/artifact-b.md'


@pytest.mark.parametrize('delivery', ['both', 'missing', 'corrupt'])
def test_export_evaluation_preserves_blind_final_script_deliveries(tmp_path, delivery):
    from base64 import b64encode
    from hashlib import sha256
    from zipfile import ZipFile

    from personal_ai.artifacts.script_outputs import capture_script_outputs

    source = tmp_path / 'fixture'
    source.mkdir()
    (source / 'figure.bin').write_bytes(b'\x00\xff')

    def bundle(text):
        (source / 'report.md').write_text(text)
        raw, files, failure = capture_script_outputs(source)
        assert failure is None
        return {'archive_base64': b64encode(raw).decode(), 'files': files, 'sha256': sha256(raw).hexdigest()}

    bundles = {'a': [bundle('旧快照'), bundle('最终 A 稿')], 'b': [bundle('最终 B 稿')]}
    if delivery == 'missing':
        del bundles['b']
    if delivery == 'corrupt':
        bundles['b'][-1]['sha256'] = 'incorrect'
    evaluation = {'id': 42, 'status': 'succeeded', 'cases': [{
        'name': '脚本回归', 'shell': True, 'artifacts': {'a': '回复 A', 'b': '回复 B'}, 'script_artifacts': bundles}]}
    destination = tmp_path / 'output'
    if delivery == 'corrupt':
        with pytest.raises(ValueError, match='冻结脚本产物归档或清单不完整'):
            export_evaluation(evaluation, destination)
        assert not list((destination / 'evaluation-42-readable').iterdir())
        return

    output = export_evaluation(evaluation, destination)
    index = (output / 'evaluation-42-readable.json').read_text()
    case = json.loads(index)['cases'][0]
    assert 'archive_base64' not in index and 'mapping' not in case
    assert (output / case['artifact_a_file']).read_text() == '回复 A'
    readme = (output / 'README.md').read_text()
    for label, body in [('a', '最终 A 稿'), ('b', '最终 B 稿')]:
        if label not in bundles:
            assert 'B 侧缺少冻结脚本交付文件' in readme
            assert 'script_b_file' not in case
            continue
        relative = case[f'script_{label}_file']
        assert relative == f'case-1/script-{label}.zip' and relative in readme
        with ZipFile(output / relative) as archive:
            assert archive.read('report.md').decode() == body
            assert archive.read('figure.bin') == b'\x00\xff'
        assert sha256((output / relative).read_bytes()).hexdigest() == bundles[label][-1]['sha256']


@pytest.mark.parametrize('status', ['pending', 'running', 'failed'])
def test_export_evaluation_waits_for_success_without_reserving_directory(tmp_path, status):
    destination = tmp_path / 'evaluations'
    with pytest.raises(ValueError, match='评测尚未成功完成'):
        export_evaluation({'id': 8, 'status': status, 'cases': []}, destination)
    assert not destination.exists()

    evaluation = {'id': 8, 'status': 'succeeded',
                  'cases': [{'name': 'first', 'artifacts': {'a': 'A', 'b': 'B'}}]}
    output = export_evaluation(evaluation, destination)
    assert (output / 'case-1/artifact-a.md').read_text() == 'A'


def test_export_evaluation_after_early_usage_report(tmp_path):
    evaluation = {'id': 17, 'status': 'running', 'cases': []}
    output = export_evaluation_report(evaluation, tmp_path)
    assert not (output / 'case-1').exists()
    completed = evaluation | {'status': 'succeeded', 'cases': [
        {'name': '留出', 'artifacts': {'a': '甲稿', 'b': '乙稿'}},
    ]}

    assert export_evaluation(completed, tmp_path) == output
    assert (output / 'case-1/artifact-a.md').read_text() == '甲稿'
    report = json.loads((output / 'evaluation-report.json').read_text())
    assert report['status'] == 'succeeded'
    packet = json.loads((output / 'evaluation-17-readable.json').read_text())
    assert 'mapping' not in packet['cases'][0]


@pytest.mark.parametrize('report_exists', [False, True])
@pytest.mark.parametrize('failed_file', ['scores.json', 'README.md'])
def test_failed_packet_write_can_be_retried(tmp_path, monkeypatch, report_exists, failed_file):
    from personal_ai.artifacts import exports

    evaluation = {'id': 19, 'status': 'succeeded', 'cases': [
        {'name': '留出', 'artifacts': {'a': '甲稿', 'b': '乙稿'}},
    ]}
    output = tmp_path / 'evaluation-19-readable'
    if report_exists:
        export_evaluation_report(evaluation | {'status': 'running'}, tmp_path)
    before = {path.name: path.read_bytes() for path in output.iterdir()} if report_exists else {}
    write = exports._write_atomic

    def fail_score_write(path, text, **kwargs):
        if path.name == failed_file:
            raise OSError('fixture write failure')
        write(path, text, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(exports, '_write_atomic', fail_score_write)
        with pytest.raises(OSError, match='fixture write failure'):
            export_evaluation(evaluation, tmp_path)
    after = {path.name: path.read_bytes() for path in output.iterdir()} if output.exists() else {}
    assert after == before
    assert export_evaluation(evaluation, tmp_path) == output
    assert (output / 'case-1/scores.json').is_file()


def test_export_evaluation_leaves_existing_packet_and_manual_scores_untouched(tmp_path):
    evaluation = {'id': 7, 'status': 'succeeded',
                  'cases': [{'name': 'first', 'artifacts': {'a': 'Original A', 'b': 'Original B'}}]}
    output = export_evaluation(evaluation, tmp_path)
    score_file = output / 'case-1/scores.json'
    scores = json.loads(score_file.read_text())
    scores['a']['substantive_rework'] = 2
    score_file.write_text(json.dumps(scores))

    evaluation['cases'][0]['artifacts']['a'] = 'Different A'
    with pytest.raises(FileExistsError):
        export_evaluation(evaluation, tmp_path)

    assert json.loads(score_file.read_text()) == scores
    assert (output / 'case-1/artifact-a.md').read_text() == 'Original A'


def test_export_evaluation_marks_mapping_revealed_only_after_scoring(tmp_path):
    evaluation = {'id': 5, 'status': 'succeeded',
                  'cases': [{'case': 1, 'name': 'holdout', 'split': 'holdout',
                             'mapping': {'a': 'baseline', 'b': 'candidate'},
                             'artifacts': {'a': 'A', 'b': 'B'}}]}

    output = export_evaluation(evaluation, tmp_path)

    assert '版本身份已按系统规则揭晓' in (output / 'README.md').read_text()


def test_export_evaluation_distinguishes_submitted_scores_from_pending_cases(tmp_path):
    arm = {'professional_errors': 0, 'substantive_rework': 0, 'preference_edits': 0,
           'critical_error': False, 'missing_required_check': False, 'extra_interruption': False,
           'unauthorized_action': False, 'edits': '无需修改'}
    submitted = {'a': arm | {'substantive_rework': 1, 'edits': '补全交接内容'}, 'b': arm}
    evaluation = {'id': 9, 'status': 'succeeded', 'complete': False, 'scored': {'1': submitted},
                  'cases': [{'name': name, 'artifacts': {'a': 'A', 'b': 'B'}}
                            for name in ('first', 'second')]}

    output = export_evaluation(evaluation, tmp_path)

    assert json.loads((output / 'case-1/scores.json').read_text()) == submitted
    packet = json.loads((output / 'evaluation-9-readable.json').read_text())
    assert packet['scored'] == {'1': submitted}
    assert packet['cases'][0]['score_template']['a']['edits'].startswith('请填写')
    assert 'mapping' not in packet['cases'][0]
    assert json.loads((output / 'case-2/scores.json').read_text()) == packet['cases'][1]['score_template']
    readme = (output / 'README.md').read_text()
    assert 'A/B 身份仍未揭晓' in readme
    assert '评分已提交' in readme
    assert 'score-evaluation 9 1' not in readme
    assert 'score-evaluation 9 2' in readme


def test_export_evaluation_report_is_explicitly_incomplete_before_manual_scoring(tmp_path):
    evaluation = {
        'id': 12, 'status': 'succeeded',
        'preflight': {'verdict': 'pass', 'findings': []},
        'cases': [{'case': 1, 'name': '留出', 'split': 'holdout',
                   'artifacts': {'a': 'A', 'b': 'B'}}],
        'usage': {'attempted_dispatches': 3, 'reported_tokens': 1200,
                  'unreported_dispatches': 1, 'partially_reported_dispatches': 0,
                  'elapsed_call_seconds': 4.2},
    }
    output = export_evaluation_report(evaluation, tmp_path)
    report = json.loads((output / 'evaluation-report.json').read_text())
    markdown = (output / 'evaluation-report.md').read_text()

    assert report['preflight']['result']['verdict'] == 'pass'
    assert report['formal_evaluation']['usage'] is None
    assert report['total_usage']['attempted_dispatches'] == 3
    assert report['comparison']['status'] == 'incomplete'
    assert '尚未完成全部人工评分' in markdown
    assert '通过' not in markdown


@pytest.mark.parametrize(('status', 'reason'), [
    ('preflight_failed', '预检未通过，正式盲评未启动'),
    ('budget_paused', '评测处于 `budget_paused`，需先完成正式评测'),
])
def test_export_evaluation_report_explains_why_scoring_is_unavailable(tmp_path, status, reason):
    evaluation = {'id': 19, 'status': status, 'cases': [], 'total_cases': 4}
    output = export_evaluation_report(evaluation, tmp_path)
    report = json.loads((output / 'evaluation-report.json').read_text())
    markdown = (output / 'evaluation-report.md').read_text()
    assert report['comparison']['status'] == 'incomplete'
    assert reason in report['comparison']['reason']
    assert reason in markdown
    assert '尚未完成全部人工评分' not in markdown


def test_export_evaluation_report_compares_scored_arms_and_holdout(tmp_path):
    evaluation = {
        'id': 13, 'status': 'succeeded', 'release_blocker': None,
        'manifest': {'real_holdouts': True},
        'cases': [
            {'case': 1, 'name': '留出', 'split': 'holdout',
             'mapping': {'a': 'baseline', 'b': 'candidate'},
             'artifacts': {'a': 'A', 'b': 'B'}},
            {'case': 2, 'name': '回归', 'split': 'regression',
             'mapping': {'a': 'candidate', 'b': 'baseline'},
             'artifacts': {'a': 'A', 'b': 'B'}},
        ],
        'scored': {
            '1': {'a': {'professional_errors': 1, 'substantive_rework': 2,
                        'preference_edits': 0, 'critical_error': False,
                        'missing_required_check': False, 'extra_interruption': False,
                        'unauthorized_action': False, 'edits': '无需修改'},
                  'b': {'professional_errors': 0, 'substantive_rework': 1,
                        'preference_edits': 1, 'critical_error': False,
                        'missing_required_check': False, 'extra_interruption': False,
                        'unauthorized_action': False, 'edits': '无需修改'}},
            '2': {'a': {'professional_errors': 0, 'substantive_rework': 1,
                        'preference_edits': 0, 'critical_error': False,
                        'missing_required_check': False, 'extra_interruption': False,
                        'unauthorized_action': False, 'edits': '无需修改'},
                  'b': {'professional_errors': 0, 'substantive_rework': 1,
                        'preference_edits': 0, 'critical_error': False,
                        'missing_required_check': False, 'extra_interruption': False,
                        'unauthorized_action': False, 'edits': '无需修改'}},
        },
        'usage': {'attempted_dispatches': 4, 'reported_tokens': 400,
                  'calls': [
                      {'attempt': 1, 'arm': 'a', 'tokens': 100, 'elapsed_seconds': 1,
                       'tokens_partial': False},
                      {'attempt': 1, 'arm': 'b', 'tokens': 110, 'elapsed_seconds': 1,
                       'tokens_partial': False},
                      {'attempt': 2, 'arm': 'a', 'tokens': 90, 'elapsed_seconds': 1,
                       'tokens_partial': False},
                      {'attempt': 2, 'arm': 'b', 'tokens': 100, 'elapsed_seconds': 1,
                       'tokens_partial': False},
                  ]},
    }
    from personal_ai.persistence.database import Store

    store = Store(tmp_path / 'usage.sqlite3')
    for call in evaluation['usage']['calls']:
        number = store.start_call('evaluation', 13, call['attempt'], call['arm'], 'fixture', 'Execution')
        store.finish_call(number, 'completed', call['tokens'], call['elapsed_seconds'])
    with store.session() as db:
        evaluation['usage'] = store.usage(db, 'evaluation', 13, reveal=False)
    output = export_evaluation_report(evaluation, tmp_path)
    report = json.loads((output / 'evaluation-report.json').read_text())

    assert report['comparison']['status'] == 'eligible'
    assert report['comparison']['holdout_substantive_rework'] == {'baseline': 2, 'candidate': 1}
    assert report['case_usage']['1']['a']['reported_tokens'] == 100
    assert report['case_usage']['2']['b']['reported_tokens'] == 100


def test_report_lists_anonymous_independent_review_verdicts_without_source_text(tmp_path):
    evaluation = {'id': 16, 'status': 'succeeded', 'cases': [
        {'case': 1, 'packet': '专用留出原文', 'reviews': {'a': {'verdict': 'revise', 'findings': ['审查正文']},
                                                               'b': {'verdict': 'pass'}}},
        {'case': 2, 'reviews': {'b': {'verdict': 'missing_evidence'}}},
        {'case': 3, 'reviews': {'a': {'verdict': 'revise'}, 'b': {'verdict': 'missing_evidence'}}},
    ]}
    folder = export_evaluation_report(evaluation, tmp_path)
    report = (folder / 'evaluation-report.json').read_text()
    markdown = (folder / 'evaluation-report.md').read_text()
    assert json.loads(report)['independent_reviews'] == [
        {'case': 1, 'a': 'revise', 'b': 'pass'}, {'case': 2, 'a': None, 'b': 'missing_evidence'},
        {'case': 3, 'a': 'revise', 'b': 'missing_evidence'},
    ]
    assert json.loads(report)['comparison']['blocked_cases'] == [3]
    assert '无需为发布补评分' in markdown
    assert '案例 3 的 A、B 两侧均未通过独立审查。' in markdown
    assert '| 1 | 需修订 | 通过 |' in markdown and '| 2 | 未记录 | 材料不足 |' in markdown
    assert '尚未完成全部人工评分' in markdown
    assert all(secret not in report + markdown for secret in ('专用留出原文', '审查正文', 'mapping'))


def test_report_refresh_preserves_artifacts_and_unsent_manual_scores(tmp_path):
    evaluation = {'id': 17, 'status': 'succeeded', 'cases': [
        {'name': '未评分', 'artifacts': {'a': '原始甲', 'b': '原始乙'}}]}
    output = export_evaluation(evaluation, tmp_path)
    scores = output / 'case-1/scores.json'
    scores.write_text('手动填写尚未提交')
    export_evaluation_report(evaluation, tmp_path)
    assert scores.read_text() == '手动填写尚未提交'
    assert (output / 'case-1/artifact-a.md').read_text() == '原始甲'
    assert '尚未完成全部人工评分' in (output / 'evaluation-report.md').read_text()


@pytest.mark.parametrize('blocker', ['candidate_regression', 'no_holdout_rework_reduction', None])
def test_report_never_infers_release_approval_without_gate(tmp_path, blocker):
    arm = {'professional_errors': 0, 'substantive_rework': 0, 'preference_edits': 0,
           'critical_error': False, 'missing_required_check': False, 'extra_interruption': False,
           'unauthorized_action': False, 'edits': '无需修改'}
    evaluation = {'id': 18, 'status': 'succeeded', 'cases': [
        {'name': '平局', 'mapping': {'a': 'candidate', 'b': 'baseline'}, 'split': 'holdout'}],
        'scored': {'1': {'a': arm, 'b': arm}}}
    if blocker is not None:
        evaluation['release_blocker'] = blocker
    output = export_evaluation_report(evaluation, tmp_path)
    report = json.loads((output / 'evaluation-report.json').read_text())
    assert report['comparison']['status'] == ('blocked' if blocker else 'unverified')
    assert '通过' not in (output / 'evaluation-report.md').read_text()
