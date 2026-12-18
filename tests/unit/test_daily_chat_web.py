import asyncio

from personal_ai.application.proactive_chat import _daily_web_context
from personal_ai.domain.calls import ToolResult


class Gateway:
    def __init__(self):
        self.calls = []

    async def execute(self, call, binding):
        self.calls.append((call.name, call.arguments, binding.pi_name))
        return ToolResult('ok', '{"url":"https://example.com","title":"公开资料"}')


def test_daily_web_context_fetches_explicit_public_urls_without_local_tools():
    gateway = Gateway()
    result = asyncio.run(_daily_web_context('请读一下 https://example.com/guide 并用中文解释', gateway))
    assert '只读联网资料' in result
    assert gateway.calls == [('web_fetch', {'urls': ['https://example.com/guide'], 'max_bytes': 12000}, 'web_fetch')]


def test_daily_web_context_searches_only_when_user_expresses_lookup_intent():
    gateway = Gateway()
    result = asyncio.run(_daily_web_context('帮我查一下最近的 AI 发布动态', gateway))
    assert '只读联网资料' in result
    assert gateway.calls == [('web_search', {'query': '帮我查一下最近的 AI 发布动态', 'need_content': False}, 'web_search')]


def test_daily_web_context_does_not_network_for_plain_conversation():
    gateway = Gateway()
    assert asyncio.run(_daily_web_context('我想和你讨论一下会话隔离的设计', gateway)) == ''
    assert gateway.calls == []
