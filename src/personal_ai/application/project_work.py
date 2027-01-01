"""项目交办的入口无关规则。目录解析不授予访问权限。"""

import json
from pathlib import Path
import re
from time import time

from ..domain.work_versions import version_index
from ..persistence.database import StateConflict
from ..persistence.repositories.runtime import RuntimeStore
from ..policy.permissions import protected_project_path
from .work_rules import project_directory


# A path is a material reference, not a task identifier or a filesystem grant.
_FILE_PATH = re.compile(r'(?<![\w./-])(?:\./)?((?:/?[\w.-]+/)+[\w.-]+\.[a-zA-Z0-9]{1,16})(?![a-zA-Z0-9_./-])')


def _file_topics(text):
    return {match[1] for match in _FILE_PATH.finditer(text)}


_RECENT = r'(?:刚才|刚刚|上一(?:份|个|项|条|轮))'


class ProjectWork:
    def __init__(self, runtime: RuntimeStore, launch_directory: Path | None):
        self.runtime = runtime
        self.launch_directory = launch_directory

    @staticmethod
    def operations(prompt, route, *, attachments=()):
        """只允许拆分原文，不接受模型改写、重排或遗漏限定条件。"""
        if not route.operations:
            return [dict(route.model_dump(exclude_none=True), fragment=prompt)]
        rest = prompt.strip()
        prefix = (route.shared_prefix or '').strip()
        suffix = (route.shared_suffix or '').strip()
        separators = ' ，,、；;。\t\r\n'
        if prefix:
            if not rest.startswith(prefix):
                raise StateConflict('无法核对开头的共同要求，请分开提交。')
            rest = rest[len(prefix):].lstrip(separators + '：:')
        result = []
        for item in route.operations:
            fragment = item.fragment.strip()
            if not rest.startswith(fragment):
                raise StateConflict('无法完整核对各项要求，请分开提交。')
            rest = rest[len(fragment):].lstrip(separators)
            action = {'new_task': 'project' if item.target else 'current', 'task_append': 'resume',
                      'task_control': 'manage_work', 'task_query': 'manage_work',
                      'reference': 'reference', 'fork': 'fork', 'ambiguous': 'ambiguous'}[item.kind]
            if item.target and item.target not in fragment:
                action = 'ambiguous'
            operation = dict(item.model_dump(exclude_none=True), action=action, fragment=fragment)
            if prefix:
                operation['shared_prefix'] = prefix
            if suffix:
                operation['shared_suffix'] = suffix
            # 校验用的资源名不是补充材料。不能把其他分项的路径或模型补写的名称交给执行者。
            resources = operation.pop('resource_quotes', ())
            if item.kind == 'new_task' and resources:
                visible = (prefix, fragment, suffix)
                # A named upstream deliverable can identify a reply, but it never
                # becomes a path in the downstream assignment or a file grant.
                upstream = {name for pos in operation.get('depends_on', ()) if 1 <= pos <= len(result)
                            for parent in (result[pos - 1],) if parent['kind'] == 'new_task'
                            for name in parent.get('outputs', ()) if name in parent['fragment']}
                if any(resource not in upstream and not any(resource in part for part in visible)
                       for resource in resources):
                    operation = dict(kind='ambiguous', action='ambiguous', fragment=fragment,
                                     dependency_error=f'第 {len(result) + 1} 项缺少可独立核对的目标，尚未执行。'
                                                      '请单独提交这一项并写明资源名称或完整路径。')
            result.append(operation)
        if suffix:
            if not rest.startswith(suffix):
                raise StateConflict('无法核对末尾的共同要求，请分开提交。')
            rest = rest[len(suffix):].lstrip(separators)
        if rest:
            raise StateConflict('有未核对的要求，请分开提交。')
        if attachments:
            ProjectWork._scope_attachments(result, attachments)
        # 只允许用户顺序中已受理的前置项。先识别环，不能先运行环中的某一项。
        def cyclic(start, edges):
            seen = set()
            pending = list(edges)
            while pending:
                pos = pending.pop()
                if pos == start:
                    return True
                if pos not in seen and 1 <= pos <= len(result):
                    seen.add(pos)
                    pending.extend(result[pos - 1].get('depends_on', ()))
            return False

        for pos, item in enumerate(result, 1):
            edges = item.get('depends_on', ())
            if not edges:
                continue
            if cyclic(pos, edges):
                item.update(action='ambiguous', dependency_error='存在循环依赖，该项未执行。请取消相互等待。')
            elif (item['kind'] != 'new_task' or len(set(edges)) != len(edges)
                  or any(not 1 <= i < pos or result[i - 1]['kind'] != 'new_task' for i in edges)):
                item.update(action='ambiguous', dependency_error='请将前置任务列在使用其结果的新任务之前，尚未执行。')
        return result

    @staticmethod
    def _scope_attachments(operations, names):
        """分项只保存本次请求的序号；同名文件不能靠名称猜测，路径始终来自桌面。"""
        # 长名优先，避免把“旧报告.pdf”同时匹配成“报告.pdf”。
        pattern = re.compile('|'.join(map(re.escape, sorted(set(names), key=len, reverse=True))))
        mentioned = [set(pattern.findall(ProjectWork.operation_input(op))) for op in operations]
        named = set().union(*mentioned)
        for position, (operation, local) in enumerate(zip(operations, mentioned), 1):
            if operation['action'] in {'manage_work', 'ambiguous'}:
                operation.pop('attachment_indices', None)
                continue
            indices = operation.get('attachment_indices')
            if indices is None and local and all(names.count(name) == 1 for name in local):
                indices = [i for i, name in enumerate(names, 1) if name in local]
            # 不以模型选择扩大明确写在其他分项中的材料范围。
            if (indices is None or len(set(indices)) != len(indices)
                    or any(i > len(names) or names[i - 1] in named - local for i in indices)
                    or (local and not indices)):
                raise StateConflict(f'无法核对第 {position} 项的附件范围，请在对应要求中写明文件名。')
            operation['attachment_indices'] = sorted(indices)

    @staticmethod
    def operation_references(operation, references):
        if 'kind' not in operation or not references:
            return tuple(references)
        indices = operation.get('attachment_indices')
        if indices is None or any(type(i) is not int or not 1 <= i <= len(references) for i in indices):
            raise StateConflict('无法核对本项的附件，请重新选择材料。')
        return tuple(references[i - 1] for i in indices)

    @staticmethod
    def operation_input(operation):
        return '\n'.join(operation[key] for key in ('shared_prefix', 'fragment', 'shared_suffix')
                         if operation.get(key))

    @classmethod
    def assignment_prompt(cls, prompt, operation):
        """保留核对过的原文边界。只有本项与共同要求可进入 Worker 的用户消息。"""
        if not operation or not operation.get('fragment') or cls.operation_input(operation) != prompt:
            raise StateConflict('无法核对本项分工与原始输入，请重新确认。')
        parts = {'本项要求': operation['fragment']}
        if operation.get('shared_prefix'):
            parts['共同前置要求'] = operation['shared_prefix']
        if operation.get('shared_suffix'):
            parts['共同补充要求'] = operation['shared_suffix']
        scope = ('引用前置项时只使用下方已固定的成果，不要自行重做前置任务。' if operation.get('depends_on') else
                 '其中的序号和连接词仅表示它在原始列表中的位置，不指向其他任务。')
        return (f'以下是总会话已分配给你的单项委托。直接执行「本项要求」里的全部内容，{scope}'
                '共同要求适用于本项，整批数量和分工已由总会话处理。只交付本项结果。\n'
                + json.dumps(parts, ensure_ascii=False))

    @staticmethod
    def named_work(prompt, candidates):
        """只为本轮明确点名的唯一工作补充版本资料，不决定执行目标。"""
        numbers = set(re.findall(r'[#＃]([1-9][0-9]{0,17})(?![0-9])', prompt))
        if numbers:
            return None  # 显式编号沿用独立的最小引用上下文
        named = [row for row in candidates if len(row['title'].strip()) >= 3 and row['title'] in prompt]
        if len(named) == 1 and named[0].get('work_id'):
            return named[0]['id']
        return None

    @staticmethod
    def has_related_work(prompt, candidates):
        """仅提示 Main 存在主题线索，不据此读取正文、选定或续办任务。"""
        paths = _file_topics(prompt)
        terms = {term for term in RuntimeStore.reference_terms(prompt) if len(term) >= 3}
        if not terms:
            return False
        for row in candidates:
            if row.get('permission_state') not in ('declared', 'authorized'):
                continue
            title = row.get('display_title') or row['title'][:100]
            if paths and not paths.intersection(_file_topics(row['title'])) and row['title'] not in prompt:
                continue
            if terms.intersection(RuntimeStore.reference_terms(title)):
                return True
        return False

    @staticmethod
    def continuation(prompt, target, candidates):
        """续办必须有用户本轮给出的唯一任务引用，目录和更新时间不是引用。"""
        numbers = set(re.findall(r'[#＃]([1-9][0-9]*)', prompt))
        if len(numbers) == 1:
            number = next(iter(numbers))
            # 提案可以保留用户写在编号前的任务标签；编号仍须与原文唯一引用完全相同。
            match = re.fullmatch(r'(?:任务\s*)?[#＃]([1-9][0-9]*)', target.strip())
            if match and match[1] == number:
                return next((row for row in candidates if str(row['id']) == number), None)
        if not numbers and target.strip() and target.strip() in prompt:
            matches = [row for row in candidates if row['title'] == target.strip()]
            if len(matches) == 1:
                return matches[0]
        return None

    @staticmethod
    def abbreviated_title(subject, candidates):
        """省略标题中间修饰语，首尾两段必须完整、同序，不能只按相似度选第一项。"""
        if not 5 <= len(subject) <= 60:
            return None
        def matches(title):
            return any(title.find(subject[i:], at + i) >= 0 for i in range(2, len(subject) - 1)
                       if (at := title.find(subject[:i])) >= 0)
        hits = [row for row in candidates if matches(row.get('display_title') or row['title'])]
        return hits[0] if len(hits) == 1 else None

    @staticmethod
    def has_prior_anchor(prompt):
        """附件是明确的材料来源；重复描述同一个主题不是历史任务引用。"""
        return bool(re.search(_RECENT + r'|[#＃][1-9]\d*|之前|上次|先前|原来|原任务|那个任务|继续|接着|补充|追加|重做|重新|再用|改为|改成|换成|替换|重试', prompt))

    @staticmethod
    def refers_back(prompt):
        return bool(re.search(_RECENT, prompt) and not re.search(r'[#＃][0-9]', prompt) and not _file_topics(prompt))

    @staticmethod
    def recent_reference(prompt, target, candidates, previous, *, literal):
        """上轮唯一任务是指代依据，而不是用来打破同名任务平局的排序信号。"""
        if not previous or not ProjectWork.refers_back(prompt):
            return None
        prior = next((r for r in candidates if r['id'] == previous), None)
        if not prior or prior.get('permission_state') not in ('declared', 'authorized'):
            return None
        # 纯指代没有独立标题，不要拿“文件”或“任务”在历史标题中做子串匹配。
        reference = re.search(_RECENT + r'(?:生成|写好|完成|做|发|给我)?的?(?:那|这)?[一]?[份个项条]?(?:文件|文档|表格|成果|任务|工作|结果|清单)', prompt)
        if reference and (not target or target in reference[0]):
            return prior
        if literal or len(target) < 5:
            return None
        subject = re.sub('^' + _RECENT + r'的?(?:那|这)?[份个项条]?', '', target)
        if not 5 <= len(subject) <= 60:
            return None
        hit = ProjectWork.abbreviated_title(subject, candidates)
        if hit:
            return prior if hit['id'] == previous else None
        # 改称交付物时只接受紧跟回指的主体。主体须同时出现在原始要求和展示标题，
        # 在完整候选中唯一；其他任务也命中时不按相似度或更新时间替用户选。
        if not re.search(_RECENT + r'的?(?:那|这)?[份个项条]?' + re.escape(subject), prompt):
            return None
        display = prior.get('display_title') or ''
        for end in range(len(subject), len(subject) // 2, -1):
            anchor = subject[:end]
            if anchor not in display or anchor not in prior['title']:
                continue
            if any(anchor in (r.get('display_title') or '') or anchor in r['title']
                   for r in candidates if r['id'] != previous):
                return None
            return prior
        return None

    def resolve_work(self, route, candidates, boundary, *, previous_task=None):
        """Resolve against the submission snapshot, never the truncated choice list."""
        prompt, target = route['fragment'], route.get('target', '').strip()
        exact = self.continuation(prompt, target, candidates)
        if exact or re.search(r'[#＃][0-9]', prompt) or (target and target not in prompt):
            return exact
        # The route identifies the subject in the user's own words. The rest of
        # the sentence can name new deliverables, not necessarily the old work.
        subject = target or prompt
        titles = {r['id']: (r['title'], r.get('display_title') or '') for r in candidates}
        literal = {key for key, names in titles.items() if any(
            len(name) >= 3 and (name in subject or (len(subject) >= 3 and subject in name))
            for name in names)}
        # A shared suffix (e.g. two different cities' travel plans) is
        # insufficient on its own, even if only one candidate was returned.
        matches = literal
        source = route.get('source_file')
        if source and source not in prompt:
            return None
        if source or '.' in prompt:
            paths = _file_topics(prompt)
            named = self.runtime.delivered_file_owners(candidates, source or prompt, boundary, paths=paths,
                                                       exact=bool(source), history=route.get('action') == 'resume')
            if named:
                # A derivative can mention the source in its title without owning
                # it. Check ownership before narrowing by the user's topic.
                terms = RuntimeStore.reference_terms(subject)
                related = {key for key in named if terms & RuntimeStore.reference_terms(' '.join(titles[key]))}
                matches = (named & literal) or related or (named if source or not target else set())
            elif source or paths:
                return None
        if (route.get('action') == 'resume' and not source and not _file_topics(prompt)):
            if recent := self.recent_reference(prompt, target, candidates, previous_task, literal=matches):
                return recent
        if len(matches) == 1:
            return next(r for r in candidates if r['id'] in matches)
        return None

    @staticmethod
    def choice_candidates(prompt, target, candidates):
        numbers = set(re.findall(r'[#＃]([1-9][0-9]*)', prompt))
        if numbers:
            candidates = [row for row in candidates if str(row['id']) in numbers]
        elif target and target in prompt and any(target in row['title'] or target in (row.get('display_title') or '')
                                                  for row in candidates):
            # 这里仅生成未能自动定位的展示项，不在截断后决定目标。
            candidates = [row for row in candidates if target in row['title'] or target in (row.get('display_title') or '')]
        else:
            # 模型可能把话题改写成历史编号。只用本轮原文与可见标题生成澄清项，
            # 不能用提案中的编号选中任务，即使相关候选只有一项。
            # 明确摘录的主题优先，避免把本轮新增的交付形式当作旧工作的名称。
            topic = target if target and target in prompt else prompt
            named = [row for row in candidates if row['title'] and row['title'] in topic]
            if named:
                return named[-8:]
            # Weak word overlap cannot bind a specific disk path to an unrelated task.
            # Keep explicit task titles/numbers above, including when a new output path is supplied.
            paths = _file_topics(topic)
            if paths:
                return [row for row in candidates if paths.intersection(_file_topics(row['title']))][-8:]
            terms = RuntimeStore.reference_terms(topic)
            scores = []
            for row in candidates:
                # Batch siblings can share an identical request title. Rank by their
                # individual visible names too, without granting authority to resume.
                common = terms & (RuntimeStore.reference_terms(row['title']) |
                                  RuntimeStore.reference_terms(row.get('display_title')))
                if common:
                    scores.append((len(common), max(map(len, common)), row))
            if scores:
                scores.sort(key=lambda item: item[:2], reverse=True)
                if topic != prompt or not target:
                    return [row for count, length, row in scores if (count, length) == scores[0][:2]][:8]
                # 模型补写编号时，按原文重合量保留相近候选，避免少量通用词挤入澄清列表。
                # 即使仅剩一项，也必须经用户选择，不据相似度续办。
                minimum = (scores[0][0] + 1) // 2
                return [row for count, length, row in scores if count >= minimum and (count > 1 or length > 2)][:8]
            if target:
                return []
        return candidates[-8:]

    @staticmethod
    def source_version(prompt, *, latest=None):
        """只解析用户片段里的版本，不以新生成的成果解释「上一版」。"""
        versions = set()
        for match in re.finditer(r'第\s*[0-9零一二两三四五六七八九十百千万]+\s*版|第一稿|初稿|原稿|上一版|最新版|最后一版'
                                 r'|(?<![a-zA-Z0-9])[vV][0-9]+(?:\.[0-9]+)*(?![a-zA-Z0-9])', prompt):
            ref = match.group()
            if len(ref) > 32:
                raise StateConflict('版本编号过长，请核对。')
            if ref[0] in 'vV':
                value = int(ref[1:]) if ref[1:].isdecimal() else 0
            elif ref in {'上一版', '最新版', '最后一版'} and latest is None:
                raise StateConflict('未能核对来源的最新版本。')
            else:
                value = version_index(ref, latest)
            if not 1 <= value < 2**63:
                raise StateConflict('来源版本不存在或编号不明确，请用正整数指定。')
            versions.add(value)
        if len(versions) > 1:
            raise StateConflict('请只指定一个来源版本。')
        return versions.pop() if versions else None

    def resolve(self, value: str, *, aliases=None) -> Path:
        if value == '当前目录' and self.launch_directory is not None:
            return project_directory(self.launch_directory)
        requested = Path(value).expanduser()
        if requested.is_absolute():
            return project_directory(requested)
        alias = self.runtime.project_alias(value)
        if aliases is not None and alias != aliases.get(value):
            raise StateConflict('目标目录绑定已变化，请重新核对。未执行。')
        if alias is None:
            raise StateConflict('请使用已登记的短名、项目绝对路径或「当前目录」')
        return self._registered_root(alias)

    @staticmethod
    def _registered_root(alias: str) -> Path:
        if project_directory(alias) != Path(alias):
            raise StateConflict('登记目录已指向其他位置，请重新登记')
        return Path(alias)

    def register(self, name: str, path: str) -> str:
        if name == '当前目录' or not Path(path).expanduser().is_absolute():
            raise StateConflict('请提供项目短名和绝对路径')
        directory = str(project_directory(path))
        self.runtime.set_project_alias(name, directory)
        return directory

    def sessions(self, value: str, *, progress_only=False, alias_only=False):
        if alias_only:
            alias = self.runtime.project_alias(value)
            if alias is None:
                return None
            root = self._registered_root(alias)
        else:
            root = self.resolve(value)
        directory = str(root)
        return {'directory': directory,
                'sessions': self.runtime.project_sessions(directory, progress_only=progress_only)}

    def binding(self, path: str, *, mode: str, project_key: str | None) -> str:
        if mode != 'interactive':
            raise StateConflict('请先建立交互项目会话')
        directory = str(self.resolve(path))
        if project_key is not None and project_key != directory:
            raise StateConflict('任务的项目标识与绑定目录不一致')
        return directory

    def schedule(self, task_id: int):
        self.runtime.task(task_id)
        return self.runtime.project_schedule(task_id)

    @staticmethod
    def validate_files(watch_files):
        if watch_files is None:
            return None
        if len(watch_files) > 12:
            raise StateConflict('每次跟进最多指定 12 个文本文件')
        for name in watch_files:
            path = Path(name)
            if (not path.parts or path.is_absolute() or '..' in path.parts or protected_project_path(path)
                    or len(name) > 512 or not name.isprintable() or str(path) != name):
                raise StateConflict('跟进文件必须使用项目内的普通相对路径')
        return list(dict.fromkeys(watch_files))

    def set_schedule(self, task_id: int, *, interval_seconds: int, repetitions: int, validate_model, watch_files=None):
        if self.launch_directory is None or self.runtime.project_directory(task_id) is None:
            raise StateConflict('请在 Outpost 的项目会话内创建定时进度跟进')
        watch_files = self.validate_files(watch_files)
        validate_model(task_id)
        self.runtime.set_project_schedule(task_id, interval_seconds=interval_seconds,
                                          due_at=time() + interval_seconds, repetitions=repetitions,
                                          watch_files=watch_files)
        return self.runtime.project_schedule(task_id)

    def cancel_schedule(self, task_id: int):
        self.runtime.task(task_id)
        self.runtime.remove_project_schedule(task_id)

    def detach(self, task_id: int):
        self.runtime.mark_chat_detached(task_id)
        return {'task_id': task_id}

    def watch_targets(self):
        """Only known project names. Never enumerate the user's home directory."""
        targets = {}
        if self.launch_directory:
            targets[str(self.launch_directory)] = {self.launch_directory.name}
        with self.runtime.store.session() as db:
            for row in db.execute('''SELECT p.directory FROM runtime_project_sessions p JOIN runtime_tasks t
                    ON t.id=p.task_id WHERE t.session_deleted_at IS NULL AND t.session_archived=0
                    GROUP BY p.directory ORDER BY max(t.updated_at) DESC LIMIT 20'''):
                targets.setdefault(row['directory'], {Path(row['directory']).name})
            for row in db.execute('SELECT directory,name FROM runtime_project_aliases ORDER BY name LIMIT 100'):
                targets.setdefault(row['directory'], {Path(row['directory']).name}).add(row['name'])
        return [{'directory': directory, 'names': sorted(names)} for directory, names in targets.items()]

    @staticmethod
    def watch_files(root):
        """A shallow, bounded picker for an explicitly selected trusted project."""
        from itertools import islice
        candidates = []
        for folder in (root, root / 'docs', root / 'docs' / 'development'):
            if not folder.is_dir() or folder.resolve() != folder:
                continue
            try:
                for path in islice(folder.iterdir(), 500):
                    if (not path.name.startswith('.') and path.name.isprintable() and not protected_project_path(path)
                            and path.suffix.lower() in {'.md', '.txt', '.csv', '.rst', '.log'}
                            and not path.is_symlink() and path.is_file() and path.stat().st_size <= 256 * 1024):
                        candidates.append(str(path.relative_to(root)))
            except OSError:
                continue
        return sorted(candidates)[:50]
