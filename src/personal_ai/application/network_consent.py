"""即时联网只批准用户看过的一次请求，不给主会话永久网络权限。"""
import hashlib
import json
import re
import secrets

from .conversation_hardening import ConversationLedger
from ..persistence.database import StateConflict
from ..policy.permissions import ToolDecision


class NetworkConsent:
    def __init__(self, store, owner, session, history, model):
        self.ledger = ConversationLedger(store)
        self.owner, self.session, self.model = owner, session, model
        self.key = f'web:{owner}:{session}'
        self.proposal = self.approved = self.executed = None
        self.receipt = None
        if not history:
            return
        match = re.fullmatch(r'确认联网\s*#([0-9a-f]{8})', history[-1]['content'].strip())
        if not match:
            return
        revision = str(history[-2]['id']) if len(history) > 1 else ''
        row = self.ledger.peek_pending(self.key, expected_revision=revision)
        if row:
            saved = json.loads(row['candidates'])['items']
            if (saved['code'] == match[1] and saved['model'] == model
                    and self.ledger.consume_pending(self.key, expected_revision=revision)):
                self.approved = saved['request']
                return
        raise StateConflict('联网确认已失效，请重新提出请求。')

    def review(self, call):
        request = {'tool': call.name, 'arguments': call.arguments}
        if self.executed:
            return ToolDecision(False, 'once_consumed')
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
