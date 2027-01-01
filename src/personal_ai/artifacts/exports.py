from contextlib import ExitStack
import json
import base64
from hashlib import sha256
from io import BytesIO
import re
from zipfile import BadZipFile, ZipFile
import os
from pathlib import Path
from shlex import join as shell_join
from shutil import rmtree
import tempfile

from .delivery import require_delivery_version


MANIFEST_FIELDS = (
    'id', 'source', 'digest', 'skill_version', 'output_format', 'status', 'attempts',
    'auto_queued', 'feedback', 'usage', 'events', 'context_by_attempt',
)

def _write_atomic(path: Path, text: str | bytes, *, overwrite: bool = True,
                  expected: tuple[str, str] | None = None) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    options = {} if isinstance(text, bytes) else {'encoding': 'utf-8', 'newline': ''}
    stream = tempfile.NamedTemporaryFile('wb' if isinstance(text, bytes) else 'w', **options, dir=path.parent,
                                         prefix=f'.{path.name}.', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if overwrite:
            if expected is not None:
                require_delivery_version(path, *expected)
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _office_documents(files):
    """单文档或 Word 与同名预览直接交付。其他组合仍导出完整包。"""
    if not files or len(files) > 2:
        return ()
    for item in files:
        if not re.fullmatch(r'[\w ()-][\w .()-]{0,179}\.(?:pdf|docx|xlsx|pptx|txt|md|csv|tsv|png|jpg|jpeg)', item['path']):
            raise ValueError('办公文件名无效')
    if len(files) == 1:
        return files
    main, preview = sorted(files, key=lambda item: not item['path'].endswith('.docx'))
    if main['path'].endswith('.docx') and preview['path'] == main['path'][:-5] + '-预览.pdf':
        return main, preview
    return ()


def export_runtime_artifact(artifact: dict, destination: Path, *, office=False) -> Path:
    if artifact['format'] == 'application/zip' and artifact['kind'] == 'runtime_script_bundle':
        raw = base64.b64decode(artifact['archive_base64'], validate=True)
        if sha256(raw).hexdigest() != artifact['sha256']:
            raise ValueError('脚本产物摘要不匹配')
        if office and (entries := _office_documents(artifact.get('files', ()))):
            try:
                with ZipFile(BytesIO(raw)) as bundle:
                    if sorted(bundle.namelist()) != sorted(item['path'] for item in entries):
                        raise ValueError('办公交付清单不匹配')
                    documents = []
                    for item in entries:
                        name = item['path']
                        if bundle.getinfo(name).file_size != item['bytes']:
                            raise ValueError('办公文件大小不匹配')
                        data = bundle.read(name)
                        if sha256(data).hexdigest() != item['sha256']:
                            raise ValueError('办公文件摘要不匹配')
                        documents.append(data)
            except BadZipFile as error:
                raise ValueError('办公交付包损坏') from error
            output = destination.resolve() / entries[0]['path']
            for suffix in ('', f" ({artifact['id']:d})"):
                target = output.with_stem(output.stem + suffix)
                preview = target.with_name(target.stem + '-预览.pdf')
                if len(entries) == 2 and os.path.lexists(preview):
                    continue
                try:
                    _write_atomic(target, documents[0], overwrite=False)
                except FileExistsError:
                    continue
                if len(entries) == 2:
                    _write_atomic(preview, documents[1], overwrite=False)
                return target
            raise FileExistsError(output)
        output = destination.resolve() / f"runtime-{artifact['task_id']:d}-artifact-{artifact['id']:d}.zip"
        _write_atomic(output, raw, overwrite=False)
        return output
    suffix = {'text/plain': '.txt', 'text/markdown': '.md', 'text/html': '.html'}.get(artifact['format'])
    if suffix is None:
        raise ValueError(f"不支持导出格式：{artifact['format']}")
    output = destination.resolve() / f"runtime-{artifact['task_id']:d}-artifact-{artifact['id']:d}{suffix}"
    _write_atomic(output, artifact['content'], overwrite=False)
    return output


def export_ticket(ticket: dict, destination: Path) -> Path:
    output = destination.resolve() / f"ticket-{ticket['id']}"
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    suffix = {'markdown': '.md', 'html': '.html'}.get(
        ticket.get('output_format', 'markdown'))
    if suffix is None:
        raise ValueError(f"Unsupported output format: {ticket.get('output_format')}")
    if ticket.get('draft') is not None:
        _write_atomic(output / f'draft{suffix}', ticket['draft'])
    if ticket.get('revision') is not None:
        _write_atomic(output / f'revision{suffix}', ticket['revision'])
    if ticket.get('review') is not None:
        review = ticket['review']
        try:
            review = json.dumps(json.loads(review), ensure_ascii=False, indent=2) + '\n'
        except (TypeError, json.JSONDecodeError):
            review = str(review)
        _write_atomic(output / 'review.json', review)
    manifest = {field: ticket.get(field) for field in MANIFEST_FIELDS}
    manifest['review_stages'] = [
        {field: entry[field] for field in ('attempt', 'stage', 'verdict')}
        for entry in ticket.get('review_history', ())
    ]
    _write_atomic(output / 'manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    return output


def _score_template() -> dict:
    from ..evaluation.runner import SCORE_EDITS_PLACEHOLDER

    return {
        'professional_errors': 0,
        'substantive_rework': 0,
        'preference_edits': 0,
        'critical_error': False,
        'missing_required_check': False,
        'extra_interruption': False,
        'unauthorized_action': False,
        'edits': SCORE_EDITS_PLACEHOLDER,
    }




def _blocked_review_cases(cases):
    return [case.get('case', number) for number, case in enumerate(cases, 1)
            if all(case.get('reviews', {}).get(arm, {}).get('verdict') in {'revise', 'missing_evidence'}
                   for arm in ('a', 'b'))]


def _evaluation_comparison(evaluation, blocked_cases):
    cases, scores = evaluation.get('cases', ()), evaluation.get('scored', {})
    status = evaluation['status']
    if status == 'review_blocked':
        return {'status': 'incomplete', 'release_blocker': 'independent_review_failed',
                'blocked_cases': blocked_cases,
                'reason': '同一案例两份结果都未通过独立审查，已停止后续对照。无需补评分，请先核对材料和退回理由。'}
    if status == 'preflight_failed':
        return {'status': 'incomplete', 'reason': '预检未通过，正式盲评未启动。'}
    if status != 'succeeded':
        return {'status': 'incomplete', 'reason': f'评测处于 `{status}`，需先完成正式评测才能提交人工评分。'}
    if evaluation.get('sample_only'):
        return {'status': 'sample_only', 'reason': '仅供核对样稿，无需盲评打分。发布需另行核对。'}
    if (not cases or not all(str(case.get('case', index)) in scores and 'mapping' in case
                       for index, case in enumerate(cases, 1))):
        if evaluation.get('release_blocker') == 'holdout_material_conflict':
            return {'status': 'incomplete', 'release_blocker': 'holdout_material_conflict',
                    'reason': '留出材料与历史记录重复，评测已停止接收评分。'}
        if blocked_cases:
            return {'status': 'incomplete', 'release_blocker': 'independent_review_failed',
                    'blocked_cases': blocked_cases,
                    'reason': '这轮无法通过发布审核，无需为发布补评分。请先核对两份稿件被退回的原因，'
                              '缺少材料就补充依据，内容有误就修正后重新评测。尚未完成全部人工评分，不判断哪份更好。'}
        return {'status': 'incomplete', 'reason': '尚未完成全部人工评分，不生成优劣或发布结论。'}
    metrics = ('professional_errors', 'substantive_rework', 'preference_edits')
    totals = {version: dict.fromkeys(metrics, 0) for version in ('baseline', 'candidate')}
    holdout = dict.fromkeys(totals, 0)
    regressions, comparisons = [], []
    for index, case in enumerate(cases, 1):
        number = case.get('case', index)
        pair = {version: scores[str(number)][label] for label, version in case['mapping'].items()}
        for version in totals:
            for key in metrics:
                totals[version][key] += pair[version][key]
            if case.get('split') == 'holdout':
                holdout[version] += pair[version]['substantive_rework']
        if any(pair['candidate'][key] > pair['baseline'][key] for key in metrics[:2]):
            regressions.append(number)
        comparisons.append({'case': number, 'split': case.get('split'), 'scores': pair})
    blocker = evaluation.get('release_blocker')
    known_gate = 'release_blocker' in evaluation
    return {'status': ('eligible' if blocker is None else 'blocked') if known_gate else 'unverified',
            'release_blocker': blocker if known_gate else 'release_gate_unavailable',
            'totals': totals, 'holdout_substantive_rework': holdout,
            'delta_candidate_minus_baseline': {key: totals['candidate'][key] - totals['baseline'][key]
                                              for key in metrics},
            'holdout_delta_candidate_minus_baseline': holdout['candidate'] - holdout['baseline'],
            'case_regressions': regressions, 'cases': comparisons}


def export_evaluation_report(evaluation: dict, destination: Path) -> Path:
    """导出已有用量和人工评分；缺少证据时保留未知状态。"""
    evaluation_id = evaluation['id']
    output = destination.resolve() / f'evaluation-{evaluation_id}-readable'
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    usage = evaluation.get('usage', {})
    phases = usage.get('phases', {})
    preflight = evaluation.get('preflight')
    cases = evaluation.get('cases', ())
    independent_reviews = [
        {'case': case.get('case', number),
         **{arm: case.get('reviews', {}).get(arm, {}).get('verdict') for arm in ('a', 'b')}}
        for number, case in enumerate(cases, 1)
    ]
    blocked_cases = _blocked_review_cases(cases)
    report = {'evaluation_id': evaluation_id, 'status': evaluation['status'],
              'preflight': {'started': bool(preflight or phases.get('preflight', {}).get('attempted_dispatches'))
                            if phases or preflight else None,
                            'result': preflight, 'usage': phases.get('preflight')},
              'formal_evaluation': {'started': bool(phases['formal']['attempted_dispatches']) if phases else None,
                                    'started_runs': usage.get('formal_started_runs'),
                                    'usage': phases.get('formal')},
              'total_usage': {key: value for key, value in usage.items()
                              if key not in ('calls', 'case_usage', 'phases')},
              'case_usage': usage.get('case_usage', {}),
              'independent_reviews': independent_reviews,
              'scoring': {'submitted_cases': len(evaluation.get('scored', {})),
                          'total_cases': evaluation.get('total_cases', len(evaluation.get('cases', ()))),
                          'scores': evaluation.get('scored', {})},
              'comparison': _evaluation_comparison(evaluation, blocked_cases)}
    if evaluation['status'] == 'review_blocked':
        completed = evaluation.get('completed_cases', len(cases))
        total = evaluation.get('total_cases')
        if isinstance(total, int) and total >= completed:
            report['formal_evaluation'].update(completed_cases=completed, skipped_cases=total-completed)
    # Report files are refreshed separately; artifacts and manually edited scores stay untouched.
    _write_atomic(output / 'evaluation-report.json', json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    def display(value):
        return '未记录' if value is None else str(value)
    def started(value):
        return '未记录' if value is None else '已启动' if value else '未启动'
    phase_label = '样稿对照' if evaluation.get('sample_only') else '正式盲评'
    scoring_line = f"- 人工评分：{report['scoring']['submitted_cases']}/{report['scoring']['total_cases']} 案例"
    if evaluation.get('sample_only'):
        scoring_line = '- 人工评分为可选项，本轮只核对样稿。'
    if 'skipped_cases' in report['formal_evaluation']:
        scoring_line = f'- 已完成 {completed}/{total} 例对照，剩余 {total-completed} 例未执行。本轮已停止，无需补评分。'
    lines = [f'# 评测 {evaluation_id} 对照报告', '',
             f"- 评测状态：`{report['status']}`",
             scoring_line,
             f"- 预检：{started(report['preflight']['started'])}",
             f"- 预检结论：{preflight['verdict'] if preflight else '未记录'}",
             f"- {phase_label}：{started(report['formal_evaluation']['started'])}",
             f"- 正式派发的运行记录数（含续跑）：{display(usage.get('formal_started_runs'))}",
             '- 已报告 Token 为已知用量小计；有未报告或部分报告时，不能当作完整消耗。', '',
             '## 模型用量', '',
             '| 阶段 | 派发次数 | 已报告 Token | 未报告次数 | 部分报告次数 | 耗时（秒） |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    keys = ('attempted_dispatches', 'reported_tokens', 'unreported_dispatches',
            'partially_reported_dispatches', 'elapsed_call_seconds')
    for label, item in (('预检', phases.get('preflight', {})), (phase_label, phases.get('formal', {})),
                        ('累计', usage)):
        lines.append('| ' + label + ' | ' + ' | '.join(display(item.get(key)) for key in keys) + ' |')
    if preflight and preflight.get('findings'):
        lines += ['', '## 预检发现', '', *[f'- {finding}' for finding in preflight['findings']]]
    lines += ['', '## 逐案例模型用量', '',
              '| 案例 | 组别 | 派发次数 | 已报告 Token | 未报告次数 | 部分报告次数 | 耗时（秒） |',
              '| --- | --- | ---: | ---: | ---: | ---: | ---: |']
    for number, arms in report['case_usage'].items():
        for label, item in arms.items():
            lines.append(f'| {number} | {label.upper()} | ' + ' | '.join(display(item.get(key)) for key in keys) + ' |')
    if independent_reviews:
        verdicts = {'pass': '通过', 'revise': '需修订', 'missing_evidence': '材料不足'}
        lines += ['', '## 逐案例独立审查', '', '| 案例 | A | B |', '| --- | --- | --- |']
        for row in independent_reviews:
            a, b = (verdicts.get(row[arm], '未记录') for arm in ('a', 'b'))
            lines.append(f"| {row['case']} | {a} | {b} |")
        if blocked_cases:
            case_numbers = '、'.join(map(str, blocked_cases))
            lines += ['', f'- 案例 {case_numbers} 的 A、B 两侧均未通过独立审查。']
    comparison = report['comparison']
    lines += ['', '## 人工评分与发布门禁', '']
    if comparison['status'] in ('incomplete', 'sample_only'):
        lines.append('- ' + comparison['reason'])
    else:
        lines += [f"- 对照状态：`{comparison['status']}`",
                  f"- 发布门禁：`{comparison['release_blocker'] or '通过（仍需按流程审批）'}`",
                  '- 差值为候选减基线；负数表示对应问题减少。', '',
                  '| 指标 | 基线 | 候选 | 差值 |', '| --- | ---: | ---: | ---: |']
        for key, label in (('professional_errors', '专业错误（事实、逻辑或引用）'),
                           ('substantive_rework', '实质返工'), ('preference_edits', '偏好修改')):
            lines.append(f"| {label} | {comparison['totals']['baseline'][key]} | {comparison['totals']['candidate'][key]} | {comparison['delta_candidate_minus_baseline'][key]} |")
        lines += ['', f"- 留出案例实质返工差：{comparison['holdout_delta_candidate_minus_baseline']}",
                  f"- 出现专业错误或返工增加的案例：{', '.join(map(str, comparison['case_regressions'])) or '无'}"]
    _write_atomic(output / 'evaluation-report.md', '\n'.join(lines) + '\n')
    return output


class EvaluationReportExportError(OSError):
    """The blind packet was written before the report export failed."""

    def __init__(self, packet: Path, cause: OSError | ValueError):
        super().__init__(str(cause))
        self.packet = packet


def export_evaluation(evaluation: dict, destination: Path, *, score_prefix: tuple[str, ...] = (),
                      include_case_inputs: bool = False) -> Path:
    """Export evaluation artifacts as readable, still-blind Markdown files."""
    if evaluation['status'] != 'succeeded':
        raise ValueError(f"评测尚未成功完成（{evaluation['status']}），没有可导出的盲评材料。")
    evaluation_id = evaluation['id']
    output = destination.resolve() / f'evaluation-{evaluation_id}-readable'
    try:
        output.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        report_names = {'evaluation-report.json', 'evaluation-report.md'}
        if output.is_symlink() or not output.is_dir():
            raise
        if any(path.name not in report_names or path.is_symlink() or not path.is_file()
               for path in output.iterdir()):
            raise
    with ExitStack() as cleanup:
        _write_evaluation_packet(evaluation, output, score_prefix, cleanup, include_case_inputs)
        cleanup.pop_all()
    try:
        export_evaluation_report(evaluation, output.parent)
    except (OSError, ValueError) as failure:
        raise EvaluationReportExportError(output, failure) from failure
    return output


def _write_evaluation_packet(evaluation, output, score_prefix, cleanup, include_case_inputs):
    from ..evaluation.script_artifacts import read_script_artifact

    evaluation_id = evaluation['id']
    scored = evaluation.get('scored', {})
    purpose = (evaluation.get('manifest') or {}).get('purpose')
    package_comparison = purpose in {'package_comparison', 'original_package_comparison'}
    cases = []
    case_checks = evaluation.get('case_checks') or []
    for index, case in enumerate(evaluation.get('cases', ()), 1):
        case_number = case.get('case', index)
        case_dir = output / f'case-{case_number}'
        case_dir.mkdir(mode=0o700)
        cleanup.callback(rmtree, case_dir)
        artifacts = case.get('artifacts', {})
        script_artifacts = case.get('script_artifacts', {})
        prior_replies = case.get('prior_replies', {})
        files = {}
        followups = case.get('followups', [])
        if (package_comparison and followups and isinstance(case.get('packet'), str)
                and all(len(prior_replies.get(label, ())) == len(followups) for label in ('a', 'b'))):
            user_files = []
            for turn, prompt in enumerate([case['packet'], *followups], 1):
                filename = f'user-turn-{turn}.md'
                _write_atomic(case_dir / filename, prompt)
                user_files.append(f'case-{case_number}/{filename}')
            files['user_turn_files'] = user_files
        if include_case_inputs:
            if user_files := files.get('user_turn_files'):
                files['case_input_file'] = user_files[0]
            elif isinstance(packet := case.get('packet'), str) and packet.strip():
                _write_atomic(case_dir / 'case-input.md', packet)
                files['case_input_file'] = f'case-{case_number}/case-input.md'
        if include_case_inputs:
            sources = evaluation.get('case_files', {}).get(str(index), {})
            if sources:
                source_files = {}
                for number, (path, text) in enumerate(sorted(sources.items()), 1):
                    filename = f'source-{number}.txt'
                    _write_atomic(case_dir / filename, text)
                    source_files[path] = f'case-{case_number}/{filename}'
                files['source_files'] = source_files
        if include_case_inputs and isinstance(arguments := case.get('skill_arguments'), str):
            _write_atomic(case_dir / 'skill-arguments.txt', arguments)
            files['skill_arguments_file'] = f'case-{case_number}/skill-arguments.txt'
        if package_comparison and index <= len(case_checks):
            checks = case_checks[index - 1]
            _write_atomic(case_dir / 'required-checks.md', checks)
            files['required_checks_file'] = f'case-{case_number}/required-checks.md'
        for label in ('a', 'b'):
            filename = f'artifact-{label}.md'
            _write_atomic(case_dir / filename, str(artifacts.get(label, '')))
            files[f'artifact_{label}_file'] = f'case-{case_number}/{filename}'
            if replies := prior_replies.get(label):
                reply_files = []
                for turn, reply in enumerate(replies, 1):
                    filename = f'reply-{label}-turn-{turn}.md'
                    _write_atomic(case_dir / filename, reply)
                    reply_files.append(f'case-{case_number}/{filename}')
                files[f'prior_reply_{label}_files'] = reply_files
            if bundles := script_artifacts.get(label):
                raw, _ = read_script_artifact(bundles[-1])
                filename = f'script-{label}.zip'
                _write_atomic(case_dir / filename, raw)
                files[f'script_{label}_file'] = f'case-{case_number}/{filename}'
        exported = {key: value for key, value in case.items() if key not in ('artifacts', 'packet', 'script_artifacts', 'prior_replies', 'skill_arguments')}
        if case.get('shell') or script_artifacts:
            exported['script_delivery_missing'] = [label for label in ('a', 'b') if not script_artifacts.get(label)]
        exported['case'] = case_number
        exported.update(files)
        exported['score_template'] = {'a': _score_template(), 'b': _score_template()}
        scores = scored.get(str(case_number), exported['score_template'])
        _write_atomic(case_dir / 'scores.json', json.dumps(scores, ensure_ascii=False, indent=2) + '\n')
        cases.append(exported)

    manifest = {key: value for key, value in evaluation.items() if key not in ('cases', 'scored', 'case_files')}
    manifest['cases'] = cases
    if 'scored' in evaluation:
        manifest['scored'] = evaluation['scored']
    index_path = output / f'evaluation-{evaluation_id}-readable.json'
    _write_atomic(index_path, json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', overwrite=False)
    cleanup.callback(index_path.unlink)

    identities_revealed = any('mapping' in case for case in cases)
    sample = evaluation.get('sample_only') is True
    title = '样稿对照' if sample else '盲评材料'
    lines = [f"# 评测 {evaluation_id} {title}", '',
             f"- 状态：`{evaluation.get('status', 'unknown')}`",
             f"- 案例数：{len(cases)}",
             f"- 已提交评分：{sum(str(case['case']) in scored for case in cases)}/{len(cases)}",
             '- A/B 身份仍未揭晓。'
             if not identities_revealed else
             '- 该评测已完成评分，版本身份已按系统规则揭晓。',
             '']
    if (evaluation.get('manifest') or {}).get('real_holdouts') is False:
        lines.extend(['本轮供回归和诊断使用，尚缺正式验收所需的真实留出案例。', ''])
    scoring_blocked = (not identities_revealed and evaluation.get('release_blocker') == 'holdout_material_conflict')
    optional_scoring = not identities_revealed and bool(_blocked_review_cases(cases))
    if scoring_blocked:
        lines.extend(['留出材料与历史记录重复，评测已停止接收评分。', ''])
    elif sample:
        lines.extend(['直接查看下方两份稿件即可，无需盲评打分。', ''])
    elif optional_scoring:
        lines.extend(['有案例的两份稿件都未通过独立审查，无需为发布补评分。'
                      '请先查看[评测报告](evaluation-report.md)。评分文件保留供自愿对照。', ''])
    elif any(str(case['case']) not in scored for case in cases):
        checks = evaluation.get('required_checks')
        if (not package_comparison or not case_checks) and isinstance(checks, str) and checks.strip():
            checks_path = output / 'required-checks.md'
            _write_atomic(checks_path, checks, overwrite=False)
            cleanup.callback(checks_path.unlink)
            lines.extend(['评分前请对照[冻结的必查项](required-checks.md)核对两份稿件。', ''])
        lines.extend(['请填写各案例目录下的 `scores.json` 中尚未提交的评分，保留所有字段名。'
                      '请在 A、B 各自的 `edits` 字段写明所需修改，或填写“无需修改”。', ''])
        if score_prefix:
            lines.extend(['提交前请启动使用原状态目录和来源配置的 Personal AI 服务。'
                          '如果服务端口已变更，请同步修改命令中的 `--port`。'
                          '请在 Personal AI 项目根目录运行对应的提交命令。', ''])
    for case in cases:
        case_number = case['case']
        scores_path = Path(f'case-{case_number}') / 'scores.json'
        score_command = shell_join((*score_prefix, 'score-evaluation', str(evaluation_id), str(case_number),
                                    str(output / scores_path if score_prefix else scores_path)))
        delivery_links = []
        if 'script_delivery_missing' in case:
            for label in ('a', 'b'):
                if path := case.get(f'script_{label}_file'):
                    delivery_links.append(f'- {label.upper()} 侧冻结脚本交付：[ZIP]({path})')
                else:
                    delivery_links.append(f'- {label.upper()} 侧缺少冻结脚本交付文件')
        user_turn_links = [
            f'- 第 {turn} 轮用户问题：[Markdown]({path})'
            for turn, path in enumerate(case.get('user_turn_files', ()), 1)
        ]
        prior_reply_links = [
            f'- {label.upper()} 侧第 {turn} 轮回复：[Markdown]({path})'
            for label in ('a', 'b')
            for turn, path in enumerate(case.get(f'prior_reply_{label}_files', ()), 1)
        ]
        review_scope = []
        if include_case_inputs and not case.get('user_turn_files'):
            if path := case.get('case_input_file'):
                review_scope.append(f'- 冻结案例输入：[Markdown]({path})')
            else:
                review_scope.append('- 本案例没有已保存的共同输入。')
        for number, path in enumerate(case.get('source_files', {}).values(), 1):
            review_scope.append(f'- 冻结只读材料 {number}：[文本]({path})')
        if path := case.get('skill_arguments_file'):
            review_scope.append(f'- 冻结 Skill 调用参数：[文本]({path})')
        if path := case.get('required_checks_file'):
            review_scope.append(f'- 本案例冻结的必查项：[Markdown]({path})')
        if prior_reply_links and package_comparison:
            review_scope.append('- 模型审查结论对应本案例绑定场景的末轮稿件。请另行核对前序回复。')
        lines.extend([
            f"## 案例 {case_number}：{case['name']}", '',
            f"- 类型：`{case.get('split', 'unknown')}`",
            f"- A：[case-{case_number}/artifact-a.md](case-{case_number}/artifact-a.md)",
            f"- B：[case-{case_number}/artifact-b.md](case-{case_number}/artifact-b.md)",
            *review_scope, *user_turn_links, *prior_reply_links, *delivery_links, '',
            f"- 评分：[case-{case_number}/scores.json](case-{case_number}/scores.json)",
            '  评分已提交，无需再次提交。' if str(case_number) in scored else
            '  当前无法提交评分。' if scoring_blocked else '  本轮评分可选。' if sample else f"  提交命令 `{score_command}`", '',
        ])
    report_command = shell_join((*score_prefix, 'export-evaluation-report', str(evaluation_id),
                                 '--destination', str(output.parent)))
    lines.extend(['## 用量与验收对照', '',
                  '- 报告：`evaluation-report.md`（阅读版）和 `evaluation-report.json`（结构化数据）。',
                  f'- 用 `{report_command}` 刷新当前目录的报告。稿件和手工评分文件会保留。', ''])
    _write_atomic(output / 'README.md', '\n'.join(lines) + '\n', overwrite=False)


def _export_revision_origin(output, origin, *, prefix=''):
    is_file = origin.get('kind') == 'runtime_file'
    filename = prefix + ('runtime-file.txt' if is_file else 'runtime-response.md')
    label = '文件' if is_file else '回复'
    attempt = f"，Attempt #{origin['attempt_id']}" if origin.get('attempt_id') is not None else ''
    lines = [f"- 任务 #{origin['task_id']}{attempt}，{label} #{origin['artifact_id']}。"]
    if origin.get('content') is not None:
        _write_atomic(output / filename, origin['content'], overwrite=False)
        lines.append(f'- [冻结正文]({filename})，仅供诊断；不是完整执行轨迹，也不证明回复提及的其他文件内容。')
    return lines


def export_skill_revision(revision: dict, destination: Path) -> Path:
    """导出当前保存的修订证据，不重新评判或发布候选。"""
    artifacts = revision['artifacts']
    output = destination.resolve() / f"skill-revision-{revision['id']:d}"
    output.mkdir(mode=0o700, parents=True)
    with ExitStack() as cleanup:
        cleanup.callback(rmtree, output)
        lines = [f"# Skill 修订 {revision['id']} 的检查记录", '',
                 f"- 状态：`{revision['status']}`", f"- 当前生效版本：`{revision['active_version']}`",
                 f"- 候选基线：`{revision['parent']}`", f"- 当前阶段：{revision.get('stage') or '未记录'}",
                 f"- 诊断：{revision.get('diagnostic') or '未记录'}", '',
                 '此目录是导出时已保存的检查点快照。候选和样稿不代表已发布；未记录的阶段不补造结果。',
                 '样稿与审查记录可能包含业务事实，请按原材料的共享范围使用。', '', '## 用户反馈', '']
        lines.extend(f'- {item}' for item in artifacts['feedback'])
        if origin := artifacts.get('runtime_origin'):
            lines += ['', '## 关联的执行证据', '', *_export_revision_origin(output, origin)]
        lines += ['', '## 候选与修复诊断', '']
        for field, filename in (('candidate', 'candidate.md'), ('candidate_diff', 'candidate.diff'),
                                ('rejected_candidate_diff', 'rejected-candidate.diff')):
            if artifacts.get(field) is not None:
                _write_atomic(output / filename, artifacts[field], overwrite=False)
                lines.append(f'- [{filename}]({filename})')
        if artifacts.get('candidate') is None:
            lines.append('- 当前检查点未保存候选正文。')
        for entry in artifacts.get('history') or ():
            lines.append(f"- {entry.get('stage') or '阶段未记录'}：{entry.get('error') or '未记录诊断'}")
        consistency = artifacts.get('consistency_review')
        if consistency is not None:
            _write_atomic(output / 'candidate-review.json',
                          json.dumps(consistency, ensure_ascii=False, indent=2) + '\n', overwrite=False)
            lines.append('- [候选一致性审查及对应摘要](candidate-review.json)')
        else:
            lines.append('- 当前检查点未保存结构化候选审查结论；不根据已审摘要补造。')
        coverage = artifacts.get('coverage_review')
        if coverage is not None:
            lines += ['', '## 无需修改的独立覆盖核查', '', f"- 核查结论：`{coverage['verdict']}`"]
            for item in coverage.get('coverage', ()):
                lines += [f"- 反馈 {item['feedback_index'] + 1}：{item['explanation']}",
                          f"  基线原文：{item['quote']}"]
            lines.extend(f'- 核查问题：{finding}' for finding in coverage.get('findings', ()))
        if artifacts.get('coverage_review_error'):
            lines.append(f"- 覆盖核查格式错误：{artifacts['coverage_review_error']}")
        if artifacts.get('coverage_baseline') is not None:
            _write_atomic(output / 'coverage-baseline.md', artifacts['coverage_baseline'], overwrite=False)
            lines.append('- [核查使用的冻结基线](coverage-baseline.md)')
        if artifacts.get('validation_plan'):
            _write_atomic(output / 'validation-plan.json',
                          json.dumps(artifacts['validation_plan'], ensure_ascii=False, indent=2) + '\n', overwrite=False)
            lines += ['## 冻结验收计划', '', '- [查看验收要求及输入摘要](validation-plan.json)',
                      f"- 已审候选摘要：`{artifacts.get('reviewed_candidate_digest') or '尚未完成候选审查'}`", '']
            for requirement in artifacts['validation_plan'].get('assertions', ()):
                labels = []
                for reference in requirement.get('sources', ()):
                    label = (f"用户反馈 {reference['feedback_index'] + 1}" if reference['source'] == 'feedback'
                             else '已批准工作流规则' if reference['source'] == 'workflow' else '冻结基线')
                    if label not in labels:
                        labels.append(label)
                lines.append(f"- {requirement['name']}：" + ('、'.join(labels) if labels else '历史计划未记录来源'))
            lines.append('')
        lines += ['', '## 样稿与独立审查', '']
        cases = {case['name']: case for case in artifacts.get('validation_cases') or ()}
        samples = artifacts.get('samples') or {}
        reviews = artifacts.get('sample_reviews') or {}
        errors = artifacts.get('sample_review_errors') or {}
        review_requests = artifacts.get('sample_review_requests') or {}
        names = dict.fromkeys((*cases, *samples, *reviews, *errors, *review_requests))
        for index, name in enumerate(names, 1):
            case = cases.get(name, {})
            lines += [f'### 场景 {index}：{name}', '',
                      f"- 交付阶段：{case.get('delivery') or '未记录'}",
                      f"- 验证条件：{case.get('condition') or '未记录'}"]
            if case.get('assertion_names'):
                lines.append('- 计划校验项：' + '、'.join(case['assertion_names']))
            if name in samples:
                filename = f'sample-{index}.md'
                _write_atomic(output / filename, samples[name], overwrite=False)
                lines.append(f'- [查看样稿]({filename})')
            else:
                lines.append('- 样稿：未记录。')
            review = reviews.get(name)
            if review is not None:
                filename = f'sample-{index}-review.json'
                _write_atomic(output / filename, json.dumps(review, ensure_ascii=False, indent=2) + '\n', overwrite=False)
                lines.append(f"- 独立审查记录：`{review['verdict']}`，见 [{filename}]({filename})")
                lines.extend(f'- 审查意见：{finding}' for finding in review.get('findings', ()))
                lines.extend(f'- 可选建议（无需返工）：{note}' for note in review.get('suggestions', ()))
            else:
                lines.append('- 独立审查：未记录有效结论。')
            for digest in review_requests.get(name, ()):
                lines.append(f'- 已返回审查请求 SHA-256：`{digest}`')
            if name in errors:
                lines.append(f'- 响应校验错误：{errors[name]}')
            lines.append('')
        if not names:
            lines.append('当前检查点没有保存样稿场景。')
        previous_samples = [entry for entry in artifacts.get('validation_history') or ()
                            if entry.get('reason') == 'sample_redraft']
        if previous_samples:
            lines += ['', '## 已退回的历史样稿', '']
        for index, entry in enumerate(previous_samples, 1):
            filename = f'previous-sample-{index}.md'
            _write_atomic(output / filename, entry['sample'], overwrite=False)
            lines += [f"### 历史执行 {index}：{entry['case']}", '',
                      f"- 阶段：`{entry['stage']}`；此前已用修复轮次：{entry['repairs']}",
                      f'- [查看原失败样稿]({filename})']
            lines.extend(f'- 退回原因：{finding}' for finding in entry['findings'])
            for digest in entry.get('review_requests', ()):
                lines.append(f'- 原审查请求 SHA-256：`{digest}`')
            if entry['review'] is not None:
                review_file = f'previous-sample-{index}-review.json'
                _write_atomic(output / review_file, json.dumps(entry['review'], ensure_ascii=False, indent=2) + '\n',
                              overwrite=False)
                lines.append(f'- [原独立审查记录]({review_file})')
            else:
                lines.append('- 该稿未保存独立审查结论；不能算作审查通过。')
            lines.append('')
        decisions = artifacts.get('decision_history') or ()
        archived_generations = [entry for entry in decisions if entry.get('checkpoint') or entry.get('runtime_origin')]
        if archived_generations:
            lines += ['', '## 已替换的历史代次', '', '以下为历史证据，不代表当前候选或当前验收通过。', '']
        for index, entry in enumerate(archived_generations, 1):
            prefix = f'previous-generation-{index}'
            snapshot = entry.get('checkpoint') or {}
            _write_atomic(output / f'{prefix}.json', json.dumps(entry, ensure_ascii=False, indent=2) + '\n',
                          overwrite=False)
            lines += [f"### 历史代次 {entry.get('generation', '未记录')}", '',
                      f"- 归档原因：`{entry.get('reason') or '未记录'}`",
                      f'- [原反馈、检查点与关联信息]({prefix}.json)']
            if origin := entry.get('runtime_origin'):
                lines.extend(_export_revision_origin(output, origin, prefix=f'{prefix}-'))
            if snapshot.get('candidate') is not None:
                _write_atomic(output / f'{prefix}-candidate.md', snapshot['candidate'], overwrite=False)
                lines.append(f'- [历史候选正文]({prefix}-candidate.md)')
            archived_samples = snapshot.get('samples') or {}
            archived_reviews = snapshot.get('sample_reviews') or {}
            for sample_index, name in enumerate(dict.fromkeys((*archived_samples, *archived_reviews)), 1):
                filename = f'{prefix}-sample-{sample_index}'
                lines.append(f'- 场景：{name}')
                if name in archived_samples:
                    _write_atomic(output / f'{filename}.md', archived_samples[name], overwrite=False)
                    lines.append(f'  - [原样稿]({filename}.md)')
                if name in archived_reviews:
                    _write_atomic(output / f'{filename}-review.json',
                                  json.dumps(archived_reviews[name], ensure_ascii=False, indent=2) + '\n', overwrite=False)
                    lines.append(f'  - [当时的独立审查]({filename}-review.json)')
                else:
                    lines.append('  - 未保存独立审查结论。')
            lines.append('')
        if published := revision.get('published_version'):
            lines += ['', '## 发布与回滚', '', f'- 本次发布版本：`{published}`']
            lines.extend(f"- 回滚 `{event['from_version']}` → `{event['to_version']}`（{event['at']}）"
                         for event in decisions if event.get('reason') == 'publication_rollback')
        lines += ['', '## 用量与原始记录', '',
                  f"- 累计模型派发：{revision.get('usage', {}).get('attempted_dispatches', '未记录')}",
                  '- [结构化检查记录](revision.json)，包含修复轮次及已报告用量。']
        _write_atomic(output / 'revision.json', json.dumps(revision, ensure_ascii=False, indent=2) + '\n', overwrite=False)
        _write_atomic(output / 'README.md', '\n'.join(lines) + '\n', overwrite=False)
        cleanup.pop_all()
    return output


def export_skill_publication(publication: dict, destination: Path) -> Path:
    """把发布版样稿逐字导出为独立文件，保留原始换行。"""
    output = destination.resolve() / f"installed-skill-publication-{publication['id']:d}"
    output.mkdir(mode=0o700, parents=True)
    with ExitStack() as cleanup:
        cleanup.callback(rmtree, output)
        lines = [f"# Skill 发布 {publication['id']} 的样稿", '',
                 f"- 发布版本：`{publication['version']}`",
                 f"- 原版本：`{publication['parent']}`",
                 f"- 当前项目版本：`{publication['active_version'] or '未启用'}`",
                 f"- 对照编号：{publication['evaluation_id']}", '',
                 '以下为发布前对照保存的候选原文，不是发布后新任务的验证结果。',
                 '发布依据为明确规则合规，不代表已证明实质返工减少。', '',
                 '- [规则差异](candidate.diff)', '- [完整发布证据](publication.json)', '', '## 样稿', '']
        _write_atomic(output / 'candidate.diff', publication['diff'], overwrite=False)
        _write_atomic(output / 'publication.json', json.dumps(publication, ensure_ascii=False, indent=2) + '\n', overwrite=False)
        for sample in publication['samples']:
            filename = f"case-{sample['case']:d}.md"
            _write_atomic(output / filename, sample['content'], overwrite=False)
            review_name = f"case-{sample['case']:d}-review.json"
            _write_atomic(output / review_name, json.dumps(sample['review'], ensure_ascii=False, indent=2) + '\n', overwrite=False)
            label = '原任务' if sample['role'] == 'original' else '相近问题'
            lines.append(f'- {label}：[样稿 {sample["case"]}]({filename}) · [独立审查]({review_name})')
        _write_atomic(output / 'README.md', '\n'.join(lines) + '\n', overwrite=False)
        cleanup.pop_all()
    return output
