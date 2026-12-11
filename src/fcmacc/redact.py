"""Secret redaction applied to everything before it is persisted or printed.

Defence in depth: callers should never pass secrets, but if they do the
audit log, memory and task store still must not keep them.
"""

import re

_PATTERNS = [
    re.compile(r"sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}"),          # OpenAI / Anthropic keys
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),                       # GitHub tokens
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9\-]{10,}"),                    # Slack
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),                          # Google API key
    re.compile(r"ya29\.[0-9A-Za-z_\-]{20,}"),                        # Google OAuth
    re.compile(r"(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"),      # Stripe
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),                  # AWS access key ID
    re.compile(r"(?i)\b(?:bearer)\s+[A-Za-z0-9._\-]{16,}"),
]
_KV = re.compile(
    r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|口座番号|暗証番号)"
    r"(\s*[:=]\s*)([^\s,;\"']+)"
)
# Japanese bank account style numbers / card numbers (13-19 digits, optional separators)
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")

MASK = "<REDACTED>"


def redact(text):
    if text is None:
        return None
    if not isinstance(text, str):
        text = str(text)
    for p in _PATTERNS:
        text = p.sub(MASK, text)
    text = _KV.sub(lambda m: m.group(1) + m.group(2) + MASK, text)
    text = _CARD.sub(MASK, text)
    return text


def contains_secret(text):
    return text is not None and redact(text) != text
