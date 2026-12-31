import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
from urllib.error import HTTPError
from urllib.parse import urlencode

from ...domain.work_events import needs_condition
from ...domain.preference import one_off_feedback, override_key, overridden_id, overrides, preference_slot


class MemoryParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def memory_query(arguments, *, task_id=None, project_key=None):
    parser = MemoryParser(prog='/memory', add_help=False)
    parser.add_argument('query', nargs='*')
    parser.add_argument('--kind', choices=('user', 'feedback', 'project', 'reference'))
    parser.add_argument('--status', choices=('candidate', 'confirmed', 'disabled', 'deleted'))
    parser.add_argument('--scope')
    options = parser.parse_args(shlex.split(arguments))
    params = {'q': ' '.join(options.query)}
    for name in ('kind', 'status'):
        if value := getattr(options, name):
            params[name] = value
    if options.scope is not None:
        params['scope'] = ('global' if options.scope == 'global' else
                           str(Path(options.scope).expanduser().resolve()))
    elif task_id is not None:
        params['task_id'] = task_id
    else:
        params['current_scope'] = 'true'
        if project_key:
            params['project_key'] = project_key
    return '/memories?' + urlencode(params)


def format_memories(data):
    counts = data['status']['by_status']
    lines = [f"记忆范围：{data['scope']}",
             f"命中 {len(data['items'])} 条 / 范围内共 {data['status']['total']} 条；"
             f"候选 {counts['candidate']}，已确认 {counts['confirmed']}，停用 {counts['disabled']}，已逻辑删除 {counts['deleted']}。"]
    if 'task_memory_ids' in data:
        ids = '、'.join(f'#{number}' for number in data['task_memory_ids']) or '无'
        lines.append(f'当前任务冻结的记忆编号：{ids}。管理查询结果不代表当前任务已使用。')
    if diagnostics := data.get('diagnostics'):
        eligible = '、'.join(f'#{number}' for number in diagnostics['currently_eligible_ids']) or '无'
        memory_tokens = diagnostics.get('memory_tokens')
        memory_status = diagnostics.get('memory_token_status', 'unknown')
        memory_text = ('未知（unknown）' if memory_tokens is None
                       else f'{memory_tokens}（{memory_status}）')
        lines.append(f'当前仍符合使用条件：{eligible}。记忆专属 Token：{memory_text}。')
        used, limit = diagnostics['context_chars_used'], diagnostics['context_chars_limit']
        if used is not None and limit is not None:
            lines.append(f'Runtime 上下文记录：{used}/{limit} 字符。')
        for item in diagnostics['filtered']:
            lines.append(f"  未纳入当前可用项 #{item['id']}：{item['reason']}")
        lines.append(diagnostics['note'])
    now = datetime.now(timezone.utc).timestamp()
    for row in data['items']:
        expired = row['expires_at'] is not None and row['expires_at'] <= now
        state = {'candidate': '候选', 'confirmed': '已确认', 'disabled': '停用', 'deleted': '已逻辑删除'}[row['status']]
        source = {'user': '用户记录', 'ticket': f"工单 #{row['source_ticket']}",
                  'observation': f"观察批次 #{row['source_batch']}"}[row['source']]
        lines.append(f"\n#{row['id']} · {row['category']} · {state}{' · 已过期' if expired else ''}")
        lines.append(f"  {row['key']}：{row['value']}")
        if row.get('tasks'):
            source = '已接受的工作 ' + '、'.join(f'#{n}' for n in row['tasks'])
        lines.append(f'  来源：{source}')
        if row['expires_at'] is not None:
            lines.append('  有效至：' + datetime.fromtimestamp(row['expires_at'], timezone.utc).isoformat())
        if row['replaced_id'] is not None:
            lines.append(f"  替代记忆：#{row['replaced_id']}")
        if row['match_terms']:
            lines.append('  命中词：' + '、'.join(row['match_terms']))
    if not data['items']:
        lines.append('没有匹配记忆。')
    return '\n'.join(lines)


def personal_history_text(rows, number, *, history):
    from .terminal import TERMINAL_CONTROLS

    if not rows:
        return '找不到这条个人记忆。可以说“查看个人记忆”核对编号。'
    now = datetime.now(timezone.utc).timestamp()
    lines = ['个人记忆的修改记录' if history else '个人记忆的来源']
    if rows[0].get('scope') == 'channel:wechat':
        lines.append('适用范围为微信共享总会话。暂未统计微信发送次数。')
    elif 'sent' in rows[0]:
        lines.append('全局偏好 · 次数只统计本机保留的电脑总会话发送记录。')
    for row in rows:
        timestamp = row['recorded_at']
        when = (datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M')
                if timestamp is not None else '记录时间未知')
        origin = {'correction': '用户更正', 'unknown': '早期来源不可查', 'user': '用户直接记录',
                  'ticket': f"工单 #{row['source_ticket']}", 'observation': f"观察批次 #{row['source_batch']}"}[row['origin']]
        state = ('已停用' if row['status'] == 'disabled' else
                 '已过期' if row['expires_at'] is not None and row['expires_at'] <= now else '当前生效')
        if history or row['id'] == number:
            lines.append(f"#{row['id']}  {row['value']}".translate(TERMINAL_CONTROLS))
            lines.append(f'  {when} · {origin} · {state}')
            if 'sent' in row:
                last = datetime.fromisoformat(row['last_sent']).astimezone().strftime('%Y-%m-%d %H:%M') if row['last_sent'] else None
                lines.append(f"  发给模型 {row['sent']} 次" + (f' · 最近一次 {last}' if last else ''))
        elif row is rows[0]:
            lines.append(f'最早可查记录来自{origin}（{when}）。')
    if not history and len(rows) > 1:
        lines.append(f'可以说“查看记忆 #{number} 的历史”了解每次修改。')
    return '\n'.join(lines)


def _store_preference(payload, call, choose, display):
    from .terminal import TERMINAL_CONTROLS

    scope = payload['scope']
    path = '/memories?' + urlencode(dict(scope=scope, status='confirmed', kind='user'))
    slot = preference_slot(payload['text'])
    now = datetime.now(timezone.utc).timestamp()
    matches = [row for row in call(path)['items']
               if row['scope'] == scope and row['key'].startswith('natural_')
               and (row['expires_at'] is None or row['expires_at'] > now)
               and (row['key'] == payload['key'] or row['value'] == payload['text']
                    or (slot and preference_slot(row['value']) == slot))]
    covered = overrides(matches, now)
    matches = [r for r in matches if r['id'] not in covered]
    if not matches:
        return call('/memories', method='POST', body=payload)
    if len(matches) > 1:
        display('有多条相关记忆，请先核对，再说“停用记忆 #编号”或“把记忆 #编号 改成新内容”。')
        for row in matches:
            display(f"#{row['id']}  {row['value']}".translate(TERMINAL_CONTROLS))
        return None
    row = matches[0]
    expiry = payload['expires_at']
    if row['value'] == payload['text'] and (not expiry or datetime.fromisoformat(expiry).timestamp() == row['expires_at']):
        display(f"已记住这条要求（#{row['id']}），没有重复保存。")
        return None
    if not expiry and row['expires_at'] is not None:
        expiry = datetime.fromtimestamp(row['expires_at'], timezone.utc).isoformat()
    timing = datetime.fromisoformat(expiry).astimezone().strftime('%Y-%m-%d %H:%M 失效') if expiry else '长期有效'
    scope_name = {'global': '全局', 'channel:wechat': '微信专用'}.get(scope, '当前项目')
    details = [f"原来（#{row['id']}）  {row['value']}", f"现在  {payload['text']}", timing]
    temporary = bool(expiry and slot and row['expires_at'] is None and preference_slot(row['value']) == slot)
    options = ['更新这条偏好，旧版保留在历史中', '保留原来的偏好']
    if temporary:
        options = ['限时使用，到期恢复原偏好', '替换原偏好，到期后两条都不用', '保留原来的偏好']
    choice = choose(f'{scope_name}已有一条相关偏好，要更新吗？', options, selected=len(options)-1,
                    details=[line.translate(TERMINAL_CONTROLS) for line in details])
    if choice is None or choice == len(options)-1:
        display('已保留原来的偏好。')
        return None
    if temporary and choice == 0:
        result = call('/memories', method='POST', body=dict(payload, key=override_key(row['id'])))
        display(f"已启用限时偏好 #{result['id']}，{timing}。届时恢复仍有效的原偏好 #{row['id']}。")
        return None
    result = call(f"/memories/{row['id']}", method='PUT', body=dict(payload, key=row['key'], expires_at=expiry))
    display(f"已更新{scope_name}偏好 #{result['id']}，旧版已停用。")
    return None


