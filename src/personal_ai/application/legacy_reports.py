"""Compatibility for previously authorized combined reports. No new subscriptions."""

from datetime import datetime, timedelta
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from ..persistence.database import StateConflict
from ..skills.scheduled.profiles import packaged_prompt

SHANGHAI = ZoneInfo('Asia/Shanghai')
WEEKLY_TITLE = 'GitHub 与 AI 技术周报'
REPORT_MODULES = {'github': 'GitHub 增长榜', 'news': 'AI 动态速览', 'deep_dive': 'AI 前沿技术精讲'}


def next_weekly(now):
    local = datetime.fromtimestamp(now, SHANGHAI)
    monday = (local - timedelta(days=local.weekday())).replace(hour=9, minute=0, second=0, microsecond=0)
    return (monday if monday > local else monday + timedelta(days=7)).timestamp()


def weekly_bounds(due):
    end = datetime.fromtimestamp(due, SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
    return (end - timedelta(days=7)).isoformat(), end.isoformat()


class ExistingReports:
    @property
    def stars(self):
        return self.sources['github_stars'].stars

    def supplement(self, plan_id, due, module, now):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            parent = db.execute("""SELECT r.*,p.state FROM calendar_runs r JOIN calendar_plans p ON p.id=r.plan_id
                WHERE r.plan_id=? AND r.due=? AND r.parent_due IS NULL""", (plan_id, due)).fetchone()
            if parent is None or parent['state'] != 'active' or not parent['report_data']:
                raise StateConflict('需要已保存且计划仍启用的原版周报')
            spec = json.loads(parent['spec'])
            if spec['kind'] != 'weekly':
                raise StateConflict('独立计划请通过运行计划重新生成，不支持组合周报模块补做')
            window_end = (parent['queued_at'] or due) + spec['window']
            if now >= min(window_end, spec['expires']):
                raise StateConflict('原期次已超过补做窗口或授权期限')
            existing = db.execute("""SELECT due,status,module,report_data FROM calendar_runs
                WHERE plan_id=? AND parent_due=? ORDER BY due DESC""", (plan_id, due)).fetchall()
            for run in existing:
                if run['status'] in ('pending', 'running') and run['module'] != module:
                    raise StateConflict('另一模块正在补做，请等待完成后再试')
                if run['module'] == module and run['status'] in ('pending', 'running'):
                    return {key: run[key] for key in ('due', 'status', 'module')}
            latest = next((run['report_data'] for run in existing if run['report_data']), parent['report_data'])
            if json.loads(latest)[module][0] not in ('failed', 'insufficient'):
                raise StateConflict('此模块已有可用结论')
            if module == 'github':
                if self._github_ranking(*weekly_bounds(due))[0] != 'completed':
                    raise StateConflict('仍缺少该期可核对的两端 Star 计数')
            else:
                usage = db.execute("""SELECT SUM((SELECT COUNT(*) FROM runtime_model_calls c WHERE c.task_id=r.task_id) + r.extra_calls),
                    SUM(COALESCE((SELECT t.tool_calls FROM runtime_tasks t WHERE t.id=r.task_id),0)),
                    SUM(CASE WHEN started IS NULL THEN 0 ELSE COALESCE(finished-started,?) END)
                    FROM calendar_runs r WHERE plan_id=? AND (due=? OR parent_due=?)""",
                    (spec['time_limit'], plan_id, due, due)).fetchone()
                model_calls, tool_calls, elapsed = usage
                spec['model_calls'] -= model_calls
                spec['tool_calls'] -= tool_calls
                spec['time_limit'] -= max(0, elapsed)
                if min(spec['model_calls'], spec['tool_calls'], spec['time_limit']) <= 0:
                    raise StateConflict('本期剩余额度不足，无法补做该模块')
            spec['expires'] = min(spec['expires'], window_end)
            delivery = db.execute("""INSERT INTO calendar_runs(plan_id,due,spec,queued_at,parent_due,module)
                VALUES(?,?,?,?,?,?) RETURNING due,status,module""",
                (plan_id, now, json.dumps(spec, ensure_ascii=False), now, due, module)).fetchone()
            return dict(delivery)

    def _previous_modules(self, row):
        with self.store.session() as db:
            previous = db.execute("""SELECT report_data FROM calendar_runs WHERE plan_id=?
                AND (due=? OR parent_due=?) AND due<? AND report_data IS NOT NULL ORDER BY due DESC LIMIT 1""",
                (row['plan_id'], row['parent_due'], row['parent_due'], row['due'])).fetchone()
        return json.loads(previous['report_data'])

    def _report(self, row, reply, read_sources=None):
        module = row.get('module')
        first, end = weekly_bounds(row.get('parent_due') or row['due'])
        try:
            data = json.loads((reply or '').strip().removeprefix('```json').removesuffix('```').strip())
        except (ValueError, RecursionError):
            data = {}
        results = self._previous_modules(row) if module else {}
        if not module or module == 'github':
            results['github'] = self._github_ranking(first, end, data.get('github') if isinstance(data, dict) else None)
        for key in ('news', 'deep_dive'):
            if module and key != module:
                continue
            item = data.get(key) if isinstance(data, dict) else None
            results[key] = self._ai_module(item, read_sources or {}, first, end, 5 if key == 'news' else 2)
        modules = [(title, *results[key]) for key, title in REPORT_MODULES.items()]
        labels = {'completed': '完成', 'empty': '未发现合格内容', 'insufficient': '数据不足', 'failed': '失败'}
        body = f'# {WEEKLY_TITLE} · {first[:10]} 至 {(datetime.fromisoformat(end) - timedelta(days=1)).date()}\n\n统计区间 `{first}` 至 `{end}`（右端不含）\n\n'
        body += '北京时间 · ' + ('补充版' if module else '首版') + '\n\n'
        if module:
            body += f'本版补做「{REPORT_MODULES[module]}」，沿用原期次的其他模块。\n\n'
        for index, (title, status, _) in enumerate(modules, 1):
            body += f'- [{title}](#module-{index}) · {labels[status]}\n'
        for index, (title, _, markdown) in enumerate(modules, 1):
            body += f'\n## {title}\n\n{markdown}\n'
        target = self.output_root / 'scheduled' / str(row['plan_id']) / end[:10]
        if module:
            target /= f'补充-{module}-{row["due"]:.6f}'
        files = self._save_report(target, body, f'{WEEKLY_TITLE} · {end[:10]}', [name for name, _, _ in modules])
        partial = any(status in ('insufficient', 'failed') for _, status, _ in modules)
        return files, partial, results

    def set_github(self, plan_id, enabled, now):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calendar_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None or row['state'] == 'cancelled':
                raise StateConflict('找不到可管理的周报计划')
            spec = json.loads(row['spec'])
            if spec['kind'] != 'weekly' or not spec['network'] or spec['expires'] <= now:
                raise StateConflict('请指定授权期内的技术周报')
            spec['github_stars'] = enabled
            db.execute('UPDATE calendar_plans SET spec=? WHERE id=?', (json.dumps(spec, ensure_ascii=False), plan_id))
            return {'enabled': enabled, 'state': row['state']}

    def samples_authorized(self, now):
        return self.source_authorized('github_stars', now)

    def _legacy_source_authorized(self, key, now):
        return key == 'github_stars' and self.legacy_collection_authorized(now)

    def _legacy_local_delivery(self, row, now, notify):
        if row['module'] == 'github':
            try:
                files, partial, results = self._report(row, '')
            except OSError:
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'report_save_failed', started=now, finished=now)
            else:
                with self.store.session() as db:
                    saved = self._finish(db, row, 'partial' if partial else 'completed', delivery='local',
                                         files=files, started=now, finished=now, report_data=results)
                if saved:
                    self._notify(row, notify, '周报补充版已保存')
            return True
        return False

    def github_authorized(self, now):
        return self.samples_authorized(now) or self.legacy_collection_authorized(now)

    def legacy_collection_authorized(self, now):
        with self.store.session() as db:
            return db.execute("""SELECT 1 FROM calendar_plans WHERE state='active'
                AND json_extract(spec,'$.kind')='weekly' AND json_extract(spec,'$.github_stars')=1
                AND json_extract(spec,'$.network')=1 AND json_extract(spec,'$.expires')>? LIMIT 1""",
                (now,)).fetchone() is not None

    def _snapshots(self, first, end):
        # This directory holds operator-supplied, independently verified boundary snapshots.
        # Live counts and Trending are not interchangeable with these two observations.
        snapshot_dir = self.output_root / 'scheduled' / 'github-star-snapshots'

        def load(boundary):
            with (snapshot_dir / f'{boundary[:10]}.json').open(encoding='utf-8') as file:
                snapshot = json.load(file)
            if (not isinstance(snapshot, dict) or snapshot.get('observed_at') != boundary
                    or not isinstance(snapshot.get('source'), str) or not snapshot['source'].strip()
                    or not isinstance(snapshot.get('repositories'), dict)):
                raise ValueError('invalid boundary snapshot')
            return snapshot

        def counts(snapshot):
            valid = {}
            duplicates = set()
            for name, item in snapshot['repositories'].items():
                if (not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', name)
                        or name.split('/')[1] in ('.', '..') or not isinstance(item, dict)
                        or type(item.get('stars')) is not int or item['stars'] < 0):
                    continue
                key = name.lower()
                if key in valid:
                    duplicates.add(key)
                valid[key] = item | {'name': name}
            return {key: item for key, item in valid.items() if key not in duplicates}

        snapshots, problems = [], []
        for boundary in (first, end):
            try:
                snapshot = load(boundary)
                snapshots.append((snapshot['source'], counts(snapshot)))
            except FileNotFoundError:
                if self.stars.has_snapshot(datetime.fromisoformat(boundary).timestamp()):
                    snapshots.append(None)
                else:
                    problems.append(f'{boundary[:10]} 缺少快照')
            except (OSError, ValueError, RecursionError):
                problems.append(f'{boundary[:10]} 快照无法读取或时间、来源、格式不符')
        if not problems and None in snapshots:
            problems.append('两端快照没有可核对的共同仓库，或尚未完成采集')
        return snapshots, problems

    def weekly_preview(self, due):
        first, end = weekly_bounds(due)
        try:
            report = self.stars.ranking(datetime.fromisoformat(end).timestamp())
        except (sqlite3.Error, OSError, ValueError):
            return {'first': first, 'end': end, 'problems': ['GitHub 采集库暂时不可用'], 'coverage': 0}
        if report:
            return {'first': first, 'end': end, 'problems': [], 'coverage': report['coverage']}
        snapshots, problems = self._snapshots(first, end)
        common = 0 if problems else len(snapshots[0][1].keys() & snapshots[1][1].keys())
        return {'first': first, 'end': end, 'problems': problems, 'coverage': common}

    def _github_ranking(self, first, end, descriptions=None):
        try:
            report = self.stars.ranking(datetime.fromisoformat(end).timestamp())
        except (sqlite3.Error, OSError, ValueError):
            return 'insufficient', 'GitHub 采集库暂时不可用，本期无法核对排名。'
        if report:
            lines = ['### 已覆盖仓库的周增长前五', '',
                     f"两端都有计数 {report['coverage']:,} 个。缺期初 {report['missing_start']} 个，缺期末 {report['missing_end']} 个。",
                     '来源为 GitHub 官方仓库搜索，按创建时间分组取样。使用周一零点后 15 分钟内的观测值，时间为北京时间。', '']
            for row in report['top']:
                repo = row['name']
                detail = descriptions.get(repo) if isinstance(descriptions, dict) else None
                if not isinstance(detail, str) or not re.search('[一-龥]', detail) or re.search(r'[<>\[\]\n]|https?:', detail):
                    detail = '暂无经过核对的中文简介。'
                times = [datetime.fromtimestamp(row[k], SHANGHAI).strftime('%H:%M:%S') for k in ('first_at', 'last_at')]
                lines.append(f"- [{repo}](https://github.com/{repo}) · **{row['finish']-row['start']:+,} Star** "
                             f"（{row['start']:,} → {row['finish']:,}，采集于 {times[0]} → {times[1]}）。{detail[:300]}")
            return 'completed', '\n'.join(lines)
        snapshots, problems = self._snapshots(first, end)
        if problems:
            return 'insufficient', '；'.join(problems) + '。缺少可核对的 Star 计数，本期无法排名。'
        (start, start_counts), (finish, end_counts) = snapshots
        common = start_counts.keys() & end_counts.keys()
        if not common:
            return 'insufficient', '两份快照中没有同时具备有效期初和期末计数的仓库，本期无法排名。'
        ranked = sorted(common, key=lambda name: (start_counts[name]['stars'] - end_counts[name]['stars'], name))[:5]
        lines = ['### 已覆盖仓库的周增长前五', '',
                 f'两端都有计数 {len(common)} 个。缺期初 {len(end_counts.keys() - common)} 个，'
                 f'缺期末 {len(start_counts.keys() - common)} 个。',
                 '', f'期初数据来源：{start}', f'期末数据来源：{finish}', '']
        for name in ranked:
            delta = end_counts[name]['stars'] - start_counts[name]['stars']
            description = end_counts[name].get('description_zh')
            detail = description.strip() if isinstance(description, str) and description.strip() else '暂无经过核对的中文简介。'
            repo = end_counts[name]['name']
            lines.append(f'- [{repo}](https://github.com/{repo}) · **{delta:+d} Star** '
                         f'（{start_counts[name]["stars"]:,} → {end_counts[name]["stars"]:,}）。{detail}')
        return 'completed', '\n'.join(lines)

    def _legacy_prompt(self, spec, row):
        first, end = weekly_bounds(row['parent_due'] or row['due'])
        prompt = f'本期模型请求上限 {spec["model_calls"]} 次，联网调用上限 {spec["tool_calls"]} 次。统计区间 {first}（含）至 {end}（不含）。\n{packaged_prompt("legacy-combined")}'
        report = None
        if not row['module'] and spec.get('github_stars'):
            try:
                report = self.stars.ranking(datetime.fromisoformat(end).timestamp())
            except (sqlite3.Error, OSError, ValueError):
                pass  # A missing or damaged archive must not stop either AI module.
        if report:
            metadata = {r['name']: r['description'] for r in report['top']}
            prompt += '\n外部资料：\n' + json.dumps(metadata, ensure_ascii=False)
        if row['module']:
            prompt += f"\n补做模块：{row['module']}"
        return prompt
