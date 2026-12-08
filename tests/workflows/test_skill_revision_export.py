import json

import pytest

from personal_ai.artifacts import export_skill_revision
from personal_ai.artifacts import exports


def record():
    return {
        'id': 2, 'status': 'failed', 'parent': 'weekly-v1', 'active_version': 'weekly-v1',
        'stage': 'Weekly validation review', 'diagnostic': '三轮后仍有问题',
        'repair_rounds': {'used': 3, 'limit': 3}, 'usage': {'attempted_dispatches': 9},
        'artifacts': {
            'feedback': ['摘要使用列表'], 'candidate': '# 候选\n\n- 保留事实\n',
            'candidate_diff': '--- 基线\n+++ 候选\n',
            'validation_cases': [{'name': '../../outside', 'delivery': '草稿', 'condition': '摘要使用列表'},
                                 {'name': '尚未生成', 'delivery': '正式稿', 'condition': '不加来源'}],
            'samples': {'../../outside': '## 摘要\n\n- 本周完成测试\n'},
            'sample_reviews': {'../../outside': {'verdict': 'revise', 'findings': ['缺少进展章节']}},
            'history': [{'stage': 'Weekly validation format', 'error': '修正列表'}],
        },
    }


def test_export_preserves_artifacts_and_reports_missing_results(tmp_path):
    item = record()
    output = export_skill_revision(item, tmp_path)
    assert (output / 'candidate.md').read_text() == item['artifacts']['candidate']
    assert (output / 'sample-1.md').read_text() == item['artifacts']['samples']['../../outside']
    assert not (tmp_path.parent / 'outside').exists()
    report = (output / 'README.md').read_text()
    assert '状态：`failed`' in report and '当前生效版本：`weekly-v1`' in report
    assert '缺少进展章节' in report and '样稿：未记录' in report
    assert '独立审查：未记录有效结论' in report
    assert json.loads((output / 'revision.json').read_text()) == item
    assert (output.stat().st_mode & 0o077) == 0
    assert all((path.stat().st_mode & 0o077) == 0 for path in output.iterdir())


def test_export_labels_assertions_as_planned_even_when_sample_is_missing(tmp_path):
    item = record()
    generated, pending = item['artifacts']['validation_cases']
    generated['assertion_names'] = ['摘要使用列表']
    pending['assertion_names'] = ['正式稿移除来源']

    report = (export_skill_revision(item, tmp_path) / 'README.md').read_text()
    assert '本次执行覆盖' not in report
    generated_section, pending_section = report.split('### 场景 2：尚未生成')
    assert '计划校验项：摘要使用列表' in generated_section
    assert '独立审查记录：`revise`' in generated_section
    assert '计划校验项：正式稿移除来源' in pending_section
    assert '样稿：未记录' in pending_section
    assert '独立审查：未记录有效结论' in pending_section


def test_export_refuses_existing_folder_and_symlink(tmp_path):
    output = export_skill_revision(record(), tmp_path)
    before = (output / 'sample-1.md').read_bytes()
    with pytest.raises(FileExistsError):
        export_skill_revision(record(), tmp_path)
    assert (output / 'sample-1.md').read_bytes() == before
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (elsewhere / 'skill-revision-2').symlink_to(output, target_is_directory=True)
    with pytest.raises(FileExistsError):
        export_skill_revision(record(), elsewhere)


def test_export_cleans_only_new_partial_directory(tmp_path, monkeypatch):
    original = exports._write_atomic

    def fail_report(path, text, **kwargs):
        if path.name == 'README.md':
            raise OSError('磁盘写入失败')
        original(path, text, **kwargs)

    monkeypatch.setattr(exports, '_write_atomic', fail_report)
    keep = tmp_path / 'keep.md'
    keep.write_text('保留')
    with pytest.raises(OSError, match='磁盘写入失败'):
        export_skill_revision(record(), tmp_path)
    assert not (tmp_path / 'skill-revision-2').exists()
    assert keep.read_text() == '保留'


def test_export_empty_checkpoint_does_not_invent_candidate(tmp_path):
    item = record()
    item['artifacts'] = {'feedback': ['摘要使用列表'], 'candidate': None}
    output = export_skill_revision(item, tmp_path)
    assert not (output / 'candidate.md').exists()
    report = (output / 'README.md').read_text()
    assert '未保存候选正文' in report and '没有保存样稿场景' in report
    assert '未保存结构化候选审查结论' in report
    assert not (output / 'candidate-review.json').exists()