def _show_profile(data, view, display):
    from .terminal import TERMINAL_CONTROLS

    title = {'local': '本机画像', 'model': '电脑聊天模型可读取的记忆', 'wechat': '微信共享会话可读取的记忆'}[view]
    display(title)
    if view == 'local':
        display('这里列出已确认且当前有效的偏好。微信专用偏好需单独授权。')
        check = data.get('last_check')
        if check and check['issues']:
            display(f"{check['day']} 本机检查时发现 {check['issues']} 项需要核对。说“检查一下我的记忆”查看最新结果。")
    elif not data['sharing']:
        display('尚未授权读取记忆。已有聊天记录仍可能用于回复。')
        return
    else:
        display(f"{data['model']} 可按需使用以下记忆，每次回复用到的内容可能不同。".translate(TERMINAL_CONTROLS))
    groups = {}
    for item in data['items']:
        groups.setdefault(item['group'], []).append(item)
    if not groups:
        display('目前没有可显示的偏好。可以说“请记住，以后回答先给结论”。')
        return
    for group, items in groups.items():
        display(group)
        for item in items:
            tags = [item['source']]
            if item['scope'] == 'channel:wechat':
                tags.append('微信专用')
            elif view == 'local':
                tags.append('全局' if data['sharing'] else '全局，未向当前电脑模型共享')
            if item['expires_at'] is not None:
                tags.append(datetime.fromtimestamp(item['expires_at']).strftime('%Y-%m-%d %H:%M 失效'))
            if item['default_id']:
                tags.append(f"暂时代替 #{item['default_id']}")
            display(f"  #{item['id']}  {item['text']}  ·  {' · '.join(tags)}".translate(TERMINAL_CONTROLS))
    first = data['items'][0]['id']
    display(f'可以说“查看记忆 #{first} 的来源”或“把记忆 #{first} 改成新内容”。')


def storage_fields(report):
    def local_time(stamp):
        try:
            return datetime.fromisoformat(stamp).astimezone().strftime('%Y-%m-%d %H:%M')
        except (TypeError, ValueError, OverflowError, OSError):
            return '时间未知'

    if report.get('status') != 'readable':
        return [('本机存储', '暂时无法检查，请保留原始文件。')]
    fields = [('主库', f"{report['size_bytes'] / 1024**2:.1f} MB，含聊天和任务，不含附件和备份")]
    if details := report.get('storage'):
        def size_text(size):
            if size is None:
                return '未能完整统计'
            if size < 1024:
                return f'{size} B'
            if size < 1024**2:
                return f'{size / 1024:.1f} KB'
            return f'{size / 1024**2:.1f} MB'

        levels = {'normal': '正常', 'warning': '空间偏低，请检查备份和缓存',
                  'maintenance': '空间不足，空闲时分批清理可重建索引',
                  'danger': '空间紧张，已限制后台整理，请尽快腾出空间'}
        if details.get('level') in levels:
            fields.append(('存储水位', levels[details['level']]))
        if 'cache_preview_count' in details:
            fields.append(('可清理预览', f"下一批 {details['cache_preview_count']} 条历史索引，不删除对话和成果"))
        for key, label in [('used_page_bytes', '主库非空闲页'), ('reusable_bytes', '库内可复用（尚未释放到磁盘）'),
                           ('trace_bytes', '库内追踪'), ('snapshot_bytes', '库内快照'), ('index_bytes', '库内索引'),
                           ('journal_bytes', '数据库日志和共享内存'), ('log_bytes', '日志目录'),
                           ('workspace_bytes', '运行沙箱'), ('output_bytes', '成果目录'),
                           ('upgrade_backup_bytes', '升级前副本'), ('wechat_image_bytes', '微信图片附件'),
                           ('script_cache_bytes', '脚本环境缓存'), ('wiki_bytes', '知识库文件')]:
            fields.append((label, size_text(details.get(key))))
        if 'automatic' in details:
            enabled = '已开启，运行时每天空闲后保存一次' if details['automatic'] else '已关闭，可说“开启自动备份”'
            fields.append(('自动备份', enabled))
            fields.append(('本机副本', '数据目录下的 automatic-backups · ' + size_text(details['automatic_bytes'])))
    if 'free_bytes' in report:
        fields.append(('磁盘可用', f"{report['free_bytes'] / 1024**3:.1f} GB"))
    failure = report.get('last_backup_failure')
    if failure:
        advice = {
            'exists': '目标已存在，请换个新文件夹名，原备份不会被覆盖。',
            'permission': '没有读写权限，请检查文件权限和保存位置。',
            'full': '空间不足，请腾出空间或换一块磁盘。',
            'inside_source': '请把备份放在原数据目录之外。',
        }.get(str(failure.get('reason')), '请保留原件，检查源文件和保存位置后重试。')
        fields.append(('最近备份失败', local_time(failure.get('created_at'))))
        fields.append(('怎么处理', advice))
    backup = report.get('last_backup') or {}
    restore = report.get('last_restore') or {}
    if backup:
        size = backup.get('size_bytes')
        suffix = f' · {size / 1024**2:.1f} MB' if type(size) is int and 0 <= size < 2**63 else ''
        fields.append(('最近成功备份', local_time(backup.get('created_at')) + suffix))
        fields.append(('恢复提示', '仅记录备份完成时间。请先核对副本是否仍在，并在新目录试恢复。'))
    elif not restore:
        fields.append(('最近成功备份', '本机暂无成功记录，无法确认可恢复到哪个时间点。'))
    if restore:
        fields.append(('本库恢复自', local_time(restore.get('created_at')) + ' 的备份'))
        fields.append(('恢复检查通过', local_time(restore.get('checked_at'))))
        review = restore.get('memory_review') or {}
        if review.get('checked') is True and all(type(review.get(k)) is int for k in ('disabled', 'deleted')):
            fields.append(('记忆核对', f"已按原库停用 {review['disabled']} 条，清除 {review['deleted']} 条记忆正文。原始对话仍保留。"))
            if type(review.get('isolated_sessions')) is int and review['isolated_sessions'] > 0:
                fields.append(('恢复隔离', f"原库已不存在的 {review['isolated_sessions']} 个会话不自动引用旧消息和工作标题。"))
            if type(review.get('restricted')) is int and review['restricted'] > 0:
                fields.append(('学习限制', f"已为 {review['restricted']} 段对话补上禁止学习的设置。"))
        else:
            fields.append(('记忆核对', '无法核对备份后的变更，已停用旧记忆并隔离旧对话的自动引用。原对话仍可查看。'))
    return fields


def _memory_menu(choose):
    groups = [
        ('你记住了什么', [('我的偏好与习惯', 'profile', 'local'), ('待确认的记忆建议', 'suggestions', ''), ('查看来源', 'source', ''),
                     ('查看修改记录', 'history', ''), ('检查重复、冲突和过期', 'check', ''),
                     ('查看已停用和过期的偏好', 'archive', ''), ('检查本机存储', 'storage', '')]),
        ('上次回答参考了什么', [('查看上次发送的记忆', 'recall', '')]),
        ('谁能看到我的记忆', [('当前聊天模型', 'profile', 'model'), ('微信', 'profile', 'wechat')]),
        ('修改、停用或删除', [('修改一条记忆', 'edit', ''), ('停用，保留历史', 'forget', ''),
                       ('删除，先查看影响', 'delete', '')]),
        ('项目学到了什么', [('查看项目经验', 'learning', ''), ('查看项目偏好', 'project_list', ''),
                      ('停用项目偏好', 'project_stop', ''), ('查看项目分类', 'classification', '')]),
    ]
    while True:
        group = choose('管理记忆', [title for title, _ in groups] + ['返回对话'], selected=0)
        if group not in range(len(groups)):
            return None
        title, actions = groups[group]
        index = 0 if len(actions) == 1 else choose(title, [a[0] for a in actions] + ['返回上一级'], selected=0)
        if index in range(len(actions)):
            _, operation, target = actions[index]
            return operation, target, ''


