"""旧收件箱的本机预览、确认与草稿回查。"""
import re

from .terminal import TERMINAL_CONTROLS


_OLD_BOX = re.compile(
    r'(?:请|帮我|麻烦|把|将|看看|查看|找找|找回|迁移|迁入|导入|复制|恢复|整理|一下)*'
    r'(?:旧版?|以前|之前|原来|老版?|V3)的?(?:收件箱|inbox)(?:里|中)?(?:的)?(?:文件|材料|资料|原件)?'
    r'(?:都)?(?:迁移|迁入|导入|复制|搬|找|转)?(?:到新收件箱|过来|回来|一下)?[吧呢。！？?]*', re.I)
_OLD_TICKET = re.compile(r'(?:请|帮我|打开|看看|查看|看一下)*旧工单\s*#?([1-9]\d{0,15})(?:的?草稿)?[。？?]?')


def handle_legacy_inbox(prompt, call_api, display):
    if match := _OLD_TICKET.fullmatch(prompt):
        ticket = call_api('/tickets/' + match[1])
        display(f"旧工单 #{match[1]} · {ticket['source']}".translate(TERMINAL_CONTROLS))
        draft = ticket.get('edited') or ticket.get('revision') or ticket.get('draft') or '这份工单还没有草稿。'
        display(draft.translate(TERMINAL_CONTROLS))
        return True
    if not _OLD_BOX.fullmatch(prompt):
        return False
    plan = call_api('/runtime/inbox/legacy')
    if plan['skipped']:
        display(f"有 {plan['skipped']} 份原件已变化或无法读取，已跳过。")
    if not plan['items']:
        display('没有需要迁入的旧原件。也可以把文件副本放进当前收件箱。')
        return True
    display('以下文件将复制到当前收件箱。旧原件和草稿保留，不会自动执行任务。')
    display('已绑定的微信私聊也能查到文件名。')
    for entry in plan['items']:
        label = '项目周报' if entry['workflow'] == 'weekly' else '资料研读'
        display(f"  {label} · 旧工单 #{entry['id']} · {entry['path']}".translate(TERMINAL_CONTROLS))
    if input(f"复制这 {len(plan['items'])} 份文件？输入“确认”继续，回车取消 › ").strip() not in {'确认', 'y'}:
        display('已取消，没有复制文件。')
        return True
    result = call_api('/runtime/inbox/legacy', method='POST', body={'confirmed': True, 'token': plan['token']})
    display(f"已复制 {result['copied']} 份。说“看看收件箱”就能找到。")
    if result['failed'] or len(plan['items']) == 50:
        display('还有文件需要核对，可以再说“看看旧收件箱”。')
    return True
