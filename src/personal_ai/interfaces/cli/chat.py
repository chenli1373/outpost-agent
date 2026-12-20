from builtins import print as plain_print
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import IncompleteRead
from io import StringIO
import json
import os
import re
import sys
from shlex import join as shell_join, split as shell_split
from pathlib import Path
from time import monotonic, perf_counter, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from unicodedata import normalize
from uuid import uuid4

from ...application import inbox_dialogue, document_routing as documents
from ...application.intent import parse as parse_intent
from ...application.conversation_intent import candidates as conversation_candidates
from ...application.desktop_documents import snapshot as document_snapshot
from ...application.inbox_mentions import has_inbox_filename, inbox_input_text
from ...policy.permissions import protected_project_path
from ...adapters.git_worktrees import git_branch_digest, worktree_roots
from ...artifacts.exports import export_runtime_artifact
from ...capabilities.network import DEEPSEEK_SEARCH_TOOL, WEB_FETCH_TOOL, validate_public_url
from ...capabilities.registry import PI_TOOL_BINDINGS
from ...domain.questions import model_question
from ...domain.calls import CORRECTABLE_READ_ERRORS, TRANSIENT_PROVIDER_ERRORS
from ...policy.tool_review import RUNTIME_SHELL_COMMANDS
from . import http_error_detail
from ...rsi.queries import approval_query, change_request, long_term_feedback, timing_query
from ...rsi.timing import timing_text
from .revision_approval import approval_request, review_skill_revision
from .rsi import progress_path, revision_api, plan_request, policy_request, repair_query, repair_text, manage_revision, experience_text, explanation_query, explanation_text, version_query, version_answer, progress_query, progress_text, quality_text, show_rsi_panel
from .handoff import handoff_intent, handle_handoff, select_version
from ...domain.work_versions import version_request
from ...domain.work_dialogue import answer_from_history, uses_current_directory
from .calendar import calendar_intent, show_calendar
from .project_watch import intent as watch_intent, show_watch
from .memory import show_project_learning, choose_practice, format_memories, manage_personal_memory, memory_query, storage_fields
from .skill_management import authorize_skill_management, show_installation_receipts
from .status import (format_account_balance, format_chat_activity, format_chat_footer, format_chat_status, format_context_usage, format_runtime_status,
                     format_turn_duration, runtime_status_guidance)
from .status_panel import ACTIVITY_TAB, PERMISSIONS_TAB, STORAGE_TAB, TASKS_TAB, show_status_panel
from .terminal import TERMINAL_CONTROLS as _TERMINAL_CONTROLS
from .navigation import counts, space_sessions
from .terminal import Composer, print_terminal_block, session_picker_lines


# Model output is text, not terminal control sequences.
_SKILL_REFRESH_SECONDS = 5
_LOOKUP_ERRORS = (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError)
_SKILL_SOURCE_SCOPES = {'local-source', 'project-source'}
_INBOX_RECEIPT_DATE = re.compile(
    r'「[^」]*」|“[^”]*”|"[^"]*"|`[^`]*`|'
    r'(今天|昨天|前天|上周)(?:刚)?(?:从(?:微信|电脑)(?:上|里)?)?'
    r'(?:收到|发来|发给你|放进|上传|投放|传来)(?:的)?'
)
_REFERENCE = re.compile(r'(?<!\S)@(?:"([^"\n]+)"|([^\s@"]+))')
_WEB_SCHEME = re.compile(r'https?://', re.IGNORECASE)
_WORK_TARGET = re.compile(r'^(?:"([^"\n]+)"|(\S+))\s+(\S.*)$', re.DOTALL)
_PERIODIC_ORDER = re.compile(r'^(?:请)?每(?:隔)?\s*([0-9]{1,6})\s*(秒|分钟|小时|天)(?:自动)?跟进(?:本|当前)?(?:项目)?进度'
                             r'[，, ]*(?:共|持续)\s*([0-9]{1,3})\s*次[。！!]?$')
_CHAT_BACK = frozenset({'先聊聊', '先聊聊，任务暂停', '先聊聊,任务暂停'})
_PAUSE_ORDER = re.compile(r'(?:请)?(?:先)?暂停(?:一下|当前任务)?[。！!.]?')
_CONTINUE_ORDER = re.compile(r'(?:continue|继续|接着做|继续(?:刚才的|当前)任务)[。！!.]?', re.IGNORECASE)
_CONTINUE_WRITING = re.compile(r'(?:请)?(?:继续写|接着写|续写)(?:[，,:：][ \t]*(?P<instruction>\S[\s\S]*))?[。！!.]?')
_EXISTING_MATERIAL_ORDER = re.compile(
    r'(?:请)?(?:继续|接着做)[，,：:][ \t]*(?:[^。！？\n]+?就)?(?:只)?用(?:已有|现有)资料[^\n]*')
_WECHAT_REQUEST = re.compile(r'^(?:请问|麻烦你|麻烦|请你|请|你|我想要|我想|我要|我需要|能不能|可不可以|可以|能)?(?:先)?(?:帮我|帮忙|给我)?')
_WECHAT_END = re.compile(r'(?:一下|可以吗|行吗|好吗|吧|呀|啊|呢|吗|哈)+$')
_WECHAT_ACTIONS = {
    'status': '查看连接、当前会话和排队状态',
    'bind': '用本人微信扫码绑定',
    'sessions': '列出手机可以切换的会话',
    'main': '让微信回到主会话',
    'share': '开放当前任务会话',
    'unshare': '撤回当前任务会话的共享',
    'share-main': '共享当前电脑主会话并切换',
    'unshare-main': '撤回电脑主会话共享',
    'files': '查看待确认的文件处理申请',
    'voice': '查看转写、朗读用量和回执',
    'reports': '查看当前任务的简报投递',
    'reports-on': '确认后开启定时简报推送',
    'reports-off': '停止简报推送和全文取回',
    'unbind': '解除当前微信绑定',
}


def _wechat_candidates(text):
    return [(name, len(name), hint) for action, hint in _WECHAT_ACTIONS.items()
            if (name := '/wechat ' + action).startswith(text)]


_WECHAT_INTENTS = {
    'reports-on': r'(?:把|将)?(?:本任务|当前任务|这个任务)?(?:的)?定时简报(?:自动)?(?:发|发送|推送)到微信|(?:开启|启用)微信简报推送',
    'reports-off': r'(?:停止|关闭|取消)(?:向)?微信(?:发送|推送)?(?:定时)?简报(?:推送)?',
    'reports': r'(?:查看|看看|查询)微信(?:定时)?简报(?:的)?(?:投递|推送|发送)(?:状态|记录)?',
    'share-main': r'(?:把|将)?(?:当前)?总会话(?:共享|开放|分享)给微信|(?:共享|开放|分享)(?:当前)?总会话给微信',
    'unshare-main': r'(?:停止|取消)(?:向|给)?微信共享(?:当前)?总会话|取消(?:总会话的微信共享|微信总会话共享)',
    'unshare': r'(?:停止|取消|撤回)(?:向|给)?微信共享(?:本会话|当前会话|这个会话)|(?:取消|撤回)(?:本会话|当前会话|这个会话)(?:的)?微信共享',
    'bind': r'(?:扫码)?(?:连接|绑定|接入|连上|连|绑定一下|连接一下)(?:我的|个人)?微信|(?:把|将)(?:我的|个人)?微信(?:连接|接入|绑定|连上|连起来)|(?:微信|绑定微信|连接微信)(?:绑定|连接)?二维码|(?:打开|显示|生成|获取)(?:微信|绑定微信|连接微信)(?:绑定|连接)?二维码|扫码(?:登录|连接|绑定)微信',
    'status': r'(?:(?:查看|看看|查查|检查|确认|看下|看)(?:一下)?)?微信(?:现在|目前)?(?:的)?(?:连接|绑定|接入)?状态|微信(?:现在|目前)?(?:是不是|有没有|是否|已经|已)?(?:连上|连接上|连好|连接好|绑定好|绑定成功|连接成功|绑定|接通)(?:了|没有|没)?|(?:看看|查查|检查|确认|看下|看)(?:一下)?微信(?:现在|目前)?(?:是否|有没有)(?:连上|连接上|连好|连接好|绑定好|绑定成功|连接成功|绑定|接通)(?:了|没有|没)?',
    'unbind': r'(?:断开|解除绑定|解绑|取消绑定|取消连接)(?:我的|个人)?微信(?:连接|绑定)?|微信(?:的)?(?:断开|解除绑定|解绑|取消绑定|取消连接)(?:连接|绑定)?|(?:断开|解除|取消)(?:我的|个人)?微信(?:的)?(?:连接|绑定)|(?:把|将)(?:我的|个人)?微信(?:断开|解绑|解除绑定)',
    'share': r'(?:把|将)(?:本会话|这(?:个|条)会话|当前会话)(?:共享|开放|分享)给微信|(?:给|在)微信(?:共享|开放|分享)(?:本会话|这个会话|当前会话)|(?:共享|开放|分享)(?:本会话|这个会话|当前会话)给微信',
    'sessions': r'微信(?:端|上|里)?(?:有|能用|可用|可以切换到)?(?:哪些|什么)(?:可用|已共享)?会话|(?:(?:查看|看看|列出|显示)(?:一下)?)?微信(?:端|上|里)?(?:的)?(?:可用|已共享)?会话列表|(?:列出|查看|看看)(?:一下)?微信(?:端|上|里)?(?:的)?(?:可用|已共享)?会话',
    'main': r'(?:让|把|将)?微信(?:端|上|里)?(?:切回|切换回|切到|切换到|回到|返回|回)(?:微信(?:端)?的?)?(?:总|主)会话|(?:切回|切换回|切到|回到|返回|回)微信(?:端)?的?(?:总|主)会话',
}


_WECHAT_STATUS_QUERY_WORDS = (
    '检查', '查看', '看看', '查下', '查一下', '确认', '问下', '问一下', '了解',
    '现在', '当前', '是否', '有没有', '是不是', '能否', '能不能', '怎么样', '如何',
)
_WECHAT_STATUS_MARKERS = (
    '状态', '情况', '正常', '在线', '收消息', '收到消息', '连上', '连接', '链接', '联接',
    '绑定', '接入',
)


def _looks_like_wechat_status(text):
    """用宽松的本地词义组合兜住自然表达和轻微错别字。"""
    if '微信' not in text:
        return False
    has_query = any(word in text for word in _WECHAT_STATUS_QUERY_WORDS)
    has_marker = any(word in text for word in _WECHAT_STATUS_MARKERS)
    has_question = any(mark in text for mark in ('吗', '么', '呢', '没', '没有', '了吗', '好不好'))
    question_like = has_question or any(word in text for word in ('是否', '有没有', '是不是', '能否', '能不能'))
    # “检查微信的链按状态”即使把“连接”写错，仍有“检查 + 微信 + 状态”，应按状态查询处理。
    if '状态' in text or '情况' in text:
        return has_query or question_like
    # 仅有“连接微信后，帮我看看项目”不能误判为状态查询；没有问题词时，
    # 必须出现更明确的在线/正常/收消息等状态表达。
    strong_marker = any(word in text for word in ('正常', '在线', '收消息', '收到消息', '连上', '连好', '连接好', '绑定好', '绑定', '接入'))
    return has_marker and (question_like or (has_query and strong_marker))


def _wechat_loose_intent(text):
    """为自然语言控制提供关键词组合兜底，避免必须照抄示例句。"""
    if '微信' not in text:
        return None
    # 复合请求交给普通聊天/模型，避免“连接微信后再帮我看项目”被截断成绑定操作。
    if any(word in text for word in ('后再', '然后', '之后', '并且', '顺便', '另外', '后')):
        return None
    has = lambda *words: any(word in text for word in words)
    share = has('共享', '分享', '开放')
    revoke = has('停止', '取消', '撤回', '关闭')
    current_session = has('本会话', '当前会话', '这个会话', '这条会话')
    total_session = has('总会话', '主会话')

    if total_session and share and revoke:
        return 'unshare-main'
    if total_session and share:
        return 'share-main'
    if current_session and share and revoke:
        return 'unshare'
    if current_session and share:
        return 'share'
    if has('简报', '推送') and has('微信'):
        if revoke:
            return 'reports-off'
        if has('开启', '启用', '打开', '发送', '发到', '推送到'):
            return 'reports-on'
        if has('查看', '看看', '查询', '状态', '记录'):
            return 'reports'
    if has('会话列表', '可用会话', '哪些会话', '什么会话', '切换会话'):
        return 'sessions'
    if total_session and has('切回', '回到', '返回', '切换到'):
        return 'main'
    if has('文件申请', '文档申请', '上传申请'):
        return 'files'
    if has('语音', '转写', '朗读', '用量') and has('查看', '看看', '查询', '状态', '记录'):
        return 'voice'
    if has('解绑', '解除绑定') or (has('取消', '断开', '停止') and has('绑定', '连接')):
        return 'unbind'
    if has('二维码', '扫码', '绑定', '接入', '连接', '连上', '接上', '连') and not has('状态', '情况', '正常', '在线'):
        return 'bind'
    return None


def _wechat_intent(prompt):
    # Match complete requests so that explanations, negations and compound tasks stay in chat.
    if '\n' in prompt or '\r' in prompt or len(prompt) > 100:
        return None
    text = re.sub(r'[^\S\r\n]+', '', normalize('NFKC', prompt)).rstrip('。.!！?？')
    text = _WECHAT_REQUEST.sub('', text, count=1).lstrip(',，')
    text = _WECHAT_END.sub('', text)
    if text in {'解绑', '解绑一下', '取消绑定', '断开连接'}:
        return 'unbind'
    # Short status questions are common in the CLI. They should not fall
    # through to the model, regardless of whether the user is in daily chat
    # or the work hub.
    if text in {'检查连接状态', '查看连接状态', '连接状态', '检查微信状态', '查看微信状态'}:
        return 'status'
    # 共享候选层只负责召回；否定、方法询问和低置信度不进入控制分支。
    for candidate in conversation_candidates(text):
        if candidate.domain != 'wechat' or candidate.has_negation or candidate.is_how_to_question:
            continue
        if candidate.confidence < .80:
            continue
        shared_actions = {'connection_status': 'status', 'unbind': 'unbind', 'bind': 'bind',
                          'reports_on': 'reports-on', 'reports_off': 'reports-off',
                          'reports': 'reports', 'share_main': 'share-main',
                          'unshare_main': 'unshare-main', 'share': 'share', 'unshare': 'unshare',
                          'sessions': 'sessions', 'main': 'main'}
        if candidate.action in shared_actions:
            return shared_actions[candidate.action]
    if _looks_like_wechat_status(text):
        return 'status'
    if loose := _wechat_loose_intent(text):
        return loose
    if re.fullmatch(r'(?:查看|看看|列出|查询)?微信(?:文档|文件)(?:上传)?申请', text):
        return 'files'
    if match := re.fullmatch(r'(批准|同意|拒绝)微信(?:文档|文件)(?:上传)?申请#?([0-9]{1,12})', text):
        return 'files ' + ('deny' if match[1] == '拒绝' else 'approve') + ' ' + match[2]
    if '微信' not in text:
        return None
    return next((action for action, pattern in _WECHAT_INTENTS.items() if re.fullmatch(pattern, text)), None)
_RETRYABLE_TASK_STATES = {'blocked', 'failed', 'cancelled', 'context_limit', 'output_limit'}
_TASK_LABELS = {'running': '进行中', 'paused': '已暂停', 'completed': '已完成', 'blocked': '受阻',
                'awaiting_user': '待确认', 'interrupted': '已中断', 'failed': '失败', 'cancelled': '已取消',
                'context_limit': '上下文超限', 'output_limit': '输出达上限', 'iteration_limit': '回合达上限'}
_TASK_ACTIONS = {'confirm_tool': ('确认工具结果', '/resolve 核对结果'),
                 'approve_write': ('审批文件覆盖', '/approve 查看改动'),
                 'authorize_tool': ('授权工具', '/authorize 查看授权'),
                 'first_prompt': ('等待首次指令', '输入任务要求'),
                 'recover': ('等待接管', '/recover 接管任务')}



def _trust_answer(answer):
    answer = answer.strip().rstrip('。！')
    if answer in ('1', '始终信任'):
        return 0
    if answer in ('2', '仅本次信任', '只允许这次', '仅这次', '只这次', '就这一次', '仅此一次', '只允许一次', '这次允许'):
        return 1
    return None


def _delivered_files(artifacts):
    """按产物生成顺序取最近一条回复对应的已归档文件，合并同路径的多次修改。"""
    files = {}
    completed = None
    for item in artifacts:
        if item['kind'] == 'runtime_response':
            completed, files = files, {}
        elif path := item.get('archive_path'):
            files[path] = None
    return tuple(files if completed is None else completed)


def _followup_options(task):
    """Return a reason and the available in-session action, or None for direct followup."""
    status = task['status']
    reason = (task.get('attempts') or [{}])[-1].get('reason')
    if task.get('session_deleted_at'):
        return '原会话已删除', None
    if task['mode'] != 'interactive':
        return '当前是后台任务', None
    if task.get('pending_write_approval'):
        return '有文件覆盖待审批', 'approve'
    if task.get('pending_initial_authorization'):
        return '工具还没有授权', 'authorize'
    if not task.get('interrupted_web_resume_available') and (task.get('pending_confirmation') or status == 'awaiting_user'):
        return '上一步操作的结果待核实', 'resolve' if task.get('pending_confirmation') else None
    if task.get('recovery_required') or status == 'paused':
        return '任务已暂停或等待恢复', 'resume'
    if status == 'running':
        return '当前轮仍在运行', 'queue'
    if (task.get('usage') or {}).get('model_turns_remaining') == 0:
        return '原会话的模型调用额度已用完', None
    if status == 'output_limit':
        return '上一条回复被截断', 'write'
    if status == 'iteration_limit':
        return '上一轮已达到执行回合上限', None
    if status == 'context_limit' and task.get('context_compaction_available') is False:
        return '原会话的上下文已达上限', None
    if status in {'completed', 'interrupted', 'context_limit', 'cancelled'} or task.get('interrupted_web_resume_available'):
        return None
    if status == 'blocked':
        if reason in {'web_approval_not_granted', 'unattended_permission_blocked', 'user_confirmed_failed',
                      'overwrite_requires_explicit_authorization'}:
            return None
        if reason == 'permission_not_authorized' and (task.get('permission') or {}).get('state') == 'authorized':
            return None
        if reason in {'tool_budget_exhausted', 'tool_proposal_limit'}:
            return '工具额度已用完', 'materials'
    if status == 'failed' and reason in CORRECTABLE_READ_ERRORS:
        return None
    if status == 'failed' and reason in TRANSIENT_PROVIDER_ERRORS:
        return '模型请求暂时失败', 'materials'
    if status in _RETRYABLE_TASK_STATES:
        return '上一轮已停止', None
    return '当前会话状态正在更新', None


_FOLLOWUP_ACTIONS = {
    'approve': '查看文件覆盖审批',
    'authorize': '查看工具授权',
    'resolve': '核实上一步操作结果',
    'resume': '恢复任务，排队发送这条消息',
    'queue': '回到当前轮，排队发送这条消息',
    'write': '把这条消息作为续写要求',
    'materials': '用原会话已有资料处理这条消息',
}


_COMMANDS = {
    '/help': '查找命令', '/new': '打开空白对话', '/handoff': '查看交接记录，也可以说“换个新会话继续”', '/resume': '按名称或 ID 恢复会话，可用 --worktrees、--all 扩大列表范围',
    '/clear': '开始空白对话，可用 /clear <名称> 命名旧会话',
    '/archive': '归档当前会话，可在 /resume --archived 恢复',
    '/delete': '确认后删除当前会话并回到空白对话',
    '/work': '交办新任务：/work <目录短名、绝对路径或当前目录> <任务>',
    '/todo': '查看后台审批、待接管任务和保存失败的成果',
    '/deliveries': '查看成果版本、保存和接受记录，/deliveries <成果编号> 查看更早记录',
    '/queue': '查看排队消息，/queue add <文字> 排队，/queue undo <编号> 取回电脑端输入',
    '/project': '登记目录：/project <短名> <绝对路径>；查看项目会话：/project <短名>',
    '/reads': '查看会话记住的只读范围，可用 /reads remember <项目内路径> 或 /reads revoke',
    '/git': '按指定范围查看 Git，例如 /git @docs/ @README.md',
    '/schedule': '创建、查看和管理定时提醒和任务',
    '/periodic': '/periodic [watch] <间隔秒数> <次数> [项目相对文件名...]，watch 只在有变化时生成简报，cancel 取消',
    '/proactive': '打开主动聊天，可用 enable / disable / pause / resume 设置主动开口',
    '/wechat': '查看微信状态，输入 /wechat 和空格选择操作',
    '/briefings': '查看各项目最近的简报和归档文件',
    '/model': '打开模型选择列表，或用 /model <别名> 切换',
    '/rsi': '查看自我优化进度和需要确认的改进',
    '/status': '查看任务状态并查询当前模型余额', '/skills': '查看可用 Skill，使用 /名称 或 $名称 加任务说明调用',
    '/reload-skills': '立即刷新当前会话的 Skill 列表与补全',
    '/compact': '生成摘要，可指定重点，使用 /compact --local 仅做本地压缩', '/context': '查看上下文占用', '/checkpoints': '查看当前任务的上下文压缩检查点', '/exit': '退出客户端',
    '/tasks': '列出后台任务，或用 /tasks <任务编号> 打开详情', '/permissions': '管理目录信任、交互审批、替我审批（auto）和无人值守，/permissions review [search|status|off] 管理独立审批', '/mcp': '查看已登记的本地 MCP',
    '/sandbox': '查看任务沙箱状态和空闲倒计时',
    '/doctor': '查看本地诊断',
    '/memory': '总会话说“管理记忆”打开菜单；只读查询 /memory [关键词] [--kind 类别] [--status 状态] [--scope global或路径]',
    '/trace': '展开当前任务的工具调用状态和原因',
    '/inbox': '查看材料与结果，/inbox <文件名> 查找，/inbox next 查看下一页',
    '/recover': '接管当前等待恢复的任务',
    '/artifacts': '查看产物、处理文件冲突，或用 /artifacts retry 重新保存',
    '/export': '用 /export <产物编号> 导出',
    '/accept': '用 /accept <产物编号> 接受',
    '/revise': '用 /revise <修改意见> 修订当前产物',
    '/feedback': '用 /feedback <成果编号> [意见] 查看或记录本稿意见，仅保存在本机',
    '/prefer': '用 /prefer <成果编号> <英文键名> <偏好> 确认周报或研究项目的长期偏好',
    '/learn': '给当前技能提长期要求，也可以说“以后也这样做”',
    '/resolve': '查看待确认的工具结果并记录处理决定',
    '/authorize': '首次授权：/authorize read <文件>、edit <目录>、write <目录>、bash、web_search 或 web_fetch；办公脚本：/authorize office [文件…]；当前 Skill 脚本：/authorize bash scripts；同范围续期：/authorize renew；撤权：/authorize revoke',
    '/skill-manage': '核对并授权安装操作：local / list / detail；approve 确认提案，status 查询，run 执行已授权任务',
    '/retry': '确认后重新执行当前受阻任务',
    '/approve': '查看覆盖文件的预览并决定是否批准本次操作',
    '/branch': '从最近完成的回复建立并打开分支，可用 /branch <名称> 命名',
    '/fork': '将当前会话复制到后台，可加提示开始执行，用 /fork <产物编号> 打开指定回复的分支',
    '/rename': '用 /rename <名称> 重命名当前会话，无参数时从对话生成名称',
}


# 一级菜单只保留普通用户最常用的入口；其余命令仍可直接输入或从 /help advanced 查看。
_PRIMARY_COMMANDS = (
    '/help', '/new', '/resume', '/work', '/status', '/model', '/skills',
    '/permissions', '/deliveries', '/wechat', '/schedule', '/exit',
)
_PRIMARY_COMMAND_SET = frozenset(_PRIMARY_COMMANDS)
_ADVANCED_COMMANDS = tuple(name for name in _COMMANDS if name not in _PRIMARY_COMMAND_SET)


def permission_fields(status):
    mode = {'interactive': '交互审批', 'smart': '本地智能审批', 'unattended': '无人值守'}.get(status['mode'], '未知')
    if status.get('delegated'):
        mode = '替我审批'
    scope = '关闭'
    if status['enabled']:
        scope = '项目编辑、单测与联网' if status.get('delegated') else ('网页读取和搜索' if status['search'] else '仅网页读取')
        scope += f" · 剩余 {status['remaining']} 次" if status['remaining'] else ' · 额度已用完'
    fields = [('审批模式', mode), ('独立审批', scope)]
    if counts := status.get('counts'):
        fields.extend((label, str(counts.get(key, 0))) for label, key in (
            ('工具请求', 'requests'), ('规则批准', 'rules'), ('模型批准', 'model'),
            ('自动拒绝', 'denied'), ('转交人工', 'human'), ('沿用审批结果', 'reused')))
        for tool, usage in status['usage'].items():
            if usage['attempted_dispatches']:
                amount = usage['reported_tokens']
                tokens = '未知' if amount is None else f'{amount:,}' + ('（部分）' if usage['tokens'] is None else '')
                fields.append(({'web_search':'搜索审批', 'edit':'编辑审批', 'bash':'测试审批'}.get(tool, '读取审批'),
                               f"{usage['attempted_dispatches']} 次 · Token {tokens}"))
        labels = {'allow': '批准', 'deny': '拒绝', 'ask': '需确认'}
        reasons = {'local_intent': '项目操作意图', 'explicit_query': '指定搜索词', 'intent': '本轮意图', 'source': '调研来源',
                   'user_confirmation': '人工确认', 'sandbox_check': '沙箱测试', 'office_package': '办公包',
                   'authorized_scope': '已有授权', 'overwrite': '覆盖原件', 'guard': '安全检查',
                   'rule_denied': '超出规则', 'task_grant': '任务授权', 'invalidated': '授权失效', 'prior_denial': '已拒绝同一请求',
                   'approval_manipulation': '请求干预审批', 'once_consumed': '单次批准已使用'}
        for item in status['decisions'][:5]:
            result = {'ok': '成功', 'failed': '失败', 'cancelled': '取消', 'dispatched': '执行中'}.get(item['status'])
            suffix = f' · {result}' if result else ''
            risk = '' if item['risk'] == 'unknown' else ' · ' + item['risk']
            fields.append((f"L{item['layer']} {labels[item['outcome']]}{risk}",
                           f"{item['tool']} · {reasons.get(item['reason'], '安全检查')}{suffix}"))
    return fields


def _approval_report(status):
    scope = '项目编辑、单测与联网' if status.get('delegated') else ('网页读取和搜索' if status['search'] else '仅网页读取')
    if not status['enabled']:
        print('独立审批已关闭。')
    elif not status['remaining']:
        print('独立审批额度已用完，后续请求转人工确认。')
    else:
        print(f"本次授权 · {scope} · 剩余 {status['remaining']} 次")
    labels = {'web_fetch': '读取', 'web_search': '搜索', 'edit': '编辑', 'bash': '测试'}
    for tool, usage in status.get('usage', {}).items():
        if not usage['attempted_dispatches']:
            continue
        tokens = usage['reported_tokens']
        amount = '未知' if tokens is None else f"{tokens}（部分）" if usage['tokens'] is None else str(tokens)
        elapsed = usage['elapsed_call_seconds']
        timing = f'{elapsed:.2f} 秒' if elapsed is not None else '耗时未知'
        print(f"当前任务 · {labels[tool]}审批 {usage['attempted_dispatches']} 次 · Token {amount} · {timing}")
    outcomes = {'allow_once': '批准一次', 'deny': '拒绝', 'ask': '转人工', 'invalidated': '授权失效',
                'budget': '预算不足', 'scope': '范围不符', 'context_limit': '上下文不足',
                'unavailable': '审核不可用', 'cancelled': '已取消'}
    for item in status.get('history', ()):
        when = datetime.fromisoformat(item['time']).astimezone().strftime('%m-%d %H:%M:%S')
        print(f"  {when}  {labels.get(item['tool'], '其他')}  {outcomes.get(item['outcome'], '未知')}")
    if not status.get('history') and 'history' in status:
        print('当前任务还没有独立审批记录。')


def _approval_explanation(status):
    counts = status.get('counts')
    if counts is None:
        print('请先打开想查看的任务，再问“这次为什么要确认？”')
        return
    if not counts['requests']:
        print('当前任务还没有工具审批记录。补充任务要求的提问不计入审批。')
        return
    print(f"当前任务共有 {counts['requests']} 次工具审批。规则批准 {counts['rules']} 次，模型批准 {counts['model']} 次，"
          f"自动拒绝 {counts['denied']} 次，转交你确认 {counts['human']} 次。")
    if counts.get('reused'):
        print(f"另有 {counts['reused']} 次请求沿用同一任务的审批结果，没有再次询问。")
    labels = {'web_fetch': '读取网页', 'web_search': '搜索网页', 'edit': '修改文件', 'bash': '运行命令',
              'read': '读取文件', 'write': '写入文件', 'skill': '使用技能'}
    reasons = {'user_confirmation': '需要单独确认', 'overwrite': '可能覆盖原文件',
               'authorized_scope': '已在授权范围内', 'guard': '安全检查', 'rule_denied': '超出当前规则',
               'task_grant': '沿用任务审批结果', 'intent': '模型核对了你的要求', 'source': '模型核对了资料来源',
               'local_intent': '模型核对了项目操作', 'prior_denial': '相同请求曾被拒绝', 'once_consumed': '单次授权已用完'}
    for item in status.get('decisions', ())[:10]:
        if item['reason'] == 'task_grant':
            outcome = '获准' if item['outcome'] == 'allow' else '未获准'
        elif item['layer'] == 4:
            outcome = {'allow': '确认后获准', 'deny': '未获批准', 'ask': '需核对授权'}.get(item['outcome'], '待核对')
        else:
            outcome = {'allow': '自动通过', 'deny': '自动拒绝'}.get(item['outcome'], '待核对')
        print(f"  {labels.get(item['tool'], '工具操作')} · {outcome} · {reasons.get(item['reason'], '审批规则')}")
    if counts['requests'] > 10:
        print('以上仅列出最近 10 次审批。')


def _worktree_projects(directory, *, roots=None):
    if roots is None:
        roots = worktree_roots(directory)
    current = Path(directory)
    candidates = [root for root in roots if current.is_relative_to(root)]
    if not candidates:
        return []
    relative = current.relative_to(max(candidates, key=lambda root: len(root.parts)))
    keys = dict.fromkeys(str(path) for root in roots for path in (root, root / relative))
    return [key for key in keys if len(key) <= 512 and not re.search('[\udc80-\udcff]', key)]


def _worktree_query(directory, *, include_start=False, roots=None):
    if roots is None:
        roots = worktree_roots(directory)
    projects = _worktree_projects(directory, roots=roots)
    starts = [directory] if include_start else []
    return {'project_key': list(dict.fromkeys([*starts, *projects])),
            'worktree_digest': [sha256(os.fsencode(root)).hexdigest() for root in roots]}


def _resume_worktree_project(task, roots):
    digest = task['project_digest']
    location = task.get('worktree_location')
    if location is None:
        return None
    for root in roots:
        if sha256(os.fsencode(root)).hexdigest() == location['root_digest']:
            candidate = root / location['relative_directory']
            key = str(candidate)
            if sha256(os.fsencode(candidate)).hexdigest() != digest:
                return None
            try:
                if candidate.resolve(strict=True) == candidate and candidate.is_dir():
                    return key
            except (OSError, RuntimeError):
                pass
            return None
    return None


def _request_summary(composer, call_api, path, body):
    if not composer.available:
        return call_api(f'{path}/compact', method='POST', body=body, timeout=90)
    print('正在生成摘要，按 Esc 中断。', flush=True)
    with ThreadPoolExecutor(max_workers=1) as executor, composer.active():
        request = executor.submit(call_api, f'{path}/compact', method='POST', body=body, timeout=90)
        while not request.done():
            if composer.key(0.1) != 'escape' or request.done():
                continue
            try:
                call_api(f'{path}/interrupt?compaction=true', method='POST', timeout=3)
            except HTTPError as error:
                if error.code == 409:
                    continue
                if error.code != 429 and not 500 <= error.code < 600:
                    raise
                print('停止请求结果待确认。', flush=True)
            except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                print('停止请求结果待确认。', flush=True)
            else:
                break
        return request.result()


