"""Pinned user Skills. Never execute package code on the host."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..agents.executor import runtime_skill_prompt
from ..persistence.database import StateConflict
from ..runtime.docker_sandbox import SandboxError
from ..skills.package import read_package
from ..skills.artifact_rules import artifact_rules, instructions
from ..skills.scheduled.declarations import declaration, normalized


ENTRY = 'scripts/schedule.cjs'


class ScheduledSkills:
    def __init__(self, library, sandbox):
        self.library = library
        self.sandbox = sandbox

    def suggestions(self, text):
        text = normalized(text)
        choices = []
        for item in self.library.callable_versions():
            try:
                doc = self.library.trial_document(item['version'])
                profile = declaration(doc)
                if not profile or doc['dependencies']['capabilities'] or not doc['acceptance_rules']:
                    continue
                if not any(normalized(phrase) in text for phrase in profile['phrases']):
                    continue
                self.library.require_available(item['version'])
            except (ValueError, StateConflict):
                continue
            choices.append(dict(title=profile['title'], source=profile['source'],
                                sections=[rule['title'] for rule in profile['sections'].values()],
                                skill=dict(**item, digest=doc['digest'], script=False)))
        return choices

    def install_template(self, name, *, script=True):
        # Only called for an explicitly confirmed, application-selected local template.
        directory = Path(__file__).resolve().parents[1] / 'skills' / 'scheduled' / name
        if not (directory / 'SKILL.md').is_file():
            raise StateConflict(f'本机缺少业务技能 {name}，请先配置对应的本地模板。未创建计划。')
        digest = read_package(directory).digest
        available = next((item for item in self.library.callable_versions() if item['alias'] == name), None)
        if not available:
            rules = directory / 'acceptance.md'
            self.library.install_local(directory, personal=True, rules_path=rules if rules.exists() else None)
        binding, _ = self.resolve(name, script)
        if binding['digest'] != digest:
            raise StateConflict('本地 Skill 与报告所需版本不同，未覆盖已有版本。')
        return binding

    def resolve(self, alias, script=False):
        choice = next((item for item in self.library.callable_versions() if item['alias'] == alias), None)
        if not choice:
            raise StateConflict('未找到已安装且可调用的个人 Skill，请检查名称和启用状态。')
        version = choice['version']
        self.library.require_available(version)
        doc = self.library.trial_document(version)
        if doc['dependencies']['capabilities']:
            raise StateConflict('此 Skill 依赖额外工具，定时执行不继承交互工具授权。')
        binding = dict(alias=alias, version=version, digest=doc['digest'], script=script)
        if script:
            resources = self.library.runtime_resources(version)
            if self.sandbox is None or resources['root'] / ENTRY not in resources['files']:
                raise StateConflict('需要任务沙箱和 Skill 内的 scripts/schedule.cjs。')
            binding['image'] = self.sandbox.image
        return binding, doc

    def check(self, binding):
        current, doc = self.resolve(binding['alias'], binding['script'])
        if binding != current:
            raise StateConflict('Skill 或沙箱版本已变化，请重新确认计划。')
        return doc

    def prompt(self, binding, text):
        if binding.get('script') is not False:
            raise StateConflict('当前技能未获准作为模型指令执行。')
        doc = self.check(binding)
        content = doc['markdown']
        if doc.get('category') == 'personal' and doc.get('acceptance_rules'):
            content += '\n交稿前按以下配套验收规则自查：\n' + doc['acceptance_rules']['text']
            content += '\n' + instructions(artifact_rules(doc))
        return runtime_skill_prompt(binding['version'], content) + '\n定时任务要求：\n' + text

    async def execute(self, binding, payload, authorize):
        if binding.get('script') is not True or not authorize():
            raise StateConflict('脚本未获授权或计划已失效。')
        await asyncio.to_thread(self.check, binding)
        with self.library.resource_snapshot(binding['version']) as package:
            script = (package / ENTRY).read_bytes()
        return await run_script(self.sandbox, script, payload, authorize)


async def run_script(sandbox, script, payload, authorize):
    with TemporaryDirectory(prefix='outpost-scheduled-') as root:
        directory = Path(root).resolve()
        inputs = directory / 'inputs'
        inputs.mkdir()
        (inputs / 'schedule.cjs').write_bytes(script)
        (inputs / 'input.json').write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), 'utf-8')
        async with sandbox.phase(directory, authorize=authorize, project_check=True) as phase:
            result = await phase.run(['node', '/inputs/schedule.cjs'], timeout=30)
    if result.exit_code or result.truncated or not authorize():
        raise SandboxError('定时脚本执行失败、输出超限或授权失效')
    data = json.loads(result.output)
    if not isinstance(data, dict):
        raise ValueError('需要 JSON 对象')
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    return data