def _save_requested_preference(payload, project_key, call, choose, display):
    if payload['scope'] is None:
        raise ValueError('没有保存。请先打开对应的项目，再告诉我要记住什么。')
    channel = payload['scope'] == 'channel:wechat'
    project = not channel and payload['scope'] != 'global'
    if project:
        payload['scope'] = call(memory_query('', project_key=project_key))['scope']
        if ':project:' not in payload['scope']:
            raise ValueError('没有确认项目范围，未保存。')
    result = _store_preference(payload, call, choose, display)
    if result is None:
        return True
    display(f"已在本机保存{'项目' if project else '微信专用' if channel else '个人'}记忆 #{result['id']}。")
    if payload.get('expires_at'):
        display('这条记忆将在 ' + datetime.fromisoformat(payload['expires_at']).astimezone().strftime('%Y-%m-%d %H:%M') + ' 失效，到期后不再用于新对话。')
    if channel:
        display('电脑聊天不使用这条偏好。可说“查看微信记忆”或“开启微信记忆共享”。')
    elif not project and not call('/main-conversation?limit=1')['memory_sharing']['enabled']:
        display('聊天模型还不能读取个人记忆。想在新对话中使用，可以说“开启记忆共享”。')
    return True


def choose_practice(feedback, project, artifact, call, choose, display, read):
    """只有选择技能建议才返回 True，记忆路径不接收成果内容。"""
    from ...application.memory_dialogue import remember_request
    from ...rsi.queries import long_term_feedback
    from .terminal import TERMINAL_CONTROLS

    if feedback and one_off_feedback(feedback):
        display('没有保存长期偏好或技能建议。想长期保留的做法可以单独告诉我。')
        return False
    choices = ['只用这一次，不保存']
    details = []
    if project:
        details.append('当前项目  ' + project)
    if artifact:
        choices.append('给本项目的技能提建议，审核通过并发布后才生效')
        details.append('技能建议会关联这份成果  ' + artifact)
    if project:
        choices.append('记为项目偏好，只用于当前项目')
    choices.append('记为个人偏好，其他项目也适用')
    if feedback:
        details.append(feedback)
    selection = choose('以后怎么用这个做法？', choices,
                       details=[line.translate(TERMINAL_CONTROLS) for line in details])
    if selection is None or not 0 < selection < len(choices):
        display('没有保存长期要求。')
        return False
    if artifact and selection == 1:
        return True
    local = selection != len(choices) - 1

    def vague(text):
        return (not text or '刚才' in text or long_term_feedback(text) is True
                or re.fullmatch(r'(?:就|按|照|沿用)*(?:这样|这么|这个|这种|上面|之前)(?:的)?(?:做法|方式|格式|来|做|处理)?[吧。！!]*', text))

    if vague(feedback):
        feedback = read('具体想记住什么？比如“回答先给结论”，回车取消 > ')
    rule = (feedback or '').strip()
    if rule.startswith('/') or vague(rule):
        display('没有保存。请写出下次也能单独看懂的具体要求。')
        return False
    payload = remember_request('请记住，' + rule, project_key=project)
    if not payload or payload['scope'] not in (('global', project) if local else ('global',)):
        raise ValueError('没有保存。要求里的适用范围与所选范围不一致。')
    if vague(payload['text']):
        raise ValueError('没有保存。请写出具体要求。')
    scope = '当前项目' if local else '所有项目'
    if choose(f'把这条偏好用于{scope}吗？', ['取消', '确认记住'],
              details=[payload['text'].translate(TERMINAL_CONTROLS), '只保存这条要求，不关联成果或修改技能。']) != 1:
        display('没有保存长期要求。')
        return False
    if local:
        payload['scope'] = project
    _save_requested_preference(payload, project, call, choose, display)
    return False


def _suggest_skill(group, project, call, choose, display, ask):
    from .terminal import TERMINAL_CONTROLS

    skills = group['skills']
    labels = [f"{item['alias']} · 工作 #{item['work']} · 成果 #{item['artifact']}".translate(TERMINAL_CONTROLS)
              for item in skills]
    selected = 0
    if len(skills) > 1:
        selected = choose('把哪份成果作为改进依据？', labels + ['取消'], selected=len(labels))
        if selected not in range(len(labels)):
            return
    target = skills[selected]
    rule = group['method']
    if group['exceptions']:
        rule = (ask('哪些情况才适用？请写完整要求，回车取消 › ') or '').strip() if ask else ''
        if not rule or rule.startswith('/') or needs_condition(group, rule):
            display('没有提交。请写清适用条件，避免把反例也算进去。')
            return
    if one_off_feedback(rule):
        display('这条要求有临时限制，没有提交技能建议。')
        return
    if choose('把这条要求单独提交给本项目的技能？', ['取消', '提交改进建议'], details=[
            labels[selected], rule.translate(TERMINAL_CONTROLS), '只关联所选成果，不附其他工作原文。',
            '不写入偏好，不调用模型。后续更改仍需验证和审批。']) != 1:
        return
    try:
        result = call(f"/runtime/tasks/{target['task']}/skill-revisions", method='POST', body=dict(
            project_key=project, artifact_id=target['artifact'], skill_version=target['version'],
            feedback=rule, method_revision=group['revision']))
    except HTTPError as error:
        error.close()
        display('未确认提交。请先查看技能修订，再核对项目、成果与学习范围。')
        return
    display(f"已记录技能建议 #{result['id']}，当前做法未改变。可以说“查看技能修订 {result['id']}”。")


def _confirm_source(policy, choose, display, ask):
    from .terminal import TERMINAL_CONTROLS

    setup = policy.get('setup')
    if not setup:
        display('当前模型无法直接获得授权。请核对默认模型和收件箱的暂停或授权状态。没有更改设置。')
        return None
    if choose('这个收件箱里的材料都可以交给该模型处理吗？',
              ['确认全部是公开或合成材料，允许处理', '取消，保留原设置'], selected=1,
              details=[setup['source'].translate(TERMINAL_CONTROLS), policy['model'].translate(TERMINAL_CONTROLS),
                       '这项授权适用于整个收件箱，不会开启自动收件。关闭项目共享后，收件箱授权仍保留。',
                       '有私人材料或不确定时请取消。下一步再确认当前项目的偏好。']) != 0:
        return None
    body = dict(declared_public_or_synthetic=True)
    if setup['limit'] is None:
        value = (ask('每天最多允许所有自动任务合计调用模型几次？输入正整数，回车取消 › ') or '').strip() if ask else ''
        if not re.fullmatch(r'[1-9][0-9]{0,17}', value):
            return None
        body['daily_model_limit'] = int(value)
    return body


