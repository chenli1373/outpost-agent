from urllib.error import HTTPError

import pytest
from personal_ai.interfaces.cli.review_history import review_request, explain_reviews, show_review


PASS = dict(verdict='pass', model='test', file_sha256='a', read_results=[1], evidence_sha256={'draft':'a'})


def test_scope():
    assert review_request('查看任务 #2 的审核记录', 1, (4, 5)) == (2, None)
    assert review_request('为什么两次审核不一样？', 1, None) == (1, None)
    assert review_request('那到底要不要改？', 1, (4, 5)) == (4, 5)
    assert not review_request('那到底要不要改？', 1, None)
    assert not review_request('帮我写一份审核记录', 1, None)


def test_disagreement():
    review = dict(PASS, verdict='revise', findings=['\x1b错误\n状态'], evidence=[dict(finding_index=0,
        draft=dict(start_line=2,end_line=2),basis=dict(start_line=1,end_line=3,source='packet'),kind='statement')])
    text = explain_reviews(review, PASS)
    assert '无法判定' in text and '稿件第 2 行，对照材料第 1 至 3 行' in text
    assert '错误 状态' in text and '\x1b' not in text
    assert '无法确认' in explain_reviews(PASS, dict(review, model='other'))
    assert '无需' in explain_reviews(PASS, dict(PASS, suggestions=['润色']))


@pytest.mark.parametrize('choice', [0,1,2])
def test_select(choice, capsys):
    routes = []
    def api(path):
        routes.append(path)
        if path.endswith('/3'):
            return {'artifacts':[dict(kind='runtime_file', id=n) for n in (1,2)]}
        if path.endswith('true'):
            raise HTTPError(path,404,'',{},None)
        return PASS
    result = show_review((3,None),api,lambda *args:choice)
    if not choice:
        assert result is None and len(routes)==1
        return
    assert result == (3,choice)
    assert routes[-1] == f'/runtime/tasks/3/artifacts/{choice}/review?compare_saved=true'
    assert '无法比较' in capsys.readouterr().out
