#!/usr/bin/env python3
"""
Security helpers for authentication and sensitive JSON fields.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import threading
import time
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Callable, Optional, ParamSpec, TypeVar

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, current_app, redirect, request

PASSWORD_ITERATIONS = 600_000
SALT_BYTES = 16
PASSWORD_MIN_LENGTH = 12
# Matches no password. Checked for unknown usernames so that login takes the
# same time whether or not the username exists.
UNUSABLE_PASSWORD_HASH = f"pbkdf2_sha256${PASSWORD_ITERATIONS}${'0' * 32}$unusable"
SESSION_BYTES = 32
ENCRYPTED_VALUE_PREFIX = "encrypted:v1:"
LOGIN_ATTEMPT_LIMIT = 10
LOGIN_WINDOW_SECONDS = 15 * 60
IPV6_CLIENT_PREFIX = 64
USER = "user"
# Keep the persisted manager value compatible with existing administrator records.
MANAGER = "admin"
USER_ROLES = frozenset({USER, MANAGER})

ViewParameters = ParamSpec("ViewParameters")
ViewResult = TypeVar("ViewResult")

@dataclass(frozen=True)
class SecretManager:
    """Encrypt and decrypt sensitive property fields."""
    fernet: Fernet

    @classmethod
    def create(cls, key_file: Path, environment_key: Optional[str] = None) -> "SecretManager":
        """Create a secret manager from an environment key or a local key file.
        Args:
            key_file: Path used to persist a generated Fernet key.
            environment_key: Optional environment-provided Fernet key.
        Returns:
            Initialized secret manager.
        """
        key_text = environment_key
        if key_text:
            key = key_text.encode("utf-8")
        elif key_file.exists():
            key = key_file.read_bytes().strip()
        else:
            key_file.parent.mkdir(parents=True, exist_ok=True)
            key = Fernet.generate_key()
            # Create it private: a later chmod would leave it readable for a moment.
            descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as key_stream:
                key_stream.write(key)

        try:
            fernet = Fernet(key)
        except (TypeError, ValueError) as error:
            raise ValueError("SPA_MANAGER_DATA_KEY must be a valid Fernet key") from error
        return cls(fernet=fernet)

    def encrypt(self, value: str) -> str:
        """Encrypt a sensitive text value."""
        if not value:
            return ""
        return ENCRYPTED_VALUE_PREFIX + self.fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        """Decrypt a sensitive text value."""
        if not value:
            return ""
        if not value.startswith(ENCRYPTED_VALUE_PREFIX):
            raise ValueError("Sensitive field is not encrypted")
        encrypted_value = value[len(ENCRYPTED_VALUE_PREFIX):].encode("ascii")
        try:
            return self.fernet.decrypt(encrypted_value).decode("utf-8")
        except InvalidToken as error:
            raise ValueError("Could not decrypt sensitive field") from error


def hash_password(password: str) -> str:
    """Hash a password with PBKDF2-SHA256.
    Args:
        password: Plain-text password supplied during login or setup.
    Returns:
        Encoded password hash safe for JSON storage.
    """
    salt = secrets.token_hex(SALT_BYTES)
    derived_key = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("ascii"),
        PASSWORD_ITERATIONS,
    )
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt}${derived_key.hex()}"


def verify_password(password: str, encoded_hash: str) -> bool:
    """Verify a password against an encoded PBKDF2-SHA256 hash."""
    try:
        algorithm, iterations_text, salt, expected_hash = encoded_hash.split("$", 3)
        iterations = int(iterations_text)
        if algorithm != "pbkdf2_sha256":
            return False
        actual_hash = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("ascii"),
            iterations,
        ).hex()
        return secrets.compare_digest(actual_hash, expected_hash)
    except (ValueError, AttributeError):
        return False

@dataclass
class Session:
    """In-memory authenticated browser session."""

    username: str
    csrf_token: str
    expires_at: float

class SessionStore:
    """Store browser sessions in memory with bounded cleanup."""

    def __init__(self, lifetime_seconds: int = 28_800) -> None:
        self._lifetime_seconds = lifetime_seconds
        self._sessions: dict[str, Session] = {}

    def create(self, username: str) -> tuple[str, str]:
        """Create a session and return its token and CSRF token."""
        self._remove_expired()
        token = secrets.token_urlsafe(SESSION_BYTES)
        csrf_token = secrets.token_urlsafe(SESSION_BYTES)
        self._sessions[token] = Session(
            username=username,
            csrf_token=csrf_token,
            expires_at=time.time() + self._lifetime_seconds,
        )
        return token, csrf_token

    def get(self, token: str) -> Optional[Session]:
        """Return a live session for a token."""
        if not token:
            return None
        session = self._sessions.get(token)
        if session is None:
            return None
        if session.expires_at < time.time():
            self._sessions.pop(token, None)
            return None
        return session

    def delete(self, token: str) -> None:
        """Delete a session."""
        self._sessions.pop(token, None)

    def delete_for_user(self, username: str) -> None:
        """Delete every session belonging to a user."""
        # Iterate over a snapshot: other request threads can change the dict.
        for token, session in list(self._sessions.items()):
            if session.username == username:
                self.delete(token)

    def _remove_expired(self) -> None:
        """Remove expired sessions."""
        now = time.time()
        expired_tokens = [
            token
            for token, session in list(self._sessions.items())
            if session.expires_at < now
        ]
        for token in expired_tokens:
            self._sessions.pop(token, None)


def is_loopback(address: str) -> bool:
    """Return whether a client address belongs to this host."""
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _throttle_key(client: str) -> str:
    """Return the address or network that shares one login limit.

    One IPv6 customer usually controls a whole /64, so single addresses there
    would give an attacker an endless supply of fresh limits.
    """
    try:
        address = ipaddress.ip_address(client)
    except ValueError:
        return client
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(address), IPV6_CLIENT_PREFIX), strict=False))


class LoginThrottle:
    """Limit failed logins per client address or IPv6 /64, in memory."""

    def __init__(self) -> None:
        self._attempts: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, client: str) -> bool:
        """Count one login attempt, or return False if the limit is reached.

        The attempt is counted before the password is checked, so parallel
        requests cannot exceed the limit. Call ``clear`` after a success.
        """
        now = time.monotonic()
        with self._lock:
            self._remove_expired(now)
            attempts = self._attempts.setdefault(_throttle_key(client), [])
            if len(attempts) >= LOGIN_ATTEMPT_LIMIT:
                return False
            attempts.append(now)
            return True

    def clear(self, client: str) -> None:
        """Forget a client's attempts."""
        with self._lock:
            self._attempts.pop(_throttle_key(client), None)

    def _remove_expired(self, now: float) -> None:
        """Drop old attempts and clients with none left. Caller holds the lock."""
        cutoff = now - LOGIN_WINDOW_SECONDS
        for client, attempts in list(self._attempts.items()):
            recent = [attempt for attempt in attempts if attempt > cutoff]
            if recent:
                self._attempts[client] = recent
            else:
                del self._attempts[client]


