"""验证待保存的记忆内容、期限和作用域；不决定是否调用记忆操作。"""
from datetime import datetime, timedelta, timezone
import re

from ..domain.preference import EXPLICIT_MEMORY, history_matches, natural_key, one_off_feedback

_CHANNEL = re.compile(r'^(以后|今后|从现在开始)?(?:只在|仅在|仅限|只对|在)?微信(?:聊天里|聊天中|里面|里|中|端|上|回复时|聊天时|(?=都|只|用|叫我))')
_PROJECT = re.compile(r'(?:只在|仅在|在|只对|仅对)?(?:这个|当前|本|该)项目(?:里面(?!向)|里|中|下)?')
_TEMP = re.compile(r'这次|本次|这一轮|临时|这轮|这段对话|本会话|这次会话')
_DAY = r'今天|明天|后天|本周末?|(?:本|这|下)?周[一二三四五六日天]|\d{4}-\d{1,2}-\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日'
_END = re.compile(rf'(?:[，,；; ]*(?:有效期?[至到]|使用到|用到|保留到|截至|截止到)|[，,；; ]+到)\s*({_DAY})$')
_START = re.compile(r'^(?:仅限|只在|仅在)?(今天|本周|这周)[，, ]*')
_PIN = re.compile(r'(?:[，,；;、 ]*(?:这个对我很重要|请始终记住|始终记住|一直记住|长期记住))+$')


def _duration(value, now):
    day = None
    if match := _END.search(value):
        value, day = value[:match.start()].strip(), match[1]
    elif match := _START.match(value):
        value, day = value[match.end():], match[1]
    if re.search(r'今天|明天|后天|本周|这周|下周|这几天|近期|最近|暂时|有效期|有效[至到]|截止|截至|保留到|用到|到周[一二三四五六日天]|接下来.{0,6}[天周月]|未来.{0,5}[天周月]', value):
        raise ValueError('没有保存。请只写一个明确的截止日期，例如“请记住，回答简短一点，有效到本周末”。')
    if not day:
        return value, None
    today = now.date()
    if day[0].isdigit():
        try:
            end = datetime.strptime(day, '%Y-%m-%d' if '-' in day else '%Y年%m月%d日').date()
        except ValueError:
            raise ValueError('日期无效，没有保存。请核对年月日。') from None
    elif '周' in day:
        target = 6 if day[-1] in '周末天' else '一二三四五六日'.index(day[-1])
        days = target - today.weekday()
        if day.startswith('下') or (day.startswith('周') and days < 0):
            days += 7
        end = today + timedelta(days=days)
    else:
        end = today + timedelta(days={'今天': 0, '明天': 1, '后天': 2}[day])
    if end < today or end == datetime.max.date():
        raise ValueError('截止日期已过或超出范围，没有保存。请重新指定日期。')
    # 使用下一天本地零点作为排他上限，覆盖截止日最后一秒。
    midnight = datetime.combine(end + timedelta(days=1), datetime.min.time()).astimezone()
    return value, midnight.astimezone(timezone.utc).isoformat()


_CORRECTION = re.compile(
    r'(?:(?:我)?(?:以前|之前|原来)?(?:喜欢|偏爱|爱好是|兴趣是)(?P<old>[一-鿿a-zA-Z0-9·-]{1,24})[，,；;]\s*)?'
    r'(?:我)?(?:现在|如今|目前)?(?:不再?喜欢|不爱|不再偏爱)(?P<denied>[一-鿿a-zA-Z0-9·-]{0,24}?)了?'
    r'(?:[，,；;]\s*(?:最近|近期)(?:在|开始)?(?P<recent>[^。；;？?\n]{1,100}))?'
)


def preference_correction(text):
    """提取明确否定的旧值；条件、转述、疑问及互相矛盾的对象不作推断。"""
    match = _CORRECTION.fullmatch(text.strip().rstrip('。！!'))
    if not match:
        return None
    old = match['old'] or match['denied']
    if not old or old.endswith(('吗', '呢', '吧')) or match['denied'] not in ('', old):
        return None
    return {'slot': '兴趣', 'old': old, 'recent': match['recent']}


