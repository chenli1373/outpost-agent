import pytest

from personal_ai.config import OutpostSettings


def test_deployment_settings_keep_safe_defaults(monkeypatch):
    for key in list(monkeypatch._setattr):
        pass
    monkeypatch.delenv('OUTPOST_HOST', raising=False)
    monkeypatch.delenv('OUTPOST_PORT', raising=False)
    settings = OutpostSettings.from_env()
    assert settings.host == '127.0.0.1'
    assert settings.port == 8765
    assert settings.model_request_timeout_seconds == 180
    assert settings.output_dir == ''


def test_deployment_settings_read_env_and_validate(monkeypatch):
    monkeypatch.setenv('OUTPOST_HOST', '0.0.0.0')
    monkeypatch.setenv('OUTPOST_PORT', '9876')
    monkeypatch.setenv('OUTPOST_SCHEDULER_INTERVAL_SECONDS', '2.5')
    monkeypatch.setenv('OUTPOST_MODEL_REQUEST_TIMEOUT_SECONDS', '240')
    monkeypatch.setenv('OUTPOST_OUTPUT_DIR', '/srv/outpost/outputs')
    settings = OutpostSettings.from_env()
    assert settings.host == '0.0.0.0'
    assert settings.port == 9876
    assert settings.scheduler_interval_seconds == 2.5
    assert settings.model_request_timeout_seconds == 240
    assert settings.output_dir == '/srv/outpost/outputs'

    monkeypatch.setenv('OUTPOST_PORT', '70000')
    with pytest.raises(ValueError, match='OUTPOST_PORT'):
        OutpostSettings.from_env()
