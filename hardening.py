"""
Bezpečnostní pojistky chatbota (sdílené v šabloně wr-chatbot-template a ve všech jejích kopiích).

Co to dělá (vše přes proměnné prostředí, výchozí hodnoty jsou bezpečné a nic nerozbijí):
  - ADMIN_PASSWORD prázdné = admin vypnutý (žádné výchozí heslo), porovnání v konstantním čase, limit špatných pokusů,
    klíč jde i hlavičkou X-Admin-Key (v adrese ho hosting zapisuje do přístupových záznamů)
  - IP návštěvníka: X-Forwarded-For se bere zprava (TRUSTED_PROXY_HOPS, výchozí 1 = jedna proxy před službou),
    nebo X-Visitor-Ip od vlastní proxy webu se správným X-Proxy-Key (PROXY_KEY)
  - limity: na IP za minutu (RATE_LIMIT), celkem za minutu (GLOBAL_RATE_LIMIT), celkem za den (DAILY_MAX_REQUESTS)
  - vstup: jen role user/assistant, jen text, nejvýš MAX_MESSAGES zpráv, MAX_USER_CHARS znaků u zprávy tazatele
  - CORS jen pro web klienta (ALLOWED_ORIGINS, čárkou; výchozí je website_url z config.json)
  - zápis do Google Sheetu bez vzorců (=, +, -, @ na začátku buňky)
  - logy: otisk IP se solí (LOG_SALT), mazání po LOG_RETENTION_DAYS (výchozí 90)
Limity žijí v paměti jednoho procesu: služba běží jako dlouhodobý kontejner (Railway / Docker), ne serverless.
"""

import hmac
import ipaddress
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
PROXY_KEY = os.getenv("PROXY_KEY", "")
TRUSTED_HOPS = int(os.getenv("TRUSTED_PROXY_HOPS", "1"))
GLOBAL_RATE_LIMIT = int(os.getenv("GLOBAL_RATE_LIMIT", "120"))
DAILY_MAX_REQUESTS = int(os.getenv("DAILY_MAX_REQUESTS", "3000"))
MAX_MESSAGES = int(os.getenv("MAX_MESSAGES", "30"))
MAX_USER_CHARS = int(os.getenv("MAX_USER_CHARS", "2000"))
MAX_ASSISTANT_CHARS = 6000
LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "90"))
LOG_SALT = os.getenv("LOG_SALT", "") or os.getenv("ADMIN_PASSWORD", "") or "wr-chatbot"

_lock = threading.Lock()
_hits: dict[str, list[float]] = {}
_admin_fails: dict[str, list[float]] = {}
_day = {"d": "", "n": 0}


# ─── IP návštěvníka ───────────────────────────────────────────────────

def _valid_ip(v: str) -> str:
    try:
        return str(ipaddress.ip_address(v.strip()))
    except ValueError:
        return ""


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "x"
    got = request.headers.get("x-proxy-key", "")
    if PROXY_KEY and got and hmac.compare_digest(got.encode(), PROXY_KEY.encode()):
        ip = _valid_ip(request.headers.get("x-visitor-ip", ""))
        if ip:
            return ip
    if TRUSTED_HOPS > 0:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(parts) >= TRUSTED_HOPS:
            ip = _valid_ip(parts[-TRUSTED_HOPS])
            if ip:
                return ip
    return peer


# ─── limity ───────────────────────────────────────────────────────────

def _window_ok(key: str, limit: int, seconds: int = 60) -> bool:
    now = time.time()
    with _lock:
        hits = [t for t in _hits.get(key, []) if now - t < seconds]
        if len(hits) >= limit:
            _hits[key] = hits
            return False
        hits.append(now)
        _hits[key] = hits
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if k != "*" and (not v or now - v[-1] > seconds)]:
                _hits.pop(k, None)
    return True


def rate_ok(ip: str, limit: int) -> bool:
    return _window_ok("ip:" + ip, limit)


def global_ok() -> bool:
    return _window_ok("*", GLOBAL_RATE_LIMIT)


def daily_ok() -> bool:
    d = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _lock:
        if _day["d"] != d:
            _day.update(d=d, n=0)
        if _day["n"] >= DAILY_MAX_REQUESTS:
            return False
        _day["n"] += 1
    return True


