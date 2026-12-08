from io import BytesIO
import json
import sys

import pytest

from personal_ai import __main__ as cli


def test_propose_skill_waits_for_all_repair_rounds(tmp_path, monkeypatch):
    (tmp_path / 'api.token').write_text('test-token')
    cases = tmp_path / 'cases.json'
    cases.write_text('[]')
    monkeypatch.setattr(sys, 'argv', [
        'personal-ai', '--state', str(tmp_path), 'propose-skill', '1',
        '--cases', str(cases), '--regression', '1', '2',
        '--allow-feedback-sharing', '--allow-public-evaluation',
    ])
    calls = []

    class Opener:
        def open(self, request, *, timeout):
            calls.append(timeout)
            assert request.full_url == 'http://127.0.0.1:8765/skills'
            assert json.loads(request.data)['ticket_ids'] == [1]
            return BytesIO(b'{"repair_id": 7}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
    assert len(calls) == 1
    assert calls[0] > cli.SKILL_REPAIR_MAX_ROUNDS * cli.PI_CALL_TIMEOUT


@pytest.mark.parametrize(('command', 'path', 'call_limit'), [
    (['repair-review-format'], '/repairs/review-format', 1 + 2 * cli.SKILL_REPAIR_MAX_ROUNDS),
    (['verify-review-format', '8'], '/repairs/8/review-format-verification', 2),
])
def test_review_format_commands_send_fixture_with_explicit_consent(tmp_path, monkeypatch, command, path, call_limit):
    (tmp_path / 'api.token').write_text('test-token')
    fixture = tmp_path / 'fixture.json'
    fixture.write_text('{"packet":"A","draft":"B","expected_verdict":"revise"}')
    monkeypatch.setattr(sys, 'argv', [
        'personal-ai', '--state', str(tmp_path), '--source', 'weekly',
        *command, str(fixture), '--allow-public-evaluation',
    ])

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == f'http://127.0.0.1:8765{path}?source=weekly'
            assert request.get_method() == 'POST'
            assert json.loads(request.data) == {
                'packet': 'A', 'draft': 'B', 'expected_verdict': 'revise', 'allow_public_evaluation': True,
            }
            assert timeout > call_limit * cli.PI_CALL_TIMEOUT
            return BytesIO(b'{"id": 8}')

    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    cli.main()