def manage_personal_memory(action, call, choose, display, project_key=None, *, ask=None, message_id=None):
    from ...application.memory_dialogue import candidates, remember_request
    from .terminal import TERMINAL_CONTROLS

    if action[0] == 'improvements':
        report = call('/learning/preferences')
        for item in report.get('items', []):
            display(f"待确认 · {item['project']} · {item['text']}".translate(TERMINAL_CONTROLS))
        for item in report.get('improvements', []):
            display(f"{item['label']} · {item['message']}".translate(TERMINAL_CONTROLS))
        if not report.get('items') and not report.get('improvements'):
            display('暂时没有需要确认的建议或改进记录。')
        return True

    if action[0] in {'patterns', 'review', 'timeline', 'decisions'}:
        request = action[0]
        if request == 'patterns':
            report = call('/main-conversation/work-patterns')
            groups = report['items']
            if not groups:
                reasons = {
                    'private': '当前对话已禁止学习，没有汇总工作经验。你可以说“查看工作时间线”回顾原记录。',
                    'no_work': '请先切到一项已验收的工作，才能回顾同一项目里的做法。',
                    'unaccepted': '这项工作还没有验收记录。可以先说“查看工作时间线”。',
                    'project': '无法确认这项工作只属于一个项目。请切到同一项目下的工作再试。',
                }
                display(reasons.get(report.get('reason'), '暂时没有足够依据。至少要在同一项目的两项已验收工作中，都明确提过同一个有效做法。'))
                return True
            display('同一项目里反复认可的做法 · 处理情况与依据')
            for group in groups:
                display(('  ' + group['method']).translate(TERMINAL_CONTROLS))
                if preference := group.get('preference'):
                    status = {'confirmed': '已确认', 'disabled': '已停用', 'deleted': '已删除'}.get(
                        preference['status'], '待核对')
                    display(f"    项目偏好 #{preference['id']} · {status}")
                    if latest := preference.get('latest'):
                        display(f"    任务 #{latest['task']} 启动时带上了这条偏好，成果 #{latest['artifact']} 已验收。具体是否照做，请核对成果。")
                    elif preference['status'] == 'confirmed':
                        display('    这段对话里，还没查到带上这条偏好的已验收任务。')
                if suggestion := group.get('suggestion'):
                    status = {'active': '当前项目已启用', 'unpublished': '尚未发布', 'unbound': '当前项目未启用',
                              'rolled_back': '已回退', 'replaced': '已换用其他版本'}.get(suggestion['state'], '待核对')
                    number = suggestion['id']
                    display(f'    技能建议 #{number} · {status}。可以说“查看技能修订 {number}”。')
                if not group.get('preference') and not group.get('suggestion'):
                    display('    这组记录还没处理。可以说“查看记忆建议”。')
                for field, label in (('support', '认可'), ('exceptions', '也提到过问题，请核对')):
                    for item in group[field]:
                        title = '另一次选择' if 'alternative' in item else label
                        display(f"    {title} · 工作 #{item['work']} · 成果 #{item['artifact']} · 原文 #{item['message']}")
                        if field == 'exceptions':
                            display(('    ' + item['quote']).translate(TERMINAL_CONTROLS))
            display(f"说“查看原文 {groups[0]['support'][0]['message']}”核对当时的说法。")
            return True
        query = {'decisions': '?decisions_only=true', 'review': '?review=true'}.get(request, '')
        data = call('/main-conversation/work-events' + query)
        if request == 'review' and not data['items']:
            display('当前工作还没有可核对的正式验收记录。说“查看工作时间线”可以先回顾讨论和进度。')
            return True
        if not data['items']:
            display('当前工作里没找到明确记录。可以说“查看交接记录”核对原话。')
            return True
        scope = f"工作 #{data['work']}" if data['work'] else '当前对话'
        if request == 'review':
            display(f'{scope} · 工作复盘（最近 5 次验收和最多 15 条相关记录）')
            display('下面的做法和问题来自你在这项工作里的原话，仅供回顾，不会自动变成长期偏好。')
        else:
            display(f'{scope} · 最近的记录（最多 20 条）')
        for item in data['items']:
            stamp = item['recorded_at']
            when = ('更正于 ' if item['corrected'] else '记录于 ') + (
                datetime.fromisoformat(stamp).astimezone().strftime('%Y-%m-%d %H:%M') if stamp else '未知时间')
            if item['day']:
                when = f"{item['day']}（{when}）"
            note = f" · 验收记录 #{item['event']}" if 'event' in item else ''
            display(f"{when} · {item['kind']}{note} · 工作记录 #{item['message']}")
            display(('  ' + item['statement']).translate(TERMINAL_CONTROLS))
            if item['reason'] or item['kind'] in ('用户决定', '用户变更'):
                display(('  理由：' + (item['reason'] or '原话没有说明')).translate(TERMINAL_CONTROLS))
        display(f"可以说“查看原文 {data['items'][-1]['message']}”核对原始记录。")
        return True
    if action[0] == 'remember':
        payload = remember_request('记住，' + action[1], project_key=project_key)
        scope = {'channel:wechat':'微信专用', 'global':'全局'}.get(payload['scope'], '当前项目')
        if not payload['scope']:
            raise ValueError('没有保存，请先选择项目。')
        expiry = payload.get('expires_at')
        details = [payload['text'].translate(TERMINAL_CONTROLS), '有效期至 ' + expiry if expiry else '长期有效']
        if choose(f'保存为{scope}偏好？', ['取消', '保存'], selected=0, details=details) != 1:
            return True
        return _save_requested_preference(payload, project_key, call, choose, display)
    if action[0] == 'manage':
        action = _memory_menu(choose)
        if not action:
            return True
    operation, target, replacement = action
    if operation == 'repeat_reply':
        messages = call('/main-conversation?limit=3')['messages']
        if (len(messages) == 3 and messages[0]['role'] == 'assistant'
                and (not message_id or messages[-1]['id'] == message_id)):
            display(messages[0]['content'].translate(TERMINAL_CONTROLS))
        else:
            display('当前对话里没有可复述的上一条回复。')
        return True
    if operation == 'project_sharing':
        if not project_key:
            display('请先打开对应的项目，再说“查看项目记忆共享”。')
            return True
        path = '/main-conversation/memories/project-sharing?' + urlencode({'project_key': project_key})
        policy = call(path)
        display(f"当前项目 · {project_key} · {policy['model']}".translate(TERMINAL_CONTROLS))
        display('适用于普通项目对话和个人技能。其他工作流、微信和个人聊天有各自的设置。')
        if target == 'status':
            if policy['enabled']:
                display('已开启。新任务可以使用已确认的项目偏好。可说“关闭项目记忆共享”。')
            elif policy['authorized']:
                display('尚未共享。可说“开启项目记忆共享”。')
            else:
                display('模型尚未获收件箱授权。说“开启项目记忆共享”可核对授权范围。')
            return True
        enable = target == 'on'
        body = dict(enabled=enable, revision=policy['revision'])
        if enable:
            details = []
            if not policy['authorized']:
                setup = _confirm_source(policy, choose, display, ask)
                if not setup:
                    display('没有开启共享，收件箱和调用上限保持原样。')
                    return True
                body.update(setup)
                limit = setup.get('daily_model_limit', policy['setup']['limit'])
                details.append(f'同时确认收件箱授权。全部自动任务每日合计上限为 {limit} 次。')
            if policy['enabled']:
                display('已开启项目记忆共享。')
                return True
            if choose('允许这个模型使用当前项目的偏好吗？', ['确认两项授权' if details else '仅允许当前项目', '暂不共享'], selected=1,
                      details=details + [str(project_key).translate(TERMINAL_CONTROLS), policy['model'].translate(TERMINAL_CONTROLS),
                               '包括已经确认和以后确认的项目偏好与反馈。不会开启自动处理。']) != 0:
                display('项目共享设置没有变化。')
                return True
        try:
            call(path, method='PUT', body=body)
        except HTTPError as error:
            if error.code != 409:
                raise
            error.close()
            display('模型或授权已变化，请重新说“查看项目记忆共享”。')
            return True
        display('已开启项目记忆共享。新任务可以使用这些偏好。' if enable else
                '已关闭项目记忆共享。偏好仍在本机。含旧偏好的任务请新开会话。')
        return True
    if operation in ('project_list', 'project_stop'):
        if not project_key:
            display('请先打开对应的项目，再说“查看项目记忆”。')
            return True
        items = call('/main-conversation/memories/project?' + urlencode({'project_key': project_key, 'source': 'all'}))['items']
        now = datetime.now(timezone.utc).timestamp()
        labels = []
        numbers = []
        for item in reversed(items):
            if target and target != str(item['id']):
                continue
            if item['status'] == 'disabled':
                status = '已停用'
            elif item['expires_at'] is not None and item['expires_at'] <= now:
                status = '已过期'
            elif not item['available']:
                status = '暂不使用，依据或适用条件有变化'
            else:
                status = '可用'
            if operation == 'project_stop' and status in ('已过期', '已停用'):
                continue
            labels.append(f"#{item['id']} · {status} · {item['origin']} · {item['value']}".translate(TERMINAL_CONTROLS))
            numbers.append(item['id'])
        if not labels:
            display('当前项目没有符合条件的偏好。可以说“查看记忆建议”核对待确认的做法。')
        elif operation == 'project_list':
            display('当前项目的偏好 · 可说“查看项目记忆共享”核对模型和权限。')
            for label in labels:
                display(label)
            display('想停止使用某条偏好，可以说“停用项目偏好”。')
        else:
            index = choose('只停用当前项目里的哪一条？', labels + ['取消，保留原样'], selected=len(labels))
            if index in range(len(labels)):
                call(f'/memories/{numbers[index]}/disable', method='POST')
                display('已停用这条项目偏好。其他项目和全局偏好保持不变。')
            else:
                display('项目偏好没有变化。')
        return True
    if operation == 'suggestions':
        if replacement == 'project' and not project_key:
            display('请先打开对应的项目，再查看项目记忆建议。')
            return True
        params = {}
        if project_key:
            params['project_key'] = project_key
        if target in ('research', 'weekly'):
            params['source'] = target
        pages = [None]
        while True:
            if pages[-1] is None:
                params.pop('before', None)
            else:
                params['before'] = pages[-1]
            query = '?' + urlencode(params) if params else ''
            report = call('/main-conversation/memories/suggestions' + query)
            items = report['items']
            methods = report.get('methods', [])
            if not items and not methods:
                display('目前没有待确认的记忆建议。想看看过去认可的做法，可以问“哪些做法反复有效？”')
                return True
            display('最近的记忆建议 · 只有你确认后才会生效。确认后，已获授权的模型可在对应范围内使用。')
            options = []
            for item in items:
                source = f"任务 #{item['source_ticket']}" if item['source_ticket'] else f"经验批次 #{item['source_batch']}"
                if item.get('tasks'):
                    source = '已采纳的任务 ' + '、'.join(f'#{n}' for n in item['tasks'])
                expiry = datetime.fromtimestamp(item['expires_at']).strftime(' · 有效至 %Y-%m-%d %H:%M') if item['expires_at'] else ''
                if item.get('tasks'):
                    expiry = ' · 确认后仅在该项目长期使用'
                options.append(f"{item['label']} · {source}{expiry} · {item['value']}".translate(TERMINAL_CONTROLS))
            for group in methods:
                extra = '，也有反例' if group['exceptions'] else ''
                if group.get('confirm_source'):
                    extra += '，旧建议待核对'
                options.append(f"当前项目 · {len(group['support'])} 项工作认可{extra} · {group['method']}".translate(TERMINAL_CONTROLS))
            navigation = []
            if len(pages) > 1:
                navigation.append('上一页')
            if report.get('next_before'):
                navigation.append('下一页')
            choices = options + navigation + ['暂不处理']
            selected = choose('想核对哪一条？', choices, selected=len(choices)-1)
            if selected not in range(len(choices)-1):
                return True
            if selected < len(options):
                break
            if choices[selected] == '上一页':
                pages.pop()
            else:
                pages.append(report['next_before'])
        if selected >= len(items):
            group = methods[selected - len(items)]
            for field, title in [('support', '认可'), ('exceptions', '反例')]:
                for source in group[field]:
                    label = '另一次选择' if 'alternative' in source else title
                    display(f"{label} · 工作 #{source['work']} · 原文 #{source['message']} · {source['quote']}".translate(TERMINAL_CONTROLS))
            if pending := group.get('confirm_source'):
                number = pending['id']
                if choose(f'确认技能建议 #{number} 来自这些工作吗？', ['暂不处理', '确认原建议来源'],
                          details=[f"原成果 #{pending['artifact']}", pending['feedback'].translate(TERMINAL_CONTROLS),
                                   '只补全来源记录，不启动验证、不发布，也不改变共享设置。']) != 1:
                    return True
                try:
                    call('/main-conversation/work-patterns/confirm-source', method='POST', body=dict(
                        project_key=project_key, revision=group['revision'], candidate=number, confirm=True))
                except HTTPError as error:
                    if error.code != 409:
                        raise
                    error.close()
                    display('建议或学习范围已变化。没有修改，请重新查看记忆建议。')
                    return True
                display(f'已核对原建议来源。可以说“查看技能修订{number}”了解进度。')
                return True
            choices = ['补充适用条件', '暂不处理']
            if not group['exceptions']:
                choices.insert(0, '只在这个项目记住')
            else:
                display('不同工作里的要求不一样。请写清什么时候才这样做，比如“整理多份材料时，先列清单”。')
            if group.get('skills'):
                choices.insert(-1, '给用过的个人技能提建议')
            answer = choose('以后怎么用这条做法？', choices, selected=len(choices)-1, details=[options[selected]])
            if answer not in range(len(choices)-1):
                return True
            if choices[answer] == '给用过的个人技能提建议':
                _suggest_skill(group, project_key, call, choose, display, ask)
                return True
            rule = None
            if choices[answer] == '补充适用条件':
                rule = (ask('输入带适用条件的完整要求，留空取消 › ') or '').strip() if ask else ''
                if rule and needs_condition(group, rule):
                    display('没有保存。请写清适用条件，比如“整理多份材料时，先列清单”。')
                    return True
                if not rule or choose('仅在当前项目记住这条要求吗？', ['确认记住', '取消'], selected=1,
                                      details=[rule.translate(TERMINAL_CONTROLS)]) != 0:
                    return True
            result = call('/main-conversation/work-patterns/confirm', method='POST',
                          body=dict(project_key=project_key, revision=group['revision'], rule=rule))
            display(f"已在当前项目保存记忆 #{result['id']}。共享设置保持不变。可以说“查看项目记忆”。")
            return True
        choice = choose('这条建议符合你的习惯吗？', ['确认记住', '不采用这条建议', '以后再说'],
                        selected=2, details=[options[selected]])
        if choice not in (0, 1):
            return True
        item = items[selected]
        try:
            call(f"/memories/{item['id']}/{'confirm' if choice == 0 else 'dismiss'}", method='POST')
        except HTTPError as error:
            if error.code != 409:
                raise
            error.close()
            display('建议或已有记忆发生了变化。这次没有修改记忆。可以说“查看个人记忆”或“查看记忆建议”重新核对。')
            return True
        display(f"已确认记忆 #{item['id']}，适用范围为{item['label']}。" if choice == 0 else '已忽略这条建议。')
        return True
    if operation == 'project_rule':
        if not project_key:
            display('当前没有打开项目。请先打开对应的项目，再告诉我希望保留的做法。其他对话的偏好没有改变。')
            return True
        display('只会在当前项目保存新要求，已有的全局偏好仍然保留。')
        rule = (ask('希望在这个项目里怎么做？留空取消 › ') or '').strip() if ask else ''
        if not rule or choose('仅在当前项目记住这条要求吗？', ['仅用于当前项目', '取消'], selected=1,
                              details=[rule.translate(TERMINAL_CONTROLS)]) != 0:
            display('没有修改记忆。')
            return True
        payload = remember_request('请记住，只在当前项目里，' + rule, project_key=project_key)
        if not payload or payload['scope'] != str(project_key):
            raise ValueError('没有确认项目范围，未保存。')
        payload['scope'] = call(memory_query('', project_key=project_key))['scope']
        if ':project:' not in payload['scope']:
            raise ValueError('没有确认项目范围，未保存。')
        result = _store_preference(payload, call, choose, display)
        if result is not None:
            display(f"已在当前项目保存记忆 #{result['id']}。")
        return True
    if operation in ('backup_on', 'backup_off'):
        enable = operation == 'backup_on'
        if enable:
            display('每天运行时空闲后备份聊天、记忆、任务和知识库到本机。已删除内容可能仍在旧副本里。')
            display('保留最近 7 天、4 周、6 个月各期的副本，自动清理更早的自动副本。手动备份不受影响。')
            if choose('开启本机自动备份吗？', ['开启自动备份', '先不开启'], selected=1) != 0:
                display('自动备份设置未改变。')
                return True
        call('/runtime/automatic-backup', method='PUT', body={'enabled': enable})
        display('已开启自动备份。稍后说“查看备份状态”可检查结果。' if enable else '已关闭自动备份。已有副本仍保留在本机。')
        return True
    if operation == 'storage':
        report = call('/runtime/doctor?storage=true')['confirmed'].get('database', {})
        status = report.get('status')
        if status == 'readable':
            display('本机数据库可以读取，快速检查通过。')
            for label, value in storage_fields(report):
                display(f'{label} · {value}')
        elif status == 'busy':
            display('本机数据库正忙，暂时无法检查。请稍后再试，先不要恢复备份。')
        elif status == 'full':
            display('本机存储空间不足。请先腾出空间，保留 Outpost 数据文件，然后再检查。')
        else:
            display('未能确认本机数据是否正常。请保留原始文件，检查访问权限和可用备份，先不要覆盖数据。')
        return True
    if operation == 'classification':
        if not project_key:
            display('请先打开对应的项目，再说“查看项目分类”。')
            return True
        query = urlencode({'project_key': project_key})
        data = call('/skills/learning-status?' + query)
        if target == 'retry':
            _retry_classification(data, project_key, call, choose, display)
            return True
        if target == 'reset':
            workflow = data.get('project_workflow')
            if not workflow:
                display('当前项目没有已生效的默认分类，无需撤销。')
                return True
            choice = choose(f'撤销当前项目的默认分类“{_WORKFLOW_NAMES[workflow]}”？',
                            ['撤销默认分类', '保留原样'], selected=1,
                            details=[str(project_key).translate(TERMINAL_CONTROLS),
                                     '只影响新任务。历史成果、已有会话和技能绑定都保留。',
                                     '项目学习设置保持不变，以后可能根据新任务再次提出建议。'])
            if choice != 0:
                display('已保留原来的项目分类。')
                return True
            try:
                call('/runtime/project-workflow/reset?' + query, method='POST',
                     body={'expected': workflow, 'revision': data['workflow_revision']})
            except HTTPError as error:
                if error.code not in (404, 409):
                    raise
                display('项目分类已变化，本次没有撤销。请重新查看项目分类。')
                return True
            display('已撤销当前项目的默认分类。新任务不再沿用它，历史成果仍保留。')
            return True
        proposal = _show_classification(data, display)
        if not proposal:
            if not data.get('project_workflow'):
                display('当前项目还没有待确认的分类建议。可以说“这个项目学到了什么”查看进度。')
            return True
        options = [key for key in proposal['options'] if key in _WORKFLOW_NAMES]
        if not options:
            display('项目已暂停记录经验，暂时无法确认分类。')
            return True
        labels = [_WORKFLOW_NAMES[key] + ('（建议）' if key == proposal['candidate'] else '') for key in options]
        choice = choose('以后这个项目默认按哪类任务处理？', labels + ['暂不决定'], selected=len(labels),
                        details=[str(project_key).translate(TERMINAL_CONTROLS),
                                 '确认后，这次成果会按所选类型记录，后续任务可使用这个分类。不会开启额外权限。'])
        if choice not in range(len(options)):
            display('已保留建议，项目分类没有变化。')
            return True
        selected = options[choice]
        try:
            call(f"/runtime/tasks/{proposal['task_id']}/classification?{query}", method='PUT', body={'workflow': selected})
        except HTTPError as error:
            if error.code not in (404, 409):
                raise
            display('建议或项目设置有变化，本次没有保存。请重新查看项目分类。')
            return True
        display(f'已确认当前项目的默认分类为“{_WORKFLOW_NAMES[selected]}”。')
        return True
    if operation == 'learning':
        if not project_key:
            display('当前没有打开项目。进入项目后再问“这个项目学到了什么”。')
            return True
        show_project_learning(project_key, call, display)
        return True
    if operation == 'recent_stop':
        items = call('/main-conversation/memories/last-recall').get('items', [])
        if not items:
            display('上次回复没有可核对的个人偏好。没有修改记忆。可以告诉我具体想改什么。')
            return True
        options = [item['text'].translate(TERMINAL_CONTROLS) for item in items]
        display('这些偏好曾发给模型，无法确定哪条影响了回答。停用后，所有使用该偏好的新对话都会受影响，历史仍保留。')
        index = choose('想停用哪条偏好？', options + ['都不是，保留原样'], selected=len(items))
        if index not in range(len(items)):
            display('没有修改记忆。可以直接告诉我以后希望怎么做。')
            return True
        call(f"/memories/{items[index]['id']}/disable", method='POST')
        display('已停用这条偏好。从下一条消息起不再作为个人记忆使用。原来的聊天记录仍保留。')
        return True
    if operation == 'recall':
        data = call('/main-conversation/memories/last-recall' + (f'?before={message_id}' if message_id else ''))
        record = data['record']
        if not record:
            display('当前对话的上一条消息没有可核对的个人记忆使用记录。')
            return True
        display(f"上次回复可用 {record['available']} 条个人记忆，筛选后 {record['selected']} 条，"
                f"实际发给模型 {record['sent']} 条，约 {record['estimated_tokens']} Token。")
        stats = record.get('diagnostics') or {}
        if stats.get('history_count'):
            display(f"这次还发了旧回复，可能包含 {stats['history_count']} 条记忆的内容。上面的次数只统计直接读取。")
        if stats.get('unverified_replies'):
            display(f"有 {stats['unverified_replies']} 条旧回复缺少记忆使用记录，已跳过。仍可在本机查看原文。")
        if stats.get('hidden_replies'):
            display(f"有 {stats['hidden_replies']} 条旧回复关联的记忆已不可用，这次没有发给模型。原文仍在聊天记录里。")
        if stats.get('read_failed'):
            display('当时没能读取个人记忆，这次回复没有使用这部分资料。')
        if stats.get('token_budget'):
            display(f"个人记忆预算上限约 {stats['token_budget']} Token（另有 {stats.get('byte_budget', stats.get('limit_bytes', 0))} 字节安全上限），实际费用以模型账单为准。")
        reasons = [(stats.get('unrelated'), '与问题无关'), (stats.get('weaker'), '相关性较低'),
                   (stats.get('older'), '较早的间接相关记录'), (stats.get('duplicate'), '内容重复'), (stats.get('budget'), '超过记忆预算'),
                   (stats.get('context_trimmed', record['selected'] - record['sent']), '对话空间不足')]
        if omitted := [f'{count} 条{label}' for count, label in reasons if count]:
            display('没有发送的原因：' + '、'.join(omitted) + '。')
        labels = {'core': '通用交流偏好', 'condition': '符合这条偏好的适用条件', 'exact': '原文或代号匹配',
                  'keyword': '与问题有相同关键词', 'topic': '和问题属于同一主题',
                  'legacy': '沿用已有设置', 'interest': '与兴趣有关'}
        for item in data['items']:
            why = labels.get(item.get('reason'))
            suffix = f' · {why}' if why else ''
            display(f"  #{item['id']}  {item['text']}{suffix}".translate(TERMINAL_CONTROLS))
        if len(data['items']) < record['sent']:
            display('部分记忆现在已不可用或未共享，内容已隐藏。')
        if record['sent']:
            display('这里只能确认发送了哪些记忆，无法判断模型实际采纳了哪一条。')
        return True
    if operation == 'check':
        report = call('/main-conversation/memories/check')
        display(f"已检查本机个人记忆 {report['checked']} 条，包含微信专用偏好。没有修改任何记录。")
        if not report['items']:
            display('没有发现明显的重复、冲突、过期或来源问题。' if report['checked'] else '目前还没有已确认的个人记忆。')
        for item in report['items']:
            scope = '微信专用' if item['scope'] == 'channel:wechat' else '全局'
            display(f"  {scope} · {item['kind']} · " + '、'.join(f'#{i}' for i in item['ids']))
        if report['items']:
            display(f"可以说“查看记忆 {report['items'][0]['ids'][0]} 的来源”核对原话。")
        return True
    if operation == 'profile':
        _show_profile(call('/main-conversation/memories/profile?view=' + target), target, display)
        return True
    if operation in ('wechat_enable', 'wechat_disable'):
        path = '/main-conversation/memories/wechat'
        if operation == 'wechat_disable':
            call(path, method='PUT', body={'mode': 'off'})
            display('已关闭微信记忆共享。已有聊天记录仍保留。')
            return True
        policy = call(path)
        choice = choose(f"允许微信共享会话 #{policy['session']} 的 {policy['model']} 读取哪些记忆？".translate(TERMINAL_CONTROLS),
                        ['只用微信专用偏好', '同时使用全局和微信专用偏好', '取消，保持原设置'], selected=2,
                        details=['包括今后新增的已确认偏好与反馈。回复会保留在共享聊天中。',
                                 '重新共享或换绑后需再次授权。可说“关闭微信记忆共享”。'])
        if choice not in (0, 1):
            display('微信记忆共享设置没有变化。')
            return True
        call(path, method='PUT', body={'mode': ('channel', 'combined')[choice], 'epoch': policy['epoch'],
                                      'expected_identity': policy['memory_identity']})
        display('已允许微信使用专用偏好。' if choice == 0 else '已允许微信使用全局和微信专用偏好。')
        return True
    if operation in ('enable', 'disable'):
        body = {'enabled': operation == 'enable'}
        if body['enabled']:
            policy = call('/main-conversation?limit=1')['memory_sharing']
            profile = call('/main-conversation/memories/profile?view=companion')
            if profile['memory_identity'] != policy['memory_identity']:
                display('聊天模型已变化，请重新核对。')
                return True
            items = profile['items']
            mode = choose(f"允许 {policy['model']} 使用哪些个人记忆？".translate(TERMINAL_CONTROLS),
                          ['总会话和主动聊天都只用所选版本', '总会话使用当前和今后全局偏好与反馈，主动聊天仅用所选版本',
                           '取消本次修改'], selected=2)
            if mode not in (0, 1):
                display('共享设置没有变化。')
                return True
            body['selected_only'] = mode == 0
            selected = {item['id'] for item in items if item['shared']}
            while items:
                labels = [('✓ ' if item['id'] in selected else '  ') + item['text'] for item in items]
                index = choose('主动聊天只共享勾选的当前版本。选择条目切换，全部取消可撤回。',
                               ['确认保存', '取消本次修改', *labels], selected=1)
                if index is None or index == 1:
                    display('共享设置没有变化。')
                    return True
                if index == 0:
                    break
                selected.symmetric_difference_update({items[index-2]['id']})
            if not selected and mode == 0:
                body = {'enabled': False}
            body['companion_ids'] = sorted(selected)
            body['expected_identity'] = policy['memory_identity']
        result = call('/main-conversation/memories/sharing', method='PUT', body=body)
        display('已开启个人记忆共享。可以随时说“关闭记忆共享”。' if result['sharing'] else '已关闭记忆共享。本机记忆仍保留。')
        return True
    def show_history(number):
        versions = call(f'/memories/{number}/personal-history')['items']
        display(personal_history_text(versions, number, history=operation == 'history'))
        return True

    if operation in ('source', 'history') and target:
        return show_history(int(target))
    now = datetime.now(timezone.utc).timestamp()
    browsing = operation in ('source', 'history', 'delete', 'archive', 'compare_versions')
    scopes = ['global']
    if operation == 'wechat_list':
        scopes = ['channel:wechat']
    elif operation != 'list':
        scopes.append('channel:wechat')
    rows = []
    for scope in scopes:
        query = '/memories?scope=' + scope + ('' if browsing else '&status=confirmed')
        rows.extend(r for r in call(query)['items'] if r['category'] in ('user', 'feedback')
                    and (r['status'] in ('confirmed', 'disabled') if browsing else
                         r['expires_at'] is None or r['expires_at'] > now))
    covered = overrides(rows, now)
    def label(r):
        suffix = ''
        if r['expires_at'] is not None and r['expires_at'] > now:
            suffix = datetime.fromtimestamp(r['expires_at']).strftime('（%Y-%m-%d %H:%M 失效）')
        if browsing:
            if r['status'] == 'disabled':
                suffix = '（已停用）'
            elif r['expires_at'] is not None and r['expires_at'] <= now:
                suffix = '（已过期）'
        if r['id'] in covered:
            suffix += f"（暂由 #{covered[r['id']]['id']} 代替）"
        elif overridden_id(r.get('key', '')) and r.get('status') == 'confirmed' and (r['expires_at'] or 0) > now:
            suffix += f"（限时生效，结束后恢复仍有效的 #{overridden_id(r['key'])}）"
        if r.get('scope') == 'channel:wechat':
            suffix += '（微信专用）'
        return f"#{r['id']}  {r['value']}{suffix}".translate(TERMINAL_CONTROLS)
    if operation == 'compare_versions':
        matches = candidates(rows, target, browsing=True)
        if not matches:
            display('没有找到相关的个人偏好，无法确定以前和现在的区别。可以说“查看记忆历史”选一条核对。')
            return True
        current, previous, suspended = [], [], []
        for row in reversed(matches):
            if row['status'] == 'disabled' or (row['expires_at'] is not None and row['expires_at'] <= now):
                previous.append(row)
            elif row['id'] in covered:
                suspended.append(row)
            else:
                current.append(row)
        for title, group in [('现在生效', current), ('暂时被替代', suspended), ('以前的记录', previous)]:
            if not group and group is suspended:
                continue
            display(title + (' · 没有可查记录' if not group else ''))
            for row in group[:10]:
                stamp = row.get('recorded_at')
                when = datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M') if stamp is not None else '记录时间未知'
                display(f'  {when}  {label(row)}')
            if len(group) > 10:
                display(f'  共 {len(group)} 条，只显示最近记录的 10 条。')
        return True
    if operation == 'archive':
        archived = []
        for row in candidates(rows, target, browsing=True):
            disabled = row['status'] == 'disabled'
            expired = row['expires_at'] is not None and row['expires_at'] <= now
            if replacement == '停用' and not disabled:
                continue
            if replacement == '过期' and not expired:
                continue
            if disabled or expired:
                archived.append(row)
        if not archived:
            display('没有找到符合条件的旧偏好。可以说“查看个人记忆”了解现在的设置。')
            return True
        display('以下旧偏好只在本机查看，不会重新启用。')
        for row in sorted(archived, key=lambda item: item['id'], reverse=True)[:20]:
            display(label(row))
        if len(archived) > 20:
            display(f'共 {len(archived)} 条，显示最近记录的 20 条。可以说“查看以前的偏好里关于称呼的记录”。')
        return True
    if operation == 'edit':
        if target:
            rows = candidates(rows, target)
        if not rows:
            display('还没有可修改的个人记忆。可以说“请记住，以后回答先给结论”。')
            return True
        index = choose('想修改哪条记忆？', [label(r) for r in rows] + ['取消'], selected=0)
        if index not in range(len(rows)):
            return True
        row = rows[index]
        if ask is None:
            display(f"可以说“把记忆 #{row['id']} 改成……”并补上完整的新要求。")
            return True
        display('原来的内容 · ' + label(row))
        replacement = (ask('输入完整的新要求，留空取消 › ') or '').strip()
        if not replacement:
            display('个人记忆没有变化。')
            return True
        operation, target = 'correct', f"记忆 #{row['id']}"
    if operation in ('list', 'wechat_list'):
        title = '个人记忆' if operation == 'list' else '微信专用记忆'
        display('本机已确认的' + title + '\n' + '\n'.join(map(label, rows)) if rows else f'还没有生效的{title}。')
        return True
    rows = candidates(rows, target)
    if not rows:
        display('没有找到对应的个人记忆。可以说“查看个人记忆”，再按编号操作，例如“停用记忆 #2”。')
        return True
    if operation in ('source', 'history'):
        index = choose('想了解哪条个人记忆？', [label(r) for r in rows] + ['取消'], selected=0)
        if index is None or index == len(rows):
            display('已取消查看。')
            return True
        return show_history(rows[index]['id'])
    if operation == 'correct':
        change = remember_request('记住' + replacement)
        if not change or change['scope'] != 'global':
            raise ValueError('更正不能改变记忆的适用范围。')
        replacement = change['text']
        new_value = replacement if re.search(r'记忆|#', target) else f'{target}为{replacement}'
        title = f'将哪条个人记忆改为“{new_value}”？'
        if change['expires_at']:
            title += datetime.fromisoformat(change['expires_at']).astimezone().strftime(' 新期限至 %Y-%m-%d %H:%M')
    elif operation == 'delete':
        title = '想忘掉哪条个人记忆？选中后可先查看影响。'
    else:
        title = '停用哪条个人记忆？历史对话和记录会保留。'
    index = choose(title.translate(TERMINAL_CONTROLS), [label(r) for r in rows] + ['取消'], selected=len(rows))
    if index is None or index == len(rows):
        display('个人记忆没有变化。')
        return True
    row = rows[index]
    if operation == 'delete':
        path = f"/memories/{row['id']}/personal-removal"
        preview = call(path)
        versions = preview['items']
        options = [f"只删除 #{row['id']} 这版（关联 {preview['selected_skill_count']} 个技能版本）"]
        if len(versions) > 1:
            options.append(f"删除下面列出的全部 {len(versions)} 版（关联 {preview['skill_count']} 个技能版本）")
        options.append('取消，保留原样')
        details = [label(item) for item in versions] + [
            '所选版本的正文将从个人记忆中清除，保留编号和审计信息。相关技能需复核。',
            '不清理聊天、原文、备份或其他副本，已发给模型的内容无法收回。']
        choice = choose('确认忘掉哪些内容？', options, selected=len(options) - 1, details=details)
        if choice not in range(len(options) - 1):
            display('已取消删除。')
            return True
        result = call(path, method='POST', body={'revision': preview['revision'], 'all_versions': choice == 1})
        display(f"已清除 {len(result['deleted_ids'])} 版个人记忆。聊天记录仍保留。")
    elif operation == 'forget':
        call(f"/memories/{row['id']}/disable", method='POST')
        display('已停用这条记忆。新对话不再从个人记忆中读取它。')
    else:
        result = call(f"/memories/{row['id']}", method='PUT', body=dict(key=row['key'], scope=row['scope'],
                      kind=row['kind'], text=new_value,
                      expires_at=change['expires_at'] or (datetime.fromtimestamp(row['expires_at'], timezone.utc).isoformat() if row['expires_at'] else None)))
        display(f"已更正个人记忆 #{result['id']}，旧版本已停用。")
    return True


