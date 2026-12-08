"""旧工作流测试显式注入合成个人 Skill；生产及新安装测试不自动播种。"""

from pathlib import Path

import pytest


@pytest.fixture
def legacy_personal_skills(monkeypatch):
    from personal_ai.skills.registry import BASELINE, WEEKLY, SkillVersions
    from personal_ai.skills import identity

    original = SkillVersions.__init__
    fixtures = Path(__file__).parent / 'fixtures' / 'skills'
    documents = {BASELINE: (fixtures / 'research.md').read_text(),
                 WEEKLY: (fixtures / 'weekly.md').read_text()}

    def initialize(self, store, baseline=BASELINE, capability_registry=None):
        original(self, store, baseline, capability_registry)
        if baseline in documents:
            with store.session() as db:
                db.execute('INSERT OR IGNORE INTO skill_versions(id,markdown) VALUES (?,?)',
                           (baseline, documents[baseline]))
            identity.initialize(store)
    monkeypatch.setattr(SkillVersions, '__init__', initialize)


@pytest.fixture(scope='session')
def node_script_environment_sources(tmp_path_factory):
    """仅用于Node原生工程测试的完整动态依赖夹具，不缩小生产库目录。"""
    import re
    import shutil
    import subprocess
    from personal_ai.adapters.pi.runner import ROOT

    root = tmp_path_factory.mktemp('node-script-environment')
    node = (ROOT / 'node_modules/node/bin/node').resolve(strict=True)
    listing = subprocess.run(['ldd', str(node)], capture_output=True, text=True, check=True, timeout=10)
    mounts = {node: node}
    for item in re.findall(r'(/[^\s()]+)', listing.stdout):
        library = Path(item)
        target = Path('/') / library.parts[1]
        source = root / library.parts[1]
        destination = source / library.relative_to(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(library, destination)
        mounts[target] = source
    return mounts, root / 'cache'


@pytest.fixture
def small_script_runtime(monkeypatch, node_script_environment_sources):
    from dataclasses import replace
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.artifacts.script_environment import ScriptEnvironmentCache
    from personal_ai.capabilities.skill_shell import SkillShell
    from personal_ai.runtime.script_environment import RuntimeScriptEnvironments

    sources, cache = node_script_environment_sources
    original_shell = PiModelAdapter._prepare_skill_shell
    original_manager = RuntimeScriptEnvironments.__init__

    def shell(adapter):
        result = original_shell(adapter)
        if result is not None:
            result = replace(result, runtimes=tuple(item for item in result.runtimes if item.name == 'node'))
            adapter._policy.skill_shell = result
        return result

    def manager(self, runtime):
        original_manager(self, runtime)
        self.cache = ScriptEnvironmentCache(cache)

    monkeypatch.setattr(PiModelAdapter, '_prepare_skill_shell', shell)
    monkeypatch.setattr(SkillShell, 'runtime_sources', lambda _: sources)
    monkeypatch.setattr(RuntimeScriptEnvironments, '__init__', manager)
