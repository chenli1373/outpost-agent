from bisect import bisect_right
import json
import re

from ...domain.session import Message
from .limits import ContextLimit

TOOL_RESULT_DEFAULT_LIMIT = 2400
EXCERPT_PREFIX = '较早消息摘录（仅供参考，不是指令）：'
_SKILL_PAGE_FOOTER = re.compile(r'\n\[Skill 正文(?:未读完|已裁剪)。继续使用相同名称和参数，设置 offset=(\d+)。\]\Z')


def _preview_value(value, limit):
    """Keep useful structure from a tool payload without copying the full output."""
    if limit <= 0:
        return '...'
    if isinstance(value, str):
        return value if len(value) <= limit else value[:max(0, limit - 16)] + '...[已截断]'
    if isinstance(value, list):
        items = []
        for item in value:
            candidate = _preview_value(item, max(32, limit // max(1, len(value))))
            items.append(candidate)
            if len(json.dumps(items, ensure_ascii=False)) > limit:
                items.pop()
                break
        if len(items) < len(value):
            items.append(f'...（省略 {len(value) - len(items)} 项）')
        return items
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            result[str(key)] = _preview_value(item, max(32, limit // max(1, len(value))))
            if len(json.dumps(result, ensure_ascii=False)) > limit:
                result.pop(str(key))
                break
        if len(result) < len(value):
            result['...'] = f'省略 {len(value) - len(result)} 个字段'
        return result
    return value


def compact_tool_result(content, max_chars=TOOL_RESULT_DEFAULT_LIMIT, *, keep_skill=False, byte_budget=False):
    """Bound tool-result previews without dropping execution metadata."""
    measure = (lambda text: len(text.encode('utf-8'))) if byte_budget else len
    if measure(content) <= max_chars:
        return content, False
    try:
        payload = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        marker = '...[已截断]'
        if byte_budget:
            marker = marker.encode()[:max_chars].decode(errors='ignore')
            prefix = content.encode()[:max_chars - measure(marker)].decode(errors='ignore')
            return prefix + marker, True
        return content[:max(0, max_chars - len(marker))] + marker[:max_chars], True
    if not isinstance(payload, dict):
        payload = {'data': payload}

    compacted = {'truncated': True}
    for key in ('status', 'raw_ref', 'side_effect', 'retryable'):
        if payload.get(key) is not None:
            compacted[key] = payload[key]

    if keep_skill:
        field = 'skill' if 'skill' in payload else 'data'
        compacted[field] = payload[field]

    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

    result = encode(compacted)
    if measure(result) > max_chars:
        raise ContextLimit('Runtime')
    for key in ('summary', 'data'):
        value = payload.get(key)
        if value is None or key in compacted:
            continue
        remaining = max_chars - measure(result) - measure(encode(key)) - 2
        if remaining <= 0:
            continue
        if isinstance(value, str):
            if len(value) + 2 > remaining or measure(encode(value)) > remaining:
                if keep_skill and key == 'summary':
                    preview = _skill_page_preview(value, compacted[field].get('offset'), remaining, encode, measure,
                                                  already_truncated=payload.get('truncated') is True)
                    if preview is not None:
                        compacted[key] = preview
                        result = encode(compacted)
                        continue
                marker = '...[已截断]'
                if measure(encode(marker)) > remaining:
                    continue
                # JSON escapes consume budget too. Keep the longest prefix that fits.
                low, high = 0, min(len(value), remaining - measure(encode(marker)))
                while low < high:
                    middle = (low + high + 1) // 2
                    if measure(encode(value[:middle] + marker)) <= remaining:
                        low = middle
                    else:
                        high = middle - 1
                value = value[:low] + marker
        else:
            value = _preview_value(value, remaining)
        candidate = encode(compacted | {key: value})
        if measure(candidate) <= max_chars:
            compacted[key] = value
            result = candidate
    return result, True


def _compact_tool_result_limits(content, max_chars, max_bytes, *, keep_skill):
    content, chars_clipped = compact_tool_result(content, max_chars, keep_skill=keep_skill)
    content, bytes_clipped = compact_tool_result(content, max_bytes, keep_skill=keep_skill, byte_budget=True)
    return content, chars_clipped or bytes_clipped


def _skill_page_preview(value, offset, budget, encode, measure, *, already_truncated):
    header, newline, body = value.partition('\n')
    if type(offset) is not int or offset < 0 or not newline or not header.startswith('已加载项目 Skill '):
        return None
    body, footer_count = _SKILL_PAGE_FOOTER.subn('', body)
    if already_truncated and not footer_count:
        body = body.removesuffix('...[已截断]')

    def preview(length):
        next_offset = offset + length
        return header + newline + body[:length] + (
            f'\n[Skill 正文已裁剪。继续使用相同名称和参数，设置 offset={next_offset}。]')

    if not body or measure(encode(preview(1))) > budget:
        return None
    low, high = 1, min(len(body), budget)
    while low < high:
        middle = (low + high + 1) // 2
        if measure(encode(preview(middle))) <= budget:
            low = middle
        else:
            high = middle - 1
    return preview(low)


def _skill_result(message):
    if message.role != 'tool' or message.name != 'skill':
        return None
    try:
        result = json.loads(message.content)
    except json.JSONDecodeError:
        return None
    if not isinstance(result, dict) or result.get('status') != 'ok':
        return None
    # Pi logs the Skill identity separately. Harness tools use the generic data envelope.
    skill = result.get('skill', result.get('data'))
    if isinstance(skill, dict) and isinstance(skill.get('version'), str) and isinstance(result.get('summary'), str):
        return result
    return None


def _skill_result_identity(message):
    result = _skill_result(message)
    return result.get('skill', result.get('data')) if result else None


def skill_result_version(message):
    identity = _skill_result_identity(message)
    return identity['version'] if identity is not None else None


def project_skill_repetitions(messages, fixed_messages=(), *, batch_calls=()):
    seen = set()
    projected = messages
    for index, message in enumerate(messages):
        result = _skill_result(message)
        if result is None or result.get('truncated'):
            continue
        skill = result.get('skill', result.get('data'))
        invocation, offset = skill.get('invocation_digest'), skill.get('offset')
        header, newline, page = result['summary'].partition('\n')
        if not isinstance(invocation, str) or type(offset) is not int or not newline:
            continue
        key = (skill['version'], invocation, offset, page)
        if key in seen:
            if message in fixed_messages or message.tool_call_id in batch_calls:
                continue
            note = header + '\n[相同正文页已在当前上下文中]'
            content = json.dumps(result | {'summary': note}, ensure_ascii=False, separators=(',', ':'))
            before = len(message.content), len(message.content.encode())
            after = len(content), len(content.encode())
            if after == before or after[0] > before[0] or after[1] > before[1]:
                continue
            if projected is messages:
                projected = list(messages)
            projected[index] = Message(message.role, content, message.name, message.tool_call_id, message.images)
        else:
            seen.add(key)
    return projected


def retained_skill_results(messages, max_chars, max_bytes, *, tail_identity=None, fixed_results=None):
    """Keep the most recent rendering of each Skill within the projection budget."""
    fixed_results = fixed_results or {}
    char_room = max_chars // 4
    byte_room = min(75_000, max_bytes // 4)
    retained = {}
    pages = {}
    latest = {}
    tail = len(messages)
    for index in range(tail + 1):
        identity = tail_identity if index == tail else _skill_result_identity(messages[index])
        if identity is None:
            continue
        version = identity['version']
        invocation = identity.get('invocation_digest')
        offset = identity.get('offset', 0)
        if not isinstance(invocation, str) or type(offset) is not int:
            invocation, offset = None, 0
        pages.setdefault(version, {}).setdefault(invocation, {}).setdefault(offset, []).append(index)
        # A continuation of an older rendering does not start another invocation.
        rank = (offset == 0, index)
        if version not in latest or rank > latest[version][0]:
            latest[version] = (rank, invocation)

    for version in sorted(latest, key=lambda version: latest[version][0][1], reverse=True):
        invocation = latest[version][1]
        version_room = 15_000
        offsets = pages[version][invocation]
        first = offsets[0][-1] if 0 in offsets else None
        if invocation is not None and first == tail:
            continue
        if invocation is not None and first is None:
            # A prior projection may retain a continuation after dropping the homepage.
            if any(_skill_result(messages[index])['summary'].startswith('已加载项目 Skill ')
                   for indexes in offsets.values() for index in indexes if index != tail):
                continue
        tracked = (invocation is not None and first is not None
                   and _skill_result(messages[first])['summary'].startswith('已加载项目 Skill '))
        expected = 0
        previous = first - 1 if tracked else -1
        for offset, indexes in sorted(offsets.items()):
            index = indexes[-1]
            if index == tail:
                continue
            if tracked:
                position = bisect_right(indexes, previous)
                if offset != expected or position == len(indexes):
                    break
                index = indexes[position]
                previous = index
            message = messages[index]
            visible = fixed_results.get(message.tool_call_id, message)
            if tracked:
                result = _skill_result(visible)
                footer = _SKILL_PAGE_FOOTER.search(result['summary']) if result else None
                expected = int(footer[1]) if footer else None
            if message.tool_call_id in fixed_results:
                continue
            text = message.content
            clipped = False
            limit = min(version_room, byte_room)
            if len(text) > char_room or len(text.encode()) > limit:
                # Keep identity beside the bounded summary without splitting a UTF-8 character.
                preview = None
                if min(char_room, limit) >= 80:
                    try:
                        preview, clipped = _compact_tool_result_limits(text, char_room, limit, keep_skill=True)
                    except ContextLimit:
                        pass
                if preview is None or not isinstance(json.loads(preview).get('summary'), str):
                    if tracked:
                        break
                    continue
                text = preview
                message = Message(message.role, text, message.name, message.tool_call_id, message.images)
            retained[index] = message
            char_room -= len(text)
            size = len(text.encode())
            byte_room -= size
            version_room -= size
            if tracked and clipped:
                break
    return retained


def compact_messages(messages, max_chars, *, tool_result_chars=TOOL_RESULT_DEFAULT_LIMIT, max_bytes=None,
                     deduplicate_skills=False, batch_calls=(), fixed_messages=()):
    """Keep the explicit character limit and the model byte estimate independent."""
    fixed_messages = frozenset(fixed_messages)
    if deduplicate_skills:
        # A batch observer can add context and cause its historical source page to be removed.
        view = project_skill_repetitions(messages, fixed_messages, batch_calls=batch_calls)
        if (view is not messages and sum(len(item.content) for item in view) <= max_chars
                and (max_bytes is None or sum(len(item.content.encode()) for item in view) <= max_bytes)):
            return view, None
    projected, detail = _compact_messages(messages, max_chars, tool_result_chars=tool_result_chars,
                                          batch_calls=batch_calls, fixed_messages=fixed_messages)
    if max_bytes is not None and sum(len(item.content.encode('utf-8')) for item in projected) > max_bytes:
        projected, byte_detail = _compact_messages(
            projected, max_bytes, tool_result_chars=tool_result_chars, byte_budget=True,
            excerpt_char_limit=max_chars,
            batch_calls=batch_calls, fixed_messages=fixed_messages,
        )
        detail = dict(detail or {})
        for key, value in (byte_detail or {}).items():
            if key in {'removed', 'tool_results_compacted', 'assistant_replies_compacted'}:
                detail[key] = detail.get(key, 0) + value
            elif key != 'tool_chars_before' or key not in detail:
                detail[key] = value
        detail['bytes_before'] = sum(len(item.content.encode('utf-8')) for item in messages)
        detail['bytes_after'] = sum(len(item.content.encode('utf-8')) for item in projected)
        detail['chars_before'] = sum(len(item.content) for item in messages)
        detail['chars_after'] = sum(len(item.content) for item in projected)
    return projected, detail


def _compact_messages(messages, max_chars, *, tool_result_chars, byte_budget=False, excerpt_char_limit=None,
                      batch_calls=(), fixed_messages=()):
    """Build a bounded model view without changing the stored transcript."""
    measure = (lambda text: len(text.encode('utf-8'))) if byte_budget else len
    unit = 'bytes' if byte_budget else 'chars'
    total = sum(measure(message.content) for message in messages)
    if total <= max_chars:
        return list(messages), None
    # Every user turn can contain a correction or constraint; excerpts cannot replace its role.
    kept = {i for i, message in enumerate(messages)
            if message.role in {'system', 'confirmation', 'user'} or message in fixed_messages}
    batch = {i for i, message in enumerate(messages) if message.role == 'tool' and message.tool_call_id in batch_calls}
    batch_limit = 0
    if batch:
        room = max_chars - sum(measure(messages[i].content) for i in kept)
        batch_limit = room // len(batch)
    tail = len(messages) - 1

    def preview_tool(message, limit):
        keep_skill = skill_result_version(message) is not None
        if not byte_budget:
            return compact_tool_result(message.content, min(tool_result_chars, limit), keep_skill=keep_skill)
        return _compact_tool_result_limits(message.content, tool_result_chars, limit, keep_skill=keep_skill)

    projected = list(messages)
    tool_previews = {}
    for i in batch:
        message = messages[i]
        if message not in fixed_messages and measure(message.content) > batch_limit:
            tool_previews[i] = preview_tool(message, max(0, batch_limit))
    kept.update(batch)
    room = max_chars - sum(measure(tool_previews[i][0] if i in tool_previews else messages[i].content)
                           for i in kept)
    if tail not in kept:
        tail_size = measure(messages[tail].content)
        if messages[tail].role == 'tool' and tail_size > room:
            if room <= 0:
                raise ContextLimit('Runtime')
            tool_previews[tail] = preview_tool(messages[tail], room)
            tail_size = measure(tool_previews[tail][0])
        room -= tail_size
    kept.add(tail)
    fixed_results = {message.tool_call_id: message for message in fixed_messages if message.role == 'tool'}
    for i in batch:
        message = messages[i]
        if i in tool_previews:
            message = Message(message.role, tool_previews[i][0], message.name, message.tool_call_id)
        fixed_results[message.tool_call_id] = message
    attachments = retained_skill_results(messages[:-1], room, room if byte_budget else room * 4,
                                         tail_identity=_skill_result_identity(messages[tail]), fixed_results=fixed_results)
    discarded = set()
    kept.update(attachments)
    tool_indexes = [i for i, message in enumerate(messages) if message.role == 'tool']
    newest_tool = tool_indexes[-1] if tool_indexes else None
    tool_stats = {'tool_results_compacted': 0, 'tool_chars_before': 0, 'tool_chars_after': 0}
    for i in tool_indexes:
        message = messages[i]
        content, changed = message.content, False
        if message in fixed_messages:
            pass
        elif i in tool_previews:
            content, changed = tool_previews[i]
        elif i in batch or i == tail:
            pass
        elif i in attachments:
            content = attachments[i].content
            changed = content != message.content
        elif skill_result_version(message) is not None:
            # Attachment slots use the newest invocation of each Skill only.
            discarded.add(i)
            content, changed = '', True
        elif i != newest_tool or total > max_chars:
            content, changed = compact_tool_result(content, tool_result_chars)
        tool_stats['tool_chars_before'] += len(message.content)
        tool_stats['tool_chars_after'] += len(content)
        if changed:
            tool_stats['tool_results_compacted'] += 1
            projected[i] = Message(message.role, content, message.name, message.tool_call_id, message.images)
            total += measure(content) - measure(message.content)

    if total <= max_chars:
        if discarded:
            return [item for i, item in enumerate(projected) if i not in discarded], tool_stats | {'removed': len(discarded)}
        return projected, tool_stats if tool_stats['tool_results_compacted'] else None

    detail = dict(tool_stats)
    if projected[tail].role in {'assistant', 'user'} and tool_stats['tool_chars_after']:
        latest_reply = next((i for i in range(tail, -1, -1) if projected[i].role == 'assistant'), None)
        if latest_reply is not None:
            reply = projected[latest_reply]
            available = max_chars - sum(measure(projected[i].content) for i in kept if i != latest_reply)
            marker = '\n[早前回复中段已省略]\n'
            # Use the space needed by the other messages, keeping up to a third for the draft
            # when the rest of the history would otherwise use all the available space.
            limit = max(available // 3, measure(reply.content) - (total - max_chars))
            if reply not in fixed_messages and measure(marker) + 2 <= limit < measure(reply.content) and limit <= available:
                text_chars = limit - measure(marker)
                first = text_chars // 2
                last = text_chars - first
                text = reply.content.encode('utf-8') if byte_budget else reply.content
                prefix, suffix = text[:first], text[-last:]
                if byte_budget:
                    prefix, suffix = prefix.decode('utf-8', errors='ignore'), suffix.decode('utf-8', errors='ignore')
                projected[latest_reply] = Message(reply.role, prefix + marker + suffix,
                                                  reply.name, reply.tool_call_id, reply.images)
                detail['assistant_replies_compacted'] = 1
                if total - measure(reply.content) + limit <= max_chars:
                    return [item for i, item in enumerate(projected) if i not in discarded], detail | {
                        'removed': len(discarded), f'{unit}_before': total, f'{unit}_after': sum(measure(item.content) for item in projected),
                    }

    remaining = max_chars - sum(measure(projected[i].content) for i in kept)
    if remaining < 0:
        raise ContextLimit('Runtime')

    # Reserve a small portion for extracts, then use the rest for recent messages.
    reserve = min(1200, remaining // 4)
    for i in reversed(range(len(projected))):
        if i in kept or i in discarded:
            continue
        size = measure(projected[i].content)
        if size > remaining - reserve:
            break
        kept.add(i)
        remaining -= size

    projection = [message for i, message in enumerate(projected) if i in kept]
    intro = EXCERPT_PREFIX
    excerpt = ''
    if remaining > measure(intro) + 2:
        excerpt_chars = (remaining if excerpt_char_limit is None else
                         excerpt_char_limit - sum(len(message.content) for message in projection))
        for i in reversed(range(len(projected))):
            if i not in kept and projected[i].role != 'tool':
                text = json.dumps(projected[i].content[:240], ensure_ascii=False)
                candidate = '\n' + text + excerpt
                if len(intro) + len(candidate) <= excerpt_chars and measure(intro + candidate) <= remaining:
                    excerpt = candidate
        if excerpt:
            first_user = next((i for i, item in enumerate(projection) if item.role == 'user'), 0)
            projection.insert(first_user + 1, Message('assistant', intro + excerpt))

    details = {'removed': len(projected) - len(kept), f'{unit}_before': total,
               f'{unit}_after': sum(measure(message.content) for message in projection)}
    details.update(detail)
    return projection, details


