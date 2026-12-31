"""只把明确的单值陈述归为同一偏好，保留条件和对象。"""
from hashlib import sha256
import re


EXPLICIT_MEMORY = re.compile(r'(?:请你?|麻烦你?|能不能|可以)?(?:帮我)?(?:以后|从现在开始)?(?:记住|记一下|记下来)\s*[:：，,]?\s*(.*)')
_FIELDS = r'语言|格式|单位|时区|字体|字号|称谓|署名|代号|颜色|主题|风格|语气|长度|尺寸|顺序|方式|模板|版本|名称'
_NAME = r'叫我|称呼我为?|喊我|称我为|(?:称呼|昵称|叫法)(?:是|为|叫)'


def _single_preference(text, *, practice=False):
    value = re.sub(r'^(?:以后|今后|从现在开始)?(?:请你?|麻烦你?)?(?:我的)?', '', text.strip())
    if re.search(r'[。；，,;\n]|如果|除非|有时|分别|或者|以及|同时|不要|别再', value):
        return None
    if name := re.fullmatch(rf'(?:{_NAME})([^\s，。]{{1,24}})', value):
        return '称呼', name[1]
    # 已保存的个人偏好按原字段生成键，复盘的扩展匹配不改变它们的身份。
    minimum = 0 if practice else 1
    verbs = r'设置为|设为|使用|是|为|用|[：:]' if practice else r'设为|是|为|用|[：:]'
    match = re.fullmatch(rf'(.{{{minimum},32}}?(?:{_FIELDS})|默认.{{1,24}}?)(?:{verbs})(.{{1,80}})', value)
    if match:
        return match[1], match[2].strip()
    return None


def chat_preference(text):
    """只投影可单独确认的聊天字段，不把任意记忆正文当作偏好。"""
    pair = _single_preference(text)
    if pair and pair[0] in {'称呼', '交流语言', '对话语言', '回复语言', '沟通语言', '默认语言'}:
        slot, value = pair
    elif match := re.fullmatch(r'我(?:喜欢|偏爱|的兴趣是|的爱好是)(.{1,24})', text):
        slot, value = '兴趣', match[1]
    else:
        return None
    if not re.fullmatch(r'[一-鿿a-zA-Z0-9·-]{1,24}', value):
        return None
    return slot, value


def address_preference(row):
    """仅识别独立称呼或聊天投影，保留有条件的交付要求。"""
    if row.get('key') == '称呼' and row['value'].startswith('称呼：'):
        return True
    return preference_slot(row['value'].strip().rstrip('。！!')) == '称呼'


def preference_slot(text):
    pair = _single_preference(text)
    return pair[0] if pair else None


def practice_key(text):
    """仅合并明确单值表达，保留对象、条件、数值大小写及用户原文。"""
    text = text.strip().rstrip('。！!').strip()
    pair = _single_preference(text, practice=True)
    if pair and pair[1] and not re.search(
            r'时用|时使|时设|时才|时候|情况下|当.+时|只在|仅当|针对|用于|只用|不适用|不用|[？?]|'
            r'只有|仅在|仅限|不再|不能|例外|而是|改成|改为|还是|并且|涉及|适用于|面向|仅供|遇到|凡是', text):
        slot, setting = pair
        if re.fullmatch(rf'默认(?:{_FIELDS})', slot):
            slot = slot[2:]
        return slot, setting
    return None, text


def natural_key(text):
    slot = preference_slot(text)
    value = ('slot:' + slot) if slot else text
    return 'natural_' + sha256(value.encode()).hexdigest()[:24]


_OVERRIDE = 'natural_override_'


def override_key(number):
    return _OVERRIDE + str(number)


def overridden_id(key):
    if key.startswith(_OVERRIDE) and key[len(_OVERRIDE):].isdigit():
        return int(key[len(_OVERRIDE):])


def overrides(rows, now):
    return {number: row for row in rows if (number := overridden_id(row.get('key', '')))
            and row['status'] == 'confirmed' and (row['expires_at'] or 0) > now}


# 仅用于只读查找，写入、删除和更正仍精确核对目标。
FILE_FORMAT = r'文件格式|文档格式|保存格式|文档类型|文件类型'


def history_matches(rows, target):
    if re.fullmatch(FILE_FORMAT, target):
        return [row for row in rows if re.search(FILE_FORMAT, row['value'])]
    return None


# “这次很有用”是一次评价。只有明确限定使用范围或拒绝沿用，才排除长期学习。
_ONE_OFF = re.compile(
    r'(?:只|仅)(?:限于?|用于?|适用于?|针对|在|对|有|保留|按|做|算|限用)?(?:这|本)(?:一)?(?:次|回|轮|份|单|篇|个任务|段对话|次会话)|'
    r'(?:只|仅)(?:用|做|试|保留)一次(?:就好|即可|就行|[，,。！!；;]|$)|'
    r'(?:这次|本次|这回|这一轮|这轮|这个任务|这份)(?:就先|先|临时|暂时|例外|特例|破例)|'
    r'(?:临时|暂时)(?:这样|这么|用|改成|处理|调整|要求|做法|例外)|'
    r'(?:别|不要|不用|无需)(?:再|帮我|给我)?(?:记住|记下来|记到|记进|存入记忆|保存为偏好|设为默认|当成习惯|长期保存)|'
    r'(?:别记|不记|不要记|不用记)(?:了|啦|吧|[，,。！!；;]|$)|'
    r'(?:以后|下次|今后)(?:就|都)?(?:不必|不用|别|不要)(?:再)?(?:这样|这么|照做|沿用|照搬)')


def one_off_feedback(text):
    return bool(_ONE_OFF.search(re.sub(r'\s+', '', text)))


def limits_previous_feedback(text):
    """只把独立的补充限制关联到上一条评价，避免把新任务的要求套在旧任务上。"""
    text = re.sub(r'\s+', '', text).strip('，,。！!')
    text = re.sub(r'^(?:但(?:是)?|不过|只是|补充一下)?[，,：:]?(?:刚才(?:的)?|上面(?:的)?)?(?:这(?:个做法|个方法|个|条|句))?[，,]?', '', text)
    return bool(re.fullmatch(r'(?:请)?(?:只|仅)(?:限于?|用于?|在|用|算)?(?:这|本)一?(?:次|回|轮|份|个任务|段对话)'
                             r'(?:用|有效|适用|就好|就行|就可以)?(?:[，,]?(?:别|不用|不要)记(?:住|下来)?)?[了吧]?|'
                             r'(?:请)?(?:不要|不用|别)记(?:住|下来)?[了吧]?', text))
