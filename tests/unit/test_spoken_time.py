from personal_ai.interfaces.cli.calendar import calendar_intent

def test_relative():
    assert calendar_intent('过十秒帮我整理清单')=='十秒后帮我整理清单'
    assert calendar_intent('麻烦你再过半个小时提醒我取快递')=='30分钟后提醒我取快递'
    assert calendar_intent('等五分钟再替我写个通知')=='五分钟后帮我写个通知'
    assert calendar_intent('等半小时') is None
    assert calendar_intent('不要过五分钟提醒我') is None
    assert calendar_intent('如果过五分钟提醒我，会怎么样？') is None

def test_frequency_does_not_override_total():
    from personal_ai.interfaces.cli.project_watch import show_watch
    for suffix,total in [('，共两次',2),('',48)]:
        writes=[]
        def api(path,**kwargs):
            if kwargs:
                writes.append(kwargs['body'])
                return dict(task_id=7,session_id=9)
            if 'permissions' in path:
                return dict(directory='/a',trusted=True,identity='one')
            return []
        show_watch(api,'帮我盯着这个项目的布置，每隔二十秒检查一次'+suffix,'start',project='/a',model_alias='test',display=lambda m:None,ask=lambda q:'确认')
        assert writes[0]['repetitions']==total and writes[0]['interval_seconds']==20
