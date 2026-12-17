"""Compact status-bar rendering for a Runtime task."""

from ...domain.calls import PI_LOCAL_FAILURE_REASONS, ModelAuthenticationError, ModelTimeout


def _value(value, unknown='未知'):
    return unknown if value is None else str(value)


def _tool_usage(usage):
    used = usage.get('tool_calls', 0)
    limit = usage.get('tool_call_limit')
    remaining = usage.get('tool_calls_remaining')
    if limit is None:
        return f'{used}/未知（剩余未知）'
    return f'{used}/{limit}（剩余{_value(remaining, "未知")}）'


def format_account_balance(balance):
    reason = {'account_permission': '当前 Key 未开放账户额度查询', 'unsupported': '当前端点未接入余额查询',
              'not_checked': '用 /status 查询', 'auth': '额度查询被拒绝', 'query_failed': '额度查询失败',
              'missing_key': '缺少 API Key', 'no_balance': '供应商未返回余额',
              'openai_billing': '请在 OpenAI Billing 查看账户余额',
              'anthropic_billing': '请在 Claude Console Billing 查看账户余额',
              'alibaba_billing': '需阿里云账务凭据，或在费用中心查看'}.get(balance.get('reason'))
    account = '不可查询' if reason is None else f'不可查询（{reason}）'
    if balances := balance.get('balances'):
        account = ' / '.join(f"{item['value']} {item['currency']}" for item in balances)
    elif balance.get('status') == 'available' and balance.get('value') is not None:
        account = f"{balance['value']} {balance.get('currency', '')}".strip()
    fields = [f'账户余额：{account}']
    api_key = balance.get('api_key', {})
    if api_key.get('status') == 'unlimited':
        fields.append('API Key 额度：不限额')
    elif api_key.get('status') == 'available':
        fields.append(f"API Key 剩余额度：{api_key['value']} {api_key['currency']}")
    if balance.get('checked_at'):
        fields.append(f"余额查询时间：{balance['checked_at']}")
    if balance.get('stale'):
        fields.append('刷新失败，显示上次结果')
    return ' | '.join(fields)


def _context_usage(usage):
    used = usage.get('context_chars_used')
    limit = usage.get('context_chars_limit')
    remaining = usage.get('context_chars_remaining')
    if used is None or limit is None:
        return '未知'
    return f'剩余{remaining}字符/上限{limit}字符'


def format_context_usage(task):
    usage = task.get('usage') or {}
    selection = task.get('model_selection') or {}
    lines = []
    if selection.get('context_window') is not None:
        lines.append(f"模型窗口 {selection['context_window']} Token · 输出预留 {selection['max_output_tokens']} Token")
    lines.append(f"Runtime 投影 {_value(usage.get('context_chars_used'))}/{_value(usage.get('context_chars_limit'))} 字符")
    view = usage.get('pi_context_view')
    if view is None:
        lines.append('暂无 Pi 请求观测。')
        return '\n'.join(lines)
    dispatch_status = '（该请求未派发）' if view.get('blocked_reason') else ''
    lines.append(f"最近 Pi 请求视图 {view['json_chars']} 字符，{view['utf8_bytes']} 字节（JSON）{dispatch_status}")
    if components := view.get('components'):
        for key, label in (('system_bytes', '系统'), ('user_bytes', '用户'), ('assistant_text_bytes', '助手正文'),
                           ('assistant_thinking_bytes', '助手推理'), ('assistant_tool_calls_bytes', '工具调用'),
                           ('tool_result_bytes', '工具结果'), ('other_bytes', '其他'), ('framing_bytes', '封装')):
            if components[key]:
                lines.append(f"  {label} {components[key]} 字节")
    if listing := view.get('skill_listing'):
        lines.append(f"Skill 目录 {listing['chars']} 字符，{listing['utf8_bytes']} 字节")
    return '\n'.join(lines)


