"""Outpost 的机器/部署级配置。

业务策略、主动聊天当前状态以及记忆/RSI 的算法参数不在这里读取；它们分别由
数据库、Skill 或版本化策略负责。这里仅集中管理可由部署环境决定的运行边界。
"""
from dataclasses import dataclass
import os
from pathlib import Path


def _int(name: str, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'{name} 必须是整数') from exc
    if value < minimum or (maximum is not None and value > maximum):
        upper = f' 到 {maximum}' if maximum is not None else ''
        raise ValueError(f'{name} 必须在 {minimum}{upper} 范围内')
    return value


def _float(name: str, default: float, *, minimum: float = 0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{name} 必须是数字') from exc
    if value < minimum:
        raise ValueError(f'{name} 不能小于 {minimum}')
    return value


@dataclass(frozen=True)
class OutpostSettings:
    host: str = '127.0.0.1'
    port: int = 8765
    api_timeout_seconds: int = 15
    startup_timeout_seconds: int = 20
    scheduler_interval_seconds: float = 5
    model_request_timeout_seconds: int = 180
    web_request_timeout_seconds: int = 30
    web_max_results: int = 10
    web_cache_ttl_seconds: int = 3600
    attachment_max_bytes: int = 50 * 1024 * 1024
    skill_package_max_bytes: int = 64 * 1024 * 1024
    skill_package_max_entries: int = 2048
    # 正式产品运行数据放在用户目录，与源码和开发验收目录隔离。
    state_dir: str = '~/.outpost/state'
    inbox_dir: str = '收件箱'
    # 空值保留现有默认：~/personal-ai-data/产物。只有显式设置才切换路径。
    output_dir: str = ''
    proactive_chat_daily_limit: int = 3
    proactive_chat_awake_start: str = '08:00'
    proactive_chat_awake_end: str = '22:00'
    proactive_chat_sleep_limit: int = 0
    proactive_chat_min_idle_minutes: int = 45
    proactive_chat_jitter_minutes: int = 30
    proactive_chat_max_unanswered: int = 2

    @classmethod
    def from_env(cls):
        host = os.getenv('OUTPOST_HOST', cls.host).strip() or cls.host
        port = _int('OUTPOST_PORT', cls.port, minimum=0, maximum=65535)
        return cls(
            host=host,
            port=port,
            api_timeout_seconds=_int('OUTPOST_API_TIMEOUT_SECONDS', cls.api_timeout_seconds, minimum=1),
            startup_timeout_seconds=_int('OUTPOST_STARTUP_TIMEOUT_SECONDS', cls.startup_timeout_seconds, minimum=1),
            scheduler_interval_seconds=_float('OUTPOST_SCHEDULER_INTERVAL_SECONDS', cls.scheduler_interval_seconds, minimum=0.1),
            model_request_timeout_seconds=_int('OUTPOST_MODEL_REQUEST_TIMEOUT_SECONDS', cls.model_request_timeout_seconds, minimum=1),
            web_request_timeout_seconds=_int('OUTPOST_WEB_REQUEST_TIMEOUT_SECONDS', cls.web_request_timeout_seconds, minimum=1),
            web_max_results=_int('OUTPOST_WEB_MAX_RESULTS', cls.web_max_results, minimum=1, maximum=100),
            web_cache_ttl_seconds=_int('OUTPOST_WEB_CACHE_TTL_SECONDS', cls.web_cache_ttl_seconds, minimum=0),
            attachment_max_bytes=_int('OUTPOST_ATTACHMENT_MAX_BYTES', cls.attachment_max_bytes, minimum=1),
            skill_package_max_bytes=_int('OUTPOST_SKILL_PACKAGE_MAX_BYTES', cls.skill_package_max_bytes, minimum=1),
            skill_package_max_entries=_int('OUTPOST_SKILL_PACKAGE_MAX_ENTRIES', cls.skill_package_max_entries, minimum=1),
            state_dir=os.getenv('OUTPOST_STATE_DIR', cls.state_dir).strip() or cls.state_dir,
            inbox_dir=os.getenv('OUTPOST_INBOX_DIR', cls.inbox_dir).strip() or cls.inbox_dir,
            output_dir=os.getenv('OUTPOST_OUTPUT_DIR', cls.output_dir).strip(),
            proactive_chat_daily_limit=_int('OUTPOST_PROACTIVE_CHAT_DAILY_LIMIT', cls.proactive_chat_daily_limit, minimum=0, maximum=100),
            proactive_chat_awake_start=os.getenv('OUTPOST_PROACTIVE_CHAT_AWAKE_START', cls.proactive_chat_awake_start).strip() or cls.proactive_chat_awake_start,
            proactive_chat_awake_end=os.getenv('OUTPOST_PROACTIVE_CHAT_AWAKE_END', cls.proactive_chat_awake_end).strip() or cls.proactive_chat_awake_end,
            proactive_chat_sleep_limit=_int('OUTPOST_PROACTIVE_CHAT_SLEEP_LIMIT', cls.proactive_chat_sleep_limit, minimum=0, maximum=100),
            proactive_chat_min_idle_minutes=_int('OUTPOST_PROACTIVE_CHAT_MIN_IDLE_MINUTES', cls.proactive_chat_min_idle_minutes, minimum=45, maximum=24 * 60),
            proactive_chat_jitter_minutes=_int('OUTPOST_PROACTIVE_CHAT_JITTER_MINUTES', cls.proactive_chat_jitter_minutes, minimum=0, maximum=12 * 60),
            proactive_chat_max_unanswered=_int('OUTPOST_PROACTIVE_CHAT_MAX_UNANSWERED', cls.proactive_chat_max_unanswered, minimum=0, maximum=100),
        )

    def path(self, value: str, root: Path) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else root / path


def settings() -> OutpostSettings:
    """每次读取环境，便于启动器和测试在加载前注入 .env。"""
    return OutpostSettings.from_env()
