"""本机自我优化查询。只响应完整的查询句，不消费任务内容。"""
import re

from ...rsi.interruption import budget_notice
from ...rsi.queries import progress_query as progress_query, status_followup, task_version_query
from ...rsi.versions import version_notice, version_answer


def revision_api(call_api, project, *, unresolved=False):
    """只为修订详情和发布核对附加项目，保留其他请求的原始参数。"""
    from urllib.parse import urlencode
    if not project and not unresolved:
        return call_api
    query = '?' + urlencode({'project_key': project})

    def scoped(path, **kwargs):
        if kwargs.get('method', 'GET') == 'GET' and re.fullmatch(r'/skill-library/revisions/[0-9]+(?:/release-check)?', path):
            if unresolved:
                from urllib.error import HTTPError
                raise HTTPError(path, 409, '请先打开修订所属的项目。', {}, None)
            path += query
        return call_api(path, **kwargs)
    return scoped


def progress_path(project, pending=False):
    from urllib.parse import urlencode
    params = {'pending': 'true'} if pending else {}
    if project:
        params['project_key'] = project
    return '/rsi?' + urlencode(params) if params else '/rsi'


def progress_text(data, pending, *, project=None):
    if not data['total']:
        if pending:
            return '目前没有等你确认的改进。'
        return '当前项目还没有自我优化记录。' if project else '这台设备上还没有自我优化记录。'
    heading = '等你确认的改进' if pending else '自我优化 · 按类别查看最近记录'
    lines = [heading]
    for item in data['items']:
        number = item['id'].split(':')[-1]
        lines.append(f"  {item['label']} #{number}  {item['message']}")
    if data['total'] > len(data['items']):
        lines.append(f"共 {data['total']} 条，已显示 {len(data['items'])} 条。")
    packages = [item['id'].split(':')[1] for item in data['items'] if item['id'].startswith('package:')]
    if packages:
        lines.append(f'想了解原因，可以说“查看技能修订{packages[0]}”。')
    for item in data['items']:
        if item['label'] == '任务执行流程':
            lines.append(f"想看验证结果，可以说“查看流程修复{item['id'].split(':')[1]}”。")
            break
    if not pending:
        lines.append('只看需要你处理的事项，可以问“哪些改进还在等我确认？”')
    return '\n'.join(lines)


def quality_text(data):
    scope = '近七天生成的成果' if data.get('recent') else '本机全部成果'
    lines = [f'自我优化 · {scope}的审核记录']
    for key, label in [('reply', '回复'), ('file', '文件')]:
        group = data.get(key)
        if not group or not group['total']:
            continue
        line = (f"{label}首审 {group['total']} 份 · 直接通过 {group['passed']} · 通过并附建议 {group['advice']}"
                f" · 要求修改 {group['revise']} · 缺少依据 {group['missing']}")
        if group['unknown']:
            line += f" · 结论未知 {group['unknown']}"
        lines.append(line)
    if len(lines) == 1:
        return f'{scope}中还没有保存的回复或文件审核记录。'
    pairs = data.get('comparison')
    if pairs and pairs['total']:
        lines.append(f"同稿复核 {pairs['total']} 份 · 结论不同 {pairs['disagreements']} · 无法比较 {pairs['unknown']}")
    lines.append('可选建议无需返工。仅凭审核记录还无法判断误判率。')
    return '\n'.join(lines)