def format_turn_duration(elapsed):
    if elapsed < 1:
        return '不到 1 秒'
    hours, remainder = divmod(int(elapsed), 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f'{hours} 小时 {minutes:02d} 分 {seconds:02d} 秒'
    return f'{minutes} 分 {seconds:02d} 秒' if minutes else f'{seconds} 秒'


def format_chat_activity(task=None, *, elapsed=None, background_count=0):
    task = task or {}
    fields = []
    if task.get('pending_local_approval'):
        fields.append('等待项目操作确认')
    elif task.get('pending_web_approval'):
        fields.append('等待联网授权')
    elif task.get('pending_initial_authorization'):
        fields.append('等待授权')
    elif task.get('interrupted_web_resume_available'):
        fields.append('网页读取已中断')
    elif task.get('pending_write_approval') or task.get('pending_confirmation'):
        fields.append('等待确认')
    elif elapsed is not None:
        duration = format_turn_duration(elapsed)
        fields.append(f'工作中（{duration} · Esc 中断）')
    if background_count:
        fields.append(f'等待 {background_count} 个后台任务结束 · /tasks 查看')
    return '  ·  '.join(fields)


def _chat_phase(task, *, responding=False):
    if task.get('interrupted_web_resume_available'):
        return '已中断'
    status = task.get('status')
    return {'running': '生成中' if responding else '处理中', 'completed': '已完成',
            'interrupted': '已中断', 'paused': '已暂停', 'cancelled': '已取消',
            'failed': '失败', 'blocked': '受阻', 'awaiting_user': '待确认',
            'context_limit': '上下文超限', 'output_limit': '输出达上限',
            'iteration_limit': '回合达上限', 'daily_reply': '闲聊上轮'}.get(status, status or '就绪')


def format_chat_status(task, model_alias=None, *, responding=False):
    task = task or {}
    usage = task.get('usage') or {}
    token = usage.get('reported_tokens')
    daily = task.get('status') == 'daily_reply'
    selection = task.get('model_selection') or {}
    token_status = '未知' if daily else '—'
    if token is not None:
        token_status = f'{token:,}'
    if token is not None and usage.get('token_status') == 'partial':
        token_status += '（部分）'
    fields = [_chat_phase(task, responding=responding), f'Token {token_status}']
    if model := selection.get('alias') or model_alias:
        fields.insert(1, model)
    breakdown = usage.get('token_breakdown') or {}
    counts = []
    for key, label in (('input', '输入'), ('output', '输出'), ('cache_read', '缓存读'),
                       ('cache_write', '缓存写'), ('reasoning', '其中推理')):
        item = breakdown.get(key) or {}
        if (value := item.get('tokens')) is not None:
            suffix = '（部分）' if item.get('status') == 'partial' else ''
            counts.append(f'{label} {value:,}{suffix}')
    if counts:
        fields.append(' / '.join(counts))
    if (limit := usage.get('model_turn_limit')) is not None:
        fields.append(f"回合 {usage['model_turns']}/{limit}（余 {usage['model_turns_remaining']}）")
    elif (calls := usage.get('model_turns')) is not None:
        fields.append(f'回合 {calls}')
    remaining, limit = usage.get('context_chars_remaining'), usage.get('context_chars_limit')
    if remaining is not None and limit:
        fields.append(f'上下文余 {remaining:,}/{limit:,} 字符')
    elif daily:
        if (window := selection.get('context_window')) is not None:
            fields.append(f'模型窗口 {window:,} Token')
    elif task:
        fields.append('上下文余量未知')
    if (calls := usage.get('tool_calls')) is not None:
        if (limit := usage.get('tool_call_limit')) is not None:
            fields.append(f'工具 {calls}/{limit}')
        else:
            fields.append(f'工具 {calls}')
    if task.get('status') == 'running':
        fields.append('Ctrl+G 后台 · Esc 停止')
    return '  ·  '.join(fields)


def format_chat_footer(task):
    task = task or {}
    usage = task.get('usage') or {}
    fields = []
    if task.get('interrupted_web_resume_available') or task.get('status') not in (None, 'running', 'completed', 'daily_reply'):
        fields.append(_chat_phase(task))
    if (tokens := usage.get('reported_tokens')) is not None:
        suffix = '（部分）' if usage.get('token_status') == 'partial' else ''
        fields.append(f'Token {tokens:,}{suffix}')
    elif task:
        fields.append('Token 未知')
    remaining, limit = usage.get('context_chars_remaining'), usage.get('context_chars_limit')
    if remaining is not None and limit:
        fields.append(f'字符上下文剩 {remaining / limit:.0%}')
    for count, limit, label in (('model_turns', 'model_turn_limit', '回合'),
                                ('tool_calls', 'tool_call_limit', '工具')):
        if usage.get(count) is not None and usage.get(limit) is not None:
            fields.append(f'{label} {usage[count]}/{usage[limit]}')
    return '  ·  '.join(fields)


def format_runtime_status(task):
    return ' | '.join(runtime_status_fields(task))


def runtime_status_fields(task):
    """Render local Runtime state without making provider calls or estimates."""
    usage = task.get('usage') or {}
    token_status = usage.get('token_status', 'unknown')
    token = _value(usage.get('reported_tokens'))
    if token_status != 'known':
        token = f'{token}（{token_status}）'
    model = f"模型调用：{_value(usage.get('model_calls'), '0')}"
    if usage.get('model_turn_limit') is not None:
        model = (f"模型回合：{usage['model_turns']}/{usage['model_turn_limit']}"
                 f"（剩余{usage['model_turns_remaining']}）")
    phase = '已中断' if task.get('interrupted_web_resume_available') else _value(task.get('status'))
    fields = [
        f"任务#{_value(task.get('id'))}",
        f"状态：{phase}",
        model,
        f"Token：{token}",
        f"工具调用：{_tool_usage(usage)}",
        f"Runtime上下文：{_context_usage(usage)}",
        f"记忆：{_value(usage.get('memory_tokens'))} Token（{usage.get('memory_token_status', 'unknown')}）",
        format_account_balance(usage.get('account_balance') or {}),
    ]
    view = usage.get('pi_context_view')
    fields.append('最近观测Pi视图：' + (
        f"{view['json_chars']}字符/{view['utf8_bytes']}字节（JSON，非Token）" if view else '未知'))
    if view and view.get('blocked_reason'):
        fields[-1] += '（该请求未派发）'
    breakdown = usage.get('token_breakdown') or {}
    if any(item.get('tokens') is not None for item in breakdown.values()):
        parts = []
        for key, label in (('input', '输入'), ('output', '输出'), ('cache_read', '缓存读'), ('cache_write', '缓存写'),
                           ('reasoning', '其中推理')):
            item = breakdown.get(key, {})
            value = _value(item.get('tokens'))
            if item.get('status') == 'partial':
                value += '（partial）'
            parts.append(label + value)
        fields.append('Pi Token细分：' + ' / '.join(parts))
    if selection := task.get('model_selection'):
        fields.insert(2, f"模型：{selection['alias']}（{selection['endpoint']}）")
        if selection.get('supports_tools') is False:
            fields[2] += '（仅聊天）'
    if usage.get('tool_proposal_limit') is not None:
        fields.insert(5, f"工具提议：{usage['tool_proposals']}/{usage['tool_proposal_limit']}"
                         f"（剩余{usage['tool_proposals_remaining']}）")
    pending = task.get('pending_confirmation')
    if task.get('interrupted_web_resume_available'):
        fields.append('网页读取已中断，可输入「继续」')
    elif pending is not None:
        fields.append(f"待确认：{pending.get('tool', '未知')}（调用{pending.get('call_id', '未知')}）")
    if task.get('recovery_required'):
        fields.append(task.get('recovery_block_message') or '等待接管')
    return [*fields, *runtime_status_guidance(task)]


def runtime_status_guidance(task):
    fields = []
    if task.get('status') == 'context_limit':
        if 'auto_compaction_block_reason' in task:
            fields.append('自动压缩已由前置 Hook 阻止')
            if message := task['auto_compaction_block_reason']:
                fields.append(f'Hook 给出的原因是「{message}」')
        elif task.get('attempts') and task['attempts'][-1]['reason'] == 'provider_context_limit':
            fields.append('模型服务已拒绝超出上下文上限的请求')
        else:
            fields.append('上下文超限，请拆分任务或缩小材料范围')
        if task.get('mode') == 'interactive':
            if task.get('context_compaction_available'):
                fields.append('可用 /compact 压缩原会话')
            fields.append('可用 /clear 开始新对话')
    elif task.get('status') == 'output_limit':
        fields.append('输出达到上限，未生成完整结果')
    elif attempts := task.get('attempts'):
        reason = attempts[-1]['reason']
        if task.get('status') == 'blocked' and reason == 'tool_proposal_limit':
            fields.append('工具提议达到上限，任务已停止')
        elif task.get('status') == 'blocked' and reason == 'web_approval_not_granted':
            fields.append('未获得联网授权，待审批的网页请求未执行')
        elif task.get('status') == 'blocked' and reason == 'tool_budget_exhausted':
            fields.append('工具执行次数达到上限，任务已停止')
        elif task.get('status') == 'blocked' and reason == 'tool_batch_hook_blocked':
            fields.append('批次 Hook 已停止后续模型调用')
            if message := task.get('batch_hook_stop_message'):
                fields.append(f'Hook 给出的原因是「{message}」')
        elif task.get('status') == 'blocked' and reason == 'script_environment_unavailable':
            fields.append('脚本运行环境准备失败，本轮未发出模型请求')
        elif task.get('status') == 'iteration_limit' and reason == 'max_turns':
            fields.append('模型回合达到上限，任务已停止')
        elif task.get('status') == 'failed' and reason == ModelAuthenticationError.reason:
            fields.append('模型服务鉴权失败，请检查当前供应商的 API 密钥')
        elif reason == ModelTimeout.reason:
            fields.append('模型回合超时，任务已停止')
        elif reason == 'dev_model_budget':
            fields.append('本轮开发验收的模型请求额度已用完或不可用。可退出后用 ./outpost-dev.sh --max-model-calls 8 开始新一轮')
        elif task.get('status') == 'failed' and reason in PI_LOCAL_FAILURE_REASONS:
            fields.append(f'Pi 运行失败（{reason}），请检查本地配置、进程及工具执行记录')
        elif task.get('status') == 'failed' and reason == 'provider_protocol':
            fields.append('模型协议错误，请核对会话和工具调用 ID 后重试')
        elif task.get('status') == 'failed' and reason and reason.startswith('provider_'):
            fields.append(f'模型请求失败（{reason}），可用 /retry 手动重试')
        elif task.get('status') == 'blocked' and reason in {'tool_policy_timeout', 'tool_policy_unavailable'}:
            issue = '超时' if reason == 'tool_policy_timeout' else '连接不可用'
            fields.append(f'Pi 工具审查{issue}，任务已停止')
    return fields


__all__ = ['format_runtime_status']