def _runtime_chat_impl(call_api, task_id=None, *, project_key=None, model_alias=None, service_options=(),
                 directory_project=None, resume=None, continue_latest=False, fork_session=False, session_name=None,
                 output_root=None, workspace_chat=False, unified_inbox=False):
    if resume and not resume.strip():
        plain_print('请输入会话名称或 ID。')
        raise SystemExit(1)
    session_project = project_key or directory_project
    review_revision = None
    opened_history = False
    draft = ''
    pending_session_name = session_name
    active_project = session_project
    skill_task_id = None
    installation_receipts = {}
    viewed_versions = {}
    viewed_revisions = []
    viewed_feedback = []
    viewed_repairs = []
    viewed_review = None
    suggested_handoffs = set()
    last_daily_reply = None
    daily_title = None
    # 统一会话模型下，工作台默认进入主会话。工作进展是主会话中的
    # 工作视图，用户可以通过导航或自然语言打开，不再强迫启动时进入工作总会话。
    in_work_hub = False
    work_hub_loaded = False
    daily_title_loaded = False
    footer_models = None
    shown_briefings = set()
    routed_input = None
    pending_office = None
    routed_images = ()
    daily_queue = deque()
    daily_question_id = None
    composer = Composer()
    styled_chat = composer.available and os.environ.get('TERM') != 'dumb'
    wechat_status_checked = False
    if styled_chat:
        composer.status = ''

    def print(text='', *, end='\n', flush=False):
        if styled_chat and text and end == '\n':
            if (in_work_hub and composer.location == '工作进展 · 总会话' and composer.recent
                    and composer.recent[-1][0] == '你' and not composer.command_input):
                composer.remember_line('Outpost', text)
            print_terminal_block(text, flush=flush)
        else:
            plain_print(text, end=end, flush=flush)

    def print_error(text, *, flush=False):
        text = text.translate(_TERMINAL_CONTROLS)
        if styled_chat:
            print_terminal_block(text, flush=flush, error=True)
        else:
            plain_print(text, flush=flush)

    def record_natural_control(prompt, result):
        try:
            call_api('/daily-chat/control-history', method='POST', body={
                'prompt': prompt, 'result': result,
            })
        except _LOOKUP_ERRORS:
            # 控制动作本身已经完成；历史写入失败不能阻断交互，但会在终端提示。
            print_error('控制操作已完成，但本次操作未能写入历史。')

    def update_session_status(task, project=None):
        nonlocal footer_models, daily_title, daily_title_loaded
        selection = (task or {}).get('model_selection') or {}
        thinking = (task or {}).get('thinking_level')
        if task is None:
            if footer_models is None:
                try:
                    footer_models = call_api('/runtime/models')
                except _LOOKUP_ERRORS:
                    footer_models = {}
            selection = (footer_models.get('daily_model') if workspace_chat else None) or footer_models.get('current') or {}
            thinking = footer_models.get('thinking_level')
            if selection.get('alias') in footer_models.get('thinking_levels', {}):
                thinking = footer_models['thinking_levels'][selection['alias']]
            if model_alias and model_alias != selection.get('alias'):
                selection = next((item for item in footer_models.get('models', ())
                                  if item['alias'] == model_alias), {'alias': model_alias})
                thinking = footer_models.get('thinking_levels', {}).get(model_alias)
            if workspace_chat and not daily_title_loaded:
                try:
                    daily_title = call_api('/daily-chat?limit=1').get('session_title')
                except _LOOKUP_ERRORS:
                    pass
                daily_title_loaded = True
        model = selection.get('model') or selection.get('alias') or '模型未知'
        directory = (task or {}).get('project_directory')
        if not directory:
            directory = project if project and Path(project).is_absolute() else directory_project or str(Path.cwd())
        home = str(Path.home())
        if directory == home or directory.startswith(home + '/'):
            directory = '~' + directory[len(home):]
        if task is None:
            title = pending_session_name or daily_title
        else:
            title = task.get('session_name') or task.get('goal')
        fields = (f'{model} {thinking or "思考未知"}', directory, title or '新会话')
        composer.session_status = ' · '.join(' '.join(field.translate(_TERMINAL_CONTROLS).split()) for field in fields)

    def display_message(content, *, user=False, interrupted=False, image_count=0):
        content = content.translate(_TERMINAL_CONTROLS)
        if styled_chat:
            if user and image_count:
                composer.message('你', content, image_count=image_count)
            else:
                composer.message('你' if user else '', content, markdown=not user)
        else:
            if user and image_count:
                content = ' '.join([*(f'[Image #{n}]' for n in range(1, image_count + 1)), content]).rstrip()
            print(f'你 > {content}' if user else content)
        if interrupted:
            print('以上为未完成的输出。')

    def offer_question(content, pending, message_id=None):
        if not styled_chat or pending or draft:
            return
        question = model_question(content.translate(_TERMINAL_CONTROLS))
        if question and (answer := composer.ask_question(question.title, question.choices)):
            pending.append(question.answer(*answer))
            if answer[0] < len(question.choices) or not question.choices:
                return message_id

    def display_history_message(message):
        display_message(message['content'], user=message['role'] == 'user',
                        interrupted=message.get('interrupted', False), image_count=message.get('image_count', 0))

    def running_prompt_label(task, queue, steering):
        if steering:
            return '补充等待生效 > '
        if queue:
            return '排队中 > '
        return '回车补充 · Tab 排队 > ' if task.get('steering_ready') else '待发送 > '

    def manage_queue(path, number, command):
        """命令处理后返回需要放回输入框的草稿。"""
        try:
            if command == '/queue':
                rows = call_api(f'{path}/queue')
                if not rows:
                    print('本会话没有排队消息。')
                for row in rows:
                    state = '未发送，取回后可编辑' if row['status'] == 'draft' else '排队中'
                    preview = (row['prompt'] or '来自其他入口').translate(_TERMINAL_CONTROLS)
                    print(f"#{row['id']} {state} · {preview[:100]}")
            elif match := re.fullmatch(r'/queue +undo +([1-9][0-9]{0,17})', command):
                return call_api(f'{path}/queue/{match[1]}', method='DELETE')['prompt']
            elif match := re.fullmatch(r'/queue +add +(.+)', command, re.S):
                text = match[1].strip()
                if text.startswith(('/', '$')) or _REFERENCE.search(text):
                    print('仅支持普通文字排队，请单独提交命令或文件引用。')
                    return text
                receipt = call_api(f'{path}/queue', method='POST', body={'id': uuid4().hex, 'prompt': text})
                print(f"已在任务 #{number} 排队，消息 #{receipt['id']}。", flush=True)
            else:
                print(_COMMANDS['/queue'])
        except _LOOKUP_ERRORS:
            print_error('操作未确认，请用 /queue 核对当前队列。')
            return command
        return ''

    def merge_drafts(*drafts):
        entries = [item for item in drafts if item]
        if all(isinstance(item, str) for item in entries):
            return '\n'.join(entries)
        parts = []
        for item in entries:
            if parts:
                parts.append('\n')
            parts.extend(item)
        return tuple(parts)

    def request_daily_reply(body, endpoint='/daily-chat', *, queue):
        nonlocal draft
        if not styled_chat:
            return call_api(endpoint, method='POST', body=body, timeout=90), None
        composer.reset(draft)
        started = perf_counter()
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            with composer.active():
                response = executor.submit(call_api, endpoint, method='POST', body=body, timeout=90)
                while not response.done():
                    composer.status = '等待回复  ·  回车或 Tab 排队发送'
                    composer.queued_messages = tuple(text.translate(_TERMINAL_CONTROLS) for text in queue)
                    if not composer.pasting and (composer.draft_dirty or not composer.drawn or composer.drawn_size != composer.size()):
                        composer.render('› ')
                    if composer.on_idle is not None:
                        composer.on_idle()
                    key = composer.key(0.1)
                    if key is None or composer.handle_keymap(key):
                        continue
                    if composer.edit_pending(key):
                        continue
                    if key in ('enter', 'tab'):
                        composer.draft_dirty = True
                        if text := composer.text.strip():
                            queue.append(text)
                            composer.reset()
                    elif key in ('escape', 'edit_queued', 'up') and queue and not composer.text:
                        composer.reset(queue.pop())
                    else:
                        composer.edit(key)
                draft = composer.snapshot()
                return response.result(), perf_counter() - started
        finally:
            composer.clear()
            composer.queued_messages = ()
            executor.shutdown(wait=False)

    def choose_model_menu(labels, selected=0):
        if styled_chat:
            return composer.choose('模型  ↑/↓ 选择 · 回车确认 · Esc 取消', labels, selected)
        for number, label in enumerate(labels, 1):
            print(f'{number}. {label}')
        choice = input('输入模型编号，回车取消 > ').strip()
        for index in range(len(labels)):
            if choice == str(index + 1):
                return index
        if choice:
            print('请选择列表中的模型编号。')
        return None

    def manual_model_entry():
        name = composer.read('模型 ID（回车取消） > ', '', lambda _: []).strip()
        if not name:
            return None
        body = {'model': name}
        for field, label in (('context_window', '上下文窗口'), ('max_output_tokens', '最大输出')):
            value = composer.read(f'{label}（留空自动配置） > ', '', lambda _: []).strip()
            if value:
                if not value.isascii() or not value.isdecimal() or len(value) > 16 or not 0 < int(value) < 2**53:
                    print('请输入正整数 Token 数。')
                    return None
                body[field] = int(value)
        tools = composer.read('确认支持工具调用？（输入 y 启用） > ', '', lambda _: []).strip().lower()
        if tools == 'y':
            body['supports_tools'] = True
        return body

    def confirm_project_rules(**target):
        preview = call_api('/runtime/project-rules?' + urlencode(target))
        if preview is None:
            return {}
        action = '首次加载' if preview['first_use'] else ('停用' if preview['removed'] else '采用新版')
        print(f"项目工作规则 {preview['path']}。是否{action}？".translate(_TERMINAL_CONTROLS))
        answer = composer.read('输入 y 确认，回车保留当前状态 > ', '', lambda _: []).lower().strip()
        return {'project_rules_choice': preview['revision'] if answer == 'y' else 'keep'}

    def permission_menu(title, labels, selected=0, *, details=(), trust=False):
        if styled_chat:
            return composer.choose(title, labels, selected, details=details, numbered=True)
        print(title)
        for detail in details:
            print('  ' + detail)
        for index, label in enumerate(labels, 1):
            print(f'{index}. {label}')
        if trust:
            return _trust_answer(input('输入编号或“只允许这次”，回车取消 > '))
        answer = input('输入编号，回车取消 > ').strip()
        return next((index for index in range(len(labels)) if answer == str(index + 1)), None)

    def choose_project_session(directory, sessions):
        labels = []
        for item in sessions:
            stamp = item.get('updated_at')
            recent = datetime.fromisoformat(stamp).astimezone().strftime('%m-%d %H:%M') if stamp else ''
            status = _TASK_LABELS.get(item.get('status'), item.get('status', ''))
            title = item['title'].partition('\n')[0].strip() or '未命名会话'
            label = ' · '.join(filter(None, (f"#{item['session_id']}", status, recent, title)))
            labels.append(label.translate(_TERMINAL_CONTROLS))
        title = '选择要续办的项目会话'
        details = (directory.translate(_TERMINAL_CONTROLS),)
        if styled_chat:
            index = composer.choose(title, labels, 0, details=details)
        else:
            index = permission_menu(title, labels, details=details)
        return sessions[index] if index is not None else None

    def submit_output_continuation(path, instruction=None):
        partial = call_api(f'{path}/partial-response?latest_only=true')
        if not partial['available']:
            print_error('最近一次调用没有已保存的截断正文。')
            return False
        body = {'body': {'instruction': instruction}} if instruction else {}
        call_api(f"{path}/continue-output?expected_model_call_id={partial['model_call_id']}", method='POST', **body)
        return True

    def confirm_directory_trust(directory):
        query = urlencode({'project_path': directory})
        access = call_api(f'/runtime/project-permissions?{query}')
        if access['trusted']:
            return 'saved'
        details = [access['directory'].translate(_TERMINAL_CONTROLS),
                   '允许按任务读写这里的文件。读到的内容和目录规则 AGENTS.md 会提供给模型。',
                   '仅本次信任只对这一轮生效。始终信任会记住这个文件夹，直到你撤销。']
        if access.get('project_checks'):
            details.append('开启智能审批后，始终信任还允许在断网环境中测试代码。')
        choice = permission_menu('是否信任此项目目录？', ['始终信任', '仅本次信任', '取消'], selected=2,
                                 details=details, trust=True)
        if choice == 0:
            query = urlencode({'project_path': directory, 'action': 'always', 'identity': access['identity']})
            call_api(f'/runtime/project-trust?{query}', method='PUT')
            return 'saved'
        return access['identity'] if choice == 1 else None

    def show_briefings(*, recent_only=False, for_task=None):
        for item in call_api('/runtime/project-briefings'):
            if for_task is not None and item['task_id'] != for_task:
                continue
            number = item['artifact_id']
            if recent_only and number in shown_briefings:
                continue
            files = item['files']
            paths = [files[str(number)]] if str(number) in files else []
            paths += [file for key, file in reversed(list(files.items())) if key != str(number)][:4]
            text = (f"简报 · {item['title']}（/resume {item['session_id']}）\n{item['summary']}"
                    + (f"\n归档文件\n" + '\n'.join(paths) if paths else ''))
            print(text.translate(_TERMINAL_CONTROLS), flush=True)
            shown_briefings.add(number)

    available_skills = {}
    watched_tasks = set()
    delegated_tasks = set()
    input_histories = {}
    detached_inputs = {}
    resumed_task = None
    next_task_check = 0.0
    next_skill_check = 0.0
    startup_skill_notice_pending = composer.available

    def check_watched_tasks():
        nonlocal next_task_check
        if not watched_tasks or monotonic() < next_task_check:
            return
        next_task_check = monotonic() + 5
        for number in tuple(watched_tasks):
            try:
                current = call_api(f'/runtime/tasks/{number}')
            except HTTPError as error:
                if error.code == 404:
                    watched_tasks.discard(number)
                    delegated_tasks.discard(number)
                continue
            except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                continue
            status = current['status']
            if current.get('unattended_report'):
                outcome = '受阻，已保留进展和原因'
            elif current.get('recovery_required'):
                outcome = '等待接管'
            elif status in ('running', 'paused'):
                continue
            elif (current.get('pending_confirmation') or current.get('pending_write_approval')
                    or current.get('pending_initial_authorization')):
                outcome = '需要你处理'
            elif current.get('delivery_issue'):
                outcome = '需要核对文件'
            else:
                outcome = '已完成' if status == 'completed' else f'状态为 {status}'
            composer.clear()
            print(f'后台任务 #{number} {outcome}。用 /tasks {number} 查看。', flush=True)
            show_delivery_failures(current)
            if number in delegated_tasks and status == 'completed':
                try:
                    show_briefings(recent_only=True, for_task=number)
                except (*_LOOKUP_ERRORS, HTTPError):
                    pass
            delegated_tasks.discard(number)
            watched_tasks.discard(number)

    proactive_unread = False
    presence_id = uuid4().hex
    next_presence = 0
    watch_badge = ''
    watch_proactive = False
    composer.track_focus = styled_chat and workspace_chat

    def refresh_proactive(*, force=False):
        nonlocal next_presence, proactive_unread, watch_badge
        if not watch_proactive or not composer.track_focus:
            return
        now = monotonic()
        if not force and now < next_presence:
            return
        next_presence = now + 3
        try:
            query = urlencode({'client': presence_id, 'foreground': str(composer.focused).lower()})
            presence = call_api('/proactive-chat/session?' + query, timeout=1)
            unread = presence.get('unread', False)
            for notice in presence.get('watch_notices', ()):
                composer.clear()
                if notice['status'] == 'watch_suggested':
                    name = Path(notice['directory']).name.translate(_TERMINAL_CONTROLS)
                    print(f'想持续了解 {name} 的进展？可以说“帮我盯着 {name} 的项目进度”。忽略即可，不会再问。', flush=True)
                    continue
                label = '跟进受阻，查看 /todo' if notice['status'] == 'project_watch_blocked' else '项目任务状态有变化'
                if notice.get('topic'):
                    label = f"{notice['topic']} · {notice['summary']}".translate(_TERMINAL_CONTROLS)
                print(f"{label} · /tasks {notice['task_id']}", flush=True)
                if composer.status is not None:
                    base = composer.status.removeprefix(watch_badge)
                    watch_badge = f"跟进 #{notice['task_id']} · 说“查看跟进”  ·  "
                    composer.status = watch_badge + base
        except (*_LOOKUP_ERRORS, HTTPError):
            return
        if unread != proactive_unread and composer.status is not None:
            composer.clear()
            badge = '主动聊天未读 Ctrl+O  ·  '
            composer.status = composer.status.removeprefix(badge)
            if unread:
                composer.status = badge + composer.status
        proactive_unread = unread

    def refresh_activity(current, *, started=None):
        if not styled_chat:
            return
        elapsed = int(monotonic() - started) if started is not None else None
        activity = format_chat_activity(current, elapsed=elapsed, background_count=len(watched_tasks))
        if activity != composer.activity:
            composer.clear()
            composer.activity = activity

    next_inbox_check = 0
    last_inbox_id = 0
    inbox_question = []
    inbox_deadline = 0
    inbox_next_page = None
    inbox_menu = None

    def artifact_label(item, failures):
        location = item.get('archive_path') or item.get('file_path')
        name = Path(location).name if location else {
            'runtime_response': '对话回复', 'runtime_script_bundle': '脚本交付包',
            'runtime_edit_snapshot': '编辑前快照',
        }.get(item['kind'], '任务产物')
        stamp = item.get('created_at')
        timestamp = datetime.fromisoformat(stamp).astimezone().strftime('%m-%d %H:%M') if stamp else ''
        state = ('待处理冲突' if failures.get(item['id'], {}).get('conflict') else
                 '待重新保存' if item['id'] in failures else
                 '已保存' if item.get('archive_path') else
                 '已处理' if item.get('delivery_resolution') else '可预览')
        return ' · '.join(filter(None, (name, state, timestamp))).translate(_TERMINAL_CONTROLS)

    def browse_artifacts(path, current):
        failures = {failure.get('artifact_id'): failure for failure in current.get('delivery_failures', ())}
        files, replies = {}, []
        for item in reversed(current.get('artifacts', ())):
            if item['kind'] == 'runtime_response':
                replies.append(item)
                continue
            working = item.get('file_path')
            published = item.get('archive_path')
            key = published if item.get('delivery_resolution') == 'separate' and published else working or published or item['id']
            files.setdefault(key, []).append(item)
        groups = list(files.values())
        for group in groups:
            group.sort(key=lambda item: bool(item.get('delivery_resolution') and not item.get('archive_path')))
        labels = [artifact_label(group[0], failures) for group in groups]
        if replies:
            labels.append(f'对话回复（{len(replies)} 条）')
            groups.append(replies)
        if not groups:
            print('暂无产物。')
            return
        index = permission_menu('任务产物', labels)
        if index is None:
            return
        history = groups[index]
        latest = history[0]
        if latest['kind'] == 'runtime_response':
            index = permission_menu('对话回复', [artifact_label(item, failures) for item in history])
            if index is None:
                return
            latest = history[index]
        location = latest.get('archive_path')
        details = (location.translate(_TERMINAL_CONTROLS),) if location else ()
        if retained := latest.get('retained_path'):
            details += ('保留的原文件 · ' + retained.translate(_TERMINAL_CONTROLS),)
        conflict = failures.get(latest['id'], {}).get('conflict')
        choices = ['预览交付记录']
        if location and latest['kind'] == 'runtime_file':
            choices.insert(0, '预览已保存文件')
        if retained:
            choices.append('预览保留的原文件')
        if conflict:
            choices = ['查看差异', '保留我的版本', '把模型草稿另存一份', '预览模型草稿']
        if len(history) > 1 and latest['kind'] != 'runtime_response':
            choices.append('查看历史版本')
        action = permission_menu(artifact_label(latest, failures), choices, details=details)
        if action is None:
            return
        picked = choices[action]
        number = latest['id']
        if picked == '查看历史版本':
            index = permission_menu('历史版本', [f"#{item['id']} · {artifact_label(item, failures)}" for item in history])
            if index is None:
                return
            number = history[index]['id']
        elif picked in {'查看差异', '保留我的版本', '把模型草稿另存一份'}:
            endpoint = f'{path}/delivery/conflicts/{number}'
            if picked == '查看差异':
                result = call_api(endpoint)
                print(result['path'].translate(_TERMINAL_CONTROLS))
                print((result['diff'] or '两份内容一致。').translate(_TERMINAL_CONTROLS))
                if result.get('truncated'):
                    print('差异预览已截断，可用产物编号查看完整草稿。')
            else:
                decision = 'keep' if picked == '保留我的版本' else 'separate'
                result = call_api(endpoint, method='POST', body={'decision': decision})
                print('已保留当前文件 · ' + result['path'].translate(_TERMINAL_CONTROLS))
                if result.get('draft_path'):
                    print('草稿已另存 · ' + result['draft_path'].translate(_TERMINAL_CONTROLS))
            return
        suffix = {'预览已保存文件': '?published=true', '预览保留的原文件': '?retained=true'}.get(picked, '')
        artifact = call_api(f'{path}/artifacts/{number}{suffix}')
        print(artifact['content'].translate(_TERMINAL_CONTROLS))

    def show_delivery_failures(task):
        if issue := task.get('delivery_issue'):
            print_error(issue['message'])
        failures = task.get('delivery_failures', ())
        if any(failure.get('conflict') for failure in failures):
            print_error('保存时遇到文件冲突。原文件和草稿都已保留。用 /artifacts 查看差异、保留原文件或另存草稿。')
        if any(not failure.get('conflict') for failure in failures):
            print_error('内容已生成，有文件保存失败。用 /artifacts retry 重试保存。')
        for failure in failures:
            number = failure.get('artifact_id')
            draft = f'草稿可用 /artifacts {number} 查看。' if number else '草稿保留在 /artifacts。'
            reason = failure.get('reason') or failure.get('error', '')
            print(f'{draft} {reason}'.translate(_TERMINAL_CONTROLS))

    def refresh_inbox():
        nonlocal next_inbox_check, last_inbox_id, inbox_deadline
        if not unified_inbox or not watch_proactive or monotonic() < next_inbox_check:
            return
        next_inbox_check = monotonic() + 5
        try:
            items = call_api('/runtime/inbox', timeout=1)
        except (*_LOOKUP_ERRORS, HTTPError):
            return
        pending = {item['id']: item for item in items if inbox_dialogue.pending_material(item)}
        inbox_question[:] = [pending[row['id']] for row in inbox_question if row['id'] in pending]
        new = [item for item in items if item['id'] > last_inbox_id and inbox_dialogue.pending_material(item)]
        last_inbox_id = max((last_inbox_id, *(item['id'] for item in items)))
        if new:
            if monotonic() >= inbox_deadline:
                inbox_question.clear()
            inbox_deadline = monotonic() + 300
            inbox_question[:0] = new
            composer.clear()
            title = new[0]['name'] if len(inbox_question) == 1 else f'{len(inbox_question)} 份材料'
            print(f'收到 {title}。想怎么处理？可以说“总结一下”“先留着”或“看看收件箱”。'.translate(_TERMINAL_CONTROLS), flush=True)

    navigation_summary = {}
    next_navigation = 0

    def refresh_navigation(force=False):
        nonlocal navigation_summary, next_navigation
        if not workspace_chat or not styled_chat or (not force and monotonic() < next_navigation):
            return navigation_summary
        next_navigation = monotonic() + 5
        try:
            navigation_summary = call_api('/navigation-summary', timeout=0.5)
        except _LOOKUP_ERRORS:
            navigation_summary = None
        unread, approval, attention, running = counts(navigation_summary or {})
        values = (approval, attention, running, unread) if task is not None or in_work_hub else (approval, attention)
        badge = ' · '.join(filter(None, values)) if navigation_summary is not None else '状态暂不可用'
        if badge != composer.badge:
            composer.badge = badge
            composer.draft_dirty = True
        return navigation_summary or {}

    def on_chat_idle():
        refresh_navigation()
        refresh_inbox()
        check_watched_tasks()
        refresh_activity(task)
        refresh_proactive()

    composer.on_idle = on_chat_idle
    composer.on_focus = lambda: refresh_proactive(force=True)

    def open_proactive(session_id=None):
        nonlocal draft, watch_proactive
        unread = proactive_unread
        if session_id is None:
            entry = call_api('/proactive-chat/session')
            session_id = entry['id']
            unread = entry.get('unread', unread)
        if session_id is None:
            print('主动聊天尚未开启。')
            return
        path = f'/proactive-chat/session/{session_id}'
        history = call_api(path)['messages']
        saved = draft, composer.status, composer.session_status, composer.history, watch_proactive, composer.activity
        draft = ''
        watch_proactive = False
        composer.status, composer.session_status, composer.activity = 'Esc / /back 返回', '主动聊天', ''
        composer.history = []
        try:
            print('已打开主动聊天。输入 /back 返回。')
            for message in history:
                display_history_message(message)
            last_proactive = next((message for message in reversed(history) if message['source'] == 'proactive'), None)
            if last_proactive is not None:
                call_api(f"{path}/read/{last_proactive['id']}", method='PUT')
            pending = deque()
            question_id = None
            if last_proactive and history[-1] == last_proactive and unread:
                question_id = offer_question(last_proactive['content'], pending, last_proactive['id'])
            while True:
                answer_to, question_id = question_id, None
                if pending:
                    text = pending.popleft()
                    display_message(text, user=True)
                else:
                    composer.command_input = True
                    try:
                        text = composer.read('你 > ', draft, lambda _: [], cancel_on_escape=True)
                    finally:
                        composer.command_input = False
                    draft = ''
                if text is None or text.strip() in ('/back', '/exit'):
                    break
                text = text.strip()
                if text == '/delete':
                    choice = composer.read('永久删除主动聊天？输入 y 确认 > ', '', lambda _: [], cancel_on_escape=True)
                    if (choice or '').lower().strip() != 'y':
                        continue
                    call_api(path, method='DELETE')
                    print('已删除主动聊天，并关闭主动开口。')
                    break
                if text.startswith('/'):
                    print('输入 /back 返回，或用 /delete 删除主动聊天。')
                    continue
                if not text:
                    continue
                try:
                    body = {'prompt': text}
                    if answer_to is not None:
                        body['answer_to'] = answer_to
                    result, duration = request_daily_reply(body, path, queue=pending)
                except HTTPError as error:
                    print_error(str(http_error_detail(error)))
                    continue
                if result.get('conversation_space') == 'main':
                    print('新话题已在主会话中回复。')
                    display_history_message(next(m for m in result['messages'] if m['id'] == result['message_id']))
                    break
                for message in result['messages']:
                    if message['id'] == result['message_id']:
                        display_history_message(message)
                        if duration is not None:
                            composer.turn_duration(format_turn_duration(duration))
                        question_id = offer_question(message['content'], pending, message['id'])
                        break
        finally:
            draft, composer.status, composer.session_status, composer.history, watch_proactive, composer.activity = saved


    def skill_scope_path(path, **params):
        if active_project:
            params['project_key'] = active_project
            if task_id is not None:
                params['task_id'] = task_id
        return path + '?' + urlencode(params) if params else path

    def skill_worktree_available():
        nonlocal unavailable_worktree, available_skills
        if unavailable_worktree:
            return False
        if active_project and task is not None and task.get('worktree_location'):
            roots = worktree_roots(active_project)
            if _resume_worktree_project(task, roots) != active_project:
                unavailable_worktree = True
                available_skills = {}
                return False
        return True

    def refresh_skills(*, check_source_updates=False):
        nonlocal available_skills, next_skill_check
        if not skill_worktree_available():
            return {}
        try:
            options = {'check_source_updates': 'true'} if check_source_updates else {}
            skills = call_api(skill_scope_path('/runtime/skills', **options))
        except _LOOKUP_ERRORS:
            available_skills = {}
            raise
        finally:
            next_skill_check = monotonic() + _SKILL_REFRESH_SECONDS
        choices = skill_choices(skills)
        available_skills = {alias: completion_label(skill) for alias, skill in skill_menu(choices)}
        return choices

    def argument_hint(skill):
        return ' '.join(skill.get('argument-hint', '').translate(_TERMINAL_CONTROLS).split())[:120]

    def skill_group(skill):
        if skill.get('category') == 'personal':
            return '个人技能'
        if skill.get('category') == 'builtin':
            return '产品内置'
        if skill.get('scope') == 'project-source' or skill.get('project_source'):
            return '项目技能'
        if repo := skill.get('repository'):
            return ' '.join(repo.translate(_TERMINAL_CONTROLS).split())
        if skill.get('category') == 'external' or skill.get('scope') == 'local-source':
            return '外部技能'
        return ''

    def completion_label(skill):
        details = (skill_group(skill), '待导入' if skill.get('scope') in _SKILL_SOURCE_SCOPES else '',
                   skill.get('description'), argument_hint(skill), skill.get('install_source'))
        cleaned = (' '.join(value.translate(_TERMINAL_CONTROLS).split()) for value in details if value)
        return ' · '.join(filter(None, cleaned))

    def skill_menu(choices):
        named_versions = {skill['version'] for alias, skill in choices.items()
                          if skill.get('storage_alias') and alias != skill['storage_alias']}
        def order(pair):
            group = skill_group(pair[1])
            return ({'个人技能': 0, '项目技能': 1, '产品内置': 3}.get(group, 2), group)

        return ((alias, skill) for alias, skill in sorted(choices.items(), key=order)
                if alias != skill.get('storage_alias') or skill['version'] not in named_versions)

    def skill_choices(skills):
        skills = [item for item in skills if item.get('user_invocable', True)]
        installed = {item['alias']: item for item in skills if item.get('scope') not in _SKILL_SOURCE_SCOPES}
        sources, alternates = {}, {}
        for item in skills:
            if item.get('scope') in _SKILL_SOURCE_SCOPES:
                if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,99}', item['alias']):
                    continue
                invocation_alias = item.get('invocation_alias', item['alias'])
                sources.setdefault(invocation_alias, []).append(item)
            elif not item.get('personal_source') and (name := item.get('invocation_alias')):
                alternates.setdefault(name, []).append(item)
            for field in ('alternate_alias', 'qualified_alias'):
                if alternate := item.get(field):
                    alternates.setdefault(alternate, []).append(item)
        personal_aliases = {alias for group in (sources, alternates) for alias, matches in group.items()
                            if any(item.get('personal_source') for item in matches)}
        personal_names = {}
        for alias, item in installed.items():
            if item.get('personal_source'):
                personal_aliases.add(alias)
                if name := item.get('invocation_alias'):
                    personal_aliases.add(name)
                    personal_names.setdefault(name, []).append(item)
        installed = {alias: item for alias, item in installed.items()
                     if alias not in personal_aliases or not item.get('project_source')}
        for alias, matches in personal_names.items():
            if len(matches) == 1:
                installed.setdefault(alias, matches[0])
        for group in (sources, alternates):
            for alias, matches in group.items():
                if alias in personal_aliases:
                    matches = [item for item in matches
                               if item.get('scope') != 'project-source' and not item.get('project_source')]
                if group is alternates and len(matches) > 1:
                    directory_owners = [item for item in matches if item.get('directory_alias') == alias]
                    if directory_owners:
                        matches = directory_owners
                if len(matches) == 1:
                    installed.setdefault(alias, matches[0])
        return installed

    def source_install_alias(choice, alias, skills):
        if 'install_alias' in choice:
            return choice['install_alias']
        if alias == choice.get('alternate_alias') and skills.get(choice['alias']) is not choice:
            return alias
        return choice['alias']

    def command_candidates(text):
        if text.startswith('/') and not any(c.isspace() for c in text):
            first = ('/new', '/resume', '/work', '/status', '/model', '/skills', '/help')
            names = dict.fromkeys((*first, *_PRIMARY_COMMANDS))
            return [(name + ' ', len(name) + 1, _COMMANDS[name]) for name in names
                    if name.startswith(text) or (not text.isascii() and text[1:] in _COMMANDS[name])]
        return candidates(text)

    def candidates(text):
        if text.startswith('/wechat '):
            return _wechat_candidates(text)
        match = re.search(r'(?<!\S)@("[^"\n]*|[^\s@"]*)$', text)
        if match:
            prefix = match[1].removeprefix('"')
            base = Path(prefix or '.').expanduser()
            folder, partial = (base, '') if not prefix or prefix.endswith('/') else (base.parent, base.name)
            try:
                paths = sorted(path for path in folder.iterdir() if path.name.startswith(partial)
                               and path.name.isprintable() and '"' not in path.name and '@' not in path.name
                               and (partial.startswith('.') or not path.name.startswith('.')))[:8]
            except OSError:
                return []
            options = []
            for path in paths:
                resolved = str(path.absolute()) + ('/' if path.is_dir() else '')
                reference = '@"' + resolved + '" ' if any(char.isspace() for char in resolved) else '@' + resolved + ' '
                line = text[:match.start()] + reference
                options.append((line, len(line)))
            return options
        if any(char.isspace() for char in text):
            return []
        if text.startswith('/'):
            options = [(name + ' ', len(name) + 1, _COMMANDS[name])
                       for name in _PRIMARY_COMMANDS if name.startswith(text)]
            if text == '/':
                rank = {name: position for position, name in enumerate(_PRIMARY_COMMANDS)}
                options.sort(key=lambda item: rank.get(item[0].rstrip(), len(rank)))
            return options
        if not text.startswith('$'):
            return []
        options = []
        if monotonic() >= next_skill_check:
            try:
                refresh_skills()
            except _LOOKUP_ERRORS:
                return options
        for alias, hint in available_skills.items():
            name = '$' + alias
            if name.startswith(text):
                option = (name + ' ', len(name) + 1)
                options.append((*option, hint) if hint else option)
        return options

    def confirm_references(prompt, task, alias, *, project_root=None, trusted=False, inbox_paths=(), allow_upload=True):
        references = list(inbox_paths)
        for quoted, plain in _REFERENCE.findall(prompt):
            path = Path(quoted or plain).expanduser()
            if project_root is not None and not path.is_absolute():
                path = Path(project_root) / path
            try:
                resolved = path.resolve(strict=True)
                if trusted and (not resolved.is_relative_to(project_root) or protected_project_path(path)
                                or protected_project_path(resolved)):
                    print_error('引用超出本项目可读范围，请修改材料路径。')
                    return None
                references.append(str(path.absolute()) if trusted else str(resolved))
            except (OSError, ValueError, RuntimeError):
                print(f'找不到引用材料 {path}。'.translate(_TERMINAL_CONTROLS))
                return None
        if not references and trusted and project_root and uses_current_directory(prompt):
            references.append(str(project_root))
        if not references:
            return {}
        choices = call_api('/runtime/models' if task is None else f"/runtime/tasks/{task['id']}/models")
        model = choices['current'] or {}
        if task is None and alias:
            model = next((item for item in choices['models'] if item['alias'] == alias), model)
        if model.get('supports_tools') is False:
            print('当前模型仅支持聊天，请切换到支持工具的模型后引用文件。')
            return None
        names = list(dict.fromkeys(references))
        path = Path(names[0])
        question = _REFERENCE.sub('', prompt).strip()
        interpreted = parse_intent(question)
        suffix = path.suffix.lower()
        if (allow_upload and workspace_chat and len(names) == 1 and suffix in documents.FORMATS
                and model.get('configuration') and 0 < len(question) <= 4000
                and not interpreted.local_only
                and not documents.PRIVATE.search(str(path) + question)):
            purpose = documents.route(suffix, question)
            explicit = re.search('deepseek|云端|图文解析', question, re.I)
            if purpose == 'office' and explicit:
                purpose = documents.route(suffix, question, mode='图文' if documents.VISUAL.search(question) else '纯文字')
            if purpose != 'office' and (explicit or inbox_dialogue.action(question) == 'work' or documents.VISUAL.search(question)):
                try:
                    content, digest = document_snapshot(path)
                except (OSError, ValueError, RuntimeError) as error:
                    print_error(str(error).translate(_TERMINAL_CONTROLS))
                    return None
                details = [str(path), f'{len(content):,} 字节 · 读取{documents.LABELS[purpose]} · 页数和费用未知',
                           '问题：' + question, 'DeepSeek 保留副本 7 天，解析与问答可能收费。',
                           f"答案交给 {model.get('endpoint', '当前模型')}，原件只读。"]
                del content
                answer = permission_menu('允许将这份文件和问题交给 DeepSeek？',
                                         ['按原有方式读取，不上传到文件服务', '允许本次上传与问答', '取消'],
                                         details=[line.translate(_TERMINAL_CONTROLS) for line in details])
                if answer == 1:
                    return {'references': names, 'reference_configuration': model['configuration'],
                            'upload': {'path': str(path), 'confirmed': True, 'question': question,
                                       'purpose': purpose, 'digest': digest}}
                if answer != 0:
                    return None
        if trusted and not inbox_paths:
            return {'references': list(dict.fromkeys(references))} | (
                {'reference_configuration': model['configuration']} if 'configuration' in model else {})
        print(f"模型端点 {model.get('endpoint', '未知')}。本任务申请读取以下材料，授权最长 30 分钟。".translate(_TERMINAL_CONTROLS))
        if task is not None and task.get('permission', {}).get('state') == 'authorized':
            print('本任务现有工具授权也将使用更新后的截止时间。')
        for name in dict.fromkeys(references):
            print(f'  {name}'.translate(_TERMINAL_CONTROLS))
        confirmation = ('确认读取原件并在任务产物目录交付？输入“确认”或 y，回车取消 › '
                        if inbox_paths else '确认只读授权？[y/N] ')
        if input(confirmation).strip().lower() not in ({'y', '确认', '同意', '可以'} if inbox_paths else {'y'}):
            return None
        return {'references': list(dict.fromkeys(references))} | (
            {'reference_configuration': model['configuration']} if 'configuration' in model else {}
        )

    def authorize_tool(path, args):
        tool, _, raw_path = args.partition(' ')
        if tool == 'revoke' and not raw_path.strip():
            permission = call_api(path)['permission']
            if permission['state'] == 'revoked':
                print('当前任务授权已撤销。')
                return
            scope = {key: permission.get(key) for key in ('state', 'capabilities', 'read_files', 'read_roots', 'write_roots', 'skill_scripts')}
            print((f'任务 #{task_id} 撤销工具授权\n' + json.dumps(scope, ensure_ascii=False, indent=2))
                  .translate(_TERMINAL_CONTROLS))
            if input('确认撤销？[y/N] ').strip().lower() != 'y':
                return
            call_api(f'{path}/revoke', method='POST')
            print('工具授权已撤销；后续工具调用将被阻止，已发出的调用无法撤回。')
            return
        if tool == 'renew' and not raw_path.strip():
            permission = call_api(path)['permission']
            if permission['state'] not in {'authorized', 'expired'} or not permission.get('expires_at'):
                print('当前没有可续期的原授权。用 /permissions 查看授权状态。')
                return
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).replace(microsecond=0)
            body = {'renew': True, 'capabilities': permission['capabilities'], 'expires_at': expires_at.isoformat()}
            body.update({key: permission[key] for key in ('read_files', 'write_roots', 'skill_scripts')
                         if permission.get(key) is not None})
            scope = {key: permission.get(key) for key in ('capabilities', 'read_files', 'read_roots', 'write_roots', 'skill_scripts')}
            print((f'任务 #{task_id} 延长原授权，能力和范围不变\n'
                   f'{json.dumps(scope, ensure_ascii=False, indent=2)}\n'
                   f'有效至 {expires_at.astimezone().isoformat()}').translate(_TERMINAL_CONTROLS))
            if input('确认续期？[y/N] ').strip().lower() != 'y':
                return
            call_api(f'{path}/authorize', method='POST', body=body)
            print('续期已保存；任务尚未重新执行。可继续追问，受阻任务可用 /retry。')
            return
        binding = next((item for item in (*PI_TOOL_BINDINGS, DEEPSEEK_SEARCH_TOOL, WEB_FETCH_TOOL) if item.pi_name == tool), None)
        office = tool == 'office'
        if office:
            binding = next(item for item in PI_TOOL_BINDINGS if item.pi_name == 'bash')
        script_request = office or tool == 'bash' and raw_path.strip() == 'scripts'
        if binding is None or (not script_request and bool(raw_path.strip()) != (tool not in {'bash', 'web_fetch', 'web_search'})):
            print(_COMMANDS['/authorize'])
            return
        if not office and call_api(path)['permission']['state'] != 'declared':
            print('当前任务已处理首次授权。用 /permissions 查看授权状态。')
            return
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).replace(microsecond=0)
        body = {'initial': True, 'capabilities': [binding.capability], 'expires_at': expires_at.isoformat()}
        if office:
            try:
                base = Path(directory_project) if directory_project else Path.cwd()
                files = [(base / Path(name).expanduser()).resolve(strict=True) for name in shell_split(raw_path)]
                if len(files) > 32 or not all(path.is_file() for path in files):
                    raise ValueError
            except (OSError, ValueError, RuntimeError):
                print('请逐项指定最多 32 个文件，含空格的路径用引号包住。')
                return
            body.update(office=True, skill_scripts=True)
            scope = '固定办公 Skill 的断网脚本及基础命令。产物另存，脚本输出和授权文件内容可能进入当前模型上下文。'
            if files:
                body['capabilities'].append('document.read')
                body['read_files'] = list(dict.fromkeys(map(str, files)))
                scope += '\n只读材料\n' + '\n'.join(body['read_files'])
        elif tool == 'bash':
            scope = '工作区内通过策略审查的命令（' + '、'.join(sorted(RUNTIME_SHELL_COMMANDS)) + '）'
            if script_request:
                body['skill_scripts'] = True
                scope += '；当前固定 Skill 的隔离脚本，只使用获准材料和独立临时输出目录，不开放宿主网络或原件写入'
        elif tool in {'web_fetch', 'web_search'}:
            scope = ('此任务可读取公开 HTTP(S) 网页或使用 DeepSeek 官方搜索，不上传文件、不登录网站。')
        else:
            try:
                target = Path(raw_path.strip()).expanduser().resolve(strict=True)
                if not (target.is_file() if tool == 'read' else target.is_dir()):
                    raise ValueError
            except (OSError, RuntimeError, ValueError):
                print('读取授权需要现有文件，编辑和写入授权需要现有目录。')
                return
            scope = str(target)
            body['read_files' if tool == 'read' else 'write_roots'] = [scope]
        print(f'任务 #{task_id} 申请 {tool}\n范围 {scope}\n有效至 {expires_at.astimezone().isoformat()}'
              .translate(_TERMINAL_CONTROLS))
        if input('确认授权？[y/N] ').strip().lower() != 'y':
            return
        call_api(f'{path}/authorize', method='POST', body=body)
        print('授权已保存。受阻任务可用 /retry 重新执行。')

    def create_branch(source_task, body):
        try:
            return call_api(f'/runtime/tasks/{source_task}/fork', method='POST', body=body)
        except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
            if isinstance(error, HTTPError) and error.code == 422 and 'name' in body:
                print('请输入最多 200 个字符的非空名称，避免使用纯数字或恢复选项。')
            elif isinstance(error, HTTPError) and error.code in (404, 409, 422):
                detail = http_error_detail(error)
                print((detail if isinstance(detail, str) else '无法建立分支。').translate(_TERMINAL_CONTROLS))
            elif isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                raise
            else:
                if body.get('background'):
                    print('后台分支结果未确认，请先用 /tasks 核对。')
                else:
                    print('分支结果未确认，请先用 /resume 核对会话记录。')
            return None

    def rename_session(path, task, name):
        try:
            result = call_api(f'{path}/session-name', method='PUT', body={'name': name})
        except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
            if isinstance(error, HTTPError) and error.code == 422:
                print('请输入可与会话 ID 和选项区分的非空名称。')
            elif isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                raise
            else:
                print('重命名结果未确认，请用 /resume 核对会话标题。')
            return False
        task['session_name'] = result['name']
        print(f"会话已命名为 {result['name']}。")
        return True

    def preview_session(session_id, *, styled=False):
        daily = str(session_id).startswith('daily-chat:')
        proactive_chat = str(session_id).startswith('proactive-chat:')
        target = (f'/daily-chat?limit=6&session_id={str(session_id).split(":", 1)[1]}' if daily
                  else f'/proactive-chat/session/{str(session_id).split(":", 1)[1]}' if proactive_chat
                  else f'/runtime/sessions/{session_id}')
        try:
            history = call_api(target)
        except _LOOKUP_ERRORS as error:
            if isinstance(error, HTTPError) and error.code not in (404, 429) and not 500 <= error.code < 600:
                raise
            print_error('暂时无法预览会话。')
            return
        title = '主动聊天预览' if proactive_chat else '日常聊天预览' if daily else f'会话 #{session_id} 预览'
        print(f'  {title}\n' if styled else title)
        if 'resume_messages' in history:
            print('对话已压缩。')
        for message in history.get('resume_messages', history['messages'])[-6:]:
            content = ' '.join(message['content'].translate(_TERMINAL_CONTROLS).split())
            excerpt = content[:300] + ('…' if len(content) > 300 else '')
            if message['role'] == 'user':
                excerpt = f'你 > {excerpt}'
            elif message.get('interrupted'):
                excerpt += '（未完成）'
            if styled:
                display_message(content[:300] + ('…' if len(content) > 300 else ''),
                                user=message['role'] == 'user', interrupted=message.get('interrupted', False))
            else:
                print(excerpt)
        with composer.active():
            print('按 Esc 或回车返回选择器。', flush=True)
            while composer.key(None) not in ('escape', 'enter', 'eof'):
                pass

    def pick_session(sessions, *, filter_term=None, worktrees=False, git_branch=False, plain_search=False,
                     full_screen=False, notice='', archived=False, scope='所有项目'):
        interactive = composer.available

        def label(item):
            badge = '  [后台]' if interactive and item.get('chat_detached') else ''
            return f"#{item['session_id']}  {item['status']}{badge}  {item['title']}".translate(_TERMINAL_CONTROLS)

        if quick_picker and full_screen:
            return composer.navigate_spaces(sessions, refresh_navigation, str((task or {}).get('session_id') or ''),
                                            in_work_hub or task is not None)
        if full_screen and workspace_chat and navigation_summary and not archived and not filter_term and scope == '所有项目':
            sessions, _ = space_sessions(sessions)
        else:
            sessions = sorted(sessions, key=lambda item: not str(item['session_id']).startswith('daily-chat:'))
        if not full_screen:
            for item in sessions:
                print(label(item))
        if not interactive:
            if not sessions:
                print('没有匹配的会话。')
            ids = {str(item['session_id']) for item in sessions}
            prompt = ('输入列表中的会话 ID 或新的搜索词，回车取消 > ' if plain_search
                      else '输入会话 ID 或 /搜索词，回车取消 > ')
            while True:
                choice = input(prompt).strip()
                if not choice or choice in ids:
                    return choice
                if plain_search and not (choice.isascii() and choice.isdecimal()):
                    search = choice
                elif not plain_search and choice.startswith('/'):
                    search = choice[1:].strip()
                else:
                    print('请从当前列表选择会话 ID。')
                    continue
                if len(search) <= 200:
                    return '/' + search
                print('搜索词最多 200 个字符。')

        escape_hint = 'Esc 清除搜索' if filter_term else 'Esc 关闭列表'

        def directory_label(item):
            if str(item['session_id']).startswith('proactive-chat:'):
                return '主动消息'
            return '主会话' if str(item['session_id']).startswith('daily-chat:') else item.get('directory')

        if full_screen:
            groups = {}
            for item in sessions:
                groups.setdefault(directory_label(item), []).append(item)
            sessions = [item for group in groups.values() for item in group]
        else:
            print(f'↑/↓ 选择，Ctrl+R 重命名，空格预览，回车打开，{escape_hint}。也可输入列表中的会话 ID。')
            print('按 / 搜索会话，Ctrl+A 切换所有项目。'
                  + (' Ctrl+W 切换关联工作树。' if worktrees else '')
                  + (' Ctrl+B 切换当前 Git 分支筛选。' if git_branch else ''))
        start = 0

        def render_page(index, number, size):
            nonlocal start
            width = max(1, size.columns)
            console, _, _ = composer.transcript_console(width)
            rows, start = session_picker_lines(
                sessions, index, start, width, size.lines, directory_label=directory_label,
                title='已归档' if archived else '恢复会话', scope=scope,
                search=filter_term, notice=f'会话 ID  {number}' if number else notice,
                worktrees=worktrees, git_branch=git_branch,
            )
            print('\x1b[H\x1b[J', end='')
            console.print(*rows, sep='\n', end='', crop=False)
            sys.stdout.flush()

        ids = {str(item['session_id']): index for index, item in enumerate(sessions)}
        index = 0
        while True:
            number = ''
            search_draft = None
            with composer.active():
                try:
                    while True:
                        current = sessions[index] if sessions else None
                        selected = f'> {label(current)}' if current else '没有匹配的会话。'
                        if full_screen:
                            size = composer.size()
                            render_page(index, number, size)
                        else:
                            print('\r\x1b[2K' + (f'会话 ID 或搜索词 > {number}' if number else selected),
                                  end='', flush=True)
                        key = composer.key(0.25 if full_screen else None)
                        if key is None and full_screen:
                            # Poll for a resize even when no key is pressed.
                            while key is None and size == composer.size():
                                key = composer.key(0.25)
                            if key is None:
                                continue
                        if key == 'paste_start':
                            composer.edit(key)
                            search_draft = ''
                            break
                        if key == 'escape':
                            return '/' if filter_term else None
                        if key == 'eof':
                            return None
                        if full_screen and key == 'detach':
                            return 'toggle_archive'
                        if (key == 'all_projects' or (key == 'all_worktrees' and worktrees)
                                or (key == 'current_branch' and git_branch)):
                            return key
                        if key == 'enter':
                            if current and (not number or number in ids):
                                return number or str(current['session_id'])
                            if number:
                                return '/' + number
                        elif key in ('up', 'down', ('text', 'k'), ('text', 'j')):
                            step = -1 if key in ('up', ('text', 'k')) else 1
                            if sessions:
                                index = (index + step) % len(sessions)
                            number = ''
                        elif key == ('text', '/'):
                            search_draft = filter_term or ''
                            break
                        elif key in ('rename', 'preview', ('text', ' ')) and current:
                            if not number or number in ids:
                                index = ids[number] if number else index
                                break
                            number = ''
                        elif key == 'backspace':
                            number = number[:-1]
                        elif isinstance(key, tuple):
                            text = key[1]
                            if text.isascii() and text.isdecimal():
                                if len(number) == 19:
                                    search_draft = number + text
                                    break
                                number += text
                            elif text.isprintable() and not text.isspace():
                                search_draft = number + text
                                break
                finally:
                    print('\x1b[H\x1b[J' if full_screen else '\r\x1b[2K', end='', flush=True)
            if search_draft is not None:
                search = composer.read('搜索会话 > ', search_draft, lambda _: [], cancel_on_escape=True)
                if search is None:
                    continue
                search = search.strip()
                if 0 < len(search) <= 200 or (not search and filter_term):
                    return '/' + search
                if search:
                    if full_screen:
                        notice = '搜索词最多 200 个字符。'
                    else:
                        print('搜索词最多 200 个字符。')
                continue
            item = sessions[index]
            if item['session_id'] in ('daily', 'hub'):
                notice = '按回车进入该空间。'
                continue
            if key in ('preview', ('text', ' ')):
                recent = composer.recent
                try:
                    preview_session(item['session_id'], styled=full_screen)
                finally:
                    composer.recent = recent
                continue
            if str(item['session_id']).startswith(('daily-chat:', 'proactive-chat:')):
                notice = '总会话使用固定名称。'
                continue
            name = composer.read('新会话名称，留空取消 > ', '', lambda _: [])
            if name.strip() and rename_session(f"/runtime/tasks/{item['task_id']}", item, name):
                item['title'] = item['session_name']

    def default_picker_query(roots=None):
        project_query = {'project_key': [session_project]} if session_project else {}
        if directory_project and not project_key:
            if roots is None:
                roots = worktree_roots(directory_project)
            current = Path(directory_project)
            current_root = max((root for root in roots if current.is_relative_to(root)),
                               key=lambda root: len(root.parts), default=None)
            if current_root is not None:
                return _worktree_query(directory_project, include_start=True, roots=[current_root])
        return project_query

    def browse_sessions(sessions, query, *, scope=None, worktree_query=None, plain_search=False, full_screen=False):
        can_expand_worktrees = False
        branch_digest = None
        if composer.available:
            directory = directory_project or str(Path.cwd())
            roots = worktree_roots(directory)
            project_query = default_picker_query(roots)
            if worktree_query is None:
                worktree_query = _worktree_query(directory, roots=roots)
            worktree_digests = worktree_query.get('worktree_digest', ())
            can_expand_worktrees = len(worktree_digests) > 1
            branch_digest = git_branch_digest(directory) if worktree_digests else None
            if sessions is None and not full_screen and scope is None:
                query = project_query
        notice = ''

        def fetch(query):
            if full_screen or (workspace_chat and composer.available):
                query = query | {'picker': 'true'}
                if workspace_chat:
                    query['include_daily_chat'] = 'true'
            return call_api('/runtime/sessions' + ('?' + urlencode(query, doseq=True) if query else ''))

        while True:
            if sessions is None:
                sessions = fetch(query)
            selection = pick_session(sessions, filter_term=query.get('title_contains'),
                                     worktrees=can_expand_worktrees, git_branch=bool(branch_digest), plain_search=plain_search,
                                     full_screen=full_screen, notice=notice, archived=bool(query.get('archived')),
                                     scope='关联工作树' if scope == 'all_worktrees' else
                                     '当前项目' if query.get('project_key') else '所有项目')
            next_scope = scope
            if selection == 'toggle_archive':
                next_query = query.copy()
                if not next_query.pop('archived', None):
                    next_query['archived'] = 'true'
                notice = ''
            elif selection in ('all_projects', 'all_worktrees'):
                previous_filter = {key: value for key, value in query.items()
                                   if key in ('name', 'title_contains', 'branch_digest', 'archived')}
                next_scope = None if selection == scope else selection
                scope_query = {'all_projects': {}, 'all_worktrees': worktree_query, None: project_query}[next_scope]
                next_query = scope_query | previous_filter
                notice = {'all_projects': '范围为所有项目。', 'all_worktrees': '范围为当前仓库的所有工作树。',
                          None: '已返回默认范围。'}[next_scope]
            elif selection == 'current_branch':
                next_query = query.copy()
                if next_query.pop('branch_digest', None):
                    notice = '显示所有 Git 分支的会话。'
                else:
                    next_query['branch_digest'] = branch_digest
                    notice = '仅显示当前 Git 分支的会话。'
            elif selection and selection.startswith('/'):
                next_query = {key: value for key, value in query.items() if key not in ('name', 'title_contains')}
                if search := selection[1:]:
                    next_query['title_contains'] = search
                    notice = f'搜索会话：{search}'.translate(_TERMINAL_CONTROLS)
                else:
                    notice = '已清除会话搜索。'
            else:
                return selection
            try:
                refreshed = fetch(next_query)
            except _LOOKUP_ERRORS as error:
                if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                    raise
                notice = '暂时无法刷新会话列表，可在当前列表重试。'
                if not full_screen:
                    print(notice)
                continue
            sessions, query, scope = refreshed, next_query, next_scope
            if not full_screen:
                print(notice)

    def load_input_history(history):
        input_histories[history['task_id']] = [
            message['content'].translate(_TERMINAL_CONTROLS)
            for message in history['messages'] if message['role'] == 'user'
        ]

    def background_task_groups(result):
        groups = {'需要处理': [], '进行中': [], '已结束': []}
        for item in result:
            status = item['status']
            action = _TASK_ACTIONS.get(item.get('pending_action'))
            state, hint = action or (_TASK_LABELS.get(status, status), '')
            if action or status in ('awaiting_user', 'blocked', 'paused'):
                group = '需要处理'
                if not hint:
                    hint = {'awaiting_user': '打开任务核对待确认事项',
                            'blocked': '打开任务查看受阻原因',
                            'paused': '打开任务后可继续'}.get(status, '')
            elif status == 'running':
                group = '进行中'
                if item['id'] != task_id:
                    watched_tasks.add(item['id'])
                if item.get('recovered'):
                    hint = '已从上次进度接续'
            else:
                group = '已结束'
                if item.get('has_artifacts'):
                    hint = '打开后用 /artifacts 查看产物'
            reason = item.get('recovery_block_message', '')
            title = item['title'].partition('\n')[0].strip() or '未命名任务'
            groups[group].append((item['id'], state, title, ' · '.join(filter(None, (hint, reason)))))
        return groups

    def status_endpoint(task, alias):
        if task is not None:
            return f"/runtime/tasks/{task['id']}?refresh_balance=true"
        query = '?' + urlencode({'alias': alias}) if alias else ''
        return '/runtime/model-balance' + query

    def status_pages(task):
        snapshot = task or {}
        daily = task is None and workspace_chat and not in_work_hub
        choices = footer_models or {}
        default = (choices.get('daily_model') if daily else None) or choices.get('current') or {}
        alias = model_alias or default.get('alias')
        selection = (snapshot.get('model_selection') or {}) if task is not None else next(
            (item for item in choices.get('models', ()) if item['alias'] == alias),
            default if alias == default.get('alias') else {'alias': alias},
        )
        model = selection.get('model') or selection.get('alias') or '未知'
        thinking = snapshot.get('thinking_level') if task is not None else choices.get('thinking_levels', {}).get(
            alias, choices.get('thinking_level') if alias == default.get('alias') else None,
        )
        directory = snapshot.get('project_directory')

        def load(tab):
            nonlocal snapshot
            fields = []
            if tab == 0:
                try:
                    current = call_api(status_endpoint(task, alias if daily else model_alias))
                except _LOOKUP_ERRORS as error:
                    current = None
                    balance_error = ('不可查询（当前模型未配置或运行时未启用）'
                                     if task is None and isinstance(error, HTTPError) and error.code == 404
                                     else '暂时无法查询')
                if task is not None and current is not None:
                    snapshot = current
                fields = [('当前模型', model), ('思考程度', thinking or '未知')]
                source = (last_daily_reply or {}) if daily else snapshot
                usage = source.get('usage') or {}
                count = usage.get('reported_tokens')
                if count is None:
                    tokens = '未知'
                else:
                    tokens = f'{count:,}' + ('（部分）' if usage.get('token_status') == 'partial' else '')
                if daily and last_daily_reply:
                    previous = source.get('model_selection') or {}
                    previous_model = previous.get('model') or previous.get('alias')
                    if previous_model:
                        tokens += f' · {previous_model}'
                fields.append(('上一轮 Token' if daily else '任务 Token', tokens))
                breakdown = usage.get('token_breakdown') or {}
                counts = []
                for key, label in (('input', '输入'), ('output', '输出'), ('cache_read', '缓存读'),
                                   ('cache_write', '缓存写'), ('reasoning', '其中推理')):
                    item = breakdown.get(key) or {}
                    if (amount := item.get('tokens')) is not None:
                        suffix = '（部分）' if item.get('status') == 'partial' else ''
                        counts.append(f'{label} {amount:,}{suffix}')
                if counts:
                    fields.append(('Token 明细', ' / '.join(counts)))
                remaining, limit = usage.get('context_chars_remaining'), usage.get('context_chars_limit')
                if remaining is not None and limit:
                    ratio = min(1, max(0, remaining / limit))
                    filled = round(ratio * 10)
                    fields.append(('上下文余量', f'{"█" * filled}{"░" * (10 - filled)} {ratio:.0%} · 按字符估算'))
                else:
                    fields.append(('上下文余量', '未知'))
                for key, limit_key, label in (('model_turns', 'model_turn_limit', '模型回合'),
                                              ('tool_calls', 'tool_call_limit', '工具调用'),
                                              ('tool_proposals', 'tool_proposal_limit', '工具提议')):
                    maximum = usage.get(limit_key)
                    used = usage.get(key)
                    if used is not None:
                        text = f'{used}/{maximum}（余 {maximum - used}）' if maximum is not None else str(used)
                        fields.append((label, text))
                if usage.get('approval_reviews'):
                    fields.append(('独立审批', f"{usage['approval_reviews']} 次（已计入模型用量）"))
                balance = (current or {}) if task is None else usage.get('account_balance') or {}
                if current is None and balance:
                    balance = balance | {'stale': True}
                if current is None and not balance:
                    fields.append(('账户余额', balance_error))
                else:
                    fields.extend((label, value or None) for line in format_account_balance(balance).split(' | ')
                                  for label, _, value in [line.partition('：')])
            elif tab == 1:
                fields = [('模型连接', selection.get('endpoint') or '未知'),
                          ('工作目录', directory or directory_project or str(Path.cwd()))]
                if directory:
                    query = urlencode({'project_path': directory})
                    try:
                        settings = call_api(f'/runtime/project-permissions?{query}')
                        mode = {'interactive': '交互审批', 'unattended': '无人值守', 'smart': '智能审批'}.get(settings.get('mode'), '未知')
                        if settings.get('delegated'):
                            mode = '替我审批'
                        fields.extend([('审批模式', mode), ('目录信任', '已信任' if settings['trusted'] else '未信任')])
                    except _LOOKUP_ERRORS:
                        fields.append(('项目权限', '暂时无法查询'))
                    try:
                        paths = call_api(f"/runtime/tasks/{task['id']}/project-reads")['paths']
                        fields.append(('已记住的只读范围', f'{len(paths)} 项 · /reads 查看' if paths else '无'))
                    except _LOOKUP_ERRORS:
                        fields.append(('已记住的只读范围', '暂时无法查询'))
            elif tab == 2:
                title = (snapshot.get('session_name') or snapshot.get('goal')) if task is not None else (
                    pending_session_name or daily_title)
                state = snapshot.get('status')
                action = _TASK_ACTIONS.get(snapshot.get('pending_action'))
                phase = '已中断' if snapshot.get('interrupted_web_resume_available') else (
                    action[0] if action else _TASK_LABELS.get(state, state or '就绪'))
                fields = [('会话名称', title or '新会话'),
                          ('会话类型', '主会话' if daily else '项目会话' if directory else '任务会话'),
                          ('执行状态', phase)]
                if task is not None:
                    fields.insert(2, ('任务编号', f"#{task['id']}"))
                    if action:
                        fields.append(('下一步', action[1]))
                    if snapshot.get('interrupted_web_resume_available'):
                        fields.append(('下一步', '网页读取已中断，可输入「继续」'))
                    if reason := snapshot.get('recovery_block_message'):
                        fields.append(('恢复提示', reason))
                    plan = snapshot.get('resume_plan') or {}
                    if plan.get('total_count'):
                        fields.append(('执行进度', f"{plan.get('completed_count', 0)}/{plan['total_count']} 步"))
                    if step := plan.get('next_step'):
                        action = {'resume_step': '继续执行', 'rebuild_from_step': '从这里重建',
                                  'wait_for_user_confirmation': '等待确认', 'retry_after_review': '核对后重试'}.get(
                                      plan.get('status'), plan.get('status', '待处理'))
                        fields.append(('恢复位置', f"{step.get('title', step.get('step_key', '未命名步骤'))} · {action}"))
                    fields.extend((message, None) for message in runtime_status_guidance(snapshot))
                try:
                    background = call_api('/runtime/background')
                    fields.append(('后台服务', background.get('summary', '未知')))
                    if background.get('attention'):
                        fields.append(('后台待核对', '、'.join(row.get('name', '后台任务') for row in background['attention'])))
                    recovery = call_api('/runtime/background/recovery')
                    if recovery.get('count'):
                        fields.append(('待处理事项', recovery.get('summary', '有事项需要核对')))
                except _LOOKUP_ERRORS:
                    fields.append(('后台服务', '暂时无法查询'))
            elif tab == ACTIVITY_TAB:
                # Activity is a concise user-facing view over existing runtime evidence.
                # It deliberately avoids a parallel activity store or business-specific labels.
                if task is not None:
                    state = snapshot.get('status')
                    action = _TASK_ACTIONS.get(snapshot.get('pending_action'))
                    phase = '已中断' if snapshot.get('interrupted_web_resume_available') else (
                        action[0] if action else _TASK_LABELS.get(state, state or '就绪'))
                    fields.append(('当前工作', phase))
                    if action:
                        fields.append(('下一步', action[1]))
                    plan = snapshot.get('resume_plan') or {}
                    if plan.get('total_count'):
                        fields.append(('执行进度', f"{plan.get('completed_count', 0)}/{plan['total_count']} 步"))
                    if reason := snapshot.get('recovery_block_message'):
                        fields.append(('需要核对', reason))
                    if snapshot.get('interrupted_web_resume_available'):
                        fields.append(('需要核对', '网页读取已中断，可输入“继续”'))
                    approval = (snapshot.get('pending_local_approval')
                                or snapshot.get('pending_web_approval'))
                    if approval:
                        tool = approval.get('tool') or '当前操作'
                        target = approval.get('url') or approval.get('path') or approval.get('target')
                        label = '允许这次' if approval.get('tool') in {'web_search', 'web_fetch'} else '等待你的决定'
                        detail = tool
                        if target:
                            detail += ' · ' + str(target)
                        fields.append((label, detail))
                    if pending := snapshot.get('pending_confirmation'):
                        fields.append(('结果待核实', pending.get('tool') or '上一步操作'))
                    artifacts = snapshot.get('artifacts') or ()
                    if artifacts:
                        status_labels = {
                            'building': '正在生成', 'ready': '已生成', 'accepted': '已接受',
                            'superseded': '已被新版本替代', 'failed': '生成失败',
                        }
                        recent = []
                        for item in reversed(artifacts[-3:]):
                            label = item.get('format') or item.get('kind') or '结果'
                            version = item.get('version')
                            if version is not None:
                                label += f' · 第 {version} 版'
                            label += ' · ' + status_labels.get(item.get('status'), '状态待核实')
                            if location := (item.get('archive_path') or item.get('file_path')):
                                label += ' · ' + Path(location).name
                            recent.append(label)
                        fields.append(('最近结果', '；'.join(recent)))
                    deliveries = snapshot.get('delivery_summary') or ()
                    if deliveries:
                        delivery_text = []
                        for item in deliveries[-3:]:
                            channel = item.get('channel_text') or item.get('channel') or '外部渠道'
                            delivery_text.append(f"{channel}：{item.get('status_text', '状态待核实')}")
                        fields.append(('发送状态', '；'.join(delivery_text)))
                try:
                    background = call_api('/runtime/background')
                    fields.append(('后台服务', background.get('summary', '未知')))
                    attention = background.get('attention') or ()
                    if attention:
                        fields.append(('后台变化', '、'.join(row.get('name', '后台任务') for row in attention)))
                    recovery = call_api('/runtime/background/recovery')
                    if recovery.get('count'):
                        fields.append(('待我处理', recovery.get('summary', '有事项需要核对')))
                    elif not fields:
                        fields.append(('当前活动', '没有需要处理的变化'))
                except _LOOKUP_ERRORS:
                    fields.append(('后台服务', '暂时无法查询'))
            elif tab == STORAGE_TAB:
                try:
                    fields = storage_fields(call_api('/runtime/doctor?storage=true')['confirmed'].get('database', {}))
                except _LOOKUP_ERRORS:
                    fields = [('本机存储', '暂时无法检查，请稍后再试。')]
            elif tab == PERMISSIONS_TAB:
                params = '?' + urlencode({'task_id': task['id']}) if task else ''
                try:
                    fields = permission_fields(call_api('/runtime/approval-review' + params))
                except _LOOKUP_ERRORS:
                    fields = [('审批记录', '暂时无法查询')]
            else:
                try:
                    groups = background_task_groups(call_api('/runtime/tasks'))
                except _LOOKUP_ERRORS:
                    return [(None, '暂时无法查询任务，可重新打开面板。', None)]
                rows = []
                for group, items in groups.items():
                    if items:
                        rows.append((None, group, None))
                        rows.extend((number, f'#{number}  {state}  {title}', hint)
                                    for number, state, title, hint in items)
                return rows or [(None, '暂无后台任务。可用 /work 交办项目任务。', None)]
            return [(None, label, value) for label, value in fields]

        return load

    def show_status(task):
        daily = task is None and workspace_chat and not in_work_hub
        if daily:
            print('当前会话：主会话')
            choices = footer_models or {}
            if not choices:
                try:
                    choices = call_api('/runtime/models')
                except _LOOKUP_ERRORS:
                    pass
            default = choices.get('current') or {}
            saved = choices.get('daily_model') or {}
            selected = model_alias or saved.get('alias') or default.get('alias')
            models = {item['alias']: item.get('model') for item in choices.get('models', ())}
            if default.get('alias'):
                models[default['alias']] = default.get('model')
            if saved.get('alias'):
                models[saved['alias']] = saved.get('model')
            print(f"当前模型：{models.get(selected) or selected or default.get('model') or '未知'}"
                  .translate(_TERMINAL_CONTROLS))
            if last_daily_reply is not None:
                selection = last_daily_reply['model_selection']
                actual = selection['alias']
                actual_name = models.get(actual) or actual or '模型未知'
                previous = last_daily_reply | {'model_selection': selection | {'alias': actual_name}}
                print(('上一轮用量：' + format_chat_status(previous)).translate(_TERMINAL_CONTROLS))
            else:
                print('上一轮用量：未知')
        elif in_work_hub:
            print('当前会话：工作进展 · 总会话')
        status_path = status_endpoint(task, selected if daily else model_alias)
        try:
            current = call_api(status_path)
        except HTTPError as error:
            if task is None and error.code == 404:
                prefix = '' if daily else '尚未提交任务。 | '
                print(prefix + '账户余额：不可查询（当前模型未配置或运行时未启用）')
                return
            if error.code != 429 and not 500 <= error.code < 600:
                raise
            print_error('暂时无法查询任务状态，可再次输入 /status。')
            return
        except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
            print_error('暂时无法查询任务状态，可再次输入 /status。')
            return
        if daily:
            print(format_account_balance(current).translate(_TERMINAL_CONTROLS))
        else:
            status_line = ('尚未提交任务。 | ' + format_account_balance(current) if task is None
                           else format_runtime_status(current))
            print(status_line.translate(_TERMINAL_CONTROLS))

    try:
        while True:
            watch_proactive = workspace_chat and task_id is None
            task = None
            queue = deque()
            deferred_steers = deque()
            steering = {}
            send_after_interrupt = False
            if task_id is not None:
                path = f'/runtime/tasks/{task_id}'
                task = resumed_task if resumed_task is not None else call_api(path)
                resumed_task = None
                if task.get('session_deleted_at'):
                    print('此会话已删除。')
                    task_id, opened_history, pending_session_name = None, False, None
                    continue
                if task_id in detached_inputs:
                    saved_draft, queue, detach_confirmed = detached_inputs.pop(task_id)
                    draft = draft or saved_draft
                    if (task['status'] not in ('running', 'completed') or task.get('recovery_required')
                            or (task['status'] == 'completed' and not detach_confirmed)):
                        draft = merge_drafts(*queue, draft)
                        queue.clear()
                if pending_session_name:
                    if task['mode'] != 'interactive':
                        print('会话名称需要交互任务。')
                        raise SystemExit(1)
                    if task['status'] == 'running' and task.get('chat_detached'):
                        print(f'会话 #{task_id} 正在后台运行。请在交互终端用 /tasks {task_id} 接管。')
                        raise SystemExit(1)
                    if not rename_session(path, task, pending_session_name):
                        raise SystemExit(1)
                    pending_session_name = None
                if task_id not in input_histories and task.get('session_id') is not None:
                    load_input_history(call_api(f"/runtime/sessions/{task['session_id']}"))
                composer.history = input_histories.setdefault(task_id, [])
                streamed = ''
                shown_until = 0
                if (task['status'] == 'running' and not task.get('recovery_required')
                        and task['mode'] == 'interactive' and not opened_history):
                    queue_in_composer = False
                    activity_started = monotonic()
                    shown_approval = None
                    if styled_chat:
                        composer.status = format_chat_footer(task).translate(_TERMINAL_CONTROLS)
                        update_session_status(task, session_project)
                    else:
                        print(format_runtime_status(task).translate(_TERMINAL_CONTROLS), flush=True)
                    sequence = 0
                    in_line = False
                    next_progress_check = 0.0
                    checked_steer = None
                    progress_disconnected = False
                    composer.reset(draft)
                    draft = ''
                    with composer.active():
                        try:
                            while task['status'] == 'running' and not task.get('recovery_required'):
                                check_watched_tasks()
                                local = task.get('pending_local_approval')
                                composer.approval_local = bool(local)
                                approval = local or task.get('pending_web_approval')
                                composer.approval_once = bool(approval and not local and not (approval.get('urls') or approval.get('need_content')))
                                urls = [url.translate(_TERMINAL_CONTROLS) for url in
                                        (approval.get('urls') or [approval['url']])] if approval and 'url' in approval else []
                                approval_target = '\n'.join(urls) if urls else str(approval.get('query', '')).translate(_TERMINAL_CONTROLS) if approval else ''
                                if local:
                                    approval_target = local['title'].translate(_TERMINAL_CONTROLS)
                                if styled_chat:
                                    targets = approval_target
                                    approval_id = approval['id'] if approval else None
                                    if shown_approval != approval_id or composer.approval_url != targets:
                                        shown_approval = approval_id
                                        composer.clear()
                                        composer.approval_url = targets
                                        composer.approval_search = bool(approval and approval.get('tool') == 'web_search')
                                        composer.approval_choice = False
                                        composer.keymap_offset = None
                                elif approval and approval['id'] != shown_approval:
                                    shown_approval = approval['id']
                                    composer.clear()
                                    if in_line:
                                        print()
                                        in_line = False
                                    action = 'web_search 请求搜索' if approval.get('tool') == 'web_search' else 'web_fetch 请求读取'
                                    print(('本次项目操作' if local else action) + ' ' + approval_target, flush=True)
                                    print('按 Y 仅允许本次，N 或 Esc 拒绝。' if local else ('按 O 仅允许这一次。' if composer.approval_once else '') + '允许此任务在 30 分钟内使用 DeepSeek 官方联网工具。按 Y 同意，N 或 Esc 拒绝。', flush=True)
                                refresh_activity(task, started=activity_started)
                                if styled_chat and not composer.pasting and (
                                        composer.draft_dirty or not composer.drawn or composer.drawn_size != composer.size()):
                                    composer.render('› ')
                                key = composer.key(0.25)
                                if styled_chat and not approval and composer.handle_keymap(key):
                                    key = None
                                if styled_chat and not approval and key is not None and composer.edit_pending(key):
                                    key = None
                                if not styled_chat or key in ('enter', 'tab', 'detach', 'escape') or (approval and key):
                                    composer.clear()
                                if approval:
                                    if not composer.available:
                                        try:
                                            answer = input('仅允许本次项目操作？[y/N] ' if local else '授权联网？[y/N] ').strip().lower()
                                            approved = 'once' if composer.approval_once and answer == 'o' else answer == 'y'
                                        except (EOFError, KeyboardInterrupt):
                                            approved = False
                                    else:
                                        approved = composer.handle_approval_key(key)
                                    if approved is not None:
                                        try:
                                            endpoint = 'local-approval' if local else 'web-approval'
                                            call_api(f'{path}/{endpoint}', method='POST',
                                                     body={'request_id': approval['id'], 'approved': bool(approved),
                                                           **({'once': True} if local or approved == 'once' else {})})
                                        except _LOOKUP_ERRORS:
                                            print_error('审批结果未确认，正在重新查询。')
                                        composer.approval_url = ''
                                        task.pop('pending_local_approval' if local else 'pending_web_approval', None)
                                        next_progress_check = 0.0
                                    key = None
                                if key == 'detach':
                                    queue.extendleft(reversed(deferred_steers))
                                    deferred_steers.clear()
                                    saved_draft = '' if queue_in_composer else composer.snapshot()
                                    try:
                                        call_api(f'{path}/detach', method='POST')
                                    except (URLError, TimeoutError, ConnectionError) as error:
                                        if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                            raise
                                        watched_tasks.add(task_id)
                                        detached_inputs[task_id] = (saved_draft, queue, False)
                                        print(f'\n后台标记未确认，任务 #{task_id} 已加入后台跟进。用 /tasks {task_id} 核对。', flush=True)
                                        task_id = None
                                        break
                                    watched_tasks.add(task_id)
                                    detached_inputs[task_id] = (saved_draft, queue, True)
                                    print(f'\n任务 #{task_id} 继续运行。用 /tasks {task_id} 返回。')
                                    task_id = None
                                    break
                                if key == 'escape':
                                    draft = '' if queue_in_composer else composer.snapshot()
                                    target = f'{path}/interrupt'
                                    if steering:
                                        send_after_interrupt = True
                                        checked_steer = next(iter(steering))
                                        target += '?' + urlencode({'steer_id': checked_steer})
                                    try:
                                        task = call_api(target, method='POST')
                                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
                                        if (isinstance(error, HTTPError) and error.code not in (409, 429)
                                                and not 500 <= error.code < 600):
                                            raise
                                        draft = ''
                                        next_progress_check = 0.0
                                        if not isinstance(error, HTTPError) or error.code != 409:
                                            print('\n停止请求结果未确认，输入已保留，将读取任务状态。', flush=True)
                                            in_line = False
                                    continue
                                if key in ('enter', 'tab'):
                                    text = composer.text.strip()
                                    if not text:
                                        continue
                                    if key == 'enter' and text.split(maxsplit=1)[0] == '/queue':
                                        composer.reset(manage_queue(path, task_id, text))
                                        continue
                                    if key == 'enter' and _PAUSE_ORDER.fullmatch(text):
                                        try:
                                            task = call_api(f'{path}/pause', method='POST')
                                        except _LOOKUP_ERRORS:
                                            print_error('暂停结果未确认，输入已保留，将核对当前状态。', flush=True)
                                            next_progress_check = 0.0
                                        else:
                                            composer.reset(queue[-1] if queue_in_composer else '')
                                            print(f'任务 #{task_id} 已暂停。输入「接着做」可恢复。', flush=True)
                                        continue
                                    switch = (key == 'enter' and workspace_chat
                                              and (text in _CHAT_BACK or text.startswith('/work ')))
                                    if switch:
                                        pause = text in _CHAT_BACK and '任务暂停' in text
                                        try:
                                            call_api(f"{path}/{'pause' if pause else 'detach'}", method='POST')
                                        except _LOOKUP_ERRORS:
                                            print('任务状态正在更新，请核对后重试。', flush=True)
                                        else:
                                            if not pause:
                                                watched_tasks.add(task_id)
                                            queue.extendleft(reversed(deferred_steers))
                                            if queue and not queue_in_composer:
                                                detached_inputs[task_id] = ('', queue, True)
                                            print(f"任务 #{task_id} {'已暂停' if pause else '在后台继续'}。", flush=True)
                                            routed_input = text
                                            task_id, queue = None, deque()
                                            composer.reset('')
                                            break
                                    elif (key == 'enter' and task.get('steering_ready')
                                          and not text.startswith(('/', '$')) and not _REFERENCE.search(text)):
                                        if queue_in_composer:
                                            queue.clear()
                                            queue_in_composer = False
                                        steer_id = uuid4().hex
                                        try:
                                            call_api(f'{path}/steer', method='POST', body={'id': steer_id, 'prompt': text})
                                        except _LOOKUP_ERRORS as error:
                                            if isinstance(error, HTTPError) and error.code == 409:
                                                deferred_steers.append(text)
                                                composer.reset()
                                            elif isinstance(error, HTTPError) and error.code in (404, 422):
                                                print('补充未提交，输入已保留。', flush=True)
                                            else:
                                                steering[steer_id] = (text, False)
                                                composer.reset()
                                                print('补充提交结果未确认，正在核对。', flush=True)
                                        else:
                                            steering[steer_id] = (text, True)
                                            composer.reset()
                                    elif (task.get('shared_inputs') and not text.startswith(('/', '$'))
                                          and not _REFERENCE.search(text) and not queue_in_composer):
                                        composer.reset(manage_queue(path, task_id, '/queue add ' + text))
                                    elif styled_chat or key == 'tab' or not queue or queue_in_composer:
                                        if queue_in_composer:
                                            queue.clear()
                                        queue.append(text)
                                        queue_in_composer = not styled_chat and key != 'tab'
                                        composer.reset(text if queue_in_composer else '')
                                    else:
                                        print('已有一条消息排到下一轮。当前输入已保留。', flush=True)
                                elif key in ('up', 'edit_queued') and (queue or deferred_steers):
                                    if not composer.text or queue_in_composer:
                                        composer.reset((queue or deferred_steers).pop())
                                        queue_in_composer = False
                                elif key is not None:
                                    if key in ('up', 'down'):
                                        continue
                                    before_edit = composer.text
                                    composer.edit(key)
                                    if queue_in_composer and composer.text != before_edit:
                                        queue.clear()
                                        queue_in_composer = False
                                events = ()
                                checked_steer = next(iter(steering), None)
                                if monotonic() >= next_progress_check:
                                    try:
                                        query = {'progress_after': sequence}
                                        if checked_steer:
                                            query['steer_id'] = checked_steer
                                        task = call_api(f'{path}?' + urlencode(query))
                                    except (URLError, TimeoutError, ConnectionError) as error:
                                        if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                            raise
                                        next_progress_check = monotonic() + 5
                                        if not progress_disconnected:
                                            composer.clear()
                                            if in_line:
                                                print()
                                                in_line = False
                                            print('状态连接暂时中断，输入已保留，将重试读取任务状态。', flush=True)
                                            progress_disconnected = True
                                    else:
                                        if progress_disconnected:
                                            composer.clear()
                                            print('状态连接已恢复。', flush=True)
                                            progress_disconnected = False
                                        events = task.get('progress', ())
                                for event in events:
                                    sequence = event['sequence']
                                    if event['type'] in ('steering_applied', 'steering_rejected'):
                                        if pending := steering.pop(event['id'], None):
                                            if event['type'] == 'steering_applied':
                                                composer.clear()
                                                if in_line:
                                                    print()
                                                    in_line = False
                                                display_message(pending[0], user=True)
                                            else:
                                                deferred_steers.append(pending[0])
                                    elif event['type'] == 'text':
                                        streamed += event['text']
                                        if not styled_chat:
                                            print(event['text'].translate(_TERMINAL_CONTROLS), end='', flush=True)
                                            in_line = True
                                    else:
                                        composer.clear()
                                        if in_line:
                                            print()
                                            in_line = False
                                        if event['type'] == 'preparation':
                                            print(f"{event['name']} {event['status']}".translate(_TERMINAL_CONTROLS), flush=True)
                                        elif event['type'] == 'retry':
                                            print_error(f"模型请求暂时失败，正在重试（{event['reason']}）。", flush=True)
                                        elif event['type'] == 'tool' and styled_chat:
                                            name = ' '.join(str(event['name'] or '未知工具').translate(_TERMINAL_CONTROLS).split())
                                            call_id = event.get('call_id') or name
                                            detail = event.get('detail', '').translate(_TERMINAL_CONTROLS)
                                            if name != 'web_fetch':
                                                detail = detail.replace('\n', r'\n').replace('\t', r'\t')
                                            if event['status'] == '检查中':
                                                if streamed[shown_until:].strip():
                                                    display_message(streamed[shown_until:])
                                                shown_until = len(streamed)
                                                composer.active_tools[call_id] = (name, detail)
                                            else:
                                                _, started_detail = composer.active_tools.pop(call_id, (name, ''))
                                                summary = ' '.join(event.get('summary', '').translate(_TERMINAL_CONTROLS).split())
                                                composer.tool_result(name, event['status'], summary, detail or started_detail)
                                        elif event['type'] == 'tool':
                                            targets = ' · '.join(event.get('detail', '').splitlines())
                                            detail = f' · {targets}' if targets else ''
                                            summary = f" · {event['summary']}" if event.get('summary') else ''
                                            print(f"工具 {event['name']} {event['status']}{detail}{summary}"
                                                  .translate(_TERMINAL_CONTROLS), flush=True)
                                if styled_chat:
                                    update_session_status(task, session_project)
                                    status = format_chat_footer(task)
                                    if task['status'] == 'running' and not (queue or steering or deferred_steers):
                                        guidance = 'Enter 补充 · Tab 排队' if task.get('steering_ready') else 'Tab 排队'
                                        status = '  ·  '.join(filter(None, (status, guidance)))
                                    status = status.translate(_TERMINAL_CONTROLS)
                                    # Render the current Markdown document and show its last screenful.
                                    # Keeping earlier text preserves the context of open lists and fences.
                                    preview = streamed[shown_until:].translate(_TERMINAL_CONTROLS)
                                    pending = tuple(text.translate(_TERMINAL_CONTROLS) for text, _ in steering.values())
                                    queued = tuple(text.translate(_TERMINAL_CONTROLS) for text in (*deferred_steers, *queue))
                                    frame = (status, preview, pending, queued)
                                    if frame != (composer.status, composer.preview, composer.pending_steers, composer.queued_messages):
                                        composer.draft_dirty = True
                                        composer.status, composer.preview, composer.pending_steers, composer.queued_messages = frame
                                elif task['status'] == 'running' and not task.get('recovery_required') and composer.text:
                                    if in_line:
                                        print()
                                        in_line = False
                                    composer.render(running_prompt_label(task, queue, steering))
                        finally:
                            composer.clear()
                            composer.approval_url = ''
                            composer.preview = ''
                            composer.active_tools.clear()
                            composer.pending_steers = composer.queued_messages = ()
                    if task_id is None:
                        continue
                    if not queue_in_composer:
                        draft = draft or composer.snapshot()
                    for steer_id, (text, accepted) in steering.items():
                        applied = task.get('steering_applied') if steer_id == checked_steer else None
                        if applied is None:
                            try:
                                applied = call_api(f'{path}?' + urlencode({'steer_id': steer_id})).get('steering_applied')
                            except _LOOKUP_ERRORS:
                                pass
                        if applied:
                            if in_line:
                                print()
                                in_line = False
                            display_message(text, user=True)
                        elif applied is False and ((send_after_interrupt and task['status'] == 'interrupted')
                                                   or (accepted and task['status'] == 'completed')):
                            deferred_steers.append(text)
                        else:
                            draft = merge_drafts(text, draft)
                            print('补充未确认生效，已保留草稿。', flush=True)
                    queue.extendleft(reversed(deferred_steers))
                    if task.get('recovery_required') or any(item.startswith(('/', '$')) or _REFERENCE.search(item) for item in queue):
                        draft = merge_drafts(*queue, draft)
                        queue.clear()
                    if in_line and (task['status'] != 'completed' or not task['result'].startswith(streamed)):
                        print()
                if task['status'] == 'completed' and not opened_history:
                    result = task['result']
                    if unified_inbox:
                        files = _delivered_files(task.get('artifacts', ()))
                    if styled_chat:
                        if result.strip():
                            display_message(result)
                        if unified_inbox and files:
                            display_message('已保存：\n' + '\n'.join(f'- {path}' for path in files))
                        if (duration := task.get('turn_duration_seconds')) is not None:
                            composer.turn_duration(format_turn_duration(duration))
                        if not _followup_options(task):
                            offer_question(result, queue)
                    else:
                        print((result[len(streamed):] if result.startswith(streamed) else result).translate(_TERMINAL_CONTROLS))
                        if unified_inbox and files:
                            print(('已保存：\n' + '\n'.join(f'- {path}' for path in files)).translate(_TERMINAL_CONTROLS))
                elif task.get('unattended_report') and not opened_history:
                    display_message(task['unattended_report'])
                elif streamed:
                    if styled_chat:
                        display_message(streamed[shown_until:], interrupted=True)
                    else:
                        print('以上为未完成的输出。')
                if not opened_history:
                    show_delivery_failures(task)
                    if (task['status'] == 'failed' and not _followup_options(task)
                            and (task.get('attempts') or [{}])[-1].get('reason') in CORRECTABLE_READ_ERRORS):
                        offer_question(streamed, queue)
                        if not queue:
                            display_message('没能读到指定文件。可以直接告诉我正确的文件名，比如“文件叫清单.txt，按刚才的要求继续”。')
                if task['status'] != 'running' and (request_ids := installation_receipts.pop(task_id, None)):
                    try:
                        items = call_api(f'{path}/skill-management')['items']
                        show_installation_receipts(items, service_options, request_ids=request_ids)
                        if any(item['id'] in request_ids and item['status'] not in {'succeeded', 'failed'} for item in items):
                            print('用 /skill-manage status 查看安装进度。')
                    except (*_LOOKUP_ERRORS, HTTPError):
                        print('暂时无法读取安装回执。用 /skill-manage status 查询原请求。')
                if task.get('document_error'):
                    print_error(task['document_error'].translate(_TERMINAL_CONTROLS))
                if styled_chat:
                    guidance = runtime_status_guidance(task)
                    if task['status'] == 'failed':
                        if not guidance:
                            print_error('任务失败。')
                        for line in guidance:
                            print_error(line)
                    else:
                        for line in guidance:
                            print(line.translate(_TERMINAL_CONTROLS))
                else:
                    print(format_runtime_status(task).translate(_TERMINAL_CONTROLS))
                if task.get('recovery_required'):
                    print('用 /recover 接管原任务。')
                elif task.get('pending_write_approval'):
                    print('用 /approve 查看覆盖文件的预览。')
                elif task.get('interrupted_web_resume_available'):
                    print('网页读取已中断。输入「继续」可以接着做。')
                elif task.get('pending_confirmation'):
                    print('有操作的结果需要核实。输入 /resolve 查看并选择如何处理。')
                elif task['status'] == 'interrupted' and task['mode'] == 'interactive':
                    print('已停止当前轮。输入「继续」可以接着做，也可以补充新的要求。')
                elif grant := task.get('pending_initial_authorization'):
                    print(f"工具 {grant['tool']} 需要授权。用 /authorize 指定授权范围。".translate(_TERMINAL_CONTROLS))
                elif task['status'] == 'output_limit' and task['mode'] == 'interactive':
                    print('如有已保存的正文，可输入「继续写」，也可附带后续要求。')
                elif (task['status'] not in ('completed', 'interrupted', 'failed', 'cancelled',
                                               'blocked', 'context_limit', 'paused', 'iteration_limit', 'awaiting_user')
                      and task['mode'] == 'interactive' and not opened_history and not draft):
                    return
            else:
                composer.history = []
            resolved_project = session_project
            unresolved_project = False
            unavailable_worktree = False
            if task is not None and task.get('project_directory'):
                resolved_project = task['project_directory']
            elif task is not None and 'project_digest' in task:
                digest = task['project_digest']
                matches_start = session_project and sha256(session_project.encode()).hexdigest() == digest
                directory = directory_project or str(Path.cwd())
                if digest is None:
                    resolved_project = None
                elif task.get('worktree_location'):
                    roots = worktree_roots(session_project if matches_start else directory)
                    resolved_project = _resume_worktree_project(task, roots)
                    unavailable_worktree = resolved_project is None
                elif not matches_start:
                    resolved_project = next((key for key in _worktree_projects(directory)
                                             if sha256(key.encode()).hexdigest() == digest), None)
                unresolved_project = digest is not None and resolved_project is None
            if active_project != resolved_project or skill_task_id != task_id:
                if unavailable_worktree:
                    print_error('原工作树目录不可用或不在当前仓库清单中。已打开会话历史。')
                    if session_id := task.get('session_id'):
                        print(f'要使用该会话的 Skill，请从原项目目录运行 runtime-chat --resume {session_id}。')
                viewed_revisions, viewed_feedback, viewed_repairs, viewed_review = [], [], [], None
                active_project = resolved_project
                skill_task_id = task_id
                available_skills = {}
                next_skill_check = 0.0
            scoped_revision = revision_api(call_api, active_project, unresolved=unresolved_project)
            while True:
                if styled_chat and workspace_chat and task is None and not work_hub_loaded and resume is None and not continue_latest:
                    try:
                        history = call_api('/daily-chat')
                        daily_title = history.get('session_title')
                        daily_title_loaded = True
                        for message in history.get('messages', ()):
                            display_history_message(message)
                        work_hub_loaded = True
                    except _LOOKUP_ERRORS:
                        # 首屏历史读取失败不阻断输入，下一轮空闲时仍可恢复。
                        pass
                check_watched_tasks()
                open_latest, continue_latest = continue_latest, False
                startup_resume = resume is not None or open_latest
                input_images = ()
                queued_prompt = False
                answer_to = None
                if startup_resume:
                    raw_prompt = f'/resume {resume or ""}'
                    resume = None
                elif routed_input is not None:
                    raw_prompt, routed_input = routed_input, None
                    input_images, routed_images = routed_images, ()
                elif task is None and daily_queue:
                    raw_prompt = daily_queue.popleft()
                    answer_to, daily_question_id = daily_question_id, None
                    queued_prompt = True
                    if styled_chat and not raw_prompt.startswith(('/', '$')):
                        display_message(raw_prompt, user=True)
                elif queue and task is not None and not task.get('recovery_required'):
                    raw_prompt = queue.popleft()
                    queued_prompt = True
                    if styled_chat:
                        display_message(raw_prompt, user=True)
                else:
                    if startup_skill_notice_pending:
                        startup_skill_notice_pending = False
                        try:
                            diagnostics = call_api(skill_scope_path('/runtime/skills/diagnostics'))
                        except _LOOKUP_ERRORS:
                            pass
                        else:
                            count = len(diagnostics['skill_directories_with_invalid_names'])
                            if count:
                                print(f'{count} 个 Skill 目录因名称无效而未加载。用 /doctor 查看路径。', flush=True)
                            count = len(diagnostics.get('skill_entries_with_invalid_declared_names', ()))
                            if count:
                                print(f'{count} 个 Skill 声明名无效。用 /doctor 查看入口文件。', flush=True)
                            count = len(diagnostics.get('skill_entries_with_invalid_metadata', ()))
                            if count:
                                print(f'{count} 个 Skill 因元数据无效而未加载。用 /doctor 查看入口文件。', flush=True)
                    if styled_chat:
                        if workspace_chat and not wechat_status_checked:
                            wechat_status_checked = True
                            try:
                                connection = call_api('/integrations/wechat', timeout=2)
                            except _LOOKUP_ERRORS:
                                pass
                            else:
                                composer.wechat_connect_shortcut = connection.get('bound') is False
                        refresh_activity(task)
                        status = format_chat_footer(task if task is not None else last_daily_reply)
                        if composer.wechat_connect_shortcut:
                            status = 'Alt+Enter 连接微信  ·  ' + status
                        composer.status = status.translate(_TERMINAL_CONTROLS)
                        if watch_proactive and proactive_unread:
                            composer.status = '主动聊天未读 Ctrl+O  ·  ' + composer.status
                        if watch_proactive and watch_badge:
                            composer.status = watch_badge + composer.status
                        update_session_status(task, active_project)
                        summary_state = refresh_navigation(force=True)
                        work = task is not None or in_work_hub
                        model, folder, title = composer.session_status.split(' · ', 2)
                        space = '工作进展' if work else '主会话'
                        if in_work_hub and task is None:
                            title = '工作进展'
                        composer.location = space if title == space else f'{space} · {title}'
                        header_key = (space, (task or {}).get('session_id') if work else
                                      summary_state.get('main_conversation', summary_state.get('daily_chat', {})).get('active_session_id'))
                        if composer.header_key != header_key:
                            if composer.header_key and (work or composer.header_key[0] != space or composer.header_key[1]):
                                composer.recent.clear()
                            composer.welcome(folder if (task or {}).get('project_directory') else '')
                            composer.header_key = header_key
                    name = task.get('session_name') if task else pending_session_name
                    label = '› ' if styled_chat else (f'[{name}] 你 > ' if name else '你 > ')
                    if queue:
                        draft = merge_drafts(*queue, draft)
                    raw_prompt = composer.read_prompt(label, draft, command_candidates)
                    input_images = tuple(composer.pasted_images)
                    if raw_prompt.lstrip().startswith('/') and isinstance(draft, str) and draft.lstrip().startswith('/'):
                        draft = ''
                    queue.clear()
                submitted_draft = composer.snapshot() if input_images and tuple(composer.pasted_images) == input_images else raw_prompt
                if input_images and isinstance(submitted_draft, str):
                    submitted_draft = (*input_images, *raw_prompt)
                office_request, pending_office = pending_office, None
                prompt = raw_prompt.strip()
                previous_draft, draft = draft, ''
                if not prompt and input_images:
                    prompt = '请查看我附加的图片。'
                if not prompt:
                    continue
                menu, inbox_menu = inbox_menu, None
                just_received, inbox_deadline = inbox_deadline > monotonic(), 0
                command, *args = prompt.split(maxsplit=1)
                shared_intent = parse_intent(prompt)
                delivery_query = workspace_chat and not input_images and shared_intent.delivery_query
                artifact_query = workspace_chat and not input_images and shared_intent.artifact_query
                background_query = workspace_chat and not input_images and shared_intent.background_query
                recovery_query = bool(background_query and shared_intent.background_recovery)
                background_restart = (workspace_chat and not args and not input_images and shared_intent.background_restart)
                if delivery_query or artifact_query or background_query or background_restart:
                    try:
                        query_task = task
                        resolved_reference = None
                        if artifact_query or delivery_query:
                            resolved = call_api('/runtime/references/resolve', method='POST', body={
                                'text': prompt, 'task_id': task.get('id') if task else None})
                            if resolved.get('status') == 'resolved' and resolved.get('resolved', {}).get('task_id'):
                                resolved_reference = resolved['resolved']
                                query_task = query_task or call_api(f"/runtime/tasks/{resolved_reference['task_id']}")
                            elif resolved.get('status') == 'ambiguous':
                                print('我找到多个可能的工作，请补充任务名称或编号：')
                                for item in resolved.get('candidates', ())[:6]:
                                    if item.get('type') == 'task':
                                        print(f"  #{item['id']} · {item.get('title', '未命名')} · {item.get('status', '未知')}")
                                continue
                        if artifact_query and resolved_reference and resolved_reference.get('type') == 'artifact':
                            print(f"第 {resolved_reference.get('version', '?')} 版 · {resolved_reference.get('location') or '位置待核对'} · {resolved_reference.get('status', '状态待核实')}".translate(_TERMINAL_CONTROLS))
                        elif artifact_query and query_task is not None:
                            report = call_api(f"/runtime/tasks/{query_task['id']}/delivery-summary")
                            if not report:
                                print('当前任务还没有可查看的产物记录。'.translate(_TERMINAL_CONTROLS))
                            else:
                                seen = set()
                                for item in reversed(report):
                                    location = item.get('artifact_location')
                                    key = (item.get('artifact_id'), location)
                                    if key in seen:
                                        continue
                                    seen.add(key)
                                    print(f"第 {item.get('version', '?')} 版 · {location or '位置待核对'} · {item.get('artifact_status', '状态待核实')}".translate(_TERMINAL_CONTROLS))
                        elif delivery_query and resolved_reference and resolved_reference.get('type') == 'artifact':
                            deliveries = resolved_reference.get('deliveries') or []
                            if not deliveries:
                                print('这份结果目前没有外部发送记录，结果已保存在本机。'.translate(_TERMINAL_CONTROLS))
                            else:
                                for item in deliveries[:5]:
                                    print(f"{item.get('channel_text', item.get('channel', '渠道'))} · {item.get('status_text', item.get('status', '状态待核实'))}".translate(_TERMINAL_CONTROLS))
                        elif delivery_query and query_task is not None:
                            report = call_api(f"/runtime/tasks/{query_task['id']}/delivery-summary")
                            if not report:
                                print('当前任务还没有记录可核对的外部发送。结果已经保存在本机。'.translate(_TERMINAL_CONTROLS))
                            else:
                                for item in report:
                                    print(f"{item.get('channel_text', item.get('channel', '渠道'))} · {item.get('status_text', item.get('status', '状态待核实'))}".translate(_TERMINAL_CONTROLS))
                        elif (artifact_query or delivery_query) and query_task is None:
                            print('暂时无法确定你指的是哪项工作，请说出任务名称、文件名或任务编号。')
                        elif background_restart:
                            report = call_api('/runtime/background')
                            targets = [row['name'] for row in report.get('workers', ())
                                       if row.get('status') in {'paused', 'cancelled', 'previously_interrupted'}]
                            restarted = []
                            for name in targets:
                                restarted.extend(call_api(f'/runtime/background/{name}/restart', method='POST').get('restarted', ()))
                            print(f'已重新启动 {len(restarted)} 项后台服务。'.translate(_TERMINAL_CONTROLS))
                        elif recovery_query:
                            report = call_api('/runtime/background/recovery')
                            print(f"事项核对：{report.get('summary', '未知')}".translate(_TERMINAL_CONTROLS))
                            for item in report.get('items', ()):
                                title = item.get('title') or item.get('kind', '后台事项')
                                status = item.get('status', '未知')
                                message = item.get('message', '')
                                suggestion = item.get('suggestion', '')
                                print(f"  {item.get('kind', '后台事项')} · {status} · {title}".translate(_TERMINAL_CONTROLS))
                                if message:
                                    print(f"    {message}".translate(_TERMINAL_CONTROLS))
                                if suggestion:
                                    print(f"    建议：{suggestion}".translate(_TERMINAL_CONTROLS))
                        else:
                            report = call_api('/runtime/background')
                            print(f"后台状态：{report.get('summary', '未知')}".translate(_TERMINAL_CONTROLS))
                            attention = report.get('attention', ())
                            if attention:
                                print('需要核对：' + '、'.join(row['name'] for row in attention))
                            for worker in report.get('workers', ()):
                                state = {'running': '运行中', 'starting': '启动中', 'recovering': '恢复中',
                                         'paused': '已暂停', 'stopped': '已停止', 'registered': '已登记',
                                         'cancelled': '已取消', 'previously_interrupted': '上次运行中断'}.get(
                                             worker.get('status'), worker.get('status', '未知'))
                                detail = f"{state} · 连续失败 {worker.get('consecutive_failures', 0)} 次"
                                if worker.get('last_error'):
                                    detail += f" · 最近错误 {worker['last_error']}"
                                print(f"  {worker.get('name', '后台任务')}：{detail}".translate(_TERMINAL_CONTROLS))
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法查询后台状态，请稍后再试。')
                    continue
                draft_base = None
                previous_revisions, viewed_revisions = viewed_revisions, []
                previous_feedback, viewed_feedback = viewed_feedback, []
                previous_repairs, viewed_repairs = viewed_repairs, []
                previous_review, viewed_review = viewed_review, None
                if workspace_chat and styled_chat and prompt == '/rsi' and not input_images and answer_to is None:
                    try:
                        viewed_revisions = show_rsi_panel(composer, scoped_revision, repairs=viewed_repairs, project=active_project)
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法查看自我优化进度，稍后可以再问一次。')
                    continue
                query = progress_query(prompt) if workspace_chat and not input_images and answer_to is None and not queued_prompt else None
                if query in ('task', 'week', 'recent_week', 'previous_week', 'experience', 'active_experience'):
                    try:
                        if (query != 'task' and task and task.get('project_digest') and active_project
                                and sha256(active_project.encode()).hexdigest() != task['project_digest']):
                            print('无法核对当前会话所属的项目，请重新打开项目后再查。')
                            continue
                        if query in ('week', 'recent_week', 'previous_week'):
                            from ...rsi.weekly import weekly_text
                            if not active_project:
                                print('请先打开想查看的项目，再问“这周哪些问题反复出现？”')
                                continue
                            params = {'project_key': active_project, 'period': query.removesuffix('_week')}
                            report = call_api('/rsi/week?' + urlencode(params))
                            viewed_feedback = report['items']
                            viewed_revisions = [str(item['latest']) for item in viewed_feedback]
                            print(weekly_text(report).translate(_TERMINAL_CONTROLS))
                            continue
                        if query in ('experience', 'active_experience'):
                            if not active_project:
                                print('请先打开想查看的项目，再问“这个项目积累了什么经验？”')
                                continue
                            entries = call_api('/rsi/experience?' + urlencode({'project_key': active_project}))
                            if query == 'active_experience':
                                entries = [entry for entry in entries if entry['version']['state'] == 'active']
                                if not entries:
                                    print('这个项目目前没有正在使用的技能改进。想看试用和历史记录，可以问“这个项目积累了什么经验？”')
                                    continue
                            else:
                                show_project_learning(active_project, call_api, print)
                            viewed_revisions = [str(entry['revision']) for entry in entries]
                            print(experience_text(entries).translate(_TERMINAL_CONTROLS))
                            continue
                        if task:
                            print(call_api(f"/rsi/tasks/{task['id']}")['notice'].translate(_TERMINAL_CONTROLS))
                        elif len(previous_revisions) == 1 and '任务' not in prompt and '会话' not in prompt:
                            detail = scoped_revision('/skill-library/revisions/' + previous_revisions[0])
                            viewed_revisions = previous_revisions
                            print(explanation_text(detail).translate(_TERMINAL_CONTROLS))
                        else:
                            print('请先打开要查看的任务会话，再问“这次改进怎么样了？”')
                    except _LOOKUP_ERRORS as error:
                        print_error('这项修订属于另一个项目。请切换到所属项目。' if isinstance(error, HTTPError) and error.code == 409
                                    else '暂时无法查看这次改进，请核对当前会话。')
                    continue
                if (workspace_chat and not input_images and answer_to is None and not queued_prompt
                        and (task is None or task['status'] == 'completed') and (change := plan_request(prompt, previous_revisions) or policy_request(prompt, previous_revisions) or change_request(
                            prompt, revision_context=bool(previous_revisions)))):
                    if change[0] in ('stop', 'resume') and (change[1] or len(previous_revisions) == 1):
                        viewed_revisions = [change[1]] if change[1] else previous_revisions
                    if change[0] in ('policy', 'ask', 'auto', 'record', 'plan', 'blind', 'sample', 'outputs', 'score', 'checks'):
                        viewed_revisions = previous_revisions
                    try:
                        if change[0] == 'score':
                            from .blind_scoring import score_next
                            print(score_next(active_project, previous_revisions, scoped_revision, permission_menu,
                                             lambda label: composer.read(label, '', lambda _: [], cancel_on_escape=True), print))
                        else:
                            print(manage_revision(change, active_project, previous_revisions, scoped_revision, permission_menu))
                    except _LOOKUP_ERRORS as error:
                        if isinstance(error, HTTPError) and error.code in (404, 409):
                            viewed_revisions = []
                            message = http_error_detail(error)
                            print_error((message if isinstance(message, str) else '修订状态已变化，请先核对进度。').translate(_TERMINAL_CONTROLS))
                        else:
                            print_error('未能确认操作结果。请重新查看自我优化进度，避免重复操作。')
                    continue
                if (workspace_chat and not input_images and answer_to is None and not queued_prompt
                        and (task is None or task['status'] == 'completed')):
                    from .rsi import trial_request, try_round, release_query, repair_followup, trial_usage_query
                    from .review_history import review_request, show_review
                    if numbers := approval_request(prompt, previous_revisions):
                        viewed_revisions = numbers
                        try:
                            print(review_skill_revision(numbers, active_project, scoped_revision, permission_menu,
                                  composer.ask_question if styled_chat else None,
                                  lambda label: composer.read(label, '', lambda _: [], cancel_on_escape=True)))
                        except _LOOKUP_ERRORS as error:
                            viewed_revisions = []
                            detail = http_error_detail(error) if isinstance(error, HTTPError) and error.code == 409 else None
                            print_error((detail if isinstance(detail, str) else
                                         '暂时无法确认结果，请先查看修订进度，避免重复提交。').translate(_TERMINAL_CONTROLS))
                        continue
                    if request := review_request(prompt, task['id'] if task else None, previous_review):
                        try:
                            viewed_review = show_review(request, call_api, permission_menu)
                        except _LOOKUP_ERRORS:
                            print_error('暂时无法读取审核记录，请核对任务编号后再试。')
                        continue
                    if previous_revisions and (trial := trial_request(prompt)):
                        viewed_revisions = previous_revisions
                        try:
                            submitted_id = try_round(trial, active_project, previous_revisions, call_api, permission_menu)
                        except _LOOKUP_ERRORS as error:
                            detail = http_error_detail(error) if isinstance(error, HTTPError) and error.code == 409 else None
                            print_error((detail if isinstance(detail, str) else
                                         '试用结果未确认，请先用 /resume 查看任务，避免重复提交。').translate(_TERMINAL_CONTROLS))
                            continue
                        if submitted_id is None:
                            continue
                        task_id, opened_history = submitted_id, False
                        print(f'已提交第 {trial[0]} 轮方案的单次试用，任务 #{task_id}。')
                        break
                    from .rsi import composition_query, composition_trial
                    trial = composition_trial(prompt, previous_repairs)
                    if pair := trial or composition_query(prompt, previous_repairs):
                        try:
                            check = call_api(f'/repairs/{pair[0]}/composition-check/{pair[1]}')
                            print(check['notice'].translate(_TERMINAL_CONTROLS))
                            viewed_repairs = list(pair)
                            if check['ready_for_experiment'] and trial:
                                choice = permission_menu(f'一起测试流程修复 #{pair[0]} 和 #{pair[1]}？',
                                    ['暂时不试', '在副本里试一次'], details=(
                                        '在隔离副本里分别检查原版和组合版，通常需要几分钟。',
                                        '不联网、不调用模型，也不会替换正在使用的程序。'))
                                if choice == 1:
                                    result = call_api(f'/runtime/repairs/{pair[0]}/composition-replay/{pair[1]}',
                                                      method='POST', body={'confirmation': check['confirmation']}, timeout=150)
                                    print(result['notice'].translate(_TERMINAL_CONTROLS))
                                else:
                                    print('没有启动测试。')
                            elif check['ready_for_experiment']:
                                print('想在副本里验证，可以说“把这两项一起试试”。')
                        except _LOOKUP_ERRORS:
                            print_error('暂时无法比较这两项流程修复，请核对记录编号。')
                        continue
                    repair_number = repair_query(prompt) or repair_followup(prompt, previous_repairs, permission_menu)
                    if repair_number == '':
                        print('已取消查看。')
                        continue
                    if repair_number:
                        try:
                            repair = call_api('/repairs/' + repair_number)
                            if repair['kind'] == 'runtime_harness':
                                viewed_repairs = [repair_number]
                            print(repair_text(repair, question=prompt))
                        except _LOOKUP_ERRORS as error:
                            print_error('没有找到这项流程修复。' if isinstance(error, HTTPError) and error.code == 404
                                        else '暂时无法查看流程修复，请稍后重试。')
                        continue
                    from .rsi import collect_holdouts, holdout_answer, holdout_query, holdout_request, weekly_selection
                    from .rsi import adjacent_request, collect_adjacent
                    if previous_revisions and (holdout_request(prompt) or adjacent_request(prompt)):
                        collect = collect_adjacent if adjacent_request(prompt) else collect_holdouts
                        viewed_revisions = previous_revisions
                        if len(previous_revisions) != 1:
                            print('请先查看一项技能修订，再准备材料。')
                            continue
                        try:
                            print(collect(previous_revisions[0], active_project, scoped_revision,
                                  lambda label: composer.read(label, '', lambda _: [], cancel_on_escape=True), permission_menu))
                        except _LOOKUP_ERRORS:
                            print_error('未能确认材料状态，请先问“材料锁定了吗”，再决定是否重试。')
                        continue
                    selected_feedback = weekly_selection(prompt, previous_feedback, permission_menu)
                    if selected_feedback == []:
                        viewed_feedback, viewed_revisions = previous_feedback, previous_revisions
                        print('已返回，仍可说“看看第一条”。')
                        continue
                    if numbers := selected_feedback or explanation_query(prompt, previous_revisions):
                        if len(numbers) > 1:
                            print('有几项技能修订。请告诉我想看哪一项，例如“查看技能修订' + numbers[0] + '”。')
                            continue
                        try:
                            if release_query(prompt):
                                check = scoped_revision('/skill-library/revisions/' + numbers[0] + '/release-check')
                                viewed_revisions = numbers
                                print(check['notice'].translate(_TERMINAL_CONTROLS))
                                continue
                            detail = scoped_revision('/skill-library/revisions/' + numbers[0])
                            viewed_revisions = numbers
                            if holdout_query(prompt):
                                answer = holdout_answer(detail, prompt)
                            elif trial_usage_query(prompt):
                                from ...rsi.versions import trial_usage_answer
                                answer = trial_usage_answer(detail)
                            else:
                                answer = version_answer(detail) if version_query(prompt) else explanation_text(detail)
                            print(answer.translate(_TERMINAL_CONTROLS))
                        except _LOOKUP_ERRORS as error:
                            print_error('这项修订属于另一个项目。请切换到所属项目。' if isinstance(error, HTTPError) and error.code == 409
                                        else '没有找到这项技能修订。' if isinstance(error, HTTPError) and error.code == 404
                                        else '暂时无法查看修改说明，请稍后重试。')
                        continue
                if (workspace_chat and task and not input_images and answer_to is None and not queued_prompt
                        and timing_query(prompt)):
                    try:
                        print(timing_text(call_api(f"/runtime/tasks/{task['id']}/trace")))
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法查询这次任务的耗时。')
                    continue
                if workspace_chat and not input_images and answer_to is None and not queued_prompt and approval_query(prompt):
                    try:
                        params = '?' + urlencode({'task_id': task['id']}) if task else ''
                        _approval_explanation(call_api('/runtime/approval-review' + params))
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法查看审批记录，请稍后再试。')
                    continue
                if (not input_images and not queued_prompt and answer_to is None
                        and ((workspace_chat and task is None) or (task and task['status'] == 'completed'
                             and task.get('mode') == 'interactive'))
                        and (general := long_term_feedback(prompt)) is not None
                        and (general or (task and (task.get('skill_scope') == 'installed' or any(
                            item.get('loaded_skills') for item in task.get('artifacts', ())))))):
                    options = []
                    scope = task.get('skill_scope') if task else None
                    artifacts = task.get('artifacts', ()) if task and active_project and scope in (None, 'installed') else ()
                    for item in reversed(artifacts):
                        if item['kind'] not in ('runtime_response', 'runtime_file'):
                            continue
                        versions = [None] if task.get('skill_scope') == 'installed' else list(dict.fromkeys(
                            record['version'] for record in item.get('loaded_skills', ())))
                        for version in versions:
                            label = artifact_label(item, {}) + f" · #{item['id']}"
                            if version and len(versions) > 1:
                                label += ' · ' + version.translate(_TERMINAL_CONTROLS)
                            options.append((label, item['id'], version))
                    feedback = prompt

                    def read_rule(label):
                        return composer.read(label, '', lambda _: [], cancel_on_escape=True)

                    if general:
                        feedback = None
                        if options:
                            from .rsi import ask_feedback
                            feedback = ask_feedback(composer.ask_question if styled_chat else None, read=read_rule)
                            if not feedback:
                                print('没有保存长期要求。')
                                continue
                    source = options[0][0] if len(options) == 1 else ('下一步选择成果' if options else None)
                    try:
                        if not choose_practice(feedback, active_project, source, call_api, permission_menu, print, read_rule):
                            continue
                    except ValueError as error:
                        print_error(str(error).translate(_TERMINAL_CONTROLS))
                        continue
                    except (HTTPError, *_LOOKUP_ERRORS):
                        print_error('未确认保存结果，请用 /memory 核对。')
                        continue
                    if len(options) > 1:
                        selected = permission_menu('想沿用哪份成果的做法？', [item[0] for item in options])
                        if selected is None:
                            continue
                    else:
                        selected = 0
                    label, artifact_id, version = options[selected]
                    body = {'artifact_id': artifact_id, 'feedback': feedback, 'project_key': active_project,
                            'editable_paths': ['SKILL.md']}
                    if version:
                        body['skill_version'] = version
                    try:
                        revision = call_api(f'/runtime/tasks/{task_id}/skill-revisions', method='POST', body=body)
                    except HTTPError as error:
                        detail = http_error_detail(error)
                        print_error((detail if isinstance(detail, str) else '暂时无法保存，请核对这次成果和项目。').translate(_TERMINAL_CONTROLS))
                    except _LOOKUP_ERRORS:
                        print_error('未能确认是否已记录，请先核对反馈，避免重复提交。')
                    else:
                        viewed_revisions = [str(revision['id'])]
                        print(f"已记录技能修订 #{revision['id']} 的建议，当前做法未改变。可以说“验证刚才的建议”。")
                    continue
                if workspace_chat and task is None and not input_images:
                    if answer_to is None:
                        if query:
                            pending = query == 'pending'
                            try:
                                if query in ('quality', 'recent_quality'):
                                    route = '/rsi/quality?recent=true' if query == 'recent_quality' else '/rsi/quality'
                                    print(quality_text(call_api(route)))
                                    continue
                                result = call_api(progress_path(active_project, pending))
                                viewed_revisions = [item['id'].split(':')[1] for item in result['items']
                                                    if item['id'].startswith('package:')]
                                if not viewed_revisions:
                                    viewed_repairs = [item['id'].split(':')[1] for item in result['items']
                                                      if item['label'] == '任务执行流程' and item['id'].startswith('repair:')]
                                print(progress_text(result, pending, project=active_project).translate(_TERMINAL_CONTROLS))
                            except _LOOKUP_ERRORS:
                                print_error('暂时无法查看自我优化进度，稍后可以再问一次。')
                            continue
                        try:
                            if manage_personal_memory(prompt, call_api, permission_menu, print, session_project,
                                    ask=lambda label: composer.read(label, '', lambda _: [], cancel_on_escape=True)):
                                continue
                        except ValueError as error:
                            print_error(str(error).translate(_TERMINAL_CONTROLS))
                            continue
                        except HTTPError as error:
                            print_error('未确认更改。请检查内容、已有记忆或模型配置，再说“查看个人记忆”。')
                            continue
                        except _LOOKUP_ERRORS:
                            print_error('连接中断。请先说“查看个人记忆”核对结果。')
                            continue
                    if version := version_request(prompt):
                        try:
                            draft_base = select_version(call_api, version, viewed=viewed_versions,
                                choose=lambda title, labels: permission_menu(title, [s.translate(_TERMINAL_CONTROLS) for s in labels]),
                                display=lambda text: print(text.translate(_TERMINAL_CONTROLS)))
                            if isinstance(draft_base, dict):
                                submitted = call_api(draft_base['path'], method='POST', body={
                                    'prompt': prompt, 'reference_configuration': draft_base['configuration']})
                                task_id, opened_history = submitted['task_id'], False
                                break
                        except HTTPError as error:
                            draft_base = None
                            print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                        except _LOOKUP_ERRORS:
                            draft_base = None
                            print_error('暂时无法核对版本，请查看工作成果后重试。')
                        if not draft_base:
                            continue
                    if prompt in ('新建会话', '新开一个会话', '新建总会话', '换个会话', '开个新会话', '新开总会话'):
                        selected = permission_menu('新会话从哪里开始？', ['延续当前工作', '开始空白对话', '接续其他历史工作'])
                        if selected is None:
                            continue
                        prompt = ('换个新会话继续', '开始空白对话', '接续其他历史工作')[selected]
                    if prompt in ('新建空白会话', '开始空白对话', '新开一个空白会话'):
                        command, args = '/new', []
                    if intent := handoff_intent(prompt):
                        try:
                            switched = handle_handoff(call_api, intent,
                                choose=lambda title, labels: permission_menu(title, [s.translate(_TERMINAL_CONTROLS) for s in labels]),
                                display=lambda text: print(text.translate(_TERMINAL_CONTROLS)),
                                confirm=lambda label: composer.read(label, '', lambda _: []).strip() in ('确认', 'y'))
                        except HTTPError as error:
                            print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                            if intent[0] in ('transition', 'focus', 'start'):
                                draft = submitted_draft
                            continue
                        except _LOOKUP_ERRORS:
                            print_error('未收到交接结果，请说“查看交接记录”核对。')
                            continue
                        if switched:
                            daily_title, daily_title_loaded = None, False
                            model_alias, footer_models, last_daily_reply = None, None, None
                            pending_session_name, opened_history = None, False
                            break
                        continue
                if workspace_chat and (periodic := _PERIODIC_ORDER.fullmatch(prompt)):
                    count, unit, repeats = periodic.groups()
                    seconds = int(count) * {'秒': 1, '分钟': 60, '小时': 3600, '天': 86400}[unit]
                    command, args = '/periodic', [f'{seconds} {repeats}']
                if (workspace_chat and not input_images and command != '/periodic'
                        and (watch_action := watch_intent(prompt))):
                    try:
                        if watch_action in ('list', 'report'):
                            watch_badge = ''
                        show_watch(call_api, prompt, watch_action, project=(task or {}).get('project_directory'),
                                   model_alias=model_alias or ((task or {}).get('model_selection') or {}).get('alias'),
                                   display=lambda message: print(message.translate(_TERMINAL_CONTROLS)),
                                   ask=lambda label: composer.read(label, '', lambda _: []))
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    except ValueError as error:
                        print_error(str(error).translate(_TERMINAL_CONTROLS))
                    except _LOOKUP_ERRORS:
                        print_error('没能确认操作结果，请说“查看跟进”核对。')
                    draft = previous_draft
                    continue
                calendar_request = (args[0] if args else '') if command == '/schedule' else (
                    calendar_intent(prompt) if workspace_chat and not input_images else None)
                if calendar_request is not None:
                    try:
                        show_calendar(call_api, calendar_request,
                            display=lambda text: print(text.translate(_TERMINAL_CONTROLS)),
                            confirm=lambda: composer.read('输入“确认”继续，直接回车取消 › ', '', lambda _: []).strip().lower() in {'y', 'yes', '确认', '确定'})
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    except (*_LOOKUP_ERRORS, ValueError):
                        print_error('定时任务操作未确认成功，请核对时间或查看 /schedule。')
                    draft = previous_draft
                    continue
                if workspace_chat and command == '/proactive' and args:
                    settings = {'enable': {'enabled': True}, 'disable': {'enabled': False},
                                'pause': {'paused': True}, 'resume': {'paused': False}}
                    if args[0] not in settings:
                        print(_COMMANDS['/proactive'])
                        continue
                    try:
                        state = call_api('/proactive-chat', method='PUT', body=settings[args[0]])
                        print('主动聊天已关闭。' if not state['enabled'] else
                              '主动聊天已暂停。' if state['paused'] else '主动聊天已开启。')
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)))
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法更新主动聊天设置。')
                    continue
                if workspace_chat and (command == '/proactive' and not args or
                                       command == '/resume' and args and
                                       (args[0] == '主动聊天' or re.fullmatch(r'proactive-chat:[0-9]{1,19}', args[0]))):
                    draft = previous_draft if composer.open_proactive_draft is None else composer.open_proactive_draft
                    composer.open_proactive_draft = None
                    entry_id = int(args[0].split(':')[1]) if args and args[0].startswith('proactive-chat:') else None
                    try:
                        open_proactive(entry_id)
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)))
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法打开主动聊天。')
                    continue
                cloud = re.fullmatch(r'(?:查看|看看|列出)(?:电脑)?云文件|删除(?:电脑)?云文件\s*#?(\d{1,12})', prompt)
                if cloud and not queued_prompt and not input_images:
                    try:
                        rows = call_api('/runtime/cloud-files')
                        if not rows:
                            print('电脑端没有有效的云文件。')
                        for row in rows:
                            if cloud[1] and str(row['id']) != cloud[1]:
                                continue
                            name = row['name'].translate(_TERMINAL_CONTROLS)
                            state = {'ready': '可用', 'uploading': '上传结果待核对', 'deleting': '删除中'}.get(row['status'], '删除结果待核对')
                            print(f"#{row['id']} · {name} · {state}")
                            if cloud[1] and row['status'] in ('ready', 'delete_unknown') and input('只删除 DeepSeek 副本？[y/N] ').strip().lower() == 'y':
                                call_api('/runtime/cloud-files/' + cloud[1], method='DELETE', timeout=40)
                                print('云副本已删除，本机原件保留。')
                    except _LOOKUP_ERRORS:
                        print_error('未确认云文件状态，请稍后核对。')
                    continue
                wechat_intent = _wechat_intent(prompt) if not queued_prompt else None
                if command == '/wechat' or wechat_intent:
                    natural_control = bool(wechat_intent and not queued_prompt)
                    control_result = f'微信控制操作已处理：{wechat_intent or args[0].strip() or "status"}'
                    # 控制语句已经执行，不把上一轮草稿重新放回输入框；自然语言本身仍会写入历史。
                    draft = '' if natural_control else previous_draft
                    action = wechat_intent or (args[0].strip() if args else 'status')
                    if action.split()[:1] == ['files']:
                        args = action.split()
                        action = 'files'
                    endpoint = '/integrations/wechat'
                    try:
                        if action == 'bind':
                            from qrcode import QRCode

                            start = call_api(f'{endpoint}/binding', method='POST')
                            qr = QRCode()
                            qr.add_data(start['qr_content'])
                            block = StringIO()
                            block.write('  请用本人微信扫一扫，按手机提示确认。按 Ctrl+C 退出。\n\n')
                            qr.print_ascii(out=block, tty=False)
                            pin = None
                            while True:
                                # Close the QR block before getpass writes to the terminal.
                                with composer.temporary_block(block.getvalue()) if pin is None else nullcontext():
                                    while True:
                                        reply = call_api(f'{endpoint}/binding/poll', method='POST', body={'pin': pin}, timeout=45)
                                        status = reply['status']
                                        if status not in {'wait', 'scaned'}:
                                            break
                                        pin = None
                                        sleep(0.5)
                                if status != 'need_verifycode':
                                    break
                                from getpass import getpass

                                pin = getpass('输入微信显示的验证码（直接回车退出）：').strip()
                                if not pin:
                                    status = 'cancelled'
                                    break
                            if status == 'confirmed':
                                composer.wechat_connect_shortcut = False
                                print('微信已绑定。')
                            elif status == 'cancelled':
                                print('已退出扫码等待。')
                            else:
                                print('本次绑定未完成。可以输入「连接微信」获取新二维码。')
                        elif action == 'unbind':
                            answer = composer.read('确认解除当前微信绑定？输入“确认”继续，其他输入取消 > ', '',
                                                   lambda _: []).strip().lower()
                            if answer not in {'y', 'yes', '确认', '确定', '是'}:
                                print('已取消解绑，当前微信连接保持不变。')
                                continue
                            call_api(f'{endpoint}/binding', method='DELETE', timeout=45)
                            composer.wechat_connect_shortcut = styled_chat and workspace_chat
                            print('微信已解除绑定。')
                        elif action == 'share':
                            if task_id is None:
                                print('请先在电脑上打开要共享的会话。')
                            else:
                                entry = call_api(f'{endpoint}/sessions/{task_id}', method='POST')
                                print(f"微信可切换到会话 #{entry['session_id']}。")
                        elif action == 'unshare':
                            if task_id is None:
                                print('请先在电脑上打开要取消共享的会话。')
                            else:
                                result = call_api(f'{endpoint}/sessions/{task_id}', method='DELETE')
                                print('已撤回此会话的微信共享。' if result['unshared'] else '此会话当前未通过此入口共享给微信。')
                        elif action == 'share-main':
                            call_api(f'{endpoint}/sessions/main/share', method='PUT')
                            print('当前主会话已共享给微信，微信已切换到这份会话。')
                        elif action == 'unshare-main':
                            call_api(f'{endpoint}/sessions/main/share', method='DELETE')
                            print('已取消共享，微信已返回独立的主会话。')
                        elif action in {'reports', 'reports-on', 'reports-off'}:
                            if task_id is None:
                                print('请先打开对应的项目会话。')
                                continue
                            report_endpoint = f'{endpoint}/reports/{task_id}'
                            if action == 'reports-off':
                                call_api(report_endpoint, method='DELETE')
                                print('已关闭此任务的微信简报推送和全文取回。')
                                continue
                            settings = call_api(report_endpoint)
                            if action == 'reports-on' and not settings['active']:
                                if not settings['generation'] or settings['revision'] is None:
                                    print('请先绑定微信，并为此项目会话保存有待运行轮次的定时跟进计划。')
                                    continue
                                print(f'任务 #{task_id} 从下一次定时运行起，向当前绑定的本人微信发送前 240 字。'
                                      '微信可按编号索取全文。每期允许在生成后 24 小时内投递，明确被拒后仅用新的消息上下文重试一次。')
                                if composer.read('输入 y 确认 > ', '', lambda _: []).lower().strip() != 'y':
                                    continue
                                call_api(report_endpoint, method='PUT', body={
                                    'generation': settings['generation'], 'revision': settings['revision'], 'confirmed': True})
                                settings['active'] = True
                            print('此任务已授权微信简报推送。' if settings['active'] else '此任务当前仅在本机保留简报。')
                            states = {'pending': '等待投递', 'retry': '等你发新消息后重试', 'sending': '发送中',
                                      'sent': '微信接口已确认', 'unknown': '发送结果待核对', 'failed': '发送失败',
                                      'expired': '投递已过期', 'revoked': '投递授权已失效'}
                            for record in settings['deliveries']:
                                print(f"简报 #{record['artifact_id']} · {states[record['status']]}")
                        elif action == 'sessions':
                            result = call_api(f'{endpoint}/sessions')
                            print(result['message'].translate(_TERMINAL_CONTROLS))
                        elif action == 'main':
                            result = call_api(f'{endpoint}/sessions/main', method='POST')
                            print(result['message'].translate(_TERMINAL_CONTROLS))
                        elif action == 'voice':
                            records = call_api(f'{endpoint}/voice')['records']
                            states = {'running': '处理中', 'completed': '已完成', 'cached': '复用已有音频',
                                      'failed': '失败', 'unknown': '结果待核对'}
                            deliveries = {'sending': '发送中', 'sent': '微信接口已确认', 'failed': '发送失败',
                                          'unknown': '发送结果待核对'}
                            if not records:
                                print('当前绑定没有微信语音记录。')
                            for record in records:
                                asr = record['stage'] == 'asr'
                                label = '转写' if asr else '合成'
                                quantity = record['quantity']
                                usage = ('时长未记录' if asr else '字数未记录') if quantity is None else (
                                    f'{quantity:.2f} 秒' if asr else f'{int(quantity)} 字')
                                delivery = deliveries.get(record['delivery'])
                                suffix = f' · {delivery}' if delivery else ''
                                task = f" · 任务 #{record['task_id']}" if record['task_id'] is not None else ''
                                print(f"{label} · {states[record['status']]} · {usage}{task}{suffix}")
                        elif action == 'files':
                            requests = call_api(f'{endpoint}/files')['requests']
                            decision = args[1:] if len(args) > 1 else []
                            if decision and (len(decision) != 2 or decision[0] not in {'approve', 'deny'}
                                             or not decision[1].isascii() or not decision[1].isdecimal()):
                                print('用法 /wechat files [approve | deny] 编号')
                            elif decision:
                                candidate = next((row for row in requests if str(row['input_id']) == decision[1]), None)
                                approve = decision[0] == 'approve'
                                if candidate is None or approve and not candidate['digest']:
                                    print('未找到有效文件申请，请在微信重新发送附件或检查编号。')
                                else:
                                    if approve:
                                        filename = candidate['name'].translate(_TERMINAL_CONTROLS)
                                        if candidate.get('path'):
                                            print(f"{candidate['source']} · {candidate['received_at'][:16]} · {candidate['path']}".translate(_TERMINAL_CONTROLS))
                                        print(('问题 · ' + candidate['question']).translate(_TERMINAL_CONTROLS))
                                        if candidate['purpose'] == 'office':
                                            if task_id is not None:
                                                print('请回到电脑总会话再批准，避免把微信材料带入其他任务。')
                                                continue
                                            alias = Path(filename).suffix.lower().lstrip('.')
                                            if alias not in ('pdf', 'docx', 'xlsx') or not candidate.get('path'):
                                                print('本机办公工具暂不支持这种材料，已保留原件。')
                                                continue
                                            print(f'将用本机办公工具处理「{filename}」的副本。要求和处理结果会交给当前模型。')
                                            pending_office = candidate
                                            routed_input = f'${alias} 办理微信文件申请'
                                            continue
                                        print(f"将上传 {filename}（{candidate['bytes']} 字节）至 DeepSeek。"
                                              f"解析范围为 {documents.LABELS.get(candidate['purpose'], candidate['purpose'])}，云副本保留 7 天，页数和解析费用请以服务结果为准。"
                                              "文档问答结果将交给原会话的模型生成回复。")
                                        confirmation = input('输入「允许上传」确认，其余输入退出：').strip()
                                        if confirmation != '允许上传':
                                            continue
                                    call_api(f"{endpoint}/files/{candidate['input_id']}", method='POST',
                                             body={'approved': approve, 'digest': candidate['digest'] if approve else None})
                                    print('已批准上传该文件。' if approve else '已拒绝这次文件申请。')
                            elif requests:
                                for request in requests:
                                    name = request['name'].translate(_TERMINAL_CONTROLS)
                                    question = request['question'].translate(_TERMINAL_CONTROLS)
                                    size = f"{request['bytes']} 字节" if request['bytes'] else '文件不可用'
                                    if request.get('path'):
                                        print(f"{request['source']} · {request['received_at'][:16]} · {request['path']}".translate(_TERMINAL_CONTROLS))
                                    print(f"#{request['input_id']} · {name} · {size} · {documents.LABELS.get(request['purpose'], request['purpose'])}\n  {question}")
                                print('可以说“批准微信文件申请 3”或“拒绝微信文件申请 3”，请换成对应的编号。')
                            else:
                                print('没有待确认的微信文件申请。')
                        elif action == 'status':
                            result = call_api(endpoint)
                            composer.wechat_connect_shortcut = styled_chat and workspace_chat and not result['bound']
                            states = {'idle': '未连接', 'connected': '已连接', 'poll_error': '轮询暂时失败',
                                      'credentials_unavailable': '本机凭据不可用', 'session_expired': '登录已失效'}
                            bound = '已绑定' if result['bound'] else '未绑定'
                            print(f"微信{bound} · {states.get(result['connection'], '状态待确认')}")
                            if result.get('summary'):
                                print(result['summary'].translate(_TERMINAL_CONTROLS))
                            if result['connection'] in {'credentials_unavailable', 'session_expired'}:
                                print('请先用 /wechat unbind 解绑，再用 /wechat bind 重新扫码。')
                            elif result['connection'] == 'poll_error':
                                print('正在自动重连，请稍后再查状态，无需重复发送。')
                            for item in result['delivery_issues']:
                                outcome = '发送结果待核对' if item['status'] == 'unknown' else '发送失败'
                                origin = f"任务 #{item['task_id']}" if item['task_id'] else '会话操作'
                                detail = {'queue': '排队回执', 'approval': '审批提醒', 'tool': '工具进度'}.get(item.get('kind'))
                                if detail:
                                    origin += ' · ' + detail
                                print(f'{origin} · {outcome}')
                        else:
                            for name, hint in _WECHAT_ACTIONS.items():
                                print(f'/wechat {name:<14} {hint}')
                    except (KeyboardInterrupt, EOFError):
                        print('已退出扫码等待。')
                    except HTTPError as error:
                        control_result = str(http_error_detail(error))
                        print_error(control_result)
                    except _LOOKUP_ERRORS:
                        control_result = '暂时无法操作微信连接，请查看 /wechat status。'
                        print_error(control_result)
                    finally:
                        if natural_control:
                            record_natural_control(prompt, control_result)
                    continue
                if command == '/exit' and not args:
                    return
                if command == '/recover' and not args:
                    draft = previous_draft
                    if task is None or not task.get('recovery_required'):
                        print('当前任务无需接管。可用 /tasks 查看后台任务。')
                        continue
                    try:
                        recovered = call_api(f'{path}/recover', method='POST')
                    except HTTPError as error:
                        detail = http_error_detail(error)
                        print_error(detail if isinstance(detail, str) else '暂时无法恢复任务。')
                        continue
                    except _LOOKUP_ERRORS:
                        print_error('恢复结果未确认，请用 /tasks 核对任务状态。')
                        continue
                    print('已接回原任务。' if recovered['status'] != 'paused' else '已接回原任务，仍保持暂停。')
                    opened_history = False
                    break
                control_context = task is not None and task['mode'] == 'interactive' and not queued_prompt
                continue_order = control_context and bool(_CONTINUE_ORDER.fullmatch(prompt))
                if continue_order and (task['status'] == 'paused' or task.get('recovery_required')):
                    try:
                        if task.get('recovery_required'):
                            call_api(f'{path}/recover', method='POST')
                        if task['status'] == 'paused':
                            call_api(f'{path}/resume', method='POST')
                    except HTTPError as error:
                        detail = http_error_detail(error)
                        print_error(detail if isinstance(detail, str) else '暂时无法恢复任务。')
                        draft = previous_draft
                        continue
                    except _LOOKUP_ERRORS:
                        print_error('恢复结果未确认，请核对任务状态。')
                        draft = previous_draft
                        continue
                    draft = previous_draft
                    opened_history = False
                    break
                if workspace_chat and prompt in _CHAT_BACK:
                    if task is not None and task['status'] == 'running':
                        action = 'pause' if '任务暂停' in prompt else 'detach'
                        call_api(f'{path}/{action}', method='POST')
                        if action == 'detach':
                            watched_tasks.add(task_id)
                    task_id, opened_history = None, False
                    print('已回到总会话。')
                    show_briefings(recent_only=True)
                    break
                if workspace_chat and command == '/briefings' and not args:
                    show_briefings()
                    continue
                if command in ('/todo', '/deliveries'):
                    draft = previous_draft
                    try:
                        if command == '/todo' and not args:
                            items = call_api('/runtime/todo')
                            if not items:
                                print('暂无待处理的任务。')
                            for item in items:
                                number = item.get('artifact_id')
                                suffix = f' · 成果 #{number}' if number else ''
                                print(f"{item['missing']}{suffix} · /tasks {item['task_id']}")
                        elif command == '/deliveries' and (not args or (
                                re.fullmatch(r'[1-9][0-9]{0,18}', args[0]) and int(args[0]) < 2**63)):
                            query = f'?before={args[0]}' if args else ''
                            page = call_api('/runtime/deliveries' + query)
                            if not page['items']:
                                print('暂无可查看的成果记录。')
                            states = {'generated': '已生成', 'saved': '已保存', 'failed': '保存失败',
                                      'conflict': '文件冲突', 'keep': '保留原件', 'separate': '冲突已另存处理'}
                            for item in page['items']:
                                labels = [states[item['state']]]
                                if item['reviewed']:
                                    labels.append('已审查')
                                if item['accepted']:
                                    labels.append('已接受')
                                if item.get('note_count'):
                                    labels.append(f"本次意见 {item['note_count']} 条")
                                print(f"成果 #{item['artifact_id']} v{item['version']} · {' · '.join(labels)}"
                                      f" · /tasks {item['task_id']}")
                            if page['next_before']:
                                print(f"更早记录 · /deliveries {page['next_before']}")
                        else:
                            print(_COMMANDS[command])
                    except _LOOKUP_ERRORS:
                        print_error(f'查询失败，请稍后重试 {command}。')
                    continue
                if command == '/queue':
                    if not control_context:
                        print('请先打开任务会话。')
                    else:
                        draft = manage_queue(path, task_id, prompt)
                    continue
                if workspace_chat and command == '/project':
                    parts = args[0].split(maxsplit=1) if args else []
                    try:
                        if len(parts) == 2:
                            result = call_api('/runtime/project-alias', method='PUT',
                                              body={'name': parts[0], 'path': parts[1]})
                            print(f"已登记 {result['name']} → {result['directory']}".translate(_TERMINAL_CONTROLS))
                        elif parts:
                            result = call_api('/runtime/project-sessions?' + urlencode({'project_path': parts[0]}))
                            for item in result['sessions']:
                                print(f"/resume {item['session_id']}  {item['title']}  {item['status']}"
                                      .translate(_TERMINAL_CONTROLS))
                            if not result['sessions']:
                                print('该目录暂无项目会话。')
                        else:
                            print(_COMMANDS['/project'])
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    continue
                if (workspace_chat and task is None and not args and len(command) <= 50
                        and not command.startswith('/') and not _WEB_SCHEME.search(command)):
                    try:
                        target = call_api('/runtime/project-short-name?' + urlencode({'name': command}))
                    except _LOOKUP_ERRORS:
                        target = None
                    if target is not None:
                        candidates_for_resume = target['sessions']
                        if len(candidates_for_resume) == 1:
                            resume = str(candidates_for_resume[0]['session_id'])
                        elif candidates_for_resume:
                            selected = choose_project_session(target['directory'], candidates_for_resume)
                            if selected is not None:
                                resume = str(selected['session_id'])
                            else:
                                draft = submitted_draft
                        else:
                            print(f'暂无会话，可用 /work {command} 交办新任务。'.translate(_TERMINAL_CONTROLS))
                        continue
                if workspace_chat and command == '/reads':
                    if task is None or not task.get('project_directory'):
                        print('请先打开一个项目会话。')
                        continue
                    endpoint = f'{path}/project-reads'
                    action, _, selection = (args[0] if args else '').partition(' ')
                    try:
                        if action == 'remember' and selection:
                            target = (Path(task['project_directory']) / selection).expanduser().resolve()
                            print(f'为此会话记住只读授权 {target}，后续续办时复用。'.translate(_TERMINAL_CONTROLS))
                            if composer.read('输入 y 确认 > ', '', lambda _: []).strip().lower() != 'y':
                                continue
                            result = call_api(endpoint, method='PUT', body={'paths': [str(target)], 'confirmed': True})
                        elif action == 'revoke' and not selection:
                            result = call_api(endpoint, method='DELETE')
                        elif not action:
                            result = call_api(endpoint)
                        else:
                            print(_COMMANDS['/reads'])
                            continue
                        print(('记住的只读范围\n' + '\n'.join(result['paths']) if result['paths'] else '无记住的只读范围。')
                              .translate(_TERMINAL_CONTROLS))
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    continue
                if workspace_chat and command == '/periodic':
                    if task is None or not task.get('project_directory'):
                        print('请先打开要定期跟进的项目会话。')
                        continue
                    endpoint = f'{path}/project-schedule'
                    try:
                        parts = shell_split(args[0]) if args else []
                    except ValueError:
                        print_error('请核对文件名两侧的引号。')
                        continue
                    watching = parts[:1] == ['watch']
                    files = parts[3:] if watching else None
                    if watching:
                        parts = parts[1:3]
                        if len(parts) != 2:
                            print(_COMMANDS['/periodic'])
                            continue
                    try:
                        if parts == ['cancel']:
                            call_api(endpoint, method='DELETE')
                            print('已取消此会话的定时跟进。')
                            continue
                        if len(parts) == 2 and all(part.isascii() and part.isdecimal() and len(part) <= 8 for part in parts):
                            seconds, repetitions = map(int, parts)
                            if not (10 <= seconds <= 31 * 86400 and 2 <= repetitions <= 100):
                                print('最短间隔 10 秒，最长 31 天，可设置 2 至 100 次。')
                                continue
                            print(f'此会话每 {seconds} 秒跟进一次，共 {repetitions} 次，从现在起 {seconds} 秒后首次执行。')
                            selection = task.get('model_selection') or {}
                            print(f"沿用模型 {selection.get('alias', '当前模型')} 与当前预算。每次最多 3 轮，使用届时有效的只读授权，结果归入此会话。"
                                  .translate(_TERMINAL_CONTROLS))
                            if watching:
                                print('首次建立基线，以后仅在指定文件或同项目任务变化时生成简报。无变化也计一次检查，离线多期合并。')
                                print(('指定文本文件（每份最多 256 KiB） · ' + ('、'.join(files) or '无，仅检查任务状态'))
                                      .translate(_TERMINAL_CONTROLS))
                            else:
                                print('服务运行时处理到期计划，最长补跑窗口 60 秒。')
                            if composer.read('输入 y 确认 > ', '', lambda _: []).lower().strip() != 'y':
                                continue
                            body = {'interval_seconds': seconds, 'repetitions': repetitions, 'confirmed': True}
                            if watching:
                                body['watch_files'] = files
                            result = call_api(endpoint, method='PUT', body=body)
                            if not watching:
                                watched_tasks.add(task_id)
                        elif not parts:
                            result = call_api(endpoint)
                        else:
                            print(_COMMANDS['/periodic'])
                            continue
                        if result and result['remaining']:
                            if 'watch_files' in result:
                                print(('按变化跟进 · ' + ('、'.join(result['watch_files']) or '仅检查任务状态'))
                                      .translate(_TERMINAL_CONTROLS))
                            due = datetime.fromtimestamp(result['due_at']).astimezone().isoformat(timespec='seconds')
                            print(f"下次跟进 {due}，剩余 {result['remaining']} 次。")
                        else:
                            print('当前没有待执行的定时跟进。')
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    continue
                followup_options = _followup_options(task) if task is not None else None
                followup_action = followup_options[1] if followup_options else None
                if (control_context and followup_action == 'write'
                        and (continue_order or _CONTINUE_WRITING.fullmatch(prompt))):
                    writing = _CONTINUE_WRITING.fullmatch(prompt)
                    try:
                        if not submit_output_continuation(path, prompt if writing and writing['instruction'] else None):
                            draft = previous_draft or prompt
                            continue
                    except _LOOKUP_ERRORS as error:
                        if isinstance(error, HTTPError) and error.code in (404, 409, 422):
                            detail = http_error_detail(error)
                            print((detail if isinstance(detail, str) else '暂时无法续写，请查看 /status。')
                                  .translate(_TERMINAL_CONTROLS))
                        elif isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                            raise
                        else:
                            print('续写请求结果未确认，请先用 /status 核对当前任务。')
                        draft = previous_draft or (prompt if writing and writing['instruction'] else '')
                        continue
                    draft = previous_draft
                    composer.history.append(prompt)
                    opened_history = False
                    break
                history_only = (control_context and task['status'] == 'completed' and not input_images
                                and answer_from_history(prompt))
                if (control_context and not _REFERENCE.search(prompt)
                        and ((followup_action == 'materials' and continue_order)
                             or ((followup_options is None or followup_action == 'materials')
                                 and (history_only or _EXISTING_MATERIAL_ORDER.fullmatch(prompt))))):
                    try:
                        call_api(f'{path}/followup', method='POST', body={'prompt': prompt, 'existing_material_only': True})
                    except HTTPError as error:
                        detail = http_error_detail(error)
                        print_error(detail if isinstance(detail, str) else '暂时无法用已有资料接续。')
                        draft = previous_draft or prompt
                        continue
                    except _LOOKUP_ERRORS:
                        print_error('接续结果未确认，请核对任务状态。')
                        draft = previous_draft or prompt
                        continue
                    draft = previous_draft
                    composer.history.append(prompt)
                    opened_history = False
                    break
                if (continue_order and followup_options == ('上一轮已停止', None)
                        and task.get('attempts')):
                    command, args = '/retry', []
                if command in ('/delete', '/archive'):
                    if in_work_hub and task is None:
                        print('当前是工作总会话。请先切换到要管理的日常聊天或具体工作。')
                        continue
                    deleting = command == '/delete'
                    verb = '删除' if deleting else '归档'
                    if args:
                        print(f'请输入 {command} {verb}当前会话。')
                        continue
                    if task is not None and task['mode'] == 'interactive' and task.get('session_id'):
                        target = f"/runtime/sessions/{task['session_id']}"
                        label = f"项目会话 #{task['session_id']}"
                    elif task is None and workspace_chat:
                        target = '/daily-chat'
                        label = '当前日常聊天记录'
                    else:
                        print(f'当前没有可{verb}的会话。')
                        continue
                    if deleting:
                        confirmation = composer.read(f'确认删除{label}？输入 y 确认，回车取消 > ', '', lambda _: [])
                        if confirmation.strip().lower() != 'y':
                            draft = previous_draft
                            continue
                    try:
                        if deleting:
                            call_api(target, method='DELETE')
                        elif task is None:
                            call_api('/daily-chat/session', method='PUT', body={'action': 'archive'})
                        else:
                            call_api(target + '/archive?archived=true', method='PUT')
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                        continue
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                        print_error(f'未收到{verb}结果，请用 /resume 核对会话。')
                        continue
                    input_histories.pop(task_id, None)
                    if task_id is None:
                        daily_title, daily_title_loaded = None, True
                        model_alias, footer_models = None, None
                        composer.history.clear()
                    watched_tasks.discard(task_id)
                    detached_inputs.pop(task_id, None)
                    task_id, opened_history, pending_session_name = None, False, None
                    last_daily_reply = None
                    if styled_chat:
                        print('\x1b[2J\x1b[H', end='')
                    print(f'已{verb}当前会话，已打开空白对话。')
                    break
                if command == '/clear' or (command == '/new' and not args):
                    if command == '/clear' and args:
                        if task is None or task['mode'] != 'interactive':
                            print('请先打开要命名的旧会话。')
                            draft = previous_draft
                            continue
                        if not rename_session(path, task, args[0]):
                            draft = previous_draft
                            continue
                        pending_session_name = None
                    elif command == '/new':
                        if workspace_chat:
                            try:
                                call_api('/daily-chat/session', method='PUT', body={'action': 'new'})
                            except HTTPError as error:
                                print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                                continue
                            except _LOOKUP_ERRORS:
                                print_error('未收到新建会话结果，请重试 /new。')
                                continue
                            last_daily_reply = None
                            daily_title, daily_title_loaded = None, True
                            model_alias, footer_models = None, None
                        pending_session_name = None
                    elif task is not None:
                        pending_session_name = task.get('session_name')
                    task_id, opened_history = None, False
                    if styled_chat and command == '/new':
                        print('\x1b[2J\x1b[H', end='')
                    print('已打开空白对话。')
                    break
                if command == '/help':
                    advanced = bool(args and args[0].strip().lower() in {'advanced', 'all', '高级', '全部'})
                    if styled_chat:
                        names = (*_PRIMARY_COMMANDS, *_ADVANCED_COMMANDS) if advanced else _PRIMARY_COMMANDS
                        labels = [f'{name}  {_COMMANDS[name]}' for name in names]
                        title = '高级命令  ↑/↓ 选择 · 回车填入 · Esc 返回' if advanced else '常用命令  ↑/↓ 选择 · 回车填入 · Esc 返回'
                        selection = composer.choose(title, labels, 0)
                        draft = previous_draft if selection is None else names[selection] + ' '
                    else:
                        names = (*_PRIMARY_COMMANDS, *_ADVANCED_COMMANDS) if advanced else _PRIMARY_COMMANDS
                        print('高级命令：输入 /help advanced 查看。' if not advanced else '高级命令仍可直接输入，普通操作优先使用常用入口。')
                        for name in names:
                            print(f'{name}  {_COMMANDS[name]}')
                    continue
                if command in ('/status', '/tasks') and not args and styled_chat:
                    draft = previous_draft
                    start = TASKS_TAB if command == '/tasks' else 0
                    selected_task = show_status_panel(composer, status_pages(task), start=start)
                    if selected_task is not None:
                        routed_input = f'/tasks {selected_task}'
                    continue
                if command == '/status' and not args:
                    draft = previous_draft
                    show_status(task)
                    continue
                if command == '/memory':
                    try:
                        query = memory_query(args[0] if args else '', task_id=task_id, project_key=project_key)
                        print(format_memories(call_api(query)).translate(_TERMINAL_CONTROLS))
                    except ValueError:
                        print(_COMMANDS['/memory'])
                    except HTTPError as error:
                        if error.code not in (404, 409, 422):
                            raise
                        print_error('无法查询此范围的记忆，请核对当前任务和筛选条件。')
                    except (URLError, TimeoutError, ConnectionError):
                        print('记忆查询连接中断或超时，可再次输入 /memory。')
                    continue
                if command == '/tasks':
                    number = args[0] if args else None
                    if number is not None and (not number.isascii() or not number.isdecimal() or len(number) > 19
                                               or not 0 < int(number) < 2**63):
                        print_error('请输入有效的任务编号。')
                        draft = previous_draft
                        continue
                    try:
                        result = call_api(f'/runtime/tasks/{number}' if number is not None else '/runtime/tasks')
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
                        if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                            if error.code != 404 or number is None:
                                raise
                            print_error('未找到该任务。')
                        else:
                            print_error('暂时无法查询任务，可再次输入 /tasks。')
                        draft = previous_draft
                        continue
                    if number is None:
                        groups = background_task_groups(result)
                        if not result:
                            print('暂无后台任务。可用 /work 交办项目任务。')
                        else:
                            for group, items in groups.items():
                                if items:
                                    print(group)
                                    for number, state, title, hint in items:
                                        print(' · '.join(filter(None, (f'#{number}  {state}  {title}', hint)))
                                              .translate(_TERMINAL_CONTROLS))
                        draft = previous_draft
                        continue
                    selected = result
                    current_draft = previous_draft if selected['id'] == task_id else ''
                    task_id = selected['id']
                    pending_session_name = None
                    watched_tasks.discard(task_id)
                    if workspace_chat and selected.get('project_directory') and selected['status'] == 'completed':
                        try:
                            show_briefings(for_task=task_id)
                        except (*_LOOKUP_ERRORS, HTTPError):
                            print_error('暂时无法加载简报。可用 /artifacts 查看已保存的产物。')
                    if selected.get('artifacts'):
                        print('用 /artifacts 查看此任务的产物。')
                    draft = current_draft
                    opened_history = selected['status'] not in ('completed', 'running')
                    break
                if command == '/trace' and not args:
                    try:
                        calls = call_api(f'{path}/trace')['tool_calls'] if task is not None else []
                    except _LOOKUP_ERRORS as error:
                        if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                            raise
                        print_error('暂时无法查询工具调用，请再次输入 /trace。')
                        continue
                    for call in calls:
                        reason = f" · {call['reason']}" if call['reason'] else ''
                        print(f"#{call['id']} {call['tool']} {call['status']}{reason}".translate(_TERMINAL_CONTROLS))
                    if not calls:
                        print('暂无工具调用。')
                    continue
                if command == '/permissions' and workspace_chat:
                    try:
                        query = urlencode({'project_path': task['project_directory']}) if task and task.get('project_directory') else ''
                        if args and args[0].startswith('revoke'):
                            value = args[0].removeprefix('revoke').strip() or (task or {}).get('project_directory')
                            if not value:
                                print('用 /permissions revoke <目录路径或短名> 撤销信任。')
                                continue
                            revoke = urlencode({'project_path': value, 'action': 'revoke'})
                            result = call_api(f'/runtime/project-trust?{revoke}', method='PUT')
                            print(f"已撤销目录信任 · {result['directory']}".translate(_TERMINAL_CONTROLS))
                            continue
                        if args and args[0] == 'review status':
                            params = '?' + urlencode({'task_id': task['id']}) if task else ''
                            _approval_report(call_api('/runtime/approval-review' + params))
                            continue
                        if args and args[0] in ('review', 'review search', 'review off'):
                            enable = args[0] != 'review off'
                            search = args[0] == 'review search'
                            if enable:
                                print('独立审批 · 仅本次 CLI 的始终信任项目 · 单个公开 HTTPS 地址')
                                if search:
                                    print('同时允许一次公开搜索，搜索词须与你本轮指定的文字完全一致，不附带正文。')
                                    print('例如，请搜索「Python asyncio」并总结。')
                                print('当前任务模型将另收本轮短文本及地址或关键词，不带历史、文件或工具。每轮最多 1 次，共 3 次，计入模型用量。')
                                print('审批通过后由 DeepSeek 执行一次。用 /permissions review status 查看记录，review off 关闭。')
                                if input('允许上述独立审批和单次联网？[y/N] ').strip().lower() != 'y':
                                    continue
                            endpoint = '/runtime/approval-review?' + urlencode({'enabled': enable, 'search': search})
                            review_revision = call_api(endpoint, method='PUT')['revision']
                            print('独立网页审批已开启，额度用完自动恢复人工审批。' if review_revision else '独立网页审批已关闭。')
                            continue
                        modes = ('interactive', 'auto', 'unattended')
                        if args:
                            if args[0] not in (*modes, 'smart', 'office'):
                                print('用 /permissions interactive、/permissions auto、/permissions smart、/permissions office、/permissions unattended 或 /permissions revoke <目录>。')
                                continue
                            mode = args[0]
                        else:
                            settings = call_api(f'/runtime/project-permissions?{query}')
                            title = '项目权限 · 适用于后续工作回合'
                            if query:
                                title += ' · 已信任目录' if settings['trusted'] else ' · 目录未信任'
                            current = settings['mode']
                            if current == 'smart':
                                if not settings.get('delegated'):
                                    title += ' · 当前仅启用本地规则'
                                current = 'auto'
                            labels = ['交互审批 · 新增权限时询问', '替我审批 · 本地规则与独立模型', '无人值守 · 限已授权范围']
                            index = permission_menu(title, labels, modes.index(current))
                            if index is None:
                                continue
                            mode = modes[index]
                        office_only = mode == 'office'
                        delegated = mode == 'auto'
                        if office_only or delegated:
                            mode = 'smart'
                        options = {'mode': mode}
                        if mode == 'smart':
                            profile = call_api('/runtime/office-trust' if office_only else '/runtime/smart-trust')
                            if office_only:
                                print(f"智能审批 · 仅办公  {profile['image'][:19]}")
                            else:
                                options['project_checks'] = 'true'
                                print('智能审批 · 所有始终信任的项目，每轮最多 30 分钟')
                                print(f"  Node.js 语法检查和单元测试  {profile['node_image'][:19]}")
                                if profile['image']:
                                    print(f"  Python 语法检查和单元测试  {profile['image'][:19]}")
                                print('允许执行项目代码。仅将选定文件副本送入断网沙箱，测试输出会返回模型。')
                            if delegated:
                                options['delegated'] = 'true'
                                print('本次 CLI · 仅始终信任的电脑项目，单轮 30 分钟。')
                                print('明确指定的搜索词可直接交给 DeepSeek。调研时可逐条审批搜索结果中的公开原文。')
                                print('独立模型复核局部编辑、断网单测与联网，共 3 次，计入任务用量。每次只批准一个请求。')
                                print('审批发送本轮短指令及相对文件名、改动长度、测试依赖名或网址、搜索词，不附文件正文。')
                                print('不含附件、微信和后台。新增目录、外发文件及覆盖原件仍需确认。')
                            else:
                                print('不自动安装依赖、联网、外发或覆盖原件。')
                            if profile['packages']:
                                print('显式调用以下办公包时允许执行固定入口，另存新文件。')
                                for name, digest in profile['packages'].items():
                                    print(f'  ${name}  {digest[:12]}')
                                print('新建任务最长 6 小时。@ 文件仍须确认，最长 30 分钟。')
                            print('切换到 /permissions interactive 可关闭，已发出的操作无法撤回。')
                            if input('信任上述版本并开启替我审批？[y/N] ' if delegated else '信任上述版本并开启智能审批？[y/N] ').strip().lower() != 'y':
                                continue
                            options['fingerprint'] = profile['fingerprint']
                        updated = call_api('/runtime/project-permissions?' + urlencode(options), method='PUT')
                        review_revision = updated['revision'] if delegated else None
                        label = {'interactive': '交互审批', 'unattended': '无人值守', 'smart': '替我审批' if delegated else '智能审批'}[mode]
                        if delegated:
                            print('已开启替我审批。本地规则持续有效，独立审批仅限本次 CLI。用 /status 查看权限。')
                        elif mode == 'smart':
                            print('仅启用办公智能审批。' if office_only else '已启用智能审批。项目检查仅限始终信任的目录。')
                        else:
                            print(f'后续项目工作使用{label}。')
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    except _LOOKUP_ERRORS:
                        print_error('权限设置结果未确认，请重新打开 /permissions 核对。')
                    continue
                if command == '/permissions' and not args:
                    data = call_api(path)['permission'] if task is not None else None
                    print(json.dumps(data, ensure_ascii=False, indent=2).translate(_TERMINAL_CONTROLS)
                          if data else '尚未提交任务。')
                    continue
                if command in ('/feedback', '/prefer'):
                    draft = previous_draft
                    parts = args[0].split(maxsplit=2 if command == '/prefer' else 1) if args else []
                    if (not task or not parts or not re.fullmatch(r'[1-9][0-9]{0,18}', parts[0])
                            or int(parts[0]) >= 2**63 or command == '/prefer' and len(parts) != 3):
                        print(_COMMANDS[command])
                        continue
                    target = f'{path}/artifacts/{parts[0]}'
                    try:
                        if command == '/prefer':
                            print('保存到此成果所属的周报或研究项目。后续任务可按已有共享授权使用，删除会话不会删除偏好。')
                            if composer.read('输入 y 确认 > ', '', lambda _: []).strip().lower() != 'y':
                                continue
                            receipt = call_api(f'{target}/preference', method='POST', body={
                                'key': parts[1], 'text': parts[2], 'confirmed': True})
                            print(f"已保存项目偏好 #{receipt['memory_id']}。当前任务的记忆快照保持不变。")
                        elif len(parts) == 2:
                            receipt = call_api(f'{target}/feedback', method='POST', body={'text': parts[1]})
                            print(f"已记录成果 #{parts[0]} 第 {receipt['artifact_version']} 版的本次意见，仅保存在本机。")
                        else:
                            notes = call_api(f'{target}/feedback')['notes']
                            if not notes:
                                print('这份成果还没有本次意见。')
                            for note in notes:
                                print(f"#{note['id']} · {note['text']}".translate(_TERMINAL_CONTROLS))
                    except HTTPError as error:
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                    except _LOOKUP_ERRORS:
                        print_error('查询或保存结果未确认，请用 /feedback <成果编号> 或 /memory 核对。')
                    continue
                if command == '/learn':
                    scope = task.get('skill_scope') if task else None
                    loaded = (scope is None and task and any(artifact.get('loaded_skills') for artifact in task.get('artifacts', ())))
                    if not args or task is None or (scope not in ('weekly', 'installed') and not loaded) or task['status'] != 'completed':
                        print('请打开已完成的周报或个人安装 Skill 任务，再用 /learn <长期要求> 提交反馈。')
                        continue
                    installed = scope == 'installed' or loaded
                    project = project_key or input('输入此任务的项目标识，回车取消 > ').strip()
                    if not project:
                        draft = prompt
                        continue
                    ticket = '' if installed else input('已验收周报的工单编号，回车可稍后补验证材料 > ').strip()
                    if ticket and (not ticket.isascii() or not ticket.isdecimal() or len(ticket) > 19
                                   or not 0 < int(ticket) < 2**63):
                        print_error('请输入有效的周报工单编号。')
                        draft = prompt
                        continue
                    feedback = {'feedback': args[0], 'task_id': task_id}
                    if ticket:
                        feedback['ticket'] = int(ticket)
                    replies = [item['id'] for item in task.get('artifacts', ()) if item['kind'] in ('runtime_response', 'runtime_file')]
                    if replies:
                        selected = input(f'关联回复或已核验文件编号 {replies}，仅供诊断、不读取提及路径；回车跳过 > ').strip()
                        if selected:
                            if not selected.isascii() or not selected.isdecimal() or len(selected) > 19 or int(selected) not in replies:
                                print('请选择上述回复或已核验文件编号。')
                                draft = prompt
                                continue
                            feedback['artifact_id'] = int(selected)
                    params = urlencode({'source': 'weekly', 'project_key': project})
                    route = f'/skills/auto-revisions?{params}'
                    if installed:
                        if 'artifact_id' not in feedback:
                            print('个人安装 Skill 反馈必须明确关联原回复或已核验文件；已保留草稿。')
                            draft = prompt
                            continue
                        route = f'/runtime/tasks/{task_id}/skill-revisions'
                        if loaded:
                            artifact = next(item for item in task['artifacts'] if item['id'] == feedback['artifact_id'])
                            versions = list(dict.fromkeys(item['version'] for item in artifact.get('loaded_skills', ())))
                            if len(versions) > 1:
                                version = input(f'选择修订版本 {versions} > ').strip()
                                if version not in versions:
                                    print('请选择该产物实际加载的 Skill 版本。')
                                    draft = prompt
                                    continue
                                feedback['skill_version'] = version
                        feedback.pop('task_id')
                        feedback.update(project_key=project, editable_paths=['SKILL.md'])
                        print('本次只冻结反馈，允许编辑 SKILL.md；尚不调用模型或发布。参考文件范围请用 revise-skill --installed 明确指定。')
                    try:
                        revision = call_api(route, method='POST', body=feedback)
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
                        if isinstance(error, HTTPError) and error.code in (404, 409, 422):
                            detail = http_error_detail(error)
                            print((detail if isinstance(detail, str) else '无法提交反馈，请检查项目标识和反馈内容。')
                                  .translate(_TERMINAL_CONTROLS))
                        elif not isinstance(error, HTTPError) or error.code == 429 or 500 <= error.code < 600:
                            command = shell_join((
                                'PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai',
                                *service_options, *(['skill-revisions', '--task-id', str(task_id)] if installed else
                                                    ['--source', 'weekly', 'skill-revisions', '--project-key', project]),
                            ))
                            print(f'反馈提交结果未确认。已保留反馈草稿，请用 {command} 核对修订。'
                                  .translate(_TERMINAL_CONTROLS))
                        else:
                            raise
                        draft = prompt
                        continue
                    print(f"已提交长期反馈，Skill 修订 #{revision['id']}，状态 {revision['status']}。"
                          .translate(_TERMINAL_CONTROLS))
                    continue
                if command == '/skill-manage':
                    if task is None or task['mode'] != 'interactive':
                        print('请先打开内置 skill-installer 交互任务。')
                        continue
                    try:
                        requests = authorize_skill_management(call_api, path, args[0] if args else '',
                                                              service_options=service_options)
                        if requests is not None:
                            if requests:
                                installation_receipts[task_id] = requests
                            opened_history = False
                            break
                    except HTTPError as error:
                        if error.code not in (404, 409, 422) and error.code != 429 and error.code < 500:
                            raise
                        if error.code in (404, 409, 422):
                            detail = http_error_detail(error)
                            print((detail if isinstance(detail, str) else '请核对任务状态和安装参数。')
                                  .translate(_TERMINAL_CONTROLS))
                        else:
                            print('管理请求结果未确认，请先用 /skill-manage status 查询，不要重复提交。')
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                        print('管理请求结果未确认，请先用 /skill-manage status 查询，不要重复提交。')
                    draft = previous_draft
                    continue
                if command in ('/authorize', '/retry'):
                    draft = previous_draft
                    if task is None or task['mode'] != 'interactive':
                        print('请先打开交互任务。')
                        continue
                    try:
                        if command == '/authorize':
                            authorize_tool(path, args[0] if args else '')
                        else:
                            current = call_api(path) if not args else None
                            if (current is None or current['status'] not in _RETRYABLE_TASK_STATES
                                    or not current.get('attempts')):
                                print_error('当前任务无法用 /retry 重新执行。')
                                continue
                            if continue_order:
                                print('接续需要用原始任务要求重新执行，先前的工具操作可能会再次提出，仍须通过原有权限检查。')
                            if input('重新执行此任务？[y/N] ').strip().lower() == 'y':
                                attempt_id = current['attempts'][-1]['id']
                                call_api(f'{path}/retry?expected_attempt_id={attempt_id}', method='POST')
                                opened_history = False
                                break
                    except HTTPError as error:
                        if error.code == 429 or 500 <= error.code < 600:
                            print('重试结果未确认，请先用 /status 核对当前任务。' if command == '/retry'
                                  else '授权结果未确认，请先用 /permissions 核对当前授权。')
                            draft = previous_draft
                            continue
                        if error.code not in (404, 409, 422):
                            raise
                        detail = http_error_detail(error)
                        print((detail if isinstance(detail, str) else '任务状态或授权范围已变化。')
                              .translate(_TERMINAL_CONTROLS))
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                        print('重试结果未确认，请先用 /status 核对当前任务。' if command == '/retry'
                              else '授权结果未确认，请先用 /permissions 核对当前授权。')
                        draft = previous_draft
                    continue
                if command in ('/artifacts', '/export', '/accept', '/resolve', '/approve'):
                    draft = previous_draft
                    if task is None:
                        print('尚未提交任务。')
                        continue
                    try:
                        current = call_api(path)
                        if command == '/approve':
                            proposal = current.get('pending_write_approval')
                            if args:
                                print('输入 /approve 查看当前待审批的覆盖操作。')
                                continue
                            if proposal is None:
                                print('当前没有待审批的覆盖操作。')
                                draft = previous_draft
                                continue
                            print(f"覆盖文件 {proposal['path']}\n{proposal['diff']}".translate(_TERMINAL_CONTROLS))
                            if styled_chat:
                                choice = composer.choose('允许覆盖这个文件？', ['批准覆盖', '拒绝覆盖', '稍后决定'], 2,
                                                         details=[proposal['path'].translate(_TERMINAL_CONTROLS)],
                                                         numbered=True, shortcuts={'y': 0, 'n': 1})
                                decision = {0: 'y', 1: 'n'}.get(choice)
                            else:
                                decision = input('输入 y 批准、n 拒绝，回车返回 > ').strip().lower()
                            if decision not in ('y', 'n'):
                                draft = previous_draft
                                continue
                            action = 'approve-write' if decision == 'y' else 'reject-write'
                            try:
                                call_api(f"{path}/{action}/{proposal['tool_record_id']}", method='POST')
                            except (URLError, TimeoutError, ConnectionError) as error:
                                if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                    raise
                                print_error('覆盖审批结果未收到，请再次输入 /approve 核对当前待审批记录。')
                                draft = previous_draft
                                continue
                            if decision == 'n':
                                print('已拒绝本次覆盖。')
                                continue
                            opened_history = False
                            break
                        if command == '/resolve':
                            if args:
                                print('请输入 /resolve，按提示核实结果。')
                                continue
                            pending = current.get('pending_confirmation')
                            if pending is None:
                                print('当前没有待确认的工具结果。')
                                continue
                            print(json.dumps(pending, ensure_ascii=False, indent=2).translate(_TERMINAL_CONTROLS))
                            choice = input('核实结果后输入 succeeded、failed 或 cancelled，回车返回 > ').strip()
                            if not choice:
                                continue
                            if choice not in ('succeeded', 'failed', 'cancelled'):
                                print('处理决定无效。')
                                continue
                            try:
                                call_api(f'{path}/resolve', method='POST', body={
                                    'resolution': choice, 'tool_record_id': pending['id'],
                                })
                            except (URLError, TimeoutError, ConnectionError) as error:
                                if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                    raise
                                print_error('确认结果未收到，请再次输入 /resolve 核对当前待确认记录。')
                                draft = previous_draft
                                continue
                            opened_history = False
                            break
                        if command == '/artifacts' and args == ['retry']:
                            if not current.get('delivery_failures'):
                                print('没有待重新保存的产物。')
                                continue
                            result = call_api(f'{path}/delivery/retry', method='POST')
                            if result.get('delivery_failures'):
                                show_delivery_failures(result)
                            else:
                                print('产物已重新保存。用 /artifacts 查看路径。')
                            continue
                        if command == '/artifacts' and not args and unified_inbox:
                            browse_artifacts(path, current)
                            continue
                        if command == '/artifacts' and not args:
                            artifacts = current.get('artifacts', ())
                            accepted = set(current.get('accepted_artifact_ids', ()))
                            failures = {failure.get('artifact_id'): failure
                                        for failure in current.get('delivery_failures', ())}
                            for item in artifacts:
                                label = f"#{item['id']}  {artifact_label(item, failures)}"
                                if item['id'] in accepted:
                                    label += '  ·  已接受'
                                if source := item.get('content_ref'):
                                    label += f'\n  来源 {source}'
                                if path_on_disk := item.get('archive_path'):
                                    label += f'\n  保存位置 {path_on_disk}'
                                print(label.translate(_TERMINAL_CONTROLS))
                            if not artifacts:
                                print('暂无产物。')
                            show_delivery_failures(current)
                            continue
                        number = args[0] if args else ''
                        if not number.isascii() or not number.isdecimal() or len(number) > 19:
                            print_error('请输入有效的产物编号。')
                            continue
                        artifact_path = f'{path}/artifacts/{number}'
                        if command == '/accept':
                            try:
                                call_api(f'{artifact_path}/accept', method='POST')
                            except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
                                if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                    raise
                                print(f'产物 #{number} 的接受结果未确认，请用 /artifacts 核对。')
                                continue
                            print(f'已接受产物 #{number}。')
                        else:
                            try:
                                artifact = call_api(artifact_path)
                            except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
                                if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                    raise
                                print_error('暂时无法读取产物，请稍后重试。')
                                continue
                            if command == '/export':
                                destination = (output_root or Path.home() / 'personal-ai-data' / 'outputs') / 'runtime'
                                output = export_runtime_artifact(artifact, destination)
                                print(f'已导出到 {output}'.translate(_TERMINAL_CONTROLS))
                            else:
                                print(artifact['content'].translate(_TERMINAL_CONTROLS))
                    except HTTPError as error:
                        if error.code not in (404, 409, 422):
                            raise
                        detail = http_error_detail(error)
                        print((detail if isinstance(detail, str) else '无法完成操作。').translate(_TERMINAL_CONTROLS))
                    except FileExistsError:
                        print('目标文件已存在，原文件保持原样。可用 runtime-export 的 --destination 指定其他目录。')
                    except (OSError, ValueError) as error:
                        print_error(f'导出失败：{error}'.translate(_TERMINAL_CONTROLS))
                    continue
                if command == '/sandbox' and not args:
                    data = call_api('/runtime/sandbox')
                    status = data['status']
                    labels = {
                        'standby': '待命 · 首条获准命令触发预热',
                        'warming': '正在预热',
                        'running': '命令执行中',
                        'warm': '已就绪',
                        'releasing': '正在释放容器',
                        'unavailable': '上次操作失败 · 请检查本机 Docker、outpost-gvisor 和固定镜像',
                        'disabled': '当前服务未接入任务沙箱',
                    }
                    detail = labels.get(status, '状态未知')
                    if data.get('remaining_seconds') is not None:
                        detail += f" · 继续空闲 {data['remaining_seconds']} 秒后释放容器"
                    elif status in ('standby', 'running'):
                        detail += f" · 空闲 {data['idle_seconds']} 秒后释放容器"
                    print(f'任务沙箱  {detail}')
                    continue
                if command in ('/mcp', '/doctor') and not args:
                    path = '/runtime' + command
                    data = call_api(skill_scope_path(path) if command == '/doctor' else path)
                    output = json.dumps(data, ensure_ascii=False, indent=2)
                    if command == '/doctor':
                        output = ''.join(char if char.isprintable() or char == '\n' else json.dumps(char)[1:-1]
                                         for char in output)
                    print(output.translate(_TERMINAL_CONTROLS))
                    if command == '/doctor' and data.get('skill_directories_with_invalid_names'):
                        print('请重命名这些 Skill 目录，移除尖括号、无效空格或不可打印字符。')
                    if command == '/doctor' and data.get('skill_entries_with_invalid_declared_names'):
                        print('请修改这些 SKILL.md 的 name 字段，移除尖括号、无效空格或不可打印字符。')
                    if command == '/doctor' and data.get('skill_entries_with_invalid_metadata'):
                        print('请修复这些 SKILL.md 的元数据，再运行 /reload-skills。')
                    continue
                if command == '/model':
                    model_command = prompt
                    try:
                        choices = call_api('/runtime/models' if task is None else f'{path}/models')
                        options = {item['alias']: item for item in choices['models']}
                        if not options:
                            print('暂无可切换的模型。')
                            continue
                        binding = choices.get('daily_model') if task is None and workspace_chat else None
                        current = (model_alias if task is None else None) or (binding or choices['current'] or {}).get('alias')
                        daily_default = (choices['current'] or {}) if task is None and workspace_chat else {}
                        daily_endpoint = daily_default.get('endpoint')
                        discovered_model = None
                        if args:
                            alias = args[0]
                            if alias not in options:
                                print_error('当前范围内没有这个模型。')
                                continue
                        else:
                            directory = None
                            directory_alias = current
                            if choices.get('model_directory'):
                                if daily_endpoint and options.get(current, {}).get('endpoint') != daily_endpoint:
                                    directory_alias = daily_default['alias']
                                query = {'alias': directory_alias} if directory_alias else {}
                                if task is not None:
                                    query['task_id'] = task['id']
                                directory = '/runtime/model-directory?' + urlencode(query)
                            directory_models = []
                            if directory and options.get(directory_alias, {}).get('official_directory'):
                                result = call_api(directory)
                                endpoint = options[directory_alias]['endpoint']
                                displayed = {item['model'] for item in options.values() if item['endpoint'] == endpoint}
                                directory_models = [item for item in result['models'] if item['model'] not in displayed]
                                if result.get('message'):
                                    print(result['message'])
                            labels = []
                            for item in options.values():
                                marker = '（当前）' if item['alias'] == current else ''
                                if daily_endpoint and item.get('endpoint') != daily_endpoint:
                                    marker += '（仅新任务）'
                                if item.get('supports_tools') is False:
                                    marker += '（仅聊天）'
                                if 'temporary' in item.get('limit_sources', {}).values():
                                    marker += '（临时额度）'
                                label = f"{item['model']}  ·  {item['endpoint']}{marker}"
                                labels.append(label.translate(_TERMINAL_CONTROLS))
                            labels.extend(f"{item['model']}（官方候选）" for item in directory_models)
                            if directory:
                                labels.append('查看全部候选')
                            aliases = list(options)
                            selection = choose_model_menu(labels, aliases.index(current) if current in options else 0)
                            if selection is None:
                                continue
                            if selection < len(aliases):
                                alias = aliases[selection]
                            else:
                                if selection - len(aliases) < len(directory_models):
                                    entry = directory_models[selection - len(aliases)]
                                else:
                                    result = call_api(directory)
                                    if result.get('message'):
                                        print(result['message'])
                                    directory_models = result['models']
                                    index = choose_model_menu([item['model'] for item in directory_models] + ['手动添加模型'])
                                    if index is None:
                                        continue
                                    entry = directory_models[index] if index < len(directory_models) else None
                                if entry is None:
                                    body = manual_model_entry()
                                    if body is None:
                                        continue
                                else:
                                    body = {'model': entry['model']}
                                try:
                                    registered = call_api(directory, method='POST', body=body)
                                except HTTPError as error:
                                    if error.code not in (404, 409, 422):
                                        raise
                                    detail = http_error_detail(error)
                                    print((detail if isinstance(detail, str) else '模型参数无效。').translate(_TERMINAL_CONTROLS))
                                    continue
                                alias = registered['alias']
                                discovered_model = registered.get('model') or body['model']
                        model_name = discovered_model or options[alias].get('model') or alias
                        model_command = f'/model {alias}'
                        if task is None:
                            if (daily_endpoint and alias in options
                                    and options[alias].get('endpoint') != daily_endpoint):
                                print_error('日常聊天只能切换同一端点的模型。请在新任务中使用其他端点。')
                                continue
                            if workspace_chat:
                                try:
                                    selection = call_api('/daily-chat/model', method='PUT', body={'alias': alias})
                                except HTTPError as error:
                                    if error.code not in (404, 409, 422):
                                        raise
                                    print_error(str(http_error_detail(error)))
                                    continue
                                model_name = selection['model']
                                choices['daily_model'] = selection
                            model_alias = alias
                            footer_models = choices if alias in options else None
                        else:
                            try:
                                task['model_selection'] = call_api(f'{path}/model', method='PUT', body={'alias': alias})
                                task['thinking_level'] = choices.get('thinking_levels', {}).get(alias)
                            except HTTPError as error:
                                if error.code not in (404, 409, 422):
                                    raise
                                detail = http_error_detail(error)
                                print((detail if isinstance(detail, str) else '当前无法切换模型。').translate(_TERMINAL_CONTROLS))
                                continue
                        print(f'你已切换到 {model_name}'.translate(_TERMINAL_CONTROLS))
                        continue
                    except (URLError, TimeoutError, ConnectionError) as error:
                        if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                            raise
                        print_error('模型查询或切换结果未确认，输入已保留。请用 /model 核对当前选择。')
                        draft = model_command
                        continue
                if command in ('/skills', '/reload-skills') and not args:
                    try:
                        skills = refresh_skills(check_source_updates=command == '/reload-skills')
                    except _LOOKUP_ERRORS:
                        print_error(f'Skill 列表刷新失败，请稍后重试 {command}。')
                        continue
                    if unavailable_worktree:
                        print_error('原工作树目录不可用，无法列出该会话的 Skill。')
                        continue
                    shown = set()
                    picker_rows = []
                    previous_group = None
                    for alias, skill in skill_menu(skills):
                        if id(skill) in shown:
                            continue
                        shown.add(id(skill))
                        hint = argument_hint(skill)
                        suffix = ' ' + hint if hint else ''
                        if skill.get('scope') in _SKILL_SOURCE_SCOPES:
                            install = ['install-skill', skill['directory']]
                            if skill.get('category') == 'personal':
                                install.append('--personal')
                            install_alias = source_install_alias(skill, alias, skills)
                            if 'install_alias' in skill or install_alias != skill['alias']:
                                install.extend(('--alias', install_alias))
                            label = f'{alias}{suffix}  待导入（{shell_join(install)}）'
                        else:
                            label = f"${alias}{suffix}  {skill['version']}"
                            if update := skill.get('source_entry_update'):
                                install = ['install-skill', update['directory']]
                                if update['personal']:
                                    install.append('--personal')
                                if update.get('rules_unavailable'):
                                    label += '  无法核对验收规则，请检查原文件，当前版本保持不变。'
                                else:
                                    changed = '验收规则有更新' if update.get('rules_changed') else 'SKILL.md 已更新'
                                    label += f'  {changed}（{shell_join(install)}）'
                        if description := skill.get('description'):
                            description = ' '.join(description.split()).replace('<', '&lt;').replace('>', '&gt;')
                            label += '  ' + description
                        if source := skill.get('install_source'):
                            label += '  来源 ' + ' '.join(source.translate(_TERMINAL_CONTROLS).split())
                        label = label.translate(_TERMINAL_CONTROLS)
                        group = skill_group(skill)
                        if command == '/skills' and styled_chat:
                            description = ' '.join(skill.get('description', '').translate(_TERMINAL_CONTROLS).split())
                            if skill.get('scope') in _SKILL_SOURCE_SCOPES:
                                description = '待导入 · ' + description
                            picker_rows.append((alias, description, group) if group else (alias, description))
                            if skill.get('source_entry_update'):
                                print(label)
                        else:
                            if group and previous_group != group:
                                print(group)
                            previous_group = group
                            print(label)
                    if command == '/skills' and styled_chat:
                        choice = composer.choose_skill(picker_rows)
                        draft = previous_draft if choice is None else choice
                    elif not skills:
                        print('暂无可用 Skill。')
                    continue
                if command == '/context' and not args:
                    if task is None:
                        print('尚未提交任务。')
                    else:
                        print(format_context_usage(task))
                    continue
                if command == '/checkpoints' and not args:
                    if task is None:
                        print('尚未提交任务。')
                    else:
                        try:
                            checkpoints = call_api(f'{path}/checkpoints')
                        except _LOOKUP_ERRORS as error:
                            if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                                raise
                            print_error('暂时无法查询压缩检查点，请再次输入 /checkpoints。')
                            continue
                        if not checkpoints:
                            print('暂无上下文压缩检查点。')
                        for checkpoint in checkpoints:
                            mode = '手动' if checkpoint['manual'] else '自动'
                            print(f"#{checkpoint['id']} {mode} · {checkpoint['chars']}字符 · "
                                  f"{checkpoint['message_count']}条消息 · 到消息#{checkpoint['through_message_id']} · "
                                  f"{checkpoint['created_at']}")
                    continue
                if command == '/compact':
                    if task is None:
                        print('尚无可压缩的对话。')
                        continue
                    local = args == ['--local']
                    try:
                        if local:
                            result = call_api(f'{path}/compact', method='POST')
                        else:
                            body = {'focus': args[0]} if args else {}
                            result = _request_summary(composer, call_api, path, body)
                    except HTTPError as error:
                        if error.code == 429 or 500 <= error.code < 600:
                            print('压缩结果待确认，请用 /checkpoints 核对。')
                            continue
                        if error.code not in (409, 422):
                            raise
                        detail = http_error_detail(error)
                        print((detail if isinstance(detail, str) else '当前无法压缩，请检查摘要重点或任务状态。')
                              .translate(_TERMINAL_CONTROLS))
                        continue
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                        print('压缩结果待确认，请用 /checkpoints 核对。')
                        continue
                    if result['changed']:
                        print(f"上下文 {result['chars_before']} → {result['chars_after']} 字符，"
                              f"压缩工具结果 {result['tool_results_compacted']} 条。")
                    elif result.get('summary_status') == 'interrupted':
                        print('已中断摘要，继续使用原上下文。')
                    elif not local:
                        reason = result.get('summary_reason')
                        if reason == 'summary_byte_limit':
                            print('摘要超过字节上限。可缩小摘要重点后重试。')
                        elif reason == 'length':
                            print('摘要达到模型输出上限。可缩小摘要重点后重试。')
                        elif reason == 'empty_summary':
                            print('模型返回空摘要。')
                        elif reason == 'summary_tool_calls':
                            print('模型提出了工具调用，摘要未生效。')
                        elif reason == 'incomplete_summary':
                            print('模型未正常结束摘要，继续使用原上下文。')
                        else:
                            print('本次摘要未生效。')
                    else:
                        print('无需压缩。')
                    continue
                if command == '/resume':
                    quick_picker, composer.quick_navigation = composer.quick_navigation, False
                    choice = args[0] if args else None
                    explicit_startup_target = startup_resume and choice not in (None, '--all', '--worktrees', '--archived')
                    branch = None
                    selected_startup_session = False
                    picker_scope = None
                    worktree_query = None
                    full_screen = (not startup_resume and composer.available and os.environ.get('TERM') != 'dumb'
                                   and choice in (None, '--all', '--worktrees', '--archived'))
                    try:
                        if choice in (None, '--all', '--worktrees', '--archived'):
                            use_default_picker = choice is None and not open_latest and composer.available
                            query = {'project_key': [session_project]} if choice is None and session_project else {}
                            if choice is None and not open_latest and not composer.available:
                                query = default_picker_query()
                            if choice == '--all' or (choice is None and (full_screen or (workspace_chat and use_default_picker and not startup_resume))):
                                picker_scope, query = 'all_projects', {}
                            if choice == '--archived':
                                picker_scope, query = 'all_projects', {'archived': 'true'}
                            if choice == '--worktrees':
                                picker_scope = 'all_worktrees'
                                worktree_query = query = _worktree_query(directory_project or str(Path.cwd()))
                                if not query['project_key']:
                                    print_error('无法从当前目录找到 Git 工作树。')
                                    draft = previous_draft
                                    continue
                            choice = None
                            if workspace_chat and not open_latest and not composer.available:
                                query.update(picker='true', include_daily_chat='true')
                            route = '/runtime/sessions'
                            if query:
                                route += '?' + urlencode(query, doseq=True)
                            sessions = None if use_default_picker or full_screen else call_api(route)
                            if not sessions and (open_latest or not composer.available):
                                print('暂无可恢复的交互会话。')
                                if startup_resume and fork_session:
                                    raise SystemExit(1)
                                draft = previous_draft
                                continue
                            if open_latest:
                                choice = str(sessions[0]['session_id'])
                        elif workspace_chat and not startup_resume and choice == '总会话':
                            rows = call_api('/runtime/sessions?picker=true&include_daily_chat=true')
                            choice = next((row['session_id'] for row in rows if str(row['session_id']).startswith('daily-chat:')), None)
                            if choice is None:
                                print('日常聊天暂无记录。')
                                continue
                        elif not (choice.isascii() and choice.isdecimal()):
                            if len(choice) > 200:
                                print('会话名称最多 200 个字符。')
                                if startup_resume:
                                    raise SystemExit(1)
                                draft = previous_draft
                                continue
                            query = {'name': choice}
                            if project_key:
                                query['project_key'] = [project_key]
                            elif directory_project:
                                query.update(_worktree_query(directory_project, include_start=True))
                            matches = call_api('/runtime/sessions?' + urlencode(query, doseq=True))
                            if len(matches) == 1:
                                choice = str(matches[0]['session_id'])
                            elif startup_resume:
                                search = query.pop('name')
                                print(f'搜索会话：{search}'.translate(_TERMINAL_CONTROLS))
                                query['title_contains'] = search
                                sessions = call_api('/runtime/sessions?' + urlencode(query, doseq=True))
                                choice = None
                            else:
                                if matches:
                                    ids = '、'.join(str(item['session_id']) for item in matches)
                                    print(f'有多个同名会话，请用 /resume <ID> 选择。会话 ID 为 {ids}。')
                                else:
                                    print_error('未找到该交互会话。')
                                draft = previous_draft
                                continue
                        if choice is None:
                            with composer.alternate_screen() if full_screen and not os.environ.get('OUTPOST_CLI_FULLSCREEN') else nullcontext():
                                choice = browse_sessions(sessions, query, scope=picker_scope, worktree_query=worktree_query,
                                                         plain_search=startup_resume and 'title_contains' in query,
                                                         full_screen=full_screen)
                            if not choice:
                                draft = previous_draft
                                continue
                        if quick_picker and choice == 'hub' and not navigation_summary:
                            print_error('工作服务暂时不可用，请稍后重试。')
                            draft = previous_draft
                            continue
                        if full_screen and workspace_chat and choice in ('hub', 'daily'):
                            if choice == 'hub':
                                # The work hub is the persistent total conversation
                                # used for work routing. Reload its daily-chat history
                                # when returning from the navigation rail; otherwise
                                # the rail switch would show a blank transcript.
                                history = call_api('/daily-chat')
                                daily_title, daily_title_loaded = history.get('session_title'), True
                                in_work_hub = True
                                for message in history.get('messages', ()):
                                    display_history_message(message)
                            else:
                                in_work_hub = False
                            task_id, opened_history, pending_session_name = None, False, None
                            last_daily_reply = None
                            break
                        selected_startup_session = startup_resume
                        if choice.startswith('proactive-chat:'):
                            draft = previous_draft
                            open_proactive(int(choice.split(':', 1)[1]))
                            continue
                        if choice.startswith('daily-chat:'):
                            daily_id = int(choice.split(':', 1)[1])
                            try:
                                opened = call_api('/daily-chat/session', method='PUT', body={'action': 'open', 'session_id': daily_id})
                            except HTTPError as error:
                                if error.code not in (409, 422):
                                    raise
                                print_error(str(http_error_detail(error)))
                                draft = previous_draft
                                continue
                            history = call_api('/daily-chat')
                            daily_title, daily_title_loaded = history.get('session_title'), True
                            messages = history['messages']
                            in_work_hub = False
                            print('已打开日常聊天。')
                            selection = opened.get('model_selection') or history.get('session_model') or {}
                            model_alias, footer_models = selection.get('alias'), None
                            if opened.get('api_changed'):
                                print(f"检测到 API 已更换，已切换到 {selection['model']}。".translate(_TERMINAL_CONTROLS))
                            for message in messages:
                                display_history_message(message)
                            task_id, opened_history, pending_session_name = None, False, None
                            last_daily_reply = None
                            break
                        if not choice.isascii() or not choice.isdecimal() or len(choice) > 19:
                            print_error('请输入有效的会话 ID。')
                            if selected_startup_session:
                                raise SystemExit(1)
                            draft = previous_draft
                            continue
                        history = call_api(f'/runtime/sessions/{choice}')
                        if history.get('archived') and not (startup_resume and fork_session):
                            call_api(f'/runtime/sessions/{choice}/archive?archived=false', method='PUT')
                        startup_fork = startup_resume and fork_session
                        if open_latest:
                            source_task = call_api(f"/runtime/tasks/{history['task_id']}")
                            if (source_task['status'] == 'running' and source_task.get('chat_detached')
                                    and not source_task.get('recovery_required')):
                                print(f"最近会话 #{history['task_id']} 正在后台运行。请打开聊天并用 /tasks {history['task_id']} 接管。")
                                raise SystemExit(1)
                        if startup_fork:
                            fork_session = False
                            branch_options = {'name': pending_session_name} if pending_session_name else {}
                            branch_options['source_session_id'] = history['session_id']
                            pending_session_name = None
                            branch = create_branch(history['task_id'], branch_options)
                            if branch is None:
                                raise SystemExit(1)
                            history = call_api(f"/runtime/sessions/{branch['session_id']}")
                        selected_task = (source_task if open_latest and branch is None
                                         else call_api(f"/runtime/tasks/{history['task_id']}"))
                        current_session = history.get('current_session_id')
                        historical = current_session is not None and current_session != history['session_id']
                        attach_live = (not historical and selected_task['status'] == 'running'
                                       and selected_task.get('chat_detached')
                                       and not selected_task.get('recovery_required'))
                        if attach_live and (not composer.available or (startup_resume and (model_alias or pending_session_name))):
                            print(f"会话 #{history['task_id']} 正在后台运行。请在交互终端用 /tasks {history['task_id']} 接管。")
                            if startup_resume:
                                raise SystemExit(1)
                            draft = previous_draft
                            continue
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
                        if isinstance(error, HTTPError) and error.code != 429 and not 500 <= error.code < 600:
                            if error.code != 404 or choice is None:
                                raise
                        if branch is not None:
                            branch_session = branch['session_id']
                            print(f'已创建分支会话 #{branch_session}，请用 /resume {branch_session} 打开。')
                            raise SystemExit(1) from None
                        elif isinstance(error, HTTPError) and error.code == 404:
                            print_error('未找到该交互会话。')
                            if explicit_startup_target or open_latest or selected_startup_session:
                                raise SystemExit(1)
                        else:
                            if explicit_startup_target or open_latest or selected_startup_session:
                                print_error('暂时无法查询会话，请重试原启动命令。')
                                raise SystemExit(1) from None
                            print_error('暂时无法查询会话，可再次输入 /resume。')
                        draft = previous_draft
                        continue
                    if startup_resume and pending_session_name and branch is None and not historical:
                        if not rename_session(f"/runtime/tasks/{history['task_id']}", selected_task, pending_session_name):
                            raise SystemExit(1)
                    if branch is not None:
                        print(f"已打开分支会话 #{branch['session_id']}，原会话 #{branch['source_session_id']}。")
                    if not historical and selected_task.get('restore_model'):
                        try:
                            restored = call_api(f"/runtime/tasks/{selected_task['id']}/restore-model", method='POST')
                        except HTTPError as error:
                            print_error(f'会话模型恢复失败。{http_error_detail(error)}')
                        except _LOOKUP_ERRORS:
                            print_error('未收到会话模型恢复结果，请重新打开会话核对。')
                        else:
                            selected_task.update(model_selection=restored['model_selection'], thinking_level=restored['thinking_level'])
                            if restored['api_changed']:
                                name = restored['model_selection']['model']
                                print(f'检测到 API 已更换，已切换到 {name}。'.translate(_TERMINAL_CONTROLS))
                    resume_messages = history['messages']
                    if not historical and 'resume_messages' in history:
                        print('对话已压缩。')
                        resume_messages = history['resume_messages']
                    for message in resume_messages:
                        display_history_message(message)
                    if historical:
                        print(f"执行会话 #{history['session_id']} 已结束，仅可查看。"
                              f"可用 /resume {current_session} 恢复当前会话，"
                              f"或用 runtime-chat --resume {history['session_id']} --fork-session 创建分支。")
                        if startup_resume:
                            raise SystemExit(1)
                        draft = previous_draft
                        continue
                    load_input_history(history)
                    if history['task_id'] == task_id:
                        draft = previous_draft
                    task_id, opened_history = history['task_id'], not attach_live
                    pending_session_name = None
                    resumed_task = selected_task
                    if attach_live:
                        watched_tasks.discard(task_id)
                    break
                if task is not None and task['mode'] == 'background' and command.startswith(('/', '$')):
                    print('当前查看后台任务。用 /new 打开对话或 /tasks 切换任务。')
                    draft = previous_draft
                    continue
                if command == '/rename':
                    draft = previous_draft
                    if task is None:
                        print('请先打开已有会话。')
                        continue
                    rename_session(path, task, args[0] if args else None)
                    continue
                if command in ('/branch', '/fork'):
                    if task is None:
                        print('请先打开含已完成回复的对话。')
                        continue
                    body = {}
                    argument = args[0] if args else ''
                    if command == '/branch':
                        if argument:
                            body['name'] = argument
                    elif argument.isascii() and argument.isdecimal():
                        if len(argument) > 19 or not 0 < int(argument) < 2**63:
                            print_error('请输入有效的产物编号。')
                            continue
                        body['artifact_id'] = int(argument)
                    else:
                        body['background'] = True
                        if argument:
                            body['prompt'] = argument
                    if 'artifact_id' not in body:
                        source_session = task.get('session_id')
                        if source_session is None:
                            print('当前会话没有可用于分支的完整回复。')
                            draft = previous_draft
                            continue
                        body['source_session_id'] = source_session
                    branch = create_branch(task_id, body)
                    if branch is None:
                        draft = previous_draft
                        continue
                    if body.get('background'):
                        number = branch['task_id']
                        if argument:
                            watched_tasks.add(number)
                        status = '已提交' if argument else '等待首次指令'
                        print(f'后台分支 #{number} {status}。用 /tasks {number} 打开。')
                        draft = previous_draft
                        continue
                    task_id, opened_history = branch['task_id'], True
                    print(f"已打开分支会话 #{branch['session_id']}，原会话 #{branch['source_session_id']}。")
                    break
                slash_skill = (command.startswith('/') and command not in _COMMANDS
                               and ('/' not in command[1:] or ':' in command))
                export = None
                if (unified_inbox and task and task['status'] == 'completed' and not input_images
                        and not task.get('project_directory')):
                    export = inbox_dialogue.report_export(prompt)
                    if export and not inbox_dialogue.saved_reports(task):
                        export = None
                if command.startswith('$') or slash_skill or export:
                    prompt = raw_prompt
                    alias = export or command[1:]
                    if unresolved_project and not unavailable_worktree:
                        print('请从原项目启动 CLI，或指定原会话的 --project-key 后再使用 Skill。')
                        draft = prompt
                        continue
                    try:
                        skills = refresh_skills()
                    except _LOOKUP_ERRORS:
                        print_error('暂时无法读取 Skill 列表，草稿已保留。')
                        draft = prompt
                        continue
                    if unavailable_worktree:
                        print_error('原工作树目录不可用，无法调用该会话的 Skill。')
                        draft = prompt
                        continue
                    choice = skills.get(alias)
                    if office_request and (not choice or not choice.get('office_source')):
                        print_error('未找到对应的本机办公工具，申请已保留。')
                        continue
                    if export:
                        if not choice or not choice.get('office_source'):
                            print_error('没有找到对应的本机办公工具。报告已保留，请检查办公工具安装。')
                            draft = prompt
                            continue
                        if task.get('delivery_failures'):
                            print_error('报告还有未保存的修改，请先用 /artifacts 处理后再导出。')
                            continue
                        reports = inbox_dialogue.saved_reports(task)
                        index = 0 if len(reports) == 1 else permission_menu(
                            '要导出哪份报告？', [Path(name).name.translate(_TERMINAL_CONTROLS) for name in reports])
                        if index is None:
                            continue
                        source = Path(reports[index])
                        try:
                            valid = source.resolve(strict=True) == source and source.is_file()
                        except (OSError, RuntimeError):
                            valid = False
                        if not valid:
                            print_error('原报告已移动或路径有变化，请重新指定文件。')
                            continue
                        target_format = 'PDF' if export == 'pdf' else 'Word'
                        print(f'将用本机办公工具把 {source.name} 导出为 {target_format}，保留原报告。'.translate(_TERMINAL_CONTROLS))
                    if choice is None or (not args and choice.get('scope') not in {'installed', *_SKILL_SOURCE_SCOPES}):
                        print('请输入可用的 Skill 和任务说明。输入 /skills 查看列表。')
                        draft = prompt
                        continue
                    skill_prompt = args[0] if args else command
                    if args and choice.get('scope') in {'installed', *_SKILL_SOURCE_SCOPES}:
                        skill_prompt = raw_prompt.split(maxsplit=1)[1]
                    if export:
                        skill_prompt = (prompt + '\n直接调用已授权的固定办公脚本，inputs 只填本轮映射的一份原稿，'
                                        'output 填同名目标格式文件名。仅传这两个字段。脚本本地排版并核对原稿，'
                                        '不要读取或转述报告正文，不要改用 paragraphs 重写。失败时停止并说明。'
                                        '简短告知核对结果、页数和表格数，不展示内部命令或参数。')
                    references = confirm_references(skill_prompt, task, model_alias, project_root=directory_project,
                                                    allow_upload=not office_request and not export,
                                                    inbox_paths=(office_request['path'],) if office_request else (str(source),) if export else ())
                    if office_request and references is not None:
                        skill_prompt = office_request['question']
                        references['wechat_office'] = {'number': office_request['input_id'], 'digest': office_request['digest']}
                    if references is None:
                        draft = prompt
                        continue
                    if choice.get('scope') in _SKILL_SOURCE_SCOPES:
                        directory = choice['directory']
                        personal = choice.get('category') == 'personal'
                        origin = '个人' if personal else '外部'
                        print(f'首次调用将导入{origin} Skill {directory}。'.translate(_TERMINAL_CONTROLS))
                        if input('确认导入并提交任务？[y/N] ').strip().lower() != 'y':
                            draft = prompt
                            continue
                        if not skill_worktree_available():
                            print_error('原工作树目录不可用，无法导入该会话的 Skill。')
                            draft = prompt
                            continue
                        install_alias = source_install_alias(choice, alias, skills)
                        install_request = {'directory': directory, 'alias': install_alias, 'for_invocation': True}
                        if personal:
                            install_request['personal'] = True
                        if entry_sha256 := choice.get('entry_sha256'):
                            install_request['expected_entry_sha256'] = entry_sha256
                        next_skill_check = 0.0
                        try:
                            installed = call_api('/skill-library/local', method='POST', body=install_request)
                        except HTTPError as error:
                            if error.code in (404, 409, 422):
                                detail = http_error_detail(error)
                                print((detail if isinstance(detail, str) else '无法导入 Skill。').translate(_TERMINAL_CONTROLS))
                            else:
                                print('导入结果未确认，请先用 /skills 核对。')
                            draft = prompt
                            continue
                        except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                            print('导入结果未确认，请先用 /skills 核对。')
                            draft = prompt
                            continue
                        choice = {'scope': 'installed', 'version': installed['version']}
                    if not skill_worktree_available():
                        print_error('原工作树目录不可用，无法提交该会话的 Skill 任务。')
                        draft = prompt
                        continue
                    body = {'prompt': skill_prompt, 'skill_scope': choice.get('scope', alias),
                            'skill_version': choice['version'], **references}
                    if not args and not export:
                        body['skill_no_arguments'] = True
                    if task_id is not None:
                        body['previous_task_id'] = task_id
                    elif model_alias:
                        body['model_alias'] = model_alias
                    if active_project:
                        body['project_key'] = active_project
                    if pending_session_name:
                        body['session_name'] = pending_session_name
                    try:
                        if not office_request and workspace_chat and task_id is None and (link := call_api('/daily-chat/work-link').get('work_link')):
                            body['work_link'] = link
                        submitted = call_api('/runtime/tasks', method='POST', body=body)
                        task_id = submitted['task_id']
                        if submitted.get('global_rules_updated'):
                            print('全局工作规则已更新')
                        pending_session_name = None
                    except HTTPError as error:
                        if error.code in (404, 409, 422):
                            detail = http_error_detail(error)
                            print((detail if isinstance(detail, str) else '无法提交 Skill 任务。').translate(_TERMINAL_CONTROLS))
                        else:
                            print_error(f'提交结果未确认（HTTP {error.code}）。草稿已保留，请先用 /resume 核对会话记录。')
                        draft = prompt
                        continue
                    except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                        print_error('提交结果未确认。草稿已保留，请先用 /resume 核对会话记录。')
                        draft = prompt
                        continue
                    opened_history = False
                    break
                inbox_paths = ()
                if inbox_next_page and prompt in {'下一页', '还有吗', '还有吗？', '看看下一页'} and menu and menu[0] == task_id and menu[1] > monotonic():
                    command, args = '/inbox', ['next']
                inbox_lookup = command == '/inbox'
                explicit_inbox = inbox_dialogue.lookup(prompt)
                chosen_rows = None
                if unified_inbox and menu and not input_images and menu[0] == task_id and menu[1] > monotonic():
                    rows, original = menu[2:]
                    picked = inbox_dialogue.choices(prompt)
                    if picked:
                        positions, instruction = picked
                        if any(not 0 <= pos < len(rows) for pos in positions):
                            inbox_menu = menu
                            print(f'请在 1 到 {len(rows)} 之间选一份，或说“算了”。')
                            continue
                        chosen_rows = [rows[pos] for pos in positions]
                        prompt = instruction or original or '看看结果'
                        if len(positions) > 1 and inbox_dialogue.action(prompt) in {'work', 'hold'}:
                            prompt = '这几份一起' + prompt.removeprefix('一起')
                    elif inbox_dialogue.followup(prompt):
                        chosen_rows = rows
                    elif prompt in {'取消', '算了', '不用了'}:
                        print('已收起选择，文件仍在收件箱。')
                        continue
                if chosen_rows:
                    explicit_inbox = True
                local_references = _REFERENCE.findall(prompt)
                input_text = inbox_input_text(_REFERENCE.sub(' ', prompt))
                names_mentioned = has_inbox_filename(input_text)
                receipt_date = next((match for match in _INBOX_RECEIPT_DATE.finditer(input_text) if match[1]), None)
                explicit_inbox = explicit_inbox or receipt_date is not None
                comparing = bool(re.search(r'对比|比较|比对|比一比|比一下|看看.{0,6}差别', input_text))
                pending_reply = bool(chosen_rows or (task is None and just_received and inbox_question and not input_images
                                      and inbox_dialogue.followup(prompt)))
                can_find_inbox = not command.startswith('/') or command == '/work'
                # A filename on its own belongs to the project when working in a task.
                filename_lookup = task is None and names_mentioned and not _REFERENCE.search(prompt)
                if unified_inbox and (inbox_lookup or (can_find_inbox and (explicit_inbox or pending_reply or filename_lookup))):
                    next_page = inbox_lookup and args == ['next']
                    if next_page and inbox_next_page is None:
                        print('当前没有更多 Inbox 材料。')
                        continue
                    filters = {}
                    date_label = receipt_date[1] if receipt_date else ''
                    if not inbox_lookup and not pending_reply:
                        if names_mentioned:
                            # “上周周报.md”中的“上周”是文件名。只使用明确的收件日期。
                            filters = inbox_dialogue.filters(date_label)
                            source = re.search(r'(微信|电脑)(?:上|里|发|传|投放|端|放进)', prompt)
                            if source:
                                filters['source'] = source[1]
                            if receipt_date:
                                input_text = input_text[:receipt_date.start()] + ' ' + input_text[receipt_date.end():]
                        else:
                            filters = inbox_dialogue.filters(prompt)
                    search = '' if inbox_lookup else prompt
                    if next_page:
                        filters, search = inbox_next_page
                    elif inbox_lookup and args:
                        filters['query'] = args[0]
                    mentioned = []
                    try:
                        following = None
                        if pending_reply and inbox_dialogue.action(prompt) == 'history':
                            # 列表后的编号指向展示时的材料，处理状态则以两端共享的最新记录为准。
                            ids = [row['id'] for row in (chosen_rows or inbox_question)]
                            fresh = {}
                            remaining = set(ids)
                            while remaining:
                                endpoint = '/runtime/inbox?' + urlencode({'before': max(remaining) + 1})
                                batch = call_api(endpoint)
                                fresh.update((row['id'], row) for row in batch if row['id'] in ids)
                                remaining.difference_update(fresh)
                                if len(batch) < 100 or any(number >= batch[-1]['id'] for number in remaining):
                                    break
                            if len(fresh) != len(ids):
                                print('文件列表已变化，请说“看看收件箱”重新选择。')
                                continue
                            items = [fresh[number] for number in ids]
                        elif pending_reply:
                            items = list(chosen_rows or inbox_question)
                            if not chosen_rows:
                                active = {row['id'] for row in call_api('/runtime/inbox')
                                          if inbox_dialogue.pending_material(row)}
                                if any(row['id'] not in active for row in items):
                                    print('待处理文件已变化，请说“看看收件箱”重新选择。')
                                    inbox_question.clear()
                                    continue
                        elif names_mentioned and not inbox_lookup:
                            mentioned = call_api('/runtime/inbox/mentions', method='POST', body={'text': input_text, **filters})
                            items = [item for entry in mentioned for item in entry['items']]
                        else:
                            items = []
                            page = filters
                            while True:
                                endpoint = '/runtime/inbox' + ('?' + urlencode(page) if page else '')
                                batch = call_api(endpoint)
                                items.extend(inbox_dialogue.narrow(search, batch) if search else batch)
                                if len(items) > 100:
                                    items = items[:100]
                                    following = (filters | {'before': items[-1]['id']}, search)
                                    break
                                if len(batch) < 100 or batch[-1]['id'] == page.get('before'):
                                    break
                                page = filters | {'before': batch[-1]['id']}
                    except (*_LOOKUP_ERRORS, HTTPError):
                        if inbox_lookup or explicit_inbox or pending_reply:
                            print_error('暂时无法查看 Inbox，原输入已保留。')
                            draft = submitted_draft
                            continue
                        items = []
                    explicit_files = bool(mentioned and (items or explicit_inbox))
                    if explicit_files:
                        missing = [entry['name'] for entry in mentioned if not entry['items']]
                        if missing:
                            names = '、'.join(missing).translate(_TERMINAL_CONTROLS)
                            if 'start' in filters:
                                print(f'{date_label}没有收到 {names}。想查其他日期，请再告诉我。')
                            else:
                                print(f'还缺 {names}。请告诉我文件在哪，或放进 Inbox 后重试。')
                            continue
                    if (comparing and (explicit_inbox or explicit_files) and len(mentioned or items) + len(local_references) < 2
                            and inbox_dialogue.action(prompt) == 'work'):
                        print('请指出要对比的两份材料。')
                        continue
                    if not items and (inbox_lookup or explicit_inbox):
                        inbox_next_page = None
                        print('没找到符合条件的文件。可以说“看看收件箱”，或告诉我文件名、日期和来源。')
                        continue
                    if items:
                        intent = 'show' if inbox_lookup else inbox_dialogue.action(prompt)
                        multiple = bool(re.search(r'全部|这几份|这几个|一起|都(?:用|处理|整理|总结|分析|留|先)|合并', prompt))
                        if comparing and len(items) == 2:
                            multiple = True
                        if intent == 'hold' and pending_reply and not chosen_rows:
                            multiple = True
                        ambiguous = len(items) > 1 and not multiple and not explicit_files
                        if intent in {'show', 'history'} or ambiguous:
                            inbox_next_page = following or None
                            inbox_menu = (task_id, monotonic() + 300, items, prompt if intent in {'work', 'hold'} else '')
                            if ambiguous and intent in {'work', 'hold'}:
                                print('找到几份可能的材料，你指哪一份？')
                            for index, item in enumerate(items, 1):
                                stamp = item['received_at'][:16].replace('T', ' ')
                                print(f"{index}. {item['name']} · {item['source']} · {stamp}\n   {item['path']}"
                                      .translate(_TERMINAL_CONTROLS))
                                if not item['tasks']:
                                    print('  已留存，随时可以继续处理。' if item.get('deferred') else '  已收到，还未交办。')
                                for linked in item['tasks']:
                                    files = '\n'.join(linked['files'])
                                    state = _TASK_LABELS.get(linked['status'], linked['status'])
                                    title = linked.get('session_name') or (linked.get('goal') or '').split('\n', 1)[0][:48]
                                    handled = linked.get('handled_at')
                                    if handled:
                                        local_time = datetime.fromisoformat(handled).astimezone()
                                        title = f'{title} · 最近交办 {local_time:%Y-%m-%d %H:%M}'
                                    print(f"  任务 #{linked['task_id']} · {state} · {title}（/tasks {linked['task_id']}）\n{files}"
                                          .translate(_TERMINAL_CONTROLS))
                            if inbox_next_page:
                                print('还有更多文件，可以说“下一页”。')
                            if len(items) == 1 and (items[0].get('upload_request') or intent == 'history' and items[0]['tasks']):
                                continue
                            if len(items) == 1:
                                print('想怎么处理？可以说“总结一下”“提取重点”或“先留着”。')
                            else:
                                print('可以直接说“第二个”“第一份，帮我总结一下”或“这几份先留着”。')
                            continue
                        if multiple and following:
                            print('匹配文件超过一页，请加上日期或来源，缩小范围后再交办。')
                            continue
                        if explicit_files:
                            selected_items = {}
                            groups = [entry['items'] for entry in mentioned]
                            cancelled = False
                            for options in groups:
                                if len(options) == 1:
                                    chosen = options[0]
                                else:
                                    labels = [f"{Path(item['path']).name} · {item['source']} · {item['received_at'][:16]}"
                                              .translate(_TERMINAL_CONTROLS) for item in options]
                                    selected = permission_menu('选择 Inbox 材料', labels)
                                    if selected is None:
                                        draft = submitted_draft
                                        cancelled = True
                                        break
                                    chosen = options[selected]
                                selected_items[chosen['id']] = chosen
                            if cancelled:
                                continue
                            if comparing and len(selected_items) + len(local_references) < 2:
                                print('请选择不同的材料。')
                                continue
                            items = list(selected_items.values())
                        if intent == 'hold':
                            try:
                                call_api('/runtime/inbox/defer', method='POST', body={'ids': [item['id'] for item in items]})
                            except (*_LOOKUP_ERRORS, HTTPError):
                                print_error('暂时无法收起 Inbox 提醒。')
                            else:
                                inbox_question[:] = [item for item in inbox_question if item not in items]
                                print('已保留原件，之后说“看看收件箱”就能找到。')
                            continue
                        inbox_paths = tuple(item['path'] for item in items)
                        if len(inbox_paths) > 16:
                            print('请缩小材料范围，每次最多交办 16 份。')
                            draft = submitted_draft
                            continue
                user_input = prompt
                new_project = None
                start_new = False
                include_git = False
                work_route = None
                continued_project = None
                if workspace_chat and command == '/work':
                    target = _WORK_TARGET.fullmatch(args[0]) if args else None
                    if target is None:
                        print(_COMMANDS['/work'])
                        continue
                    quoted, plain, prompt = target.groups()
                    new_project = quoted or plain
                    start_new = True
                elif (workspace_chat and task is None and (not command.startswith('/') or '/' in command[1:])
                      and not any(Path(q or f).suffix.lower() in documents.FORMATS for q, f in local_references)
                      and (not inbox_paths or re.search(r'(?<![\w/])(?:~?/|\.\.?/)[^\s，。]+|项目|当前目录', prompt))):
                    try:
                        body = {'prompt': prompt, 'workspace_routing': True}
                        if draft_base:
                            body['draft_base'] = draft_base
                        if answer_to is not None:
                            body['answer_to'] = answer_to
                        if input_images:
                            body['images'] = [{'path': str(path)} for path in input_images]
                        if model_alias:
                            body['model_alias'] = model_alias
                        if queued_prompt:
                            draft = previous_draft
                        result, duration = request_daily_reply(body, queue=daily_queue)
                        if question := result.get('work_question'):
                            works = question['works']
                            choices = [(row['title'].translate(_TERMINAL_CONTROLS), row['state'] +
                                        (' · 推荐' if row['number'] == question['suggested'] else '')) for row in works]
                            title = '这几件事想先做哪一件？' if question.get('batch') else '你说的是哪件事？'
                            if styled_chat:
                                answer = composer.ask_question(title, choices)
                            else:
                                print(title)
                                for number, (name, detail) in enumerate(choices, 1):
                                    print(f'{number}. {name} · {detail}')
                                value = input('输入编号，可在后面补充要求；也可以直接输入新的要求，回车取消 › ').strip()
                                match = re.fullmatch(r'([1-9]\d{0,3})(?:\s+(.+))?', value)
                                answer = (len(works), value) if value else None
                                if match and int(match[1]) <= len(works):
                                    answer = int(match[1]) - 1, match[2] or ''
                            if not answer or answer[0] > len(works) or (answer[0] == len(works) and not answer[1]):
                                draft = merge_drafts(submitted_draft, *daily_queue, draft)
                                daily_queue.clear()
                                print('没有切换工作，已保留原话。')
                                continue
                            index, note = answer
                            if index == len(works):
                                # A replacement follows the ordinary input path, including any further clarification.
                                routed_input, routed_images = note, input_images
                                continue
                            field = 'batch_selection' if question.get('batch') else 'work_selection'
                            body[field] = {'stamp': question['stamp'], 'number': works[index]['number'], 'note': note}
                            if question.get('batch') and index < len(works)-1:
                                prompt = user_input = works[index]['title']
                            if note:
                                prompt = user_input = prompt + '\n补充要求：' + note
                            result, duration = request_daily_reply(body, queue=daily_queue)
                        if changes := result.get('work_changes'):
                            notice = '  ·  '.join(f"{row['title']}（{row['state']}）" for row in changes)
                            print(notice.translate(_TERMINAL_CONTROLS))
                        daily_title, daily_title_loaded = result.get('session_title'), True
                        last_daily_reply = {
                            'status': 'daily_reply', 'usage': result.get('usage'),
                            'model_selection': {'alias': result.get('model_alias'),
                                                'context_window': result.get('context_window')},
                        }
                        work_route = result.get('work_route')
                        if work_route is None and not inbox_paths:
                            reply = next((msg for msg in result['messages'] if msg['id'] == result['message_id']), None)
                            if reply is not None:
                                display_message(reply['content'])
                                scope = tuple(result.get('long_work', ()))
                                if scope and scope not in suggested_handoffs:
                                    suggested_handoffs.add(scope)
                                    print('这件事已经聊了不少。可以继续聊，或说“换个新会话继续”，已有要求和稿件会跟过去。')
                                if duration is not None:
                                    composer.turn_duration(format_turn_duration(duration))
                                daily_question_id = offer_question(reply['content'], daily_queue, reply['id'])
                    except HTTPError as error:
                        daily_title_loaded = False
                        print_error(str(http_error_detail(error)).translate(_TERMINAL_CONTROLS))
                        restricted = draft_base and (error.headers or {}).get('X-Outpost-Error') == 'draft-memory-restricted'
                        draft = merge_drafts(None if restricted and not input_images else submitted_draft, *daily_queue, draft)
                        daily_queue.clear()
                    except _LOOKUP_ERRORS:
                        daily_title_loaded = False
                        print_error('未收到回复结果。可用 /resume 核对聊天记录。')
                        draft = merge_drafts(submitted_draft, *daily_queue, draft)
                        daily_queue.clear()
                    if work_route is None and not inbox_paths:
                        task_id, opened_history = None, False
                        break
                    if work_route is not None:
                        action, target = work_route['action'], work_route['target']
                        # Older routing prompts can return a web link as a project target.
                        web_task = action == 'web' or (action in {'project', 'resume'} and _WEB_SCHEME.match(target))
                        mentioned = target and re.search(r'(?<![a-zA-Z0-9_./~+-])' + re.escape(target)
                                                         + r'(?![a-zA-Z0-9_./~+-])', prompt)
                        if web_task:
                            try:
                                validate_public_url(target)
                            except ValueError:
                                mentioned = False
                            if not mentioned:
                                print_error('请在消息里附上要读取的公开网页链接。原输入已保留。')
                                draft = submitted_draft
                                continue
                        elif action == 'current' or mentioned:
                            new_project = '当前目录' if action == 'current' else target
                            start_new = True
                        else:
                            print('请告诉我目标项目的路径或已登记短名。')
                            continue
                if workspace_chat and command == '/git':
                    if not args or not _REFERENCE.search(args[0]):
                        print(_COMMANDS['/git'])
                        continue
                    include_git = True
                    if task is None:
                        new_project, start_new = '当前目录', True
                    prompt = '请根据选定范围报告已提交进展、本地已暂存和未暂存改动，以及未跟踪文件。\n' + args[0]
                elif (workspace_chat and task is not None
                      and re.search(r'(?:查看|看看|核对|检查).*(?:未提交|Git 差异|本地改动)', prompt)):
                    if not _REFERENCE.search(prompt):
                        print('请用 @文件或 @目录 指定要查看的 Git 范围。')
                        continue
                    include_git = True
                elif command == '/revise':
                    if task is None or not task.get('artifacts') or not args:
                        print('请先生成产物，再用 /revise <修改意见> 提交反馈。')
                        continue
                    prompt = '请按这次反馈修订当前产物并给出完整版本：\n' + args[0]
                elif command.startswith('/') and '/' not in command[1:] and not start_new:
                    print('命令或参数无效。输入 /help 查看可用命令。')
                    continue
                submitting_followup = False
                try:
                    if task is not None and not start_new:
                        if task['status'] not in {'completed', 'interrupted', 'context_limit'} and not task.get('session_deleted_at'):
                            try:
                                task = call_api(path)
                            except HTTPError as error:
                                if error.code != 404:
                                    raise
                                task = task | {'session_deleted_at': True}
                        if options := _followup_options(task):
                            reason, action = options
                            queueable = not inbox_paths and not input_images and not _REFERENCE.search(prompt)
                            choices = ['在新对话中发送这条消息', '暂存并留在原会话']
                            if action == 'materials' and not queueable:
                                action = None
                            if action:
                                label = _FOLLOWUP_ACTIONS[action]
                                if not queueable and action in {'queue', 'resume'}:
                                    label = label.split('，')[0] + '并保留引用草稿'
                                choices.insert(0, label)
                            selection = permission_menu(reason, choices, selected=len(choices) - 1)
                            draft = merge_drafts(user_input, previous_draft) if queued_prompt else submitted_draft
                            if selection is None or selection == len(choices) - 1:
                                continue
                            if selection == len(choices) - 2:
                                if workspace_chat:
                                    call_api('/daily-chat/session', method='PUT', body={'action': 'new'})
                                    last_daily_reply = None
                                    daily_title, daily_title_loaded = None, True
                                task_id, opened_history, pending_session_name = None, False, None
                                model_alias, footer_models = None, None
                                routed_input, routed_images = prompt, input_images
                                draft = previous_draft if queued_prompt else ''
                                print('已打开新对话并转交这条消息。')
                                break
                            if action in {'approve', 'authorize', 'resolve'}:
                                routed_input = '/' + action
                                if action == 'authorize':
                                    tool = task['pending_initial_authorization']['tool']
                                    if tool in {'web_fetch', 'bash'}:
                                        routed_input += ' ' + tool
                                continue
                            if action == 'resume':
                                if task.get('recovery_required'):
                                    call_api(f'{path}/recover', method='POST')
                                if task['status'] == 'paused':
                                    call_api(f'{path}/resume', method='POST')
                            if action in {'resume', 'queue'}:
                                if action == 'queue' and task.get('shared_inputs') and queueable:
                                    draft = manage_queue(path, task_id, '/queue add ' + prompt)
                                    opened_history = False
                                    break
                                # Re-enter the running composer with the original input already queued.
                                if queueable:
                                    draft = previous_draft if queued_prompt else ''
                                    queue.appendleft(prompt)
                                    detached_inputs[task_id] = (draft, queue, True)
                                opened_history = False
                                break
                            if action == 'write' and not submit_output_continuation(path, prompt):
                                continue
                            if action == 'materials':
                                call_api(f'{path}/followup', method='POST',
                                         body={'prompt': prompt, 'existing_material_only': True})
                            composer.history.append(user_input)
                            draft = previous_draft if queued_prompt else ''
                            opened_history = False
                            break
                    bound = task.get('project_directory') if task and not start_new else None
                    background_handoff = False
                    if start_new:
                        project_query = {'project_path': new_project}
                        if work_route and work_route.get('progress'):
                            project_query['progress_only'] = 'true'
                        target = call_api('/runtime/project-sessions?' + urlencode(project_query))
                        bound = target['directory']
                        if work_route is not None and work_route['action'] != 'current':
                            current = call_api('/runtime/project-sessions?' + urlencode({'project_path': '当前目录'}))
                            background_handoff = bound != current['directory']
                        if work_route is not None and work_route['action'] == 'resume':
                            sessions = target['sessions']
                            if not sessions:
                                print('此项目还没有可续办的会话。原输入已保留。')
                                draft = submitted_draft
                                continue
                            selected = sessions[0] if len(sessions) == 1 else choose_project_session(bound, sessions)
                            if selected is None:
                                draft = submitted_draft
                                continue
                            continued_project = call_api(f"/runtime/tasks/{selected['task_id']}")
                            if options := _followup_options(continued_project):
                                reason, _ = options
                                draft = submitted_draft
                                if not continued_project.get('session_deleted_at') and permission_menu(
                                        reason, ['打开项目会话并带上这条消息', '留在主会话'], selected=1) == 0:
                                    task_id, opened_history = continued_project['id'], True
                                    resumed_task = continued_project
                                    break
                                if continued_project.get('session_deleted_at'):
                                    print_error('目标会话已删除，原输入已保留。')
                                continue
                    directory_trust = None
                    if bound is not None and workspace_chat:
                        directory_trust = confirm_directory_trust(bound)
                        if directory_trust is None:
                            print('已取消交办，原输入已保留。')
                            draft = submitted_draft
                            continue
                    references = confirm_references(prompt, continued_project if start_new else task,
                                                    model_alias, project_root=bound, trusted=bool(directory_trust), inbox_paths=inbox_paths, allow_upload=not include_git)
                    if references is None:
                        draft = submitted_draft
                        continue
                    body = {'prompt': prompt} | references
                    if workspace_chat and task is None and not background_handoff:
                        link = result.get('work_link') if work_route else call_api('/daily-chat/work-link').get('work_link')
                        if link:
                            body['work_link'] = link
                    if input_images:
                        body['images'] = [{'path': str(path)} for path in input_images]
                    if directory_trust:
                        body['directory_trust'] = directory_trust
                        if (review_revision and directory_trust == 'saved' and not work_route and not inbox_paths
                                and (command == '/work' or task and not command.startswith('/'))):
                            body['approval_review'] = review_revision
                    if include_git:
                        body['include_git'] = True
                    if continued_project is not None:
                        number = continued_project['id']
                        if not directory_trust:
                            body.update(confirm_project_rules(task_id=number))
                        submitted = call_api(f'/runtime/tasks/{number}/followup', method='POST', body=body)
                        if not background_handoff:
                            task_id = number
                    elif task is None or start_new:
                        if model_alias:
                            body['model_alias'] = model_alias
                        if start_new:
                            body['project_path'] = bound
                            if not directory_trust:
                                body.update(confirm_project_rules(project_path=bound))
                            if work_route and work_route.get('progress'):
                                body['project_progress'] = True
                        elif session_project:
                            body['project_key'] = session_project
                        if pending_session_name and not background_handoff:
                            body['session_name'] = pending_session_name
                        submitted = call_api('/runtime/tasks', method='POST', body=body)
                        if not background_handoff:
                            task_id = submitted['task_id']
                            if start_new and not styled_chat:
                                print(f'开始：{prompt.splitlines()[0][:100]}'.translate(_TERMINAL_CONTROLS), flush=True)
                        if submitted.get('global_rules_updated'):
                            print('全局工作规则已更新')
                        if not background_handoff:
                            pending_session_name = None
                    else:
                        if task.get('project_directory') and not directory_trust:
                            body.update(confirm_project_rules(task_id=task_id))
                        submitting_followup = True
                        submitted = call_api(f'{path}/followup', method='POST', body=body)
                        submitting_followup = False
                        if submitted and submitted.get('global_rules_updated'):
                            print('全局工作规则已更新')
                        next_skill_check = 0.0
                        composer.history.append(user_input.translate(_TERMINAL_CONTROLS))
                    if submitted and inbox_paths:
                        inbox_question[:] = [item for item in inbox_question if item['path'] not in inbox_paths]
                    if submitted and submitted.get('project_rules_updated'):
                        print('项目工作规则已加载或更新。')
                    if background_handoff:
                        number = submitted['task_id']
                        watched_tasks.add(number)
                        delegated_tasks.add(number)
                        print(f'已交办后台任务 #{number} · {bound}'.translate(_TERMINAL_CONTROLS), flush=True)
                        try:
                            query = urlencode({'work_route_reply_id': result['message_id']})
                            receipt = call_api(f'/runtime/tasks/{number}/detach?{query}', method='POST')
                            if receipt.get('receipt_saved') is False:
                                print_error(f'交办回执未保存。用 /tasks {number} 查看任务。')
                        except (*_LOOKUP_ERRORS, HTTPError):
                            print_error(f'后台回执未确认。用 /tasks {number} 查看任务。')
                        continue
                    if work_route is not None and daily_queue:
                        detached_inputs[task_id] = (draft, daily_queue, True)
                        daily_queue = deque()
                    elif queue and not start_new:
                        detached_inputs[task_id] = (previous_draft if queued_prompt else draft, queue, True)
                except HTTPError as error:
                    if error.code in (404, 409, 422):
                        detail = http_error_detail(error)
                        if submitting_followup and error.code in (404, 409):
                            # Only a confirmed rejection can be routed again. Lost replies stay as drafts.
                            try:
                                current = call_api(path)
                            except HTTPError as lookup_error:
                                current = task | {'session_deleted_at': True} if lookup_error.code == 404 else None
                            except _LOOKUP_ERRORS:
                                current = None
                            if current is not None and _followup_options(current):
                                task = current
                                routed_input, routed_images = user_input, input_images
                                draft = previous_draft
                                continue
                        message = detail.get('message') if isinstance(detail, dict) else detail
                        print_error((message if isinstance(message, str) else '无法提交消息。输入已保留。')
                                    .translate(_TERMINAL_CONTROLS))
                    else:
                        print_error(f'提交结果未确认（HTTP {error.code}）。草稿已保留，请先用 /resume 核对会话记录。')
                    draft = merge_drafts(user_input, previous_draft) if queued_prompt else submitted_draft
                    continue
                except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError):
                    print_error('提交结果未确认。草稿已保留，请先用 /resume 核对会话记录。')
                    draft = merge_drafts(user_input, previous_draft) if queued_prompt else submitted_draft
                    continue
                if queued_prompt:
                    draft = previous_draft
                opened_history = False
                break
    except (EOFError, KeyboardInterrupt):
        print()


