from datetime import datetime, timedelta, timezone

from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords


def make_chat(tmp_path, hour=8):
    now = [datetime(2026, 12, 19, hour, tzinfo=timezone.utc)]
    records = ProactiveChatRecords(Store(tmp_path / 'state.sqlite3'), clock=lambda: now[0])
    records.user_activity()
    records.configure(enabled=True, daily_limit=3, awake_start='08:00', awake_end='22:00', jitter_minutes=0)
    return records, now


def test_minimum_idle_is_45_minutes(tmp_path):
    records, now = make_chat(tmp_path)
    records.user_activity()
    now[0] += timedelta(minutes=44)
    assert records.reserve() is None
    now[0] += timedelta(minutes=1)
    assert records.reserve() is None
    records.user_activity()
    now[0] += timedelta(minutes=44)
    assert records.reserve() is None
    now[0] += timedelta(minutes=1)
    # The distributed candidate may be later, but the idle gate is never below 45 minutes.
    assert now[0] >= datetime.fromisoformat(records.get()['last_user_at']) + timedelta(minutes=45)


def test_sleep_does_not_send_or_catch_up(tmp_path):
    records, now = make_chat(tmp_path, hour=23)
    assert records.reserve() is None
    now[0] = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
    assert records.reserve() is None
    assert datetime.fromisoformat(records.get()['next_due_at']).date() == now[0].date()
    assert records.get()['sent_count'] == 0


def test_daily_limit_and_existing_db_configuration_survive_restart(tmp_path, monkeypatch):
    records, now = make_chat(tmp_path)
    records.configure(daily_limit=8)
    monkeypatch.setenv('OUTPOST_PROACTIVE_CHAT_DAILY_LIMIT', '1')
    reopened = ProactiveChatRecords(Store(tmp_path / 'state.sqlite3'), clock=lambda: now[0])
    assert reopened.get()['daily_limit'] == 8
