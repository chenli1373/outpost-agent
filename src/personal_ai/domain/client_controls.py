"""Approved client affordances, not commands supplied by the model."""
WECHAT_ACTIONS = {
    'status': '查看连接、当前会话和排队状态',
    'bind': '用本人微信扫码绑定',
    'sessions': '列出手机可以切换的会话',
    'main': '让微信回到主会话',
    'share': '开放当前任务会话',
    'unshare': '撤回当前任务会话的共享',
    'share-main': '共享当前电脑主会话并切换',
    'unshare-main': '撤回电脑主会话共享',
    'files': '查看待确认的文件处理申请',
    'files-approve': '核对并批准指定的文件申请',
    'files-deny': '拒绝指定的文件申请',
    'voice': '查看转写、朗读用量和回执',
    'reports': '查看当前任务的简报投递',
    'reports-on': '确认后开启定时简报推送',
    'reports-off': '停止简报推送和全文取回',
    'unbind': '解除当前微信绑定',
}

CLIENT_CONTROLS = {f'wechat.{key}': value for key, value in WECHAT_ACTIONS.items()}

# 总会话里的资料与话题不是 Runtime 任务。模型只能提议，不能自行切换、引用或修改。
CONVERSATION_ACTIONS = {
    'new': '新建空白总会话', 'current': '在新会话中接续当前工作', 'previous': '接续上一个会话',
    'choose': '选择历史会话接续，可提供查找词', 'outputs': '查看工作成果、资料及草稿版本',
    'show': '查看交接记录，可提供查找词', 'export': '导出交接记录', 'clear': '清除交接引用',
    'original': '按记录编号查看原文', 'remove': '按记录编号移除引用', 'correct': '按编号更正记录，提供更正原文',
    'reference': '按编号引用记录', 'unreference': '按编号取消引用', 'summary': '查看当前话题摘要',
    'overview': '列出会话话题', 'archives': '列出归档话题', 'inspect_item': '按标题或编号查看话题',
    'start': '建立聊天话题，提供标题，不是交办任务', 'focus': '按标题或编号切回话题',
    'hold': '搁置话题', 'wait': '话题等待条件', 'review': '话题等待验收', 'finish': '归档已完成话题',
    'cancel_item': '结束话题，不取消后台工作', 'undo_finish': '撤销最近一次话题归档',
    'dream_status': '查看空闲整理状态', 'dream_history': '查看摘要变化', 'dream_retry': '重新整理摘要',
    'dream_undo': '撤销上次整理', 'dream_on': '开启空闲整理', 'dream_off': '关闭空闲整理',
    'dream_private': '禁止学习本会话', 'dream_resume': '允许学习本会话',
}
CLIENT_CONTROLS.update({f'conversation.{key}': value for key, value in CONVERSATION_ACTIONS.items()})


def conversation_parameters(action, number, quote):
    """只接收目标编号和原文片段，不允许模型提供路径、授权或任意请求体。"""
    if action not in CONVERSATION_ACTIONS:
        raise ValueError('未知会话操作')
    if action in {'original', 'remove', 'reference', 'unreference', 'correct'}:
        if not number or bool(quote) != (action == 'correct'):
            raise ValueError('请核对记录编号和更正内容')
    elif action in {'start', 'focus', 'inspect_item'}:
        if bool(number) == bool(quote) or (action == 'start' and number) or len(quote) > 64:
            raise ValueError('请明确指定一个话题')
    elif action in {'hold', 'wait', 'review', 'finish', 'cancel_item'}:
        if number and quote:
            raise ValueError('请只指定一个话题')
    elif number or (quote and action not in {'show', 'choose'}):
        raise ValueError('会话操作参数不匹配')
    params = {'number': number} if number else {}
    if quote:
        params['query' if action == 'choose' else 'text'] = quote
    return params


WATCH_ACTIONS = {
    'list': '查看持续跟进的项目', 'report': '查看跟进简报', 'start': '新建持续项目跟进',
    'pause': '暂停跟进', 'resume': '恢复跟进', 'cancel': '停止跟进', 'close': '结案并生成最后一份简报',
    'interval': '修改跟进频率', 'alerts': '调整跟进提醒', 'correct': '更正跟进判断',
}
SCHEDULE_ACTIONS = {
    'list': '查看定时任务', 'recovery': '查看漏跑计划', 'create': '预览新定时计划或提醒，时间和内容取自本轮原文',
    'budget': '查询自动任务额度', 'limit': '设置自动任务额度，reference 填次数', 'history': '按计划编号查记录',
    'pause': '暂停指定计划', 'resume': '恢复指定计划', 'cancel': '取消指定计划', 'run': '立即运行指定计划',
    'time': '修改指定计划时间，quote 填新时间', 'text': '修改指定计划内容，quote 填新内容',
}
CLIENT_CONTROLS.update({f'watch.{key}': value for key, value in WATCH_ACTIONS.items()})
CLIENT_CONTROLS.update({f'schedule.{key}': value for key, value in SCHEDULE_ACTIONS.items()})


def validate_control(target, reference, quote):
    if target not in CLIENT_CONTROLS:
        raise ValueError('未开放的本机操作')
    group, _, action = target.partition('.')
    if group == 'conversation':
        conversation_parameters(action, reference, quote or '')
        return
    numbered = (group == 'schedule' and action not in {'list', 'recovery', 'create', 'budget'}
                or target in {'wechat.files-approve', 'wechat.files-deny'})
    if numbered != (reference is not None) or bool(quote) != (target in {'schedule.time', 'schedule.text'}):
        raise ValueError('本机操作的编号或内容不匹配')
