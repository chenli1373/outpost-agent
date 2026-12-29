"""Read-only organization of scoped management records; never used for recall."""
from collections import defaultdict

from .profile import profile_group
from ..domain.preference import chat_preference, one_off_feedback, overrides, practice_key


def describe(item):
    if item['category'] in ('project', 'reference'):
        return {'project': '项目记忆', 'reference': '参考信息'}[item['category']], None
    text = item['value'].strip().rstrip('。！!')
    pair = chat_preference(text)
    if pair:
        group = {'称呼': '关于你', '兴趣': '兴趣与生活'}.get(pair[0], '沟通偏好')
        return group, pair
    slot, value = practice_key(text)
    if slot in ('语气', '回复语气', '回复风格', '回复长度', '语言'):
        return '沟通偏好', (slot, value)
    category, _ = profile_group(text)
    if category in ('沟通习惯', '人物与沟通'):
        return '沟通偏好', None
    if category in ('兴趣与喜好', '时间安排'):
        return '兴趣与生活', None
    if slot or category == '工具与工作习惯' or item['category'] == 'feedback' or item['kind'] == 'preference':
        return '工作习惯', None
    return '关于你', None


def profile_records(items, scope, now):
    rows = {r['id']: r for r in items if r['scope'] == scope}
    replaced = {r['replaced_id'] for r in rows.values() if r.get('replaced_id') in rows
                and rows[r['replaced_id']]['key'] == r['key'] and r['status'] != 'candidate'}
    hidden = overrides(list(rows.values()), now)
    fields = defaultdict(set)
    records = []
    for number, row in rows.items():
        if row['status'] not in ('confirmed', 'disabled') or number in replaced:
            continue
        state = ('已暂停' if row['status'] == 'disabled' else
                 '已过期' if row.get('expires_at') is not None and row['expires_at'] <= now else
                 '临时覆盖中' if number in hidden else '已确认')
        group, field = describe(row)
        if row['kind'] == 'temporary_constraint' or one_off_feedback(row['value']):
            group, field = '临时要求', None
        if field and state == '已确认' and field[0] != '兴趣':
            fields[field[0]].add(field[1])
        history = []
        parent = row
        while (prior := rows.get(parent.get('replaced_id'))) and prior['id'] < parent['id']:
            if prior['key'] != row['key'] or prior['status'] != 'disabled':
                break
            history.append(prior)
            parent = prior
        records.append(dict(row, group=group, field=field, state=state, history=history))
    key_groups = defaultdict(list)
    for record in records:
        if record['state'] == '已确认':
            key_groups[(record['scope'], record['key'])].append(record)
    for record in records:
        pair = record['field']
        same_key = key_groups[(record['scope'], record['key'])]
        record['conflict'] = bool(
            (pair and record['state'] == '已确认' and len(fields[pair[0]]) > 1)
            or len(same_key) > 1
        )
        record['conflict_reason'] = ('同一范围存在多个未明确替代的有效值'
                                     if len(same_key) > 1 else None)
    return records
