"""Sign in with Google (OpenID Connect), used when GOOGLE_LOGIN=true.

The browser goes to Google's sign-in page and comes back to /auth/google/callback with a
one-time code. The server swaps the code for an ID token straight from Google over HTTPS
(with the client secret), so the token's contents can be trusted without checking its
signature; the audience, issuer, expiry and nonce are still checked.

Google endpoints used:
  GET  https://accounts.google.com/o/oauth2/v2/auth   (the sign-in page)
  POST https://oauth2.googleapis.com/token             (code -> ID token)
"""
from __future__ import annotations

import time
import urllib.parse

import jwt

from .config import Settings
from .gchat import _err, _http

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("accounts.google.com", "https://accounts.google.com")


class LoginError(Exception):
    """Sign-in failed; the message is shown to the person."""


def auth_url(settings: Settings, redirect_uri: str, state: str, nonce: str, extra: bool = False) -> str:
    """extra: accounts were added on the Access page, so don't limit Google's picker to one domain."""
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "prompt": "select_account",
    }
    domains = [a[1:] for a in settings.google_login_allowed if a.startswith("@")]
    if len(domains) == 1 and len(settings.google_login_allowed) == 1 and not extra:
        params["hd"] = domains[0]  # only offer accounts from that Workspace
    return AUTH_URL + "?" + urllib.parse.urlencode(params)


def _post_token(settings: Settings, code: str, redirect_uri: str):
    body = urllib.parse.urlencode({
        "code": code, "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"}).encode()
    return _http("POST", TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"})


def finish(settings: Settings, code: str, redirect_uri: str, nonce: str, extra=()) -> dict:
    """Blocking; run in a thread. Returns {"email", "name", "hd"} for an allowed account.
    extra: emails added on the Access page."""
    try:
        status, payload = _post_token(settings, code, redirect_uri)
    except ConnectionError as e:
        raise LoginError(f"Couldn't reach Google ({e}). Please try again.")
    if status != 200 or not isinstance(payload, dict) or "id_token" not in payload:
        raise LoginError(f"Google didn't complete the sign-in ({_err(status, payload)}).")
    try:
        claims = jwt.decode(payload["id_token"], options={"verify_signature": False})
    except jwt.PyJWTError:
        raise LoginError("Google sent back a sign-in we couldn't read. Please try again.")
    if (claims.get("aud") != settings.google_client_id or claims.get("iss") not in ISSUERS
            or float(claims.get("exp", 0)) < time.time() or claims.get("nonce") != nonce):
        raise LoginError("That sign-in wasn't valid. Please try again.")
    email = str(claims.get("email", "")).lower()
    if not email or claims.get("email_verified") not in (True, "true"):
        raise LoginError("Your Google account's email address isn't verified.")
    if not allowed(settings, email, claims.get("hd"), extra):
        raise LoginError(f"{email} isn't allowed to see this board. Sign in with your work account, "
                         "or ask an admin to add you.")
    return {"email": email, "name": claims.get("name") or email, "hd": str(claims.get("hd") or "").lower()}


def allowed(settings: Settings, email: str, hd: str | None, extra=()) -> bool:
    """Exact emails match as listed. @domain entries need a Google Workspace account in that
    domain (the hd claim), so a personal Google account using a work address doesn't count.
    extra: more exact emails (from the Access page)."""
    email = email.lower()
    hd = (hd or "").lower()
    if email in {e.lower() for e in extra}:
        return True
    for entry in settings.google_login_allowed:
        if entry.startswith("@"):
            if hd == entry[1:] and email.endswith(entry):
                return True
        elif email == entry:
            return True
    return False