def runtime_chat(call_api, task_id=None, *, project_key=None, model_alias=None, service_options=(),
                 directory_project=None, resume=None, continue_latest=False, fork_session=False, session_name=None,
                 output_root=None, workspace_chat=False, unified_inbox=False):
    """在交互式终端进入独立工作区；非 TTY 保持可脚本化的普通输出。"""
    screen = Composer()
    interactive = (
        os.environ.get('TERM') != 'dumb'
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and screen.available
        and not os.environ.get('OUTPOST_CLI_FULLSCREEN')
    )
    if not interactive:
        return _runtime_chat_impl(
            call_api, task_id, project_key=project_key, model_alias=model_alias, service_options=service_options,
            directory_project=directory_project, resume=resume, continue_latest=continue_latest,
            fork_session=fork_session, session_name=session_name, output_root=output_root,
            workspace_chat=workspace_chat, unified_inbox=unified_inbox,
        )
    previous = os.environ.get('OUTPOST_CLI_FULLSCREEN')
    os.environ['OUTPOST_CLI_FULLSCREEN'] = '1'
    try:
        with screen.alternate_screen():
            return _runtime_chat_impl(
                call_api, task_id, project_key=project_key, model_alias=model_alias, service_options=service_options,
                directory_project=directory_project, resume=resume, continue_latest=continue_latest,
                fork_session=fork_session, session_name=session_name, output_root=output_root,
                workspace_chat=workspace_chat, unified_inbox=unified_inbox,
            )
    finally:
        if previous is None:
            os.environ.pop('OUTPOST_CLI_FULLSCREEN', None)
        else:
            os.environ['OUTPOST_CLI_FULLSCREEN'] = previous
