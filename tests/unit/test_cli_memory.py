from urllib.parse import parse_qs, urlsplit

import pytest

from personal_ai.interfaces.cli.memory import memory_query


@pytest.mark.parametrize('arguments,kwargs,expected', [
    ('', {}, {'current_scope': ['true']}),
    ('摘要 --status candidate', {'project_key': '甲/乙'},
     {'q': ['摘要'], 'status': ['candidate'], 'current_scope': ['true'], 'project_key': ['甲/乙']}),
    ('--scope global', {'task_id': 7}, {'scope': ['global']}),
    ('--status deleted', {}, {'status': ['deleted'], 'current_scope': ['true']}),
    ('--scope "项目 甲"', {'task_id': 7}, None),
])
def test_memory_query_scope_selection(arguments, kwargs, expected, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    if expected is None:
        expected = {'scope': [str(tmp_path / '项目 甲')]}
    route = urlsplit(memory_query(arguments, **kwargs))
    assert route.path == '/memories'
    assert parse_qs(route.query) == expected


@pytest.mark.parametrize('arguments', ['--unknown', '--kind invalid', '--status invalid', '--scope', '"unfinished'])
def test_invalid_memory_query_is_a_local_error(arguments):
    with pytest.raises(ValueError):
        memory_query(arguments)


def test_memory_format_distinguishes_expired_candidate_and_origin():
    from personal_ai.interfaces.cli.memory import format_memories

    text = format_memories({
        'scope': 'global', 'status': {'total': 1, 'by_status': {'candidate': 1, 'confirmed': 0, 'disabled': 0, 'deleted': 0}},
        'items': [{'id': 3, 'category': 'feedback', 'status': 'candidate', 'source': 'observation',
                   'source_batch': 6, 'source_ticket': None, 'expires_at': 1, 'replaced_id': 2,
                   'key': 'summary', 'value': '摘要分点', 'match_terms': ['摘要']}],
    })
    assert all(part in text for part in ['候选 · 已过期', '观察批次 #6', '替代记忆：#2', '命中词：摘要'])


def test_memory_diagnostics_render_unknown_tokens_and_current_reasons():
    from personal_ai.interfaces.cli.memory import format_memories

    result = format_memories({
        'scope': 'project', 'status': {'total': 0, 'by_status': {'candidate': 0, 'confirmed': 0, 'disabled': 0, 'deleted': 0}},
        'items': [], 'task_memory_ids': [1], 'diagnostics': {
            'currently_eligible_ids': [], 'filtered': [{'id': 1, 'reason': '已过期'}],
            'memory_tokens': None, 'memory_token_status': 'unknown',
            'context_chars_used': 300, 'context_chars_limit': 24000,
            'note': '这是当前状态复核，不是历史派发证明。',
        },
    })
    assert '记忆专属 Token：未知' in result
    assert '300/24000 字符' in result
    assert '#1：已过期' in result
    assert '不是历史派发证明' in result


def test_memory_diagnostics_render_estimated_tokens():
    from personal_ai.interfaces.cli.memory import format_memories

    result = format_memories({
        'scope': 'project', 'status': {'total': 0, 'by_status': {'candidate': 0, 'confirmed': 0, 'disabled': 0, 'deleted': 0}},
        'items': [], 'task_memory_ids': [2], 'diagnostics': {
            'currently_eligible_ids': [2], 'filtered': [], 'memory_tokens': 12,
            'memory_token_status': 'estimated', 'memory_chars_used': 48,
            'context_chars_used': 100, 'context_chars_limit': 24000,
            'note': '这是当前状态复核，不是历史派发证明；记忆 Token 为本地估算。',
        },
    })
    assert '记忆专属 Token：12（estimated）' in result
