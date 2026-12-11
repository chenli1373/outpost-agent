import pytest

from personal_ai.interfaces.cli.status import format_runtime_status


def test_runtime_status_renders_known_and_partial_usage():
    status = format_runtime_status({
        'id': 7,
        'status': 'running',
        'usage': {
            'model_calls': 2,
            'reported_tokens': 1200,
            'token_status': 'partial',
            'tool_calls': 1,
            'tool_call_limit': 3,
            'tool_calls_remaining': 2,
            'context_chars_used': 40,
            'context_chars_limit': 100,
            'context_chars_remaining': 60,
            'memory_tokens': 8,
            'memory_token_status': 'estimated',
            'account_balance': {'status': 'unavailable'},
        },
    })

    assert status == (
        '任务#7 | 状态：running | 模型调用：2 | Token：1200（partial） | '
        '工具调用：1/3（剩余2） | Runtime上下文：剩余60字符/上限100字符 | 记忆：8 Token（estimated） | 账户余额：不可查询 | 最近观测Pi视图：未知'
    )


def test_runtime_status_does_not_invent_unknown_values():
    status = format_runtime_status({'id': 8, 'status': 'queued', 'usage': {}})

    assert 'Token：未知（unknown）' in status
    assert '工具调用：0/未知（剩余未知）' in status
    assert '上下文：未知' in status
    assert '记忆：未知 Token（unknown）' in status
    assert '账户余额：不可查询' in status


def test_runtime_status_shows_pending_confirmation():
    status = format_runtime_status({
        'id': 9,
        'status': 'awaiting_user',
        'pending_confirmation': {'tool': 'bash', 'call_id': 'call-4'},
        'usage': {},
    })

    assert '待确认：bash（调用call-4）' in status


def test_runtime_status_separates_current_turn_budget_from_lifetime_usage():
    status = format_runtime_status({'id': 10, 'status': 'running', 'usage': {
        'model_calls': 12, 'model_turns': 2, 'model_turn_limit': 8, 'model_turns_remaining': 6,
    }})
    assert '模型回合：2/8（剩余6）' in status


def test_runtime_status_explains_tool_proposal_limit():
    status = format_runtime_status({'id': 11, 'status': 'blocked',
        'attempts': [{'reason': 'denied'}, {'reason': 'tool_proposal_limit'}], 'usage': {
            'tool_proposals': 2, 'tool_proposal_limit': 2, 'tool_proposals_remaining': 0,
        }})
    assert '工具提议：2/2（剩余0）' in status
    assert '工具提议达到上限，任务已停止' in status


def test_runtime_status_suggests_manual_retry_for_provider_failure():
    status = format_runtime_status({'id': 12, 'status': 'failed',
        'attempts': [{'reason': 'provider_connection'}], 'usage': {}})
    assert '可用 /retry 手动重试' in status


@pytest.mark.parametrize(('reason', 'guidance'), [
    ('pi_settings', '请检查本地配置、进程及工具执行记录'),
    ('session_closed', '请检查本地配置、进程及工具执行记录'),
    ('model_worker_failed', '请检查本地配置、进程及工具执行记录'),
    ('provider_protocol', '请核对会话和工具调用 ID 后重试'),
])
def test_runtime_status_shows_recovery_guidance_for_latest_failure(reason, guidance):
    task = {'id': 12, 'status': 'failed', 'attempts': [
        {'reason': 'provider_connection'}, {'reason': reason},
    ]}
    assert guidance in format_runtime_status(task)
    assert guidance not in format_runtime_status(task | {'status': 'running'})


def test_runtime_status_shows_pi_breakdown_without_fabricating_unknown_fields():
    status = format_runtime_status({'id': 1, 'status': 'running', 'usage': {
        'token_breakdown': {'input': {'tokens': 3, 'status': 'partial'},
                            'output': {'tokens': 2, 'status': 'known'},
                            'cache_read': {'tokens': 0, 'status': 'known'},
                            'cache_write': {'tokens': None, 'status': 'unknown'}},
    }})
    assert 'Pi Token细分：输入3（partial） / 输出2 / 缓存读0 / 缓存写未知' in status


def test_status_distinguishes_runtime_budget_and_observed_pi_view():
    status = format_runtime_status({'id': 1, 'usage': {
        'context_chars_used': 10, 'context_chars_limit': 100, 'context_chars_remaining': 90,
        'pi_context_view': {'json_chars': 450, 'utf8_bytes': 800},
    }})
    assert 'Runtime上下文：剩余90字符/上限100字符' in status
    assert '最近观测Pi视图：450字符/800字节（JSON，非Token）' in status


