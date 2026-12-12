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
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[A-Za-z0-9+/=\s]*"),   # #35: a key cut off before its END
]
# #35: credentials inside a URL (https://user:pass@host): the password part
_URL_AUTH = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^/\s:@]+:)([^/\s@]+)(@)")
# #35 (review): a bare token as the whole user part (https://<token>@host). 20+ characters, so that
# ssh://git@github.com and user names stay.
_URL_TOKEN = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([A-Za-z0-9_\-]{20,})(@)")
# #35: HTTP Basic credentials after an Authorization header
_BASIC = re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?basic\s+)[A-Za-z0-9+/=]{8,}")
# #35: a 4-4-4 number with separators (the Japanese My Number layout); phone numbers are 2/3-4-4
_MYNUMBER = re.compile(r"(?<!\d)\d{4}[ -]\d{4}[ -]\d{4}(?!\d)")
# key = value / key: value / "key": "value" (JSON). #35: quoted keys and values, Japanese keys and colon,
# more key names. A quoted value is masked whole (it may contain spaces).
_KV = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([\"']?)"
    r"((?:[A-Za-z0-9]+[_\-])*(?:password|passwd|passphrase|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token"
    r"|client[_-]?secret|private[_-]?key|aws[_-]?secret[_-]?access[_-]?key"
    r"|パスワード|暗証番号|口座番号|マイナンバー|個人番号))"     # #35 (review): with a prefix (DB_PASSWORD)
    r"\1(\s*[:=：]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;\"'}]+)"
)
# Japanese bank account style numbers / card numbers (13-19 digits, optional separators)
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")

MASK = "<REDACTED>"


def _mask_value(m):
    quote, key, sep, value = m.group(1), m.group(2), m.group(3), m.group(4)
    if value[:1] in "\"'":
        value = value[0] + MASK + value[0]
    else:
        value = MASK
    return quote + key + quote + sep + value


def redact(text):
    if text is None:
        return None
    if not isinstance(text, str):
        text = str(text)
    for p in _PATTERNS:
        text = p.sub(MASK, text)
    text = _URL_AUTH.sub(lambda m: m.group(1) + MASK + m.group(3), text)
    text = _URL_TOKEN.sub(lambda m: m.group(1) + MASK + m.group(3), text)
    text = _BASIC.sub(lambda m: m.group(1) + MASK, text)
    text = _KV.sub(_mask_value, text)
    text = _CARD.sub(MASK, text)
    text = _MYNUMBER.sub(MASK, text)
    return text


def contains_secret(text):
    return text is not None and redact(text) != text
