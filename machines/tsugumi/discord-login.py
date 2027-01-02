"""Login with Discord for one site, for Caddy's forward_auth (see discord-login.nix).

The session is a signed cookie, so nothing is stored about who logged in. The list of
accounts is checked on every request: removing one ends its access at the next restart.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

SESSION = "__Host-discord-session"
LOGIN = "__Host-discord-login"
COOKIE = {"path": "/", "secure": True, "httponly": True, "samesite": "Lax"}
logger = logging.getLogger("discord-login")


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def page(status, text):
    """A short answer in the family's language, with a way on."""
    return web.Response(
        status=status,
        content_type="text/html",
        text='<!doctype html><html lang="no"><meta name="viewport" content="width=device-width">'
        f"<title>Dadboard</title><p>{text}</p>",
    )


EXCHANGES_PER_MINUTE = 10  # a finished login can be replayed, and each one asks Discord
RETRY = ' <a href="/auth/login">Prøv igjen</a>'


class Login:
    def __init__(self, config, secret, key, http):
        self.config, self.secret, self.key, self.http = config, secret, key, http
        self.origin = config["origin"]
        self.redirect = self.origin + "/auth/callback"
        self.exchanges = []

    def sign(self, payload):
        return b64(hmac.digest(self.key, b"session:" + payload.encode(), "sha256"))

    def make_session(self, user, name, now):
        payload = b64(json.dumps([user, name, int(now) + self.config["sessionSeconds"]]).encode())
        return payload + "." + self.sign(payload)

    def name(self, cookie, now):
        """The name to pass on for a valid cookie of an account on the list, or None."""
        payload, _, signature = cookie.partition(".")
        if not hmac.compare_digest(signature.encode(), self.sign(payload).encode()):
            return None
        user, name, expiry = json.loads(b64decode(payload))
        return name if expiry > now and user in self.config["users"] else None

    async def verify(self, request):
        name = self.name(request.cookies.get(SESSION, ""), time.time())
        method = request.headers.get("X-Forwarded-Method", "")
        uri = request.headers.get("X-Forwarded-Uri", "")
        if name is None:
            if method in ("GET", "HEAD") and not uri.startswith("/api/"):
                raise web.HTTPFound("/auth/login")
            return web.Response(status=401, text="Logg inn på nytt: last siden på nytt.")
        # SameSite lets other *.brage.info sites send requests with the cookie.
        if method not in ("GET", "HEAD") and request.headers.get("Origin", self.origin) != self.origin:
            return web.Response(status=403, text="Wrong origin.")
        return web.Response(headers={"Remote-User": name})

    async def login(self, request):
        # Only this browser can finish the login: the state and PKCE's verifier both come from its cookie.
        browser = secrets.token_urlsafe(32)
        response = web.HTTPFound(
            self.config["authorizeUrl"]
            + "?"
            + urlencode(
                {
                    "client_id": self.config["clientId"],
                    "response_type": "code",
                    "redirect_uri": self.redirect,
                    "scope": "identify",
                    "state": self.state(browser),
                    "code_challenge": b64(hashlib.sha256(browser.encode()).digest()),
                    "code_challenge_method": "S256",
                    "prompt": "none",  # no question for those who agreed before
                }
            )
        )
        response.set_cookie(LOGIN, browser, max_age=600, **COOKIE)
        return response

    def state(self, browser):
        return b64(hmac.digest(self.key, b"state:" + browser.encode(), "sha256"))

    async def callback(self, request):
        browser = request.cookies.get(LOGIN, "")
        state = request.query.get("state", "")
        if not browser or not hmac.compare_digest(state.encode(), self.state(browser).encode()):
            return page(403, "Innloggingen er utløpt." + RETRY)
        if "code" not in request.query:
            return page(403, "Innloggingen ble avbrutt." + RETRY)
        now = time.monotonic()
        self.exchanges = [t for t in self.exchanges if t > now - 60]
        if len(self.exchanges) >= EXCHANGES_PER_MINUTE:
            return page(429, "For mange innlogginger akkurat nå. Vent et minutt." + RETRY)
        self.exchanges.append(now)
        try:
            user, name = await self.identify(request.query["code"], browser)
        except (aiohttp.ClientError, TimeoutError, KeyError, ValueError, TypeError) as error:
            logger.warning("Discord login failed: %s %s", type(error).__name__, getattr(error, "status", ""))
            return page(502, "Fikk ikke svar fra Discord." + RETRY)
        if user not in self.config["users"]:
            logger.warning("refused Discord account %s", user)
            response = page(403, f"Discord-kontoen din har ikke tilgang ennå. Send dette nummeret til Svein: {user}." + RETRY)
        else:
            logger.info("login by Discord account %s", user)
            response = web.HTTPFound("/")
            response.set_cookie(
                SESSION,
                self.make_session(user, name, time.time()),
                max_age=self.config["sessionSeconds"],
                **COOKIE,
            )
        response.del_cookie(LOGIN, **COOKIE)
        return response

    async def identify(self, code, verifier):
        """(ID, name) of the account; the token is used once and dropped."""
        api = self.config["discordApi"]
        async with self.http.post(
            api + "/oauth2/token",
            data={
                "client_id": self.config["clientId"],
                "client_secret": self.secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect,
                "code_verifier": verifier,
            },
        ) as response:
            response.raise_for_status()
            token = (await response.json())["access_token"]
        async with self.http.get(api + "/users/@me", headers={"Authorization": "Bearer " + token}) as response:
            response.raise_for_status()
            account = await response.json()
        user = account["id"]
        if not (isinstance(user, str) and user.isascii() and user.isdigit()):
            raise ValueError("invalid Discord user")
        # The name goes in a header, which dadboard reads as ASCII.
        name = account.get("global_name") or ""
        if not (name.isascii() and name.isprintable() and name.strip()):
            name = account["username"]
        if not (name.isascii() and name.isprintable()):
            raise ValueError("invalid Discord name")
        return user, name

    async def logout(self, request):
        response = page(200, 'Du er logget ut. <a href="/auth/login">Logg inn</a>')
        response.del_cookie(SESSION, **COOKIE)
        return response


async def no_store(request, response):
    response.headers["Cache-Control"] = "no-store"


def signing_key(path):
    if not path.exists():
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(secrets.token_bytes(32))
    key = path.read_bytes()
    if len(key) != 32:
        raise SystemExit(f"{path} is damaged: delete it (everyone logs in again)")
    return key


async def application(config):
    secret = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "client-secret").read_text().strip()
    key = signing_key(Path(os.environ["STATE_DIRECTORY"]) / "key")
    http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    login = Login(config, secret, key, http)
    app = web.Application()
    app.add_routes(
        [
            web.get("/verify", login.verify),
            web.get("/auth/login", login.login),
            web.get("/auth/callback", login.callback),
            web.get("/auth/logout", login.logout),
        ]
    )
    app.on_response_prepare.append(no_store)

    async def close(app):
        await http.close()

    app.on_cleanup.append(close)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config = json.loads(Path(sys.argv[1]).read_text())
    web.run_app(application(config), sock=socket.socket(fileno=3), access_log=None, print=None)
