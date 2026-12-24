"""通用模型连接目录。

这里保存的是 Outpost 的 Provider 连接和模型候选，不依赖 CC Switch 或某个聚合平台。
Pi 的 models.json 仍由运行时生成，不能反过来作为用户配置数据库。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..adapters.pi.model_discovery import DirectoryUnavailable, fetch_models

Protocol = Literal['openai-completions', 'openai-responses', 'anthropic-messages']
_ALIAS = re.compile(r'^[a-z][a-z0-9_-]{1,61}$')
_MODEL_ID = re.compile(r'^\S{1,256}$')


class ModelConnectionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=80, pattern=r'^[^\n\r]+$')
    base_url: str = Field(min_length=8, max_length=2048)
    protocol: Protocol
    api_key: str | None = Field(default=None, max_length=8192)
    credential_env: str | None = Field(default=None, pattern=r'^[A-Z][A-Z0-9_]{0,80}(?:_KEY|_TOKEN)$')

    @model_validator(mode='after')
    def validate_url(self):
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('API 地址必须是 HTTP/HTTPS 地址，且不能包含凭据、查询参数或片段')
        if not self.api_key and not (self.credential_env and os.getenv(self.credential_env)):
            raise ValueError('请填写 API Key，或填写一个已配置的凭据环境变量名')
        return self


class ModelConnectionRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[a-f0-9]{16}$')
    name: str = Field(min_length=1, max_length=80)
    base_url: str
    protocol: Protocol
    credential_env: str | None = None
    has_key: bool = False
    enabled: bool = True
    created_at: str
    updated_at: str


class ModelCandidate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^\S{1,256}$')
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    supports_tools: bool | None = None
    source: Literal['discovered', 'manual'] = 'discovered'
    status: Literal['unknown', 'available', 'partial', 'unavailable'] = 'unknown'
    status_reason: str | None = None
    last_checked_at: str | None = None


class ModelConnectionStore:
    def __init__(self, state: Path):
        self.root = state / 'model-connections'
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / 'connections.json'
        self.credentials = self.root / 'credentials.json'
        if not self.path.exists():
            self._write({'connections': [], 'models': {}})
        if not self.credentials.exists():
            self._write_credentials({})

    def _read(self):
        try:
            return json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise ValueError('模型连接配置损坏，请重新检查本机配置') from error

    def _write(self, data):
        self._atomic(self.path, data)

    def _read_credentials(self):
        try:
            return json.loads(self.credentials.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise ValueError('模型凭据存储损坏，请重新配置连接') from error

    def _write_credentials(self, data):
        self._atomic(self.credentials, data)
        try:
            self.credentials.chmod(0o600)
        except OSError:
            pass

    @staticmethod
    def _atomic(path, data):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write('\n')
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    @staticmethod
    def _now():
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()

    def _record(self, row):
        return ModelConnectionRecord.model_validate(row)

    def list(self):
        data = self._read()
        models = data.get('models', {})
        result = []
        for row in data.get('connections', []):
            record = self._record(row)
            candidates = [ModelCandidate.model_validate(item) for item in models.get(record.id, [])]
            result.append(record.model_dump() | {'models': [item.model_dump() for item in candidates]})
        return result

    def get(self, connection_id):
        for row in self.list():
            if row['id'] == connection_id:
                return row
        raise KeyError(connection_id)

    def _key(self, connection_id):
        row = self.get(connection_id)
        if row['credential_env']:
            key = os.getenv(row['credential_env'], '').strip()
            if key:
                return key
        key = self._read_credentials().get(connection_id, '')
        if not key:
            raise ValueError('该连接没有可用凭据')
        return key

    def add(self, request: ModelConnectionInput):
        data = self._read()
        now = self._now()
        connection_id = secrets.token_hex(8)
        row = {'id': connection_id, 'name': request.name.strip(), 'base_url': request.base_url.rstrip('/'),
               'protocol': request.protocol, 'credential_env': request.credential_env,
               'has_key': bool(request.api_key or (request.credential_env and os.getenv(request.credential_env))),
               'enabled': True, 'created_at': now, 'updated_at': now}
        data.setdefault('connections', []).append(row)
        data.setdefault('models', {})[connection_id] = []
        self._write(data)
        if request.api_key:
            credentials = self._read_credentials(); credentials[connection_id] = request.api_key; self._write_credentials(credentials)
        return self.get(connection_id)

    def remove(self, connection_id):
        data = self._read()
        before = len(data.get('connections', []))
        data['connections'] = [row for row in data.get('connections', []) if row.get('id') != connection_id]
        if len(data['connections']) == before:
            raise KeyError(connection_id)
        data.get('models', {}).pop(connection_id, None)
        self._write(data)
        credentials = self._read_credentials(); credentials.pop(connection_id, None); self._write_credentials(credentials)

    def discover(self, connection_id):
        row = self.get(connection_id)
        key = self._key(connection_id)
        discovered = fetch_models(row['base_url'], row['protocol'], key)
        data = self._read()
        previous = {item['id']: item for item in data.setdefault('models', {}).get(connection_id, [])}
        result = []
        for name, metadata in discovered.items():
            old = previous.get(name, {})
            item = ModelCandidate(id=name, context_window=metadata.get('context_window'),
                                  max_output_tokens=metadata.get('max_output_tokens'),
                                  supports_tools=metadata.get('supports_tools'),
                                  source=old.get('source', 'discovered'), status=old.get('status', 'unknown'),
                                  status_reason=old.get('status_reason'), last_checked_at=old.get('last_checked_at'))
            result.append(item.model_dump())
        data['models'][connection_id] = result
        self._write(data)
        return self.get(connection_id)

    def add_manual_model(self, connection_id, model_id):
        if not _MODEL_ID.fullmatch(model_id):
            raise ValueError('模型 ID 不能为空且不能包含空格')
        data = self._read(); items = data.setdefault('models', {}).setdefault(connection_id, [])
        if not any(item['id'] == model_id for item in items):
            items.append(ModelCandidate(id=model_id, source='manual').model_dump())
            self._write(data)
        return self.get(connection_id)

    def credential(self, connection_id):
        return self._key(connection_id)

    def set_default(self, connection_id, model_id):
        row = self.get(connection_id)
        candidate = next((item for item in row['models'] if item['id'] == model_id), None)
        if candidate is None:
            raise KeyError(model_id)
        if candidate['status'] != 'available':
            raise ValueError('只有真实检测通过的模型才能设为默认')
        data = self._read()
        data['default_model'] = f'{connection_id}:{model_id}'
        self._write(data)
        return self.get(connection_id)

    def catalog(self):
        """将真实检测通过的连接转换为当前进程可用的 Pi ModelCatalog。"""
        from ..adapters.pi.profiles import ModelCatalog, ModelProfile
        data = self._read()
        profiles = {}
        available = []
        for connection in self.list():
            try:
                key = self._key(connection['id'])
            except ValueError:
                continue
            env_name = f"OUTPOST_CONNECTION_{connection['id'].upper()}_KEY"
            os.environ[env_name] = key
            for candidate in connection['models']:
                if candidate['status'] != 'available':
                    continue
                context = candidate.get('context_window') or 32_000
                output = candidate.get('max_output_tokens') or min(4096, context - 1)
                output = min(output, context - 1)
                # 稳定别名必须由连接和远端模型决定，不能每次启动随机变化。
                digest = hashlib.sha256(f"{connection['id']}:{candidate['id']}".encode()).hexdigest()[:10]
                alias = f"conn_{connection['id']}_{digest}"
                try:
                    profiles[alias] = ModelProfile(
                        endpoint=connection['id'], base_url=connection['base_url'], protocol=connection['protocol'],
                        credential_env=env_name, model=candidate['id'], context_window=context,
                        max_output_tokens=output,
                        # 基础文本探测不会证明工具能力；Pi 的默认策略仍需保留工具通道，
                        # 真正的工具能力由运行时调用结果和 trace 判定，而不是在这里误禁用。
                        supports_tools=candidate.get('supports_tools') if candidate.get('supports_tools') is not None else True,
                    )
                except ValueError:
                    continue
                available.append((connection['id'], candidate['id'], alias))
        if not profiles:
            return None
        default_key = data.get('default_model')
        default = next((alias for connection_id, model_id, alias in available if f'{connection_id}:{model_id}' == default_key), available[0][2])
        return ModelCatalog(default=default, models=profiles)

    def probe(self, connection_id, model_id):
        row = self.get(connection_id); key = self._key(connection_id)
        if not _MODEL_ID.fullmatch(model_id):
            raise ValueError('模型 ID 无效')
        base = row['base_url'].rstrip('/')
        headers = {'Accept': 'application/json', 'Content-Type': 'application/json'}
        body = {'model': model_id}
        if row['protocol'] == 'anthropic-messages':
            headers.update({'x-api-key': key, 'anthropic-version': '2023-06-01'})
            target = base if base.endswith('/messages') else base + ('/v1' if not base.endswith('/v1') else '') + '/messages'
            body.update({'max_tokens': 1, 'messages': [{'role': 'user', 'content': 'Reply with OK'}]})
        elif row['protocol'] == 'openai-responses':
            headers['Authorization'] = f'Bearer {key}'
            target = base if base.endswith('/responses') else base + '/responses'
            body.update({'input': 'Reply with OK', 'max_output_tokens': 1})
        else:
            headers['Authorization'] = f'Bearer {key}'
            target = base if base.endswith('/chat/completions') else base + '/chat/completions'
            body.update({'messages': [{'role': 'user', 'content': 'Reply with OK'}], 'max_tokens': 1})
        status = 'available'; reason = None
        try:
            with build_opener().open(Request(target, headers=headers, data=json.dumps(body).encode()), timeout=20) as response:
                response.read(200_000)
        except HTTPError as error:
            status = 'unavailable'; reason = f'HTTP {error.code}'
        except (OSError, URLError, ValueError) as error:
            status = 'unavailable'; reason = '连接失败'
        data = self._read(); items = data.setdefault('models', {}).setdefault(connection_id, [])
        found = next((item for item in items if item['id'] == model_id), None)
        if found is None:
            found = ModelCandidate(id=model_id, source='manual').model_dump(); items.append(found)
        found.update(status=status, status_reason=reason, last_checked_at=self._now())
        self._write(data)
        return self.get(connection_id)
