"""Cheap non-AI auto-capture of critical facts (names, dates, links, phones, emails, addresses).

Runs on every saved turn (account_memory.queue_turn), after vault scrubbing, so secrets never land here.
Facts go to table critical_auto (deduped by kind+normalized value) and are shown in the Critical
layer after the agent's own >>> marks, inside the same critical budget (memory_config budgets.critical).
Toggle: memory_config.json "critical_auto": false.
"""
import re
import sqlite3
from urllib.parse import parse_qsl, urlsplit

_URL = re.compile(r"\bhttps?://[^\s<>\"')\]]+|\bwww\.[^\s<>\"')\]]+", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<![\w.])\+?\d[\d\s().-]{8,16}\d(?![\w.])")
_MON = (r"(?:январ[яь]|феврал[яь]|марта?|апрел[яь]|ма[яй]|июн[яь]|июл[яь]|августа?|сентябр[яь]|октябр[яь]|ноябр[яь]|декабр[яь]|"
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_DATE = re.compile(r"\b(?:\d{1,2}[./]\d{1,2}[./]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+" + _MON + r"(?:\s+\d{4})?|" + _MON + r"\s+\d{1,2}(?:,?\s+\d{4})?)\b", re.I)
_ADDR = re.compile(r"(?:\b(?:ул\.|улица|пр-т|проспект|пер\.|переулок|шоссе|бульвар|наб\.|набережная)\s+[А-ЯЁA-Z][\w.-]*(?:\s+[А-ЯЁA-Z][\w.-]*)?,?\s*(?:д\.?\s*)?\d+[\w/]*"
                   r"|\b\d{1,5}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\s+(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Lane|Ln\.?|Drive|Dr\.?)\b)")
_NAME = re.compile(r"(?i:меня зовут|зовут|его зовут|её зовут|ее зовут|по имени|my name is|named|called|i am|i'm)\s+([А-ЯЁA-Z][а-яёa-z]+(?:\s+[А-ЯЁA-Z][а-яёa-z]+)?)")
_STOP_NAMES = {"I", "The", "A", "Ok", "Okay"}
_JUNK_EMAIL_HOST = {"example.com", "example.org", "example.net", "test.com", "localhost"}
_JUNK_URL = re.compile(r"example\.com|localhost|nssurge|surge", re.I)
_AUTH_HOST = re.compile(
    r"(?:^|\.)(?:accounts\.google\.com|login\.microsoftonline\.com|login\.live\.com|appleid\.apple\.com|id\.apple\.com|auth0\.com|okta\.com)$"
    r"|^(?:oauth2?|auth|sso|login|signin)\.",
    re.I,
)
_AUTH_PATH = re.compile(
    r"(?:^|/)(?:o/oauth2?|oauth2?|auth|authorize|authenticate|callback|token|state|code|session|sessions|"
    r"login|signin|sign[-_]in|logout|signout|sso|saml|oidc|verify|verification|magic[-_]?link|"
    r"reset[-_]password|password[-_]reset)(?:/|$)",
    re.I,
)
_AUTH_PARAM_NAMES = frozenset({
    "client_id", "redirect_uri", "code", "state", "token", "access_token", "id_token",
    "refresh_token", "auth_token", "session", "session_id", "sig", "signature",
    "expires", "exp", "nonce", "response_type", "code_challenge", "code_verifier",
    "jwt", "hmac", "otp", "ticket", "verify_token", "magic_token",
})
_AUTH_PARAM_RAW = re.compile(
    r"(?:^|[?&#])(?:client_id|redirect_uri|code|state|token|access_token|id_token|refresh_token|"
    r"auth_token|session|session_id|sig|signature|expires|x-amz-[a-z0-9_-]*|x-goog-[a-z0-9_-]*)=",
    re.I,
)
_MAX_QUERY_URL_LEN = 160
_MAX_QUERY_PARAMS = 3
_JUNK_PHONE = re.compile(r"ticket|тикет|firstvds|координат|широт|долгот|\bgps\b|\blat\b|\blon\b|\blng\b", re.I)


def _split_url(value):
    raw = (value or "").strip().rstrip(".,;:")
    if not raw:
        return "", None
    target = raw
    if target.lower().startswith("www.") and "://" not in target:
        target = "https://" + target
    try:
        return raw, urlsplit(target)
    except Exception:
        return raw, None


def _is_ephemeral_url(value):
    """Reject placeholder, OAuth/auth/callback/magic-link, signed, and giant query-string URLs."""
    raw, parsed = _split_url(value)
    if not raw:
        return True
    if _JUNK_URL.search(raw):
        return True
    if _AUTH_PARAM_RAW.search(raw):
        return True
    if parsed is None:
        return False
    host = (parsed.hostname or "").lower().strip(".")
    if host and _AUTH_HOST.search(host):
        return True
    if parsed.path and _AUTH_PATH.search(parsed.path):
        return True
    if parsed.query:
        if len(raw) > _MAX_QUERY_URL_LEN:
            return True
        params = parse_qsl(parsed.query, keep_blank_values=True)
        if len(params) >= _MAX_QUERY_PARAMS:
            return True
        for k, _ in params:
            kl = (k or "").strip().lower()
            if (
                kl in _AUTH_PARAM_NAMES
                or kl.startswith("x-amz-")
                or kl.startswith("x-goog-")
                or kl.endswith("_token")
                or kl.endswith("_signature")
                or kl.endswith("_sig")
            ):
                return True
    if parsed.fragment:
        for k, _ in parse_qsl(parsed.fragment, keep_blank_values=True):
            kl = (k or "").strip().lower()
            if kl in _AUTH_PARAM_NAMES or kl.startswith("x-amz-") or kl.endswith("_token"):
                return True
    return False


def normalize_url_domain(value):
    """Normalize a URL to its canonical domain (lowercase, without www. or default ports)."""
    raw, parsed = _split_url(value)
    if not raw:
        return ""
    if parsed is not None:
        host = (parsed.hostname or "").lower().strip(".")
        if host.startswith("www."):
            host = host[4:]
        if host:
            try:
                port = parsed.port
            except ValueError:
                port = None
            if port and port not in (80, 443):
                return f"{host}:{port}"
            return host
    fallback = re.sub(r"^https?://", "", raw.lower())
    fallback = re.sub(r"^www\.", "", fallback)
    return fallback.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]


