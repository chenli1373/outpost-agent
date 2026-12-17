from types import SimpleNamespace

import pytest

from personal_ai.application.calendar_tasks import _checked_content
from personal_ai.application.scheduled_reports import bind_source
from personal_ai.persistence.database import StateConflict
from personal_ai.skills.artifact_rules import artifact_rules
from personal_ai.skills.scheduled.catalog import SOURCES
from personal_ai.skills.scheduled.profiles import web_execution


def test_no_implicit_writer():
    for source in ('web', 'provided'):
        spec = {'text': '整理技术周报'}
        bind_source(None, SOURCES[source], spec)
        assert not SOURCES[source].execution(spec).writer
        assert 'skill' not in spec


def test_profile_uses_only_frozen_sections():
    profile = dict(title='观察', sections={'changes': {'title': '变化', 'max': 2}})
    result = web_execution(dict(delivery_profile=profile))
    assert result.indexed and result.title == '观察'


def test_check_partial_does_not_discard_draft():
    rules = artifact_rules({'acceptance_rules': {'text': '''---
artifact_checks:
  sections:
    - {heading: 记录, structure: 列表}
---
'''}})
    spec = {'artifact_checks': rules}
    draft = '## 记录\n- 内容'
    assert _checked_content(spec, draft) == (draft, False)
    text, partial = _checked_content(spec, '原始内容')
    assert partial and '待核对' in text and '原始内容' in text


def test_processor_requires_confirmed_identical_version():
    source = next(e for e in SOURCES.values() if e.collector)
    metadata = {'schedule': dict(title='观察', phrases=['变化趋势'], source=source.key)}
    skills = SimpleNamespace(check=lambda _: dict(category='personal', metadata=metadata))
    binding = dict(alias='observe', version='1', digest='abc', script=False)
    processor = binding | dict(script=True, image='sandbox')
    for wrong in (None, processor | {'version': '2'}, binding):
        with pytest.raises(StateConflict):
            bind_source(skills, source, dict(skill=binding, processor=wrong))
    spec = dict(skill=binding, processor=processor)
    bind_source(skills, source, spec)
    assert spec['sampling'] == spec['transform'] == processor


@pytest.mark.parametrize('index,day,expected', [(2,None,True),(1,None,False),(True,None,False),
                                               (2,'2026-12-09',False),(2,'2026-12-10',True)])
def test_date_must_come_from_selected_passage(index, day, expected):
    from personal_ai.skills.scheduled.profiles import article_sections
    from personal_ai.skills.scheduled.articles import verify_articles
    from personal_ai.runtime.report_search import indexed_body
    page = 'a' * 80 + ' December 10, 2026. The author released the update.'
    assert 'date_ref=2, date=2026-12-10' in indexed_body(page)
    url = 'https://example.org/article'
    item = dict(kind='updates', url=url, date_ref=index, refs=[2,1], markdown='作者发布更新。')
    if day:
        item['date'] = day
    status, _ = article_sections(dict(first='2026-12-07', end='2026-12-14'), [item], {url:[page]},
                                 verify_articles, {'updates':dict(title='更新', min=1, max=1)})
    assert (status == 'completed') == expected


def test_curated_checks_each_candidate_and_all_required_sections():
    from personal_ai.skills.scheduled.profiles import render_sections
    from personal_ai.skills.scheduled.articles import verify_articles
    profile = dict(sections={'updates': dict(title='更新', min=1, max=3)})
    spec = dict(delivery_profile=profile, declaration_version=1)
    inputs = dict(first='2026-12-07', end='2026-12-14')
    url = 'https://example.org/article'
    page = 'a' * 80 + ' December 10, 2026. The author released the update.'
    valid = dict(kind='updates', url=url, date='2026-12-10', markdown='作者发布更新。')
    data = dict(status='completed', items=[valid, valid | dict(url=url+'/invalid', markdown='未核实。')])
    def run(pages):
        return render_sections(spec, inputs, data, {url: pages}, verify_articles)
    assert run([page])[0] == 'insufficient'
    profile['selection'] = 'curated'
    status, text = run([page])
    assert status == 'completed' and '作者发布更新' in text and '未核实。' not in text
    assert run([page, page.replace('author', 'editor')])[0] == 'insufficient'
    assert run([page + ' word' * 700 + ' December 10, 2026.'])[0] == 'insufficient'
    profile['sections']['updates']['min'] = 2
    assert run([page])[0] == 'insufficient'


def test_snapshot_ids_are_trusted_only_when_observed_twice():
    from personal_ai.skills.scheduled.snapshots import snapshot_inputs, selected
    inputs = snapshot_inputs({'a': dict(finish=23), 'b': dict(finish=24)}, [{'a': (12, 10)}], 1)
    assert selected(inputs, dict(index=0, ids=['a']), 1)['top'][0]['start'] == 12
    for result in (dict(index=True, ids=['a']), dict(index=0, ids=['b']), dict(index=0, ids=[{}])):
        with pytest.raises(ValueError):
            selected(inputs, result, 1)
