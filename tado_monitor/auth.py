"""tado OAuth2 device code flow and token storage.

See https://help.tado.com/en/articles/8565472-how-do-i-authenticate-to-access-the-rest-api
Refresh tokens rotate: each refresh revokes the previous token, so the new
one is persisted immediately.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
from pathlib import Path
from typing import Callable

from .httpclient import request

logger = logging.getLogger(__name__)

CLIENT_ID = "1bb50063-6b0c-4d11-bd99-387f4a91cc46"
DEVICE_AUTHORIZE_URL = "https://login.tado.com/oauth2/device_authorize"
TOKEN_URL = "https://login.tado.com/oauth2/token"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
# Refresh slightly before expiry to avoid using a token that dies mid-request.
EXPIRY_MARGIN_SECONDS = 60


class AuthError(Exception):
    pass


class NotAuthenticated(AuthError):
    pass


class TadoAuth:
    def __init__(self, token_path: Path):
        self._path = token_path
        self._lock = threading.RLock()
        self._tokens: dict = self._load()
        self._pending: dict | None = None
        self._login_done = threading.Event()
        self._listeners: list[Callable[[], None]] = []

    # ----- public API -------------------------------------------------------

    @property
    def authenticated(self) -> bool:
        return bool(self._tokens.get("refresh_token"))

    def add_login_listener(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    def status(self) -> dict:
        with self._lock:
            if self.authenticated:
                return {"state": "authenticated"}
            pending = self._pending
            if pending and pending["expires_at"] > time.time():
                return {
                    "state": "pending",
                    "verification_url": pending["verification_url"],
                    "user_code": pending["user_code"],
                    "expires_at": pending["expires_at"],
                }
            return {"state": "unauthenticated"}

    def access_token(self) -> str:
        with self._lock:
            if not self.authenticated:
                raise NotAuthenticated("Not logged in to tado")
            if self._tokens.get("access_token") and self._tokens.get("expires_at", 0) - EXPIRY_MARGIN_SECONDS > time.time():
                return self._tokens["access_token"]
            self._refresh()
            return self._tokens["access_token"]

    def invalidate_access_token(self) -> None:
        with self._lock:
            self._tokens["expires_at"] = 0

    def start_login(self) -> dict:
        """Start a device code flow (or return the one in progress) and poll for it in the background."""
        with self._lock:
            current = self.status()
            if current["state"] != "unauthenticated":
                return current
            resp = request("POST", DEVICE_AUTHORIZE_URL, params={"client_id": CLIENT_ID, "scope": "offline_access"})
            if resp.status != 200 or not isinstance(resp.body, dict):
                raise AuthError(f"Device authorization failed: HTTP {resp.status} {resp.body}")
            body = resp.body
            pending = {
                "device_code": body["device_code"],
                "user_code": body.get("user_code", ""),
                "verification_url": body.get("verification_uri_complete") or body["verification_uri"],
                "expires_at": time.time() + int(body.get("expires_in", 300)),
                "interval": int(body.get("interval", 5)),
            }
            self._pending = pending
            self._login_done.clear()
        threading.Thread(target=self._poll_login, args=(pending,), name="tado-login", daemon=True).start()
        return self.status()

    def wait_for_login(self, timeout: float) -> bool:
        self._login_done.wait(timeout)
        return self.authenticated

    def logout(self) -> None:
        with self._lock:
            self._tokens = {}
            self._save()

    # ----- internals --------------------------------------------------------

    def _poll_login(self, pending: dict) -> None:
        interval = pending["interval"]
        params = {"client_id": CLIENT_ID, "device_code": pending["device_code"], "grant_type": DEVICE_GRANT}
        while time.time() < pending["expires_at"]:
            time.sleep(interval)
            try:
                resp = request("POST", TOKEN_URL, params=params)
            except (urllib.error.URLError, TimeoutError) as exc:
                logger.warning("Login polling network error: %s", exc)
                continue
            if resp.status == 200 and isinstance(resp.body, dict):
                with self._lock:
                    self._store(resp.body)
                    self._pending = None
                logger.info("Logged in to tado")
                self._login_done.set()
                for callback in self._listeners:
                    callback()
                return
            error = resp.body.get("error") if isinstance(resp.body, dict) else None
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            logger.warning("Login failed: HTTP %s %s", resp.status, resp.body)
            break
        with self._lock:
            if self._pending is pending:
                self._pending = None
        self._login_done.set()

    def _refresh(self) -> None:
        resp = request(
            "POST",
            TOKEN_URL,
            params={"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": self._tokens["refresh_token"]},
        )
        if resp.status == 200 and isinstance(resp.body, dict):
            self._store(resp.body)
            return
        error = resp.body.get("error") if isinstance(resp.body, dict) else None
        if resp.status in (400, 401) and error in ("invalid_grant", "invalid_token", None):
            logger.warning("Refresh token rejected (%s); a new login is required", error)
            self._tokens = {}
            self._save()
            raise NotAuthenticated("tado session expired, please log in again")
        raise AuthError(f"Token refresh failed: HTTP {resp.status} {resp.body}")

    def _store(self, body: dict) -> None:
        self._tokens = {
            "access_token": body["access_token"],
            # Rotation: always keep the newest refresh token.
            "refresh_token": body.get("refresh_token", self._tokens.get("refresh_token")),
            "expires_at": time.time() + int(body.get("expires_in", 600)),
        }
        self._save()

    def _load(self) -> dict:
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError:
            logger.warning("Ignoring unreadable token file %s", self._path)
            return {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._tokens), encoding="utf-8")
        os.replace(tmp, self._path)
