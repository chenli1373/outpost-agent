"""压缩不能静默丢弃会话中途的用户要求。"""

import pytest

from personal_ai.domain.session import Message
from personal_ai.runtime.context import ContextLimit, compact_messages


def test_compaction_preserves_mid_session_constraint_with_original_role():
    constraint = '补充背景。' * 60 + '请勿出现客户真实姓名，只用代号。'
    messages = [Message('user', '整理本周进展'), Message('user', constraint)]
    messages += [Message('assistant', f'过程 {index}：' + '记录' * 250) for index in range(12)]
    messages.append(Message('user', '继续'))
    original = list(messages)

    compacted, detail = compact_messages(messages, 500)

    assert [(row.role, row.content) for row in compacted if row.role == 'user'] == [
        ('user', '整理本周进展'), ('user', constraint), ('user', '继续'),
    ]
    assert detail['removed'] > 0
    assert sum(len(row.content) for row in compacted) <= 500
    assert messages == original


def test_user_requirements_that_exceed_budget_block_instead_of_becoming_excerpts():
    messages = [Message('user', '分析项目'), Message('user', '必须保留的约束' * 100),
                Message('assistant', '中间分析'), Message('user', '继续')]
    with pytest.raises(ContextLimit):
        compact_messages(messages, 100)
    assert messages[1].content == '必须保留的约束' * 100


def test_repeated_compaction_preserves_corrections_order_and_confirmation():
    user_messages = [Message('user', '写周报'), Message('user', '下一步先写行动总结'),
                     Message('user', '优先级只写（P0），不用“优先级”标签'), Message('user', '继续')]
    confirmation = Message('confirmation', '仅允许读取授权目录')
    messages = [user_messages[0], confirmation, user_messages[1]]
    messages += [Message('assistant', '旧分析' * 200), user_messages[2], user_messages[3]]
    first, _ = compact_messages(messages, 250)
    second, _ = compact_messages(first + [Message('assistant', '新分析' * 200), Message('user', '完成后停止')], 250)
    assert [row for row in second if row.role == 'user'] == user_messages + [Message('user', '完成后停止')]
    assert confirmation in second


@pytest.mark.parametrize('followup', [False, True])
def test_long_previous_draft_leaves_room_for_tool_evidence(followup):
    evidence = Message('tool', '原始证据' * 380, 'read', 'read-1')
    draft = Message('assistant', '草稿首段\n' + '草稿正文\n' * 650 + '草稿结尾')
    original = [Message('system', '系统规则'), Message('user', '根据材料撰写'), evidence, draft]
    if followup:
        original.append(Message('user', '修订这篇草稿'))

    compacted, _ = compact_messages(original, 2800)

    assert evidence in compacted
    preview, = [item for item in compacted if item.role == 'assistant']
    assert preview.content.startswith('草稿首段') and preview.content.endswith('草稿结尾')
    assert '[早前回复中段已省略]' in preview.content
    assert [item for item in compacted if item.role == 'user'] == [item for item in original if item.role == 'user']
    assert sum(len(item.content) for item in compacted) <= 2800
    assert draft in original


def test_byte_budget_accepts_mixed_language_rules_without_four_byte_per_character_estimate():
    messages = [Message('system', '验收规则' * 1800 + ' source.md ' * 160), Message('user', '分析项目')]
    result, detail = compact_messages(messages, 24000, max_bytes=25856)
    assert result == messages
    assert detail is None


def test_byte_budget_preserves_rules_and_compacts_chinese_history():
    messages = [Message('system', '必须保留' * 80), Message('user', '原始目标')]
    messages += [Message('assistant', '过程分析🙂' * 300) for _ in range(5)]
    messages.append(Message('user', '继续'))
    original = list(messages)
    result, detail = compact_messages(messages, 24000, max_bytes=2000)
    assert sum(len(item.content.encode('utf-8')) for item in result) <= 2000
    assert [item for item in result if item.role != 'assistant'] == [
        item for item in messages if item.role != 'assistant'
    ]
    assert messages == original
    assert detail['bytes_after'] <= 2000
    assert detail['chars_after'] == sum(len(item.content) for item in result)


def test_byte_budget_blocks_oversized_immutable_rules_even_with_spare_characters():
    with pytest.raises(ContextLimit):
        compact_messages([Message('system', '规' * 1000), Message('user', '继续')], 24000, max_bytes=2000)


