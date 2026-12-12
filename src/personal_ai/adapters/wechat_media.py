"""Bounded WeChat CDN transport. CDN requests never carry the bot token."""

import asyncio
from base64 import b64decode, b64encode
from hashlib import md5
from secrets import token_bytes, token_hex
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

CDN_HOST = 'novac2c.cdn.weixin.qq.com'
CDN_BASE = f'https://{CDN_HOST}/c2c'
MAX_MEDIA_BYTES = 20 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _download_url(media):
    full_url = media.get('full_url')
    if full_url:
        parts = urlsplit(full_url)
        if (parts.scheme != 'https' or parts.netloc != CDN_HOST or parts.path != '/c2c/download'
                or parts.fragment or any(ord(char) <= 32 for char in full_url)):
            raise ValueError('微信附件下载地址无效')
        return full_url
    parameter = media.get('encrypt_query_param')
    if not isinstance(parameter, str) or not parameter or len(parameter) > 8192:
        raise ValueError('微信未提供附件下载参数')
    return f'{CDN_BASE}/download?' + urlencode({'encrypted_query_param': parameter})


def _decrypt(data, media, *, image_key=None, plaintext_image=False):
    encoded = media.get('aes_key')
    if image_key:
        key = bytes.fromhex(image_key)
    elif encoded:
        key = b64decode(encoded, validate=True)
        if len(key) == 32:
            key = bytes.fromhex(key.decode('ascii'))
    elif plaintext_image:
        return data
    else:
        raise ValueError('微信未提供附件密钥')
    if len(key) != 16:
        raise ValueError('微信附件密钥无效')
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(decryptor.update(data) + decryptor.finalize()) + unpadder.finalize()


async def download_media(media, *, image_key=None, plaintext_image=False):
    url = _download_url(media)

    def read():
        with build_opener(_NoRedirect()).open(Request(url), timeout=12) as response:
            data = response.read(MAX_MEDIA_BYTES + 17)
        if len(data) > MAX_MEDIA_BYTES + 16:
            raise ValueError('微信附件超过本机接收上限')
        return data

    data = _decrypt(await asyncio.to_thread(read), media, image_key=image_key, plaintext_image=plaintext_image)
    if not data or len(data) > MAX_MEDIA_BYTES:
        raise ValueError('微信附件为空或超过本机接收上限')
    return data


async def upload_media(client, account, name, data, kind):
    media_type, item_type, field = {2: (1, 2, 'image_item'), 4: (3, 4, 'file_item'), 5: (2, 5, 'video_item')}[kind]
    if not data or len(data) > MAX_MEDIA_BYTES:
        raise ValueError('微信附件超过发送上限')
    key, filekey = token_bytes(16), token_hex(16)
    padder = padding.PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    encrypted = encryptor.update(padder.update(data) + padder.finalize()) + encryptor.finalize()
    response = await client.request(account['origin'], 'getuploadurl', token=account['token'], body={
        'filekey': filekey, 'media_type': media_type, 'to_user_id': account['owner'], 'rawsize': len(data),
        'rawfilemd5': md5(data, usedforsecurity=False).hexdigest(), 'filesize': len(encrypted),
        'no_need_thumb': True, 'aeskey': key.hex(),
    })
    url = response.get('upload_full_url')
    if url:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.netloc != CDN_HOST or parts.path != '/c2c/upload'
                or parts.fragment or any(ord(char) <= 32 for char in url)):
            raise ValueError('微信附件上传地址无效')
    else:
        parameter = response.get('upload_param')
        if not isinstance(parameter, str) or not parameter or len(parameter) > 8192:
            raise ValueError('微信未提供附件上传参数')
        url = f'{CDN_BASE}/upload?' + urlencode({'encrypted_query_param': parameter, 'filekey': filekey})

    def post():
        request = Request(url, data=encrypted, headers={'Content-Type': 'application/octet-stream'}, method='POST')
        with build_opener(_NoRedirect()).open(request, timeout=15) as result:
            parameter = result.headers.get('x-encrypted-param')
            if result.status != 200 or not parameter or len(parameter) > 8192:
                raise ValueError('微信 CDN 未返回有效附件索引')
            return parameter

    item = {'media': {'encrypt_query_param': await asyncio.to_thread(post),
                      'aes_key': b64encode(key.hex().encode('ascii')).decode('ascii'), 'encrypt_type': 1}}
    if kind == 2:
        item['mid_size'] = len(encrypted)
    elif kind == 5:
        item['video_size'] = len(encrypted)
    else:
        item.update(file_name=name, len=str(len(data)))
    return {'type': item_type, field: item}
