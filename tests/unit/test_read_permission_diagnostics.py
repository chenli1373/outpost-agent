"""读取诊断只披露授权范围内的文件状态，不放宽符号链接边界。"""
from datetime import datetime, timezone

import pytest

from personal_ai.capabilities.registry import ToolRegistry
from personal_ai.policy import PermissionBroker
from personal_ai.runtime import ToolCall


@pytest.mark.parametrize('target, reason', [
    ('file', ''), ('missing', 'read_path_not_found'), ('directory', 'read_target_is_directory'),
    ('relative', 'read_requires_absolute_path'), ('outside', 'path_outside_authorized_files'),
    ('outside_missing', 'path_outside_authorized_files'), ('escape', 'path_outside_authorized_files'),
    ('broken_escape', 'path_outside_authorized_files'),
])
def test_read_diagnostics_keep_scope_boundary(tmp_path, target, reason):
    root = tmp_path / 'allowed'
    root.mkdir()
    (root / 'file').write_text('正文')
    (root / 'directory').mkdir()
    outside = tmp_path / 'outside'
    outside.write_text('未授权内容')
    (root / 'escape').symlink_to(outside)
    (root / 'broken_escape').symlink_to(tmp_path / 'outside_missing')
    broker = PermissionBroker(state='authorized', capabilities=frozenset({'document.read'}),
                              expires_at=datetime.max.replace(tzinfo=timezone.utc),
                              read_roots=frozenset({str(root)}))
    path = (tmp_path / target) if target.startswith('outside') else root / target
    argument = 'file' if target == 'relative' else str(path)
    decision = broker.review(ToolCall('read-1', 'read', {'path': argument}),
                             ToolRegistry().get('document.read'))
    assert decision.allowed == (reason == '')
    assert decision.reason == reason


def test_exact_file_grant_reports_removed_file_without_granting_parent(tmp_path):
    original = tmp_path / 'original'
    original.write_text('原文')
    broker = PermissionBroker()
    broker.authorize({'document.read'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                     read_files=[str(original)])
    original.unlink()
    binding = ToolRegistry().get('document.read')
    assert broker.review(ToolCall('1', 'read', {'path': str(original)}), binding).reason == 'read_path_not_found'
    assert broker.review(ToolCall('2', 'read', {'path': str(tmp_path)}), binding).reason == 'path_outside_authorized_files'