def test_export_superseded_generations_keeps_original_text_and_safe_paths(tmp_path):
    item = record()
    old = {'reason': 'feedback_updated', 'generation': 3, 'feedback': ['旧要求'],
           'checkpoint': {'candidate': '# 旧候选\n', 'samples': {'../../unsafe': '# 旧正式稿\n'},
                          'sample_reviews': {'../../unsafe': {'verdict': 'revise', 'findings': ['旧意见']}}}}
    second = {'reason': 'validation_inputs_updated', 'generation': 4,
              'checkpoint': {'samples': {'草稿': '# 未审历史稿\n'}}}
    item['artifacts']['decision_history'] = [old, second, {'reason': 'plan_protocol_reclassification'}]
    output = export_skill_revision(item, tmp_path)
    assert (output / 'previous-generation-1-candidate.md').read_text() == old['checkpoint']['candidate']
    assert (output / 'previous-generation-1-sample-1.md').read_text() == '# 旧正式稿\n'
    assert json.loads((output / 'previous-generation-1-sample-1-review.json').read_text()) == old['checkpoint']['sample_reviews']['../../unsafe']
    assert json.loads((output / 'previous-generation-1.json').read_text()) == old
    assert (output / 'previous-generation-2-sample-1.md').read_text() == '# 未审历史稿\n'
    assert not (output / 'previous-generation-2-candidate.md').exists()
    assert not (output / 'previous-generation-2-sample-1-review.json').exists()
    assert not (tmp_path.parent / 'unsafe').exists()
    report = (output / 'README.md').read_text()
    assert '不代表当前候选或当前验收通过' in report
    assert '未保存独立审查结论。' in report
    assert (output / 'candidate.md').read_text() == item['artifacts']['candidate']
    assert json.loads((output / 'revision.json').read_text()) == item


def test_export_includes_explicit_runtime_reply_as_diagnostic_only(tmp_path):
    item = record()
    item['artifacts']['runtime_origin'] = {'task_id': 7, 'artifact_id': 9, 'content': '原回复正文'}
    output = export_skill_revision(item, tmp_path)
    assert (output / 'runtime-response.md').read_text() == '原回复正文'
    report = (output / 'README.md').read_text()
    assert '不是完整执行轨迹' in report and '任务 #7，回复 #9' in report


def test_export_includes_verified_runtime_file_as_diagnostic_only(tmp_path):
    item = record()
    item['artifacts']['runtime_origin'] = {
        'task_id': 7, 'artifact_id': 10, 'kind': 'runtime_file', 'content': '# 文件正文\n',
    }
    output = export_skill_revision(item, tmp_path)
    assert (output / 'runtime-file.txt').read_text() == '# 文件正文\n'
    assert not (output / 'runtime-response.md').exists()
    report = (output / 'README.md').read_text()
    assert '任务 #7，文件 #10' in report and '不是完整执行轨迹' in report


def test_export_links_archived_origin_when_the_generation_has_no_checkpoint(tmp_path):
    item = record()
    entry = {'reason': 'feedback_updated', 'generation': 1, 'checkpoint': {}, 'runtime_origin': {
        'task_id': 3, 'attempt_id': 5, 'artifact_id': 8, 'kind': 'runtime_response', 'content': '原稿\n',
    }}
    item['artifacts']['decision_history'] = [entry]
    output = export_skill_revision(item, tmp_path)
    archived = output / 'previous-generation-1-runtime-response.md'
    assert archived.read_text() == '原稿\n'
    report = (output / 'README.md').read_text()
    assert '历史代次 1' in report and '任务 #3，Attempt #5，回复 #8' in report
    assert f'[冻结正文]({archived.name})' in report
    assert json.loads((output / 'previous-generation-1.json').read_text()) == entry


def test_export_distinguishes_published_version_from_rollback_target(tmp_path):
    item = record() | {'status': 'published', 'published_version': 'weekly-v2'}
    item['artifacts']['decision_history'] = [{'reason': 'publication_rollback', 'from_version': 'weekly-v2',
                                             'to_version': 'weekly-v1', 'at': '2026-12-07T06:00:00+00:00'}]
    report = (export_skill_revision(item, tmp_path) / 'README.md').read_text()
    assert '本次发布版本：`weekly-v2`' in report
    assert '当前生效版本：`weekly-v1`' in report
    assert '回滚 `weekly-v2` → `weekly-v1`' in report