def test_byte_budget_compacts_latest_tool_result_without_corrupting_json():
    import json
    messages = [Message('system', '规则'), Message('user', '目标'),
                Message('tool', json.dumps({'text': '项目源码🙂' * 500}, ensure_ascii=False))]
    result, detail = compact_messages(messages, 24000, max_bytes=1200)
    assert sum(len(item.content.encode('utf-8')) for item in result) <= 1200
    assert json.loads(result[-1].content)['truncated'] is True
    assert detail['tool_results_compacted'] >= 1


def test_tool_results_are_not_clipped_before_context_pressure():
    messages = [Message('user', '读取规则后执行'),
                Message('tool', '规则正文\n' * 1500 + '末尾验收规则', 'read', 'skill'),
                Message('tool', '当前输入\n' * 500, 'read', 'input')]
    result, detail = compact_messages(messages, 24000, max_bytes=40000)
    assert result == messages
    assert detail is None


def test_shared_context_estimate_matches_multilingual_token_budget():
    from personal_ai.runtime.context import ContextBudget
    budget = ContextBudget(4096, 1024)
    assert budget.fits('中' * 2048)
    assert not budget.fits('中' * 2049)
    assert budget.fits('a' * 6144)
    assert not budget.fits('a' * 6145)


@pytest.mark.parametrize('max_chars,max_bytes', [(800, 4000), (4000, 800)])
def test_summary_keeps_evidence_when_latest_fragment_exceeds_request_budget(max_chars, max_bytes):
    import json

    from personal_ai.runtime.context.summary import summary_request

    goal = Message('user', '检查现有实现')
    older = Message('assistant', '入口位于 main.py')
    tool = Message('tool', '预检成功，记录路径后继续。\n' + '\\"进展' * 900, 'read', 'read-1')
    original = [goal, older, tool]

    prompt, checkpoint, _ = summary_request(original, [goal], max_chars, max_bytes)

    evidence = json.loads(prompt[1].content)
    assert evidence[0]['内容'] == older.content
    assert evidence[-1]['工具调用编号'] == 'read-1'
    assert evidence[-1]['内容'].startswith('预检成功')
    assert evidence[-1]['内容'].endswith('…[已截断]')
    assert sum(len(item.content) for item in prompt) <= max_chars - 160
    assert sum(len(item.content.encode()) for item in prompt) <= max_bytes - 160
    assert checkpoint == [goal]


@pytest.mark.parametrize('max_chars,max_bytes', [(800, 4000), (4000, 800)])
def test_summary_retains_prefix_of_oversize_older_evidence(max_chars, max_bytes):
    import json

    from personal_ai.runtime.context.summary import summary_request

    goal = Message('user', '核对部署与验证')
    earlier = Message('assistant', '业务验收仍待完成')
    tool = Message('tool', '外部实例仍在续约。' + '中' * 1800, 'read', 'read-1')
    latest = Message('assistant', '部署检查已完成')
    prompt, base, _ = summary_request([goal, earlier, tool, latest], [goal], max_chars, max_bytes)

    evidence = json.loads(prompt[1].content)
    assert [item['角色'] for item in evidence] == ['assistant', 'tool', 'assistant']
    assert evidence[0]['内容'] == earlier.content
    assert evidence[1]['工具调用编号'] == 'read-1'
    assert evidence[1]['内容'].startswith('外部实例仍在续约。')
    assert evidence[1]['内容'].endswith('…[已截断]')
    assert evidence[2]['内容'] == latest.content
    assert sum(len(item.content) for item in prompt) <= max_chars - 160
    assert sum(len(item.content.encode()) for item in prompt) <= max_bytes - 160
    assert base == [goal]


def test_focused_summary_can_include_later_details_of_multiple_reads():
    import json

    from personal_ai.runtime.context.summary import summary_request

    goal = Message('user', '核对两份独立记录')
    originals = [goal, *[Message('tool', '背景' * 650 + fact, 'read', f'read-{i}')
                         for i, fact in enumerate(('验证完成，验收仍未开始', '可交付，结论不可靠'))]]
    prompt, preserved, _ = summary_request(originals, [goal], 5000, 10000, focus='保留状态及其限定')
    evidence = json.loads(prompt[1].content)
    assert [item['内容'] for item in evidence] == [message.content for message in originals[1:]]
    assert [item['工具调用编号'] for item in evidence] == ['read-0', 'read-1']
    assert preserved == [goal]

    tight_prompt, _, _ = summary_request(originals, [goal], 3000, 10000, focus='保留状态及其限定')
    tight_evidence = json.loads(tight_prompt[1].content)
    assert [item['工具调用编号'] for item in tight_evidence] == ['read-0', 'read-1']
    assert sum(len(message.content) for message in tight_prompt) <= 3000 - 160


