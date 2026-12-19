"""
Přihlášení do adminu přes Google (OIDC authorization code + PKCE), bez hesla a bez Basic Auth.

Sdílený modul wr-chatbot-template a všech kopií. Jen standardní knihovna + FastAPI (RSA podpis id_tokenu
se ověřuje přes pow(), žádná další závislost).

Proměnné prostředí (chybí-li kterákoli, admin je ZAMČENÝ a vrací 403, nikdy se neotevře):
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET   jeden OAuth Web client, redirect URI https://<host>/auth/google/callback
  SESSION_SECRET                           náhodných 32+ bajtů, podepisuje cookie
  ADMIN_EMAILS                             čárkou oddělené e-maily, přesná shoda bez ohledu na velikost písmen
                                           (nikdy shoda domény). Povinné, výchozí účty tu nejsou.

GAUTH_BASE_PATH (volitelné): prefix, pod kterým proxy službu zveřejňuje (např. /chat), pro redirect URI a přesměrování.

Routy: /auth/google/login, /auth/google/callback, /auth/logout. Relace: cookie wr_admin, HMAC-SHA256, httpOnly,
Secure, SameSite=Lax, 12 hodin. Povolený e-mail se kontroluje při každém požadavku znovu.
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

# Veřejné repo: žádné výchozí účty, admin se otevře jen s nastaveným ADMIN_EMAILS.
DEFAULT_ADMIN_EMAILS = ()  # veřejné repo: žádný výchozí e-mail, jen env ADMIN_EMAILS

SESSION_COOKIE = "wr_admin"
OAUTH_COOKIE = "wr_oauth"
SESSION_TTL = 12 * 3600
OAUTH_TTL = 600
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
LOCKED_MSG = ("Admin je zamčený: chybí nastavení přihlášení přes Google "
              "(GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SESSION_SECRET, ADMIN_EMAILS).")
DENIED_MSG = "Přístup jen po přihlášení přes Google účtem z ADMIN_EMAILS."

router = APIRouter()


# ─── konfigurace (čte se při každém volání, aby šla v testech měnit) ──

def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def allowed_emails() -> frozenset:
    raw = _env("ADMIN_EMAILS")
    items = raw.split(",") if raw else DEFAULT_ADMIN_EMAILS
    return frozenset(e.strip().lower() for e in items if e.strip() and "@" in e)


def configured() -> bool:
    return bool(_env("GOOGLE_CLIENT_ID") and _env("GOOGLE_CLIENT_SECRET")
                and len(_env("SESSION_SECRET")) >= 16 and allowed_emails())


# ─── podepsané hodnoty ────────────────────────────────────────────────

def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(payload: dict, ttl: int, purpose: str) -> str:
    body = dict(payload, exp=int(time.time()) + ttl, pur=purpose)
    raw = _b64e(json.dumps(body, separators=(",", ":")).encode())
    mac = hmac.new(_env("SESSION_SECRET").encode(), raw.encode(), hashlib.sha256).digest()
    return raw + "." + _b64e(mac)


def unsign(token: str, purpose: str):
    if not token or not _env("SESSION_SECRET") or token.count(".") != 1:
        return None
    raw, mac = token.split(".")
    want = hmac.new(_env("SESSION_SECRET").encode(), raw.encode(), hashlib.sha256).digest()
    try:
        if not hmac.compare_digest(_b64d(mac), want):
            return None
        body = json.loads(_b64d(raw))
    except Exception:
        return None
    if not isinstance(body, dict) or body.get("pur") != purpose or int(body.get("exp", 0)) < time.time():
        return None
    return body


# ─── kontrola relace ──────────────────────────────────────────────────

def session_email(request: Request):
    """E-mail přihlášeného admina, nebo None. Vždy znovu proti ADMIN_EMAILS."""
    if not configured():
        return None
    body = unsign(request.cookies.get(SESSION_COOKIE, ""), "session")
    email = (body or {}).get("email", "")
    return email if email and email.lower() in allowed_emails() else None


def is_admin(request: Request) -> bool:
    return session_email(request) is not None


def admin_check(request: Request, p: str = "") -> bool:
    """Závislost pro admin routy. Nenastavené přihlášení nebo cizí cookie = 403. Parametr p se ignoruje."""
    if not configured():
        raise HTTPException(403, LOCKED_MSG)
    if not is_admin(request):
        raise HTTPException(403, DENIED_MSG)
    return True


def denied_page(request: Request):
    """Pro HTML stránku adminu: None když je přihlášen, jinak 403 stránka s odkazem na přihlášení."""
    if is_admin(request):
        return None
    if not configured():
        return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>403</title><p>{LOCKED_MSG}</p>", 403,
                            headers={"Cache-Control": "no-store"})
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>Přihlášení</title><body style='font-family:sans-serif;background:#0a0a0a;color:#e8e8e8;padding:48px'>"
        f"<p>{DENIED_MSG}</p><p><a style='color:#fdc300' href='{_base()}/auth/google/login'>Přihlásit přes Google</a></p>",
        403, headers={"Cache-Control": "no-store"})


# ─── Google: HTTP (v testech se nahrazuje) ────────────────────────────

def _http_post_form(url: str, data: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def _http_get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


_jwks = {"keys": {}, "ts": 0.0}


def _jwk_for(kid: str):
    now = time.time()
    if kid not in _jwks["keys"] and now - _jwks["ts"] > 60:  # neznámý kid: jedno přenačtení za minutu
        data = _http_get_json(JWKS_URL)
        _jwks["keys"] = {k["kid"]: k for k in data.get("keys", []) if k.get("kty") == "RSA"}
        _jwks["ts"] = now
    return _jwks["keys"].get(kid)


# SHA-256 DigestInfo prefix pro RSASSA-PKCS1-v1_5
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _rsa_verify_rs256(signing_input: bytes, sig: bytes, jwk: dict) -> bool:
    n = int.from_bytes(_b64d(jwk["n"]), "big")
    e = int.from_bytes(_b64d(jwk["e"]), "big")
    k = (n.bit_length() + 7) // 8
    if len(sig) != k or k < 128:
        return False
    m = pow(int.from_bytes(sig, "big"), e, n)
    em = m.to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(signing_input).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


class TokenError(Exception):
    pass


def verify_id_token(token: str, nonce: str) -> dict:
    """Ověří podpis (JWKS), iss, aud, exp, nonce a email_verified. Vrací claims, jinak TokenError."""
    try:
        h64, p64, s64 = token.split(".")
        header = json.loads(_b64d(h64))
        claims = json.loads(_b64d(p64))
        sig = _b64d(s64)
    except Exception:
        raise TokenError("malformed")
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise TokenError("alg")
    try:
        jwk = _jwk_for(header["kid"])
    except Exception:
        raise TokenError("jwks")
    if not jwk or not _rsa_verify_rs256(f"{h64}.{p64}".encode(), sig, jwk):
        raise TokenError("signature")
    if claims.get("iss") not in ISSUERS:
        raise TokenError("iss")
    aud = claims.get("aud")
    cid = _env("GOOGLE_CLIENT_ID")
    if not cid or not (aud == cid or (isinstance(aud, list) and cid in aud and claims.get("azp") == cid)):
        raise TokenError("aud")
    try:
        if float(claims.get("exp", 0)) < time.time() - 30:
            raise TokenError("exp")
    except (TypeError, ValueError):
        raise TokenError("exp")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise TokenError("nonce")
    if claims.get("email_verified") not in (True, "true"):
        raise TokenError("email_verified")
    if not isinstance(claims.get("email"), str) or not claims.get("sub"):
        raise TokenError("claims")
    return claims


# ─── routy ────────────────────────────────────────────────────────────

def _base() -> str:
    b = _env("GAUTH_BASE_PATH").strip("/")
    return "/" + b if b else ""


def _redirect_uri(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host", request.headers.get("host", "")).split(",")[0].strip()
    return f"{proto}://{host}{_base()}/auth/google/callback"


def _safe_next(v: str) -> str:
    return v if v.startswith("/") and not v.startswith("//") and "\\" not in v and "\n" not in v else "/admin"


def _set_cookie(resp, name, value, max_age, path="/"):
    resp.set_cookie(name, value, max_age=max_age, path=path, httponly=True, secure=True, samesite="lax")


@router.get("/auth/google/login")
def login(request: Request, next: str = "/admin"):
    if not configured():
        raise HTTPException(403, LOCKED_MSG)
    state, nonce, verifier = (secrets.token_urlsafe(24) for _ in range(3))
    challenge = _b64e(hashlib.sha256(verifier.encode()).digest())
    qs = urllib.parse.urlencode({
        "client_id": _env("GOOGLE_CLIENT_ID"), "redirect_uri": _redirect_uri(request), "response_type": "code",
        "scope": "openid email", "state": state, "nonce": nonce, "code_challenge": challenge,
        "code_challenge_method": "S256", "prompt": "select_account",
    })
    resp = RedirectResponse(f"{AUTH_URL}?{qs}", status_code=302)
    _set_cookie(resp, OAUTH_COOKIE, sign({"s": state, "n": nonce, "v": verifier, "next": _safe_next(next)},
                                         OAUTH_TTL, "oauth"), OAUTH_TTL, "/")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/auth/google/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if not configured():
        raise HTTPException(403, LOCKED_MSG)
    ck = unsign(request.cookies.get(OAUTH_COOKIE, ""), "oauth")
    if error or not ck or not code or not state or not hmac.compare_digest(str(ck.get("s", "")), state):
        raise HTTPException(403, "Přihlášení se nepodařilo, zkuste to znovu.")
    try:
        tok = _http_post_form(TOKEN_URL, {
            "code": code, "client_id": _env("GOOGLE_CLIENT_ID"), "client_secret": _env("GOOGLE_CLIENT_SECRET"),
            "redirect_uri": _redirect_uri(request), "grant_type": "authorization_code", "code_verifier": ck["v"],
        })
        claims = verify_id_token(tok.get("id_token", ""), ck["n"])
    except (TokenError, Exception):
        raise HTTPException(403, "Přihlášení se nepodařilo, zkuste to znovu.")
    email = claims["email"].strip().lower()
    if email not in allowed_emails():
        raise HTTPException(403, DENIED_MSG)
    resp = RedirectResponse(_base() + _safe_next(ck.get("next", "/admin")), status_code=302)
    _set_cookie(resp, SESSION_COOKIE, sign({"email": email}, SESSION_TTL, "session"), SESSION_TTL)
    resp.delete_cookie(OAUTH_COOKIE, path="/")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/auth/logout")
def logout():
    resp = RedirectResponse(_base() + "/", status_code=302)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


# ─── celý web za přihlášením (jen pro interní nástroje, např. Eva) ────

async def login_gate(request: Request, call_next):
    """Middleware: vše kromě /health a /auth/* vyžaduje přihlášeného admina. Nenastaveno = 403 (zamčeno)."""
    from fastapi.responses import JSONResponse
    path = request.url.path
    if path == "/health" or path.startswith("/auth/") or is_admin(request):
        return await call_next(request)
    if not configured():
        return JSONResponse({"detail": LOCKED_MSG}, status_code=403)
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(f"{_base()}/auth/google/login?next=" + urllib.parse.quote(path), status_code=302)
    return JSONResponse({"detail": DENIED_MSG}, status_code=403)
