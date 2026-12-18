"""Personal AI's model catalog backed by Pi's compatible endpoint settings."""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .runner import PiRunner

Alias = Annotated[str, Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,62}$')]

# 其他官方预设参考锁定版 Pi 和供应商文档。DeepSeek 和中转站从环境变量读取地址和模型。
ENV_ENDPOINTS = {
    'deepseek': ('', 'openai-completions', '', 1000000, 384000),
    'openai': ('https://api.openai.com/v1', 'openai-responses', 'gpt-5-mini', 400000, 128000),
    'anthropic': ('https://api.anthropic.com', 'anthropic-messages', 'claude-sonnet-4-6', 1000000, 128000),
    'kimi': ('https://api.moonshot.cn/v1', 'openai-completions', 'kimi-k2.6', 262144, 32768),
    'qwen': ('https://dashscope.aliyuncs.com/compatible-mode/v1', 'openai-completions', 'qwen-plus', 131072, 32768),
    'relay': ('', 'openai-responses', '', 32000, 4096),
    'relay-messages': ('', 'anthropic-messages', '', 32000, 4096),
}


class ModelProfile(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    endpoint: Alias
    base_url: str
    protocol: Literal['openai-completions', 'openai-responses', 'anthropic-messages']
    credential_env: Annotated[str, Field(pattern=r'^[A-Z][A-Z0-9_]{0,80}(?:_KEY|_TOKEN)$')]
    model: Annotated[str, Field(min_length=1, max_length=256, pattern=r'^\S+$')]
    context_window: Annotated[int, Field(gt=0, strict=True)]
    max_output_tokens: Annotated[int, Field(gt=0, strict=True)]
    supports_tools: bool = Field(default=True, strict=True)
    responses_reasoning: bool = Field(default=False, strict=True)
    thinking_level: Literal['off', 'low', 'high', 'max'] | None = None

    @model_validator(mode='after')
    def validate_endpoint(self) -> Self:
        parsed = urlsplit(self.base_url)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or any(char.isspace() for char in self.base_url)
                or parsed.scheme not in {'https', 'http'}):
            raise ValueError('base_url 必须是 HTTP 或 HTTPS 地址，地址中不能包含凭据')
        if self.responses_reasoning and self.protocol != 'openai-responses':
            raise ValueError('responses_reasoning 只适用于 OpenAI Responses 协议')
        if self.max_output_tokens >= self.context_window:
            raise ValueError('输出额度必须小于上下文窗口')
        if self.thinking_level not in (None, 'off'):
            if not self.pi_model().get('reasoning'):
                raise ValueError('开启思考需要已登记的模型推理能力')
            if self.official_deepseek and self.model == 'deepseek-v4-pro' and self.thinking_level == 'low':
                raise ValueError('DeepSeek Pro 不支持 low 思考级别')
        return self

    @property
    def official_deepseek(self):
        return (self.protocol == 'openai-completions' and urlsplit(self.base_url).hostname == 'api.deepseek.com'
                and self.model in ('deepseek-flash', 'deepseek-v4-pro'))

    @property
    def effective_thinking_level(self):
        return self.thinking_level or ('off' if self.official_deepseek or self.responses_reasoning else None)

    @property
    def effective_output_tokens(self):
        if not self.official_deepseek:
            return self.max_output_tokens
        target = {'off': 8192, 'low': 65536, 'high': 65536, 'max': 131072}[self.effective_thinking_level]
        return min(target, self.max_output_tokens)

    @property
    def fingerprint(self):
        descriptor = self.model_dump_json(exclude_defaults=True)
        definition = self.pi_model()
        if self.effective_thinking_level is not None:
            descriptor += '\nthinking=' + self.effective_thinking_level
        basic = {'id': self.model, 'contextWindow': self.context_window, 'maxTokens': self.max_output_tokens}
        # 基础模型沿用旧指纹；实际推理和兼容参数也必须参与配置冻结。
        if definition != basic:
            descriptor += '\n' + json.dumps(definition, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        return hashlib.sha256(descriptor.encode()).hexdigest()

    @property
    def endpoint_config(self):
        return self.base_url, self.protocol, self.credential_env

    def pi_model(self):
        model = {'id': self.model, 'contextWindow': self.context_window, 'maxTokens': self.effective_output_tokens,
                 'input': ['text', 'image']}
        if self.responses_reasoning:
            return model | {'reasoning': True}
        if self.protocol != 'openai-completions':
            return model
        host = urlsplit(self.base_url).hostname
        if host == 'api.deepseek.com' and self.model in ('deepseek-flash', 'deepseek-v4-pro'):
            # 沿用锁定版 Pi 的官方模型能力，确保本地推理级别映射到真实请求。
            model['reasoning'] = True
            model['thinkingLevelMap'] = {
                'minimal': None, 'low': 'low' if self.model == 'deepseek-flash' else None,
                'medium': None, 'high': 'high', 'max': 'max',
            }
            model['compat'] = {
                'supportsStore': False, 'supportsDeveloperRole': False, 'maxTokensField': 'max_tokens',
                'requiresReasoningContentOnAssistantMessages': True, 'thinkingFormat': 'deepseek',
                'supportsStrictMode': True,
            }
            if self.model == 'deepseek-v4-pro':
                model['compat']['supportsMidConvoSystemMessages'] = True
        if self.endpoint == 'kimi' and self.model == 'kimi-k2.6' and host in ('api.moonshot.cn', 'api.moonshot.ai'):
            # 沿用 Pi 内置 Moonshot 模型的 thinking 参数和工具 schema 格式。
            model['reasoning'] = True
            model['compat'] = {'thinkingFormat': 'deepseek', 'supportsStrictMode': False}
        if self.endpoint == 'qwen' and host.endswith('.aliyuncs.com'):
            model['compat'] = {
                'supportsStore': False, 'supportsDeveloperRole': False,
                'supportsStrictMode': False, 'maxTokensField': 'max_tokens',
            }
        return model


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra='forbid')

    default: Alias
    models: Annotated[dict[Alias, ModelProfile], Field(min_length=1)]

    def with_launcher_overrides(self) -> Self:
        """启动脚本自动发现的目录保留连接参数，允许环境变量更新模型 ID。"""
        models = self.models.copy()
        for alias, profile in self.models.items():
            match = re.fullmatch(r'(relay(?:-messages)?)(?:-([2-9]|[1-9][0-9]+))?', alias)
            if not match or profile.endpoint != match[1]:
                continue
            prefix = match[1].upper().replace('-', '_')
            if profile.credential_env != f'{prefix}_API_KEY':
                continue
            variable = f'{prefix}_MODEL' + (f'_{match[2]}' if match[2] else '')
            model_id = os.getenv(variable, '').strip()
            if not model_id or model_id == profile.model:
                continue
            try:
                models[alias] = ModelProfile.model_validate(profile.model_dump() | {'model': model_id})
            except ValueError:
                raise ValueError(f'请检查 {variable} 的模型 ID 和对应的推理设置') from None
        default = os.getenv('PERSONAL_AI_DEFAULT_MODEL', '').strip() or self.default
        if default not in models:
            raise ValueError('PERSONAL_AI_DEFAULT_MODEL 须填写 models.json 中已有的模型别名')
        try:
            return ModelCatalog(default=default, models=models)
        except ValueError:
            raise ValueError('同一中转站的模型 ID 重复。请清空重复的模型变量，用 PERSONAL_AI_DEFAULT_MODEL 选择已有别名') from None

    @classmethod
    def from_environment(cls, discover_default=None) -> Self | None:
        models = {}
        default = os.getenv('PERSONAL_AI_DEFAULT_MODEL')
        for alias, (url, _, model, _, _) in ENV_ENDPOINTS.items():
            # 中转站模式下不使用联网工具的凭据发现或调用直连模型。
            if alias == 'deepseek' and default and (default == 'relay' or default.startswith('relay-')):
                continue
            prefix = alias.upper().replace('-', '_')
            if not os.getenv(f'{prefix}_API_KEY', '').strip():
                continue
            base_url = os.getenv(f'{prefix}_BASE_URL') or url
            if not base_url and discover_default and alias == 'deepseek' and not os.getenv('DEEPSEEK_MODEL'):
                base_url = 'https://api.deepseek.com'
            if discover_default and base_url and not (os.getenv(f'{prefix}_MODEL') or model):
                models[alias] = discover_default(alias, base_url, prefix, ENV_ENDPOINTS[alias][1])
                continue
            if not base_url or not (os.getenv(f'{prefix}_MODEL') or model):
                raise ValueError(f'请同时设置 {prefix}_BASE_URL 和 {prefix}_MODEL')
            try:
                output_source = os.getenv(f'{prefix}_OUTPUT_PROFILE') if alias in ('relay', 'relay-messages') else None
                models[alias] = cls._environment_profile(alias, output_source)
                extra_models = [(match[1], value) for name, value in os.environ.items()
                                if (match := re.fullmatch(rf'{prefix}_MODEL_([0-9]+)', name)) and value]
                for suffix, extra_model in sorted(extra_models, key=lambda item: int(item[0])):
                    if int(suffix) < 2 or suffix != str(int(suffix)):
                        raise ValueError('额外模型编号须从2开始且不能有前导零')
                    definition = models[alias].model_dump() | {'model': extra_model}
                    for field, setting in (('context_window', 'CONTEXT_WINDOW'),
                                           ('max_output_tokens', 'MAX_OUTPUT_TOKENS'), ('thinking_level', 'THINKING_LEVEL'),
                                           ('supports_tools', 'SUPPORTS_TOOLS'), ('responses_reasoning', 'RESPONSES_REASONING')):
                        if field == 'max_output_tokens' and output_source:
                            continue
                        value = os.getenv(f'{prefix}_{setting}_{suffix}')
                        if value is None or value == '':
                            continue
                        if field in {'supports_tools', 'responses_reasoning'}:
                            if value.lower() not in ('true', 'false'):
                                raise ValueError(f'{setting} 须为 true 或 false')
                            definition[field] = value.lower() == 'true'
                        elif field == 'thinking_level':
                            definition[field] = value
                        else:
                            definition[field] = int(value)
                    models[f'{alias}-{suffix}'] = ModelProfile.model_validate(definition)
            except ValueError:
                raise ValueError(f'{prefix} 模型配置有误，请核对地址、模型、协议和 Token 额度') from None
        if default and default not in models:
            raise ValueError('PERSONAL_AI_DEFAULT_MODEL 必须指向已配置凭据的模型别名')
        return cls(default=default or next(iter(models)), models=models) if models else None

    @staticmethod
    def _environment_profile(alias: str, output_source: str | None = None) -> ModelProfile:
        url, protocol, model, window, output = ENV_ENDPOINTS[alias]
        prefix = alias.upper().replace('-', '_')
        base_url = os.getenv(f'{prefix}_BASE_URL') or url
        model_id = os.getenv(f'{prefix}_MODEL') or model
        if not base_url or not model_id:
            raise ValueError(f'请同时设置 {prefix}_BASE_URL 和 {prefix}_MODEL')
        supports_tools = (os.getenv(f'{prefix}_SUPPORTS_TOOLS') or 'true').lower()
        responses_reasoning = (os.getenv(f'{prefix}_RESPONSES_REASONING') or 'false').lower()
        if supports_tools not in ('true', 'false') or responses_reasoning not in ('true', 'false'):
            raise ValueError('工具支持和 Responses 推理能力须为 true 或 false')
        if output_source:
            if output_source not in ENV_ENDPOINTS or output_source in ('relay', 'relay-messages'):
                raise ValueError('输出额度来源必须是直连模型别名')
            output = ModelCatalog._environment_profile(output_source).effective_output_tokens
        else:
            output = int(os.getenv(f'{prefix}_MAX_OUTPUT_TOKENS') or output)
        return ModelProfile(
            endpoint=alias, base_url=base_url, protocol=os.getenv(f'{prefix}_PROTOCOL') or protocol,
            credential_env=f'{prefix}_API_KEY', model=model_id,
            context_window=int(os.getenv(f'{prefix}_CONTEXT_WINDOW') or window), max_output_tokens=output,
            supports_tools=supports_tools == 'true', responses_reasoning=responses_reasoning == 'true',
            thinking_level=os.getenv(f'{prefix}_THINKING_LEVEL') or None,
        )

    @model_validator(mode='after')
    def validate_catalog(self) -> Self:
        if self.default not in self.models:
            raise ValueError('默认模型别名未登记')
        endpoints = {}
        model_ids = set()
        for profile in self.models.values():
            if endpoints.setdefault(profile.endpoint, profile.endpoint_config) != profile.endpoint_config:
                raise ValueError('同一端点别名必须使用同一地址、协议和凭据变量')
            identity = (profile.endpoint, profile.model)
            if identity in model_ids:
                raise ValueError('同一端点不能重复登记模型 ID')
            model_ids.add(identity)
        return self

    def runner(self, state: Path, alias: str, *, workspace: Path, require_credential=True):
        profile = self.models[alias]
        key = os.getenv(profile.credential_env)
        if not key and require_credential:
            raise ValueError(f'请设置凭据环境变量 {profile.credential_env}')
        provider = f'personal-{profile.endpoint}'
        group = {item.model: item for item in self.models.values() if item.endpoint == profile.endpoint}
        group[profile.model] = profile
        registry = {'providers': {provider: {
            'baseUrl': profile.base_url, 'api': profile.protocol, 'apiKey': '$' + profile.credential_env,
            'models': [group[name].pi_model() for name in sorted(group)],
        }}}
        content = json.dumps(registry)
        agent_dir = state / 'configured-models' / hashlib.sha256((content + (profile.effective_thinking_level or '')).encode()).hexdigest()
        agent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        file = agent_dir / 'models.json'
        if not file.exists():
            with file.open('x', encoding='utf-8') as stream:
                stream.write(content)
        elif json.loads(file.read_text(encoding='utf-8')) != registry:
            raise ValueError('已生成的 Pi 模型配置与当前设置不一致')
        return PiRunner(state, provider, profile.model, (profile.credential_env, key) if key else None,
                        session_cwd=workspace, agent_dir=agent_dir,
                        default_thinking_level=profile.effective_thinking_level)

    def selection(self, alias):
        profile = self.models[alias]
        selection = {'alias': alias, 'endpoint': profile.endpoint, 'provider': f'personal-{profile.endpoint}',
                'model': profile.model, 'protocol': profile.protocol, 'configuration': profile.fingerprint,
                'context_window': profile.context_window, 'max_output_tokens': profile.effective_output_tokens}
        if not profile.supports_tools:
            selection['supports_tools'] = False
        return selection
