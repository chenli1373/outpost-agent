"""本机对话里的个人技能发布核对。所有发布条件仍由服务端判断。"""
from hashlib import sha256
import re

from .terminal import TERMINAL_CONTROLS


def approval_request(text, viewed):
    text = text.strip().rstrip('。！!')
    match = re.fullmatch(r'请?(?:帮我)?(?:审核|确认|启用|采用|发布)技能(?:修订|改进|优化)\s*#?\s*([1-9][0-9]{0,17})', text)
    if match:
        return [match[1]]
    if viewed and re.fullmatch(r'请?(?:帮我)?(?:审核|确认|启用|采用|使用|换成|改用|用上)(?:这次|刚才|这个|这项|上次)?的?'
                               r'(?:技能修订|技能改进|改进|新方法|新方案|新版|新版本|新做法)吧?', text):
        return viewed
    return None


def _line(text):
    return ' '.join(text.translate(TERMINAL_CONTROLS).split())


def _suggest(info, project, feedback, call_api, choose, viewed):
    text = feedback.strip()
    if not text or len(text) > 2000 or text.startswith('/') or not _line(text):
        return '没有保存。请用 1 到 2000 字描述想改的地方。'
    if choose('把新要求留给这个项目？', ['暂不保存', '保存新要求'], details=(
            _line(project), _line(text), '原方案将停止推进，沿用已用轮次和额度。只记录要求，不调用模型或发布。')) != 1:
        return '没有保存新要求，也没有发布。'
    result = call_api(f"/runtime/tasks/{info['task_id']}/skill-revisions", method='POST', body={
        'expected_revision': info['id'], 'project_key': project, 'skill_version': info['parent'],
        'artifact_id': info['artifact_id'], 'editable_paths': info['editable_paths'], 'feedback': text,
        'include_file_review': 'origin_file_review' in info})
    viewed[:] = [str(result['id'])]
    return f"已记录技能修订 #{result['id']}，没有发布。想继续检查可以说“验证技能修订{result['id']}”。"


def review_skill_revision(numbers, project, call_api, choose, ask, read):
    if len(numbers) != 1 or not project:
        return '请先在对应项目查看一项技能修订，再说“审核这次改进”。'
    number = numbers[0]
    path = '/skill-library/revisions/' + number
    info = call_api(path)
    if info['project_digest'] != sha256(project.encode()).hexdigest() or info['id'] != int(number):
        return '这项改进与当前项目不匹配。请先核对项目和修订编号。'
    if info['status'] in ('superseded', 'no_change_required'):
        return '这份建议已被接替或无需改动，请查看最新进度。'
    check = call_api(path + '/release-check')
    if (info.get('execution') or {}).get('state') in ('queued', 'running'):
        return '这项改进还在处理中，完成后再决定是否使用。'
    if info['published']:
        return _line(check['notice'])
    note = info.get('reflection') or {}
    scope = f"项目 {_line(project)} · 技能修订 #{number} · 来源任务 #{info['task_id']}"
    change = _line(note.get('change') or '暂时没有修改说明')
    risk = _line(note.get('risk') or '没有记录具体风险，请先核对修改内容。')
    preview = None
    if check['state'] == 'approval':
        evaluation = check['evaluation_id']
        preview = call_api(f'{path}/publication-approval/{evaluation}')
        if (preview['candidate'] != info['id'] or preview['evaluation_id'] != evaluation
                or preview['project_digest'] != info['project_digest'] or preview['baseline_version'] != info['parent']
                or preview['candidate_digest'] != info['candidate_digest'] or not preview['diff']
                or preview['status'] != 'blind_quality_improved'):
            return '方案或验证记录有变化，请重新查看后再决定。'
    notice = '原任务和独立任务已通过盲评核对，请确认是否启用。' if preview else _line(check['notice'])
    print(scope, '拟改动 · ' + change, '可能影响 · ' + risk, notice, sep='\n')
    choices = [('保留现在的方式', '这次不作更改'), ('查看具体修改' if preview else '查看修改说明', '核对修改内容和验证情况')]
    if preview:
        choices.append(('使用新方法', '仅用于这个项目，下一步确认'))
    while True:
        if ask:
            answer = ask('这次改进怎么处理？', choices)
            if answer is None:
                return '没有更改。'
            index, custom = answer
        else:
            index = choose('这次改进怎么处理？', [label for label, _ in choices] + ['其他要求'])
            custom = read('输入新的要求，回车取消 > ') if index == len(choices) else ''
        if custom and custom.strip():
            return _suggest(info, project, custom, call_api, choose, numbers)
        if index == 1:
            from .rsi import explanation_text
            print(explanation_text(info).translate(TERMINAL_CONTROLS))
            if preview:
                print('原版以减号标注，新版以加号标注。')
                print(preview['diff'].translate(TERMINAL_CONTROLS))
            continue
        if not preview or index != 2:
            return '没有更改。'
        break
    if choose('确认使用新方法？', ['保留现在的方式', '确认启用'], details=(
            scope, change, '原任务和独立任务已通过盲评核对。', '可能影响 · ' + risk,
            '只影响本项目之后使用这项技能的任务。可以说“撤销技能修订' + number + '”。')) != 1:
        return '没有更改。'
    result = call_api(path + '/publish', method='POST', body={
        'evaluation_id': evaluation, 'approval_digest': preview['approval_digest']})
    current = call_api(path)
    if result['version'] == preview['version'] and current['version_state']['state'] == 'active':
        return f'本项目已启用新方法。需要恢复时可以说“撤销技能修订{number}”。'
    return '暂时无法确认项目当前使用的版本，请先查看进度，避免重复提交。'
