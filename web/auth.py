"""Optional user accounts for the VarroDetector browser interface.

The interface is a single-process FastAPI application with no database, so the
accounts live in one JSON file on the mounted data volume::

    /data/auth/users.json

It holds the account list, the pending invitations and the secret used to sign
session cookies. The file is written atomically under a lock and re-read when
it changes on disk, so an administrator can edit or delete it by hand (deleting
it resets the server to the first-run setup wizard).

Everything here is off unless ``VD_AUTH=1``. With authentication disabled the
server behaves exactly as it did before: one anonymous workspace per browser.
With it enabled:

* the first visit runs a setup wizard that creates the initial administrator;
* every workspace and every saved run belongs to an account, not to a cookie;
* administrators can create accounts, invite people by e-mail and delete them.

Only the standard library is used: passwords are salted PBKDF2-HMAC-SHA256
hashes and sessions are HMAC-signed tokens, so the container needs no new
dependency for any of this.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional


def _env_bool(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


#: Master switch. Off keeps the historical anonymous-workspace behaviour.
AUTH_ENABLED = _env_bool("VD_AUTH")

DATA_ROOT = Path(os.environ.get("VD_DATA_DIR", "/data"))
STORE_PATH = Path(os.environ.get("VD_AUTH_FILE", str(DATA_ROOT / "auth" / "users.json")))

SESSION_COOKIE = "vd_auth"
SESSION_TTL_HOURS = int(os.environ.get("VD_SESSION_TTL_HOURS", "168"))  # a week
#: Set when the service is reached over HTTPS, which it should be on the web.
COOKIE_SECURE = _env_bool("VD_COOKIE_SECURE")
INVITE_TTL_HOURS = int(os.environ.get("VD_INVITE_TTL_HOURS", "168"))

#: Public address of the service, used to build invitation links when the
#: request itself cannot be trusted (behind a reverse proxy, say).
PUBLIC_URL = os.environ.get("VD_PUBLIC_URL", "").strip().rstrip("/")

ROLES = ("admin", "user")

MIN_PASSWORD_LENGTH = int(os.environ.get("VD_MIN_PASSWORD_LENGTH", "10"))
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$")
# Deliberately loose: e-mail addresses that look wrong to a regular expression
# are often perfectly deliverable, and the invitation itself is the real test.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

PBKDF2_ITERATIONS = 200_000


class AuthError(Exception):
    """Something the caller did wrong: bad password, taken username, …

    Carries the HTTP status the API layer should answer with, so the rules live
    here rather than being restated in every endpoint.
    """

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Salted PBKDF2-HMAC-SHA256 hash, formatted ``algo$iters$salt$hash``."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        # Constant-time: a byte-by-byte comparison leaks the hash through timing.
        return hmac.compare_digest(digest.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


def check_password_strength(password: str) -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise AuthError(f"The password must be at least {MIN_PASSWORD_LENGTH} characters long.")


def normalise_username(username: str) -> str:
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise AuthError(
            "Usernames are 3 to 32 characters: letters, digits, dot, dash or underscore, "
            "starting with a letter or digit."
        )
    return username


def normalise_email(email: Optional[str], *, required: bool = False) -> Optional[str]:
    email = (email or "").strip()
    if not email:
        if required:
            raise AuthError("An e-mail address is required.")
        return None
    if not EMAIL_RE.match(email):
        raise AuthError("That does not look like an e-mail address.")
    return email


def normalise_role(role: str) -> str:
    role = (role or "").strip().lower()
    if role not in ROLES:
        raise AuthError(f"Unknown role: {role!r}. Use 'admin' or 'user'.")
    return role


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_EMPTY = {"version": 1, "secret": "", "next_id": 1, "users": [], "invites": []}

_lock = threading.RLock()
_cache: Optional[dict] = None
_cache_mtime: Optional[float] = None


def _read_store() -> dict:
    """Load the store, re-reading the file whenever it changed on disk."""
    global _cache, _cache_mtime
    with _lock:
        try:
            mtime = STORE_PATH.stat().st_mtime
        except OSError:
            mtime = None
        if _cache is not None and mtime == _cache_mtime:
            return _cache

        store = json.loads(json.dumps(_EMPTY))  # deep copy of the empty shape
        if mtime is not None:
            try:
                loaded = json.loads(STORE_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    store.update(loaded)
            except (OSError, json.JSONDecodeError) as exc:
                # Refusing to start is friendlier than silently handing out a
                # blank server that anybody can claim with the setup wizard.
                raise RuntimeError(f"{STORE_PATH} is not readable JSON: {exc}") from exc

        if not store.get("secret"):
            # First run: mint the cookie-signing secret and persist it, so
            # sessions survive a restart. _write_store refreshes the cache.
            store["secret"] = secrets.token_urlsafe(48)
            _write_store(store)
        else:
            _cache, _cache_mtime = store, mtime
        return store


def _write_store(store: dict) -> None:
    global _cache, _cache_mtime
    with _lock:
        STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(store, indent=2), encoding="utf-8")
        # The file holds password hashes and the signing secret: keep it to the
        # user the container runs as, whatever the volume's default mode is.
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(STORE_PATH)
        _cache = store
        try:
            _cache_mtime = STORE_PATH.stat().st_mtime
        except OSError:
            _cache_mtime = None


def _secret() -> bytes:
    return _read_store()["secret"].encode("utf-8")


def reset_cache() -> None:
    """Forget the in-memory copy. Only used by the tests."""
    global _cache, _cache_mtime
    with _lock:
        _cache, _cache_mtime = None, None


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def public_user(user: dict) -> dict:
    """The view of an account that may be sent to the browser."""
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "email": user.get("email"),
        "created_at": user.get("created_at"),
        "last_login_at": user.get("last_login_at"),
    }


def user_count() -> int:
    return len(_read_store()["users"])


def admin_count(exclude_id: Optional[int] = None) -> int:
    return sum(
        1 for user in _read_store()["users"]
        if user["role"] == "admin" and user["id"] != exclude_id
    )


def list_users() -> list[dict]:
    return [public_user(user) for user in _read_store()["users"]]


def get_user(user_id: int) -> Optional[dict]:
    for user in _read_store()["users"]:
        if user["id"] == user_id:
            return user
    return None


def get_user_by_username(username: str) -> Optional[dict]:
    wanted = (username or "").strip().lower()
    for user in _read_store()["users"]:
        if user["username"].lower() == wanted:
            return user
    return None


def create_user(username: str, password: str, role: str, email: Optional[str] = None) -> dict:
    username = normalise_username(username)
    role = normalise_role(role)
    email = normalise_email(email)
    check_password_strength(password)
    with _lock:
        store = _read_store()
        if get_user_by_username(username):
            raise AuthError("That username is already taken.", status=409)
        user = {
            "id": store["next_id"],
            "username": username,
            "password_hash": hash_password(password),
            "role": role,
            "email": email,
            "created_at": _now(),
            "last_login_at": None,
        }
        store["next_id"] += 1
        store["users"].append(user)
        _write_store(store)
    return user


def delete_user(user_id: int) -> bool:
    with _lock:
        store = _read_store()
        remaining = [user for user in store["users"] if user["id"] != user_id]
        if len(remaining) == len(store["users"]):
            return False
        store["users"] = remaining
        _write_store(store)
    return True


def _update_user(user_id: int, **fields) -> dict:
    with _lock:
        store = _read_store()
        for user in store["users"]:
            if user["id"] == user_id:
                user.update(fields)
                _write_store(store)
                return user
    raise AuthError("Account not found.", status=404)


def set_password(user_id: int, password: str) -> None:
    check_password_strength(password)
    _update_user(user_id, password_hash=hash_password(password))


def set_email(user_id: int, email: Optional[str]) -> Optional[str]:
    email = normalise_email(email)
    _update_user(user_id, email=email)
    return email


def set_role(user_id: int, role: str) -> dict:
    role = normalise_role(role)
    user = get_user(user_id)
    if user is None:
        raise AuthError("Account not found.", status=404)
    if user["role"] == "admin" and role != "admin" and admin_count(exclude_id=user_id) == 0:
        raise AuthError("That is the last administrator; promote somebody else first.")
    return _update_user(user_id, role=role)


def touch_login(user_id: int) -> None:
    _update_user(user_id, last_login_at=_now())


def authenticate(username: str, password: str) -> Optional[dict]:
    user = get_user_by_username(username)
    if user is None:
        # Spend the same time as a real verification would, so a wrong username
        # cannot be told from a wrong password by how quickly the answer comes.
        hashlib.pbkdf2_hmac("sha256", (password or "").encode(), b"timing", PBKDF2_ITERATIONS)
        return None
    if not verify_password(password, user["password_hash"]):
        return None
    return user


def workspace_id(user: dict) -> str:
    """The workspace directory name for an account.

    Derived from the account id, so a user finds the same pictures on every
    device and a deleted account cannot be resurrected into somebody else's
    workspace. Shaped like the anonymous session ids (32 hex characters) so the
    layout under ``/data/work`` stays uniform.
    """
    return hashlib.sha256(f"vd-user:{user['id']}".encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Sessions (HMAC-signed cookie tokens)
# ---------------------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _password_stamp(user: dict) -> str:
    """Short fingerprint of the stored hash.

    Carried in the token so that changing (or resetting) a password logs every
    other browser out, which is what a "somebody knows my password" moment
    needs.
    """
    return hashlib.sha256(user["password_hash"].encode()).hexdigest()[:12]


def create_session_token(user: dict) -> str:
    issued = int(time.time())
    payload = {
        "sub": user["id"],
        "username": user["username"],
        "role": user["role"],
        "pwd": _password_stamp(user),
        "iat": issued,
        "exp": issued + SESSION_TTL_HOURS * 3600,
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    signature = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{signature}"


def decode_session_token(token: str) -> Optional[dict]:
    """Return the account behind a session cookie, or None if it is not valid."""
    if not token or token.count(".") != 1:
        return None
    body, signature = token.split(".")
    expected = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if int(payload.get("exp", 0)) < time.time():
        return None
    user = get_user(int(payload.get("sub", 0)))
    if user is None:
        return None
    # Deleted, renamed or re-passworded accounts must not keep working from a
    # cookie that was minted before the change.
    if payload.get("pwd") != _password_stamp(user):
        return None
    return user


# ---------------------------------------------------------------------------
# Login throttling
# ---------------------------------------------------------------------------
# A service on the open web gets its login form guessed at. This is deliberately
# crude — an in-memory sliding window per client address — but it turns an
# online guessing run into something that would take years.

_FAILURES: dict[str, list[float]] = {}
_FAILURE_WINDOW = 15 * 60
_FAILURE_LIMIT = int(os.environ.get("VD_LOGIN_ATTEMPTS", "10"))


def _recent_failures(key: str) -> list[float]:
    cutoff = time.time() - _FAILURE_WINDOW
    attempts = [stamp for stamp in _FAILURES.get(key, []) if stamp > cutoff]
    if attempts:
        _FAILURES[key] = attempts
    else:
        _FAILURES.pop(key, None)
    return attempts


def check_login_allowed(key: str) -> None:
    with _lock:
        attempts = _recent_failures(key)
        if len(attempts) >= _FAILURE_LIMIT:
            wait = int(attempts[0] + _FAILURE_WINDOW - time.time()) // 60 + 1
            raise AuthError(
                f"Too many failed sign-ins. Try again in {wait} minute{'' if wait == 1 else 's'}.",
                status=429,
            )


def record_login_failure(key: str) -> None:
    with _lock:
        _FAILURES.setdefault(key, []).append(time.time())


def clear_login_failures(key: str) -> None:
    with _lock:
        _FAILURES.pop(key, None)


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _invite_expired(invite: dict) -> bool:
    return datetime.fromisoformat(invite["expires_at"]) < datetime.now(timezone.utc)


def public_invite(invite: dict) -> dict:
    return {
        "id": invite["id"],
        "email": invite["email"],
        "role": invite["role"],
        "username": invite.get("username"),
        "invited_by": invite.get("invited_by"),
        "created_at": invite["created_at"],
        "expires_at": invite["expires_at"],
        "expired": _invite_expired(invite),
        "email_sent": invite.get("email_sent", False),
    }


def list_invites() -> list[dict]:
    return [public_invite(invite) for invite in _read_store()["invites"]]


def get_invite(invite_id: int) -> Optional[dict]:
    for invite in _read_store()["invites"]:
        if invite["id"] == invite_id:
            return invite
    return None


def create_invite(
    email: str, role: str, invited_by: str, username: Optional[str] = None
) -> tuple[dict, str]:
    """Create an invitation and return it together with its one-off token.

    The token is only ever returned here: the store keeps a hash of it, exactly
    as it does for passwords, so a stolen copy of ``users.json`` cannot be used
    to claim a pending invitation.
    """
    email = normalise_email(email, required=True)
    role = normalise_role(role)
    if username:
        username = normalise_username(username)
        if get_user_by_username(username):
            raise AuthError("That username is already taken.", status=409)

    token = secrets.token_urlsafe(32)
    with _lock:
        store = _read_store()
        # One pending invitation per address, so re-inviting somebody who lost
        # the mail simply replaces the old link.
        store["invites"] = [i for i in store["invites"] if i["email"].lower() != email.lower()]
        invite = {
            "id": store["next_id"],
            "token_hash": _hash_token(token),
            "email": email,
            "role": role,
            "username": username,
            "invited_by": invited_by,
            "created_at": _now(),
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(hours=INVITE_TTL_HOURS)
            ).replace(microsecond=0).isoformat(),
            "email_sent": False,
        }
        store["next_id"] += 1
        store["invites"].append(invite)
        _write_store(store)
    return invite, token


def mark_invite_sent(invite_id: int, sent: bool) -> None:
    with _lock:
        store = _read_store()
        for invite in store["invites"]:
            if invite["id"] == invite_id:
                invite["email_sent"] = sent
                _write_store(store)
                return


def delete_invite(invite_id: int) -> bool:
    with _lock:
        store = _read_store()
        remaining = [invite for invite in store["invites"] if invite["id"] != invite_id]
        if len(remaining) == len(store["invites"]):
            return False
        store["invites"] = remaining
        _write_store(store)
    return True


def find_invite(token: str) -> dict:
    """Look an invitation up by its token, refusing expired or unknown ones."""
    wanted = _hash_token(token or "")
    for invite in _read_store()["invites"]:
        if hmac.compare_digest(invite["token_hash"], wanted):
            if _invite_expired(invite):
                raise AuthError("That invitation has expired. Ask for a new one.", status=410)
            return invite
    raise AuthError("That invitation link is not valid.", status=404)


def accept_invite(token: str, username: str, password: str) -> dict:
    """Turn an invitation into an account and consume it."""
    invite = find_invite(token)
    username = normalise_username(invite.get("username") or username)
    user = create_user(username, password, invite["role"], invite["email"])
    delete_invite(invite["id"])
    return user


def invite_link(token: str, base_url: str = "") -> str:
    """The address to send to an invited person."""
    root = (PUBLIC_URL or base_url or "").rstrip("/")
    return f"{root}/?invite={token}"
