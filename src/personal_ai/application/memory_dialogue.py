"""识别电脑端用户明确提出的记忆操作，歧义交给本地选择界面。"""
import re
from hashlib import sha256

_EXPLICIT = re.compile(r'(?:请你?|麻烦你?|能不能|可以)?(?:帮我)?(?:以后|从现在开始)?(?:记住|记一下|记下来)\s*[:：，,]?\s*(.*)')
_PROJECT = re.compile(r'(?:只在|仅在|在|只对|仅对)?(?:这个|当前|本|该)项目(?:里面|里|中|下)?')
_TEMP = re.compile(r'这次|本次|今天|这一轮|临时|这轮|这段对话|本会话|这次会话')


def remember_request(text, *, project_key=None):
    match = _EXPLICIT.fullmatch(text.strip())
    if not match:
        return None
    value = match[1].strip(' \t，,。；;！!')
    if re.search(r'密码|密钥|口令|私钥|cookie|api[ _-]?key|token|password|secret', value, re.I):
        raise ValueError('为保护隐私，不保存可能含有凭据的内容。')
    if _TEMP.search(value):
        raise ValueError('这条要求有临时限制，没有写入长期记忆。可以直接说这次怎么做。')
    if not value or len(value) > 2000 or value in ('这个', '这点', '这件事', '了吗', '了') or value.endswith(('吗','?','？')):
        raise ValueError('没有保存。请直接告诉我要记住的具体内容。')
    scope = 'global'
    if _PROJECT.search(value):
        scope = str(project_key) if project_key else None
        value = _PROJECT.sub('', value, count=1).strip(' ，,：:')
    if not value or re.search('项目|仅限|只在|只对|只限|仅在|仅对|不要记|别记|自动批准|无需审批|跳过审批', value):
        raise ValueError('没有保存。请说明具体内容与范围，例如“请记住，只在当前项目里使用短标题”。记忆不能授予操作权限。')
    digest = sha256(value.encode()).hexdigest()[:24]
    return {'key': f'natural_{digest}', 'text': value, 'scope': scope, 'kind': 'user', 'expires_at': None}


def intent(text):
    text = re.sub(r'^(?:请你?|麻烦你?)?(?:帮我)?', '', text.strip().rstrip('。！？?!'))
    if text in ('你记得我哪些事情','你记得我什么','你对我了解多少','查看个人记忆','看看我的记忆','查看我的偏好','你记住了什么'):
        return 'list', '', ''
    if text in ('开启记忆共享','允许聊天使用我的记忆','开启个人记忆共享'):
        return 'enable', '', ''
    if text in ('关闭记忆共享','关闭个人记忆共享','不要再共享我的记忆'):
        return 'disable', '', ''
    if match := re.fullmatch(r'(?:删除|删掉|清除)(?:我的)?((?:这条|个人|长期)?记忆(?:\s*[#＃]?\s*\d+)?|第\d+条记忆)', text):
        return 'delete', match[1] if re.search(r'\d', match[1]) else '', ''
    if match := re.fullmatch(r'把(?:我的)?((?:这条|个人|长期)?记忆(?:\s*[#＃]?\s*\d+)?)\s*(?:删掉|删除|忘掉|清除)', text):
        return 'delete', match[1] if re.search(r'\d', match[1]) else '', ''
    if match := re.fullmatch(r'(?:忘掉|忘记|停用|别再使用|不要再使用)(?:我的|关于)?(.{1,100})', text):
        if text.startswith(('忘掉', '忘记')):
            return 'delete', '' if match[1] in ('这条记忆', '这件事', '这个') else match[1].strip(), ''
        if re.search('记忆|偏好|习惯|称呼', match[1]):
            return 'forget', match[1].strip(), ''
    if match := re.fullmatch(r'(?:把|将)(?:我的)?(.{1,80}?)(?:改为|改成|更新为)(.{1,1600})', text):
        if re.search('记忆|偏好|习惯|称呼|昵称|叫法', match[1]):
            return 'correct', match[1].strip(), match[2].strip()
    if text in ('这条记忆是怎么来的', '这条记忆哪来的', '查看记忆来源'):
        return 'source', '', ''
    if text in ('查看记忆历史', '查看记忆修改历史', '看看记忆怎么改过'):
        return 'history', '', ''
    if match := re.fullmatch(r'(?:查看|看看)?(?:个人)?记忆\s*[#＃]?\s*(\d+)\s*(?:的)?(?:来源|是怎么来的|哪来的)', text):
        return 'source', match[1], ''
    if match := re.fullmatch(r'(?:查看|看看)?(?:个人)?记忆\s*[#＃]?\s*(\d+)\s*(?:的)?(?:历史|修改记录|怎么改过)', text):
        return 'history', match[1], ''


def candidates(rows, target):
    number = re.fullmatch(r'(?:第|(?:个人|长期)?记忆)?\s*[#＃]?\s*(\d+)(?:条记忆)?', target)
    if number:
        return [r for r in rows if str(r['id']) == number[1]]
    if target in ('称呼', '昵称', '叫法'):
        return [r for r in rows if re.search(r'称呼|昵称|叫法|叫我|喊我|称我', r['value'])]
    return [r for r in rows if target in r['value'] or target == r['key']]
