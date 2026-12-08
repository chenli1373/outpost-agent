"""CLI presentation helpers."""

from http.client import IncompleteRead
import json

from .status import format_runtime_status

__all__ = ['format_runtime_status', 'http_error_detail']


def http_error_detail(error):
    try:
        payload = json.load(error)
    except (IncompleteRead, OSError, ValueError):
        return None
    return payload.get('detail') if isinstance(payload, dict) else None
