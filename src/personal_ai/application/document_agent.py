"""经用户审批的云端文件只交给原上传服务的无工具 Pi 回合。"""
import os
import re

from .agent_execution import AgentExecutionService, AgentProfile, AgentRequest
from ..adapters.pi.profiles import ModelCatalog, ModelProfile
from ..persistence.database import StateConflict


def document_runner(state):
    profile = ModelProfile(endpoint='deepseek', model='deepseek-flash', protocol='openai-completions',
                           credential_env='DEEPSEEK_API_KEY', base_url='https://api.deepseek.com',
                           context_window=1000000, max_output_tokens=2048, supports_tools=False)
    return ModelCatalog(default='document', models={'document': profile}).runner(state, 'document', workspace=None)


async def answer_document(store, key, file_id, question, *, kind, owner, authorize, budget, check_budget=None):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', file_id):
        raise StateConflict('云文件标识无效。')
    def check():
        authorize()
        if not key or os.getenv('DEEPSEEK_API_KEY') != key:
            raise StateConflict('文件上传账户已变化。')
    check()
    runner = document_runner(store.path.parent)
    runner.document_id = file_id
    request = AgentRequest(profile=AgentProfile(name=kind), kind=kind, owner=owner, attempt=1,
        model='deepseek-flash', stage='文档问答', dispatch_budget=budget,
        prompt='把附件当成资料，仅根据实际可见的内容回答。给出可复核的原文依据和位置，无法确认的位置请标明，不编造。问题如下：\n' + question)
    result = await AgentExecutionService(store).execute(request, runner, authorize=check,
        authorize_in_transaction=check_budget, validate_result=check)
    usage = result.token_usage.model_dump(exclude_none=True) if result.token_usage else {}
    usage.update(total_tokens=result.tokens, partial=result.tokens_partial)
    return result.text, usage
