"""What agents must not put into the owner's notes: keys, places, phone numbers, e-mail (MCP-109).

Notes reach the owner's phone and the Core history, where a value cannot be
taken back. Writes through the MCP are refused instead of relying on each
agent's care, as the JARVIS memory server did. Findings name the line and the
kind, never the value.
"""
from __future__ import annotations
import re

SECRET = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{8,}|gsk_[A-Za-z0-9]{20,}|(?<![0-9])\d{8,}:[A-Za-z0-9_-]{30,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|sk-(?:proj|svcacct|admin|or-v1)-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{32,}|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|ya29\.[A-Za-z0-9_-]{20,}|aidfw_[A-Za-z0-9_-]{20,}"
    r"|(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{20,})"
    r"|(?i:\b(?:password|passwd|api[_-]?key|secret)\s*[:=]\s*\S+)"
)
_MAP_LINK = re.compile(
    r"(?i)\bgeo:-?\d|maps\.app\.goo\.gl/\w|goo\.gl/maps/\w"
    r"|/maps[^\s)\]]*(?:@|[?&](?:q|ll|query|destination|daddr|saddr|center)=)-?\d"
    r"|[?&](?:mlat|mlon|lat|lon|lng)=-?\d|#map=\d+/-?\d"
)
_PAIR = re.compile(r"(?<![\w.])(-?\d{1,3})\.\d{4,}(?:\s*[,;]\s*|\s+)(-?\d{1,3})\.\d{4,}(?![\w.])")
_PLUS_CODE = re.compile(r"(?<![A-Za-z0-9+])[23456789CFGHJMPQRVWX]{4,8}\+[23456789CFGHJMPQRVWX]{2,3}(?![A-Za-z0-9+])")
_PHONE_INTL = re.compile(r"(?<![\w+])\+\d[\d\s().-]{8,18}\d(?!\w)")
_PHONE_LOCAL = re.compile(r"(?<![\w.+-])(?:\(0\d{2}\)\s?|0\d{2}[\s.-]?)\d{3}[\s.-]?\d{2}[\s.-]?\d{2}(?![\w.-]*\d)|(?<![\w.])380\d{9}(?!\w)")
_EMAIL = re.compile(r"(?<![\w.+-])([\w.+-]+)@((?:[\w-]+\.)+([A-Za-z]{2,}))(?![\w-])")
_SERVICE_LOGINS = {"git", "user", "root", "admin", "ubuntu", "noreply", "no-reply"}
_NOT_DOMAINS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "md", "json", "kt", "kts", "py", "js", "ts", "xml", "apk",
                "zip", "html", "css", "txt", "yml", "yaml"}
_EXAMPLES = ("example.com", "example.org", "example.net", "example.invalid")
MAX_FOUND = 50


def _coordinates(line):
    for m in _PAIR.finditer(line):
        a, b = abs(int(m.group(1))), abs(int(m.group(2)))
        if a <= 90 and b <= 180 and (a or b):
            return True
    return False


def _plus_code(line):
    return any(re.search(r"[A-Z]", m.group(0)) for m in _PLUS_CODE.finditer(line))


def _phone(line):
    if _PHONE_LOCAL.search(line):
        return True
    return any(10 <= sum(ch.isdigit() for ch in m.group(0)) <= 15 for m in _PHONE_INTL.finditer(line))


def _email(line):
    for m in _EMAIL.finditer(line):
        local, domain, last = m.group(1).lower(), m.group(2).lower(), m.group(3).lower()
        if local not in _SERVICE_LOGINS and last not in _NOT_DOMAINS and not domain.endswith(_EXAMPLES):
            return True
    return False


KINDS = (
    ("key or token", lambda line: bool(SECRET.search(line))),
    ("map link", lambda line: bool(_MAP_LINK.search(line))),
    ("coordinates", _coordinates),
    ("plus code", _plus_code),
    ("phone number", _phone),
    ("e-mail address", _email),
)


def find(text: str):
    """Lines with something that must not be stored: [(line number, kind)]; empty means clean."""
    found = []
    for number, line in enumerate((text or "").split("\n"), 1):
        for kind, test in KINDS:
            if test(line):
                found.append((number, kind))
                if len(found) >= MAX_FOUND:
                    return found
    return found


def guard(*texts):
    """Refuse the write when any text holds a key, a place, a phone number or an e-mail address."""
    for text in texts:
        found = find(text) if isinstance(text, str) else []
        if found:
            places = "; ".join(f"line {n}: {kind}" for n, kind in found[:8])
            more = f" and {len(found) - 8} more" if len(found) > 8 else ""
            raise PermissionError(f"Not written: the text contains what notes must not hold ({places}{more}). "
                                  "Notes reach the owner's phone and Core history. Remove the value or describe it instead, then retry.")


def strings(value):
    """Every string inside a JSON-like value, for checking card command data."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from strings(v)
