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

INBOX_CONTROLS = {
    'inbox.show': '查找或列出收件箱原件，不处理；讨论收件箱功能不是查找文件',
    'inbox.history': '核对收件箱材料的处理历史或结果，不重新执行',
    'inbox.hold': '只留存已收到的材料，收起提醒，不上传',
    'inbox.work': '使用收件箱原件处理本轮请求，仍须核对材料和权限',
}
CLIENT_CONTROLS.update(INBOX_CONTROLS)
CLIENT_CONTROLS.update({
    'draft.view': '查看已有稿件某版正文，quote 逐字引用版本如“第一版”',
    'draft.save': '请求另存已存在的稿件，quote 逐字引用版本',
    'draft.revise': '以指定版本为底稿修改，quote 逐字引用版本，不直接重写',
    'draft.others': '查看其余两份稿件，不附带参数',
})

# 进度查询与修订操作分开授权。微信不能查看全局记录或修改修订。
RSI_READ = {
    'all': '自我优化进度和近期学到的改进', 'pending': '等我确认的改进',
    'task': '本次任务的技能改进进度', 'version': '当前改进是否已生效',
    'week': '本周重复反馈', 'previous_week': '上周重复反馈', 'recent_week': '近七天重复反馈',
    'quality': '审核质量统计', 'recent_quality': '近七天审核质量',
    'experience': '当前项目积累的经验', 'active_experience': '已生效的项目改进',
    'approvals': '只读查看本机审批原因和记录，不代表批准',
}
RSI_CHANGE = {
    'plan': '仅制定技能修订验证计划', 'generate': '按已保存的计划生成修订方案',
    'verify': '验证技能修订建议', 'resume': '继续中断的修订', 'stop': '停止技能修订',
    'rollback': '回退已应用的技能改进', 'blind': '申请正式盲评', 'score': '核对盲评结果或打分',
    'sample': '比较新旧样稿', 'outputs': '查看新旧样稿原文', 'checks': '核对保存验收要求',
    'combine': '合并修订方案', 'time': '尝试更快的修订方案', 'tokens': '尝试更省用量的修订方案',
    'policy': '查询改进策略', 'record': '只记录建议', 'ask': '改动前确认', 'auto': '申请格式调整自动生效',
}
CLIENT_CONTROLS.update({f'rsi.{key}': value for key, value in (RSI_READ | RSI_CHANGE).items()})
WECHAT_READ = ('rsi.all', 'rsi.pending', 'rsi.task', 'rsi.version')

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
    'list': '查看计划安排和下次运行时间，不用于核对执行结果',
    'recent': '核对最近的定时执行记录、提醒和通知结果，跨计划查询，不填编号', 'recovery': '查看漏跑计划', 'create': '预览新定时计划或提醒，只填 target；系统直接读取本轮原文，不填 quote 或 reference',
    'budget': '查询自动任务额度', 'limit': '设置自动任务额度，reference 填次数', 'history': '按计划编号查记录',
    'pause': '暂停指定计划', 'resume': '恢复指定计划', 'cancel': '取消指定计划', 'run': '立即运行指定计划',
    'time': '修改指定计划时间，quote 填新时间', 'text': '修改以后各期模板，quote 填新内容',
    'edit': '仅修改今天或下一期，quote 填完整新内容', 'skip': '只跳过今天或下一期，不取消计划',
    'redo': '重做今天已结束的一期，沿用原要求和剩余额度',
}
CLIENT_CONTROLS.update({f'watch.{key}': value for key, value in WATCH_ACTIONS.items()})
CLIENT_CONTROLS.update({f'schedule.{key}': value for key, value in SCHEDULE_ACTIONS.items()})


DESKTOP_CONTROLS = {'memory.correct': '用户明确否定已保存的偏好；quote 逐字引用本轮完整更正原话'}
CLIENT_CONTROLS.update(DESKTOP_CONTROLS)


