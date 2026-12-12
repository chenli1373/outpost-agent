"""DeepSeek voice tools used after the bound owner explicitly asks for them."""

import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
from secrets import token_hex
from urllib.request import Request, build_opener
import wave

from .wechat_media import MAX_MEDIA_BYTES, _NoRedirect


class WeChatVoice:
    async def _request(self, operation, body, content_type, limit):
        key = os.getenv('DEEPSEEK_API_KEY')
        if not key:
            raise ValueError('电脑端尚未配置 DeepSeek 凭据')
        request = Request(f'https://api.deepseek.com/v1/tools/{operation}', data=body, headers={
            'Authorization': f'Bearer {key}', 'Content-Type': content_type,
        })

        def read():
            with build_opener(_NoRedirect()).open(request, timeout=30) as response:
                result = response.read(limit + 1)
            if not result or len(result) > limit:
                raise ValueError('语音接口响应超出上限')
            return result

        return await asyncio.to_thread(read)

    async def transcribe(self, audio, *, on_dispatch=lambda seconds: None):
        if audio.startswith((b'\x02#!SILK_V3', b'#!SILK_V3')):
            audio = await self._decode_silk(audio)
        if not audio.startswith(b'RIFF') or audio[8:12] != b'WAVE' or len(audio) > 8 * 1024 * 1024:
            raise ValueError('语音须为可解码的 SILK 或 PCM WAV，且不超过 8 MiB')
        with wave.open(BytesIO(audio)) as stream:
            frames, rate = stream.getnframes(), stream.getframerate()
            if (stream.getsampwidth() != 2 or stream.getnchannels() not in {1, 2} or
                    not 0 < frames <= 120 * rate or
                    len(stream.readframes(frames)) != frames * stream.getnchannels() * stream.getsampwidth()):
                raise ValueError('语音格式或时长超出识别范围')
        boundary = token_hex(24)
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
                'Content-Type: audio/wav\r\n\r\n').encode() + audio + f'\r\n--{boundary}--\r\n'.encode()
        on_dispatch(frames / rate)
        result = json.loads(await self._request('asr', body, f'multipart/form-data; boundary={boundary}', 64 * 1024))
        text = result.get('text') if isinstance(result, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ValueError('语音没有可用转写')
        return text.strip()

    async def synthesize(self, text, *, on_dispatch=lambda characters: None):
        body = json.dumps({'text': text, 'voice_id': 'stella', 'format': 'wav'}, ensure_ascii=False).encode()
        if not text.strip() or len(text) > 10_000 or len(body) > 64 * 1024:
            raise ValueError('这条回复过长，请指定一小段朗读')
        on_dispatch(len(text))
        audio = await self._request('tts', body, 'application/json', MAX_MEDIA_BYTES)
        with wave.open(BytesIO(audio)) as stream:
            frames = stream.getnframes()
            if not frames or len(stream.readframes(frames)) != frames * stream.getnchannels() * stream.getsampwidth():
                raise ValueError('语音合成响应不完整')
        return audio

    @staticmethod
    async def _decode_silk(audio):
        if len(audio) > 1024 * 1024:
            raise ValueError('微信语音过大')
        root = Path(__file__).resolve().parents[3]
        code = '''import {decode, getDuration} from 'silk-wasm';
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const silk = Buffer.concat(chunks);
const duration = getDuration(silk);
if (!(duration > 0 && duration <= 120000)) process.exit(2);
const result = await decode(silk, 16000);
process.stdout.write(result.data);'''
        process = await asyncio.create_subprocess_exec(str(root / 'node_modules/node/bin/node'), '--input-type=module',
            '-e', code, cwd=root, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={})
        try:
            pcm, _ = await asyncio.wait_for(process.communicate(audio), 10)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode or not pcm or len(pcm) % 2 or len(pcm) > 120 * 16_000 * 2:
            raise ValueError('无法解码微信语音')
        target = BytesIO()
        with wave.open(target, 'wb') as stream:
            stream.setparams((1, 2, 16_000, 0, 'NONE', 'not compressed'))
            stream.writeframes(pcm)
        return target.getvalue()
