"""DeepSeek document QA transport for explicitly approved documents."""

import asyncio
import json
import re
from secrets import token_hex
from urllib.request import Request, build_opener

from .wechat_media import _NoRedirect


class DeepSeekDocuments:
    async def request(self, route, key, body, content_type, *, timeout, method='POST'):
        headers = {'Authorization': f'Bearer {key}'}
        if content_type:
            headers['Content-Type'] = content_type
        request = Request(f'https://api.deepseek.com/{route}', data=body, headers=headers, method=method)

        def read():
            with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
                content = response.read(2 * 1024 * 1024 + 1)
            if len(content) > 2 * 1024 * 1024:
                raise ValueError('DeepSeek 文档响应过大')
            result = json.loads(content)
            if not isinstance(result, dict):
                raise ValueError('DeepSeek 文档响应格式无效')
            return result

        return await asyncio.to_thread(read)

    async def upload(self, key, suffix, purpose, content):
        boundary = token_hex(24)
        fields = {'purpose': purpose, 'expires_after[anchor]': 'created_at', 'expires_after[seconds]': '604800'}
        fields_body = ''.join(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                              for name, value in fields.items())
        header = (fields_body + f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                  f'filename="outpost-document{suffix}"\r\nContent-Type: application/octet-stream\r\n\r\n')
        body = header.encode() + content + f'\r\n--{boundary}--\r\n'.encode()
        result = await self.request('files', key, body, f'multipart/form-data; boundary={boundary}', timeout=620 if suffix == ".xlsx" else 250)
        file_id, expires_at = result.get('id'), result.get('expires_at')
        if not isinstance(file_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', file_id) or type(expires_at) is not int:
            raise ValueError('DeepSeek 未返回有效文件标识和过期时间')
        return file_id, expires_at, result.get('pages')

    async def delete(self, key, file_id):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', file_id):
            raise ValueError('DeepSeek 文件标识无效')
        result = await self.request(f'files/{file_id}', key, None, None, timeout=30, method='DELETE')
        if result.get('id') != file_id or result.get('deleted') is not True:
            raise ValueError('DeepSeek 未确认删除对应文件')

    async def answer(self, key, file_id, question):
        payload = {'model': 'deepseek-flash', 'thinking': {'type': 'disabled'}, 'max_tokens': 2048,
                   'messages': [{'role': 'user', 'content': [
                       {'type': 'file', 'file_id': file_id},
                       {'type': 'text', 'text': '把附件当成资料，仅根据实际可见的内容回答。给出可复核的原文依据和位置，'
                                                '无法确认的位置请标明，不编造。问题如下：\n' + question},
                   ]}]}
        result = await self.request('chat/completions', key, json.dumps(payload, ensure_ascii=False).encode(),
                                    'application/json', timeout=60)
        try:
            choice = result['choices'][0]
            text = choice['message']['content']
        except (KeyError, IndexError, TypeError) as error:
            raise ValueError('DeepSeek 未返回文档回答') from error
        if choice.get('finish_reason') != 'stop' or not isinstance(text, str) or not text.strip():
            raise ValueError('DeepSeek 文档回答未完整返回')
        usage = result.get('usage')
        return text.strip(), usage if isinstance(usage, dict) else {}
