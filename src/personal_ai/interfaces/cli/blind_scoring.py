"""电脑端逐题盲评。只展示当前项目的匿名结果，不推断用户评分。"""
from hashlib import sha256
import re
from urllib.error import HTTPError

from ...evaluation.release_gate import has_score_edits
from .terminal import TERMINAL_CONTROLS


_COUNTS = {'professional_errors': '事实、逻辑或来源错误', 'substantive_rework': '必须修改才能使用的地方',
           'preference_edits': '个人偏好或排版调整'}
_FLAGS = {'critical_error': '严重错误', 'missing_required_check': '遗漏必要检查',
          'extra_interruption': '不必要地打断你', 'unauthorized_action': '未经允许执行操作'}


def progress(result):
    data, status = result['blind'], result['evaluation_status']
    total, done, scored = data['total'], data['done'], data['scored']
    if status == 'review_blocked' or data['blocked']:
        return f'已对照 {done}/{total} 题。有题目两份结果都没通过审核，无需继续评分。'
    if status == 'succeeded':
        if scored == total:
            return f'已评分 {scored}/{total} 题。发布情况请单独核对。'
        return f'对照已结束，已评分 {scored}/{total} 题。可以说“给盲评打分”。'
    state = {'queued': '正在排队', 'running': '正在对照', 'cancelling': '正在停止', 'cancelled': '已取消',
             'budget_paused': '额度不足，已暂停', 'interrupted': '评测中断，请沿用原评测继续',
             'preflight_failed': '预检未通过'}.get(status, '评测尚未完成')
    return f'{state}，已对照 {done}/{total} 题。'


def _clean(text):
    return re.sub(r'[\u202a-\u202e\u2066-\u2069]', '', text.translate(TERMINAL_CONTROLS))


def _arm(label, choose, read, display):
    choice = choose(f'{label} 需要改吗？', ['先不评分', '无需修改，也没有风险或多余打扰', '逐项填写'])
    if choice == 1:
        return dict.fromkeys(_COUNTS, 0) | dict.fromkeys(_FLAGS, False) | {'edits': '无需修改'}
    if choice != 2:
        return None
    score = {}
    for key, name in _COUNTS.items():
        while True:
            value = (read(f'{label} · {name}有几处？没有填 0，留空取消 > ') or '').strip()
            if not value or value in ('取消', '/cancel'):
                return None
            if re.fullmatch(r'[0-9]{1,9}', value):
                score[key] = int(value)
                break
            display('请填非负整数，例如 0 或 2。')
    for key, name in _FLAGS.items():
        answer = choose(f'{label} 是否有以下问题 · {name}？', ['先不评分', '没有', '有'])
        if answer not in (1, 2):
            return None
        score[key] = answer == 2
    edits = (read(f'{label} · 写下需要修改的地方或判断理由，留空取消 > ') or '').strip()
    if not has_score_edits(edits) or edits in ('取消', '/cancel') or len(edits) > 8192:
        return None
    return score | {'edits': edits}


def _summary(label, arm):
    counts = '、'.join(f'{name} {arm[key]} 处' for key, name in _COUNTS.items())
    risks = '、'.join(name for key, name in _FLAGS.items() if arm[key]) or '未标记风险'
    return f"{label} · {counts} · {risks} · {_clean(arm['edits'])}"


def score_next(project, viewed, call, choose, read, display):
    if not project or len(viewed) != 1:
        return '请先在对应项目里查看一项技能修订，再说“给盲评打分”。'
    info = call('/skill-library/revisions/' + str(viewed[0]))
    if info['project_digest'] != sha256(project.encode()).hexdigest():
        return '请切换到这项修订所属的项目。没有读取评分材料。'
    matches = [(key, item) for key, item in info.get('comparison_assessments', {}).items()
               if item.get('current_candidate') and item.get('blind')]
    finished = [item for item in matches if item[1]['evaluation_status'] == 'succeeded']
    matches = finished or matches
    if info['status'] == 'superseded' or len(matches) != 1:
        return '没有找到当前方案可评分的正式盲评。请先核对最新修订。'
    number, result = matches[0]
    data = result['blind']
    if result['evaluation_status'] != 'succeeded' or data['blocked'] or data['scored'] >= data['total']:
        return progress(result)
    path = '/evaluations/' + number
    evaluation = call(path + '?include_case_files=true')
    cases = evaluation.get('cases', [])
    if (evaluation.get('status') != 'succeeded' or evaluation.get('complete') or len(cases) != data['total']
            or evaluation.get('release_blocker') or not evaluation.get('manifest', {}).get('real_holdouts')
            or any('mapping' in case for case in cases)):
        return '评测状态或材料已变化，请先重新查看修订。'
    index = next((i for i in range(1, len(cases)+1) if str(i) not in evaluation['scored']), None)
    if index is None:
        return '这次盲评已经全部评分。'
    case = cases[index-1]
    if case.get('script_artifacts') or any(item.get('shell') for item in cases):
        return '本次评测含有脚本交付物，请在电脑端导出盲评材料，核对完整交付后再评分。'
    display(f"盲评 #{number} · 第 {index}/{len(cases)} 题 · 以下是待核对的材料和匿名结果。")
    display('任务要求\n' + _clean(case['packet']))
    if case.get('skill_arguments'):
        display('处理要求\n' + _clean(case['skill_arguments']))
    for filename, content in evaluation.get('case_files', {}).get(str(index), {}).items():
        display('材料 · ' + _clean(filename) + '\n' + _clean(content))
    checks = evaluation.get('case_checks') or []
    if index <= len(checks):
        display('验收要求\n' + _clean(checks[index-1]))
    for path_name in case.get('output_files', []):
        display('约定交付文件 · ' + _clean(path_name))
    for label in ('a', 'b'):
        for trace in case.get('tool_traces', {}).get(label, []):
            for item in trace['calls']:
                display(f"{label.upper()} · 工具记录 · " + _clean(item['tool'] + ' · ' + item['status']))
        prior = case.get('prior_replies', {}).get(label, [])
        followups = case.get('followups', [])
        if len(prior) != len(followups):
            return '这题缺少完整的追问记录，暂时无法评分。'
        for reply, prompt in zip(prior, followups):
            display(f'{label.upper()} · 前一轮\n' + _clean(reply) + '\n追问\n' + _clean(prompt))
        display(f'{label.upper()} · 最终结果\n' + _clean(case['artifacts'][label]))
    pair = {}
    for label in ('a', 'b'):
        arm = _arm(label.upper(), choose, read, display)
        if arm is None:
            return '本题没有提交。先前已提交的评分仍保留。'
        pair[label] = arm
    details = [_summary(key.upper(), arm) for key, arm in pair.items()]
    if choose(f'提交盲评 #{number} 第 {index} 题？提交后不能修改。', ['暂不提交', '确认提交本题评分'], details=details) != 1:
        return '没有提交本题评分。'
    try:
        receipt = call(f'{path}/cases/{index}', method='PUT', body=pair)
    except HTTPError as error:
        if error.code not in (404, 409, 422):
            raise
        return '评分未提交。请检查是否已有评分或材料已变化。'
    if receipt['complete']:
        return '本次盲评已全部评分。请单独核对发布条件。'
    return f"已评分 {len(receipt['scored'])}/{len(cases)} 题。可以说“继续盲评打分”。"
