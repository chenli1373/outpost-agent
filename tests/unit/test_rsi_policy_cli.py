from personal_ai.interfaces.cli.rsi import policy_request,manage_revision
from hashlib import sha256


def test_scoped_policy():
    assert policy_request('以后改之前先问我',[]) is None
    assert policy_request('以后格式调整可以自动改？',['2']) is None
    assert policy_request('以后格式调整可以自动改',['2'])==('auto',None)
    assert policy_request('以后改之前先问我',['2'])==('ask',None)
    assert policy_request('以后会自动改吗？',['2'])==('policy',None)
    project=sha256(b'p').hexdigest()
    writes=[]
    def api(path,method='GET',body=None):
        if 'revisions' in path:
            return dict(project_digest=project,status='prepared',parent='v')
        if path.endswith('/v'):
            return dict(category='personal',alias='brief',skill_id=3)
        if method=='PUT':
            writes.append(body)
            return dict(enabled=body['enabled'])
        return dict(project_digest=project,enabled=False,skill_id=3,scope='presentation_only',revision=9)
    def change(action,p='p',choice=1):
        return manage_revision((action,None),p,['2'],api,lambda *a,**kw:choice)
    assert '当前没有更改' in change('auto','other')
    assert '保留原设置' in change('auto',choice=None)
    assert '没有允许' in change('policy')
    assert not writes
    assert '已允许' in change('auto')
    assert writes==[dict(project_key='p',enabled=True,expected_revision=9)]


def test_busy_revision_does_not_request_another_trial():
    for state, notice in [('running','正在调整'),('queued','排队'),('interrupted','中断')]:
        def api(path):
            return dict(project_digest=sha256(b'p').hexdigest(),status='prepared',task_id=1,
                        execution=dict(state=state,interruption_notice='中断。' if state=='interrupted' else None))
        result=manage_revision(('combine',None),'p',['2'],api,None)
        assert notice in result and '查看技能修订2' in result


def test_explanation_shows_original_request_after_superseded():
    from personal_ai.interfaces.cli.rsi import explanation_text
    text=explanation_text(dict(id=2,status='superseded',feedback_history=['请保留原始编号'],review=None))
    assert '原始要求  请保留原始编号' in text and '已有更新的要求' in text


def test_record_only_requires_current_revision_and_reports_partial_change():
    from personal_ai.interfaces.cli.rsi import _record_suggestions
    assert policy_request('只记建议', []) is None
    assert policy_request('关闭这个技能的自动优化', ['1']) == ('record', None)
    assert policy_request('只记建议并发布', ['1']) is None
    policy = dict(skill_id=3, revision=5, enabled=True)
    writes=[]
    def run(epochs):
        def request(path, method='GET', body=None):
            if method == 'GET':
                return [dict(id=2, epoch=next(epochs), skill_id=3), dict(id=9,epoch=4,skill_id=7)]
            writes.append(path)
            if method == 'PUT':
                assert body == dict(enabled=False, project_key='p',expected_revision=5)
                return dict(enabled=False)
            raise TimeoutError()
        return _record_suggestions('p', 'name', '/policy', policy, request, lambda *a, **k: 1)
    assert '已变化' in run(iter([5,6])) and not writes
    assert '未能确认修订 #2' in run(iter([5,5]))
    assert writes == ['/policy', '/skill-library/revisions/2/revoke?expected_epoch=5']
