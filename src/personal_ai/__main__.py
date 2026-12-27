import argparse
import json
import os
from datetime import date
from http.client import IncompleteRead
from pathlib import Path
from secrets import token_urlsafe
from shlex import join as shell_join
import socket
import sqlite3
import sys
from urllib import error as url_error, parse, request

import uvicorn

from .interfaces.http.api import create_app
from .artifacts import (
    EvaluationReportExportError, export_evaluation, export_evaluation_report, export_runtime_artifact, export_skill_publication, export_skill_revision, export_ticket,
)
from .adapters.desktop import DesktopNotifications
from .adapters.pi.profiles import ModelCatalog
from .adapters.pi.model_discovery import discover_default
from .observability.diagnostics import backup, clear_runtime_history_index, doctor, restore
from .adapters.pi.runner import PI_CALL_TIMEOUT, PiRunner
from .application.repair_service import SKILL_REPAIR_MAX_ROUNDS
from .application.runtime_service import normalize_session_name
from .persistence.database import StateConflict
from .interfaces.cli import format_runtime_status, http_error_detail
from .config import settings as deployment_settings
from .interfaces.cli.chat import runtime_chat


def read_evaluation_json(path: Path, label: str):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                sys.exit(f'{label} {path} 的 JSON 字段重复，请检查 {key!r}。')
            result[key] = value
        return result

    try:
        return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_fields)
    except (OSError, UnicodeError) as failure:
        sys.exit(f'无法读取{label} {path}。请检查路径和 UTF-8 编码。{failure}')
    except json.JSONDecodeError as failure:
        sys.exit(f'{label} {path} 的 JSON 格式有误，请检查第 {failure.lineno} 行、第 {failure.colno} 列。')