def explicit_memory_quote(original):
    """返回明确记忆请求中可核对的完整正文；普通聊天返回 None。

    入口层可用它在模型没有产出结构化控制时补上同一受控路由。
    最终保存仍必须经过原文核对、敏感信息检查和统一事务；明确的全局记忆请求
    不再额外要求用户重复确认，删除、更正和局部范围操作仍走确认链路。
    """
    source = original.strip().rstrip('。！!')
    match = EXPLICIT_MEMORY.fullmatch(source)
    if not match:
        return None
    value = match[1].strip(' \t，,。；;！!')
    return value or None


def validate_memory_quote(original, quote):
    """模型只能去掉请求前缀和句末标点，不能摘掉作用域或期限。"""
    from ..persistence.database import StateConflict
    source = original.strip().rstrip('。！!')
    match = EXPLICIT_MEMORY.fullmatch(source)
    content = match[1] if match else source
    if not quote or content.strip() != quote.strip().rstrip('。！!'):
        raise StateConflict('无法核对完整的记忆内容和范围，没有保存。请单独说明要记住的内容。')


def remember_request(text, *, project_key=None, now=None):
    text = text.strip().rstrip('。！!')
    match = EXPLICIT_MEMORY.fullmatch(text)
    if not match:
        return None
    value = match[1].strip(' \t，,。；;！!')
    pinned = bool(_PIN.search(value))
    if pinned:
        value = _PIN.sub('', value).strip(' \t，,。；;！!')
    if re.search(r'密码|密钥|口令|私钥|cookie|api[ _-]?key|token|password|secret', value, re.I):
        raise ValueError('为保护隐私，不保存可能含有凭据的内容。')
    if _TEMP.search(value) or one_off_feedback(value):
        raise ValueError('这条要求有临时限制，没有写入长期记忆。可以直接说这次怎么做。')
    value, expires_at = _duration(value, now or datetime.now().astimezone())
    if not value or len(value) > 2000 or value in ('这个', '这点', '这件事', '了吗', '了') or value.endswith(('吗','?','？')):
        raise ValueError('没有保存。请直接告诉我要记住的具体内容。')
    scope = 'global'
    channel = _CHANNEL.search(value)
    if channel:
        scope = 'channel:wechat'
        value = ((channel[1] or '') + value[channel.end():].lstrip(' ，,：:')).strip()
        if _PROJECT.search(value) or '微信' in value or value in ('以后', '今后', '从现在开始'):
            raise ValueError('没有保存。请把微信和项目的要求分开说。')
    elif re.search('微信里|微信端|微信上|微信中|在微信|微信聊天时', value):
        raise ValueError('没有保存。请把适用范围放在前面，例如“记住，只在微信里用短句”。')
    if _PROJECT.search(value):
        scope = str(project_key) if project_key else None
        value = _PROJECT.sub('', value, count=1).strip(' ，,：:')
    if not value or re.search('项目|电脑端|桌面端|手机端|仅限|只在|只对|只限|仅在|仅对|不要记|别记|自动批准|无需审批|跳过审批', value):
        raise ValueError('没有保存。请说明具体内容与范围，例如“请记住，只在当前项目里使用短标题”。记忆不能授予操作权限。')
    return {'key': natural_key(value), 'text': value, 'scope': scope, 'kind': 'user',
            'expires_at': expires_at, 'pinned': pinned}


def candidates(rows, target, *, browsing=False):
    if browsing and (matches := history_matches(rows, target)) is not None:
        return matches
    number = re.fullmatch(r'(?:第|(?:个人|长期)?记忆)?\s*[#＃]?\s*(\d+)(?:条记忆)?', target)
    if number:
        return [r for r in rows if str(r['id']) == number[1]]
    if target in ('称呼', '昵称', '叫法'):
        return [r for r in rows if re.search(r'称呼|昵称|叫法|叫我|喊我|称我', r['value'])]
    return [r for r in rows if target in r['value'] or target == r['key']]


def personal_targets(rows, target):
    """只为本地预览定位原话。保留所有候选，不按相似度替用户决定删除对象。"""
    from ..personalization.retirement import fact_signature

    target = target.strip(' ，,。！？!“”「」')
    target = re.sub(r'(?:这|那)(?:件事|个偏好|条记忆|条记录|个习惯)$', '', target).strip()
    if not target:
        return []
    rows = list(rows)
    matches = candidates(rows, target)
    if matches or target.isdecimal():
        return matches
    # 允许引文带有完整请求，也允许已能核对的同义表达。不能仅凭一个词推断近义语义。
    signature = fact_signature(target)
    return [row for row in rows if (len(row['value']) >= 4 and row['value'] in target)
            or fact_signature(row['value']) == signature]
