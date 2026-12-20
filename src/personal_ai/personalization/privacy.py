"""Reject recognizable credentials at the memory persistence boundary."""

import re
import unicodedata

from ..persistence.database import StateConflict


_CREDENTIAL_KEY = re.compile(
    r'(?:[a-z][\w-]*[_-])?(?:api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|password|passwd|secret|cookie|private[_-]?key)',
    re.IGNORECASE,
)
_CREDENTIAL_TEXT = re.compile(
    r'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----'
    r'|\b(?:sk-[\w-]{16,}|gh[pousr]_[\w]{20,})\b'
    r'|(?<![a-z0-9_])Bearer\s+[\w./+~=-]{8,}'
    r'|(?:(?<![a-z0-9_])(?:[a-z][\w-]*[_-])?(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|'
    r'password|passwd|secret|cookie|token)|密码|口令|密钥|私钥)'
    r'[\s\"\']*(?:[:=]|是|为)[\s\"\']*\S+',
    re.IGNORECASE,
)


def contains_credential(text):
    return bool(_CREDENTIAL_TEXT.search(unicodedata.normalize('NFKC', text)))


def ensure_memory_safe(key, text):
    # This detects known credential forms, not arbitrary confidential prose.
    if (_CREDENTIAL_KEY.fullmatch(unicodedata.normalize('NFKC', key))
            or contains_credential(text)):
        raise StateConflict('memory_sensitive_content：记忆包含可识别的凭据，已阻止写入')
