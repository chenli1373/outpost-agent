"""只把明确的单值陈述归为同一偏好，保留条件和对象。"""
from hashlib import sha256
import re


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
