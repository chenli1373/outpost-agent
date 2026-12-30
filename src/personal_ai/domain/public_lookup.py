"""单次公开查询的语句边界；识别请求不等于授予查询权限。"""
import re

# 这是数据出口的范围校验，不做工作路由。目标只能取自本轮的明确请求，不能由模型补全。
PUBLIC_LOOKUP = re.compile(
    r'(?:请(?:你)?|能不能|能否|可以|麻烦你?)?(?:帮我|替我)?'
    r'(?:(?:联网|上网|在网上|从网上)(?:帮我)?(?:查查|查找|查询|查|搜搜|搜索|搜|检索|看看)|'
    r'搜索|搜搜|搜一下|检索公开资料|查一下公开资料)(?:一下)?[，,：: ]*(.+)')
PUBLIC_PAGE = re.compile(r'(?:请(?:你)?|能不能|能否|可以|麻烦你?)?(?:帮我)?(?:打开|阅读|读读|看看|查看|读一下)'
                          r'(?:一下)?(?:这个|这篇|这个公开)?(?:网页|链接|页面|文章)?[：: ]*(https://\S+)')


_NETWORK_ACTION = r'(?:联网|上网|搜索|查询|查(?:网页|资料)?)'
LOOKUP_REJECTION = re.compile(
    r'(?:(?:算了|谢谢)[，,\s]*)?(?:先|暂时)?'
    rf'(?:算了|(?:不用|不要|拒绝|取消){_NETWORK_ACTION}?|(?:别|不){_NETWORK_ACTION})'
    r'(?:了|吧)?(?:[，,\s]*谢谢)?[。！!，,、\s]*'
)


# 陪伴前台提取目标与后台排除单轮查询共用语句边界，不改变 Main 的授权语法。
COMPANION_QUERY = re.compile(
    r'^(?:请问|请)?(?:帮我|替我)?(?:联网|上网)?'
    r'(?:查一下|查查|查询一下|查询|搜索一下|搜索|搜一下|搜|检索一下|检索)'
    r'[：:，, ]*(?P<query>[^，,。！？!?；;\n]+)')
NO_LOOKUP = re.compile(r'(?:不要|不用|别|禁止|不许|无需|不)(?:再)?(?:查|搜|联网|上网)|离线回答')


def lookup_turn(text):
    text = text.strip().rstrip('。！？!?')
    return bool(NO_LOOKUP.search(text) or COMPANION_QUERY.match(text)
                or LOOKUP_REJECTION.fullmatch(text) or re.fullmatch(r'确认联网\s*#[0-9a-f]{8}', text)
                or PUBLIC_PAGE.fullmatch(text)
                or any(PUBLIC_LOOKUP.fullmatch(part.strip()) for part in re.split(r'[，,。！]', text)))


MODE_NAMES = {'离线陪伴': 'offline', '仅提问时联网': 'on_request', '自主陪伴': 'autonomous'}


def access_command(text):
    match = re.fullmatch(r'(?:请)?(?:切换到|切换成|改成|开启|启用)(离线陪伴|仅提问时联网|自主陪伴)(?:模式)?[。！!]?', text.strip())
    return match[1] if match else None
