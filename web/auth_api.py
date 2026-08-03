"""The ``/api/auth`` endpoints and the dependencies that guard the rest.

Split from ``app.py`` on purpose: nothing here imports OpenCV, PyTorch or the
detection code, so the account handling can be exercised on its own.

The shape mirrors the login flow of the HiveHub dashboard: a status call tells
the browser whether to show the setup wizard, the login form or the
application; the first account created is an administrator; and every
data endpoint below ``/api`` requires a session once ``VD_AUTH=1``.
"""

from __future__ import annotations

import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

import auth
import mailer

#: Behind a reverse proxy every request arrives from the same address, so the
#: login throttle has to look at the forwarded address instead — but only when
#: the deployment says there really is a proxy in front, because the header is
#: trivially forged when there is not.
TRUST_PROXY = os.environ.get("VD_TRUST_PROXY", "").strip().lower() in ("1", "true", "yes", "on")

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _fail(error: auth.AuthError) -> HTTPException:
    return HTTPException(status_code=error.status, detail=error.message)


def client_key(request: Request) -> str:
    """Identifier used for login throttling."""
    if TRUST_PROXY:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------


def session_user(request: Request) -> Optional[dict]:
    """The signed-in account, or None. Always None when accounts are off."""
    if not auth.AUTH_ENABLED:
        return None
    return auth.decode_session_token(request.cookies.get(auth.SESSION_COOKIE, ""))


def require_user(request: Request) -> Optional[dict]:
    """Guard for every endpoint that touches a workspace.

    Returns None when accounts are disabled, which is what keeps the historical
    single-user behaviour intact: callers then fall back to the anonymous
    per-browser workspace.
    """
    if not auth.AUTH_ENABLED:
        return None
    user = session_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Please sign in.")
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user is None:
        # Accounts are off, so there is nothing to administer.
        raise HTTPException(status_code=404, detail="Not Found")
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required.")
    return user


def require_auth_enabled() -> None:
    """404 the account endpoints when the feature is switched off."""
    if not auth.AUTH_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")


ENABLED_DEP = [Depends(require_auth_enabled)]
ADMIN_DEP = [Depends(require_admin)]


def _set_session(response: Response, user: dict) -> None:
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.create_session_token(user),
        max_age=auth.SESSION_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        secure=auth.COOKIE_SECURE,
        path="/",
    )


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class SetupIn(BaseModel):
    username: str
    password: str
    email: Optional[str] = None


class LoginIn(BaseModel):
    username: str
    password: str


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


class EmailIn(BaseModel):
    email: Optional[str] = None


class CreateUserIn(BaseModel):
    username: str
    password: str
    role: str = "user"
    email: Optional[str] = None


class RoleIn(BaseModel):
    role: str


class ResetPasswordIn(BaseModel):
    password: str


class InviteIn(BaseModel):
    email: str
    role: str = "user"
    username: Optional[str] = None


class AcceptInviteIn(BaseModel):
    token: str
    username: str
    password: str


# ---------------------------------------------------------------------------
# Sign in / sign out
# ---------------------------------------------------------------------------


@router.get("/status")
def auth_status(request: Request) -> dict:
    """What the browser needs before it can show anything.

    Answers even when accounts are disabled — that is how the page learns it
    may go straight to the workspace.
    """
    if not auth.AUTH_ENABLED:
        return {"enabled": False, "setup_required": False, "authenticated": False, "user": None}
    user = session_user(request)
    return {
        "enabled": True,
        "setup_required": auth.user_count() == 0,
        "authenticated": user is not None,
        "user": auth.public_user(user) if user else None,
        "email_enabled": mailer.email_enabled(),
        "min_password_length": auth.MIN_PASSWORD_LENGTH,
    }


@router.post("/setup", dependencies=ENABLED_DEP)
def auth_setup(payload: SetupIn, response: Response) -> dict:
    """First-run wizard: claim the empty server as its administrator."""
    if auth.user_count() > 0:
        raise HTTPException(status_code=409, detail="This server already has accounts.")
    try:
        user = auth.create_user(payload.username, payload.password, "admin", payload.email)
    except auth.AuthError as error:
        raise _fail(error) from error
    auth.touch_login(user["id"])
    _set_session(response, user)
    return {"user": auth.public_user(user)}


@router.post("/login", dependencies=ENABLED_DEP)
def auth_login(payload: LoginIn, request: Request, response: Response) -> dict:
    key = client_key(request)
    try:
        auth.check_login_allowed(key)
    except auth.AuthError as error:
        raise _fail(error) from error

    user = auth.authenticate(payload.username, payload.password)
    if user is None:
        auth.record_login_failure(key)
        # One message for both cases: which of the two was wrong is not the
        # browser's business.
        raise HTTPException(status_code=401, detail="Wrong username or password.")
    auth.clear_login_failures(key)
    auth.touch_login(user["id"])
    _set_session(response, user)
    return {"user": auth.public_user(user)}


@router.post("/logout", dependencies=ENABLED_DEP)
def auth_logout(response: Response) -> dict:
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"ok": True}


