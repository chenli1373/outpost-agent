import pytest
from personal_ai.application import inbox_dialogue as d
from personal_ai.interfaces.cli.chat import runtime_chat

@pytest.mark.parametrize('text',['刚才那个文件分析完了没','收件箱里的文件整理到哪了','刚才那份报告做完了吗','收件箱里那个表格汇总好了吗'])
def test_lookup(text):
    assert d.lookup(text) and d.action(text)=='history' and d.narrow(text,[{'name':'验收.xlsx'}])

@pytest.mark.parametrize('text',['第二份总结好了吗','第二个处理得怎么样了','第二个，整理到哪一步了？','第二份分析完没有','第二份核对好没'])
def test_followup(text):
    positions,instruction=d.choices(text)
    assert positions==[1] and d.action(instruction)=='history'

@pytest.mark.parametrize('text',['请帮我分析结果','帮我分析记录里的内容','请把分析结果写成报告','重新汇总一下','把对比结果整理成表格'])
def test_action(text):
    assert d.action(text)=='work'

def test_progress_by_id(monkeypatch,capsys):
    inputs=iter(['看看收件箱','第二份总结好了吗','/exit'])
    monkeypatch.setattr('builtins.input',lambda _:next(inputs))
    calls=[]
    def api(path,**kwargs):
        assert path==('/runtime/inbox?before=2' if calls else '/runtime/inbox')
        calls.append(path)
        def row(i):return dict(id=i,path=f'/in/{i}',name='同名.txt',received_at='2026-12-14',source='电脑',tasks=[])
        if len(calls)==1:return [row(2),row(1)]
        return [row(3),row(2),row(1)|{'tasks':[dict(task_id=9,status='completed',goal='总结',files=[])]}]
    runtime_chat(api,unified_inbox=True)
    assert '任务 #9 · 已完成' in capsys.readouterr().out