@pytest.mark.parametrize(('status', 'reason', 'expected'), [
    ('blocked', 'tool_budget_exhausted', '工具执行次数达到上限'),
    ('iteration_limit', 'max_turns', '模型回合达到上限'),
    ('completed', None, None),
])
def test_runtime_status_reports_budget_stop_from_latest_attempt(status, reason, expected):
    output = format_runtime_status({'id': 13, 'status': status,
        'attempts': [{'reason': 'tool_proposal_limit'}, {'reason': reason}], 'usage': {
            'tool_proposals': 2, 'tool_proposal_limit': 2, 'tool_proposals_remaining': 0,
            'tool_calls': 1, 'tool_call_limit': 1, 'tool_calls_remaining': 0,
            'model_turns': 3, 'model_turn_limit': 3, 'model_turns_remaining': 0,
        }})
    if expected:
        assert output.endswith(f'{expected}，任务已停止')
    else:
        assert '达到上限' not in output
    assert '工具提议达到上限' not in output


@pytest.mark.parametrize(('reason', 'message'), [
    ('tool_policy_timeout', 'Pi 工具审查超时'),
    ('tool_policy_unavailable', 'Pi 工具审查连接不可用'),
])
def test_runtime_status_shows_policy_bridge_failure_only_while_blocked(reason, message):
    task = {'id': 1, 'status': 'blocked', 'attempts': [{'reason': reason}]}
    assert message in format_runtime_status(task)
    assert message not in format_runtime_status(task | {'status': 'running'})


def test_runtime_status_reports_batch_hook_block():
    task = {'id': 13, 'status': 'blocked', 'attempts': [{'reason': 'tool_batch_hook_blocked'}]}
    assert '批次 Hook 已停止后续模型调用' in format_runtime_status(task)
    assert '检查工具结果' in format_runtime_status(task | {'batch_hook_stop_message': '检查工具结果'})


def test_runtime_status_distinguishes_compaction_hook_block_from_other_context_limits():
    task = {'id': 13, 'status': 'context_limit'}
    assert '上下文超限' in format_runtime_status(task)
    blocked = task | {'auto_compaction_block_reason': '核对原始资料'}
    assert '自动压缩已由前置 Hook 阻止' in format_runtime_status(blocked)
    assert '核对原始资料' in format_runtime_status(blocked)


def test_context_limit_status_offers_clear_only_for_interactive_sessions():
    task = {'id': 13, 'status': 'context_limit', 'mode': 'interactive'}
    assert '可用 /clear 开始新对话' in format_runtime_status(task)
    assert '/clear' not in format_runtime_status(task | {'mode': 'batch'})


def test_chat_status_reports_known_usage_and_budgets_without_balance():
    from personal_ai.interfaces.cli.status import format_chat_status

    status = format_chat_status({'status': 'running', 'model_selection': {'alias': 'deepseek'}, 'usage': {
        'reported_tokens': 1234, 'token_status': 'partial', 'model_turns': 2,
        'model_turn_limit': 8, 'model_turns_remaining': 6, 'tool_calls': 0, 'tool_call_limit': 4,
        'context_chars_remaining': 25000, 'context_chars_limit': 50000,
        'token_breakdown': {'input': {'tokens': 1000, 'status': 'partial'}, 'output': {'tokens': 234}},
    }}, responding=True)
    assert '生成中' in status and 'deepseek' in status and 'Token 1,234（部分）' in status
    assert '输入 1,000（部分） / 输出 234' in status
    assert '回合 2/8（余 6）' in status and '工具 0/4' in status
    assert '上下文余 25,000/50,000 字符' in status and '余额' not in status


def test_chat_activity_distinguishes_work_approval_and_background_tasks():
    from personal_ai.interfaces.cli.status import format_chat_activity

    assert format_chat_activity(elapsed=65) == '工作中（1 分 05 秒 · Esc 中断）'
    assert format_chat_activity({'pending_web_approval': {'tool': 'web_fetch'}}) == '等待联网授权'
    assert format_chat_activity({'pending_initial_authorization': {'tool': 'web_fetch'}}) == '等待授权'
    assert format_chat_activity({'pending_write_approval': {'tool': 'write'}}) == '等待确认'
    assert format_chat_activity(background_count=2) == '等待 2 个后台任务结束 · /tasks 查看'
    assert format_chat_activity() == ''


def test_interrupted_web_read_status_offers_continuation():
    from personal_ai.interfaces.cli.status import format_chat_activity, format_chat_status

    task = {'status': 'awaiting_user', 'interrupted_web_resume_available': True,
            'pending_confirmation': {'tool': 'web_fetch'}}
    assert format_chat_activity(task) == '网页读取已中断'
    assert format_chat_status(task).startswith('已中断')
    assert '可输入「继续」' in format_runtime_status(task)
    assert '待确认' not in format_runtime_status(task)


def test_chat_footer_keeps_a_compact_summary_and_marks_character_context():
    from personal_ai.interfaces.cli.status import format_chat_footer

    assert format_chat_footer(None) == ''
    assert format_chat_footer({'status': 'daily_reply', 'usage': {'reported_tokens': 0}}) == 'Token 0'
    assert format_chat_footer({'status': 'completed', 'model_selection': {'alias': 'deepseek'}, 'usage': {
        'reported_tokens': 1583, 'token_status': 'partial', 'context_chars_remaining': 7500,
        'context_chars_limit': 10000, 'model_turns': 2, 'model_turn_limit': 8,
    }}) == 'Token 1,583（部分）  ·  字符上下文剩 75%  ·  回合 2/8'
