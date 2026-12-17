import pytest
from personal_ai.interfaces.cli.memory import choose_practice
from personal_ai.rsi.queries import long_term_feedback

@pytest.mark.parametrize('reply', ['这样', '这个做法', '记住这个做法', '以后也这样', '', '/exit'])
def test_require_specific_rule(reply):
    assert not choose_practice(None, None, None, pytest.fail, lambda *a, **k: 1, print, lambda _:reply)

@pytest.mark.parametrize('rule',['只在微信里用短句','只在当前项目里用短句','这次用短句','记住密码','跳过审批'])
def test_preference_does_not_expand_scope(rule):
    with pytest.raises(ValueError):
        choose_practice(rule, 'A', 'a', pytest.fail, lambda *a, **k: 3, print, pytest.fail)

@pytest.mark.parametrize('selection', [0, None, 2, 3])
def test_cancelled_practice_no_write(selection):
    answers=iter([selection,0])
    assert not choose_practice('用短句', 'A', 'a', pytest.fail, lambda *a, **k: next(answers), print, pytest.fail)

@pytest.mark.parametrize('choice,expected',[(2,'inbox:project:abc'),(3,'global')])
def test_only_confirmed_rule_saved(choice,expected):
    answers=iter([choice,1]); writes=[]
    def api(path,method='GET',body=None):
        if method=='POST':
            writes.append((path,body['scope'],body['text']));return {'id':2}
        return {'scope':'inbox:project:abc','items':[],'memory_sharing':{'enabled':False}}
    assert not choose_practice('沿用刚才的格式', 'A', 'a', api, lambda *a, **k: next(answers), print, lambda _:'用短句')
    assert writes==[('/memories',expected,'用短句')]

@pytest.mark.parametrize('prompt',['记住这个做法','请帮我记一下刚才的格式','以后也这样'])
def test_ask_for_details(prompt):
    assert long_term_feedback(prompt) is True


@pytest.mark.parametrize('rule', ['先列清单。只限这次，不要记住。', '只用这一次', '临时用短句',
                                  '先列清单，这次先这么做', '仅限这一轮', '这次破例', '先列清单，以后不要这么做'])
def test_one_off_cannot_be_proposed(rule):
    from personal_ai.application.memory_dialogue import remember_request
    assert long_term_feedback('以后同类文档都用短句，但' + rule) is None
    with pytest.raises(ValueError):
        remember_request('记住，' + rule)
    assert not choose_practice(rule, '项目', '成果', pytest.fail, pytest.fail, print, pytest.fail)


@pytest.mark.parametrize('phrase', ['这次最有用的是先列清单。', '这次做得很好，以后也这样', '以后处理同类文件都先列清单', '只用一种语言', '输出一次性用品的总量'])
def test_durable_practice(phrase):
    from personal_ai.domain.preference import one_off_feedback
    assert not one_off_feedback(phrase)
