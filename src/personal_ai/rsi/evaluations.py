"""面向本机的评测摘要，不返回对照身份、材料、评分或模型回复。"""
import json

from ..evaluation.runner import blind_review_blocked_cases, sample_comparison


def _status(row, payload):
    status = row['status']
    if status == 'succeeded':
        cases = payload.get('cases', [])
        if sample_comparison(payload):
            if blind_review_blocked_cases(cases):
                return 'blocked', '有样例的两份稿件均未通过审核，请核对原因，无需盲评打分。'
            return 'tested', '样稿对照已完成，无需盲评打分。'
        if blind_review_blocked_cases(cases):
            return 'blocked', '有样例的两份结果都需要修改，无需为发布补评分。'
        if len(cases) > row['scored']:
            return 'tested', '对照已完成，评分尚未结束。'
        return 'tested', '对照已完成，发布情况需另行核对。'
    if status == 'review_blocked':
        return 'blocked', '同一例的两份结果都未通过审查，已停止后续对照。请先核对材料和退回理由，无需补评分。'
    if status == 'budget_paused':
        return 'blocked', '额度不足，评测已暂停。继续前请核对剩余额度。'
    if status == 'cancelled':
        return 'stopped', '评测已取消。'
    if status == 'interrupted':
        return 'blocked', '评测中断，继续时请沿用原评测。'
    if status == 'preflight_failed':
        return 'blocked', '初步验证未通过，尚未开始正式对照。'
    if status in ('queued', 'running', 'cancelling'):
        return 'active', {'queued': '正在排队。', 'running': '正在对照。', 'cancelling': '正在停止。'}[status]
    return 'stopped', '评测未完成。'


def evaluations(db, store, limit, *, project=None):
    # 续跑会创建新编号。只取末次记录，按原链路统计用量，避免重复计数。
    condition = "json_extract(payload,'$.continued_by') IS NULL"
    params = ()
    if project:
        condition += """ AND id IN (SELECT link.evaluation FROM skill_package_comparisons link
            JOIN skill_package_candidates c ON c.id=link.candidate
            WHERE json_extract(c.inputs,'$.project_digest')=?)"""
        params = (project,)
    count, validating, queued = db.execute(f"""SELECT count(*), count(CASE WHEN status='running' THEN 1 END),
        count(CASE WHEN status='queued' THEN 1 END) FROM evaluations WHERE {condition}""", params).fetchone()
    items = []
    for row in db.execute(f'''SELECT id,status,payload,progress,
            (SELECT count(*) FROM json_each(scores)) scored FROM evaluations
            WHERE {condition} ORDER BY id DESC LIMIT ?''', (*params, limit)):
        payload = json.loads(row['payload'])
        state, message = _status(row, payload)
        if row['status'] == 'succeeded' and sample_comparison(payload):
            revision = payload['package_comparison_request'].get('package_revision')
            if type(revision) is int and db.execute('SELECT 1 FROM skill_package_comparisons WHERE candidate=? AND evaluation=?',
                                                    (revision, row['id'])).fetchone():
                message += f'可说“查看技能修订{revision}”核对结果。'
        usage = store.usage(db, 'evaluation', row['id'], reveal=False, resumed_from=payload.get('resumed_from'))
        total = payload.get('total_cases', len(payload.get('cases', ())))
        done = total if row['status'] == 'succeeded' else row['progress']
        details = [f'已完成 {done}/{total} 例'] if total else []
        if row['status'] == 'review_blocked' and total > done:
            details.append(f'剩余 {total-done} 例未执行')
        if state in ('blocked', 'stopped') and row['status'] != 'succeeded':
            checkpoint = payload.get('_checkpoint', {}).get(str(done), {})
            if any('artifact' in arm for arm in checkpoint.get('arms', {}).values()):
                details.append('下一例已有结果保存，继续时会先核对能否复用')
        if payload.get('resumed_from'):
            details.append(f"接续评测 #{payload['resumed_from']}")
        details.append(f"累计发起 {usage['attempted_dispatches']} 次模型调用")
        if usage['reported_tokens'] is not None:
            prefix = '已知用量' if usage['tokens'] is None else '共'
            details.append(f"{prefix} {usage['reported_tokens']:,} Token")
        unknown = usage['unreported_dispatches'] + usage['partially_reported_dispatches']
        if unknown:
            details.append(f'{unknown} 次用量不完整')
        items.append({'id': f"evaluation:{row['id']}", 'label': '效果对照', 'state': state,
                      'message': message + '、'.join(details) + '。'})
    return count, items, validating, queued
