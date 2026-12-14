"""只把明确的单值陈述归为同一偏好，保留条件和对象。"""
from hashlib import sha256
import re


def preference_slot(text):
    value = re.sub(r'^(?:以后|今后|从现在开始)?(?:请你?|麻烦你?)?(?:我的)?', '', text.strip())
    if re.search(r'[。；，,;\n]|如果|除非|有时|分别|或者|以及|同时|不要|别再', value):
        return None
    if re.fullmatch(r'(?:叫我|称呼我为?|喊我|称我为|(?:称呼|昵称|叫法)(?:是|为|叫))[^\s，。]{1,24}', value):
        return '称呼'
    match = re.fullmatch(r'(.{1,32}?(?:语言|格式|单位|时区|字体|字号|称谓|署名|代号|颜色|主题|风格|语气|长度|尺寸|顺序|方式|模板|版本|名称)|默认.{1,24}?)(?:是|为|设为|用|[：:])(.{1,80})', value)
    if match:
        return match[1]
    return None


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
