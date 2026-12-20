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
