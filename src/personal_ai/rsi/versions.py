"""按项目绑定与真实版本记录解释个人技能的发布状态。"""


def version_state(db, number):
    row = db.execute('''SELECT c.parent,p.version released,b.version active,t.version trial,
            json_extract(c.inputs,'$.project_digest') project,i.skill_id
        FROM skill_package_candidates c JOIN skill_installations i ON i.version=c.parent
        LEFT JOIN skill_package_releases p ON p.candidate=c.id
        LEFT JOIN installed_skill_bindings b ON b.skill_id=i.skill_id
            AND b.project_digest=json_extract(c.inputs,'$.project_digest')
        LEFT JOIN skill_package_trial_versions t ON t.candidate=c.id AND t.digest=c.candidate_digest
        WHERE c.id=?''', (number,)).fetchone()
    if not row:
        return {'state': 'unknown'}
    if row['released']:
        if row['active'] == row['released']:
            return {'state': 'active'}
        if not row['active']:
            return {'state': 'unbound'}
        last = db.execute('''SELECT previous_version,version,action FROM installed_skill_binding_history
            WHERE project_digest=? AND skill_id=? ORDER BY id DESC LIMIT 1''',
            (row['project'], row['skill_id'])).fetchone()
        if (last and last['action'] == 'rollback' and last['version'] == row['active']
                and last['previous_version'] == row['released']):
            return {'state': 'rolled_back'}
        return {'state': 'replaced'}
    binding = 'original' if row['active'] == row['parent'] else 'other' if row['active'] else 'none'
    info = {'state': 'unpublished', 'binding': binding}
    trials = db.execute("""SELECT coalesce(h.attempt,c.candidate_attempt) attempt,t.version,
            count(r.id) total, count(CASE WHEN r.status='completed' THEN 1 END) completed,
            count(CASE WHEN r.status='failed' THEN 1 END) failed,
            sum((SELECT sum(m.tokens) FROM runtime_model_calls m WHERE m.task_id=r.id)) tokens,
            count(CASE WHEN r.id IS NOT NULL AND (NOT EXISTS (
                SELECT 1 FROM runtime_model_calls m WHERE m.task_id=r.id) OR EXISTS (
                SELECT 1 FROM runtime_model_calls m WHERE m.task_id=r.id AND (m.tokens IS NULL OR m.tokens_partial)))
                THEN 1 END) incomplete
        FROM skill_package_candidates c JOIN skill_package_trial_versions t ON t.candidate=c.id
        LEFT JOIN skill_package_candidate_history h ON h.candidate=c.id AND t.digest=h.digest
        LEFT JOIN runtime_tasks r ON r.project_digest=? AND r.skill_version=t.version AND r.skill_scope='installed'
            AND EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=r.id AND e.type='skill_trial_authorized'
                AND json_extract(e.detail,'$.version')=t.version AND json_extract(e.detail,'$.digest')=t.digest)
        WHERE c.id=? AND (h.attempt IS NOT NULL OR t.digest=c.candidate_digest)
        GROUP BY t.version ORDER BY attempt""", (row['project'], number))
    for trial in trials:
        if trial['total']:
            info.setdefault('trial_usage', []).append({key: trial[key] for key in ('attempt','total','tokens','incomplete')})
        if trial['version'] == row['trial']:
            info.update(state='trial', completed_tasks=trial['completed'], failed_tasks=trial['failed'],
                        attempt=trial['attempt'])
        elif trial['total']:
            info.setdefault('previous_trials', []).append({'attempt': trial['attempt'], 'total': trial['total'],
                'completed': trial['completed'], 'failed': trial['failed']})
    return info


def version_answer(detail):
    info = detail.get('version_state') or {'state': 'unknown'}
    current = f"第 {info['attempt']} 轮 · " if info.get('attempt') else ''
    lines = [f"技能修订 #{detail['id']} · " + current + version_notice(info) + '。']
    binding = {'original': '这个项目仍在用修改前的版本。', 'other': '这个项目正在用另一版。',
               'none': '这个项目目前没有指定这项技能的默认版本。'}
    if info.get('binding') in binding:
        lines.append(binding[info['binding']])
    if info['state'] == 'trial':
        if info.get('failed_tasks'):
            lines.append(f"另有 {info['failed_tasks']} 次试用未能完成。")
    for previous in info.get('previous_trials', []):
        lines.append(f"第 {previous['attempt']} 轮 · 共试用 {previous['total']} 次，完成 {previous['completed']} 次，失败 {previous['failed']} 次。")
    if info['state'] == 'trial' or info.get('previous_trials'):
        lines.append('试用完成只表示任务跑完了，不代表通过验收。试用不会改变日常使用的版本。')
    if detail.get('status') == 'superseded':
        lines.append('这次修改之后，你又提出了新的要求。')
    return '\n'.join(lines)


def version_notice(info):
    state = info['state']
    if state == 'trial':
        count = info['completed_tasks']
        return f'已完成 {count} 次试用，尚未发布' if count else '已准备好试用，尚未发布'
    return {'active': '当前项目正在使用这个版本', 'unbound': '曾发布，项目目前未启用这项技能',
            'rolled_back': '已回退到之前的版本', 'replaced': '曾发布，项目已改用其他版本',
            'unpublished': '尚未发布', 'unknown': '当前使用情况待核对'}[state]


def trial_usage_answer(detail):
    groups = (detail.get('version_state') or {}).get('trial_usage')
    if not groups:
        return '没有可核对的试用用量记录。'
    lines = ['各轮试用任务的模型用量，不含修订和正式对照。']
    for group in groups:
        amount = f"已知 {group['tokens']:,} Token" if group['tokens'] is not None else '用量未知'
        if group['incomplete']:
            amount += f"，其中 {group['incomplete']} 次试用记录不全"
        lines.append(f"第 {group['attempt']} 轮 · {group['total']} 次试用 · {amount}。")
    lines.append('各轮试用的任务可能不同，不能根据累计用量判断哪个方案更省。')
    return '\n'.join(lines)
