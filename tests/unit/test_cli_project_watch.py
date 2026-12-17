import pytest
from personal_ai.interfaces.cli.project_watch import intent, show_watch, _topic, _files


@pytest.mark.parametrize('text', ['怎么实现项目跟进功能', '跟进当前目录的项目进度', '帮我看看项目进度',
    '明天提醒我跟进客户', '帮我关注新闻', '帮我优化项目主动跟进', '帮我关注一下天气', '不要暂停跟进',
    '帮我跟进一下项目进展', '写一个跟进邮件', '我想开发项目跟进的前端', '/periodic watch 1800 4'])
def test_watch_not_requested(text):
    assert intent(text) is None


@pytest.mark.parametrize('text,action', [('帮我盯着点','start'), ('帮我盯一下当前目录的 V5 验收','start'),
    ('有变化跟我说一下','start'), ('帮我盯着这个项目','start'), ('有进展告诉我','start'),
    ('定期看看项目进度','start'), ('帮我持续跟进项目进度','start'), ('这个项目有变动就喊我','start'),
    ('看看跟进简报','report'), ('正在跟进哪些项目','list'), ('暂停跟进','pause'), ('继续跟进','resume'),
    ('停止跟进','cancel'), ('跟进改为每半小时一次','interval'), ('修改提醒方式，跟进只记录','alerts'),
    ('更正跟进：还没验收','correct'), ('验收结束了','close')])
def test_watch_request(text, action):
    assert intent(text) == action


def test_watch_subject():
    assert _topic('帮我盯一下当前目录的 V5 验收，每半小时一次，有进展告诉我') == 'V5 验收'
    assert _files('帮我盯一下验收.md') == ['验收.md']
    assert _files('帮我盯一下 V5 验收，“验收 日志.md”') == ['验收 日志.md']


def test_watch_interactive():
    answers = iter(['验收', '选文件', '1，2', '每半小时一次', '只在卡住时提醒', '确认'])
    writes = []
    def api(path, **kwargs):
        if kwargs:
            writes.append(kwargs['body'])
            return dict(task_id=7, session_id=9)
        if 'permissions' in path:
            return dict(directory='/a', trusted=True, identity='one')
        if 'watch-files' in path:
            return ['记录.md', '验收.md']
        return []
    show_watch(api, '有进展告诉我', 'start', project='/a', model_alias='test', display=lambda m: None, ask=lambda q:next(answers))
    body, = writes
    assert body['topic']=='验收' and body['alert']=='blocked' and not body['count_checks']
    assert body['watch_files']==['验收.md', '记录.md'] and body['interval_seconds']==1800


def test_watch_notice_keeps_draft(monkeypatch, capsys):
    from personal_ai.interfaces.cli.chat import runtime_chat
    from personal_ai.interfaces.cli.terminal import Composer
    monkeypatch.setenv('TERM','xterm-256color')
    monkeypatch.setattr(Composer,'available',True)
    def read(self, *args):
        self.reset('还没写完的草稿')
        self.focused = True
        self.on_focus()
        assert self.text == '还没写完的草稿' and '跟进 #8' in self.status
        return '/exit'
    def api(path, **kwargs):
        if path.startswith('/proactive-chat/session?'):
            return {'watch_notices':[dict(task_id=8,status='project_watch_changed',topic='蓝桥', summary='验收通过')]}
        return {'skill_directories_with_invalid_names': []}
    monkeypatch.setattr(Composer,'read_prompt',read)
    runtime_chat(api, workspace_chat=True)
    assert '蓝桥 · 验收通过' in capsys.readouterr().out


def test_restart_summary_and_table_preview():
    assert intent('重启后跟进还在吗？')=='list'
    assert intent('之前的跟进停了吗？')=='list'
    output=[]
    def api(path):
        if path.endswith('briefings'):
            return [dict(task_id=1,title='验收',session_id=5,summary='【需要处理】验收延期两天，需要调整上线时间。\n\n| 进展 |\n'+'x'*240)]
        return [dict(task_id=1,topic='验收',remaining=4,due_at=1800,interval_seconds=10,alert='important',
                     directory='/demo',session_id=5,watch_files=[],last_check=dict(created_at='2026-12-13T00:00:00+00:00',
                     reason='unchanged',type='project_schedule_skipped',count=3))]
    for action in ('list','report'):
        show_watch(api,'查看跟进',action,project=None,model_alias=None,display=output.append,ask=lambda _:pytest.fail())
    text=' '.join(output)
    assert '没有变化' in text and '合并了 3' in text and '延期两天' in text and '| 进展' not in text
