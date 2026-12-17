import pytest
from personal_ai.interfaces.wechat import _named_choices

@pytest.mark.parametrize('text', ['我选春季预算,只说金额','选择春季预算:只说金额','春季预算\n只说金额','就选春季预算,只说金额'])
def test_named_choice(text):
    assert _named_choices(text,['秋季预算','春季预算'])==[(1,'只说金额')]

def test_do_not_guess():
    assert not _named_choices('不要选春季预算',['春季预算'])
    assert not _named_choices('春季预算怎么样了',['春季预算'])
    assert len(_named_choices('选工作',['工作','工作']))==2
    assert len(_named_choices('工作,初稿',['工作','工作，初稿']))==2

@pytest.mark.parametrize('text,expired,titles,expected', [
    ('我选第二项，简短点',True,['书架','桌椅'],'过期'),
    ('我选书架，简短点',True,['书架','桌椅'],'过期'),
    ('选书架',False,['书架','书架'],'多件工作'),
    ('取消',False,['书架','桌椅'],'已取消'),
    ('我选书架，简短点',False,['书架','桌椅'],True),
    ('选第二项，简短点',False,['桌椅','书架'],True),
    ('我想讨论书架',False,['桌椅','书架'],None),
])
def test_binding(text, expired, titles, expected):
    import json,sqlite3,time
    from personal_ai.interfaces.wechat import WeChatConnector
    with sqlite3.connect(':memory:') as db:
        db.row_factory=sqlite3.Row
        db.executescript('''CREATE TABLE wechat_private_inputs(id, generation, selection,text,work_question,work_answer,status);
            CREATE TABLE wechat_private_outbox(input_id, status);
            INSERT INTO wechat_private_outbox VALUES(1,'sent');''')
        question={'stamp':'q','expires':time.time()+(-10 if expired else 60),'prompt':'上次那个怎么样了？','works':[{'number':i+7,'title':title} for i,title in enumerate(titles)]}
        db.execute("INSERT INTO wechat_private_inputs VALUES(1,1,'daily:1','菜单',?,NULL,'daily_reply')",(json.dumps(question),))
        db.execute("INSERT INTO wechat_private_inputs VALUES(2,1,'daily:1',?,NULL,NULL,'new')",(text,))
        result=WeChatConnector._question_answer(db,db.execute('select * from wechat_private_inputs where id=2').fetchone())
        row=db.execute('select * from wechat_private_inputs where id=2').fetchone()
        if isinstance(expected,str):assert expected in result
        else:assert result is expected
        if expected is True:
            assert json.loads(row['work_answer'])=={'stamp':'q','note':'简短点','number':7+titles.index('书架')}
        else:assert row['work_answer'] is None
