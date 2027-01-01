import json
import re
import unicodedata
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from ..agents.executor import render_runtime_skill
from ..capabilities.registry import PiToolBinding
from ..domain.calls import ToolResult
from ..persistence.database import StateConflict
from ..runtime.context.limits import runtime_context_bytes
from .package import MAX_FILE_BYTES
from .path_scope import matches_skill_path


SKILL_TOOL = PiToolBinding(
    'skill', 'skill.load', 'read', 'none', 'project_binding', adapter='harness',
    input_schema={'type': 'object', 'properties': {
        'name': {'type': 'string'}, 'arguments': {'type': 'string'}, 'offset': {'type': 'integer'},
    }, 'required': ['name'], 'additionalProperties': False},
)


_PAGE_FOOTER = re.compile(r'\n\[Skill 正文未读完。继续使用相同名称和参数，设置 offset=(\d+)。\]\Z')


def frozen_skill_invocations(messages, loaded):
    """Recover complete rendered Skill text from successful tool results before delivery."""
    expected = {(row['version'], row['digest'], row.get('rules_digest')) for row in loaded}
    invocations = {}
    for message in messages:
        result = json.loads(message)
        item = result.get('skill', result.get('data', {}))
        identity = (item.get('version'), item.get('digest'), item.get('rules_digest'))
        digest, offset = item.get('invocation_digest'), item.get('offset')
        _, separator, page = result['summary'].partition('\n')
        if (result.get('status') != 'ok' or not result['summary'].startswith('已加载项目 Skill ')
                or identity not in expected or not isinstance(digest, str) or type(offset) is not int
                or offset < 0 or not separator):
            raise StateConflict('缺少交付时可核验的 Skill 正文或版本')
        pages = invocations.setdefault((identity, digest), {})
        if offset in pages and pages[offset] != page:
            raise StateConflict('交付时的 Skill 正文分页不一致')
        pages[offset] = page

    if {identity for identity, _ in invocations} != expected:
        raise StateConflict('缺少交付时可核验的 Skill 正文或版本')
    texts = []
    for (identity, digest), pages in invocations.items():
        parts = []
        position = 0
        for offset, page in sorted(pages.items()):
            if position is None or offset != position:
                raise StateConflict('交付时的 Skill 正文分页不连续')
            footer = _PAGE_FOOTER.search(page)
            parts.append(page[:footer.start()] if footer else page)
            position = offset + len(parts[-1]) if footer else None
            if footer and position != int(footer[1]):
                raise StateConflict('交付时的 Skill 正文分页偏移不匹配')
        body = ''.join(parts)
        if position is not None or not body.strip() or sha256(body.encode()).hexdigest() != digest:
            raise StateConflict('交付时的 Skill 正文不完整或摘要不匹配')
        texts.append(f'Skill 版本 {identity[0]}\n{body}')
    return '\n\n'.join(texts)