def validate_control(target, reference, quote):
    if target not in CLIENT_CONTROLS:
        raise ValueError('未开放的本机操作')
    group, _, action = target.partition('.')
    if target == 'schedule.create' and reference is None:
        # A verbatim quote may be supplied by the model, but never replaces the user request.
        return
    if group == 'draft':
        from .work_versions import valid_version
        if reference or (quote is not None if action == 'others' else not valid_version(quote)):
            raise ValueError('请明确要查看或改写的版本')
        return
    if group == 'rsi' and action in RSI_CHANGE and not quote:
        return
    if target in DESKTOP_CONTROLS:
        if reference or not quote:
            raise ValueError('请提供本轮完整原话')
        return
    if group == 'memory':
        memory_parameters(action, reference, quote)
        return
    if group == 'conversation':
        conversation_parameters(action, reference, quote or '')
        return
    numbered = (group == 'schedule' and action not in {'list', 'recent', 'recovery', 'create', 'budget'}
                or target in {'wechat.files-approve', 'wechat.files-deny'})
    if numbered != (reference is not None) or bool(quote) != (target in {'schedule.time', 'schedule.text', 'schedule.edit'}):
        raise ValueError('本机操作的编号或内容不匹配')


MEMORY_ACTIONS = {
    'manage':'打开记忆管理', 'remember':'提议保存长期偏好，quote 必须保留适用范围、期限与完整内容',
    'list':'查看个人记忆', 'wechat_list':'查看微信偏好', 'project_list':'查看项目偏好',
    'source':'查看记忆来源', 'history':'查看记忆修改历史', 'check':'检查记忆冲突与有效期',
    'profile':'查看个人画像', 'model_profile':'查看当前模型能读取的偏好', 'wechat_profile':'查看微信可见偏好',
    'enable':'申请共享个人记忆', 'disable':'关闭个人记忆共享', 'wechat_enable':'申请共享微信记忆',
    'wechat_disable':'关闭微信记忆共享', 'project_on':'申请共享项目记忆', 'project_off':'关闭项目记忆共享',
    'project_status':'核对项目记忆共享', 'edit':'选择记忆进行修改', 'delete':'查看删除影响并申请删除',
    'forget':'停用个人偏好', 'project_stop':'停用项目偏好', 'recent_stop':'查看最近使用的偏好以便停用',
    'suggestions':'查看待确认记忆建议', 'project_rule':'将已选做法限定在当前项目', 'learning':'查看项目学习进度',
    'classification':'核对项目分类', 'retry':'重试项目分类', 'reset':'撤销项目分类',
    'archive':'查看历史偏好', 'expired':'查看过期偏好', 'disabled':'查看停用偏好',
    'compare_versions':'比较新旧偏好', 'storage':'检查本机存储与备份状态',
    'backup_on':'开启自动备份', 'backup_off':'关闭自动备份', 'recall':'查看上次回复使用的记忆',
    'repeat_reply':'复述上一条助手回复原文', 'improvements':'查看改进建议', 'patterns':'查看反复认可的做法',
    'review':'复盘已验收工作', 'timeline':'查看工作时间线', 'decisions':'查看工作决定',
}
CLIENT_CONTROLS.update({f'memory.{key}': value for key, value in MEMORY_ACTIONS.items()})


def memory_parameters(action, number=None, quote=None):
    if action not in MEMORY_ACTIONS or number and quote:
        raise ValueError('请核对记忆操作与目标')
    if number and action not in {'source', 'history', 'delete', 'forget', 'project_stop', 'edit'}:
        raise ValueError('这项记忆操作不接受编号')
    if quote and action not in {'remember', 'delete', 'forget', 'edit', 'archive', 'compare_versions'}:
        raise ValueError('这项记忆操作不接受原文')
    if action == 'remember' and not quote:
        raise ValueError('请指定希望记住的完整内容')
    if action in {'project_on', 'project_off', 'project_status'}:
        return 'project_sharing', action.removeprefix('project_'), ''
    if action in {'profile', 'model_profile', 'wechat_profile'}:
        return 'profile', action.partition('_')[0] if '_' in action else 'local', ''
    if action in {'retry', 'reset'}:
        return 'classification', action, ''
    if action in {'expired', 'disabled'}:
        return 'archive', '', '过期' if action == 'expired' else '停用'
    return action, str(number or quote or ''), ''
