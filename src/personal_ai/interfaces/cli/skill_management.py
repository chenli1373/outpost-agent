"""将用户填写的管理参数交给现有授权入口，不在客户端执行安装。"""

import json
from pathlib import Path


# 外部文本只作展示，不允许向终端发送控制序列。
_CONTROLS = dict.fromkeys((set(range(32)) - {9, 10}) | set(range(127, 160)))


def authorize_skill_management(call_api, path, action):
    endpoint = f'{path}/skill-management'
    if action == 'status':
        print(json.dumps(call_api(endpoint), ensure_ascii=False, indent=2).translate(_CONTROLS))
        return
    if action == 'approve':
        proposals = [item for item in call_api(endpoint)['items'] if item['status'] == 'proposed']
        if not proposals:
            print('没有待确认的提案。')
            return
        print(json.dumps(proposals, ensure_ascii=False, indent=2).translate(_CONTROLS))
        number = input('输入要确认的提案编号（留空取消） > ').strip()
        proposal = next((item for item in proposals if item['id'] == number), None)
        if proposal is None:
            print('未选择有效提案，本次未授权。')
            return
        print('确认仅授权上述固定操作；安装不代表已启用。')
        if input('确认授权？[y/N] ').strip().lower() != 'y':
            return
        call_api(endpoint, method='POST', body={'operation': proposal['operation'],
            'arguments': proposal['arguments'], 'proposal_id': number, 'confirm': True})
        print('提案已授权。用 /skill-manage run 执行，status 查询原请求。')
        return
    if action == 'run':
        requests = call_api(endpoint)['items']
        if any(item['status'] == 'running' for item in requests):
            print('仍有执行结果未确认的请求，请先查询状态，不恢复执行。')
            return
        if not any(item['status'] == 'authorized' for item in requests):
            print('没有待执行的已授权管理请求。')
            return
        if input('恢复当前任务执行已授权请求？[y/N] ').strip().lower() != 'y':
            return
        task = call_api(path)
        if task['status'] == 'completed':
            call_api(f'{path}/followup', method='POST', body={'prompt': '执行当前任务已经明确授权的 Skill 管理请求，报告实际结果；不要重复已完成操作。'})
        elif task['status'] == 'paused':
            call_api(f'{path}/resume', method='POST')
        else:
            print('当前任务不能恢复，请先查询任务状态。')
            return
        return True
    if action not in {'local', 'list', 'detail'}:
        print('用 /skill-manage local、list、detail 准备操作，status 查询原请求，run 恢复已授权任务。')
        return
    task = call_api(path)
    if task['status'] not in {'paused', 'completed'}:
        print('管理授权需要暂停或已完成的内置安装任务；本次未提交操作。')
        return
    arguments = {}
    if action == 'local':
        directory = input('Skill 本地目录（留空取消） > ').strip()
        if not directory:
            return
        arguments['directory'] = str(Path(directory).expanduser().absolute())
        category = input('类别 external / personal（默认 external） > ').strip() or 'external'
        if category not in {'external', 'personal'}:
            print('类别只能为 external 或 personal，本次未提交。')
            return
        arguments['personal'] = category == 'personal'
    elif action == 'detail':
        version = input('Skill 版本（留空取消） > ').strip()
        if not version:
            return
        arguments['version'] = version
    if action == 'local':
        alias = input('别名（留空沿用 Skill 名称） > ').strip()
        if alias:
            arguments['alias'] = alias
    operation = 'install_local' if action == 'local' else action
    body = {'operation': operation, 'arguments': arguments, 'confirm': True}
    print(('本次管理请求：\n' + json.dumps(body, ensure_ascii=False, indent=2)).translate(_CONTROLS))
    if action == 'local':
        print('安装仅保存待验版本，不自动启用；授权后仍由当前安装任务执行。')
    if input('确认授权这一项操作？[y/N] ').strip().lower() != 'y':
        return
    result = call_api(endpoint, method='POST', body=body)
    print(f"已授权请求 {result['request_id']}，尚未在客户端执行。用 /skill-manage run 恢复任务，status 查询结果。"
          .translate(_CONTROLS))
