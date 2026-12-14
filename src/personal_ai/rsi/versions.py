"""按项目绑定与真实版本记录解释个人技能的发布状态。"""


def version_state(db, number):
    row = db.execute('''SELECT p.version released,b.version active,t.version trial,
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
    if row['trial']:
        count = db.execute("""SELECT count(*) FROM runtime_tasks WHERE project_digest=?
            AND skill_version=? AND status='completed'""", (row['project'], row['trial'])).fetchone()[0]
        return {'state': 'trial', 'completed_tasks': count}
    return {'state': 'unpublished'}


def version_notice(info):
    state = info['state']
    if state == 'trial':
        count = info['completed_tasks']
        return f'已完成 {count} 次试用，尚未发布' if count else '已准备好试用，尚未发布'
    return {'active': '当前项目正在使用这个版本', 'unbound': '曾发布，项目目前未启用这项技能',
            'rolled_back': '已回退到之前的版本', 'replaced': '曾发布，项目已改用其他版本',
            'unpublished': '尚未发布', 'unknown': '当前使用情况待核对'}[state]