def _is_valid_phone(value, context=""):
    raw = (value or "").strip()
    if not raw:
        return False
    if raw.count("(") != raw.count(")"):
        return False
    if "." in raw:
        # Decimal fractions (GPS coords like 51.325461, versions, metrics) are not phone numbers.
        # Only dot-separated phone formats like 800.555.1234 (2+ dots, 2-4 digits per group) are allowed.
        if raw.count(".") < 2 or re.search(r"\d+\.\d{5,}", raw):
            return False
        if not re.fullmatch(r"\+?\d{1,4}(?:\.\d{2,4}){2,3}", raw):
            return False
    if _JUNK_PHONE.search(context or ""):
        return False
    return True


def is_junk(kind, value, context=""):
    """Placeholder mail, ticket phones, GPS coords, and example or surge links are not critical facts."""
    kind = (kind or "").strip().lower()
    value = value or ""
    if kind == "email":
        local, _, host = value.lower().partition("@")
        host = host.strip(".")
        if local == "test" or host in _JUNK_EMAIL_HOST:
            return True
    if kind == "phone" and not _is_valid_phone(value, context):
        return True
    if kind == "link" and _is_ephemeral_url(value):
        return True
    return False


def _ctx(text, m, width=40):
    n = len(text)
    a, b = max(0, m.start() - width), min(n, m.end() + width)
    if a > 0 and not text[a - 1].isspace():
        sp = text.find(" ", a, m.start())
        if sp != -1:
            a = sp + 1
    if b < n and not text[b].isspace():
        sp = text.rfind(" ", m.end(), b)
        if sp != -1:
            b = sp
    return re.sub(r"\s+", " ", text[a:b]).strip()


def extract(text):
    """-> [(kind, value, context)]; pure regex, no model."""
    text = text or ""
    out, taken = [], []
    def add(kind, m, val=None):
        span = m.span(1) if val is not None else m.span()
        if any(s <= span[0] < e for s, e in taken):
            return
        taken.append(span)
        out.append((kind, (val or m.group(0)).strip().rstrip(".,;:"), _ctx(text, m)))
    for m in _URL.finditer(text):
        if is_junk("link", m.group(0), _ctx(text, m)):
            continue
        add("link", m)
    for m in _EMAIL.finditer(text):
        if is_junk("email", m.group(0), _ctx(text, m)):
            continue
        add("email", m)
    for m in _DATE.finditer(text):   # dates alone are not facts: only block phone false-positives
        taken.append(m.span())
    for m in _PHONE.finditer(text):
        raw = m.group(0); digits = re.sub(r"\D", "", raw)
        if not (10 <= len(digits) <= 15): continue
        if not (raw.startswith("+") or re.search(r"[\s()-]", raw)): continue          # bare digit runs (timestamps, ids) are not phones
        if re.search(r"(?:19|20)\d{2}[01]\d[0-3]\d", digits): continue                # contains a yyyymmdd date
        if is_junk("phone", raw, _ctx(text, m)): continue
        add("phone", m)
    for m in _ADDR.finditer(text): add("address", m)
    for m in _NAME.finditer(text):
        if m.group(1) not in _STOP_NAMES: add("name", m, m.group(1))
    return out


def _norm(kind, value):
    v = value.lower()
    if kind == "phone":
        v = re.sub(r"\D", "", v)
    elif kind == "link":
        return "link:" + normalize_url_domain(value)
    return kind + ":" + re.sub(r"\s+", " ", v)


