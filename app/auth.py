import hashlib
import hmac
import os
import secrets
import threading
import time

from . import db
from .data import now

PASSWORD = os.environ.get("APP_PASSWORD", "")
COOKIE, TTL = "ms_session", 60 * 86400
_fails, _guard = [], threading.Lock()


def python_allowed():
    return bool(PASSWORD)


def _sign(msg):
    k = db.get_setting("secret")
    if not k:
        with _guard:
            k = db.get_setting("secret") or secrets.token_hex(32)
            db.set_setting("secret", k)
    # A new password makes old sessions invalid.
    return hmac.new((k + PASSWORD).encode(), msg.encode(), hashlib.sha256).hexdigest()


def login(password):
    """Session token, or None. At most 10 wrong passwords each 5 minutes."""
    with _guard:
        _fails[:] = [t for t in _fails if time.time() - t < 300]
        if len(_fails) >= 10:
            raise PermissionError("Too many attempts. Wait 5 minutes.")
    if not hmac.compare_digest(password.encode(), PASSWORD.encode()):
        with _guard:
            _fails.append(time.time())
        return None
    exp = str(now() + TTL)
    return exp + "." + _sign(exp)


def valid_session(token):
    exp, _, sig = (token or "").partition(".")
    return exp.isdigit() and int(exp) > now() and hmac.compare_digest(sig, _sign(exp))


def _hash(k):
    return hashlib.sha256(k.encode()).hexdigest()


def new_key(name):
    k = "ms_" + secrets.token_urlsafe(24)
    db.app().execute("INSERT INTO api_keys(name,hash,created) VALUES(?,?,?)", ((name or "key")[:40], _hash(k), now()))
    return k


def valid_key(k):
    r = db.row("SELECT id,last_used FROM api_keys WHERE hash=?", _hash(k))
    if r and now() - (r["last_used"] or 0) > 60:
        db.app().execute("UPDATE api_keys SET last_used=? WHERE id=?", (now(), r["id"]))
    return bool(r)


def allowed(request):
    if not PASSWORD or valid_session(request.cookies.get(COOKIE)):
        return True
    kind, _, k = request.headers.get("authorization", "").partition(" ")
    return kind.lower() == "bearer" and valid_key(k)
