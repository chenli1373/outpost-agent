"""即时联网只批准用户看过的一次请求，不给主会话永久网络权限。"""
import hashlib
import json
import re
import secrets

from .approval_review import candidate_link, candidate_query, public_source
from .conversation_hardening import ConversationLedger
from ..persistence.database import StateConflict
from ..policy.permissions import ToolDecision


# 这是数据出口的范围校验，不做工作路由。目标只能取自本轮的明确请求，不能由模型补全。
_PUBLIC_LOOKUP = re.compile(
    r'(?:请(?:你)?|能不能|能否|可以|麻烦你?)?(?:帮我|替我)?'
    r'(?:(?:联网|上网|在网上|从网上)(?:帮我)?(?:查查|查找|查询|查|搜搜|搜索|搜|检索|看看)|'
    r'搜索|搜搜|搜一下|检索公开资料|查一下公开资料)(?:一下)?[，,：: ]*(.+)')
_PUBLIC_PAGE = re.compile(r'(?:请(?:你)?|能不能|能否|可以|麻烦你?)?(?:帮我)?(?:打开|阅读|读读|看看|查看|读一下)'
                          r'(?:一下)?(?:这个|这篇|这个公开)?(?:网页|链接|页面|文章)?[：: ]*(https://\S+)')


def _public_request(message):
    if message.get('role') != 'user' or message.get('source', 'user') != 'user':
        return None
    text = message['content'].strip().rstrip('。！？!?')
    if len(text) > 512 or re.search(r'不要|不用|禁止|不许|别(?:查|搜|联网|上网)|无需|[「“"].*(?:联网|上网|搜索)', text):
        return None
    if page := _PUBLIC_PAGE.fullmatch(text):
        url = candidate_link(text)
        if url == page[1] and public_source(url):
            return {'tool': 'web_fetch', 'arguments': {'url': url}}
        return None
    # 只取独立请求所在的末句；不拼接前文、转述或条件句。
    parts = re.split(r'[，,。！]', text)
    if len(parts) > 1 and re.search(r'如果|假如|假设|要是|比如|例如|转述|引用|说|翻译|复述|解释|举例', parts[0]):
        return None
    for fragment in (text, '，'.join(parts[-2:]), parts[-1]):
        if match := _PUBLIC_LOOKUP.fullmatch(fragment.strip()):
            query = candidate_query('搜索' + match[1])
            if query:
                return {'tool': 'web_search', 'arguments': {'query': query}}
    return None


class NetworkConsent:
    _NETWORK_ACTION = r'(?:联网|上网|搜索|查询|查(?:网页|资料)?)'
    _REJECTION = re.compile(
        r'(?:(?:算了|谢谢)[，,\s]*)?(?:先|暂时)?'
        rf'(?:算了|(?:不用|不要|拒绝|取消){_NETWORK_ACTION}?|(?:别|不){_NETWORK_ACTION})'
        r'(?:了|吧)?(?:[，,\s]*谢谢)?[。！!，,、\s]*'
    )

    def __init__(self, store, owner, session, history, model):
        self.ledger = ConversationLedger(store)
        self.owner, self.session, self.model = owner, session, model
        self.key = f'web:{owner}:{session}'
        self.proposal = self.approved = self.executed = None
        self.rejected = False
        self.receipt = None
        self.public_request = None
        if not history:
            return
        content = history[-1]['content'].strip()
        revision = str(history[-2]['id']) if len(history) > 1 else ''
        match = re.fullmatch(r'确认联网\s*#([0-9a-f]{8})', content)
        if owner == 'proactive':
            if history[-1].get('role') != 'user':
                return
            original = history[-3] if match and len(history) >= 3 else history[-1]
            self.public_request = _public_request(original)
        if match:
            row = self.ledger.peek_pending(self.key, expected_revision=revision)
            if row:
                saved = json.loads(row['candidates'])['items']
                if (saved['code'] == match[1] and saved['model'] == model
                        and (owner != 'proactive' or self.public_request and self.public_request == saved['request'])
                        and self.ledger.consume_pending(self.key, expected_revision=revision)):
                    self.approved = saved['request']
                    return
            raise StateConflict('联网确认已失效，请重新提出请求。')
        if self._REJECTION.fullmatch(content):
            # 只消费紧邻上一条联网确认提示的待处理项，避免旧请求被无关聊天误取消。
            row = self.ledger.peek_pending(self.key)
            if row and row['expected_revision'] == revision:
                self.ledger.consume_pending(self.key, expected_revision=revision)
                self.rejected = True
            return

    def review(self, call):
        request = {'tool': call.name, 'arguments': call.arguments}
        if self.rejected:
            return ToolDecision(False, 'network_consent_rejected')
        if self.executed:
            return ToolDecision(False, 'once_consumed')
        if self.owner == 'proactive' and request != self.public_request:
            return ToolDecision(False, 'network_request_out_of_scope')
        if self.approved == request:
            self.executed = request
            return ToolDecision(True)
        if self.proposal is None:
            self.proposal = request
        return ToolDecision(False, 'web_confirmation_required')

    def preview(self):
        self.code = secrets.token_hex(4)
        self.serialized = json.dumps(self.proposal, ensure_ascii=False, sort_keys=True)
        args = self.proposal['arguments']
        label = ('搜索并获取正文' if args.get('need_content') else '搜索') if 'query' in args else '读取网页'
        value = args.get('query') or args.get('url') or args.get('urls')
        return (f'尚未联网。将向 DeepSeek 提交一次{label}请求：\n{json.dumps(value, ensure_ascii=False)}'
                f'\n同意请在 5 分钟内回复「确认联网 #{self.code}」，否则无需操作。')

    def offer(self, reply):
        self.ledger.record_pending(context_id=self.key, owner=self.owner, conversation_id=self.session,
            kind='approval', candidates={'code': self.code, 'model': self.model, 'request': self.proposal},
            prompt_digest=hashlib.sha256(self.serialized.encode()).hexdigest(), expected_revision=str(reply))