@pytest.mark.parametrize('max_chars,max_bytes', [(3300, 20000), (10000, 9300)])
def test_focused_summary_uses_spare_budget_for_both_reads(max_chars, max_bytes):
    import json

    from personal_ai.runtime.context.summary import summary_request

    goal = Message('user', '核对两份独立记录')
    facts = ('东港通过自测', '西岭尚未验收')
    reads = [Message('tool', '中' * 1250 + fact + '中' * 950, 'read', f'read-{i}')
             for i, fact in enumerate(facts)]
    prompt, _, _ = summary_request([goal, *reads], [goal], max_chars, max_bytes, focus='保留两份记录的限定')
    evidence = json.loads(prompt[1].content)
    assert [item['工具调用编号'] for item in evidence] == ['read-0', 'read-1']
    for item, fact in zip(evidence, facts):
        assert fact in item['内容']
        assert item['内容'].endswith('…[已截断]')
    assert sum(len(message.content) for message in prompt) <= max_chars - 160
    assert sum(len(message.content.encode()) for message in prompt) <= max_bytes - 160


@pytest.mark.parametrize('max_bytes', [900, 4000])
def test_focused_summary_models_receive_short_format_and_hint_from_byte_budget(max_bytes):
    from personal_ai.runtime.context.summary import summary_request

    goal = Message('user', '核对原始记录')
    history = [goal, Message('assistant', '扫描已执行，业务链路待验证。')]
    focus = '保留业务的验证边界'
    prompt, checkpoint, limit = summary_request(history, [goal], 4000, max_bytes, focus=focus)
    generic, _, generic_limit = summary_request(history, [goal], 4000, max_bytes)

    assert '每条一句' in prompt[0].content
    assert f'全文目标最多 {limit // 6} 个字符' in prompt[0].content
    assert '只保留用户指定重点' in prompt[0].content
    assert '保留来源中的数值、否定和验证范围' in prompt[0].content
    assert '依据记录简述已完成的读取、写入和交付状态' in prompt[0].content
    assert '待处理问题' not in prompt[0].content
    assert focus in prompt[0].content
    assert '全文目标' not in generic[0].content
    assert '待处理问题' in generic[0].content
    for request in (prompt, generic):
        assert '助手建议（未确认）' in request[0].content
        assert '缺少证据的操作不得写成已完成' in request[0].content
    assert limit == generic_limit
    assert checkpoint == [goal]


def _loaded_skill(version, text, call_id):
    import json

    return Message('tool', json.dumps({'status': 'ok', 'skill': {'version': version, 'digest': 'a' * 64},
                                       'summary': text}, ensure_ascii=False), 'skill', call_id)


def test_local_compaction_keeps_latest_rendering_per_skill_over_ordinary_tool_history():
    user = Message('user', '继续执行')
    old = _loaded_skill('v1', '旧参数正文', 'old')
    good = _loaded_skill('v1', '新参数正文', 'new')
    other = _loaded_skill('v2', '其他 Skill 正文', 'other')
    noise = Message('tool', '背景数据' * 5000, 'read', 'read')
    final = Message('assistant', '收到')
    original = [user, old, other, good, noise, final]

    result, _ = compact_messages(original, 1600, max_bytes=2000)

    assert [message for message in result if message.name == 'skill'] == [other, good]
    assert result[-1] == final
    assert original[1] == old


