"""工作成果的自然语言指代。只对明确的成稿、查阅和改稿请求生效。"""
import re

DRAFT_GUIDE = ('除明确要求虚构或举例外，代拟文稿只能使用提供的事实，不编造名称、原因、经历、期限、活动状态或承诺。'
               '逐项核对谁会做什么。只保留材料或本轮要求明确的后续行动及责任人，不能为礼貌自行补上跟进、通知或完成时间。'
               '缺少细节时省略、用简短占位符或条件句，不暗示双方已有的经历、资源或约定。影响核心内容且不能留空时再提问。')

_VERSION = r'(?:第\s*(?:[1-9]\d{0,3}|[一二三四五六七八九十]{1,3})\s*版|第一稿|初稿|原稿|上一版|最新版|最后一版|刚才那(?:个|份|版|篇)|刚刚那(?:个|份|版|篇)|这(?:一)?版)'


def version_request(text):
    text = text.strip().rstrip('。！？?!')
    if re.fullmatch(r'(?:请|帮我|请帮我|我想)?(?:看看|查看|打开|显示|再看看|看一下)(?:另外|其余|剩下的?)(?:两|二|2)(?:个|份|篇|件)(?:稿子|文件|成果)?', text):
        return 'others', '最新版'
    match = re.fullmatch(r'(?:请|帮我|请帮我|我想|麻烦你|给我|让我)?(?:看看|看一下|查看|打开|找回|调出|显示|回顾|再看一下|再看看|保存|导出|另存|存下)('+_VERSION+r')(?:的)?(?:原文|内容|稿子|全文|文件)?', text)
    if match:
        return ('save' if re.search('保存|导出|另存|存下', text) else 'view', match[1])
    match = re.match(r'^(?:请|麻烦|帮我|请帮我)?(?:改写|修改|润色|扩写|精简|优化|完善|重写|调整|补充|缩短)(?:一下)?('+_VERSION+r')', text)
    if match:
        return 'revise', match[1]
    match = re.match(r'^(?:请|麻烦|帮我|请帮我|我觉得|我想|我们|还是|就|用|按照|按|基于|在|沿用|回到|换回|把|从|拿|给我|改回|选|喜欢|更喜欢|选用|继续用|重新用){0,6}('+_VERSION+r')', text)
    if match and re.search(r'修改|改|补|详细|具体|扩写|重写|润色|再写|完善|删|精简|缩短|增加|加上|换成|调整|写得|写成|丰富|优化|继续写|翻译|简短|长一点|短一点', text[match.end():]):
        return 'revise', match[1]


def version_index(ref, latest):
    if ref in ('初稿', '原稿', '第一稿'):
        return 1
    if ref == '上一版':
        return latest - 1
    if not ref.startswith('第'):
        return latest
    number = ref[1:-1].strip()
    if number.isdecimal():
        return int(number)
    digits = '零一二三四五六七八九'
    if number in digits and len(number) == 1:
        return digits.index(number)
    if re.fullmatch('[一二三四五六七八九]?十[一二三四五六七八九]?', number):
        left, right = number.split('十')
        return (digits.index(left) if left else 1) * 10 + digits.index(right)
    return 0


def draft_request(text):
    return bool(re.search(r'(?:起草|拟写|撰写|草拟|写一(?:封|篇|份|段|则|条|版|个|首)|写个|写份|写封|写段|写出|写[初原]稿|给我写|帮我写|给[我出]一版|生成一(?:份|篇|封)|出一版|初稿[：:])', text[:180]))