_WORKFLOW_NAMES = {'research': '常规任务', 'weekly': '周报任务'}


def _retry_classification(data, project_key, call, choose, display):
    from .terminal import TERMINAL_CONTROLS

    if data.get('classification') or data.get('project_workflow'):
        _show_classification(data, display)
        display('无需重新调用模型。可以说“查看项目分类”。')
        return
    retry = data.get('classification_retry')
    if not retry:
        if data.get('classification_stop') == 'context_limit':
            display('原任务输入太长。请用更短的说明新建任务。')
        elif data.get('classification_stop'):
            display('暂时无法确认任务来源或模型授权。请检查当前项目的学习设置。没有发送材料。')
        else:
            display('当前项目没有需要重试的分类。')
        return
    choice = choose(f"重新判断任务 #{retry['task_id']} 的分类？", ['调用一次模型', '暂不重试'], selected=1,
                    details=[str(project_key).translate(TERMINAL_CONTROLS),
                             f"{_WORKFLOW_NAMES[retry['source']]} · {retry['model']}".translate(TERMINAL_CONTROLS),
                             '只发送这项任务的第一条用户输入用于分类。建议需要你另行确认，原任务不会重做。'])
    if choice != 0:
        display('已取消重试，没有发送材料。')
        return
    try:
        result = call('/runtime/project-workflow/retry?' + urlencode({'project_key': project_key}), method='POST',
                      body={'revision': retry['revision'], 'allow_model_review': True})
    except HTTPError as error:
        if error.code == 502:
            display('这次没有得到可用的分类建议。原成果已保留，没有继续重试。')
        elif error.code in (404, 409):
            display('当前任务忙碌或授权、状态已变化。请稍后重新查看项目学习进度。')
        else:
            raise
        return
    display(f"建议归为“{_WORKFLOW_NAMES[result['candidate']]}”。还没有生效，可以说“查看项目分类”核对。")