@pytest.mark.parametrize('identity_field', ['skill', 'data'])
def test_summary_reattaches_skill_without_feeding_instructions_as_summary_evidence(identity_field):
    import json

    from personal_ai.runtime.context.summary import summary_request

    user = Message('user', '保留已加载流程')
    old = _loaded_skill('v1', '旧参数', 'old')
    good = _loaded_skill('v1', '唯一业务标识\n' + '中英文混合🙂' * 4000, 'new')
    if identity_field == 'data':
        payload = json.loads(good.content)
        payload['data'] = payload.pop('skill')
        good = Message('tool', json.dumps(payload, ensure_ascii=False), good.name, good.tool_call_id)
    failed = Message('tool', '{"status":"failed","summary":"加载失败"}', 'skill', 'failed')
    reply = Message('assistant', '已在预检阶段确认路径')
    original = [user, old, good, failed, reply]

    prompt, base, _ = summary_request(original, [user], 4000, 3600)

    assert not any(token in prompt[1].content for token in ('旧参数', '唯一业务标识'))
    assert '已在预检阶段确认路径' in prompt[1].content
    assert base[0] == user
    assert len(base) == 2 and base[1].tool_call_id == 'new'
    retained = json.loads(base[1].content)
    assert retained[identity_field]['version'] == 'v1'
    assert retained['summary'].startswith('唯一业务标识') and retained['truncated']
    assert len(base[1].content.encode()) < 900


def test_retained_skill_pages_come_from_the_latest_rendering():
    import json

    from personal_ai.runtime.context.compactor import retained_skill_results

    def page(invocation, offset):
        original = _loaded_skill('v1', '正文', f'{invocation}-{offset}')
        payload = json.loads(original.content)
        payload['skill'].update(invocation_digest=invocation, offset=offset)
        return Message('tool', json.dumps(payload), 'skill', original.tool_call_id)

    pages = [page('old', 0), page('new', 0), page('new', 12), page('new', 12), page('old', 15)]
    kept = retained_skill_results(pages, 5000, 5000)
    assert set(kept) == {1, 3}
    tail_identity = json.loads(pages[-1].content)['skill']
    assert set(retained_skill_results(pages[:-1], 5000, 5000, tail_identity=tail_identity)) == {1, 3}
    assert set(retained_skill_results(pages[2:4], 5000, 5000)) == {1}


def test_summary_uses_skill_budget_for_the_latest_invocation_prefix():
    import json

    from personal_ai.runtime.context.summary import summary_request

    def page(offset, body, *, continues=False):
        header = '已加载项目 Skill reader（固定版本 v1）。\n'
        if continues:
            body += f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={offset + len(body)}。]'
        payload = {'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': 'current', 'offset': offset},
                   'summary': header + body}
        return Message('tool', json.dumps(payload, ensure_ascii=False), 'skill', f'page-{offset}')

    user = Message('user', '继续执行')
    first = page(0, '执行前提' + '中🙂' * 200, continues=True)
    last = page(404, '尾页细节' + '中🙂' * 200)
    reply = Message('assistant', '已找到处理入口')
    _, checkpoint, _ = summary_request([user, first, last, reply], [user], 5000, 2800)

    assert checkpoint[1].tool_call_id == 'page-0'
    assert '执行前提' in json.loads(checkpoint[1].content)['summary']
    assert sum(len(message.content.encode()) for message in checkpoint[1:]) <= 700

    _, checkpoint, _ = summary_request([user, first, last, reply], [user], 16000, 16000)
    assert checkpoint == [user, first, last]


def test_summary_preserves_observed_batch_results_for_the_main_request():
    from personal_ai.runtime.context.summary import summary_request

    user = Message('user', '核对资料')
    prior = Message('assistant', '已经找到入口')
    old_skill = _loaded_skill('v1', '旧参数正文', 'old-skill')
    full_skill = _loaded_skill('v1', 'Skill 原文', 'skill')
    short_skill = _loaded_skill('v1', 'Skill 预览', 'skill')
    full_read = Message('tool', '资料原文', 'read', 'read')
    short_read = Message('tool', '资料预览', 'read', 'read')
    reminder = Message('hook_context', '批次提醒')
    observed = [short_skill, short_read, reminder]

    prompt, base, _ = summary_request([user, prior, old_skill, full_skill, full_read, reminder], [user, *observed],
                                      4000, 3600, fixed_messages=frozenset(observed))

    assert base == [user, *observed]
    assert '已经找到入口' in prompt[1].content
    assert all(text not in prompt[1].content for text in ('旧参数正文', 'Skill 原文', '资料原文', '批次提醒'))


