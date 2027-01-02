"""Mask secrets in text that leaves the turn before saving (search queries, state). Same fallback rules as /remember."""
import re

_PEM_RX = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
_LINK_RX = re.compile(r"(https?://[^\s/]+/(?:s|v/setup)/)[A-Za-z0-9_\-]{20,}")
_RX = [
    re.compile(r"(?<![\[\w:])([A-Za-z0-9][\w\-.@/+=]{3,})(\s*)\[SECRET\]"),
    re.compile(
        r"(?i)((?:secret|token|api[ _-]?key|key|password|passcode|пароль|токен|ключ)"
        r"\s*(?:is|=|:|—|-|это)\s*[\"«']?)(?=[^\s\"«']*\d)([A-Za-z0-9][\w\-.@/+=]{5,})"
    ),
    re.compile(
        r"\bsk_[A-Za-z0-9]{16,}\b"
        r"|\bskurl_[A-Za-z0-9]{16,}\b"
        r"|\bskint_[A-Za-z0-9._\-]{8,}"
        r"|\bpza_[A-Za-z0-9_\-]{8,}"
        r"|\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{6,}\b"
        r"|\bsk-(?:proj-|or-v1-|ant-[a-z0-9]+-)?[A-Za-z0-9_\-]{16,}"
        r"|\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}\b"
        r"|\bxox[abprs]-[A-Za-z0-9-]{10,}\b"
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\bxai-[A-Za-z0-9]{20,}\b"
        r"|\bAIza[0-9A-Za-z_\-]{35}\b"
        r"|\bre_[A-Za-z0-9]{6,}_[A-Za-z0-9]{16,}\b"
        r"|\b(?:gsk|hf|pplx|glpat)[_-][A-Za-z0-9_\-]{20,}\b"
        r"|\b\d{8,10}:AA[A-Za-z0-9_\-]{30,40}\b"
        r"|\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
    ),
]
_DEC = re.compile(r"(?<![A-Za-z0-9_])\d+\.\d+(?![A-Za-z0-9_.])")
_CARD = re.compile(r"(?<!\d\.)\b(?:\d[ -]?){13,19}\b(?<=\d)")


def shield_decimals(s):
    """Pull plain decimals out before a secret pattern can eat the fractional part."""
    if not s or not isinstance(s, str) or "." not in s:
        return s, []
    saved = []

    def repl(m):
        saved.append(m.group(0))
        return "\uE000%d\uE001" % (len(saved) - 1)

    return _DEC.sub(repl, s), saved


def unshield_decimals(s, saved):
    if not saved:
        return s
    for i, value in enumerate(saved):
        s = s.replace("\uE000%d\uE001" % i, value)
    return s


def mask_cards(s):
    """Card-shaped digit runs. A fraction after a dot is a score, not a card."""
    if not s or not isinstance(s, str):
        return s
    return _CARD.sub("[SECRET]", s)


def scrub(s, sensitive=None):
    if not s or not isinstance(s, str):
        return s
    for x in sorted([x for x in (sensitive or []) if isinstance(x, str) and len(x.strip()) >= 3], key=len, reverse=True):
        if re.fullmatch(r"\d+\.\d+", x.strip()):
            continue
        s = s.replace(x.strip(), "[SECRET]")
    s = _PEM_RX.sub("[SECRET]", s)
    s = _LINK_RX.sub(r"\1[SECRET]", s)
    s, saved = shield_decimals(s)
    s = _RX[2].sub("[SECRET]", s)
    s = _RX[0].sub(lambda m: "[SECRET]" if m.group(1) != "SECRET" else m.group(0), s)

    def _keep_decimal(m):
        if re.fullmatch(r"\d+\.\d+", m.group(2) or ""):
            return m.group(0)
        return m.group(1) + "[SECRET]"

    s = _RX[1].sub(_keep_decimal, s)
    s = mask_cards(s)
    s = s.replace("[SECRET] [SECRET]", "[SECRET]")
    return unshield_decimals(s, saved)
