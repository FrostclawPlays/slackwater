"""Sign-in and token storage.

The password is typed into TIDAL's own page in your browser. This app receives
OAuth tokens and keeps them in your keyring (KWallet on Plasma).
"""

import functools
import json
import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests
import tidalapi

log = logging.getLogger(__name__)

SERVICE = "slackwater"
ACCOUNT = "tidal-session"
TIMEOUT = 20  # seconds


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "slackwater"


def is_redirect_url(text: str) -> bool:
    """True for the address of the "Oops" page that TIDAL lands on after sign-in."""
    try:
        parts = urlsplit(text.strip())
        return (
            parts.scheme == "https"
            and parts.netloc == "tidal.com"
            and parts.path == "/android/login/auth"
            and bool(parse_qs(parts.query).get("code"))
        )
    except ValueError:
        return False


class TokenStore:
    """Keyring first, with an owner-only file as the fallback."""

    def __init__(self, fallback: Path | None = None):
        self.fallback = fallback or config_dir() / "session.json"
        self.where = "keyring"

    def _read_keyring(self):
        try:
            import keyring

            return keyring.get_password(SERVICE, ACCOUNT)
        except Exception as exc:  # no Secret Service, locked wallet, and so on
            log.warning("Keyring unavailable: %s", exc)
            return None

    def load(self) -> dict | None:
        found = []
        raws = [self._read_keyring()]
        if self.fallback.exists():
            raws.append(self.fallback.read_text())
        for raw in raws:
            if raw:
                try:
                    found.append(json.loads(raw))
                except ValueError:
                    log.warning("Ignoring unreadable stored session")
        # Both can exist if the wallet was locked during a save: the newest wins.
        return max(found, key=lambda d: d.get("saved_at", 0), default=None)

    def save(self, data: dict):
        raw = json.dumps({**data, "saved_at": time.time()})
        try:
            import keyring

            keyring.set_password(SERVICE, ACCOUNT, raw)
        except Exception as exc:
            log.warning("Could not use the keyring (%s); saving to %s", exc, self.fallback)
            self.fallback.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.fallback, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                os.chmod(self.fallback, 0o600)
                handle.write(raw)
            self.where = "file"
        else:
            self.fallback.unlink(missing_ok=True)
            self.where = "keyring"

    def clear(self):
        try:
            import keyring

            keyring.delete_password(SERVICE, ACCOUNT)
        except Exception as exc:
            log.debug("Nothing removed from keyring: %s", exc)
        self.fallback.unlink(missing_ok=True)


class Account:
    def __init__(self, store: TokenStore | None = None):
        self.store = store or TokenStore()
        self.session = self._new_session()
        self._saved = None
        self._lock = threading.Lock()

    def _new_session(self):
        config = tidalapi.Config(quality=tidalapi.Quality.hi_res_lossless)
        session = tidalapi.Session(config)
        # tidalapi sets no timeout, so a stalled connection would hang forever.
        http = session.request_session
        http.request = functools.partial(http.request, timeout=TIMEOUT)
        # TIDAL replaces the refresh token on use: save the new one straight away.
        refresh = session.token_refresh

        def refresh_and_save(refresh_token):
            ok = refresh(refresh_token)
            if ok:
                try:
                    self.persist()
                except OSError as exc:
                    log.warning("Could not save the refreshed sign-in: %s", exc)
            return ok

        session.token_refresh = refresh_and_save
        return session

    def restore(self) -> bool:
        """Reuse stored tokens. False means "sign in again".

        Network failures raise, so that being offline never discards a sign-in.
        """
        data = self.store.load()
        if not data:
            return False
        try:
            ok = self.session.load_oauth_session(
                data["token_type"],
                data["access_token"],
                data["refresh_token"],
                data.get("expiry_time"),
                is_pkce=True,
            )
        except (KeyError, tidalapi.exceptions.AuthenticationError) as exc:
            log.warning("Stored sign-in no longer works: %s", exc)
            return False
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 401:
                return False
            raise
        if ok:
            self.persist()
        return ok

    def login_url(self) -> str:
        return self.session.pkce_login_url()

    def finish_login(self, redirect_url: str):
        redirect_url = redirect_url.strip()
        if not is_redirect_url(redirect_url):
            raise ValueError(
                "That is not the address TIDAL sent you to. It starts with "
                "https://tidal.com/android/login/auth?code="
            )
        token = self.session.pkce_get_auth_token(redirect_url)
        self.session.process_auth_token(token, is_pkce_token=True)
        self.persist()

    def persist(self):
        """Save tokens if they changed. TIDAL can rotate them on any refresh."""
        with self._lock:
            session = self.session
            if not session.access_token or not session.refresh_token:
                return
            current = (session.access_token, session.refresh_token)
            if current == self._saved:
                return
            expiry = session.expiry_time
            self.store.save(
                {
                    "token_type": session.token_type,
                    "access_token": session.access_token,
                    "refresh_token": session.refresh_token,
                    "expiry_time": expiry.isoformat() if expiry else None,
                }
            )
            self._saved = current

    def logout(self):
        with self._lock:
            self.store.clear()
            self.session = self._new_session()
            self._saved = None