def test_fixed_skill_result_does_not_consume_history_attachment_budget():
    user = Message('user', '继续执行')
    other = _loaded_skill('v2', '其他 Skill 正文', 'other')
    fixed = _loaded_skill('v1', '当前批次正文', 'fixed')
    noise = Message('tool', '背景数据' * 4000, 'read', 'read')
    reminder = Message('hook_context', '批次提醒')
    messages = [user, other, noise, fixed, reminder]
    budget = len(user.content) + len(fixed.content) + len(reminder.content) + 4 * len(other.content)

    projected, _ = compact_messages(messages, budget, fixed_messages={fixed, reminder})

    assert [message for message in projected if message.name == 'skill'] == [other, fixed]


def test_model_projection_replaces_only_identical_skill_pages_still_in_view():
    import json

    def loaded(call_id, body, *, offset=0, invocation='first', alias='skill-a', preview=False):
        payload = {'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': invocation, 'offset': offset},
                   'summary': f'已加载项目 Skill {alias}（固定版本 v1）。\n{body}'}
        if preview:
            payload['truncated'] = True
        return Message('tool', json.dumps(payload, ensure_ascii=False), 'skill', call_id)

    page = '唯一正文' * 40 + '\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset=160。]'
    preview = loaded('preview', page, preview=True)
    first = loaded('first', page)
    repeat = loaded('repeat', page, alias='alias')
    next_page = loaded('next', page, offset=160)
    revised = loaded('revised', page + '不同参数的正文', invocation='second')
    failure = Message('tool', '{"status":"failed","summary":"加载失败"}', 'skill', 'failed')
    user = Message('user', '继续')
    messages = [user, preview, first, repeat, next_page, revised, failure]
    original = messages.copy()
    budget = sum(len(message.content.encode()) for message in messages) - 100

    projected, detail = compact_messages(messages, 10000, max_bytes=budget, deduplicate_skills=True)

    assert detail is None
    assert projected[:3] == original[:3]
    assert projected[4:] == original[4:]
    assert projected[3].tool_call_id == 'repeat' and len(projected) == len(original)
    note = json.loads(projected[3].content)['summary']
    assert 'Skill alias' in note and '相同正文页已在当前上下文中' in note and page not in note
    assert messages == original


@pytest.mark.parametrize('body', ['短正文', 'A' * 24])
def test_skill_repeat_notice_fits_only_when_it_saves_context(body):
    import json

    from personal_ai.runtime.context.compactor import project_skill_repetitions

    payload = {'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': 'same', 'offset': 0},
               'summary': f'已加载项目 Skill reader（固定版本 v1）。\n{body}'}
    content = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    messages = [Message('tool', content, 'skill', call_id) for call_id in ('first', 'repeat')]

    assert project_skill_repetitions(messages) == messages


@pytest.mark.parametrize('field', ['skill', 'data'])
def test_repeated_skill_page_compaction_does_not_count_prior_footer(field):
    import json
    import re

    from personal_ai.runtime.context.compactor import compact_tool_result

    header = '已加载项目 Skill reader（固定版本 v1）。\n'
    offset = 996
    body = '流程🙂"\\' + '\n'
    body *= 400
    source = json.dumps({'status': 'ok', field: {'version': 'v1', 'offset': offset},
                         'summary': header + body}, ensure_ascii=False)
    for budget in (900, 500, 300):
        source, changed = compact_tool_result(source, budget, keep_skill=True)
        assert changed and len(source) <= budget
        preview = json.loads(source)
        assert preview[field]['offset'] == offset
        assert preview['summary'].startswith(header)
        match = re.fullmatch(r'(.*)\n\[Skill 正文已裁剪。继续使用相同名称和参数，设置 offset=(\d+)。\]',
                             preview['summary'].removeprefix(header), re.S)
        assert match and match[1] and body.startswith(match[1])
        assert int(match[2]) == offset + len(match[1])


def test_skill_page_preview_does_not_offer_continuation_without_body():
    import json

    from personal_ai.runtime.context.compactor import compact_tool_result

    header = '已加载项目 Skill reader（固定版本 v1）。\n'
    identity = {'version': 'v1', 'offset': 800}
    payload = {'status': 'ok', 'skill': identity, 'summary': header + '中文🙂\n' * 400}
    zero_progress = header + '\n[Skill 正文已裁剪。继续使用相同名称和参数，设置 offset=800。]'
    budget = len(json.dumps(dict(payload, truncated=True, summary=zero_progress),
                            ensure_ascii=False, separators=(',', ':')))
    source = json.dumps(payload, ensure_ascii=False)
    preview, changed = compact_tool_result(source, budget, keep_skill=True)
    assert changed and len(preview) <= budget
    result = json.loads(preview)
    assert result['skill'] == identity
    assert 'offset=' not in result['summary']
    assert result['summary'].endswith('...[已截断]')