def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS critical_auto (
        key TEXT PRIMARY KEY, kind TEXT, value TEXT, context TEXT, event_id TEXT, time_str TEXT, hits INTEGER DEFAULT 1)""")
    try:
        conn.execute("ALTER TABLE critical_auto ADD COLUMN source TEXT DEFAULT 'server_fallback'")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE critical_auto ADD COLUMN demoted INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE critical_auto ADD COLUMN chain_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass


def capture(conn, event_id, time_str, text, max_per_turn=8, chain_id=""):
    """Server FALLBACK only: skipped when the agent marked critical facts itself (>>> in the turn)."""
    if ">>>" in (text or ""):
        return 0
    facts = extract(text)[:max_per_turn]
    if not facts:
        return 0
    ensure(conn)
    ch = (chain_id or "").strip()
    if ch == "session":
        ch = ""
    # Deduplicate within the same turn by normalized row_key (latest wins for links).
    deduped = []
    seen_idx = {}
    for kind, value, ctx in facts:
        base_key = _norm(kind, value)
        row_key = f"{ch}::{base_key}" if ch else base_key
        if row_key in seen_idx:
            if kind == "link":
                deduped[seen_idx[row_key]] = (row_key, kind, value, ctx)
            continue
        seen_idx[row_key] = len(deduped)
        deduped.append((row_key, kind, value, ctx))
    for row_key, kind, value, ctx in deduped:
        if kind == "link":
            # Replace legacy full-URL rows for the same domain in the same chain so one domain never spams multiple rows.
            dom = normalize_url_domain(value)
            if dom:
                try:
                    old_rows = conn.execute(
                        "SELECT key, value FROM critical_auto WHERE kind='link' AND coalesce(demoted,0)=0 AND coalesce(chain_id,'')=? AND key!=?",
                        (ch, row_key),
                    ).fetchall()
                    for old_key, old_val in old_rows:
                        if normalize_url_domain(old_val) == dom:
                            conn.execute("UPDATE critical_auto SET demoted=1 WHERE key=?", (old_key,))
                except sqlite3.OperationalError:
                    pass
        conn.execute(
            """INSERT INTO critical_auto (key, kind, value, context, event_id, time_str, chain_id) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                   value = CASE WHEN critical_auto.kind='link' THEN excluded.value ELSE critical_auto.value END,
                   context = CASE WHEN critical_auto.kind='link' THEN excluded.context ELSE critical_auto.context END,
                   event_id = CASE WHEN critical_auto.kind='link' THEN excluded.event_id ELSE critical_auto.event_id END,
                   hits = hits + 1,
                   time_str = excluded.time_str,
                   demoted = 0,
                   chain_id = CASE WHEN COALESCE(critical_auto.chain_id,'')='' THEN excluded.chain_id ELSE critical_auto.chain_id END""",
            (row_key, kind, value[:200], ctx[:160], event_id, time_str, ch),
        )
    try:
        from app import source_links as _sl; _sl.link_all(conn)
    except Exception as _e:
        print(f"[source_links] {_e}", flush=True)
    return len(deduped)


def lines(conn, limit=200, chain_id=None):
    ch = (chain_id or "").strip()
    if ch == "session":
        ch = ""
    try:
        try:
            if ch:
                rows = conn.execute(
                    "SELECT kind, value, context, time_str FROM critical_auto "
                    "WHERE coalesce(demoted,0)=0 AND coalesce(chain_id,'')=? ORDER BY time_str DESC, rowid DESC LIMIT ?",
                    (ch, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT kind, value, context, time_str FROM critical_auto WHERE coalesce(demoted,0)=0 ORDER BY time_str DESC, rowid DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT kind, value, context, time_str FROM critical_auto ORDER BY time_str DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    out, seen_domains = [], set()
    for r in rows:
        if is_junk(r[0], r[1], r[2]):
            continue
        if (r[0] or "").strip().lower() == "link":
            dom = normalize_url_domain(r[1])
            if dom and dom in seen_domains:
                continue
            if dom:
                seen_domains.add(dom)
        out.append(r)
    return out


def junk_rows(conn):
    """Keys of live junk rows. Dry-run only: nothing is written."""
    ensure(conn)
    out = []
    try:
        rows = conn.execute(
            "SELECT key, kind, value, context FROM critical_auto WHERE coalesce(demoted,0)=0"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for key, kind, value, ctx in rows:
        if is_junk(kind, value, ctx):
            out.append((key, kind))
    return out


def demote_junk(conn):
    """Mark junk rows demoted=1. Does not delete them."""
    n = 0
    for key, _kind in junk_rows(conn):
        conn.execute("UPDATE critical_auto SET demoted=1 WHERE key=?", (key,))
        n += 1
    return n
