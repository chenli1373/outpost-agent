"""根据技能修订调用记录解释暂停原因，不读取模型回复或重复提交。"""


def interruption_notice(db, number, state, error=None):
    if state not in ('waiting', 'failed', 'interrupted'):
        return None
    row = db.execute('''SELECT a.stage, c.candidate_digest IS NOT NULL saved,
        (SELECT m.stop_reason FROM model_calls m WHERE m.kind='skill_package_revision'
         AND m.owner=a.candidate AND m.attempt=a.attempt AND m.stage='Skill package ' || a.stage
         ORDER BY m.id DESC LIMIT 1) reason
        FROM skill_package_candidate_calls a JOIN skill_package_candidates c ON c.id=a.candidate
        WHERE a.candidate=? AND a.response IS NULL ORDER BY a.rowid DESC LIMIT 1''', (number,)).fetchone()
    restart = error == 'service_interrupted'
    incomplete = row is not None
    if not row and restart:
        row = db.execute('''SELECT a.stage, c.candidate_digest IS NOT NULL saved
            FROM skill_package_candidates c LEFT JOIN skill_package_candidate_calls a ON a.candidate=c.id
            WHERE c.id=? ORDER BY a.rowid DESC LIMIT 1''', (number,)).fetchone()
    if not row:
        return None
    if not row['stage']:
        return '上次运行中断，这次修订尚无模型调用记录。继续前需要重新授权。'
    stage = {'plan': '制定方案', 'candidate': '生成草稿', 'consistency': '独立审查',
             'coverage': '核对原有做法'}.get(row['stage'].partition(':')[0], '处理')
    saved = '已有草稿保存在本机。' if row['saved'] else '目前没有保存好的草稿。'
    if restart:
        result = (f'{stage}的回复已保存。' if not incomplete else
                  f'{stage}的回复不完整，请先核对调用记录和用量。')
        return f'上次运行中断。{result}{saved}没有自动重试，继续前需要重新授权。'
    cause = '达到输出上限' if row['reason'] == 'output_limit' else '没有保存完整结果'
    return f'已停在{stage}这一步，{cause}。{saved}为避免重复调用，已停止重试。请先核对这次调用的记录和用量。'


def budget_notice(error):
    code, _, stage = (error or '').partition('（')
    if code == 'daily_dispatch_budget_exhausted' or code.startswith('Daily automatic model call limit reached;'):
        return '今天的自动调用额度已用完。请等额度恢复后再查看进度。'
    if code != 'dispatch_budget_exhausted':
        return None
    if stage == 'Skill package comparison cycle）':
        return '这次对照的调用额度已用完。已有结果会保留，请先查看对照结果，再决定是否追加验证。'
    if stage == 'Skill package revision cycle）':
        return '这次技能修订的调用额度已用完。请先核对草稿和已用次数，再决定是否继续。'
    return '调用额度不足，已停止。请先核对可用额度。'