def test_retained_skill_prefix_stops_before_a_gap_or_a_clipped_page():
    import json

    from personal_ai.runtime.context.compactor import retained_skill_results

    def page(offset, body, *, next_offset=None):
        summary = '已加载项目 Skill reader（固定版本 v1）。\n' + body
        if next_offset is not None:
            summary += f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={next_offset}。]'
        payload = {'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': 'current', 'offset': offset},
                   'summary': summary}
        return Message('tool', json.dumps(payload, ensure_ascii=False), 'skill', f'page-{offset}')

    first = page(0, '中' * 2000, next_offset=2000)
    last = page(2000, '尾页')
    short = page(0, '短首页', next_offset=3)
    assert retained_skill_results([first, last, short], 40_000, 40_000) == {2: short}
    retained = retained_skill_results([first, last], 4000, 4000)
    assert set(retained) == {0}
    assert 'Skill 正文已裁剪' in json.loads(retained[0].content)['summary']
    assert retained_skill_results([first, last], 40_000, 40_000) == {0: first, 1: last}


def test_repeated_summary_does_not_restore_a_skill_tail_without_its_homepage():
    import json

    from personal_ai.runtime.context.summary import summary_request

    user = Message('user', '继续执行')
    tail = Message('tool', json.dumps({
        'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': 'current', 'offset': 4},
        'summary': '已加载项目 Skill reader（固定版本 v1）。\n末页步骤',
    }, ensure_ascii=False), 'skill', 'continue')
    reply = Message('assistant', '已找到处理入口')

    _, checkpoint, _ = summary_request([user, tail, reply], [user], 12_000, 12_000)

    assert checkpoint == [user]

    _, checkpoint, _ = summary_request([user, tail, reply], [user, tail], 12_000, 12_000,
                                       fixed_messages={tail})

    assert checkpoint == [user, tail]


def test_summary_uses_the_visible_boundary_of_a_fixed_skill_page():
    import json

    from personal_ai.runtime.context.summary import summary_request

    def page(offset, body, next_offset=None):
        summary = '已加载项目 Skill reader（固定版本 v1）。\n' + body
        if next_offset is not None:
            summary += f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={next_offset}。]'
        payload = {'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': 'current', 'offset': offset},
                   'summary': summary}
        return Message('tool', json.dumps(payload, ensure_ascii=False), 'skill', f'page-{offset}')

    user = Message('user', '继续执行')
    first = page(0, '完整首页', 4)
    observed = page(0, '完整', 2)
    last = page(4, '尾页')
    reply = Message('assistant', '已找到处理入口')

    _, checkpoint, _ = summary_request([user, first, last, reply], [user, observed], 12_000, 12_000,
                                       fixed_messages={observed})

    assert checkpoint == [user, observed]


def test_history_skill_attachments_fit_after_reserving_projected_batch_results():
    import json

    user = Message('user', '核对资料')
    history = _loaded_skill('v1', '历史 Skill 正文' * 40, 'prior-skill')
    batch = [Message('tool', json.dumps({'status': 'ok', 'summary': 'x' * size}), 'read', call_id)
             for call_id, size in (('a', 5000), ('b', 2400))]

    projected, _ = compact_messages([user, history, *batch], 5000, batch_calls=('a', 'b'))

    assert [message.tool_call_id for message in projected if message.role == 'tool'] == ['a', 'b']
    assert all(json.loads(message.content)['status'] == 'ok' for message in projected if message.role == 'tool')
    assert sum(len(message.content) for message in projected) <= 5000


def test_skill_in_the_active_batch_does_not_spend_the_history_budget_twice():
    import json

    user = Message('user', '核对资料')
    history = _loaded_skill('v1', 'h' * 640, 'prior-skill')
    active = _loaded_skill('v2', 'a' * 100, 'current-skill')
    read = Message('tool', json.dumps({'status': 'ok', 'summary': 'x' * 6500}), 'read', 'current-read')

    projected, _ = compact_messages([user, history, active, read], 6000,
                                    batch_calls=('current-skill', 'current-read'))

    assert [message for message in projected if message.name == 'skill'] == [history, active]
    assert sum(len(message.content) for message in projected) <= 6000


