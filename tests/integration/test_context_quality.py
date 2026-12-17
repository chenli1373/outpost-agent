from personal_ai.domain.conversation_quality import anchors, excerpt, pressure
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords


def test_identifier_and_quote():
    terms = anchors('看看 R-107 和「资料名称」')
    assert excerpt('先前只有 R-1072', terms)[1]==0
    text = 'a'*500+' R-107 是周一'+'b'*400+'资料名称是月亮'+'c'*500
    result, count = excerpt(text, terms)
    assert count==2 and '周一' in result and '月亮' in result


def test_lookup_and_handoff(tmp_path):
    chat=ProactiveChatRecords(Store(tmp_path/'db'))
    chat.user_activity(content='先讨论材料。必须匿名。预算为300元。')
    detail = '示意。'*1800+' Q-467 是特定样本。'+'说明。'*1700
    for _ in range(3):chat.user_activity(content=detail)
    chat.user_activity(content='预算改为275元。')
    for i in range(70):chat.user_activity(content='日常笔记 '+str(i))
    chat.user_activity(content='找出 Q-467 和最新预算')
    hints={}
    recent,work=chat.conversation_context(chat.messages(limit=64), hints=hints)
    assert '特定样本' in str(work) and '275' in str(work) and '必须匿名' in str(work)
    assert hints['long_work'] and len(recent)<=25
    assert chat.messages()[1]['content']==detail
    chat.user_activity(content='新工作：其他')
    hints={}
    assert '特定样本' not in str(chat.conversation_context(chat.messages(limit=64), hints=hints)) and not hints


def test_deduplicate_without_mutating_chat(tmp_path):
    chat=ProactiveChatRecords(Store(tmp_path/'db'))
    detail='相同的材料'*100
    for _ in range(5):chat.user_activity(content=detail)
    before=chat.messages()
    recent,_=chat.conversation_context(before)
    assert len(recent)==1 and len(chat.messages())==5
    assert not pressure(before,lambda _:False,1000)


def test_huge_early_turn_stays_in_excerpts(tmp_path):
    chat=ProactiveChatRecords(Store(tmp_path/'db'))
    chat.user_activity(content='新工作：档案')
    chat.user_activity(content='必须匿名。'+'资料。'*4000+'Q-941 柜号77。'+'其他。'*3000)
    chat.complete(chat.reserve(source='reply'),'收到')
    for n in [45, 68, 22]:
        chat.user_activity(content=f'预算改成{n}元')
        chat.complete(chat.reserve(source='reply'),'收到')
    chat.user_activity(content='请核对 Q-941 和预算')
    recent, work=chat.conversation_context(chat.messages())
    assert len(str(recent)) < 2000 and '柜号77' in str(work) and '必须匿名' in str(work)
