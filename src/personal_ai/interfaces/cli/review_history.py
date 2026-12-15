"""本机只读查询。追问固定到上一次选中的文件版本。"""
import re
from pathlib import Path
from urllib.error import HTTPError

from ...rsi.arbitration import compare_reviews
from .terminal import TERMINAL_CONTROLS


def review_request(text, current, previous):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    match = re.fullmatch(
        r'(?:请|帮我)?(?:查看|看看|查一下|看一下)?(?:任务#?([1-9]\d{0,18})的?)?'
        r'(?:这份文件的?|刚才的?|这次的?)?(?:文件)?(?:审核记录|审核意见|复核结果|审核结果|审核通过了吗|'
        r'为什么两次审核(?:结果|意见)?不一样|两次审核(?:结果|意见)?(?:一致吗|有什么区别|为什么不一样)|'
        r'审核是不是误判了|为什么没通过审核|首审和复核(?:一致吗|有什么区别))', text)
    if match:
        if match[1]:
            return int(match[1]), None
        return previous or (current, None)
    if previous and re.fullmatch(r'(?:那|所以)?(?:我|这个|这份文件)?(?:到底|还)?(?:要不要改|要改吗|需要改吗|'
                                 r'是不是误判了|哪里不一样|为什么不一样|哪儿有问题|需要改哪里|依据是什么)', text):
        return previous


def _clean(text):
    return ' '.join(text.translate(TERMINAL_CONTROLS).split())


def _position(citation):
    start, end = citation['start_line'], citation['end_line']
    return f'第 {start} 行' if start == end else f'第 {start} 至 {end} 行'


def _notes(label, review):
    verdict = {'pass': '通过', 'revise': '需要修改', 'missing_evidence': '依据不足'}
    lines = [label + ' · ' + verdict.get(review['verdict'], '结论不明')]
    evidence = {item['finding_index']: item for item in review.get('evidence', ())}
    for index, finding in enumerate(review.get('findings', ())):
        location = ''
        if item := evidence.get(index):
            basis = item['basis']
            source = {'packet': '材料', 'rules': '要求', 'draft': '稿件'}[basis['source']]
            location = f"稿件{_position(item['draft'])}，对照{source}{_position(basis)} · "
        lines.append('  ' + location + _clean(finding))
    lines.extend('  可选建议 · ' + _clean(note) for note in review.get('suggestions', ()))
    return lines


def explain_reviews(first, second):
    lines = _notes('首审', first)
    if not second:
        lines.append('还没有保存的复核结果，无法比较。查询不会发起新审核。')
    elif not all(first.get(key) and first[key] == second.get(key) for key in (
            'file_sha256', 'read_results', 'evidence_sha256', 'model')):
        lines.append('无法确认两次用的是同一份稿件、材料、要求和模型。请先核对版本。')
    else:
        result = compare_reviews(first, second)
        lines.insert(0, result['explanation'])
        if result['kind'] == 'verdict_conflict':
            lines.insert(1, '仅凭分歧无法判定哪次误判。复核不会覆盖首审。')
        if first.get('prompt_sha256') != second.get('prompt_sha256'):
            lines.append('两次审核提示不同，无法确定这是否影响了判断。')
        lines.extend(_notes('复核', second))
    return '\n'.join(lines)


def show_review(request, call_api, choose):
    task_id, artifact_id = request
    if not task_id or task_id >= 2**63:
        print('请先打开对应会话，或告诉我任务编号，例如“查看任务 3 的审核记录”。')
        return None
    path = f'/runtime/tasks/{task_id}'
    if artifact_id is None:
        files = [item for item in call_api(path)['artifacts'] if item['kind'] == 'runtime_file']
        if not files:
            print('这次任务没有可查看审核记录的交付文件。')
            return None
        index = 1
        if len(files) > 1:
            labels = [f"#{item['id']} · " + _clean(Path(item.get('file_path') or '文件').name) for item in files]
            index = choose('想看哪份文件的审核记录？', ['返回', *labels])
            if not index:
                return None
        artifact_id = files[index - 1]['id']
    route = f'{path}/artifacts/{artifact_id}/review'
    first = second = None
    try:
        first = call_api(route)
        second = call_api(route + '?compare_saved=true')
    except HTTPError as error:
        if error.code != 404:
            raise
    print(f'任务 #{task_id} · 文件 #{artifact_id} · 审核记录')
    print(explain_reviews(first, second) if first else '没有可查看的首审记录，暂时无法判断是否需要修改。')
    return task_id, artifact_id