@router.post("/password")
def auth_change_password(
    payload: PasswordIn, response: Response, user: dict = Depends(require_user)
) -> dict:
    """Change your own password, proving you know the current one."""
    if user is None:
        raise HTTPException(status_code=404, detail="Not Found")
    if not auth.verify_password(payload.current_password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="The current password is wrong.")
    try:
        auth.set_password(user["id"], payload.new_password)
    except auth.AuthError as error:
        raise _fail(error) from error
    # The old cookie carries a fingerprint of the old hash, so it just stopped
    # working — including in this browser. Hand out a fresh one.
    _set_session(response, auth.get_user(user["id"]))
    return {"ok": True}


@router.post("/email")
def auth_set_email(payload: EmailIn, user: dict = Depends(require_user)) -> dict:
    """Set or clear your own contact address (used for invitations you send)."""
    if user is None:
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        email = auth.set_email(user["id"], payload.email)
    except auth.AuthError as error:
        raise _fail(error) from error
    return {"ok": True, "email": email}


# ---------------------------------------------------------------------------
# User management (administrators)
# ---------------------------------------------------------------------------


@router.get("/users", dependencies=ADMIN_DEP)
def list_users() -> dict:
    return {"users": auth.list_users()}


@router.post("/users", dependencies=ADMIN_DEP)
def create_user(payload: CreateUserIn) -> dict:
    """Create an account outright, with a password chosen by the administrator."""
    try:
        user = auth.create_user(payload.username, payload.password, payload.role, payload.email)
    except auth.AuthError as error:
        raise _fail(error) from error
    return {"user": auth.public_user(user)}


@router.patch("/users/{user_id}", dependencies=ADMIN_DEP)
def change_role(user_id: int, payload: RoleIn, admin: dict = Depends(require_admin)) -> dict:
    if admin["id"] == user_id and payload.role != "admin":
        raise HTTPException(
            status_code=400, detail="You cannot take the administrator role away from yourself."
        )
    try:
        user = auth.set_role(user_id, payload.role)
    except auth.AuthError as error:
        raise _fail(error) from error
    return {"user": auth.public_user(user)}


@router.post("/users/{user_id}/password", dependencies=ADMIN_DEP)
def reset_password(user_id: int, payload: ResetPasswordIn) -> dict:
    """Set somebody else's password — for the person who locked themselves out.

    Every session that account had is invalidated by the change.
    """
    if auth.get_user(user_id) is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    try:
        auth.set_password(user_id, payload.password)
    except auth.AuthError as error:
        raise _fail(error) from error
    return {"ok": True}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, admin: dict = Depends(require_admin)) -> dict:
    """Delete an account, with the two guards that stop a lock-out."""
    if admin["id"] == user_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    target = auth.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    if target["role"] == "admin" and auth.admin_count(exclude_id=user_id) == 0:
        raise HTTPException(status_code=400, detail="That is the last administrator.")
    auth.delete_user(user_id)
    # The workspace is left on the volume on purpose: deleting an account
    # should not silently destroy somebody's unsaved counting work. Remove
    # data/work/<id> by hand once it is no longer wanted.
    return {"ok": True, "workspace": auth.workspace_id(target)}


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


@router.get("/invites", dependencies=ADMIN_DEP)
def list_invites() -> dict:
    return {"invites": auth.list_invites(), "email_enabled": mailer.email_enabled()}


@router.post("/invites")
def create_invite(payload: InviteIn, request: Request, admin: dict = Depends(require_admin)) -> dict:
    """Invite somebody by e-mail.

    The link is always returned to the administrator as well: with no relay
    configured — or with one that failed — it can still be passed on by hand,
    which is the difference between a working invitation and a dead end.
    """
    try:
        invite, token = auth.create_invite(
            payload.email, payload.role, admin["username"], payload.username
        )
    except auth.AuthError as error:
        raise _fail(error) from error

    link = auth.invite_link(token, str(request.base_url))
    error_message = None
    if mailer.email_enabled():
        error_message = mailer.send_invite(
            invite["email"], link, admin["username"], invite["expires_at"]
        )
        auth.mark_invite_sent(invite["id"], error_message is None)

    return {
        "invite": auth.public_invite(auth.get_invite(invite["id"]) or invite),
        "link": link,
        "email_sent": error_message is None and mailer.email_enabled(),
        "email_error": error_message if mailer.email_enabled() else None,
    }


@router.delete("/invites/{invite_id}", dependencies=ADMIN_DEP)
def revoke_invite(invite_id: int) -> dict:
    if not auth.delete_invite(invite_id):
        raise HTTPException(status_code=404, detail="Invitation not found.")
    return {"ok": True}


@router.get("/invite/{token}", dependencies=ENABLED_DEP)
def read_invite(token: str) -> dict:
    """Public: what the invited person sees before choosing a password."""
    try:
        invite = auth.find_invite(token)
    except auth.AuthError as error:
        raise _fail(error) from error
    return {
        "email": invite["email"],
        "role": invite["role"],
        "username": invite.get("username"),
        "invited_by": invite.get("invited_by"),
        "expires_at": invite["expires_at"],
        "min_password_length": auth.MIN_PASSWORD_LENGTH,
    }


@router.post("/invite/accept", dependencies=ENABLED_DEP)
def accept_invite(payload: AcceptInviteIn, response: Response) -> dict:
    """Public: turn an invitation into an account and sign in with it."""
    try:
        user = auth.accept_invite(payload.token, payload.username, payload.password)
    except auth.AuthError as error:
        raise _fail(error) from error
    auth.touch_login(user["id"])
    _set_session(response, user)
    return {"user": auth.public_user(user)}