def release_query(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    return bool(re.fullmatch(r'(?:那|这个项目|这次)?(?:新版|新方案|新方法|这版|这个版本)?(?:现在)?'
                             r'(?:(?:怎么|为啥|为什么)(?:还)?(?:没|没有|不能)(?:生效|启用|发布|换成新版)|'
                             r'可以发布了吗|能发布了吗|离发布还差什么|发布还差什么|能正式用了吗)(?:呢)?', text))


def trial_usage_query(text):
    return bool(re.fullmatch(r'(?:各轮|每轮|这几次|刚才|这次)?试用(?:一共|分别|总共)?(?:花了多少|消耗了多少|用了多少|用量|的用量)(?:token|资源)?',
                             re.sub(r'[\s，,]', '', text.lower()).rstrip('？?。！!')))


def version_query(text):
    if task_version_query(text):
        return True
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    return bool(re.fullmatch(r'(?:那|这个项目|这次|刚才)?(?:现在|目前)?(?:用的是哪(?:一)?版(?:本)?|在用哪(?:一)?版(?:本)?|'
                             r'换成新版了吗|新(?:版|方法|方案)生效了吗|已经生效了吗|试用了几次|试用过几次|试用成功了吗|'
                             r'还是用原来的吗|还在用旧版吗|以后都会用新版吗)(?:呢)?', text))


def weekly_selection(text, items, choose):
    """只在刚展示的反馈列表内选择，返回空列表表示取消或超出范围。"""
    if not items:
        return None
    request = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    match = re.fullmatch(r'(?:帮我)?(?:看看|看一下|查看|说说)?第([一二三四五六七八九]|[1-9]\d?)(?:条|项|组|个)(?:反馈|建议)?(?:的)?(?:详情|进度|怎么样了|改了吗)?', request)
    if match:
        value = match[1]
        index = int(value) if value.isdigit() else '一二三四五六七八九'.index(value) + 1
        if index <= len(items):
            return [str(items[index - 1]['latest'])]
    elif not (re.fullmatch(r'(?:这些|这个|这条|那条|那)?(?:反馈|建议)?(?:进度怎么样了?|改了吗|处理了吗|看看详情|查看详情|处理得怎么样了?)', request)
              or (len(items) > 1 and explanation_query(text, [str(item['latest']) for item in items]) == [str(item['latest']) for item in items])):
        return None
    elif len(items) == 1:
        return [str(items[0]['latest'])]
    from .terminal import TERMINAL_CONTROLS
    labels = ['返回']
    for item in items:
        summary = ' '.join((item.get('feedback') or '反馈内容待核对').split())[:48]
        labels.append(f"{summary} · 修订 #{item['latest']}".translate(TERMINAL_CONTROLS))
    selected = choose('想看哪条反馈的进度？', labels)
    return [str(items[selected - 1]['latest'])] if selected else []


def holdout_cost_query(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    return bool(re.fullmatch(r'(?:那|这次)?(?:做一次|做|跑一次)?(?:正式)?(?:盲评|独立验证)(?:大概|预计|至少)?(?:要|需要|会)?'
                             r'(?:调用(?:模型)?(?:几|多少)次(?:模型)?|用(?:几|多少)次(?:模型|额度)?|(?:几|多少)次(?:模型)?调用)(?:呢)?', text))


def holdout_query(text):
    text = re.sub(r'[\s，,：:]', '', text).rstrip('？?。！!')
    return holdout_cost_query(text) or bool(re.fullmatch(
        r'(?:那|这次|我)?(?:现在)?(?:(?:盲评|独立验证|独立测试|正式验证|正式检查)'
        r'(?:还差什么|还缺什么|还需要什么|下一步怎么做|前还要准备什么|前需要准备什么)|'
        r'(?:现在)?能不能开始(?:盲评|独立验证|独立测试|正式验证|正式检查)|'
        r'还来得及做(?:独立验证|盲评|独立测试|正式验证)吗|还能做(?:独立验证|盲评|独立测试|正式验证)吗|'
        r'(?:需要|要)?准备(?:几份|几个|多少份?|什么|哪些)(?:没用过的|新|独立验证|独立测试|正式验证|正式测试|盲评|独立|测试|正式)?(?:材料|任务|案例|样例|样本)?|'
        r'(?:盲评|独立验证|独立测试|正式验证|正式检查)(?:要|需要)准备(?:什么|哪些|多少|几份)(?:材料|任务|案例)?|'
        r'(?:独立测试|正式验证|正式检查)(?:的)?材料(?:还)?缺什么|'
        r'(?:(?:独立验证|正式验证|盲评)的?)?材料准备好了吗|材料锁定了吗)(?:呢)?', text))


def adjacent_request(text):
    return bool(re.fullmatch(r'(?:请|帮我|我想|我要)?(?:先|再)?(?:补充|补|添加|录入|准备|提交|加)(?:一下)?'
                             r'(?:一份|一个|几份)?(?:相近|类似|同类|相似)的?(?:任务|例子|样例|案例)(?:吧)?',
                             re.sub(r'[\s，,]', '', text).rstrip('。！!')))


def collect_adjacent(number, project, call_api, read, choose):
    from hashlib import sha256
    from ...workflows.weekly.validation_plan import compile_validation_plan
    from ...domain.skill_repair import PACKAGE_COMPARISON_MAX_CASES
    from .terminal import TERMINAL_CONTROLS

    path = f'/skill-library/revisions/{number}'
    info = call_api(path)
    if not project or info['project_digest'] != sha256(project.encode()).hexdigest():
        return '请在这项修订所属的项目里准备材料。'
    if info.get('status') in ('superseded', 'published', 'no_change_required'):
        return '这轮已经结束，请查看最新的技能修订。'
    if info.get('replay_materials_digest'):
        return f"对照材料已锁定，包含 {info['replay_adjacent_cases']} 份相近任务，本轮不能替换。"
    if info.get('candidate_digest') or info.get('candidate_started'):
        return '这轮已开始生成新方法，不能再补交相近任务。'
    if not info.get('validation_plan'):
        return '请先确定验证计划，再说“补一份类似的任务”。'
    if not info.get('holdout_text_only'):
        return '这项任务涉及文件或工具，请用完整对照清单核对原有权限和材料。'
    from ...persistence.database import StateConflict
    try:
        scenarios = compile_validation_plan(info['validation_plan']['validation_cases'])
    except (StateConflict, ValueError, KeyError):
        return '无法核对原验证计划，请先检查这项修订。'
    if len(scenarios) > PACKAGE_COMPARISON_MAX_CASES:
        return '需要核对的情况超过本次可验证的数量，请先检查验证计划。'

    def preview(value):
        text = ' '.join(value.translate(TERMINAL_CONTROLS).split())
        return text[:90] + ('…' if len(text) > 90 else '')

    cancelled = '已取消，没有锁定对照材料。'
    bindings = {}
    if len(scenarios) > 1:
        selected = choose('原任务属于哪一种情况？', ['先退出'] + [preview(s['name']) for s in scenarios],
                          details=tuple(preview(s['condition']) for s in scenarios))
        if not selected:
            return cancelled
        bindings['原任务对照'] = scenarios.pop(selected - 1)['name']
    cases = []
    details = [f"项目 {project} · 来源任务 #{info['task_id']}".translate(TERMINAL_CONTROLS)]
    for index, scenario in enumerate(scenarios, 1):
        name = f'相近任务 {index}'
        case = {'name': name}
        fields = [('packet', f"{name} · {preview(scenario['condition'])} · 请提供不同于原题和独立材料的例子")]
        if info['holdout_explicit_skill']:
            fields.append(('skill_arguments', '处理要求 · 希望怎么做'))
        for field, label in fields:
            value = read(label + '，留空取消 > ')
            if not value or value.strip() in ('', '取消', '/cancel'):
                return cancelled
            if len(value) > 128_000:
                return '材料超过 128000 字，没有截断或锁定。'
            case[field] = value
        cases.append(case)
        if bindings:
            bindings[name] = scenario['name']
        details.append(f"{preview(scenario['name'])} · {preview(case['packet'])}")
        if 'skill_arguments' in case:
            details.append('处理要求 · ' + preview(case['skill_arguments']))
    details.append('仅在本机锁定，本轮不能替换。不会启动评测或发布。')
    if choose(f'技能修订 #{number} · 锁定这组对照材料吗？', ['先退出，不保存', '确认锁定'], details=tuple(details)) != 1:
        return cancelled
    body = {'sources': {}, 'adjacent_cases': cases, 'allow_material_snapshot': True}
    if bindings:
        body['scenario_bindings'] = bindings
    from urllib.error import HTTPError
    try:
        call_api(path + '/replay-materials', method='POST', body=body)
    except HTTPError as error:
        if error.code not in (409, 422):
            raise
        return '未能锁定。请检查任务是否重复、原任务是否还需要文件，以及这轮是否已开始生成。'
    return f'已锁定 {len(cases)} 份相近任务。尚未启动评测。'


def holdout_request(text):
    """识别准备正式独立验证材料的自然说法。

    这里只负责进入已有的材料收集确认界面，不锁定材料，也不启动评测。
    否定表达必须保持为查询或普通对话，不能误触发收集流程。
    """
    request = re.sub(r'[\s，,：:]', '', text).rstrip('。！!？?')
    if not request or re.match(r'(?:不要|别|先别|不用|无需|不想|不需要|暂时不)', request):
        return False
    return bool(re.fullmatch(
        r'(?:请|帮我|我想|我要)?(?:先)?'
        r'(?:检查|提交|准备|录入|添加|锁定|收集|补充)(?:一下|一些)?'
        r'(?:两份|两个|2份|2个|这次的|这批的)?'
        r'(?:独立验证|独立测试|正式验证|正式测试|正式检查|正式盲评|盲评|独立|没用过的|未使用过的|没有用过的|没参与过的|未参与过的)'
        r'(?:用的|的)?(?:材料|任务|案例|样例|样本)(?:吧)?',
        request))


def holdout_blocker(detail):
    if detail.get('status') == 'superseded':
        return '这条要求已有更新，请先查看最新的技能修订。'
    if detail.get('presentation_only'):
        return '这次只调整呈现方式，用原来的样稿就能检查，无需另找材料。'
    if detail.get('replay_materials_digest') and detail.get('replay_adjacent_cases') == 0:
        return '这轮已锁定的对照材料缺少相近任务，无法再补交。下轮请在锁定对照材料时加入相近任务。'
    if frozen := detail.get('holdouts'):
        return f"已锁定 {frozen['case_count']} 份独立材料，无需再准备，本轮不能替换。"
    if detail.get('status') in ('published', 'no_change_required'):
        return '这轮已经结束，无需再准备材料。'
    if detail.get('holdout_window_closed'):
        return '这轮已经开始设计改法，不能再补交独立材料。下轮请在开始改进前先锁定材料。'
    return None


def holdout_answer(detail, prompt=''):
    frozen = detail.get('holdouts')
    adjacent = detail.get('replay_adjacent_cases', 0)
    notice = holdout_blocker(detail)
    if notice and (not frozen or detail.get('presentation_only') or
                   detail.get('status') in ('superseded', 'published', 'no_change_required') or
                   (not adjacent and detail.get('replay_materials_digest'))):
        return notice
    if frozen and detail.get('comparisons'):
        current = [value for value in detail.get('comparison_assessments', {}).values()
                   if value.get('blind') and value.get('current_candidate')]
        if len(current) == 1:
            from .blind_scoring import progress
            return '已有盲评，无需重复提交。' + progress(current[0])
        return (f"已锁定 {frozen['case_count']} 份独立材料，已有关联评测。"
                '请先查看原评测进度和累计用量，避免重复提交。')
    if frozen and not adjacent and (detail.get('candidate_digest') or detail.get('candidate_started')):
        return '已锁定独立材料，但新方法已经开始生成，无法再补交相近任务。请下轮提前准备。'
    if holdout_cost_query(prompt):
        independent = frozen['case_count'] if frozen else 2
        similar = max(1, adjacent)
        count = 1 + similar + independent
        return (f'按原任务 1 份、相近任务 {similar} 份、独立任务 {independent} 份估算，'
                f'新旧方法各回答一次、各审核一次，完整跑一遍约 {count * 4} 次模型调用。'
                '不含设计和修改。追问或重试可能增加用量，提前停止可能减少用量。未申请额度或启动评测。')
    if frozen:
        if adjacent:
            return (f"已锁定 {frozen['case_count']} 份独立材料和 {adjacent} 份相近任务。"
                    '新方法通过独立审核后，说“开始盲评”，就能核对模型、材料分享范围和调用额度。')
        step = '先确定验证计划，再' if not detail.get('validation_plan') else '请'
        return (f"已锁定 {frozen['case_count']} 份独立材料。{step}准备至少一份相近任务，"
                '用来检查原有做法是否仍然有效。在生成新方法前，随对照材料一起锁定。可以说“补一份类似的任务”。')
    hint = ' 可以说“检查独立验证材料”。' if detail.get('holdout_text_only') else ''
    return ('还没有锁定材料。请在开始改进前准备 2 份没用过的真实任务，分别写清要做什么、怎样算做好。'
            '请避开原任务、之前的反馈和测试样例，先确认哪些内容可以分享。此次查询没有锁定材料。' + hint +
            (' 锁定后还要在生成新方法前准备至少一份相近任务。' if not adjacent else ' 已有相近任务。'))


def collect_holdouts(number, project, call_api, read, choose):
    from hashlib import sha256
    from .terminal import TERMINAL_CONTROLS

    path = f'/skill-library/revisions/{number}'
    info = call_api(path)
    if not project or info['project_digest'] != sha256(project.encode()).hexdigest():
        return '请在这项修订所属的项目里准备材料。'
    if notice := holdout_blocker(info):
        return notice
    if not info.get('holdout_text_only'):
        return '这里仅支持纯文字任务。这次请先核对文件和工具要求，再用完整材料清单检查。'
    cases = {}
    pending = [1, 2]
    while True:
        for index in pending:
            text = read(f'第 {index} 份独立任务 · 写下任务和要求，留空取消 > ')
            if not text or not text.strip() or text.strip() in ('取消', '/cancel'):
                return '已取消，没有锁定材料。'
            if len(text) > 128_000:
                return f'第 {index} 份超过 128000 字，未截断或锁定。请精简后重新检查。'
            case = {'name': f'独立任务 {index}', 'packet': text}
            if info['holdout_explicit_skill']:
                arguments = read(f'第 {index} 份处理要求 · 希望这个技能怎么处理？留空取消 > ')
                if not arguments or not arguments.strip() or arguments.strip() in ('取消', '/cancel'):
                    return '已取消，没有锁定材料。'
                if len(arguments) > 128_000:
                    return f'第 {index} 份处理要求超过 128000 字，未截断或锁定。'
                case['skill_arguments'] = arguments
            cases[index] = case
        batch = [cases[1], cases[2]]
        check = call_api(path + '/holdouts-check', method='POST', body={'cases': batch})
        if check['ready']:
            break
        issues = check.get('issues', ())
        pending = sorted({issue['index'] for issue in issues})
        if not pending or not set(pending) <= cases.keys():
            return check['notice'].translate(TERMINAL_CONTROLS)
        reasons = [f"第 {issue['index']} 份 · {issue['reason']}".translate(TERMINAL_CONTROLS) for issue in issues]
        label = '重新填写两份' if len(pending) == 2 else f'只换第 {pending[0]} 份，保留另一份'
        if choose('材料还不能锁定，要换一份再检查吗？' if len(pending) == 1 else '两份材料都需要调整，要重新填写吗？',
                  ['先退出，不保存材料', label], details=tuple(reasons)) != 1:
            return '已取消，没有锁定材料。'
    if choose(f'技能修订 #{number} · 两份材料未发现重复，是否锁定？',
              ['只检查，暂不锁定', '确认均为未参与改进的真实任务，锁定这两份'],
              details=(f"项目 {project} · 来源任务 #{info['task_id']}".translate(TERMINAL_CONTROLS),
                       '锁定后保存在本机，本轮不能替换。请确认有权使用这些材料。',
                       '本次不调用模型，不授权后续外发或发布。')) != 1:
        return '已检查，没有锁定材料。'
    result = call_api(path + '/holdouts', method='POST', body={'cases': batch, 'real_holdouts': True})
    return f"已锁定 {result['case_count']} 份独立材料。尚未开始评测。可以问“盲评还差什么？”"


def explanation_query(text, previous):
    if previous and (holdout_query(text) or version_query(text) or release_query(text) or trial_usage_query(text)):
        return previous
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    if match := re.fullmatch(r'(?:/rsi(?:技能)?|(?:看看|解释一下|查看)?(?:整套)?技能(?:修订|改进|优化))#?([1-9][0-9]{0,17})(?:的)?(?:原因|详情|为什么要改)?', text):
        return [match[1]]
    if previous and status_followup(text):
        return previous
    if previous and re.fullmatch(r'(?:这次|刚才|这个)?(?:卡在哪了|卡在哪里了|停在哪一步了|到哪一步了|草稿还在吗|能接着做吗|为什么停了|还剩多少次数|额度用完了吗|为什么暂停了|跟上次有什么不同|这次改对了吗|上次的问题解决了吗|每轮改了什么|为什么没通过|哪里没过|哪里出错了|哪儿错了|为什么被退回|为什么要改|为什么改|改了什么|为啥要改|有什么风险|怎么验证|为什么这么慢|哪里费时间|效果怎么样|效果如何|省了多少|快了多少|真的更省了吗|达到目标了吗|哪个方案更好|哪种方法更好|哪个更省|哪个更快|有改善吗|真的变好了吗|时间花在哪了|耗时多久|用了多少时间|消耗了多少)(?:呢|的)?', text):
        return previous
    return []


def revision_usage_text(usage):
    groups = {}
    labels = {'plan': '制定方案', 'candidate': '生成草稿', 'consistency': '独立审查', 'coverage': '核对原有做法'}
    for call in usage.get('calls', []):
        stage = call['stage'].removeprefix('Skill package ').partition(':')[0]
        groups.setdefault(labels.get(stage, '其他步骤'), []).append(call)
    if not groups:
        return []
    lines = ['本次修订的模型用量（不含排队、试用和对照）']
    for label, calls in groups.items():
        durations = [call.get('elapsed_seconds') for call in calls]
        tokens = [call['tokens'] for call in calls if call.get('tokens') is not None]
        partial = len(tokens) != len(calls) or any(call.get('tokens_partial') for call in calls)
        duration = '耗时未记全' if None in durations else f'{sum(durations):.1f} 秒'
        amount = ('已知 ' if partial else '') + f'{sum(tokens):,} Token' if tokens else '用量未报告'
        lines.append(f'  {label}  {len(calls)} 次 · {duration} · {amount}')
    return lines


def comparison_text(detail):
    from .terminal import TERMINAL_CONTROLS

    lines = []
    labels = {'evidence_mismatch': '对照记录和原来的验证要求或版本对不上，暂时无法判断效果。',
              'candidate_failed': '新方法未通过，先核对退回原因。', 'inconclusive': '依据不足，暂时无法判断。',
              'review_compliance_improved': '新方法通过了原来未通过的审查。实际返工是否减少还需要验证。',
              'no_demonstrated_improvement': '两种方法都通过了审查，暂未证明质量有提升。',
              'formal_blind_evaluation': '已完成盲评，按评分流程核对结果。', 'incomplete': '对照未完成。'}
    results = detail.get('comparison_assessments', {})
    if any('stages' in item.get('metrics', {}) for item in results.values()):
        lines.append('总消耗包括生成和审核。生成耗时单列，日常速度还需实际观察。')
    outcomes = {'improved': '之前没通过的样稿这次通过了，其余样稿也都通过了。',
                'partial': '部分样稿有改善，仍有样稿未通过。',
                'regressed': '有原本通过的样稿被退回，先核对退化原因。',
                'unchanged': '各份样稿的通过情况没有变化。',
                'unverified': '条件或检查记录无法核实，暂时无法判断变化。'}
    for number, result in results.items():
        if combination := result.get('combination_result'):
            lines.append({'improved': '组合后通过了检查，本次样稿消耗优于前两种做法。',
                          'mixed': '组合后通过了检查，但消耗没有同时优于前两种做法。',
                          'failed': '组合后的做法未通过检查，不能采用。',
                          'unverified': '无法同时核实与前两种做法的对照，暂时不能判断组合效果。'}[combination['status']])
        if goal := result.get('objective_result'):
            tokens = goal['objective'] == 'tokens'
            target = '减少用量' if tokens else '缩短模型调用时间'
            if goal['status'] == 'failed':
                lines.append(f'本次想{target}，但新方案未通过检查，不能采用。')
            elif goal['status'] == 'unverified':
                lines.append(f'暂时无法确认是否{target}，请先核对两次对照的条件和结果。')
            else:
                delta = goal['difference']
                amount = f'{abs(delta):,} Token' if tokens else f'{abs(delta):.3f} 秒'
                change = ('少用' if tokens else '缩短') if delta < 0 else ('多用' if tokens else '增加')
                outcome = f'{change}了 {amount}' if delta else '没有变化'
                lines.append(f"本次目标是{target}。对照 #{number} 比 #{goal['previous']} {outcome}。")
        if prior := result.get('round_comparison'):
            lines.append(f"第 {result['round']} 轮与第 {prior['previous']} 轮相比，" + outcomes[prior['outcome']])
    shown = set()
    for number, result in results.items():
        if number in shown or not result.get('peer_costs'):
            continue
        group = [number, *result['peer_costs']]
        shown.update(group)
        best = [f'#{key}' for key in group if results[key]['cost_frontier']]
        lines.append('同条件下通过检查的对照 ' + '、'.join('#' + key for key in group))
        if len(best) == 1:
            lines.append(f'  {best[0]} 本次更省。调用次数、用量和耗时都没有增加。')
        else:
            lines.append('  ' + '、'.join(best) + ' 各有优势或消耗相同，暂时无法选出唯一最省的方案。')
        lines.append('  只比较这组样稿，尚不能说明长期效果。')
    for number, result in results.items():
        title = '当前方案' if result['current_candidate'] else '旧方案'
        reason = labels.get(result['status'], '对照依据有待核对。')
        if result.get('blind'):
            from .blind_scoring import progress
            lines.append(f"{title}盲评 #{number} · " + progress(result))
            continue
        if result.get('evaluation_status') == 'review_blocked':
            reason = '同一题两份结果都未通过审查，已停止后续对照。请先核对材料和退回理由。'
        if result.get('round'):
            title = f"第 {result['round']} 轮 · " + title
        lines.append(f"{title}对照 #{number} · " + reason)
        if result.get('change'):
            lines.append('  本轮改法 · ' + result['change'].translate(TERMINAL_CONTROLS))
        costs = {'lower': '至少一项消耗更少，其余没有增加', 'higher': '至少一项消耗更多，其余没有减少',
                 'tradeoff': '各有优势', 'equal': '各项相同', 'incomplete_cost': '记录不全，暂时无法比较'}
        choice = result.get('sample_choice')
        if choice == 'failed':
            lines.append('  新方法有未通过的检查，先处理退回问题。速度优势不能抵消缺陷。')
        elif choice == 'unknown':
            lines.append('  检查依据不足，暂时无法推荐方法。')
        elif choice == 'unverified_review':
            lines.append('  无法核实这个版本的独立审查记录，暂时无法推荐方法。')
        elif choice == 'unverified_conditions':
            lines.append('  验证条件记录不全，暂时无法推荐方法。')
        elif choice == 'incomplete_cost':
            lines.append('  调用次数、用量或耗时未记全，暂时无法比较消耗。')
        elif choice == 'improved':
            lines.append('  新方法在这组样稿中通过了更多检查，建议继续用独立任务验证。')
        elif choice in costs:
            lines.append('  两种方法都通过了样稿审查。比较调用次数、用量和耗时，新方法' + costs[choice] + '。')
        for peer, relation in result.get('peer_costs', {}).items():
            if peer in result.get('dominated_by', ()):
                here = result['metrics']['candidate']
                there = results[peer]['metrics']['candidate']
                diff = []
                for field, unit in [('attempted_dispatches', ' 次调用'), ('tokens', ' Token'),
                                    ('elapsed_call_seconds', ' 秒')]:
                    if here[field] > there[field]:
                        diff.append(f'{round(here[field] - there[field], 3):,}{unit}')
                lines.append(f'  同样通过检查，对照 #{peer} 比 #{number} 少用了' + '、'.join(diff) + '。')
                continue
            lines.append(f'  与同等条件下的方案 #{peer} 相比，本方案' + costs[relation] + '。')
        if result.get('missing_evidence'):
            lines.append('  两份结果都缺少可核实的资料。请先补齐依据，无需评分。')
            lines.extend('  审查意见 · ' + note.translate(TERMINAL_CONTROLS) for note in result.get('review_notes', ()))
        if 'metrics' not in result:
            continue
        changes = {'improved': '原方法被退回，新方法通过', 'regressed': '原方法通过，新方法被退回',
                   'both_passed': '两种方法都通过', 'both_failed': '两种方法都被退回', 'unknown': '依据不足，暂时无法判断'}
        for index, case in enumerate(result['metrics'].get('cases', [])):
            lines.append(f"  {case['name'].translate(TERMINAL_CONTROLS)} · {changes[case['change']]}")
            if stages := result['metrics'].get('stages'):
                for stage, name in [('Execution', '生成'), ('Review', '审核')]:
                    cost = stages['candidate'][stage][index]
                    lines.append(f"    新方法{name} · {cost['tokens']:,} Token · {cost['elapsed_call_seconds']:.3f} 秒")
            for side, label in [('baseline', '原方法'), ('candidate', '新方法')]:
                if reason := case.get('reasons', {}).get(side):
                    status = '缺少依据' if reason['verdict'] == 'missing_evidence' else '退回原因'
                    lines.append(f"    {label}{status} · {reason['note'].translate(TERMINAL_CONTROLS)}")
        for key, label in [('baseline', '原方法'), ('candidate', '新方法')]:
            data = result['metrics'][key]
            duration = data['elapsed_call_seconds']
            text = [f"  {label}  审查通过 {data['passed']}/{result['case_count']} 例"]
            if data['unknown']:
                text.append(f"{data['unknown']} 例依据不足")
            text.append(f"{data['attempted_dispatches']} 次模型调用" if data['attempted_dispatches'] is not None else '调用次数未知')
            text.append(f'{duration:.1f} 秒' if duration is not None else '耗时未记全')
            text.append(f"{data['tokens']:,} Token" if data['tokens'] is not None else '用量未记全')
            lines.append(' · '.join(text))
        if result.get('program_checks', {}).get('status') == 'not_checked':
            lines.append('  尚未完成自动格式检查。')
    return lines


def _text_samples(detail):
    if detail.get('holdouts') or detail.get('rules_notice') or detail.get('practice_notice'):
        return []
    return [key for key, item in detail.get('comparison_assessments', {}).items()
            if item.get('current_candidate') and item.get('verified_review') and item.get('text_samples')
            and item.get('metrics') and not item.get('blind')]


def explanation_text(detail):
    if notice := detail.get('rules_notice') or detail.get('practice_notice'):
        return f"技能修订 #{detail['id']} · {notice}"
    if detail.get('status') == 'prepared' and not detail.get('execution'):
        lines = [f"技能修订 #{detail['id']} · 已记录建议，尚未开始修订。"]
        if history := detail.get('feedback_history'):
            lines.append('你的要求  ' + history[-1])
        lines.append('想先看检查标准，可以说“只做验证计划”。')
        lines.append('还没有生成或启用新版本。想先做检查，可以说“验证技能修订' + str(detail['id']) + '”。')
        return '\n'.join(lines)
    verdict = (detail.get('review') or {}).get('verdict')
    status = {'pass': '独立审查通过', 'revise': '审查要求修改', 'clarify': '需要补充说明'}.get(verdict, '尚无独立审查结论')
    if detail.get('version_state') and detail.get('status') != 'superseded':
        status += ' · ' + version_notice(detail['version_state'])
    elif detail.get('published'):
        status += ' · 曾发布，当前版本以项目设置为准'
    elif detail.get('status') == 'superseded':
        status += ' · 已有更新的要求'
    else:
        status += ' · 尚未发布'
    lines = [f"技能修订 #{detail['id']} · {status}"]
    if detail.get('suggested_checks') and detail.get('status') in ('reviewed', 'published'):
        lines.append('建议补充的验收要求（待你确认，本轮标准保持不变）')
        lines.extend('  • ' + ' '.join(text.split()) for text in detail['suggested_checks'])
        lines.append('可以说“保存这些验收要求”，下次在这个项目改进技能时使用。')
    elif detail.get('checks_saved'):
        lines.append('已保存补充验收要求，下一次在此项目改进技能时使用。')
    execution = detail.get('execution') or {}
    if execution.get('state') == 'revoked' and not detail.get('published'):
        lines.append('这次修订已暂停。已保存的进度会保留，不会自动继续。')
    if execution.get('state') in ('planned', 'revoked') and detail.get('status') == 'planned' and not detail.get('candidate_started'):
        lines.append('验证计划已保存，尚未生成草稿。')
        for case in (detail.get('validation_plan') or {}).get('validation_cases', []):
            lines.append('  • ' + ' '.join(case['condition'].split()))
        if detail['execution'].get('generation_digest'):
            lines.append('确认计划后，可以说“按这个计划生成方案”。')
        if not detail.get('replay_materials_digest') and detail.get('holdout_text_only'):
            lines.append('要检查其他情况，可以说“补一份类似的任务”。')
    if history := detail.get('feedback_history'):
        lines.append('原始要求  ' + ' '.join(str(history[-1]).split()))
    if verdict in ('revise', 'clarify'):
        from ...domain.skill_repair import SKILL_REPAIR_MAX_ROUNDS
        from .terminal import TERMINAL_CONTROLS
        if verdict == 'revise' and detail.get('candidate_rounds_used', 0) >= SKILL_REPAIR_MAX_ROUNDS:
            lines.append('本次改进已达到轮次上限，最后的方案没有采用。增加调用额度也不会重开一轮。')
        for finding in detail['review'].get('findings', ()):
            if isinstance(finding, str):
                lines.append('  审查意见 · ' + ' '.join(finding.translate(TERMINAL_CONTROLS).split()))
    from ...domain.skill_repair import REPEATED_REGRESSION
    if execution.get('state') == 'queued' and execution.get('error') == 'foreground_pending':
        lines.append('先处理你正在做的任务，空闲后会自动继续这次改进。你不用重新提交。')
    elif execution.get('state') in ('queued', 'running'):
        lines.append('正在排队，无需重复提交。' if execution['state'] == 'queued' else '正在处理，暂时不用你确认。')
    elif execution.get('error') == REPEATED_REGRESSION:
        lines.append(REPEATED_REGRESSION)
    elif notice := execution.get('interruption_notice'):
        lines.append(notice)
        if execution.get('resume_digest'):
            lines.append('想从保存的位置接着做，可以说“继续刚才的优化”。')
    elif execution.get('state') in ('waiting', 'failed', 'interrupted') and (notice := budget_notice(execution.get('error'))):
        lines.append(notice)
    if (budget := detail.get('dispatch_budget')) and budget.get('total_limit') is not None:
        left = max(0, budget['total_limit'] - budget['used'])
        lines.append(f"修订共可调用 {budget['total_limit']} 次，已用 {budget['used']} 次，剩余 {left} 次。对照和当日额度另计。")
    lines.extend(comparison_text(detail))
    if len(_text_samples(detail)) == 1:
        lines.append('想看两份实际回复，可以说“看看新旧样稿”。')
    lines.extend(revision_usage_text(detail.get('usage', {})))
    note = detail.get('reflection')
    if not note and execution.get('state') in ('queued', 'running', 'planned', 'revoked'):
        return '\n'.join(lines)
    if not note:
        return '\n'.join(lines) + '\n这次没有保存修改说明，无法从记录确认修改原因。'
    for key, label in [('problem', '发现的问题'), ('change', '计划怎么改'), ('scope', '适用范围'),
                       ('evidence', '依据'), ('hypothesis', '推测原因'), ('benefit', '预期效果'),
                       ('risk', '可能影响'), ('check', '验证方法')]:
        lines.append(f'  {label}  {note[key]}')
    if not detail.get('comparisons'):
        lines.append('还没有实际任务的对照记录。')
        if verdict == 'pass' and detail.get('status') == 'reviewed' and detail.get('replay_adjacent_cases'):
            lines.append('已锁定独立材料，可以说“开始盲评”。' if detail.get('holdouts') else
                         '想看看改动有没有用，可以说“对比一下新旧做法”。')
    elif not detail.get('comparison_assessments'):
        lines.append(f"已有 {len(detail['comparisons'])} 次对照记录，具体效果需核对对照结果。")
    return '\n'.join(lines)


def experience_group(entry):
    state = entry['version']['state']
    if state == 'active':
        return '正在使用'
    if state in ('rolled_back', 'replaced', 'unbound'):
        return '已停止使用'
    if entry['superseded'] or entry.get('review') == 'revise':
        return '已被新要求替代或退回'
    if state == 'trial' and entry['version'].get('completed_tasks'):
        return '只试用过'
    return '尚未启用'


def experience_text(entries):
    if not entries:
        return '这个项目还没有可查看的技能修订经验。'
    groups = ('正在使用', '只试用过', '尚未启用', '已停止使用', '已被新要求替代或退回')
    entries = sorted(entries, key=lambda entry: groups.index(experience_group(entry)))
    lines = ['本项目的技能修订经验']
    last = None
    for entry in entries:
        group = experience_group(entry)
        if group != last:
            lines.append(group)
            last = group
        status = version_notice(entry['version'])
        if entry['superseded']:
            status += ' · 已有更新的要求'
        if entry.get('review') == 'revise':
            status += ' · 独立审查要求修改'
        lines.append(f"技能修订 #{entry['revision']} · {status}")
        if reasons := entry.get('recheck'):
            lines.append('  仅供参考 · ' + '、'.join(reasons) + '。再次使用前请重新验证。')
        elif 'recheck' in entry:
            lines.append('  原模型配置、技能版本记录和验收规则仍匹配。')
        note = entry.get('reflection')
        if note:
            lines.extend([f"  做法  {note['change']}", f"  适用范围  {note['scope']}", f"  留意  {note['risk']}"])
        for old in entry['previous']:
            reason = ('独审退回' if old['verdict'] == 'revise' else '替代方案比较前的合格版本' if old.get('alternative') else '试验后退回')
            lines.append(f"  第 {old['attempt']} 轮{reason}  " + old.get('reflection', {}).get('change', '未记录改法'))
        if entry['evaluation']:
            result = '已完成' if entry['evaluation_status'] == 'succeeded' else '未完成'
            lines.append(f"  对照 #{entry['evaluation']} {result}，效果请查看评测记录。")
        elif not entry['published_at']:
            lines.append('  尚无对照结果。')
    lines.append(f"想看具体依据，可以说“查看技能修订{entries[0]['revision']}”。")
    return '\n'.join(lines)


def show_rsi_panel(composer, call_api, *, repairs=None, project=None):
    from .status_panel import show_status_panel
    from urllib.error import HTTPError

    from urllib.parse import urlencode
    week = call_api('/rsi/week?' + urlencode({'project_key':project})) if project else None
    recent = call_api(progress_path(project))
    pending = call_api(progress_path(project, pending=True))
    records = {item['id']: item for item in recent['items'] + pending['items']}
    viewed = []

    def page(tab):
        if tab == 0:
            summary = recent.get('overview')
            rows = []
            if summary:
                enabled = summary['preauthorized']
                rows = [(None, '格式调整预授权', f'{enabled} 项已开启' if enabled else '未开启'),
                        (None, '运行情况', f"{summary['running']} 项处理中，{summary['queued']} 项排队"),
                        (None, '正在验证', f"{summary['validating']} 项对照"),
                        (None, '近七天发布', f"{summary['active_recent']} 个个人技能版本仍在用")]
            return [(None, '本项目与本机流程' if project else '本机记录', f"{recent['total']} 条"), *rows,
                    (None, '等你确认', f"{pending['total']} 条"),
                    *([(None, '本项目本周', f"{week['total']} 条反馈，{week['repeats']} 组跨任务重复，发布 {week['releases']} 个版本")] if week else []),
                    (None, '查看方法', '左右切页，选中一项按回车查看原因和进度。'),
                    (None, '统计范围', '技能和对照按当前项目显示，流程修复和审核历史按本机显示。' if project else '各类记录分别按新到旧排列。审查通过后仍需核对是否已启用。')]
        if tab == 3:
            return [(None, line, None) for line in quality_text(call_api('/rsi/quality')).splitlines()]
        data = pending if tab == 2 else recent
        if not data['total']:
            return [(None, progress_text(data, tab == 2, project=project), None)]
        rows = [(item['id'], f"{item['label']} #{item['id'].split(':')[1]}", item['message']) for item in data['items']]
        if len(rows) < data['total']:
            rows.append((None, f"显示各类最近记录，共展示 {len(rows)} / {data['total']} 条。", None))
        return rows

    def detail(key):
        item = records[key]
        viewed.clear()
        if repairs is not None:
            repairs.clear()
        kind, number = key.split(':')
        if kind == 'repair' and item['label'] == '任务执行流程':
            lines = repair_text(call_api('/repairs/' + number)).splitlines()
            if repairs is not None:
                repairs.append(number)
            return [(None, line, None) for line in lines]
        if kind == 'package':
            try:
                lines = explanation_text(call_api('/skill-library/revisions/' + number)).splitlines()
            except HTTPError as error:
                if error.code != 409:
                    raise
                return [(None, '请切换到这项修订所属的项目再查看。', None)]
            viewed[:] = [number]
            return [(None, '进度', item['message'])] + [(None, line, None) for line in lines]
        return [(None, item['label'], '#' + number), (None, '进度', item['message'])]

    show_status_panel(composer, page, tabs=('概览', '近期改进', '待确认', '审核历史'), heading='自我优化', detail=detail)
    return viewed


def plan_request(text, viewed):
    if not viewed:
        return None
    if re.fullmatch(r'(?:请|帮我|我想)?(?:看|看看|查看|看一下|对比)(?:一下)?(?:两份|新旧|前后|修改前后|改前改后|优化前后)的?(?:样稿|原文|实际输出|回答|回复|结果)',
                    re.sub(r'[\s，,]', '', text).rstrip('。！!？?')):
        return 'outputs', None
    if re.fullmatch(r'(?:请|帮我)?(?:先)?(?:用(?:原任务|原题)(?:和|跟)(?:类似|相近)的?任务(?:试试|试一下|跑一遍)|'
                    r'(?:对比|比较|对照)(?:一下)?(?:新旧|两种)(?:做法|方法|方案)|(?:开始|试试|跑一次)样稿对照)吧?',
                    re.sub(r'[\s，,]', '', text).rstrip('。！!')):
        return 'sample', None
    if re.fullmatch(r'(?:请|帮我)?(?:保存|记住|采用|加上|同步|更新)(?:这些|这几条|新的|以上|这次的)?验收(?:条目|要求|规则|标准)[。！!]*', text.strip()):
        return 'checks', None
    if re.fullmatch(r'先看看怎么(?:验收|验证)[，,]?先别生成方案[。！!]*', text.strip()):
        return 'plan', None
    if re.fullmatch(r'(?:请|麻烦你)?(?:帮我)?(?:先|只|先只)?(?:做|出|给我|制定|生成|准备|列)(?:一份|一个|个|份|一下)?'
                    r'(?:验证|检查|验收)(?:计划|方案)(?:暂时|现在|先)?(?:(?:别|不要|不用)(?:改|修改|生成草稿|生成改法))?吧?',
                    re.sub(r'[\s，,]', '', text).rstrip('。！!')):
        return 'plan', None


def policy_request(text, viewed):
    if not viewed:
        return None
    text = re.sub(r'[\s，,]', '', text).rstrip('。！!')
    if re.fullmatch(r'(?:这个技能|它)?(?:以后|现在)?(?:会自动改吗|会自己改吗|会自动生效吗|能自动更新吗|改之前会问我吗|会自动换版本吗)[?？]?', text):
        return 'policy', None
    if re.fullmatch(r'(?:请|帮我)?(?:这个技能)?(?:以后|现在|先)?(?:仅记录建议|只记建议|只记录建议|只保存建议|关闭自动优化|关闭这个技能的自动优化|别再自动优化了)(?:吧)?', text):
        return 'record', None
    if re.fullmatch(r'(?:这个技能)?(?:以后)?(?:改之前先问我|改动前先问我|别再自动改了|不要自动改|每次都先问我|关闭自动更新)(?:吧)?', text):
        return 'ask', None
    if re.fullmatch(r'(?:这个技能)?(?:以后)?(?:格式|排版|格式和排版)(?:调整|修改|改动)?(?:可以自动改|你自己改|不用再问我|可以自动生效)(?:吧)?', text):
        return 'auto', None
    return None


def _record_suggestions(project, name, route, policy, call_api, choose):
    from http.client import IncompleteRead
    from json import JSONDecodeError
    from urllib.parse import urlencode
    from urllib.error import URLError

    def targets():
        rows = call_api('/rsi/targets?' + urlencode({'project_key': project, 'action': 'stop'}))
        return [(row['id'], row['epoch']) for row in rows if row['skill_id'] == policy['skill_id']]

    pending = targets()
    if not pending and not policy['enabled']:
        return name + '。自动发布已关闭，没有待暂停的修订。新建议只会记录，验证需要另行授权。'
    details = [name, '关闭自动发布，保留当前版本。之后记录新建议时不会自动启动验证。']
    if pending:
        details.extend(['暂停技能修订 ' + '、'.join(f'#{number}' for number, _ in pending),
                        '已发出的模型请求仍可能计费。再次验证需要重新授权。'])
    if choose('以后只记录建议？', ['保持现状', '只记录建议'], details=tuple(details)) != 1:
        return '已保留原设置。'
    if targets() != pending:
        return '待暂停的修订已变化，请重新查看后再决定。没有更改。'
    updated = call_api(route, method='PUT', body={'project_key': project, 'enabled': False,
                                                  'expected_revision': policy['revision']})
    if updated['enabled']:
        return '没有确认自动发布已关闭，请重新核对设置。'
    for number, epoch in pending:
        try:
            result = call_api(f'/skill-library/revisions/{number}/revoke?expected_epoch={epoch}', method='POST')
        except (URLError, OSError, IncompleteRead, JSONDecodeError):
            result = {}
        if (result.get('execution') or {}).get('state') != 'revoked':
            return f'已关闭自动发布。未能确认修订 #{number} 已暂停，请核对这项及后续修订。'
    if targets():
        return '已关闭自动发布。还有其他已获授权的修订，请重新查看。'
    return name + '。已关闭自动发布。' + (f'已暂停 {len(pending)} 项修订。' if pending else '') + '新建议只会记录，验证需要另行授权。'


def manage_policy(action, project, info, call_api, choose):
    from urllib.parse import quote, urlencode
    from .terminal import TERMINAL_CONTROLS

    base = '/skill-library/' + quote(info['parent'], safe='')
    skill = call_api(base)
    if skill['category'] != 'personal':
        return '这项设置只适用于个人技能。当前没有更改。'
    route = base + '/auto-revision-policy'
    policy = call_api(route + '?' + urlencode({'project_key':project}))
    if (policy['skill_id'] != skill['skill_id'] or policy['project_digest'] != info['project_digest']
            or policy['scope'] != 'presentation_only'):
        return '技能或项目设置已变化，请重新查看修订。当前没有更改。'
    name = ' '.join(f"项目 {project} · 技能 {skill['alias']}".translate(TERMINAL_CONTROLS).split())
    if action == 'record':
        return _record_suggestions(project, name, route, policy, call_api, choose)
    enabled = policy['enabled']
    current = ('仅呈现方式的调整通过规定检查后，可以自动生效。' if enabled else
               '没有允许自动发布呈现调整。即使检查通过，也会保留当前版本。')
    if action == 'policy' or enabled == (action == 'auto'):
        return name + '\n' + current + '这项设置不影响模型调用、程序修改和工具权限。'
    allow = action == 'auto'
    title = '允许通过检查的格式调整自动生效？' if allow else '关闭这个技能的自动发布？'
    label = '允许自动生效' if allow else '关闭自动发布'
    if choose(title, ['保持现状', label], details=(name, current,
              '只对本项目的这个个人技能生效，后续版本也沿用。',
              '不会暂停已授权的修订，也不会回退已发布版本。想同时暂停，可以说“只记建议”。')) != 1:
        return '已保留原设置。'
    updated = call_api(route, method='PUT', body={'project_key':project, 'enabled':allow,
                                                 'expected_revision':policy['revision']})
    if updated['enabled'] != allow:
        return '暂时无法确认设置，请重新查看。'
    return name + ('\n已允许通过检查的呈现调整自动生效。' if allow else '\n已关闭自动发布。当前版本保持不变。')


def start_comparison(number, project, info, scope, call_api, choose, *, sample):
    from urllib.parse import urlencode
    from .terminal import TERMINAL_CONTROLS

    if sample:
        if info.get('holdouts'):
            return '已锁定独立材料。请说“开始盲评”核对范围，本次没有启动。'
        if info.get('comparisons'):
            return f'已有对照记录，没有重复提交。可以说“查看技能修订{number}”。'
        if not info.get('replay_adjacent_cases'):
            return ('本轮没有提前锁定相近任务，下轮请在生成草稿前补充。' if info.get('candidate_started') else
                    '请先制定验证计划，再说“补一份类似的任务”。')
    elif (info.get('presentation_only') or info.get('comparisons') or not info.get('holdouts')
            or not info.get('replay_adjacent_cases') or info['status'] in ('published', 'no_change_required')):
        return holdout_answer(info)
    if info['status'] != 'reviewed' or (info.get('review') or {}).get('verdict') != 'pass':
        return '当前方案还未通过独立审核。请先查看修订进度。没有启动评测。'
    path = f'/skill-library/revisions/{number}/' + ('sample-comparison' if sample else 'blind-comparison')
    preview = call_api(path + '?' + urlencode({'project_key': project}))
    if preview['project_digest'] != info['project_digest'] or preview['task_id'] != info['task_id']:
        return '项目或来源任务已变化。请重新查看这项修订。'
    details = (scope, f"原任务 1 份、相近任务 {preview['adjacent']} 份、独立任务 {preview['independent']} 份。",
               f"使用 {preview['model']}，发送已锁定的任务、材料、技能和评分要求。".translate(TERMINAL_CONTROLS),
               f"本轮对照最多再调用 {preview['remaining']} 次，今天的共享额度还剩 {preview['daily_left']} 次。",
               '新旧方法分别作答并审核。额度不足时暂停，已确定无法通过时提前结束。',
               '评测不会自动发布。请确认这些材料可交给上面的模型处理。')
    label = '样稿对照' if sample else '盲评'
    if sample:
        details += ('这次只比较结果，不自动返修，不计入正式盲评。',)
    title = '样稿对照' if sample else '正式盲评'
    if choose(f'开始技能修订 #{number} 的{title}？', ['暂不开始', f'确认材料可共享，开始{label}'], details=details) != 1:
        return f'没有启动{label}，已锁定的材料保持不变。'
    result = call_api(path, method='POST', body={'project_key': project, 'allow_model_evaluation': True,
                                                'confirmation': preview['confirmation']})
    return f"已提交{label} #{result['evaluation_id']}。可以说“查看技能修订{number}”核对进度。"


def manage_revision(request, project, viewed, call_api, choose):
    from hashlib import sha256
    from urllib.parse import urlencode
    from .terminal import TERMINAL_CONTROLS

    action, number = request
    if action == 'checks' and len(viewed) != 1:
        return '请先查看一项技能修订，再保存验收要求。'
    if action == 'score':
        return '请在电脑的项目对话里查看一项技能修订，再说“给盲评打分”。'
    if action == 'outputs' and (not project or len(viewed) != 1):
        return '请先在对应项目查看一项技能修订，再说“看看新旧样稿”。'
    if not project and action == 'blind':
        return '请先打开修订所属项目，查看一项技能修订，再说“开始盲评”。'
    if not project:
        return '请先打开想调整的项目，再告诉我要暂停或撤销哪次技能优化。当前没有更改。'
    if not number and len(viewed) == 1:
        number = viewed[0]
    if action == 'blind' and not number:
        return '请先查看一项技能修订，再说“开始盲评”。'
    if action in ('policy', 'ask', 'auto', 'record') and not number:
        return '有多项修订，请先查看其中一项，再确认这个技能的设置。'
    if not number and action == 'sample':
        return '请先查看一项技能修订，再说“对比一下新旧做法”。'
    if not number and action == 'generate':
        return '请先查看一项已有验证计划的技能修订，再说“按这个计划生成方案”。'
    if not number and action == 'plan':
        return '请先查看一项技能修订，再说“只做验证计划”。'
    if not number and action == 'resume':
        return '请先查看一项中断的技能修订，再说“继续刚才的优化”。'
    if not number and action == 'combine':
        return '请先查看一项技能修订，再告诉我要合并哪两种做法。'
    if not number and action in ('tokens', 'time'):
        return '请先查看想比较的技能修订，再告诉我希望更快还是更省用量。'
    if not number:
        choices = call_api('/rsi/targets?' + urlencode({'project_key': project, 'action': action}))
        if not choices:
            if action == 'verify':
                return '当前项目没有尚未启动的技能建议。可以先问“你最近优化了什么？”'
            return ('当前项目没有可暂停的技能修订。已生效的版本可以说“撤销上次优化”。' if action == 'stop'
                    else '当前项目没有正在使用的技能改进版本。想停止正在进行的修订，可以说“暂停这次优化”。')
        labels = [f"技能修订 #{entry['id']} · 来源任务 #{entry['task']} · {entry['name']}".translate(TERMINAL_CONTROLS)
                  for entry in choices]
        if len(choices) > 1:
            index = choose('想调整哪一次技能改进？', ['保持现状'] + labels)
            if not index:
                return '没有更改。'
            number = str(choices[index-1]['id'])
        else:
            number = str(choices[0]['id'])
    path = '/skill-library/revisions/' + number
    info = call_api(path)
    if info['project_digest'] != sha256(project.encode()).hexdigest():
        return '这次修订属于另一个项目。请先切换项目，当前没有更改。'
    if info['status'] == 'superseded':
        return '这次修订已被新的反馈接替。请查看最新进度。'
    if action == 'outputs':
        from .blind_scoring import _clean
        if info.get('holdouts'):
            return '正式盲评只展示匿名结果。可以说“给盲评打分”，核对后也可以退出。'
        if notice := info.get('rules_notice') or info.get('practice_notice'):
            return notice
        matches = _text_samples(info)
        if len(matches) != 1:
            return f'还没有可核实的当前样稿。可以说“查看技能修订{number}”核对进度。'
        result = call_api(path + '/sample-outputs/' + matches[0] + '?' + urlencode({'project_key': project}))
        lines = [f"样稿对照 #{matches[0]} · 仅查看，不会切换版本。"]
        for index, pair in enumerate(result['pairs']):
            lines.append(f'相近任务 {index}' if index else '原任务')
            for side, label in [('baseline', '原方法'), ('candidate', '新方法')]:
                lines.append(label + '  ' + _clean(pair[side]).replace('\n', '\n        '))
        return '\n'.join(lines)
    if action in ('plan', 'verify', 'generate', 'resume', 'blind', 'sample'):
        if notice := info.get('rules_notice') or info.get('practice_notice'):
            return notice
    if action in ('policy', 'ask', 'auto', 'record'):
        return manage_policy(action, project, info, call_api, choose)
    scope = f"项目 {project} · 来源任务 #{info['task_id']}".translate(TERMINAL_CONTROLS)
    if action == 'checks':
        if info.get('checks_saved'):
            return '已保存，没有重复添加。'
        if not info.get('checks_confirmation'):
            return info.get('rules_notice') or info.get('practice_notice') or '还没有通过独立审查的新条目。'
        details = [scope, *('• ' + line.translate(TERMINAL_CONTROLS) for line in info['suggested_checks']),
                   '只用于这个项目后续同一套标准下的技能改进。原规则文件和本次评分保持不变。']
        if choose('把这些要求加入下一版验收规则？', ['暂不保存', '确认保存'], details=details) != 1:
            return '已取消，没有更改验收规则。'
        call_api(path + '/project-checks', method='POST', body=dict(project_key=project, confirm=True,
                 confirmation=info['checks_confirmation']))
        return '已保存。下次改进这项技能时，会在这个项目里一并检查。'
    if action in ('blind', 'sample'):
        return start_comparison(number, project, info, scope, call_api, choose, sample=action == 'sample')
    if action == 'resume' and (info.get('execution') or {}).get('state') == 'revoked' and info['execution'].get('generation_digest'):
        action = 'generate'
    if action == 'resume':
        control = info.get('execution') or {}
        if not control.get('resume_digest') or not info.get('revision_model'):
            return (control.get('interruption_notice') or '没有可以从中断处继续的记录。') + '本次没有重新启动。'
        budget = info['dispatch_budget']
        remaining = budget['total_limit'] - budget['used']
        operation = '只继续制定方案' if control['plan_only'] else '继续生成和审核草稿'
        if choose('从上次中断的位置继续？', ['保持暂停', operation], details=(scope,
                  control['interruption_notice'],
                  f"沿用 {info['revision_model']}，最多再调用 {remaining} 次。".translate(TERMINAL_CONTROLS),
                  '按原范围发送任务材料、技能和反馈，不增加额度，不发布。')) != 1:
            return '已保持暂停。'
        result = call_api(path + '/run', method='POST', body={'allow_model_revision': True,
                          'call_limit': control['call_limit'], 'plan_only': bool(control['plan_only']),
                          'resume_digest': control['resume_digest']})
        return f'已提交继续请求。可以说“查看技能修订{number}”。' if result.get('execution') else '请核对修订进度。'
    if action in ('tokens', 'time', 'combine'):
        execution = info.get('execution') or {}
        if execution.get('state') in ('queued', 'running'):
            progress = '正在调整做法' if execution['state'] == 'running' else '已经排队等待调整'
            return f'这项改进{progress}，无需重复提交。稍后可以说“查看技能修订{number}”。'
        if notice := execution.get('interruption_notice'):
            return notice + f'可以说“查看技能修订{number}”。'
        evaluations = [key for key, value in info.get('comparison_assessments', {}).items()
                       if value.get('current_candidate') and value.get('verified_review')]
        if len(evaluations) != 1 or info.get('published'):
            return '请先核对尚未发布的方案，完成原任务和相近任务的对照。'
        body = {'evaluation': int(evaluations[0]), 'objective': action}
        preview = call_api(path + '/alternative', method='POST', body=body)
        goal = '更快' if action == 'time' else '更省用量'
        title = '结合前两轮的优点，重新验证第三种做法？' if action == 'combine' else f'再试一个{goal}的方案？'
        reasons = (preview['combination_reason'],) if preview.get('combination_reason') else ()
        if choose(title, ['保留现有方案', '试用另一种做法'], details=(scope, *reasons,
                  f"沿用 {preview['model']} 和原任务材料、技能、反馈及样稿，重新独立审查和对照。".translate(TERMINAL_CONTROLS),
                  f"修订最多再调用 {preview['revision_left']} 次，对照最多 {preview['comparison_left']} 次。",
                  '原方案会存入历史记录。本次试验不会自动切换项目版本。')) != 1:
            return '已保留现有方案，没有启动试验。'
        result = call_api(path + '/alternative', method='POST', body={**body, 'confirmation': preview['confirmation']})
        if result.get('state') == 'queued':
            return f'已安排试验。稍后可以说“查看技能修订{number}”。'
        return '请先核对修订进度，避免重复提交。'
    if action in ('verify', 'plan', 'generate'):
        planning = action == 'plan'
        generating = action == 'generate'
        if planning and info.get('validation_plan'):
            return '这项修订已有验证计划，没有重复调用模型。请查看技能修订' + number + '。'
        if notice := (info.get('execution') or {}).get('interruption_notice'):
            return notice + f'可以说“查看技能修订{number}”。'
        execution = info.get('execution') or {}
        if generating and not info.get('validation_plan'):
            return '还没有验证计划。请先说“只做验证计划”。'
        if generating and not execution.get('generation_digest'):
            if execution.get('state') == 'planned' and (info.get('candidate_readiness') or {}).get('reason'):
                return info['candidate_readiness']['notice'].translate(TERMINAL_CONTROLS)
            return '这项建议已有处理记录或额度不足。请重新查看技能修订' + number + '，本次没有重复启动。'
        if (execution and not generating) or info.get('published') or info.get('candidate_digest'):
            return '这项建议已有处理记录。请先查看技能修订' + number + '，本次没有重复启动。'
        budget = info['dispatch_budget']
        limit = budget['base_limit'] or 6
        remaining = (budget['total_limit'] or limit) - budget['used']
        if remaining <= 0 or not info.get('revision_model'):
            return '没有可用额度或原任务缺少模型记录。尚未启动修订。'
        feedback = ' '.join(info['feedback_history'][-1].translate(TERMINAL_CONTROLS).split())
        model = info['revision_model'].translate(TERMINAL_CONTROLS)
        title = (f'只为技能修订 #{number} 制定验证计划？' if planning else
                 f'按已保存计划生成技能修订 #{number} 的方案？' if generating else
                 f'验证技能修订 #{number} 的建议？')
        operation = '只制定验证计划' if planning else '按计划生成方案并独立审查' if generating else '生成方案并独立审查'
        details = [scope, '要求 · ' + feedback, f'原任务模型 {model}，本轮剩余上限 {remaining} 次。',
                   '将发送关联任务材料、历史反馈、技能包与验收要求。']
        if not generating and not info.get('presentation_only') and not info.get('holdouts') and not info.get('holdout_window_closed'):
            details.append('如需正式盲评，请先退出并说“检查独立验证材料”。开始规划后本轮不能补交。')
        details.append('只制定检查标准，不生成草稿、不评测、不发布。' if planning else
                       '按已保存计划生成并独立审查草稿，不启用新版本。' if generating else
                       '只生成和审查草稿，不运行实际任务对照，不启用新版本。')
        paused = generating and execution.get('state') == 'revoked'
        if paused:
            from .blind_scoring import _clean
            details.extend('检查要求 · ' + ' '.join(_clean(case['condition']).split())
                           for case in info['validation_plan']['validation_cases'])
        if choose(title, ['保持暂停' if paused else '只保留建议', operation], details=tuple(details)) != 1:
            if paused:
                return '已保持暂停。'
            return '已保留建议，未启动修订。'
        body = {'allow_model_revision': True, 'call_limit': limit}
        if planning:
            body.update(plan_only=True, first_run_only=True)
        elif not generating:
            body['first_run_only'] = True
        else:
            body.update(plan_only=False, resume_digest=execution['generation_digest'])
        result = call_api(path + '/run', method='POST', body=body)
        if (result.get('execution') or {}).get('state') in ('queued', 'running'):
            return f'技能修订 #{number} 已安排。可以继续聊天，稍后问“查看技能修订{number}”。'
        return f'请查看技能修订{number} 核对当前进度。'
    if action == 'stop':
        control = info['execution'] or {}
        if info['published']:
            return '这次改进已发布。想恢复之前的版本，可以说“撤销技能修订' + number + '”。'
        if not control.get('authorized') or control['state'] not in ('running', 'queued', 'reviewed', 'planned', 'waiting'):
            return '这次修订目前没有可撤回的执行授权。'
        if choose(f'暂停技能修订 #{number}？', ['保持现状', '暂停这次修订'], details=(scope,
                  '将撤回这次执行授权，并请求停止关联对照。已发出的请求仍可能计费。',
                  '保留已保存的进度，不改变正在使用的版本。继续时需重新授权。')) != 1:
            return '没有更改。'
        result = call_api(f"{path}/revoke?expected_epoch={control['epoch']}", method='POST')
        if (result.get('execution') or {}).get('state') == 'revoked':
            return '已暂停这次修订，保留了已保存的进度。当前使用的版本没有变化。'
        return '未能确认是否暂停，请重新查看进度。'
    release = info['publication']
    if not release:
        return '这次修订还没发布，无需回退。想暂停它，可以说“暂停技能修订' + number + '”。'
    if info['version_state']['state'] != 'active':
        return '项目目前没有使用这个版本，没有更改。'
    if choose(f'撤销技能修订 #{number}？', ['保留现在的方式', '恢复之前的版本'], details=(scope,
              '只影响这个项目之后使用该技能的任务。已生成的文件和已经执行的操作不会撤销。')) != 1:
        return '没有更改。'
    result = call_api('/installed-skill-bindings/rollback', method='POST', body={
        'project_key': project, 'version': release['previous_version'], 'expected_version': release['version']})
    if result.get('changed') and result['version'] == release['previous_version']:
        return '已恢复之前的技能版本。之后这个项目使用该技能时会采用原来的方法。'
    return '没有更改，请重新查看项目当前使用的版本。'


_REPAIR_QUESTION = (
    r'(?:已经|到底|现在)?(?:恢复了吗|回退了吗|撤销了吗|修好了吗|修复了吗|解决了吗|修好了没|验证通过了吗|'
    r'还有问题吗|有没有修好|改好了吗|怎么验证的|结果稳定吗|每次结果都一样吗|怎么样了)'
)


def repair_followup(text, previous, choose):
    if not previous or not re.fullmatch(
            r'(?:那|所以)?(?:刚才|刚刚|上次)?(?:这个问题|那个问题|的问题|这次故障|这个故障|这个流程|流程修复)?'
            + _REPAIR_QUESTION, re.sub(r'[\s，,]', '', text).rstrip('？?。！!')):
        return None
    if len(previous) == 1:
        return previous[0]
    selected = choose('想查看哪次流程修复？', ['返回'] + [f'流程修复 #{n}' for n in previous])
    return previous[selected - 1] if selected else ''


_REPAIR_PAIR = r'流程修复#?([1-9]\d{0,17})(?:和|跟|与|、)(?:流程修复)?#?([1-9]\d{0,17})'
_RECENT_PAIR = r'(?:这|那)?两(?:项|个|种)(?:流程修复|修复|方案|改动)?'
_PAIR_TEST = (r'(?:合起来|放在?一起|一起|组合起来|合并后?|合并起来)'
              r'(?:试一下|试试|试一试|验证(?:一下)?|测试(?:一下)?|测一下|跑一遍|跑一次|看看效果)')


def composition_trial(text, viewed):
    request = re.sub(r'[\s，,]', '', text).rstrip('。！!')
    prefix = r'(?:那就|那)?(?:请)?(?:帮我)?'
    explicit = re.fullmatch(prefix + r'(?:把|让)?' + _REPAIR_PAIR + _PAIR_TEST + '吧?', request)
    if explicit:
        return explicit.groups()
    if len(viewed) == 2 and re.fullmatch(prefix + r'(?:(?:把|让)?' + _RECENT_PAIR + ')?' + _PAIR_TEST + '吧?', request):
        return tuple(viewed)


def composition_query(text, viewed):
    question = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    ask = r'(?:可以|能不能|能|可不可以)(?:一起用|合并|一起试|组合|' + _PAIR_TEST + r')吗?'
    match = re.fullmatch(_REPAIR_PAIR + ask, question)
    if match:
        return match.groups()
    if len(viewed) == 2 and re.fullmatch(_RECENT_PAIR + ask, question):
        return tuple(viewed)


def repair_query(text):
    match = re.fullmatch(
        r'请?(?:帮我)?(?:查看|看看|查询|看一下)?(?:任务执行流程|流程修复)\s*#?\s*([1-9][0-9]{0,18})'
        rf'\s*(?:的进度|的验证结果|[，,]?\s*{_REPAIR_QUESTION})?[。？?！!]*', text.strip())
    return match[1] if match and int(match[1]) < 2**63 else None


def repair_text(detail, *, question=""):
    from ...rsi.experiments import harness_progress, probe, replay_history
    from .terminal import TERMINAL_CONTROLS

    if detail['kind'] != 'runtime_harness':
        return '这个编号对应的是其他改进，请在自我优化记录中查看。'
    trigger = detail['trigger']
    evidence = trigger.get('evidence') or {}
    attempts = evidence.get('attempt_ids') or []
    count = sum(len(evidence.get(key) or []) for key in ('model_call_ids', 'tool_call_ids', 'event_ids'))
    history = detail['history']
    progress = harness_progress(detail['status'], history, False)
    lines = [f"流程修复 #{detail['id']} · 来源任务 #{trigger['task_id']}",
             progress[1] if progress else '暂无最终结论。',
             f"原任务执行记录 #{attempts[-1]}" if attempts else '未记录原任务执行编号。',
             f'另有 {count} 条模型、工具和事件记录可供核对。']
    combined = next((item for item in reversed(history) if item.get('stage') == 'composition_replay'), None)
    if combined:
        first, second = combined['parents']
        lines.append(f"上次一起测试 #{first} 和 #{second} · {combined['notice']}")
    stability = re.search(r'(结果稳定吗|每次结果都一样吗)[？?。！!\s]*$', question)
    if stability:
        lines.insert(1, replay_history(history, explain=True))
    start = max((i for i, row in enumerate(history) if row.get('stage') == 'proposal'), default=len(history))
    latest = {row['stage']: row for row in history[start:] if 'stage' in row}
    proposals = latest.get('proposal', {}).get('history') or []
    plan = next((row['candidate'] for row in reversed(proposals) if row.get('candidate')), {})
    check = latest.get('verification', {}).get('verdict')
    lines.append('结构检查 · ' + {'pass': '通过，仅确认方案符合检查要求。', 'fail': '未通过。'}.get(check, '暂无结果。'))
    if replay := latest.get('isolated_replay'):
        if not stability and (note := replay_history(history)):
            lines.append('重复验证 · ' + note)
        if detail['status'] != 'needs_review':
            lines.append('隔离测试 · ' + probe(replay)[1].removesuffix('实际任务仍需复验。'))
            lines.append('说明 · 这是副本中的受控检查，不等于线上任务已经恢复。')
    elif plan:
        lines.append('没有隔离测试结果，无法确认原问题已解决。')
    if finished := latest.get('cli_replay_finished'):
        label = '回退前的任务复验' if detail['status'] == 'rolled_back' else '实际任务'
        lines.append(label + ' · ' + ('执行完成，交付质量需另行核对。' if finished.get('task_status') == 'completed' else '未正常完成。'))
    if plan and not plan.get('target'):
        lines.append('目前只有排查建议，没有修改程序。建议先在本机核对具体报错和出错位置。')
    if plan:
        lines.append('以下是模型的分析和建议，仍需证据验证。')
        lines.append('请先核对已有记录。若任务可能已发送消息或改动文件，请勿直接重跑。')
        for field, label in [('hypothesis', '可能原因'), ('summary', '建议'), ('expected_effect', '预期变化'),
                             ('falsifier', '什么情况说明猜错了'), ('risk', '风险')]:
            if value := plan.get(field):
                lines.append(label + ' · ' + ' '.join(value.split()))
        for step in plan.get('verification', []):
            lines.append('建议检查 · ' + ' '.join(step.split()))
    return '\n'.join(lines).translate(TERMINAL_CONTROLS)


def ask_feedback(ask, read=input):
    choices = [
        ('表达格式和语气', '沿用刚才的格式、语气和信息组织方式'),
        ('处理步骤和核对方式', '沿用刚才的处理顺序和核对方法'),
        ('判断标准', '沿用刚才判断哪些信息可信、哪些还需确认的方法'),
    ]
    title = '想把哪种做法留给同类任务？'
    if ask:
        answer = ask(title, choices)
        if answer is None:
            return None
        index, custom = answer
    else:
        print(title)
        for number, (label, _) in enumerate(choices, 1):
            print(f'{number}. {label}')
        custom = read('具体想保留什么做法？输入编号或直接写要求，回车取消 > ').strip()
        index = len(choices)
        if custom.isdecimal():
            if custom not in ('1', '2', '3'):
                return None
            index, custom = int(custom) - 1, ''
    custom = custom.strip()
    if custom.startswith('/'):
        return None
    if index == len(choices):
        return custom or None
    return '以后处理同类任务时，' + choices[index][1] + '。' + (' 补充要求：' + custom if custom else '')


def trial_request(text):
    match = re.fullmatch(r'(?:请|麻烦你)?(?:帮我)?(?:先|再)?(?:用|拿|按|试试|试用|试一下)\s*第\s*([一二三123])\s*'
                         r'(?:种|个|轮|版)(?:的)?(?:方案|做法|方法)?(?:来)?(?:试试看|试一下|试一次|试试|试用一次|试用|试)?'
                         r'(?:吧)?(?:\s*[：:，,\n]\s*(.*))?', text.strip(), re.S)
    if match:
        return '一二三123'.index(match[1]) % 3 + 1, (match[2] or '').strip()


def try_round(request, project, viewed, call_api, choose):
    from .terminal import TERMINAL_CONTROLS
    attempt, prompt = request
    if not project or len(viewed) != 1:
        print('请在原项目里先查看一项技能修订，再选择想试的方案。')
        return
    if not prompt or prompt.startswith('/'):
        print(f'请带上新材料，例如“用第{attempt}种试一下：帮我整理这段文字……”')
        return
    path = f'/skill-library/revisions/{viewed[0]}/try-once'
    body = {'attempt': attempt, 'project_key': project, 'prompt': prompt}
    preview = call_api(path, method='POST', body=body)
    details = (f'项目 {project} · 技能修订 #{viewed[0]}', preview['change'],
               f"用 {preview['model']} 处理新文字，最多调用一次，不使用工具。",
               '会新开一次试用，不会发布或改变项目默认版本。')
    if choose(f'用第 {attempt} 轮方案试一次？', ['暂不试用', '只试这一次'],
              details=tuple(line.translate(TERMINAL_CONTROLS) for line in details)) != 1:
        print('已取消，没有提交试用。')
        return
    return call_api(path, method='POST', body=dict(body, confirmation=preview['confirmation']))['task_id']
