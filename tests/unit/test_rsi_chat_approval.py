from hashlib import sha256
from personal_ai.interfaces.cli.revision_approval import approval_request, review_skill_revision


def test_approval_scope():
    assert approval_request('请帮我审核技能修订 # 12', []) == ['12']
    assert approval_request('审核这次改进', ['1']) == ['1']
    assert approval_request('使用新方法', []) is None
    assert approval_request('使用新方法并发送', ['1']) is None
    assert approval_request('能使用新方法吗？', ['1']) is None
    assert '一项' in review_skill_revision(['1','2'], '项目', None, None, None, None)
    assert '不匹配' in review_skill_revision(['1'], '项目', lambda _: {'project_digest':'other'}, None, None, None)


def test_unverified_revision_cannot_be_approved():
    def request(path):
        if path.endswith('release-check'):
            return {'state':'blocked','notice':'需要独立验证'}
        return {'project_digest':sha256('项目'.encode()).hexdigest(),'id':1,'task_id':2,'status':'reviewed','published':False}
    def answer(title, options):
        assert '使用新方法' not in [label for label,_ in options]
        return 2, ''
    assert '没有更改' in review_skill_revision(['1'], '项目', request, None, answer, None)
