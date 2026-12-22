"""Opening Terminan from other PCs of the network, behind an access token.

By default Terminan listens on 127.0.0.1 only. To use it from any PC of the
cluster, start it with::

    TERMINAN_HOST=0.0.0.0  TERMINAN_ACCESS_TOKEN=<at least 24 characters>

(or put the token on the first line of ``~/.terminan/access-token``).

Then every request that does not come from this PC to a loopback name needs the
token: a browser signs in once at ``/login`` (an HttpOnly, SameSite=Strict
cookie holding a digest of the token), a script sends
``Authorization: Bearer <token>``. Without the cookie a DNS-rebinding page has
no way in. Operator control (``/api/control/*``) stays loopback-only: it is
used on the Terminan PC itself.
"""
import hashlib
import hmac
import ipaddress
import os

MIN_TOKEN = 24
COOKIE = "terminan_access"
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]", "::1")


def token_file():
    return os.path.join(os.path.expanduser("~"), ".terminan", "access-token")


def token():
    """``TERMINAN_ACCESS_TOKEN``, else the first line of ``~/.terminan/access-token``
    (handy for a Terminan started over SSH, where no profile is loaded)."""
    value = os.environ.get("TERMINAN_ACCESS_TOKEN", "")
    if not value and "TERMINAN_ACCESS_TOKEN" not in os.environ:
        try:
            with open(token_file(), encoding="utf-8") as f:
                value = f.readline().strip()
        except (OSError, UnicodeError):
            value = ""
    return value if len(value) >= MIN_TOKEN and value.isprintable() and " " not in value else None


def remote_enabled():
    return token() is not None


def cookie_value(secret):
    return hashlib.sha256(("terminan-access:" + secret).encode()).hexdigest()


def _loopback_client(address):
    try:
        return ipaddress.ip_address(str(address).split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def loopback_host(host):
    name, _, port = (host or "").rpartition(":")
    return name in _LOOPBACK_NAMES and port.isdigit() and 0 < int(port) < 65536


def local_request(headers, client_address):
    """Same PC, loopback name: the pre-existing trust boundary."""
    return _loopback_client(client_address) and loopback_host(headers.get("Host", ""))


def _cookies(headers):
    out = {}
    for part in (headers.get("Cookie") or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep:
            out[name] = value
    return out


def token_ok(headers):
    secret = token()
    if secret is None:
        return False
    auth = headers.get("Authorization") or ""
    if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), secret.encode()):
        return True
    got = _cookies(headers).get(COOKIE, "")
    return hmac.compare_digest(got.encode(), cookie_value(secret).encode())


def allowed(headers, client_address):
    return local_request(headers, client_address) or token_ok(headers)


def login_cookie():
    return (f"{COOKIE}={cookie_value(token())}; HttpOnly; SameSite=Strict; Path=/; "
            "Max-Age=2592000")


LOGIN_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Terminan · вход</title>
<style>body{background:#0c121b;color:#dbe6f1;font:16px system-ui;display:grid;place-items:center;height:100vh;margin:0}
form{background:#142030;padding:24px;border-radius:8px}input,button{font:inherit;padding:8px;margin-top:8px;width:100%%}</style>
<form method="post" action="/login"><h1>Terminan</h1><p>Токен доступа (TERMINAN_ACCESS_TOKEN)</p>
<input type="password" name="token" autocomplete="current-password" autofocus required>
<button>Войти</button>%s</form></html>"""
