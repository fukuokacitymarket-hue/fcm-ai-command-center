"""handoff/CURRENT.md の大きさチェック（規約：2,000トークン以内）。

トークン数は概算：日本語など非ASCII文字は1文字=1トークン、ASCIIは4文字=1トークン。
実際のトークナイザより多めに見積もる（安全側）。
"""

from . import paths

LIMIT_TOKENS = 2000


def estimate_tokens(text):
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    return (len(text) - ascii_chars) + (ascii_chars + 3) // 4


def check(path=None, limit=LIMIT_TOKENS):
    """(トークン概算, 上限, 超過しているか) を返す。"""
    p = path or (paths.ROOT / "handoff" / "CURRENT.md")
    n = estimate_tokens(p.read_text(encoding="utf-8"))
    return n, limit, n > limit


def warning(path=None, limit=LIMIT_TOKENS):
    n, lim, over = check(path, limit)
    if not over:
        return None
    return ("WARNING: handoff/CURRENT.md が約%dトークンで上限%dを超えている。"
            "経緯は records/worklog か docs へ移すこと。" % (n, lim))