def _show_classification(data, display):
    if workflow := data.get('project_workflow'):
        display(f'当前项目的默认分类为“{_WORKFLOW_NAMES[workflow]}”。选错了可以说“撤销项目分类”。')
    elif proposal := data.get('classification'):
        name = _WORKFLOW_NAMES[proposal['candidate']]
        display(f"根据任务 #{proposal['task_id']}，建议把这个项目归为“{name}”。尚未生效。")
        return proposal


def show_project_learning(project_key, call, display):
    from .terminal import TERMINAL_CONTROLS

    data = call('/skills/learning-status?' + urlencode({'project_key': project_key}))
    display('当前项目的学习进度 · ' + str(project_key).translate(TERMINAL_CONTROLS))
    if _show_classification(data, display):
        display('可以说“查看项目分类”，选择合适的类型或暂不决定。')
    if reason := data.get('classification_stop'):
        explanation = {
            'authorization_changed': '分类时授权发生了变化',
            'dispatch_budget_exhausted': '当时没有可用的模型调用额度',
            'invalid_model_output': '模型返回的分类结果无法识别',
            'model_call_failed': '当时未能完成模型调用',
            'context_limit': '输入太长，超出了模型可处理的范围',
            'state_changed': '任务状态或可用分类发生了变化',
        }.get(reason, '授权或任务状态发生了变化')
        display(f'有一项已完成的工作未能自动分类。{explanation}。成果仍保留，系统不会自动重试这次分类。')
        if data.get('classification_retry'):
            display('需要时可以说“重试项目分类”，确认后才会调用一次模型。')
    stages = {'awaiting_evaluation': '等待补充评测材料', 'trial_frozen': '已确定评测范围',
              'queued': '排队中', 'running': '正在整理', 'candidate_ready': '候选已生成，等待评测',
              'evaluating': '已送交评测，请核对评测结果', 'published': '已发布', 'no_change': '未修改技能',
              'failed': '整理失败，请核对诊断', 'interrupted': '整理中断', 'rejected': '已关闭'}
    if data.get('memory_suggestions'):
        display(f"有 {data['memory_suggestions']} 条项目记忆建议等待你确认。确认前不会用于新任务。可以说“查看记忆建议”。")
    for group in data['sources']:
        display(f"{group['name']} · 观察 {group['total']} 条，其中通过审查且已验收 {group['accepted']} 条")
        if 'observe' in group:
            settings = [('记录工作经验', 'observe'), ('提炼候选', 'extract'), ('自动发布', 'publish')]
            display('  ' + ' · '.join(name + ('已开启' if group[key] else '已关闭') for name, key in settings))
            if not group['observe']:
                display('  已暂停记录新经验，之前的记录仍可查看。')
            elif not group['batches']:
                display('  同类工作需要至少 3 份不同的输入，其中至少 2 份成果经你验收。还要通过独立审查，重复提交不累计。')
            elif not group['extract']:
                display('  暂停生成新候选，已收集的经验仍保留。')
        if group.get('unreviewed'):
            display(f"  有 {group['unreviewed']} 条还没经过独立审查，即使你已验收，也暂时不计入。")
        if not group['batches'] and (closest := group.get('closest')) and closest['unique']:
            missing = max(0, 3 - closest['unique'])
            approvals = max(0, 2 - closest['accepted'])
            display(f"  最接近要求的一组有 {closest['unique']} 份不同材料，其中 {closest['accepted']} 份你已验收。")
            if closest['repeats']:
                display(f"  这组有 {closest['repeats']} 份重复材料，只按不同的内容计算。")
            if missing:
                display(f'  还差 {missing} 份同类新材料，成果需通过独立审查。')
            if approvals:
                display(f'  还需你认可 {approvals} 份成果，可以是新材料的成果。只验收你满意的内容。')
        for batch in group['batches']:
            stage = stages.get(batch['status'], '进度待核对')
            display(f"  批次 #{batch['id']} · {stage} · {batch['count']} 条依据")
            if batch['status'] == 'awaiting_evaluation':
                display('  已收集到足够的同类经验。接下来需要用没参与提炼的新例子检验效果，技能还未生效。')
    if not any(group['total'] for group in data['sources']):
        display('当前没有可用的学习记录。验收只表示你认可了成果，未接入技能学习的普通任务不会计入。')
    if not any(group['batches'] for group in data['sources']):
        display('目前没有可显示的经验批次。普通聊天或单次验收不会自动生成技能。')
    display('本次只查看进度。想回顾自己认可过的做法，可以问“哪些做法反复有效？”')
