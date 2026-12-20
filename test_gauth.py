"""Přihlášení do adminu přes Google: zamčeno bez konfigurace, falešná cookie, allowlist, kontrola id_tokenu s lokálním JWKS.
Pouštět: python3 -m pytest test_gauth.py"""
import base64
import hashlib
import json
import os
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

os.environ.setdefault("ANTHROPIC_API_KEY", "")
import gauth  # noqa: E402
from fastapi import Depends, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

CID = "cid.apps.googleusercontent.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
NUMS = KEY.public_key().public_numbers()


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwk(kid="k1"):
    return {"kty": "RSA", "kid": kid, "n": b64(NUMS.n.to_bytes(256, "big")), "e": b64(NUMS.e.to_bytes(3, "big"))}


def make_token(nonce="N", **over):
    claims = {"iss": "https://accounts.google.com", "aud": CID, "exp": int(time.time()) + 600, "nonce": nonce,
              "email": "admin-a@example.test", "email_verified": True, "sub": "1"}
    claims.update(over)
    h, p = b64(json.dumps({"alg": "RS256", "kid": "k1"}).encode()), b64(json.dumps(claims).encode())
    sig = KEY.sign(f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{h}.{p}.{b64(sig)}"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", CID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setenv("SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("ADMIN_EMAILS", "Admin-A@Example.TEST, admin-b@example.test")
    monkeypatch.setattr(gauth, "_http_get_json", lambda url: {"keys": [jwk()]})
    gauth._jwks.update(keys={}, ts=0.0)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(gauth.router)

    @app.get("/secret")
    def secret(_=Depends(gauth.admin_check)):
        return {"ok": True}

    return TestClient(app, base_url="https://testserver")


def cookie(email, ttl=3600):
    return {gauth.SESSION_COOKIE: gauth.sign({"email": email}, ttl, "session")}


def test_unconfigured_is_locked(client, monkeypatch):
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "SESSION_SECRET", "ADMIN_EMAILS"):
        monkeypatch.delenv(k, raising=False)
    assert client.get("/secret").status_code == 403
    assert client.get("/auth/google/login", follow_redirects=False).status_code == 403


def test_missing_secret_is_locked_even_with_default_admins(client, env, monkeypatch):
    c = cookie("admin-a@example.test")
    monkeypatch.delenv("SESSION_SECRET")
    assert client.get("/secret", cookies=c).status_code == 403


def test_missing_and_forged_cookie(client, env):
    assert client.get("/secret").status_code == 403
    assert client.get("/secret", cookies={gauth.SESSION_COOKIE: "abc.def"}).status_code == 403
    good = gauth.sign({"email": "admin-a@example.test"}, 3600, "session")
    raw, mac = good.split(".")
    forged = b64(json.dumps({"email": "evil@x.cz", "exp": int(time.time()) + 999, "pur": "session"}).encode()) + "." + mac
    assert client.get("/secret", cookies={gauth.SESSION_COOKIE: forged}).status_code == 403
    assert client.get("/secret", cookies=cookie("admin-a@example.test", ttl=-5)).status_code == 403
    oauth = {gauth.SESSION_COOKIE: gauth.sign({"email": "admin-a@example.test"}, 3600, "oauth")}
    assert client.get("/secret", cookies=oauth).status_code == 403


def test_allowlist(client, env):
    assert client.get("/secret", cookies=cookie("x@example.test")).status_code == 403
    assert client.get("/secret", cookies=cookie("admin-a@example.test")).status_code == 200
    assert client.get("/secret", cookies=cookie("admin-b@example.test")).status_code == 200


def test_default_admins_when_env_unset(env, monkeypatch):
    monkeypatch.delenv("ADMIN_EMAILS")
    assert gauth.allowed_emails() == frozenset(e.lower() for e in gauth.DEFAULT_ADMIN_EMAILS)
    assert gauth.configured() == bool(gauth.DEFAULT_ADMIN_EMAILS)  # bez výchozích účtů a bez env je admin zamčený


@pytest.mark.parametrize("over", [
    {"aud": "other"}, {"iss": "https://evil.example"}, {"exp": int(time.time()) - 3600},
    {"nonce": "WRONG"}, {"email_verified": False},
])
def test_id_token_claims_rejected(env, over):
    with pytest.raises(gauth.TokenError):
        gauth.verify_id_token(make_token(**over), "N")


def test_id_token_bad_signature_and_alg(env):
    t = make_token()
    h, p, s = t.split(".")
    tampered = b64(json.dumps({"iss": "https://accounts.google.com", "aud": CID, "exp": int(time.time()) + 600,
                               "nonce": "N", "email": "evil@x.cz", "email_verified": True, "sub": "1"}).encode())
    with pytest.raises(gauth.TokenError):
        gauth.verify_id_token(f"{h}.{tampered}.{s}", "N")
    none = b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
    with pytest.raises(gauth.TokenError):
        gauth.verify_id_token(f"{none}.{p}.", "N")
    assert gauth.verify_id_token(t, "N")["email"] == "admin-a@example.test"


def full_login(client, monkeypatch, token_email, nonce_override=None):
    r = client.get("/auth/google/login?next=/admin", follow_redirects=False)
    assert r.status_code == 302 and "code_challenge_method=S256" in r.headers["location"]
    ck = gauth.unsign(r.cookies.get(gauth.OAUTH_COOKIE), "oauth")
    monkeypatch.setattr(gauth, "_http_post_form", lambda url, data: {
        "id_token": make_token(nonce=nonce_override or ck["n"], email=token_email)})
    return client.get(f"/auth/google/callback?code=c&state={ck['s']}", follow_redirects=False), ck


def test_callback_flow(client, env, monkeypatch):
    r, _ = full_login(client, monkeypatch, "admin-b@example.test")
    assert r.status_code == 302 and r.headers["location"] == "/admin"
    assert "wr_admin" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
    assert client.get("/secret").status_code == 200  # cookie jar drží relaci
    client.get("/auth/logout")
    client.cookies.clear()
    assert client.get("/secret").status_code == 403


def test_callback_rejects_stranger_and_bad_state(client, env, monkeypatch):
    r, _ = full_login(client, monkeypatch, "stranger@gmail.com")
    assert r.status_code == 403 and "wr_admin" not in r.headers.get("set-cookie", "")
    r, _ = full_login(client, monkeypatch, "admin-b@example.test", nonce_override="OTHER")
    assert r.status_code == 403
    client.get("/auth/google/login", follow_redirects=False)
    assert client.get("/auth/google/callback?code=c&state=bad", follow_redirects=False).status_code == 403


def test_next_is_local_only():
    assert gauth._safe_next("//evil.com") == "/admin"
    assert gauth._safe_next("https://evil.com") == "/admin"
    assert gauth._safe_next("/admin") == "/admin"


def test_server_admin_routes_locked(monkeypatch):
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "SESSION_SECRET", "ADMIN_EMAILS"):
        monkeypatch.delenv(k, raising=False)
    import server
    c = TestClient(server.app, base_url="https://testserver")
    paths = {getattr(r, "path", "") for r in server.app.routes}
    for m, u in [("get", "/admin"), ("get", "/admin/api"), ("post", "/kb/refresh"), ("post", "/kb/sync")]:
        if u in paths:
            assert getattr(c, m)(u).status_code == 403, u
    assert "/admin" in paths
    assert c.get("/health").status_code == 200
    assert c.get("/").status_code == 200


def test_login_gate_and_base_path(env, monkeypatch):
    from fastapi.responses import PlainTextResponse
    app = FastAPI()
    app.include_router(gauth.router)
    app.middleware("http")(gauth.login_gate)

    @app.get("/")
    def home():
        return PlainTextResponse("chat")

    @app.get("/health")
    def health():
        return PlainTextResponse("ok")

    c = TestClient(app, base_url="https://testserver")
    assert c.get("/health").status_code == 200
    assert c.get("/", follow_redirects=False).status_code == 403
    r = c.get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 302 and "/auth/google/login" in r.headers["location"]
    c.cookies.set(gauth.SESSION_COOKIE, gauth.sign({"email": "admin-a@example.test"}, 3600, "session"))
    assert c.get("/").status_code == 200
    c.cookies.clear()
    c.cookies.set(gauth.SESSION_COOKIE, gauth.sign({"email": "x@example.test"}, 3600, "session"))
    assert c.get("/").status_code == 403
    monkeypatch.setenv("GAUTH_BASE_PATH", "/chat/")
    r = TestClient(app, base_url="https://testserver").get("/auth/google/login", follow_redirects=False)
    assert "%2Fchat%2Fauth%2Fgoogle%2Fcallback" in r.headers["location"]