def test_byte_constrained_batch_preserves_skill_identity_when_it_fits():
    import json

    user = Message('user', '核对资料')
    skill = _loaded_skill('v1', '文🙂' * 300, 'current-skill')
    read = Message('tool', json.dumps({'status': 'ok', 'summary': 'x' * 2000}), 'read', 'current-read')
    projected, _ = compact_messages([user, skill, read], 5000, max_bytes=780,
                                    batch_calls=('current-skill', 'current-read'))

    assert sum(len(message.content.encode()) for message in projected) <= 780
    first, second = [json.loads(message.content) for message in projected if message.role == 'tool']
    assert first['skill'] == json.loads(skill.content)['skill']
    assert first['summary'].startswith('文🙂')
    assert len(second['summary']) >= 300


def test_byte_constrained_single_tool_turn_preserves_skill_identity_when_it_fits():
    import json

    user = Message('user', '核对资料')
    skill = _loaded_skill('v1', '文🙂' * 300, 'current-skill')

    projected, _ = compact_messages([user, skill], 5000, max_bytes=390)

    assert projected[0] == user
    assert sum(len(message.content.encode()) for message in projected) <= 390
    result = json.loads(projected[-1].content)
    assert result['skill'] == json.loads(skill.content)['skill']
    assert result['summary'].startswith('文🙂')


def test_byte_compaction_excerpt_respects_the_character_limit():
    start = Message('user', 'goal')
    end = Message('user', 'next')
    reply = Message('assistant', '中' * 20)
    messages = [start, reply, reply, reply, reply, end]

    projected, _ = compact_messages(messages, 88, max_bytes=246)

    assert [message for message in projected if message.role == 'user'] == [start, end]
    assert sum(len(message.content.encode()) for message in projected) <= 246
    assert sum(len(message.content) for message in projected) <= 88
    assert projected == [start, reply, reply, end]


def test_retained_skill_prefix_uses_actual_utf8_bytes_and_preserves_resume_offset():
    import json
    import re

    from personal_ai.runtime.context.compactor import retained_skill_results

    body = '项a🙂' * 200
    header = '已加载项目 Skill reader（固定版本 v1）。\n'
    identity = {'version': 'v1', 'digest': 'a' * 64, 'invocation_digest': 'b' * 64, 'offset': 0}
    payload = {'status': 'ok', 'skill': identity, 'summary': header + body}
    original = Message('tool', json.dumps(payload, ensure_ascii=False), 'skill', 'skill')

    retained = retained_skill_results([original], 1700, 1700)[0]

    assert len(retained.content) <= 425 and len(retained.content.encode()) <= 425
    result = json.loads(retained.content)
    assert result['skill'] == identity
    prefix, footer = result['summary'].removeprefix(header).rsplit('\n', 1)
    assert prefix and body.startswith(prefix)
    assert int(re.search(r'offset=(\d+)', footer)[1]) == len(prefix)


def test_retained_skill_prefix_follows_the_latest_homepage_in_transcript_order():
    import json

    from personal_ai.runtime.context.compactor import retained_skill_results

    def page(offset, body, call_id, *, next_offset=None):
        summary = '已加载项目 Skill reader（固定版本 v1）。\n' + body
        if next_offset is not None:
            summary += f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={next_offset}。]'
        payload = {'status': 'ok', 'skill': {'version': 'v1', 'invocation_digest': 'same', 'offset': offset},
                   'summary': summary}
        return Message('tool', json.dumps(payload, ensure_ascii=False), 'skill', call_id)

    first = page(0, '首页', 'first', next_offset=2)
    middle = page(2, '次页', 'middle', next_offset=4)
    last = page(4, '尾页', 'last')
    reload = page(0, '首页', 'reload', next_offset=2)
    repeat_middle = page(2, '次页', 'repeat-middle', next_offset=4)

    assert retained_skill_results([first, middle, last, reload], 40_000, 40_000) == {3: reload}
    assert retained_skill_results([first, middle, last], 40_000, 40_000,
                                  tail_identity=json.loads(reload.content)['skill']) == {}
    assert retained_skill_results([first, reload, middle, last, repeat_middle], 40_000, 40_000) == {
        1: reload, 2: middle, 3: last,
    }
