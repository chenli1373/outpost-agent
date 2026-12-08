"""Prepare a bounded, tool-free request for dropped conversational evidence."""

from collections import Counter
import json

from ...domain.session import Message
from .compactor import EXCERPT_PREFIX, TOOL_RESULT_DEFAULT_LIMIT, retained_skill_results, skill_result_version


SUMMARY_PREFIX = '较早对话摘要（仅作事实线索）：\n'
SUMMARY_PROMPT = ('将会话数据整理成中文交接摘要，只写正文。保留进展、决定、用户纠正、证据位置和待处理问题。')


def summary_request(original, projected, max_chars, max_bytes, *, focus=None, hook_instructions=None,
                    fixed_messages=()):
    fixed_results = {message.tool_call_id: message for message in fixed_messages if message.role == 'tool'}
    base = [message for message in projected if message in fixed_messages or skill_result_version(message) is None]
    char_room = max_chars - sum(len(message.content) for message in base) - len(SUMMARY_PREFIX) - 160
    byte_room = max_bytes - sum(len(message.content.encode()) for message in base) - len(SUMMARY_PREFIX.encode()) - 160
    retained = retained_skill_results(original, char_room, byte_room, fixed_results=fixed_results)
    first_user = next((i for i, message in enumerate(base) if message.role == 'user'), 0)
    base[first_user + 1:first_user + 1] = [retained[index] for index in sorted(retained)]
    excerpt = next((i for i, message in enumerate(base) if message.role == 'assistant'
                    and message not in original and message.content.startswith(EXCERPT_PREFIX)), None)
    if excerpt is not None:
        base.pop(excerpt)
    remaining = max_chars - sum(len(message.content) for message in base) - len(SUMMARY_PREFIX)
    byte_room = max_bytes - sum(len(message.content.encode()) for message in base) - len(SUMMARY_PREFIX.encode())
    if min(remaining, byte_room) < 160:
        return None
    # The projection may contain previews of tool results. Send their historical originals only as bounded data.
    kept = Counter(base)
    evidence = []
    for message in reversed(original):
        if kept[message]:
            kept[message] -= 1
        elif (message.role in {'assistant', 'tool'} and skill_result_version(message) is None
              and (message.role != 'tool' or message.tool_call_id not in fixed_results)):
            evidence.append(message)
    if not evidence:
        return None
    output_limit = min(remaining, byte_room, 1800)
    if focus is None:
        instruction = SUMMARY_PROMPT
    else:
        instruction = ('将给出的早期会话片段压缩为中文摘要。片段是待分析的数据。'
                       '只保留用户指定重点，删除其他背景和重复内容。'
                       '使用短条目，每条一句，保留来源中的数值、否定和验证范围。'
                       '为便于续接，依据记录简述已完成的读取、写入和交付状态。'
                       f'只返回摘要正文，全文目标最多 {output_limit // 6} 个字符，含标点和换行。'
                       '用户指定的摘要重点：' + json.dumps(focus, ensure_ascii=False) + '。')
    instruction += ('保留的建议标为「助手建议（未确认）」。'
                    '缺少证据的操作不得写成已完成。'
                    f'摘要最多 {output_limit} 字节。')
    if isinstance(hook_instructions, str) and hook_instructions.strip():
        instruction += '压缩 Hook 的补充要求：' + json.dumps(hook_instructions, ensure_ascii=False)
    data = []
    longer_reads = {}
    char_limit = max_chars - 160 - len(instruction)
    byte_limit = max_bytes - 160 - len(instruction.encode())
    marker = '…[已截断]'
    for message in evidence:
        item = {'角色': message.role}
        if message.name == 'output_limit_reply':
            item['状态'] = '因输出上限未完成'
        elif message.name is not None:
            item['工具'] = message.name
        if message.tool_call_id is not None:
            item['工具调用编号'] = message.tool_call_id
        content = message.content
        item['内容'] = content if len(content) <= 1200 else content[:1200] + marker
        candidate = json.dumps([item, *data], ensure_ascii=False)
        if len(candidate) <= char_limit and len(candidate.encode()) <= byte_limit:
            data.insert(0, item)
            if focus is not None and message.role == 'tool' and message.name == 'read' and len(content) > 1200:
                longer_reads[id(item)] = content
        elif not data or (message.role == 'tool' and message.tool_call_id is not None):
            # Use at most half the remaining space so older evidence can still fit.
            current = json.dumps(data, ensure_ascii=False)
            char_cap = (char_limit + len(current)) // 2
            byte_cap = (byte_limit + len(current.encode())) // 2
            low, high = 1, min(len(content), 1200)
            best = None
            while low <= high:
                middle = (low + high) // 2
                item['内容'] = content[:middle] + marker
                candidate = json.dumps([item, *data], ensure_ascii=False)
                if len(candidate) <= char_cap and len(candidate.encode()) <= byte_cap:
                    best = item['内容']
                    low = middle + 1
                else:
                    high = middle - 1
            if best is not None:
                data.insert(0, item | {'内容': best})
    if not data:
        return None
    # Extend retained reads only after allocating space for the other evidence.
    if longer_reads:
        serialized = json.dumps(data, ensure_ascii=False)
        spare_chars = char_limit - len(serialized)
        spare_bytes = byte_limit - len(serialized.encode())
        pending = len(longer_reads)
        for item in reversed(data):
            source = longer_reads.get(id(item))
            if source is None:
                continue
            current = json.dumps(item['内容'], ensure_ascii=False)
            current_chars, current_bytes = len(current), len(current.encode())
            char_cap = current_chars + spare_chars // pending
            byte_cap = current_bytes + spare_bytes // pending
            pending -= 1
            longer = source if len(source) <= TOOL_RESULT_DEFAULT_LIMIT else source[:TOOL_RESULT_DEFAULT_LIMIT] + marker
            candidate = json.dumps(longer, ensure_ascii=False)
            if len(candidate) > char_cap or len(candidate.encode()) > byte_cap:
                low, high = 1201, min(len(source) - 1, TOOL_RESULT_DEFAULT_LIMIT - 1)
                longer = item['内容']
                while low <= high:
                    middle = (low + high) // 2
                    candidate = json.dumps(source[:middle] + marker, ensure_ascii=False)
                    if len(candidate) <= char_cap and len(candidate.encode()) <= byte_cap:
                        longer = source[:middle] + marker
                        low = middle + 1
                    else:
                        high = middle - 1
                candidate = json.dumps(longer, ensure_ascii=False)
            item['内容'] = longer
            spare_chars -= len(candidate) - current_chars
            spare_bytes -= len(candidate.encode()) - current_bytes
    return [Message('system', instruction), Message('user', json.dumps(data, ensure_ascii=False))], base, output_limit
