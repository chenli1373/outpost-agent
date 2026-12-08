"""中文召回必须覆盖真实调用方，而不是只检查分词函数。"""

import pytest

from personal_ai.knowledge.wiki import Topic, Wiki, WikiReview
from personal_ai.personalization.memory import Memory, MemoryValue
from personal_ai.persistence.database import Store
from personal_ai.runtime.context.builder import select_context


@pytest.mark.parametrize('query', [
    '请把周报的摘要使用列表来展示。',
    '周报：摘要用列表展示，不写成长段。',
    '请在周报摘要中使用列表。',
])
def test_chinese_memory_recall_with_rephrased_request(tmp_path, query):
    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    number = memory.remember(MemoryValue(key='weekly-summary', text='周报摘要使用列表',
                                         kind='preference', scope='alpha'))
    selected, _, provenance = select_context(query, memory.active_for('alpha'),
                                             Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert [row['value'] for row in selected] == ['周报摘要使用列表']
    assert provenance['memory_ids'] == [number]


def test_chinese_wiki_recall_uses_same_normalization(tmp_path):
    wiki = Wiki(tmp_path / 'wiki', tmp_path)
    text = '上下文压缩后需要保留任务目标和未完成事项。'
    wiki.write(Topic(slug='context', title='上下文压缩', tags=['任务恢复'], related=[],
                     summary=text, excerpt=text),
               {'id': 1, 'source': 'notes.md', 'digest': 'test', 'input': text},
               WikiReview(verdict='pass', reason='原文支持'))
    _, pages, provenance = select_context('请解释上下文压缩机制。', [], wiki, task_terms=())
    assert [row['title'] for row in pages] == ['上下文压缩']
    assert provenance['wiki_versions'] == [{'slug': 'context', 'version': 1, 'ticket': 1}]
    assert wiki.search('请解释上下文压缩机制。', pending=False)[0]['slug'] == 'context'


def test_unicode_equivalent_identifiers_match_without_changing_memory(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    number = memory.remember(MemoryValue(key='language', text='ＡＰＩ 使用 Ｐｙｔｈｏｎ',
                                         kind='project_fact', scope='alpha'))
    selected, _, provenance = select_context('Use Python for the API.', memory.active_for('alpha'),
                                             Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert provenance['memory_ids'] == [number]
    assert selected[0]['value'] == 'ＡＰＩ 使用 Ｐｙｔｈｏｎ'


def test_chinese_recall_does_not_reactivate_or_cross_scopes(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    for key, scope, expiry in [('disabled', 'alpha', None), ('other', 'beta', None),
                               ('expired', 'alpha', '2000-01-01T00:00:00Z')]:
        number = memory.remember(MemoryValue(key=key, text='周报摘要使用列表', kind='preference',
                                             scope=scope, expires_at=expiry))
        if key == 'disabled':
            memory.disable(number)
    _, _, provenance = select_context('请把周报的摘要使用列表来展示。', memory.active_for('alpha'),
                                       Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert provenance['memory_ids'] == []


def test_chinese_unrelated_results_are_not_injected(tmp_path):
    memories = [{'id': 1, 'key': 'database', 'value': '数据库迁移使用版本号', 'kind': 'project_fact'}]
    selected, pages, provenance = select_context('周报摘要采用列表', memories,
                                                Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert selected == pages == provenance['memory_ids'] == []


def test_mixed_chinese_identifiers_and_short_query(tmp_path):
    from personal_ai.personalization.retrieval import search_terms

    assert search_terms('Ｐｙｔｈｏｎ项目的API') >= {'python', 'api', '项目'}
    assert not search_terms('使用 the')
    wiki = Wiki(tmp_path / 'wiki', tmp_path)
    text = '发布过程保留原始材料和版本引用。'
    wiki.write(Topic(slug='release', title='发布说明', tags=[], related=[], summary=text, excerpt=text),
               {'id': 1, 'source': 'notes.md', 'digest': 'test', 'input': text},
               WikiReview(verdict='pass', reason='原文支持'))
    assert wiki.search('使用 the') == []
    assert wiki.search('')


def test_confirmed_user_and_feedback_memories_are_stable_while_project_is_query_scoped(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    user = memory.remember(MemoryValue(key='tone', text='中文简洁', kind='user', scope='alpha'))
    feedback = memory.remember(MemoryValue(key='format', text='摘要使用列表', kind='feedback', scope='alpha'))
    project = memory.remember(MemoryValue(key='stack', text='项目使用 Python', kind='project', scope='alpha'))
    selected, _, provenance = select_context('请说明数据库迁移', memory.active_for('alpha'),
                                              Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert [row['key'] for row in selected] == ['tone', 'format']
    assert provenance['memory_ids'] == [user, feedback]
    selected, _, provenance = select_context('请说明项目使用 Python', memory.active_for('alpha'),
                                              Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert [row['key'] for row in selected] == ['tone', 'format', 'stack']
    assert provenance['memory_ids'] == [user, feedback, project]


def test_memory_context_cap_is_shared_by_stable_and_query_memories(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    for number in range(6):
        memory.remember(MemoryValue(key=f'pref-{number}', text=f'偏好 {number}', kind='user', scope='alpha'))
    memory.remember(MemoryValue(key='stack', text='项目使用 Python', kind='project', scope='alpha'))
    selected, _, _ = select_context('项目使用 Python', memory.active_for('alpha'),
                                    Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert len(selected) == 5
    assert all(row['kind'] == 'user' for row in selected)


def test_context_trimming_keeps_stable_preferences_and_exact_provenance(tmp_path):
    from personal_ai.runtime.context import ContextBudget
    from personal_ai.runtime.context.builder import fit_context
    from personal_ai.runtime.context.provenance import context_digest

    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    large = memory.remember(MemoryValue(key='large', text='长偏好' * 400, kind='user', scope='alpha'))
    short = memory.remember(MemoryValue(key='short', text='摘要用列表', kind='feedback', scope='alpha'))
    topic = memory.remember(MemoryValue(key='topic', text='Python 研究资料', kind='reference', scope='alpha'))
    selected = select_context('Python', memory.active_for('alpha'), Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    assert selected[2]['memory_ids'] == [large, short, topic]
    budget = ContextBudget(context_window=1800, output_reserve=256)
    prompts, fitted = fit_context('source', 'Python', selected, budget, [lambda data: data], 'Execution')
    assert [row['key'] for row in fitted[0]] == ['short']
    assert fitted[2]['memory_ids'] == [short]
    assert fitted[2]['context_digest'] == context_digest(fitted[0], fitted[1])
    assert budget.fits(prompts[0])
    # The original context is shared by evaluation arms and must remain frozen.
    assert selected[2]['memory_ids'] == [large, short, topic]
    assert [row['key'] for row in selected[0]] == ['large', 'short', 'topic']


def test_topic_context_is_trimmed_before_stable_preferences(tmp_path):
    from personal_ai.runtime.context import ContextBudget
    from personal_ai.runtime.context.builder import fit_context

    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    stable = memory.remember(MemoryValue(key='tone', text='使用中文回答' * 40, kind='user', scope='alpha'))
    memory.remember(MemoryValue(key='topic', text='Python', kind='project', scope='alpha'))
    selected = select_context('Python', memory.active_for('alpha'), Wiki(tmp_path / 'wiki', tmp_path), task_terms=())
    import json
    rendered = json.dumps({'source': 'source', 'packet': 'Python', 'confirmed_context': selected[0],
                           'wiki_context': []}, ensure_ascii=False)
    budget = ContextBudget(context_window=(len(rendered.encode('utf-8')) + 2) // 3 + 1024 + 256 - 1, output_reserve=256)
    _, fitted = fit_context('source', 'Python', selected, budget, [lambda data: data], 'Execution')
    assert fitted[2]['memory_ids'] == [stable]
    assert [row['key'] for row in fitted[0]] == ['tone']
