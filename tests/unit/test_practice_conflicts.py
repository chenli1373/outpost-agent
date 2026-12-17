import pytest
from personal_ai.domain.preference import practice_key
from personal_ai.domain.work_events import repeated_methods, needs_condition, review_observations
from personal_ai.persistence.repositories.work_context import WorkContext


@pytest.mark.parametrize('first,second', [('回复语言用中文','回复语言是中文'), ('默认格式为表格','格式使用表格'), ('叫我阿木','称呼我为阿木')])
def test_same_value(first,second):
    assert practice_key(first) == practice_key(second)


def observations(*texts):
    return [(next(review_observations('最有用的是'+text)), dict(message=i,task=i,work=i,artifact=i))
            for i,text in enumerate(texts,1)]


def test_conditions_and_objects():
    assert not repeated_methods(observations('回复语言用中文','写作语言用中文','仅在内部回复语言用中文','当发给同事时回复语言用中文'))
    assert practice_key('格式用PDF') != practice_key('格式用pdf')


def test_conflicts_and_receipts():
    original = observations('回复语言用中文','回复语言用中文')
    old = dict(method='回复语言用中文', support=[s | {'quote': o['statement']} for o,s in original], exceptions=[])
    cases = observations('回复语言用中文','回复语言用中文','回复语言设置为中文','回复语言使用英文')
    current, = repeated_methods(reversed(cases[:3]))
    conflict, = repeated_methods(cases)
    assert conflict['exceptions'][0]['alternative']=='回复语言使用英文'
    for owner in (0, 5):
        digest = WorkContext.method_revision(owner,'project',old)
        assert WorkContext.method_revision(owner,'project',current)==digest
        assert WorkContext.method_revision(owner,'project',conflict)!=digest
    for rule in [None,'好的','回复语言是英文','回复语言设置为中文','回复语言为法文','以后用中文']:
        assert needs_condition(conflict,rule)
    assert not needs_condition(conflict,'给同事回复时用中文')
    assert not needs_condition(current,None)

@pytest.mark.parametrize('text,expected',[('当前项目里面向新手解释时先写标题','面向新手解释时先写标题'),('当前项目里面用短句','用短句'),('当前项目里，面试时先提问','面试时先提问')])
def test_scope_boundary(text,expected):
    from personal_ai.application.memory_dialogue import remember_request
    assert remember_request('记住，只在'+text,project_key='/work')['text']==expected