class SkillInvocation:
    def __init__(self, resolve, task, session_id, catalog, fallback, *, runtime=None, project_root=None,
                 render_session_id=None, replay_paths=None):
        self.resolve = resolve
        self.task = task
        self.session_id = session_id
        self.render_session_id = session_id if render_session_id is None else render_session_id
        self.catalog = catalog
        self.fallback = fallback
        self.runtime = runtime
        self.project_root = project_root
        self.replay_paths = replay_paths
        self.resource_root = Path(runtime.store.path).resolve().parent / 'skill-resources' if runtime else None
        self.path_scoped = any('paths' in item for item in catalog.values())
        self._offered = {name for name, item in catalog.items() if 'paths' not in item}
        self._listing = None

    def path_activations(self, path):
        if not self.path_scoped or self.project_root is None:
            return ()
        if self.replay_paths is not None:
            path = self.replay_paths.get(path)
            if path is None:
                return ()
        root = Path(self.project_root)
        if not path.is_relative_to(root):
            return ()
        relative = path.relative_to(root)
        if '..' in relative.parts:
            return ()
        return tuple(name for name, item in self.catalog.items() if 'paths' in item
                     and matches_skill_path(relative, item['paths']))

    def refresh_catalog(self):
        if len(self._offered) < len(self.catalog):
            activated = self.runtime.activated_skill_names(self.session_id) & self.catalog.keys()
            if not activated.issubset(self._offered):
                self._offered.update(activated)
                self._listing = None
        return self.binding().description if self._offered else None

    def offers(self, name):
        return name in self._offered

    async def resource_read_allowed(self, path):
        if self.resource_root is None or not path.is_relative_to(self.resource_root):
            return False
        relative = path.relative_to(self.resource_root)
        if len(relative.parts) < 2 or '..' in relative.parts:
            return False
        digest = relative.parts[0]
        versions = self.runtime.loaded_skill_versions(self.session_id, digest)
        for item in self.catalog.values():
            if item['version'] not in versions:
                continue
            try:
                skill = await self._resolve(item)
            except StateConflict:
                continue
            if path in skill['resources']['files']:
                return True
        return False

    async def _resolve(self, item):
        skill = await self.resolve(self.task, item['version'])
        if 'digest' in item and (item['digest'] != skill['digest'] or
                item['rules_digest'] != (skill.get('acceptance_rules') or {}).get('digest')):
            raise StateConflict('Skill 包或验收规则已与原任务冻结目录不符')
        return skill

    def binding(self):
        # Only reuse the frozen catalog's display text. Loading still verifies the current binding.
        if self._listing is not None:
            return self._listing
        description = ['按任务需要加载下列 Skill。任务匹配时先加载再操作；转换文件时可分别加载输入和输出所需的 Skill。工具权限仍须经过任务授权。',
                       '遇到分页提示时使用相同名称和参数，将 offset 设为提示值继续读取。']
        for name, item in self.catalog.items():
            if name in self._offered and item.get('recommendation'):
                description.append(f'本轮优先加载 {name}：{item["recommendation"]}。')
        alternatives = [f"{name}（{item['alternative']}）" for name, item in self.catalog.items()
                        if name in self._offered and item.get('alternative')]
        if alternatives:
            description.append('同级备选：' + '、'.join(alternatives[:5]) + '。按用户目标和下方简介选用，不要全部加载。'
                               '能判断或结果等价时直接处理；仅当选择会改变结果且无法推断时，先问一个关于预期结果的问题，'
                               '给出简短选项并允许自行补充，不要求用户理解技能名称。')
        selection = self.task['model_selection'] or {}
        context_window = selection.get('context_window', selection.get('skill_listing_context_window'))
        remaining = context_window // 100 if context_window is not None else 4096
        described = set()
        descriptions_exhausted = False
        for name, item in self.catalog.items():
            if name not in self._offered:
                continue
            if descriptions_exhausted:
                description.append(name)
                continue
            summary = ' '.join(item['description'][:1536].split())
            summary = ''.join(c for c in summary if unicodedata.category(c) not in {'Cc', 'Cf'})
            summary = summary.replace('<', '&lt;').replace('>', '&gt;')
            identity = (item['version'], summary)
            if not summary or identity in described:
                description.append(name)
            elif len(summary) > remaining:
                descriptions_exhausted = True
                description.append(name)
            else:
                description.append(f'{name}：{summary}')
                remaining -= len(summary)
                described.add(identity)
        self._listing = replace(SKILL_TOOL, description='\n'.join(description))
        return self._listing

    async def execute(self, call, binding):
        if binding.capability != SKILL_TOOL.capability:
            if self.fallback is not None:
                return await self.fallback.execute(call, binding)
            return ToolResult('denied', '工具未注册')
        if not self.offers(call.arguments['name']):
            return ToolResult('denied', '当前请求未启用该 Skill。')
        offset = int(call.arguments.get('offset', 0))
        if not 0 <= offset < MAX_FILE_BYTES:
            return ToolResult('failed', 'Skill 正文 offset 超出范围。')
        item = self.catalog[call.arguments['name']]
        version = item['version']
        try:
            skill = await self._resolve(item)
        except StateConflict as error:
            return ToolResult('failed', str(error))
        context = runtime_context_bytes(self.task['model_selection'])
        budget = min(32_768, context // 4) if context is not None else 32_768
        rules = skill.get('acceptance_rules')
        prefix = f"已加载项目 Skill {call.arguments['name']}（固定版本 {version}）。\n"
        resources = skill.get('resources')
        resource_root = resources['root'] if resources else None
        if resources and len(resources['files']) > 1:
            prefix = prefix.rstrip('\n') + f' 配套资源目录为 {resource_root}。读取须有当前任务的读取授权。\n'
        arguments = call.arguments.get('arguments', '')
        rule_text = '冻结验收规则：\n' + rules['text'] + '\n' if rules else ''

        def render_body(session_id):
            rendered = render_runtime_skill(skill['markdown'], skill['metadata'], arguments,
                                            resource_root=resource_root, project_root=self.project_root,
                                            session_id=session_id, max_bytes=MAX_FILE_BYTES)
            if rendered is not None:
                return rule_text + rendered.body
            return None

        def first_page_digest(body):
            if body is None or self.runtime is None:
                return None
            digest = sha256(body.encode('utf-8')).hexdigest()
            if self.runtime.has_skill_first_page(self.session_id, version, digest):
                return digest
            return None

        if offset:
            sessions = [self.render_session_id]
            uses_session_id = any('${CLAUDE_SESSION_ID}' in text for text in (skill['markdown'], arguments))
            if self.runtime is not None and uses_session_id:
                sessions.extend(self.runtime.fork_source_sessions(self.session_id))
            invocation_digest = None
            matched_first_page = False
            for session_id in sessions:
                body = render_body(session_id)
                digest = first_page_digest(body)
                if digest is None:
                    continue
                matched_first_page = True
                if offset < len(body):
                    invocation_digest = digest
                    break
            if invocation_digest is None:
                if matched_first_page:
                    return ToolResult('failed', 'Skill 正文 offset 超出范围。')
                return ToolResult('failed', '当前会话没有这份 Skill 正文的首页，请用相同名称和参数从 offset=0 开始。')
        else:
            body = render_body(self.render_session_id)
        if body is None:
            return ToolResult('failed', '渲染后的 Skill 正文超出文件上限。')
        body_bytes = body.encode('utf-8')
        if len(body_bytes) > MAX_FILE_BYTES:
            return ToolResult('failed', '含验收规则的 Skill 正文超出文件上限。')
        data = {'version': version, 'digest': skill['digest'],
                'offset': offset, 'invocation_digest': invocation_digest if offset else sha256(body_bytes).hexdigest()}
        if rules:
            data['rules_digest'] = rules['digest']
        room = budget - len(prefix.encode('utf-8'))
        if len(body) - offset <= room:
            remaining = body[offset:]
            remaining_bytes = remaining.encode('utf-8') if offset else body_bytes
            if len(remaining_bytes) <= room:
                return ToolResult('ok', prefix + remaining, data=data)

        suffix = '\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={offset}。]'
        footer_min_bytes = len(suffix.format(offset=offset + 1).encode('utf-8'))
        page_room = room - footer_min_bytes
        if page_room > 0:
            page = body[offset:offset + page_room].encode('utf-8')[:page_room].decode('utf-8', errors='ignore')
            end = len(page)
            page_bytes = len(page.encode('utf-8'))
            while end:
                footer = suffix.format(offset=offset + end)
                if page_bytes + len(footer.encode('utf-8')) <= room:
                    return ToolResult('ok', prefix + page[:end] + footer, data=data)
                # Crossing an offset digit boundary can require a smaller prefix.
                end -= 1
                page_bytes -= len(page[end].encode('utf-8'))
        return ToolResult('failed', '当前上下文预算无法容纳 Skill 正文。')