def login_required() -> Callable[
    [Callable[ViewParameters, ViewResult]],
    Callable[ViewParameters, ViewResult],
]:
    """Create a decorator that requires a signed-in user with any valid role.

    Returns:
        ``protect_route`` allowing every role in ``USER_ROLES``.
    """
    return protect_route(*USER_ROLES)


def protect_route(
    *required_roles: str,
) -> Callable[
    [Callable[ViewParameters, ViewResult]],
    Callable[ViewParameters, ViewResult],
]:
    """Create a decorator that requires authentication and one of the roles.

    Args:
        required_roles: Roles allowed to access the route. A user with any
            one of the roles is authorized.

    Returns:
        A decorator that redirects to ``/login`` without a session or when the
        session's user no longer exists, and aborts with 403 for users without
        an allowed role.

    Raises:
        ValueError: If no roles are provided.
    """
    allowed_roles = frozenset(required_roles)
    if not allowed_roles:
        raise ValueError("protect_route requires at least one role")

    def decorator(
        view: Callable[ViewParameters, ViewResult],
    ) -> Callable[ViewParameters, ViewResult]:
        @wraps(view)
        def protected_view(
            *args: ViewParameters.args,
            **kwargs: ViewParameters.kwargs,
        ) -> ViewResult:
            application = current_app.extensions["spa_manager"]
            token = request.cookies.get("spa_manager_session", "")
            session = application.session_store.get(token)
            if session is None:
                return redirect("/login", code=303)  # type: ignore[return-value]
            user = application.repository.find_user(session.username)
            if user is None:
                # Drop the session, or /login would bounce back to /dashboard forever.
                application.session_store.delete(token)
                return redirect("/login", code=303)  # type: ignore[return-value]
            if str(user.get("role", "")) not in allowed_roles:
                abort(403)
            return view(*args, **kwargs)

        return protected_view

    return decorator
