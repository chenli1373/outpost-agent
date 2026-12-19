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


def test_proactive_chat_defaults_are_read_from_env(monkeypatch):
    monkeypatch.setenv('OUTPOST_PROACTIVE_CHAT_DAILY_LIMIT', '8')
    monkeypatch.setenv('OUTPOST_PROACTIVE_CHAT_AWAKE_START', '07:30')
    monkeypatch.setenv('OUTPOST_PROACTIVE_CHAT_AWAKE_END', '22:30')
    monkeypatch.setenv('OUTPOST_PROACTIVE_CHAT_MIN_IDLE_MINUTES', '45')
    settings = OutpostSettings.from_env()
    assert (settings.proactive_chat_daily_limit, settings.proactive_chat_awake_start,
            settings.proactive_chat_awake_end, settings.proactive_chat_min_idle_minutes) == (8, '07:30', '22:30', 45)
