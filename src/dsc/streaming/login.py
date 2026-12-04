"""Browser login continuity through opaque cookies and protected OAuth refresh tokens."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, Field, SecretStr, ValidationError

from dsc.shared.observability import emit_event, log_methods
from dsc.streaming.config import GatewaySettings

LOGIN_SECONDS = 7 * 24 * 60 * 60


class AuthorizationCode(BaseModel):
    code: str = Field(min_length=1, max_length=2048)
    verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")


class OAuthTokens(BaseModel):
    access_token: SecretStr = Field(min_length=1, max_length=32768)
    refresh_token: SecretStr | None = Field(default=None, min_length=1, max_length=32768)
    token_type: str
    expires_in: int = Field(gt=0, le=86400)

    def browser_payload(self, session_seconds: int) -> dict:
        return {
            "access_token": self.access_token.get_secret_value(),
            "token_type": self.token_type,
            "expires_in": min(self.expires_in, session_seconds),
            "renewable": self.expires_in < session_seconds,
        }


def session_key(directory: Path) -> Fernet:
    path = directory / "browser-login.key"
    if not path.exists():
        fd, name = tempfile.mkstemp(prefix=".browser-login-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(name, path)
            except FileExistsError:
                pass
            else:
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            Path(name).unlink(missing_ok=True)
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError("login key must be private")
    return Fernet(path.read_bytes())


@log_methods(level=logging.DEBUG)
class BrowserLogin:
    def __init__(
        self,
        settings: GatewaySettings,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.secure = settings.browser_origin.startswith("https://")
        self.cookie = "__Host-dsc-live" if self.secure else "dsc-live-test"
        self.origin = settings.browser_origin.rstrip("/")
        self.oauth = settings.oauth_origin.rstrip("/") + "/oauth2/"
        self.cipher = session_key(settings.state_dir)
        self.path = settings.state_dir / "browser-login.sqlite"
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        if self.path.stat().st_mode & 0o077:
            raise PermissionError("login database must be private")
        with self.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS logins "
                "(id_hash TEXT PRIMARY KEY, refresh BLOB NOT NULL, expires_at INTEGER NOT NULL)"
            )
        self.http = httpx.Client(
            timeout=settings.request_timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def identity(cookie: str) -> str | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie):
            return None
        return hashlib.sha256(cookie.encode()).hexdigest()

    def token(self, fields: dict[str, str]) -> OAuthTokens:
        try:
            response = self.http.post(
                self.oauth + "token", data={"client_id": self.settings.staff_client_id, **fields}
            )
        except httpx.RequestError:
            raise HTTPException(503, "로그인 서버에 연결할 수 없습니다") from None
        if response.status_code in {400, 401}:
            raise HTTPException(401, "로그인 확인에 실패했습니다")
        if response.status_code != 200:
            raise HTTPException(503, "로그인 서버에 연결할 수 없습니다")
        try:
            tokens = OAuthTokens.model_validate_json(response.content)
            if tokens.token_type.lower() != "bearer":
                raise ValueError("unexpected token type")
        except (ValidationError, ValueError):
            raise HTTPException(503, "로그인 서버 응답을 확인할 수 없습니다") from None
        return tokens

    def exchange(self, body: AuthorizationCode) -> tuple[str, OAuthTokens]:
        tokens = self.token(
            {
                "grant_type": "authorization_code",
                "code": body.code,
                "code_verifier": body.verifier,
                "redirect_uri": self.origin + "/",
            }
        )
        if not tokens.refresh_token:
            raise HTTPException(503, "로그인 유지 정보를 받을 수 없습니다")
        cookie = secrets.token_urlsafe(32)
        now = int(self.clock())
        encrypted = self.cipher.encrypt(tokens.refresh_token.get_secret_value().encode())
        with self.transaction() as db:
            db.execute("DELETE FROM logins WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO logins VALUES (?, ?, ?)",
                (self.identity(cookie), encrypted, now + LOGIN_SECONDS),
            )
        return cookie, tokens

    def refresh(self, cookie: str) -> tuple[OAuthTokens, int] | None:
        identity = self.identity(cookie)
        if not identity:
            return None
        with self.transaction() as db:
            db.execute("DELETE FROM logins WHERE expires_at <= ?", (int(self.clock()),))
            row = db.execute(
                "SELECT refresh, expires_at FROM logins WHERE id_hash = ?", (identity,)
            ).fetchone()
            if row is None:
                return None
            try:
                refresh = self.cipher.decrypt(row[0]).decode()
                # Serialize refresh and replacement so tabs cannot overwrite a rotated token.
                tokens = self.token({"grant_type": "refresh_token", "refresh_token": refresh})
            except InvalidToken:
                db.execute("DELETE FROM logins WHERE id_hash = ?", (identity,))
                return None
            except HTTPException as exc:
                if exc.status_code != 401:
                    raise
                db.execute("DELETE FROM logins WHERE id_hash = ?", (identity,))
                return None
            remaining = int(row[1] - self.clock())
            if remaining < 1:
                db.execute("DELETE FROM logins WHERE id_hash = ?", (identity,))
                return None
            if tokens.refresh_token is not None:
                encrypted = self.cipher.encrypt(tokens.refresh_token.get_secret_value().encode())
                db.execute("UPDATE logins SET refresh = ? WHERE id_hash = ?", (encrypted, identity))
            return tokens, remaining

    def logout(self, cookie: str) -> None:
        identity = self.identity(cookie)
        if not identity:
            return
        with self.transaction() as db:
            row = db.execute("SELECT refresh FROM logins WHERE id_hash = ?", (identity,)).fetchone()
            db.execute("DELETE FROM logins WHERE id_hash = ?", (identity,))
        if row is None:
            return
        try:
            token = self.cipher.decrypt(row[0]).decode()
            self.http.post(
                self.oauth + "revoke",
                data={"client_id": self.settings.staff_client_id, "token": token},
            ).raise_for_status()
        except (httpx.HTTPError, InvalidToken):
            emit_event("login_upstream_revocation_unavailable", level=logging.WARNING)

    def close(self) -> None:
        self.http.close()
