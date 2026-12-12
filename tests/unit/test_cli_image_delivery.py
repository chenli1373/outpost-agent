import asyncio
import base64
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from pydantic import ValidationError

from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.adapters.pi.runner import WorkerResult
from personal_ai.domain.session import ImageAttachment, Message
from personal_ai.interfaces.http.api import RuntimePrompt


def test_only_current_images_reach_pi_in_editor_order(tmp_path):
    requests = []

    class Runner:
        async def run(self, prompt, *, images=(), **kwargs):
            requests.append([base64.b64decode(image['data']) for image in images])
            return WorkerResult(text='收到', tokens=12)

    adapter = PiModelAdapter(Runner())
    images = []
    for name in ('second', 'first'):
        path = tmp_path / (name + '.png')
        path.write_bytes(name.encode())
        images.append(ImageAttachment(str(path), 'image/png'))
    messages = [Message('user', '看图', images=tuple(images))]
    asyncio.run(adapter.send(messages, ()))
    path.unlink()
    asyncio.run(adapter.send([*messages, Message('assistant', '收到'), Message('user', '下一问')], ()))
    assert requests == [[b'second', b'first'], []]


def test_clipboard_image_must_be_in_private_directory(tmp_path):
    with TemporaryDirectory(prefix='outpost-clipboard-') as folder:
        image = Path(folder) / 'test.png'
        other = tmp_path / 'other.png'
        other.write_bytes(b'other')
        image.symlink_to(other)
        with pytest.raises(ValidationError):
            RuntimePrompt(prompt='看图', images=[{'path': str(image)}])