def main(argv=None):
    # 正式产品的最小配置：只有 API_KEY 时默认使用 DeepSeek；
    # 显式配置其他供应商时不覆盖用户选择。
    if os.environ.get('API_KEY', '').strip() and not any(
            os.environ.get(name, '').strip()
            for name in ('DEEPSEEK_API_KEY', 'RELAY_API_KEY', 'RELAY_MESSAGES_API_KEY',
                         'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'KIMI_API_KEY', 'QWEN_API_KEY')):
        os.environ['DEEPSEEK_API_KEY'] = os.environ['API_KEY'].strip()
    deployment = deployment_settings()
    parser = argparse.ArgumentParser(prog='personal-ai')
    parser.add_argument('--state', type=Path, default=Path(deployment.state_dir).expanduser())
    parser.add_argument('--port', type=int, default=deployment.port)
    parser.add_argument('--source', choices=('research', 'weekly'), default='research')
    sub = parser.add_subparsers(dest='command', required=True)
    serve = sub.add_parser('serve')
    serve.add_argument('--inbox', type=Path, required=True)
    serve.add_argument('--weekly-inbox', type=Path)
    serve.add_argument('--quiet-desktop', action='store_true', help='关闭本地桌面通知')
    serve.add_argument('--launcher-fds', type=int, nargs=2, help=argparse.SUPPRESS)
    serve.add_argument('--work-rules-root', type=Path, help=argparse.SUPPRESS)
    serve.add_argument('--skill-install-root', type=Path, help='共享外部 Skill 安装目录')
    serve.add_argument('--persona-file', type=Path, help='当前全局人格 JSON 的路径，默认在状态目录内')
    serve.add_argument('--launch-directory', type=Path, help=argparse.SUPPRESS)
    serve.add_argument('--mcp-config', type=Path, help='受控 MCP Server 配置 JSON')
    serve.add_argument('--provider')
    serve.add_argument('--model')
    serve.add_argument('--key-env', help='Name of the one credential variable to pass to Pi')
    serve.add_argument('--model-config', type=Path, help='使用指定 JSON 模型目录，覆盖环境变量配置')
    diagnosis = sub.add_parser('doctor')
    diagnosis.add_argument('--ticket', type=int)
    diagnosis.add_argument('--evaluation', type=int)
    diagnosis.add_argument('--migration', action='store_true', help='输出 SQLite 到 PostgreSQL 的结构契约')
    sub.add_parser('backup').add_argument('destination', type=Path)
    sub.add_parser('restore').add_argument('backup_directory', type=Path, metavar='BACKUP')
    clear_index = sub.add_parser('clear-runtime-index', help='只清理派生 Runtime 历史索引，不删除原始历史')
    clear_index.add_argument('--confirm', choices=('DERIVED_INDEX',))
    clear_index.add_argument('--dry-run', action='store_true', help='只显示匹配数量，不清理索引')
    clear_index.add_argument('--before', help='仅清理建立时间早于此边界的索引，须为带时区的 ISO 8601 时间')
    clear_index.add_argument('--observation-scope')
    clear_index.add_argument('--project-digest')
    clear_index.add_argument('--reason', default='manual')
    for name in ('scan', 'inbox', 'list', 'attention', 'observe', 'pause', 'revoke'):
        sub.add_parser(name)
    memories_command = sub.add_parser('memories')
    memories_command.add_argument('--query', default='')
    memories_command.add_argument('--kind', choices=('user', 'feedback', 'project', 'reference',
                                                        'preference', 'project_fact', 'temporary_constraint'))
    memories_command.add_argument('--status', choices=('candidate', 'confirmed', 'disabled', 'deleted'))
    memories_command.add_argument('--scope')
    main_conversation = sub.add_parser('main-conversation', help='查看主会话或发送回复')
    main_conversation.add_argument('message_id', nargs='?', type=int)
    main_conversation.add_argument('--reply', help='发送主会话回复')
    proactive_chat = sub.add_parser('proactive-chat', help='设置空闲主动聊天')
    proactive_chat.add_argument('action', choices=('status', 'enable', 'disable', 'pause', 'resume'), default='status', nargs='?')
    proactive_chat.add_argument('--daily-limit', type=int)
    proactive_chat.add_argument('--awake-start')
    proactive_chat.add_argument('--awake-end')
    proactive_chat.add_argument('--sleep-limit', type=int)
    proactive_chat.add_argument('--min-idle-minutes', type=int)
    proactive_chat.add_argument('--jitter-minutes', type=int)
    proactive_chat.add_argument('--max-unanswered', type=int)
    sub.add_parser('discovery-sources', help='查看空闲发现来源')
    discovery_watch = sub.add_parser('discovery-watch', help='为一个项目设置来源，省略路径则关闭观察')
    discovery_watch.add_argument('project')
    discovery_watch.add_argument('path', nargs='?', type=Path)
    discovery_watch.add_argument('--template', choices=('research', 'weekly'), help='来源默认任务模板')
    sub.add_parser('discovery-show', help='查看空闲发现建议').add_argument('id', type=int)
    discovery_decision = sub.add_parser('discovery-decide', help='接受或忽略建议')
    discovery_decision.add_argument('id', type=int)
    discovery_decision.add_argument('decision', choices=('accept', 'ignore'))
    discovery_decision.add_argument('--allow-model-read', action='store_true', help='授权所选模型读取固定材料快照')
    replacement = sub.add_parser('replace')
    replacement.add_argument('id', type=int)
    replacement.add_argument('replacement_id', type=int)
    model_budget = sub.add_parser('model-budget', help='查询或设置每日自动模型调用总上限，不开启自动接单或清零用量')
    model_budget.add_argument('--daily-model-limit', type=int, help='共享每日总上限，须为正整数')
    enable = sub.add_parser('enable')
    consent = enable.add_mutually_exclusive_group(required=True)
    consent.add_argument('--trusted-public-or-synthetic', action='store_true')
    consent.add_argument('--reviewed-and-authorized', action='store_true')
    enable.add_argument('--daily-model-limit', type=int, help='所有来源后台模型调用共享的每日次数上限')
    enable.add_argument('--model-only', action='store_true', help='仅授权当前模型处理该来源，不开启自动收件；提炼仍需项目授权')
    learn = sub.add_parser('learn')
    learn.add_argument('id', type=int)
    learn.add_argument('--allow-feedback-sharing', action='store_true', required=True)
    share_memory = sub.add_parser('share-memory')
    share_memory.add_argument('setting', choices=('on', 'off'))
    daily_memory = sub.add_parser('main-conversation-memory', help='授权当前聊天模型使用全局个人记忆，默认关闭')
    daily_memory.add_argument('setting', choices=('on', 'off', 'preferences', 'selected'),
                              help='preferences 查看可共享偏好和模型标识；selected 两个角色仅共享所选版本；on 授权总会话使用全部全局个人记忆；off 全部撤回')
    daily_memory.add_argument('--companion-id', type=int, action='append', help='主动聊天允许的偏好版本编号，可重复指定')
    daily_memory.add_argument('--expected-identity', help='已核对的聊天模型标识，向主动聊天共享时必填')
    sub.add_parser('wiki').add_argument('query', nargs='?', default='')
    evaluate = sub.add_parser('evaluate')
    evaluate.add_argument('--cases', required=True, type=Path)
    evaluate.add_argument('--candidate', required=True, type=Path)
    evaluate.add_argument('--allow-public-evaluation', action='store_true', required=True)
    sub.add_parser('evaluations')
    sub.add_parser('evaluation').add_argument('id', type=int)
    sub.add_parser('cancel-evaluation').add_argument('id', type=int)
    retry_evaluation = sub.add_parser('retry-evaluation')
    retry_evaluation.add_argument('id', type=int)
    retry_evaluation.add_argument('--extra-calls', type=int, default=0, help='为暂停的评测追加模型派发次数')
    score = sub.add_parser('score-evaluation')
    score.add_argument('id', type=int)
    score.add_argument('case', type=int)
    score.add_argument('scores', type=Path)
    sub.add_parser('skills')
    sub.add_parser('skill-identities', help='查看所有 Skill 版本的身份分类及待核对来源')
    install = sub.add_parser('install-skill', help='原样导入本地 Skill，登记为待验版本')
    install.add_argument('directory', type=Path)
    install.add_argument('--personal', action='store_true', help='明确登记为自己创建的 Skill')
    install.add_argument('--alias', help='为同名 Skill 指定唯一调用别名')
    install.add_argument('--rules', type=Path, help='同时冻结个人 Skill 的验收规则文件')
    github_inspect = sub.add_parser('inspect-github-skill', help='扫描公开 GitHub 仓库的 Skill 候选')
    github_install = sub.add_parser('install-github-skill', help='安装公开 GitHub 仓库中的指定 Skill')
    for command in (github_inspect, github_install):
        command.add_argument('repository', help='GitHub 仓库根链接或 owner/repo')
        command.add_argument('--ref', default='HEAD', help='分支、标签或提交号')
    github_install.add_argument('skill', help='候选 Skill 名称或仓库内目录')
    github_install.add_argument('--alias', help='指定唯一调用别名')
    fork = sub.add_parser('fork-personal-skill', help='明确将外部版本复制为独立个人候选，不替换项目绑定')
    fork.add_argument('version')
    fork.add_argument('--alias', required=True, help='新个人 Skill 的唯一别名')
    for name in ('installed-skill-bindings', 'enable-installed-skill', 'disable-installed-skill', 'rollback-installed-skill'):
        command = sub.add_parser(name)
        command.add_argument('project_key')
        if name != 'installed-skill-bindings':
            command.add_argument('version')
        if name in ('enable-installed-skill', 'rollback-installed-skill'):
            command.add_argument('--expected-version')
    package_policy = sub.add_parser('installed-skill-auto-revision-policy', help='查询或设置个人 Skill 的项目低风险预授权，不发布')
    package_policy.add_argument('version')
    package_policy.add_argument('--project-key', required=True)
    package_policy.add_argument('--enabled', choices=('true', 'false'))
    package_policy.add_argument('--expected-revision', type=int)
    skill_rules = sub.add_parser('attach-skill-rules', help='为待验个人 Skill 冻结用户指定的验收规则')
    skill_rules.add_argument('version')
    skill_rules.add_argument('path', type=Path)
    confirm_skill = sub.add_parser('confirm-skill-trial', help='确认已接受产物对应的安装试用，不绑定项目或发布 RSI')
    confirm_skill.add_argument('version')
    confirm_skill.add_argument('--task-id', type=int, required=True)
    confirm_skill.add_argument('--artifact-id', type=int, required=True)
    confirm_skill.add_argument('--note', required=True, help='对预先通过标准的核对结论')
    confirm_skill.add_argument('--confirm', action='store_true', required=True)
    sub.add_parser('installed-skills', help='查看安装库中的版本和待验状态').add_argument('--include-removed', action='store_true')
    uninstall_skill = sub.add_parser('uninstall-skill', help='移出可用库，保留历史版本；有项目绑定时拒绝')
    uninstall_skill.add_argument('version')
    uninstall_skill.add_argument('--confirm', action='store_true', required=True)
    restore_skill = sub.add_parser('restore-installed-skill', help='校验快照并恢复卸载身份，不恢复项目绑定')
    restore_skill.add_argument('version')
    restore_skill.add_argument('--confirm', action='store_true', required=True)
    sub.add_parser('installed-skill', help='查看指定安装版本的来源和文件清单').add_argument('version')
    repair = sub.add_parser('repair', help='列出修复记录，或按编号查看详情')
    repair_lookup = repair.add_mutually_exclusive_group()
    repair_lookup.add_argument('id', type=int, nargs='?')
    repair_lookup.add_argument('--task-id', type=int, help='只列出指定 Runtime 任务的 Harness 修复记录')
    review_repair = sub.add_parser('repair-review-format', help='在隔离回放中生成审查格式修复候选')
    review_repair.add_argument('fixture', type=Path)
    review_repair.add_argument('--allow-public-evaluation', action='store_true', required=True)
    review_verify = sub.add_parser('verify-review-format', help='用新样例比较原审查提示和修复候选')
    review_verify.add_argument('id', type=int)
    review_verify.add_argument('fixture', type=Path)
    review_verify.add_argument('--allow-public-evaluation', action='store_true', required=True)
    sub.add_parser('review-format', help='查看当前收件箱的审查格式修复状态')
    sub.add_parser('approve-review-format', help='确认并启用通过独立验证的候选').add_argument('id', type=int)
    sub.add_parser('rollback-review-format', help='恢复当前收件箱的内置审查提示')
    sub.add_parser('acknowledge-repair', help='将待人工复核的修复提醒标为已阅').add_argument('id', type=int)
    sub.add_parser('persona', help='查看当前人格')
    sub.add_parser('persona-versions', help='查看人格版本')
    sub.add_parser('propose-persona', help='预览自然语言人格变更').add_argument('change')
    sub.add_parser('set-persona', help='确认并应用人格配置').add_argument('configuration', type=Path)
    sub.add_parser('rollback-persona', help='切回指定人格版本').add_argument('version', type=int)
    sub.add_parser('persona-bindings', help='查看项目和任务人格绑定')
    bind_persona = sub.add_parser('bind-persona', help='绑定项目或任务人格版本')
    bind_persona.add_argument('scope_type', choices=('project', 'task'))
    bind_persona.add_argument('scope_key')
    bind_persona.add_argument('version', type=int)
    unbind_persona = sub.add_parser('unbind-persona', help='解除项目或任务人格绑定')
    unbind_persona.add_argument('scope_type', choices=('project', 'task'))
    unbind_persona.add_argument('scope_key')
    for action, help_text in (('project-skill', '查询项目 Skill'), ('bind-project-skill', '绑定项目 Skill'),
                              ('unbind-project-skill', '解除项目 Skill 绑定')):
        project_skill = sub.add_parser(action, help=help_text)
        project_skill.add_argument('project_key')
        if action == 'bind-project-skill':
            project_skill.add_argument('version')
    for name, help_text in (
        ('skill-observations', '查看项目的 Skill 观察和批次'),
        ('import-skill-observations', '把已接受的历史工单纳入指定项目'),
        ('skill-observation-policy', '查看或设置项目 Skill 观察开关'),
        ('freeze-skill-trial', '确认观察批次的回归和留出评测材料'),
        ('approve-skill-batch', '批准通过人工盲评的观察批次'),
        ('reject-skill-batch', '关闭未发布的观察批次'),
        ('retry-skill-batch', '重跑失败或中断的 Skill 提炼'),
        ('delete-skill-observation', '删除指定观察记录'),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument('--project-key')
        if name in ('freeze-skill-trial', 'approve-skill-batch', 'reject-skill-batch', 'retry-skill-batch',
                    'delete-skill-observation'):
            command.add_argument('id', type=int)
        if name == 'freeze-skill-trial':
            command.add_argument('trial', type=Path)
        elif name == 'import-skill-observations':
            command.add_argument('ticket_ids', nargs='+', type=int)
        elif name == 'approve-skill-batch':
            command.add_argument('evaluation_id', type=int)
        elif name == 'skill-observation-policy':
            for flag in ('observe', 'extract', 'publish'):
                command.add_argument(f'--{flag}', action=argparse.BooleanOptionalAction, default=None)
    sub.add_parser('suggest-skill-holdouts', help='检查备选留出材料与已知材料是否重复').add_argument('cases', type=Path)
    sub.add_parser('freeze-skill-correction', help='冻结有明确反馈的工单和评测材料，提交后台提炼').add_argument('trial', type=Path)
    policy = sub.add_parser('skill-auto-revision-policy', help='查看或设置周报 Skill 自动发布授权')
    policy.add_argument('--project-key', required=True)
    policy.add_argument('--enabled', action=argparse.BooleanOptionalAction, default=None)
    policy.add_argument('--candidate-model')
    policy.add_argument('--review-model')
    policy.add_argument('--reset-models', action='store_true')
    revisions = sub.add_parser('skill-revisions', help='按项目查看最近的 Skill 修订及用量')
    revisions.add_argument('--project-key')
    revisions.add_argument('--task-id', type=int, help='查询该任务的个人安装 Skill 修订')
    revision = sub.add_parser('skill-revision', help='按编号查询 Skill 修订状态及当前生效版本')
    revision.add_argument('id', type=int)
    revision.add_argument('--installed', action='store_true', help='查询个人安装包修订')
    sub.add_parser('diagnose-skill-revision', help='只读诊断 Skill 修订故障、预算及修复入口缺口').add_argument('id', type=int)
    revise = sub.add_parser('revise-skill', help='提交需要长期沿用的 Skill 反馈')
    revise.add_argument('--project-key', required=True)
    revise.add_argument('--ticket', type=int)
    revise.add_argument('--task-id', type=int, help='同一项目中已完成的周报任务，默认沿用其模型')
    revise.add_argument('--artifact-id', type=int, help='显式关联助手回复或已核验文件用于诊断，需同时指定 --task-id')
    revise.add_argument('--installed', action='store_true', help='为个人安装 Skill 冻结反馈，尚不触发模型或发布')
    revise.add_argument('--skill-version', help='产物加载多个 Skill 时指定要修订的已加载版本，仅用于 --installed')
    revise.add_argument('--editable-file', action='append', default=[], help='明确允许修改的包内文本文件，可重复；默认仅 SKILL.md')
    revise.add_argument('--include-file-review', action='store_true', help='允许修订模型使用指定冻结文件的独立审查意见，仅用于 --installed')
    revise.add_argument('--presentation-only', action='store_true', help='声明仅调整呈现形式，须独立审查；不授予发布权限，仅用于 --installed')
    revise.add_argument('--expected-revision', type=int, help='基于当前安装包修订提交新反馈，可明确重新采用旧反馈；不重置预算')
    revise.add_argument('feedback')
    publish_package = sub.add_parser('publish-installed-skill-revision', help='按项目预授权或显式批准发布已验证的整包候选')
    publish_package.add_argument('id', type=int)
    publish_package.add_argument('--evaluation-id', type=int, required=True)
    release_mode = publish_package.add_mutually_exclusive_group(required=True)
    release_mode.add_argument('--expected-policy-revision', type=int)
    release_mode.add_argument('--approval-digest')
    approval = sub.add_parser('preview-installed-skill-publication', help='核对高风险整包盲评并生成待批准摘要')
    approval.add_argument('id', type=int)
    approval.add_argument('--evaluation-id', type=int, required=True)
    sub.add_parser('prepare-skill-revision-trial', help='登记已通过独立审查的完整包候选供 Runtime 试用，不发布').add_argument('id', type=int)
    recover_package = sub.add_parser('recover-skill-revision-history', help='从历史成功读取建立恢复契约，不派发、不发布')
    recover_package.add_argument('id', type=int)
    recover_package.add_argument('request', type=Path, help='JSON sources：回放相对路径对应 message_id/path/sha256')
    recover_package.add_argument('--allow-historical-recovery', action='store_true', required=True)
    freeze_package = sub.add_parser('freeze-skill-revision-materials', help='冻结对照材料和相近问题，不调用模型、不发布')
    freeze_package.add_argument('id', type=int)
    freeze_package.add_argument('request', type=Path, help='JSON 文件，包含 sources，可附 adjacent_cases 和 scenario_bindings；'
                                '动态 Skill 或含相近问题的纯文字技能无外部材料时 sources 可为空对象')
    freeze_package.add_argument('--allow-material-snapshot', action='store_true', required=True)
    freeze_holdouts = sub.add_parser('freeze-skill-revision-holdouts', help='在提炼前锁定真实整包留出和评分规则')
    freeze_holdouts.add_argument('id', type=int)
    freeze_holdouts.add_argument('request', type=Path, help='JSON 文件包含真实留出 cases')
    freeze_holdouts.add_argument('--real-holdouts', action='store_true', required=True)
    check_holdouts = sub.add_parser('check-skill-revision-holdouts', help='只读检查整包盲评留出材料，不冻结、不调用模型')
    check_holdouts.add_argument('id', type=int)
    check_holdouts.add_argument('request', type=Path, help='JSON 文件包含 cases')
    compare_package = sub.add_parser('compare-skill-revision-original', help='授权原任务整包对照；满足项目预授权和发布门槛时切换版本')
    compare_package.add_argument('id', type=int)
    compare_package.add_argument('--allow-model-evaluation', action='store_true', required=True)
    compare_package.add_argument('--call-limit', type=int, required=True)
    compare_package.add_argument('--stop-on-review-failure', action='store_true', help='对照相近任务时，同一题两份结果都未通过独审就停止后续案例')
    compare_package.add_argument('--include-adjacent', action='store_true', help='同时执行候选生成前冻结的相近问题，共享总额度')
    compare_package.add_argument('--include-holdouts', action='store_true', help='派发此前冻结的真实留出盲评材料')
    package_budget = sub.add_parser('installed-skill-revision-budget', help='为额度耗尽的修订登记新总额，执行须另行授权')
    package_budget.add_argument('id', type=int)
    package_budget.add_argument('--expected-total', type=int, required=True)
    package_budget.add_argument('--total-limit', type=int, required=True)
    run_package = sub.add_parser('run-installed-skill-revision', help='授权后台规划、候选生成及独立审查；不发布')
    run_package.add_argument('id', type=int)
    run_package.add_argument('--allow-model-revision', action='store_true', required=True)
    run_package.add_argument('--call-limit', type=int, required=True)
    run_package.add_argument('--plan-only', action='store_true', help='仅生成冻结验证计划，待材料和场景绑定后沿用原预算继续')
    sub.add_parser('revoke-installed-skill-revision', help='撤回指定个人包修订的模型执行授权').add_argument('id', type=int)
    for action in ('resume', 'recheck', 'rollback', 'acknowledge'):
        revision_action = sub.add_parser(f'{action}-skill-revision', help='处理指定 Skill 自动修订')
        revision_action.add_argument('id', type=int)
        if action == 'resume':
            revision_action.add_argument('--extra-calls', type=int, default=0, help='为暂停的候选修订追加模型派发次数')
    history_search = sub.add_parser('runtime-search', help='在当前来源和指定项目内查询会话安全元数据')
    history_search.add_argument('query', nargs='?', default='')
    history_search.add_argument('--project-key', required=True)
    history_search.add_argument('--limit', type=int, default=20, choices=range(1, 101), metavar='1-100')
    history_index = sub.add_parser('runtime-index', help='按任务查看当前项目的安全会话索引')
    history_index.add_argument('query', nargs='?', default='')
    history_index.add_argument('--project-key', required=True)
    history_index.add_argument('--status', action='store_true', help='只查看索引状态数量，不触发建立或重建')
    history_index.add_argument('--maintenance', action='store_true', help='查看索引清理审计记录')
    history_index.add_argument('--limit', type=int, default=20, choices=range(1, 101), metavar='1-100')
    sub.add_parser('runtime-partial', help='查看输出上限前保存的未完成正文，不续跑或验收').add_argument('id', type=int)
    continuation = sub.add_parser('runtime-continue-output', help='沿原会话与剩余额度续写已保存正文')
    continuation.add_argument('id', type=int)
    continuation.add_argument('--expected-model-call-id', type=int, required=True)
    runtime_trace = sub.add_parser('runtime-trace', help='查看 Runtime 模型与工具调用记录')
    runtime_trace.add_argument('id', type=int, metavar='TASK_ID')
    runtime_trace.add_argument('--attempt-id', type=int, help='仅查看指定执行轮次的调用')
    sub.add_parser('runtime-doctor', help='检查当前服务的 Runtime 启用状态和本地模型配置')
    sub.add_parser('runtime-diagnose', help='整理 Runtime 失败证据并判断下一步处理层级').add_argument('id', type=int)
    sub.add_parser('runtime-handoff', help='把 Runtime 失败证据提交到受控 Harness 修复入口').add_argument('id', type=int)
    runtime_propose_repair = sub.add_parser('runtime-propose-repair', help='让 Harness 修复 Agent 生成未发布的修复候选')
    runtime_propose_repair.add_argument('id', type=int)
    runtime_propose_repair.add_argument('--allow-model-repair', action='store_true', required=True,
                                         help='允许把结构化失败证据发送给当前模型生成修复计划')
    runtime_propose_repair.add_argument('--repair-source', action='append', default=[], metavar='RELATIVE_PYTHON_PATH',
                                       help='显式发送点名的受控 Python 文件供分析；有固定隔离测试的文件可作为补丁目标。可重复指定，默认不发送源码')
    sub.add_parser('runtime-verify-repair', help='执行 Runtime Harness 候选的结构化隔离检查').add_argument('id', type=int)
    sub.add_parser('runtime-replay-repair', help='在临时副本运行固定的 Harness 回放测试').add_argument('id', type=int)
    runtime_apply_repair = sub.add_parser(
        'runtime-apply-repair', help='批准并应用通过隔离回放的 Harness 候选',
        epilog='批准前核对原故障的改善证据、运行回归和受保护边界。等义措辞、命名或纯排版差异可接受。')
    runtime_apply_repair.add_argument('id', type=int)
    runtime_apply_repair.add_argument('--approve', action='store_true', required=True,
                                       help='确认将候选补丁写入受控源文件')
    sub.add_parser('runtime-rollback-repair', help='回滚已应用的 Harness 候选').add_argument('id', type=int)
    runtime_cli_replay = sub.add_parser('runtime-replay-applied', help='从 CLI 重新执行已应用修复对应的原始 Runtime 任务')
    runtime_cli_replay.add_argument('id', type=int)
    runtime_cli_replay.add_argument('--allow-cli-replay', action='store_true', required=True,
                                    help='允许为原始失败任务创建新的 Runtime Attempt')
    replay_output_review = sub.add_parser(
        'runtime-review-replay-output', help='记录对指定复验产物的人工验收',
        epilog='以原任务的明确要求和实质交付问题判定。等义表达和不影响使用的排版可接受。')
    replay_output_review.add_argument('id', type=int, metavar='REPAIR_ID')
    replay_output_review.add_argument('--attempt-id', type=int, required=True)
    replay_output_review.add_argument('--artifact-id', type=int, required=True)
    replay_output_review.add_argument('--verdict', choices=('pass', 'fail'), required=True)
    replay_output_review.add_argument('--note', required=True)
    management = sub.add_parser('runtime-authorize-skill-management', help='为暂停的内置安装管理任务授权一项固定操作')
    management.add_argument('id', type=int)
    management.add_argument('request', type=Path, help='含 operation 和 arguments 的 JSON 文件')
    management.add_argument('--confirm', action='store_true', required=True)
    sub.add_parser('runtime-skill-management', help='查询原任务的管理请求及执行结果').add_argument('id', type=int)
    runtime_submit = sub.add_parser('runtime-submit', help='提交 Runtime 任务并返回编号')
    runtime_submit.add_argument('prompt')
    runtime_submit.add_argument('--background', action='store_true')
    runtime_submit.add_argument('--no-completion-notification', action='store_true', help='关闭任务完成时的桌面通知')
    runtime_submit.add_argument('--model', help='本任务使用的模型别名')
    runtime_submit.add_argument('--start-paused', action='store_true', help='先保存任务，等待手动恢复再运行')
    runtime_submit.add_argument('--skill-version')
    runtime_submit.add_argument('--use-default-workflow', action='store_true', help='记录未加载 Skill 的项目执行方式')
    runtime_submit.add_argument('--skill-scope', choices=('research', 'weekly', 'installed'))
    runtime_submit.add_argument('--skill-trial', action='store_true', help='明确试用待验安装版本，不自动启用')
    runtime_submit.add_argument('--skill-trial-criteria', help='本次试用通过标准')
    runtime_submit.add_argument('--project-key', help='项目 Skill 和人格绑定键')
    runtime_submit.add_argument('--reference', action='append', type=Path, default=[],
                                help='明确授权本次模型只读引用的文件或目录，可重复指定')
    runtime_submit.add_argument('--reference-configuration', help='冻结已确认引用对应的模型配置摘要')
    runtime_submit.add_argument('--model-call-limit', type=int, help='收紧本任务的 Runtime 模型回合上限，不提高服务上限或重置用量')
    runtime_submit.add_argument('--tool-call-limit', type=int, help='限制本任务的工具执行次数，不授予工具权限')
    runtime_submit.add_argument('--tool-proposal-limit', type=int, help='限制本任务的工具提议次数，不授予工具权限')
    runtime_budget = sub.add_parser('runtime-budget', help='显式追加已耗尽的任务回合额度，不自动运行或扩大权限')
    runtime_budget.add_argument('id', type=int, metavar='TASK_ID')
    runtime_budget.add_argument('--expected-total', type=int, required=True)
    runtime_budget.add_argument('--total-limit', type=int, required=True)
    runtime_followup = sub.add_parser('runtime-followup', help='在已完成的交互会话中继续追问')
    runtime_followup.add_argument('id', type=int, metavar='TASK_ID')
    runtime_followup.add_argument('prompt')
    runtime_followup.add_argument('--reference', action='append', type=Path, default=[], help='授权只读引用文件或目录')
    runtime_followup.add_argument('--start-paused', action='store_true', help='先保存反馈，授权并恢复后再执行')
    chat = sub.add_parser('runtime-chat', help='开始新对话或连接已有交互任务')
    opening = chat.add_mutually_exclusive_group()
    opening.add_argument('id', type=int, nargs='?', metavar='TASK_ID')
    opening.add_argument('--resume', nargs='?', const='', metavar='会话名称或ID', help='恢复指定会话，省略参数时打开选择器')
    opening.add_argument('--continue', dest='continue_latest', action='store_true', help='打开当前项目最近的会话')
    chat.add_argument('--fork-session', action='store_true', help='与 --resume 或 --continue 搭配，打开独立分支')
    chat.add_argument('--project-key', help='项目 Skill 和人格绑定键')
    chat.add_argument('--model', help='新对话使用的模型别名')
    chat.add_argument('-n', '--name', help='为会话设置名称')
    chat.add_argument('--workspace-chat', action='store_true', help=argparse.SUPPRESS)
    chat.add_argument('--workspace-launch-directory', type=Path, help=argparse.SUPPRESS)
    for name in ('show', 'status', 'pause', 'resume', 'cancel', 'recover', 'revoke'):
        sub.add_parser(f'runtime-{name}').add_argument('id', type=int)
    runtime_retry = sub.add_parser('runtime-retry', help='重试受阻或失败的 Runtime 任务')
    runtime_retry.add_argument('id', type=int, metavar='TASK_ID')
    runtime_retry.add_argument('--expected-attempt-id', type=int, metavar='ATTEMPT_ID',
                               help='只在 runtime-show 中看到的执行轮次仍为最新一轮时重试')
    runtime_approve_write = sub.add_parser('runtime-approve-write', help='批准一次覆盖提议并重试任务')
    runtime_approve_write.add_argument('id', type=int, metavar='TASK_ID')
    runtime_approve_write.add_argument('tool_record_id', type=int)
    runtime_authorize = sub.add_parser('runtime-authorize', help='为已启用受控工具的 Runtime 任务授权')
    runtime_authorize.add_argument('--skill-scripts', action='store_true', default=None,
                                   help='授权当前已安装 Skill 的隔离脚本执行，不授予额外材料或原件写入权限')
    runtime_authorize.add_argument('--renew', action='store_true', help='只延长原授权有效期，不改变能力与文件范围')
    runtime_authorize.add_argument('id', type=int, metavar='TASK_ID')
    runtime_authorize.add_argument('--capability', action='append', required=True, help='能力名称，可重复指定')
    runtime_authorize.add_argument('--read-file', action='append', type=Path, help='精确限制可读的文件，可重复指定')
    runtime_authorize.add_argument('--write-root', action='append', type=Path, help='限制可写的目录，可重复指定')
    runtime_authorize.add_argument('--expires-at', required=True, help='带时区的未来时间，例如 2026-12-01T12:00:00+08:00')
    runtime_export = sub.add_parser('runtime-export', help='导出指定 Runtime 产物，不覆盖已有文件')
    runtime_export.add_argument('id', type=int, metavar='TASK_ID')
    runtime_export.add_argument('artifact_id', type=int)
    runtime_export.add_argument('--destination', type=Path, help='默认导出到 ~/personal-ai-data/outputs/runtime/')
    runtime_accept = sub.add_parser('runtime-accept', help='明确接受已完成交互任务的一份产物')
    runtime_accept.add_argument('id', type=int, metavar='TASK_ID')
    runtime_accept.add_argument('artifact_id', type=int)
    runtime_review = sub.add_parser(
        'runtime-review', help='授权独立审查指定 Runtime 回复或冻结文件',
        epilog='文件独审需要交付时冻结的 Skill 规则。用 runtime-show 查看任务来源及文件产物编号，'
               '用匹配的 --source 运行审查。用 runtime-trace 找到本轮交付前已核验的完整读取编号。')
    runtime_review.add_argument('id', type=int, metavar='TASK_ID')
    runtime_review.add_argument('artifact_id', type=int)
    review_mode = runtime_review.add_mutually_exclusive_group(required=True)
    review_mode.add_argument('--allow-model-review', action='store_true',
                             help='允许将相关用户消息和指定产物发送给当前已授权模型')
    review_mode.add_argument('--saved', action='store_true', help='查看已保存的独立审查意见')
    runtime_review.add_argument('--one-shot', action='store_true',
                                help='只授权当前服务模型审查这份产物，不开启自动收件或后台提炼；须与 --allow-model-review 同用')
    runtime_review.add_argument('--compare-saved', action='store_true',
                                help='以相同冻结证据做一次对照，或配合 --saved 查询对照结果')
    runtime_review.add_argument('--file', action='store_true',
                                help='审查冻结文件及执行时的 Skill，须用 --read-result 指定本轮已核验的原材料')
    runtime_review.add_argument('--read-result', type=int, action='append', default=[],
                                help='明确许可审查选定的历史 read 文本；编号见 runtime-trace，可重复指定，不重新读取文件')
    workflow = sub.add_parser('runtime-confirm-workflow', help='确认交互项目的任务类型')
    workflow.add_argument('id', type=int, metavar='TASK_ID')
    workflow.add_argument('workflow', choices=('research', 'weekly'))
    runtime_resolve = sub.add_parser('runtime-resolve', help='处理 Runtime 的不明确工具结果')
    runtime_resolve.add_argument('id', type=int)
    runtime_resolve.add_argument('resolution', choices=('succeeded', 'failed', 'cancelled'))
    runtime_resolve.add_argument('--tool-record-id', type=int, help='runtime-show 中 pending_confirmation.id')
    for name in ('skill', 'approve-skill', 'reject-skill', 'rollback-skill', 'evaluate-skill'):
        command = sub.add_parser(name)
        command.add_argument('version')
        if name == 'approve-skill':
            command.add_argument('evaluation', type=int)
        if name == 'evaluate-skill':
            command.add_argument('--cases', required=True, type=Path)
            command.add_argument('--regression', type=int, nargs='+', required=True)
            command.add_argument('--allow-public-evaluation', action='store_true', required=True)
            command.add_argument('--real-holdouts', action='store_true')
    proposal = sub.add_parser('propose-skill')
    proposal.add_argument('tickets', nargs='+', type=int)
    proposal.add_argument('--change')
    proposal.add_argument('--memory', type=int, nargs='+', default=[])
    proposal.add_argument('--allow-feedback-sharing', action='store_true', required=True)
    proposal.add_argument('--cases', required=True, type=Path)
    proposal.add_argument('--regression', type=int, nargs='+', required=True)
    proposal.add_argument('--allow-public-evaluation', action='store_true', required=True)
    proposal.add_argument('--real-holdouts', action='store_true',
                          help='Attest that the holdouts are real tasks and were not used for candidate extraction')
    for name in ('remember', 'correct-memory'):
        command = sub.add_parser(name)
        if name == 'correct-memory':
            command.add_argument('id', type=int)
        command.add_argument('key')
        command.add_argument('text')
        command.add_argument('--scope', default='global', help='global or the inbox path')
        command.add_argument('--kind', choices=(
            'user', 'feedback', 'project', 'reference',
            'preference', 'project_fact', 'temporary_constraint',
        ), default='user')
        command.add_argument('--expires-at', help='ISO 8601 with timezone')
    for name in ('confirm-memory', 'disable-memory', 'delete-memory'):
        sub.add_parser(name).add_argument('id', type=int)
    purge_memory = sub.add_parser('purge-memory', help='物理删除记忆，需输入明确确认短语；不清理工单、Wiki、评测、备份或外部模型数据')
    purge_memory.add_argument('id', type=int)
    purge_memory.add_argument('--confirm', required=True)
    for name in ('show', 'queue', 'cancel', 'accept', 'return'):
        command = sub.add_parser(name)
        command.add_argument('id', type=int)
        if name == 'queue':
            command.add_argument('--extra-calls', type=int, default=0, help='为暂停的工单追加模型派发次数')
        if name in {'accept', 'return'}:
            command.add_argument('--reason', required=True)
            command.add_argument('--edited', type=Path)
    export = sub.add_parser('export')
    export.add_argument('id', type=int)
    export.add_argument('--destination', type=Path,
                        help='默认导出到 ~/personal-ai-data/outputs/ 内按来源和导出日期组织的目录')
    export_evaluation_command = sub.add_parser('export-evaluation')
    export_evaluation_command.add_argument('id', type=int)
    export_evaluation_command.add_argument('--destination', type=Path,
                                           help='默认导出到 ~/personal-ai-data/outputs/evaluations/')
    export_evaluation_command.add_argument('--include-case-inputs', action='store_true',
                                           help='在本地盲评包中附上冻结的共同案例输入')
    export_evaluation_report_command = sub.add_parser('export-evaluation-report')
    export_evaluation_report_command.add_argument('id', type=int)
    export_evaluation_report_command.add_argument('--destination', type=Path,
                                                   help='默认导出到 ~/personal-ai-data/outputs/evaluations/')
    export_publication = sub.add_parser('export-skill-publication', help='只读导出个人安装 Skill 已发布的样稿和证据')
    export_publication.add_argument('id', type=int)
    export_publication.add_argument('--destination', type=Path, help='默认导出到 ~/personal-ai-data/outputs/skill-revisions/')
    export_revision = sub.add_parser('export-skill-revision', help='只读导出已保存的 Skill 候选、样稿和审查诊断')
    export_revision.add_argument('id', type=int)
    export_revision.add_argument('--destination', type=Path,
                                 help='默认导出到 ~/personal-ai-data/outputs/skill-revisions/')
    args = parser.parse_args(argv)
    if args.command == 'runtime-chat':
        if args.fork_session and args.resume is None and not args.continue_latest:
            chat.error('--fork-session 需要搭配 --resume 或 --continue')
        if args.name is not None:
            try:
                args.name = normalize_session_name(args.name)
            except ValueError as error:
                chat.error(str(error))
    state = args.state.resolve()
    limited_mode = (state / 'model-budget').is_dir()
    output_root = (state.parent / '产物' if limited_mode else (deployment.path(deployment.output_dir, Path.cwd()) if deployment.output_dir else Path.home() / 'personal-ai-data' / '产物'))
    if limited_mode and (destination := getattr(args, 'destination', None)) is not None and args.command.startswith(('export', 'runtime-export')):
        if not destination.resolve().is_relative_to(output_root):
            parser.error(f'受限运行的导出目标须位于 {output_root}')
    if args.command in {'doctor', 'backup', 'restore', 'clear-runtime-index'}:
        def new_path(path):
            return path.parent.resolve() / path.name

        try:
            if args.command == 'doctor':
                result = doctor(state, ticket=args.ticket, evaluation=args.evaluation, migration=args.migration)
            elif args.command == 'backup':
                result = backup(state, new_path(args.destination))
            elif args.command == 'clear-runtime-index':
                if not args.dry_run and args.confirm != 'DERIVED_INDEX':
                    parser.error('清理索引需要 --confirm DERIVED_INDEX；只预览请使用 --dry-run')
                result = clear_runtime_history_index(
                    state, observation_scope=args.observation_scope,
                    project_digest=args.project_digest, reason=args.reason,
                    before=args.before, dry_run=args.dry_run)
            else:
                result = restore(args.backup_directory.resolve(), new_path(args.state))
        except StateConflict as failure:
            sys.exit(str(failure))
        except FileExistsError:
            sys.exit('Destination already exists; choose a new directory')
        except (OSError, sqlite3.Error, ValueError):
            sys.exit('Cannot read, verify, or copy the local state; run doctor on the source')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    token_file = state / 'api.token'
    if args.command == 'serve':
        if args.model_config and (args.provider or args.model or args.key_env):
            parser.error('--model-config 与 --provider、--model、--key-env 分开使用')
        model_catalog = None
        if args.model_config:
            try:
                model_catalog = ModelCatalog.model_validate_json(args.model_config.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                parser.error('模型配置无法读取或格式不正确，请核对 README 中的字段')
            if args.launcher_fds:
                try:
                    model_catalog = model_catalog.with_launcher_overrides()
                except ValueError as error:
                    parser.error(str(error))
        if bool(args.provider) != bool(args.model) or (args.key_env and not args.model):
            parser.error('Specify both --provider and --model to run Pi')
        if not args.model_config and not args.model:
            try:
                model_catalog = ModelCatalog.from_environment(discover_default=discover_default)
            except ValueError as error:
                parser.error(str(error))
        key = None
        if args.key_env:
            if not args.key_env.endswith(('_KEY', '_TOKEN')) or not os.getenv(args.key_env):
                parser.error('--key-env must name a set credential variable ending in _KEY or _TOKEN')
            key = (args.key_env, os.environ[args.key_env])
        inbox = args.inbox.resolve()
        weekly_inbox = args.weekly_inbox.resolve() if args.weekly_inbox else None
        for flag, path in (('--inbox', inbox), ('--weekly-inbox', weekly_inbox)):
            if path is not None and (not path.is_dir() or path.is_relative_to(state) or state.is_relative_to(path)):
                parser.error(f'{flag} must be an existing directory that does not overlap --state')
        if weekly_inbox and (weekly_inbox.is_relative_to(inbox) or inbox.is_relative_to(weekly_inbox)):
            parser.error('Research and weekly report inboxes must be separate directories')
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
            parser.error('--state must be private (mode 0700) and owned by the current user')
        try:
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'w') as stream:
                stream.write(token_urlsafe(32))
        runner = None
        if args.model or model_catalog:
            workspace = state / 'runtime-workspace'
            if workspace.is_symlink():
                parser.error('Runtime 工作目录不能是符号链接')
            workspace.mkdir(mode=0o700, exist_ok=True)
            if model_catalog:
                try:
                    runner = model_catalog.runner(state, model_catalog.default, workspace=workspace)
                except (OSError, ValueError) as error:
                    parser.error(str(error))
            else:
                runner = PiRunner(state, args.provider, args.model, key, session_cwd=workspace)
        mcp_registry = None
        if args.mcp_config:
            from .capabilities.mcp import McpRegistry, McpServerSpec

            mcp_registry = McpRegistry()
            try:
                for item in json.loads(args.mcp_config.read_text()):
                    mcp_registry.register(McpServerSpec(
                        item['name'], item.get('command', ''), tuple(item.get('args', ())), version=item['version'],
                        endpoint=item.get('endpoint'), auth_env=item.get('auth_env'), tool_risks=tuple(item['tools'].items()),
                        replay_mounts=tuple(Path(path) for path in item.get('mounts', ()))))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                parser.error('无法读取 MCP 配置，请检查 Server 名称、程序、endpoint、版本、工具及挂载路径')
        identity = f'{runner.provider}/{runner.model}' if runner else 'None/None'
        app = create_app(state, inbox, token_file.read_text(), runner, interval=deployment.scheduler_interval_seconds, model_id=identity, model_catalog=model_catalog,
                         weekly_inbox=weekly_inbox, mcp_registry=mcp_registry,
                         work_rules_root=args.work_rules_root, launch_directory=args.launch_directory,
                         project_archive_root=output_root, persona_file=args.persona_file,
                         skill_install_root=args.skill_install_root or os.environ.get('PERSONAL_AI_SKILL_INSTALL_ROOT')
                         or Path.home() / '.personal-ai' / 'skills',
                         desktop_notifications=DesktopNotifications(state, args.port, enabled=not args.quiet_desktop))
        if runner is None:
            print('未配置模型，Runtime 未启用。若使用 .env，请用 uv run --locked --env-file .env 启动服务。',
                  file=sys.stderr)
        if args.launcher_fds is None:
            uvicorn.run(app, host=deployment.host, port=args.port)
        else:
            import signal
            from threading import Thread

            listen_fd, lifetime_fd = args.launcher_fds

            def stop_after_launcher_exit():
                with os.fdopen(lifetime_fd, 'rb') as lifetime:
                    lifetime.read(1)
                os.kill(os.getpid(), signal.SIGTERM)

            with socket.socket(fileno=listen_fd) as listener:
                if listener.family != socket.AF_INET or listener.getsockname() != (deployment.host, args.port):
                    serve.error('服务套接字必须绑定到指定的本地端口。')
                config = uvicorn.Config(app, host=deployment.host, port=args.port, log_level='warning')
                Thread(target=stop_after_launcher_exit, daemon=True).start()
                uvicorn.Server(config).run(sockets=[listener])
        return

    method, path, body, timeout = 'GET', '', None, deployment.api_timeout_seconds
    match args.command:
        case 'list':
            path = '/tickets'
        case 'attention':
            path = '/attention'
        case 'main-conversation':
            path = '/main-conversation'
            if args.reply:
                method, body, timeout = 'POST', {'prompt': args.reply}, 360
            elif args.message_id is not None:
                path = f'/main-conversation/{args.message_id}'
        case 'proactive-chat':
            path = '/proactive-chat'
            proactive_fields = ('daily_limit', 'awake_start', 'awake_end', 'sleep_limit',
                                'min_idle_minutes', 'jitter_minutes', 'max_unanswered')
            if args.action != 'status' or any(getattr(args, field) is not None for field in proactive_fields):
                method, body = 'PUT', {}
                if args.action in ('enable', 'disable'):
                    body['enabled'] = args.action == 'enable'
                if args.action in ('pause', 'resume'):
                    body['paused'] = args.action == 'pause'
                for field in proactive_fields:
                    value = getattr(args, field)
                    if value is not None:
                        body[field] = value
        case 'discovery-sources':
            path = '/discovery/sources'
        case 'discovery-watch':
            method, path = 'PUT', '/discovery/sources'
            body = {'project': args.project, 'path': str(args.path.absolute()) if args.path else None,
                    'template': args.template}
        case 'discovery-show':
            path = f'/discovery/suggestions/{args.id}'
        case 'discovery-decide':
            method, path = 'POST', f'/discovery/suggestions/{args.id}'
            body = {'decision': args.decision, 'allow_model_read': args.allow_model_read}
        case 'inbox':
            path = '/inbox'
        case 'scan':
            method, path = 'POST', '/inbox/scan'
        case 'model-budget':
            path = '/model-budget'
            if args.daily_model_limit is not None:
                if args.daily_model_limit <= 0:
                    parser.error('--daily-model-limit 必须为正整数')
                method, body = 'PUT', {'daily_model_limit': args.daily_model_limit}
        case 'enable' | 'revoke':
            method, path = 'PUT', '/inbox/policy'
            body = {'enabled': args.command == 'enable',
                    'declared_public_or_synthetic': getattr(args, 'trusted_public_or_synthetic', False),
                    'reviewed_and_authorized': getattr(args, 'reviewed_and_authorized', False),
                    'daily_model_limit': getattr(args, 'daily_model_limit', None)}
            if getattr(args, 'model_only', False):
                body['model_only'] = True
        case 'pause' | 'observe':
            method, path = 'POST', '/inbox/pause'
        case 'show':
            path = f'/tickets/{args.id}'
        case 'export':
            path = f'/tickets/{args.id}'
        case 'export-evaluation' | 'export-evaluation-report':
            path = f'/evaluations/{args.id}'
            if args.command == 'export-evaluation' and args.include_case_inputs:
                path += '?include_case_files=true'
        case 'replace':
            method, path = 'POST', f'/tickets/{args.id}/replace'
            body = {'replacement_id': args.replacement_id}
        case 'queue' | 'cancel':
            method, path = 'POST', f'/tickets/{args.id}/{args.command}'
            if args.command == 'queue' and args.extra_calls:
                path += f'?extra_calls={args.extra_calls}'
        case 'accept' | 'return':
            method, path = 'POST', f'/tickets/{args.id}/feedback'
            body = {'decision': args.command, 'reason': args.reason,
                    'edited': args.edited.read_text() if args.edited else None}
        case 'learn':
            method, path, timeout = 'POST', f'/tickets/{args.id}/learn', 570
            body = {'allow_feedback_sharing': args.allow_feedback_sharing}
        case 'memories':
            params = {'q': args.query, 'kind': args.kind, 'status': args.status,
                      'scope': ('global' if args.scope == 'global' else
                                str(Path(args.scope).expanduser().resolve()) if args.scope else None)}
            query = parse.urlencode({key: value for key, value in params.items() if value})
            path = '/memories' + ('?' + query if query else '')
        case 'wiki':
            path = '/wiki?' + parse.urlencode({'q': args.query})
        case 'evaluate':
            method, path = 'POST', '/evaluations'
            body = {'cases': json.loads(args.cases.read_text()), 'candidate': args.candidate.read_text(),
                    'allow_public_evaluation': args.allow_public_evaluation}
        case 'evaluation':
            path = f'/evaluations/{args.id}'
        case 'evaluations':
            path = '/evaluations'
        case 'cancel-evaluation':
            method, path = 'POST', f'/evaluations/{args.id}/cancel'
        case 'retry-evaluation':
            method, path = 'POST', f'/evaluations/{args.id}/retry'
            if args.extra_calls:
                path += f'?extra_calls={args.extra_calls}'
        case 'score-evaluation':
            method, path = 'PUT', f'/evaluations/{args.id}/cases/{args.case}'
            body = read_evaluation_json(args.scores, '评分文件')
        case 'suggest-skill-holdouts':
            method, path = 'POST', '/skills/holdout-suggestions'
            body = read_evaluation_json(args.cases, '留出材料清单')
        case 'export-skill-publication':
            path = f'/skill-library/revisions/{args.id}/publication-artifacts'
        case 'export-skill-revision':
            path = f'/skills/auto-revisions/{args.id}/artifacts'
        case 'diagnose-skill-revision':
            path = f'/skills/auto-revisions/{args.id}/diagnose'
        case 'skill-revision':
            path = f'/skill-library/revisions/{args.id}' if args.installed else f'/skills/auto-revisions/{args.id}'
        case 'skill-revisions':
            if args.task_id is not None:
                if args.project_key is not None:
                    parser.error('--task-id 与 --project-key 不能同时使用')
                path = f'/runtime/tasks/{args.task_id}/skill-revisions'
            else:
                if args.project_key is None:
                    parser.error('请提供 --project-key 或个人安装 Skill 的 --task-id')
                params = parse.urlencode({'project_key': args.project_key})
                path = f'/skills/auto-revisions?{params}'
        case 'skill-auto-revision-policy' | 'revise-skill':
            params = parse.urlencode({'project_key': args.project_key})
            if args.command == 'revise-skill':
                method, path = 'POST', f'/skills/auto-revisions?{params}'
                body = {'feedback': args.feedback, 'ticket': args.ticket}
                if args.task_id is not None:
                    body['task_id'] = args.task_id
                if args.artifact_id is not None:
                    body['artifact_id'] = args.artifact_id
                if args.installed:
                    if args.task_id is None or args.artifact_id is None or args.ticket is not None:
                        parser.error('--installed 需要 --task-id 和 --artifact-id，不能使用 --ticket')
                    path = f'/runtime/tasks/{args.task_id}/skill-revisions'
                    body = {'project_key': args.project_key, 'artifact_id': args.artifact_id,
                            'feedback': args.feedback, 'editable_paths': args.editable_file or ['SKILL.md']}
                    if args.skill_version is not None:
                        body['skill_version'] = args.skill_version
                    if args.include_file_review:
                        body['include_file_review'] = True
                    if args.presentation_only:
                        body['presentation_only'] = True
                    if args.expected_revision is not None:
                        if args.expected_revision < 1:
                            parser.error('--expected-revision 必须为正整数')
                        body['expected_revision'] = args.expected_revision
                elif args.include_file_review or args.editable_file or args.presentation_only or args.expected_revision is not None or args.skill_version is not None:
                    parser.error('--editable-file、--presentation-only、--include-file-review、--expected-revision 和 --skill-version 仅用于 --installed')
            else:
                path = f'/skills/auto-revision-policy?{params}'
                models = {role: alias for role, alias in {'candidate': args.candidate_model,
                          'review': args.review_model}.items() if alias is not None}
                if args.reset_models and models:
                    parser.error('--reset-models 不能与角色模型同时使用')
                if args.enabled is not None or models or args.reset_models:
                    method, body = 'PUT', {}
                    if args.enabled is not None:
                        body['enabled'] = args.enabled
                    if models or args.reset_models:
                        body['models'] = models
        case 'prepare-skill-revision-trial':
            method, path = 'POST', f'/skill-library/revisions/{args.id}/trial-version'
        case 'recover-skill-revision-history':
            method, path = 'POST', f'/skill-library/revisions/{args.id}/historical-recovery'
            body = read_evaluation_json(args.request, '历史读取证据清单')
            if not isinstance(body, dict):
                parser.error('历史读取证据清单须为包含 sources 的 JSON 对象')
            body['allow_historical_recovery'] = args.allow_historical_recovery
        case 'freeze-skill-revision-holdouts' | 'check-skill-revision-holdouts':
            freeze = args.command == 'freeze-skill-revision-holdouts'
            method, path = 'POST', f'/skill-library/revisions/{args.id}/holdouts'
            body = read_evaluation_json(args.request, '盲评材料清单')
            if not isinstance(body, dict):
                parser.error('盲评材料清单须为包含 cases 的 JSON 对象')
            if freeze:
                body['real_holdouts'] = args.real_holdouts
            else:
                path += '-check'
        case 'freeze-skill-revision-materials':
            method, path = 'POST', f'/skill-library/revisions/{args.id}/replay-materials'
            body = read_evaluation_json(args.request, 'Skill 对照材料清单')
            if not isinstance(body, dict):
                parser.error('Skill 对照材料清单必须是 JSON 对象，包含 sources 字段')
            body['allow_material_snapshot'] = args.allow_material_snapshot
        case 'compare-skill-revision-original':
            if args.call_limit < 1:
                parser.error('--call-limit 必须为正整数')
            method, path = 'POST', f'/skill-library/revisions/{args.id}/original-comparison'
            body = {'allow_model_evaluation': args.allow_model_evaluation, 'call_limit': args.call_limit}
            if args.stop_on_review_failure:
                body['stop_on_review_failure'] = True
            if args.include_adjacent:
                body['include_adjacent'] = True
            if args.include_holdouts:
                body.update(include_holdouts=True, include_adjacent=True)
        case 'installed-skill-revision-budget':
            if not 0 < args.expected_total < args.total_limit <= 2**63 - 1:
                parser.error('目标总额须大于期望当前总额，且均为有效正整数')
            method, path = 'PUT', f'/skill-library/revisions/{args.id}/budget'
            body = {'expected_total': args.expected_total, 'total_limit': args.total_limit}
        case 'run-installed-skill-revision':
            if args.call_limit < 1:
                parser.error('--call-limit 必须为正整数，恢复时沿用原值')
            method, path = 'POST', f'/skill-library/revisions/{args.id}/run'
            body = {'allow_model_revision': args.allow_model_revision, 'call_limit': args.call_limit}
            if args.plan_only:
                body['plan_only'] = True
        case 'revoke-installed-skill-revision':
            method, path = 'POST', f'/skill-library/revisions/{args.id}/revoke'
        case 'resume-skill-revision' | 'recheck-skill-revision' | 'rollback-skill-revision' | 'acknowledge-skill-revision':
            method, path = 'POST', f'/skills/auto-revisions/{args.id}/{args.command.split("-")[0]}'
            if args.command == 'resume-skill-revision' and args.extra_calls:
                path += f'?extra_calls={args.extra_calls}'
        case 'freeze-skill-correction':
            method, path, timeout = 'POST', '/skills/observation-batches/corrections', PI_CALL_TIMEOUT + 15
            body = read_evaluation_json(args.trial, '纠正批次清单')
        case 'skill-identities':
            path = '/skill-identities'
        case 'install-skill':
            method, path = 'POST', '/skill-library/local'
            body = {'directory': str(args.directory.expanduser().absolute()), 'personal': args.personal,
                    'alias': args.alias}
            if args.rules is not None:
                body['rules_path'] = str(args.rules.expanduser().absolute())
        case 'inspect-github-skill' | 'install-github-skill':
            method, path, timeout = 'POST', '/skill-library/github', 90
            body = {'repository': args.repository, 'ref': args.ref}
            if args.command == 'inspect-github-skill':
                path += '/inspect'
            else:
                body.update(skill=args.skill, alias=args.alias)
        case 'fork-personal-skill':
            method, path = 'POST', '/skill-library/' + parse.quote(args.version, safe='') + '/personal-fork'
            body = {'alias': args.alias}
        case 'preview-installed-skill-publication':
            path = f'/skill-library/revisions/{args.id}/publication-approval/{args.evaluation_id}'
        case 'publish-installed-skill-revision':
            method, path = 'POST', f'/skill-library/revisions/{args.id}/publish'
            body = {'evaluation_id': args.evaluation_id}
            if args.approval_digest is not None:
                body['approval_digest'] = args.approval_digest
            else:
                body['expected_policy_revision'] = args.expected_policy_revision
        case 'installed-skill-auto-revision-policy':
            path = '/skill-library/' + parse.quote(args.version, safe='') + '/auto-revision-policy'
            if args.enabled is None:
                if args.expected_revision is not None:
                    parser.error('--expected-revision 需要同时指定 --enabled')
                path += '?' + parse.urlencode({'project_key': args.project_key})
            else:
                if args.expected_revision is None or args.expected_revision < 0:
                    parser.error('更新预授权需要 --expected-revision，先查询当前 revision')
                method = 'PUT'
                body = {'project_key': args.project_key, 'enabled': args.enabled == 'true',
                        'expected_revision': args.expected_revision}
        case 'installed-skill-bindings':
            path = '/installed-skill-bindings?' + parse.urlencode({'project_key': args.project_key})
        case 'enable-installed-skill':
            method, path = 'PUT', '/installed-skill-bindings'
            body = {'project_key': args.project_key, 'version': args.version, 'expected_version': args.expected_version}
        case 'rollback-installed-skill':
            method, path = 'POST', '/installed-skill-bindings/rollback'
            body = {'project_key': args.project_key, 'version': args.version, 'expected_version': args.expected_version}
        case 'disable-installed-skill':
            method, path = 'POST', '/installed-skill-bindings/disable'
            body = {'project_key': args.project_key, 'version': args.version}
        case 'attach-skill-rules':
            method, path = 'POST', '/skill-library/' + parse.quote(args.version, safe='') + '/acceptance-rules'
            body = {'path': str(args.path.expanduser().absolute())}
        case 'confirm-skill-trial':
            method, path = 'POST', '/skill-library/' + parse.quote(args.version, safe='') + '/confirm-trial'
            body = {'task_id': args.task_id, 'artifact_id': args.artifact_id, 'note': args.note, 'confirm': True}
        case 'restore-installed-skill':
            method, path = 'POST', '/skill-library/' + parse.quote(args.version, safe='') + '/restore'
        case 'uninstall-skill':
            method, path = 'DELETE', '/skill-library/' + parse.quote(args.version, safe='')
        case 'installed-skills':
            path = '/skill-library' + ('?include_removed=true' if args.include_removed else '')
        case 'installed-skill':
            path = '/skill-library/' + parse.quote(args.version, safe='')
        case 'skills':
            path = '/skills'
        case ('skill-observations' | 'import-skill-observations' | 'skill-observation-policy' | 'freeze-skill-trial' |
              'approve-skill-batch' | 'reject-skill-batch' | 'retry-skill-batch' | 'delete-skill-observation'):
            if args.command == 'skill-observations':
                path = '/skills/observations'
            elif args.command == 'import-skill-observations':
                method, path = 'POST', '/skills/observations/import'
                body = {'ticket_ids': args.ticket_ids}
            elif args.command == 'skill-observation-policy':
                path = '/skills/observation-policy'
                settings = {f'{flag}_enabled': getattr(args, flag) for flag in ('observe', 'extract', 'publish')
                            if getattr(args, flag) is not None}
                if settings:
                    method, body = 'PUT', settings
            elif args.command == 'freeze-skill-trial':
                method, path, timeout = 'POST', f'/skills/observation-batches/{args.id}/trial', PI_CALL_TIMEOUT + 15
                body = read_evaluation_json(args.trial, '评测清单')
            elif args.command == 'approve-skill-batch':
                method, path = 'POST', f'/skills/observation-batches/{args.id}/approve'
                body = {'evaluation_id': args.evaluation_id}
            elif args.command in ('reject-skill-batch', 'retry-skill-batch'):
                decision = args.command.split('-')[0]
                method, path = 'POST', f'/skills/observation-batches/{args.id}/{decision}'
            else:
                method, path = 'DELETE', f'/skills/observations/{args.id}'
            if args.project_key is not None:
                path += '?' + parse.urlencode({'project_key': args.project_key})
        case 'repair':
            path = '/repairs' if args.id is None else f'/repairs/{args.id}'
            if args.task_id is not None:
                path += '?' + parse.urlencode({'task_id': args.task_id})
        case 'repair-review-format':
            method, path = 'POST', '/repairs/review-format'
            timeout = (1 + 2 * SKILL_REPAIR_MAX_ROUNDS) * (PI_CALL_TIMEOUT + 15)
            body = json.loads(args.fixture.read_text()) | {'allow_public_evaluation': args.allow_public_evaluation}
        case 'verify-review-format':
            method, path = 'POST', f'/repairs/{args.id}/review-format-verification'
            timeout = 2 * (PI_CALL_TIMEOUT + 15)
            body = json.loads(args.fixture.read_text()) | {'allow_public_evaluation': args.allow_public_evaluation}
        case 'review-format':
            path = '/inbox/review-format'
        case 'approve-review-format' | 'rollback-review-format':
            method, path = 'PUT', '/inbox/review-format'
            body = {'repair_id': args.id if args.command == 'approve-review-format' else None}
        case 'acknowledge-repair':
            method, path = 'PUT', f'/repairs/{args.id}/acknowledgment'
        case 'persona' | 'persona-versions':
            path = '/persona' if args.command == 'persona' else '/persona/versions'
        case 'propose-persona':
            method, path, timeout = 'POST', '/persona/proposals', 195
            body = {'change': args.change}
        case 'set-persona':
            method, path = 'PUT', '/persona'
            try:
                config = json.loads(args.configuration.read_text(encoding='utf-8'))
                body = {key: config[key] for key in ('profile', 'reason')}
                if 'base_version' in config:
                    body['base_version'] = config['base_version']
            except (OSError, ValueError, KeyError, TypeError) as failure:
                parser.error(f'人格配置文件无效：{failure}')
        case 'rollback-persona':
            method, path = 'POST', f'/persona/rollback/{args.version}'
        case 'persona-bindings':
            path = '/persona/bindings'
        case 'bind-persona':
            method, path = 'POST', '/persona/bindings'
            body = {'scope_type': args.scope_type, 'scope_key': args.scope_key, 'version': args.version}
        case 'unbind-persona':
            method, path = 'DELETE', f'/persona/bindings/{args.scope_type}/{parse.quote(args.scope_key, safe="")}'
        case 'project-skill' | 'bind-project-skill' | 'unbind-project-skill':
            path = '/skills/project-binding'
            if args.command == 'bind-project-skill':
                method = 'PUT'
                body = {'project_key': args.project_key, 'skill_version': args.version}
            else:
                method = 'GET' if args.command == 'project-skill' else 'DELETE'
                path += '?' + parse.urlencode({'project_key': args.project_key})
        case 'runtime-authorize-skill-management':
            method, path = 'POST', f'/runtime/tasks/{args.id}/skill-management'
            body = read_evaluation_json(args.request, 'Skill 管理授权')
            body['confirm'] = True
        case 'runtime-skill-management':
            path = f'/runtime/tasks/{args.id}/skill-management'
        case 'runtime-submit':
            method, path = 'POST', '/runtime/tasks'
            body = {'prompt': args.prompt, 'mode': 'background' if args.background else 'interactive'}
            if args.start_paused:
                body['start_paused'] = True
            if args.no_completion_notification:
                body['notify_completion'] = False
            if args.model is not None:
                body['model_alias'] = args.model
            if args.skill_trial:
                if args.skill_scope != 'installed' or not args.skill_version or not args.skill_trial_criteria:
                    parser.error('试用须指定 installed 作用域、版本和 --skill-trial-criteria')
                body['skill_trial'] = True
                body['skill_trial_criteria'] = args.skill_trial_criteria
            if args.use_default_workflow:
                body['use_default_workflow'] = True
            if args.skill_version is not None:
                if args.skill_scope is None:
                    parser.error('--skill-version requires --skill-scope')
                body['skill_version'] = args.skill_version
            if args.skill_scope is not None:
                body['skill_scope'] = args.skill_scope
            if args.project_key is not None:
                body['project_key'] = args.project_key
            elif not args.background:
                body['project_key'] = str(Path.cwd())
            if args.reference:
                body['references'] = list(dict.fromkeys(str(path.expanduser().absolute()) for path in args.reference))
            if args.reference_configuration is not None:
                if not args.reference:
                    parser.error('--reference-configuration 必须与 --reference 一起使用')
                body['reference_configuration'] = args.reference_configuration
            if args.model_call_limit is not None:
                body['model_call_limit'] = args.model_call_limit
            if args.tool_call_limit is not None:
                body['tool_call_limit'] = args.tool_call_limit
            if args.tool_proposal_limit is not None:
                body['tool_proposal_limit'] = args.tool_proposal_limit
        case 'runtime-search':
            path = '/runtime/sessions/search?' + parse.urlencode({
                'q': args.query, 'project_key': args.project_key, 'limit': args.limit})
        case 'runtime-index':
            if args.status and args.maintenance:
                parser.error('索引状态查询和清理审计查询不能同时使用')
            if args.maintenance:
                if args.query or args.limit != 20:
                    parser.error('清理审计查询不接受关键词或结果数量，请只指定 --project-key 和 --maintenance')
                path = '/runtime/sessions/index/maintenance?' + parse.urlencode({'project_key': args.project_key})
            elif args.status:
                if args.query or args.limit != 20:
                    parser.error('索引状态查询不接受关键词或结果数量，请只指定 --project-key 和 --status')
                path = '/runtime/sessions/index/status?' + parse.urlencode({'project_key': args.project_key})
            else:
                path = '/runtime/sessions/index?' + parse.urlencode({
                    'q': args.query, 'project_key': args.project_key, 'limit': args.limit})
        case 'runtime-trace':
            path = f'/runtime/tasks/{args.id}/trace'
            if args.attempt_id is not None:
                path += f'?attempt_id={args.attempt_id}'
        case 'runtime-doctor':
            path = '/runtime/doctor'
        case 'runtime-diagnose':
            path = f'/runtime/tasks/{args.id}/diagnose'
        case 'runtime-handoff':
            method, path = 'POST', f'/runtime/tasks/{args.id}/repair-handoff'
        case 'runtime-propose-repair':
            method, path = 'POST', f'/runtime/tasks/{args.id}/repair-proposal'
            body = {'allow_model_repair': args.allow_model_repair}
            if args.repair_source:
                body['source_files'] = args.repair_source
            timeout = SKILL_REPAIR_MAX_ROUNDS * PI_CALL_TIMEOUT + 15
        case 'runtime-verify-repair':
            method, path = 'POST', f'/runtime/repairs/{args.id}/verify'
        case 'runtime-replay-repair':
            method, path = 'POST', f'/runtime/repairs/{args.id}/replay'
            timeout = 150
        case 'runtime-apply-repair':
            method, path = 'POST', f'/runtime/repairs/{args.id}/apply'
            body = {'approve': args.approve}
        case 'runtime-rollback-repair':
            method, path = 'POST', f'/runtime/repairs/{args.id}/rollback'
        case 'runtime-replay-applied':
            method, path = 'POST', f'/runtime/repairs/{args.id}/cli-replay'
            body = {'allow_cli_replay': args.allow_cli_replay}
            timeout = PI_CALL_TIMEOUT + 15
        case 'runtime-review-replay-output':
            method, path = 'POST', f'/runtime/repairs/{args.id}/output-review'
            body = {'attempt_id': args.attempt_id, 'artifact_id': args.artifact_id,
                    'verdict': args.verdict, 'note': args.note}
        case 'runtime-partial':
            path = f'/runtime/tasks/{args.id}/partial-response'
        case 'runtime-show' | 'runtime-status':
            path = f'/runtime/tasks/{args.id}'
        case 'runtime-budget':
            method, path = 'POST', f'/runtime/tasks/{args.id}/budget'
            body = {'expected_total': args.expected_total, 'total_limit': args.total_limit}
        case 'runtime-followup':
            method, path = 'POST', f'/runtime/tasks/{args.id}/followup'
            body = {'prompt': args.prompt}
            if args.reference:
                body['references'] = list(dict.fromkeys(str(path.expanduser().absolute()) for path in args.reference))
            if args.start_paused:
                body['start_paused'] = True
        case 'runtime-export':
            path = f'/runtime/tasks/{args.id}/artifacts/{args.artifact_id}'
        case 'runtime-accept':
            method, path = 'POST', f'/runtime/tasks/{args.id}/artifacts/{args.artifact_id}/accept'
        case 'runtime-review':
            if (args.one_shot or args.read_result or args.file) and not args.allow_model_review:
                parser.error('--one-shot / --read-result / --file 必须与 --allow-model-review 同用')
            if args.file and not args.read_result:
                parser.error('--file 须用 --read-result 指定本轮已核验的原材料')
            if args.compare_saved and args.allow_model_review and not (args.file and args.one_shot):
                parser.error('--compare-saved 送审须同时指定 --file 和 --one-shot')
            path = f'/runtime/tasks/{args.id}/artifacts/{args.artifact_id}/review'
            if args.compare_saved and args.saved:
                path += '?compare_saved=true'
            if args.allow_model_review:
                method, body = 'POST', {'allow_model_review': True}
                if args.compare_saved:
                    body['compare_saved'] = True
                if args.one_shot:
                    body['one_shot'] = True
                if args.read_result:
                    body['read_result_ids'] = args.read_result
                if args.file:
                    body['file_review'] = True
                timeout = PI_CALL_TIMEOUT + 15
        case 'runtime-confirm-workflow':
            method, path = 'PUT', f'/runtime/tasks/{args.id}/classification'
            body = {'workflow': args.workflow}
        case 'runtime-pause' | 'runtime-resume' | 'runtime-cancel' | 'runtime-recover' | 'runtime-revoke':
            method, path = 'POST', f'/runtime/tasks/{args.id}/{args.command.removeprefix("runtime-")}'
        case 'runtime-continue-output':
            method, path = 'POST', f'/runtime/tasks/{args.id}/continue-output?expected_model_call_id={args.expected_model_call_id}'
        case 'runtime-retry':
            method, path = 'POST', f'/runtime/tasks/{args.id}/retry'
            if args.expected_attempt_id is not None:
                path += f'?expected_attempt_id={args.expected_attempt_id}'
        case 'runtime-approve-write':
            method, path = 'POST', f'/runtime/tasks/{args.id}/approve-write/{args.tool_record_id}'
        case 'runtime-authorize':
            method, path = 'POST', f'/runtime/tasks/{args.id}/authorize'
            body = {'capabilities': args.capability, 'expires_at': args.expires_at}
            if args.skill_scripts is not None:
                body['skill_scripts'] = args.skill_scripts
            if args.renew:
                body['renew'] = True
            if args.read_file:
                body['read_files'] = [str(path.absolute()) for path in args.read_file]
            if args.write_root:
                body['write_roots'] = [str(path.absolute()) for path in args.write_root]
        case 'runtime-resolve':
            method, path = 'POST', f'/runtime/tasks/{args.id}/resolve'
            body = {'resolution': args.resolution}
            if args.tool_record_id is not None:
                body['tool_record_id'] = args.tool_record_id
        case 'skill':
            path = f'/skills/{parse.quote(args.version, safe="")}'
        case 'propose-skill':
            method, path = 'POST', '/skills'
            timeout = SKILL_REPAIR_MAX_ROUNDS * (PI_CALL_TIMEOUT + 15)
            body = {'ticket_ids': args.tickets, 'explicit_change': args.change, 'memory_ids': args.memory,
                    'allow_feedback_sharing': args.allow_feedback_sharing,
                    'trial': {'cases': json.loads(args.cases.read_text()), 'regression_ticket_ids': args.regression,
                              'allow_public_evaluation': args.allow_public_evaluation, 'real_holdouts': args.real_holdouts}}
        case 'evaluate-skill':
            method, path = 'POST', f'/skills/{parse.quote(args.version, safe="")}/evaluation'
            body = {'cases': json.loads(args.cases.read_text()), 'regression_ticket_ids': args.regression,
                    'allow_public_evaluation': args.allow_public_evaluation, 'real_holdouts': args.real_holdouts}
        case 'approve-skill' | 'reject-skill':
            method, path = 'PUT', f'/skills/{parse.quote(args.version, safe="")}/decision'
            body = {'decision': 'approve' if args.command == 'approve-skill' else 'reject',
                    'evaluation_id': getattr(args, 'evaluation', None)}
        case 'rollback-skill':
            method, path = 'POST', f'/skills/{parse.quote(args.version, safe="")}/rollback'
        case 'main-conversation-memory':
            if args.setting == 'selected' and not args.companion_id:
                parser.error('selected 需要指定 --companion-id。')
            if args.companion_id and (args.setting not in ('on', 'selected') or not args.expected_identity):
                parser.error('请先用 preferences 核对模型和偏好，再用 --expected-identity 指定接收模型。')
            if args.setting == 'preferences':
                path = '/main-conversation/memories/profile?view=companion'
            else:
                method, path = 'PUT', '/main-conversation/memories/sharing'
                body = {'enabled': args.setting != 'off', 'selected_only': args.setting == 'selected',
                        'expected_identity': args.expected_identity,
                        'companion_ids': args.companion_id or []}
        case 'share-memory':
            method, path = 'PUT', '/memories/sharing'
            body = {'enabled': args.setting == 'on'}
        case 'remember' | 'correct-memory':
            method, path = ('POST', '/memories') if args.command == 'remember' else ('PUT', f'/memories/{args.id}')
            body = {'key': args.key, 'text': args.text, 'kind': args.kind, 'expires_at': args.expires_at,
                    'scope': 'global' if args.scope == 'global' else str(Path(args.scope).resolve())}
        case 'confirm-memory' | 'disable-memory' | 'delete-memory':
            method, path = 'POST', f'/memories/{args.id}/{args.command.split("-")[0]}'
        case 'purge-memory':
            method, path, body = 'DELETE', f'/memories/{args.id}', {'confirmation': args.confirm}
    try:
        headers = {'Authorization': f'Bearer {token_file.read_text()}', 'Content-Type': 'application/json'}
        if args.command == 'runtime-chat':
            headers['X-Outpost-Entry'] = 'cli'
        opener = request.build_opener(request.ProxyHandler({}))

        def call_api(path, *, method='GET', body=None, timeout=15):
            if args.source != 'research':
                path += ('&' if '?' in path else '?') + parse.urlencode({'source': args.source})
            with opener.open(request.Request(f'http://127.0.0.1:{args.port}{path}',
                             data=json.dumps(body).encode() if body is not None else None,
                             headers=headers, method=method), timeout=timeout) as response:
                if method == 'DELETE' and getattr(response, 'status', None) == 204:
                    return {'deleted': True}
                return json.load(response)

        service_options = ('--state', str(state), '--port', str(args.port))
        if args.command == 'runtime-chat':
            runtime_chat(call_api, args.id, project_key=args.project_key, model_alias=args.model,
                         service_options=service_options,
                         directory_project=str(args.workspace_launch_directory or Path.cwd()), resume=args.resume,
                         continue_latest=args.continue_latest, fork_session=args.fork_session,
                         session_name=args.name, output_root=output_root, workspace_chat=args.workspace_chat,
                         unified_inbox=args.workspace_launch_directory is not None)
            return
        try:
            payload = call_api(path, method=method, body=body, timeout=timeout)
        except (url_error.URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as failure:
            prefix = ('PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai',
                      *service_options, '--source', args.source)
            if args.command == 'runtime-authorize-skill-management' and (
                not isinstance(failure, url_error.HTTPError) or failure.code == 429 or 500 <= failure.code < 600
            ):
                lookup = shell_join((*prefix, 'runtime-skill-management', str(args.id)))
                sys.exit(f'管理授权提交结果未确认，请先查询原任务请求，勿重复提交。\n{lookup}')
            if args.command in ('enable-installed-skill', 'disable-installed-skill', 'rollback-installed-skill') and (
                not isinstance(failure, url_error.HTTPError) or failure.code == 429 or 500 <= failure.code < 600
            ):
                lookup = shell_join((*prefix, 'installed-skill-bindings', args.project_key))
                sys.exit(f'项目 Skill 绑定提交结果未确认，请先查询该项目绑定，不要重复提交。\n{lookup}')
            if args.command in ('install-skill', 'install-github-skill', 'fork-personal-skill', 'confirm-skill-trial', 'attach-skill-rules', 'uninstall-skill', 'restore-installed-skill') and (
                not isinstance(failure, url_error.HTTPError)
                or failure.code == 429 or 500 <= failure.code < 600
            ):
                lookup = shell_join((*prefix, 'installed-skills'))
                sys.exit(f'Skill 安装提交结果未确认。请先查询安装列表，按来源和别名核对版本；未查到时也可能仍在处理，不要立即重复提交。\n{lookup}')
            if args.command == 'main-conversation' and method == 'POST' and not isinstance(failure, url_error.HTTPError):
                lookup = shell_join((*prefix, 'main-conversation'))
                sys.exit(f'主会话提交结果未确认。请先查看原会话，核对消息和回复是否已保存。\n{lookup}')
            if args.command == 'runtime-review' and method == 'POST' and not isinstance(failure, url_error.HTTPError):
                mode = ('--compare-saved',) if args.compare_saved else ()
                lookup = shell_join((*prefix, 'runtime-review', str(args.id), str(args.artifact_id), '--saved', *mode))
                sys.exit(f'独立审查提交结果未确认。请先查询已保存的审查意见。\n{lookup}')
            freeze_commands = ('freeze-skill-trial', 'freeze-skill-correction')
            repair_submissions = {
                'runtime-handoff': 'Harness 交接提交',
                'runtime-propose-repair': 'Harness 候选提交',
            }
            repair_actions = {
                'runtime-verify-repair': '候选结构检查',
                'runtime-replay-repair': '执行隔离回放',
                'runtime-apply-repair': '应用补丁',
                'runtime-rollback-repair': '回滚补丁',
                'runtime-replay-applied': '提交原任务复验',
                'runtime-review-replay-output': '提交复验产物验收',
            }
            task_actions = {
                'runtime-recover': ('接管任务', 'runtime-diagnose'),
                'runtime-resume': ('恢复任务', 'runtime-diagnose'),
                'runtime-resolve': ('工具确认提交', 'runtime-trace'),
                'runtime-retry': ('任务重试提交', 'runtime-show'),
                'runtime-continue-output': ('输出续写提交', 'runtime-show'),
                'runtime-followup': ('追问提交', 'runtime-show'),
                'runtime-budget': ('预算追加', 'runtime-show'),
                'runtime-accept': ('产物接受提交', 'runtime-show'),
                'runtime-approve-write': ('覆盖批准提交', 'runtime-show'),
            }
            revision_actions = {
                'resume-skill-revision': '续跑',
                'recheck-skill-revision': '补核查',
                'rollback-skill-revision': '回滚',
                'acknowledge-skill-revision': '确认',
            }
            if args.command not in ('retry-evaluation', 'score-evaluation', 'revise-skill', 'runtime-submit', 'recover-skill-revision-history', 'installed-skill-revision-budget', 'run-installed-skill-revision', 'revoke-installed-skill-revision', 'prepare-skill-revision-trial', 'freeze-skill-revision-materials', 'freeze-skill-revision-holdouts', 'compare-skill-revision-original', *freeze_commands,
                                    *repair_submissions, *repair_actions, *revision_actions, *task_actions) or (
                isinstance(failure, url_error.HTTPError) and failure.code != 429 and not 500 <= failure.code < 600
            ):
                raise
            if args.command in ('recover-skill-revision-history', 'installed-skill-revision-budget', 'run-installed-skill-revision', 'revoke-installed-skill-revision', 'prepare-skill-revision-trial', 'freeze-skill-revision-materials', 'freeze-skill-revision-holdouts', 'compare-skill-revision-original'):
                lookup = shell_join((*prefix, 'skill-revision', str(args.id), '--installed'))
                sys.exit(f'执行授权结果未确认，请先查询原修订，勿重复派发。\n{lookup}')
            if args.command == 'revise-skill':
                lookup = shell_join((*prefix, 'skill-revisions', *(['--task-id', str(args.task_id)] if args.installed else ['--project-key', args.project_key])))
                sys.exit(f'反馈提交结果未确认。请先核对该项目的最近修订。\n{lookup}')
            if args.command == 'runtime-submit':
                chat_options = ('--project-key', args.project_key) if args.project_key is not None else ()
                lookup = shell_join((*prefix, 'runtime-chat', *chat_options))
                command = '/tasks' if args.background else '/resume'
                sys.exit(f'任务提交结果未确认。请先打开交互 CLI，用 {command} 核对原任务是否已保存。\n{lookup}')
            if args.command in task_actions:
                action, query = task_actions[args.command]
                lookup = shell_join((*prefix, query, str(args.id)))
                if args.command == 'runtime-accept':
                    sys.exit(f'{action}结果未确认。请在 accepted_artifact_ids 中核对产物 #{args.artifact_id}。\n{lookup}')
                sys.exit(f'{action}结果未确认。请先核对原任务 {args.id} 的状态。\n{lookup}')
            if args.command in revision_actions:
                lookup = shell_join((*prefix, 'skill-revision', str(args.id)))
                action = revision_actions[args.command]
                sys.exit(f'{action}结果未确认。请先核对修订 {args.id}。\n{lookup}')
            if args.command in freeze_commands:
                query = ['skill-observations']
                if args.command == 'freeze-skill-trial':
                    if args.project_key is not None:
                        query += ['--project-key', args.project_key]
                    instruction = f'请先在 batches 中核对批次 {args.id} 是否已有 trial。'
                else:
                    instruction = '请先在 batches 中按 trial.correction_ticket_ids 核对提交的工单。'
                sys.exit(f'冻结结果未确认（{failure}）。{instruction}\n{shell_join((*prefix, *query))}')
            if args.command in repair_submissions:
                lookup = shell_join((*prefix, 'repair', '--task-id', str(args.id)))
                action = repair_submissions[args.command]
                sys.exit(f'{action}结果未确认。请先核对任务 {args.id} 的修复状态和已用轮次。\n{lookup}')
            if args.command in repair_actions:
                lookup = shell_join((*prefix, 'repair', str(args.id)))
                action = repair_actions[args.command]
                sys.exit(f'{action}结果未确认（{failure}）。请先核对修复 {args.id} 的状态和历史记录。\n{lookup}')
            lookup = shell_join((*prefix, 'evaluation', str(args.id)))
            if args.command == 'score-evaluation':
                sys.exit(f'评分提交结果未确认（{failure}）。请先查询原评测，在 scored 中核对案例 {args.case}。\n{lookup}')
            sys.exit(f'续跑结果未确认（{failure}）。请先查询原评测，有 continued_by 时即为续跑评测编号。\n{lookup}')
        if args.command == 'export':
            today = date.today()
            destination = args.destination or (output_root / args.source / str(today.year) / today.isoformat())
            print(json.dumps({'output': str(export_ticket(payload, destination))},
                             ensure_ascii=False, indent=2))
            return
        if args.command == 'export-evaluation':
            try:
                destination = args.destination or output_root / 'evaluations'
                score_prefix = ('PYTHONPATH=src', 'uv', 'run', '--locked', 'python', '-m', 'personal_ai',
                                *service_options, '--source', args.source)
                output = export_evaluation(payload, destination, score_prefix=score_prefix,
                                           include_case_inputs=args.include_case_inputs)
            except EvaluationReportExportError as failure:
                recovery = shell_join((*score_prefix, 'export-evaluation-report', str(args.id),
                                       '--destination', str(failure.packet.parent)))
                sys.exit(f'盲评材料已导出，可继续评分：{failure.packet}\n'
                         f'评测对照报告导出失败：{failure}\n修复写入问题后运行：\n{recovery}')
            except FileExistsError:
                sys.exit('评测导出目录已存在，未覆盖。请指定其他输出目录。')
            except (OSError, ValueError) as failure:
                sys.exit(f'无法导出盲评材料：{failure}')
            print(json.dumps({'output': str(output)}, ensure_ascii=False, indent=2))
            return
        if args.command == 'export-evaluation-report':
            try:
                destination = args.destination or output_root / 'evaluations'
                output = export_evaluation_report(payload, destination)
            except (OSError, ValueError) as failure:
                sys.exit(f'无法导出评测对照报告：{failure}')
            print(json.dumps({'output': str(output / 'evaluation-report.md'),
                              'json': str(output / 'evaluation-report.json')},
                             ensure_ascii=False, indent=2))
            return
        if args.command in ('export-skill-revision', 'export-skill-publication'):
            try:
                destination = args.destination or output_root / 'skill-revisions'
                output = (export_skill_publication if args.command == 'export-skill-publication' else export_skill_revision)(payload, destination)
            except FileExistsError:
                sys.exit('修订导出目录已存在，未覆盖。请指定其他输出目录。')
            except (OSError, ValueError) as failure:
                sys.exit(f'无法导出 Skill 修订记录：{failure}')
            print(json.dumps({'output': str(output), 'report': str(output / 'README.md')}, ensure_ascii=False, indent=2))
            return
        if args.command == 'runtime-export':
            try:
                destination = args.destination or output_root / 'runtime'
                output = export_runtime_artifact(payload, destination)
            except FileExistsError:
                sys.exit('目标文件已存在，未覆盖。请指定其他输出目录。')
            except (OSError, ValueError) as failure:
                sys.exit(f'无法导出 Runtime 产物：{failure}')
            print(json.dumps({'output': str(output)}, ensure_ascii=False, indent=2))
            return
        if args.command == 'runtime-partial':
            if payload['available']:
                print(f"任务 #{payload['task_id']} · 模型调用 #{payload['model_call_id']} · 未完成正文（输出达到上限，未验收）\n")
                print(payload['content'])
            else:
                print('没有已保存的未完成正文；旧记录或仅有推理输出的调用可能没有可见正文。')
        elif args.command == 'runtime-status':
            print(format_runtime_status(payload))
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
    except url_error.HTTPError as failure:
        message = f'API error {failure.code}'
        if (detail := http_error_detail(failure)) is not None:
            message += f': {detail}'
        sys.exit(message)
    except (OSError, url_error.URLError) as failure:
        sys.exit(f'Cannot contact local service: {failure}')


if __name__ == '__main__':
    main()