def enforce_limits(request: Request, ip_limit: int) -> str:
    """Jedna volání pro /chat: vrací IP, nebo vyhodí 429 / 503."""
    ip = client_ip(request)
    if not rate_ok(ip, ip_limit) or not global_ok():
        raise HTTPException(429, "Too many requests")
    if not daily_ok():
        raise HTTPException(503, "Daily limit reached")
    return ip


# ─── admin ────────────────────────────────────────────────────────────

def _fails_ok(ip: str) -> bool:
    now = time.time()
    with _lock:
        f = [t for t in _admin_fails.get(ip, []) if now - t < 900]
        _admin_fails[ip] = f
        return len(f) < 10


def admin_key_ok(key: str, ip: str) -> bool:
    """Konstantní porovnání s ADMIN_PASSWORD; prázdné heslo = admin vypnutý; 10 špatných pokusů / 15 min z IP = zámek."""
    if not ADMIN_PASSWORD or not key:
        return False
    if not _fails_ok(ip):
        return False
    if hmac.compare_digest(key.encode(), ADMIN_PASSWORD.encode()):
        return True
    with _lock:
        _admin_fails.setdefault(ip, []).append(time.time())
    return False


def admin_check(request: Request, p: str = "") -> bool:
    """Admin přes hlavičku X-Admin-Key, nebo (zpětná kompatibilita admin stránky) ?p=. Jinak 403."""
    if not ADMIN_PASSWORD:
        raise HTTPException(404)
    key = request.headers.get("x-admin-key", "") or p
    if not admin_key_ok(key, client_ip(request)):
        raise HTTPException(403)
    return True


ADMIN_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow"}


# ─── vstup ────────────────────────────────────────────────────────────

def clean_messages(raw) -> list[dict]:
    """Jen {role: user|assistant, content: text}; posledních MAX_MESSAGES; začíná zprávou tazatele, končí jeho zprávou."""
    msgs = []
    for m in (raw or [])[-MAX_MESSAGES:]:
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        cap = MAX_USER_CHARS if role == "user" else MAX_ASSISTANT_CHARS
        msgs.append({"role": role, "content": content.strip()[:cap]})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    if not msgs or msgs[-1]["role"] != "user":
        raise HTTPException(400, "Missing user message")
    return msgs


def clean_lang(value, languages) -> str:
    codes = {l.get("code") for l in languages}
    return value if isinstance(value, str) and value in codes else "en"


def clean_token(value, n: int = 20, default: str = "widget") -> str:
    s = re.sub(r"[^a-z0-9_-]", "", str(value or "").lower())[:n]
    return s or default


def clean_sid(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())[:16]


# ─── CORS, Sheet, logy ────────────────────────────────────────────────

def allowed_origins(cfg: dict) -> list[str]:
    env = [o.strip().rstrip("/") for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
    if env:
        return env
    out = []
    u = urlparse(cfg.get("website_url", "") or "")
    if u.scheme and u.netloc:
        host = u.netloc.lower()
        bare = host[4:] if host.startswith("www.") else host
        out += [f"{u.scheme}://{bare}", f"{u.scheme}://www.{bare}"]
    return out


def sheet_safe(v) -> str:
    """Buňka s textem od návštěvníka se v Sheetu nesmí vyhodnotit jako vzorec (USER_ENTERED)."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def prune_logs(log_dir: Path, days: int = LOG_RETENTION_DAYS) -> int:
    cut = datetime.now(timezone.utc) - timedelta(days=days)
    n = 0
    for f in Path(log_dir).glob("chat-*.jsonl"):
        try:
            if datetime.strptime(f.stem[5:15], "%Y-%m-%d").replace(tzinfo=timezone.utc) < cut:
                f.unlink()
                n += 1
        except (ValueError, OSError):
            pass
    return n


def start_retention(log_dir: Path) -> None:
    def loop():
        while True:
            try:
                prune_logs(log_dir)
            except Exception:
                pass
            time.sleep(6 * 3600)
    threading.Thread(target=loop, daemon=True).start()


MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", "100000"))


async def body_limit(request: Request, call_next):
    """POST s tělem nad MAX_BODY_BYTES (podle Content-Length) se zahodí dřív, než ho FastAPI načte do paměti."""
    if request.method == "POST":
        try:
            n = int(request.headers.get("content-length") or 0)
        except ValueError:
            n = 0
        if n > MAX_BODY_BYTES:
            return JSONResponse({"detail": "Request too large"}, status_code=413)
    return await call_next(request)
