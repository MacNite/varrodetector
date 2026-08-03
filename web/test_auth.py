"""Tests for the account handling.

Run them with::

    pip install fastapi httpx
    python web/test_auth.py

They exercise the ``/api/auth`` router on its own — no OpenCV, no PyTorch, no
model weights — so the login, invitation and user-management rules can be
checked in a second on any machine.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# The modules read their settings from the environment at import time, so the
# switches have to be in place before they are imported.
_TMP = tempfile.mkdtemp(prefix="vd-auth-test-")
os.environ["VD_AUTH"] = "1"
os.environ["VD_AUTH_FILE"] = str(Path(_TMP) / "users.json")
os.environ["VD_LOGIN_ATTEMPTS"] = "3"

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import auth  # noqa: E402
import auth_api  # noqa: E402

PASSWORD = "correct-horse-battery"


def fresh_client() -> TestClient:
    """A client against an empty server: no accounts, no invitations."""
    store = Path(os.environ["VD_AUTH_FILE"])
    if store.exists():
        store.unlink()
    auth.reset_cache()
    auth._FAILURES.clear()
    app = FastAPI()
    app.include_router(auth_api.router)
    return TestClient(app)


class SetupAndLogin(unittest.TestCase):
    def setUp(self):
        self.client = fresh_client()

    def test_first_visit_asks_for_setup(self):
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["setup_required"])
        self.assertFalse(status["authenticated"])

    def test_setup_creates_an_admin_and_signs_in(self):
        response = self.client.post(
            "/api/auth/setup", json={"username": "maxi", "password": PASSWORD}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["role"], "admin")

        status = self.client.get("/api/auth/status").json()
        self.assertFalse(status["setup_required"])
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["user"]["username"], "maxi")

    def test_setup_runs_only_once(self):
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})
        second = self.client.post(
            "/api/auth/setup", json={"username": "intruder", "password": PASSWORD}
        )
        self.assertEqual(second.status_code, 409)

    def test_short_passwords_are_refused(self):
        response = self.client.post("/api/auth/setup", json={"username": "maxi", "password": "short"})
        self.assertEqual(response.status_code, 400)

    def test_login_and_logout(self):
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})
        self.client.post("/api/auth/logout")
        self.assertFalse(self.client.get("/api/auth/status").json()["authenticated"])

        bad = self.client.post("/api/auth/login", json={"username": "maxi", "password": "wrong-one-here"})
        self.assertEqual(bad.status_code, 401)

        good = self.client.post("/api/auth/login", json={"username": "maxi", "password": PASSWORD})
        self.assertEqual(good.status_code, 200)
        self.assertTrue(self.client.get("/api/auth/status").json()["authenticated"])

    def test_login_throttling(self):
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})
        for _ in range(3):
            self.client.post("/api/auth/login", json={"username": "maxi", "password": "wrong-one-here"})
        # Even the right password is refused once the window is full.
        blocked = self.client.post("/api/auth/login", json={"username": "maxi", "password": PASSWORD})
        self.assertEqual(blocked.status_code, 429)

    def test_changing_the_password_invalidates_other_sessions(self):
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})
        other = TestClient(self.client.app)
        other.post("/api/auth/login", json={"username": "maxi", "password": PASSWORD})
        self.assertTrue(other.get("/api/auth/status").json()["authenticated"])

        changed = self.client.post(
            "/api/auth/password",
            json={"current_password": PASSWORD, "new_password": "another-good-password"},
        )
        self.assertEqual(changed.status_code, 200)
        # The browser that made the change keeps working; the other one does not.
        self.assertTrue(self.client.get("/api/auth/status").json()["authenticated"])
        self.assertFalse(other.get("/api/auth/status").json()["authenticated"])

    def test_wrong_current_password_is_refused(self):
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})
        response = self.client.post(
            "/api/auth/password",
            json={"current_password": "not-the-password", "new_password": "another-good-password"},
        )
        self.assertEqual(response.status_code, 401)


class UserManagement(unittest.TestCase):
    def setUp(self):
        self.client = fresh_client()
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})

    def admin_id(self) -> int:
        return self.client.get("/api/auth/status").json()["user"]["id"]

    def test_create_list_and_delete(self):
        created = self.client.post(
            "/api/auth/users",
            json={"username": "helper", "password": PASSWORD, "role": "user"},
        )
        self.assertEqual(created.status_code, 200)
        self.assertEqual(created.json()["user"]["role"], "user")

        users = self.client.get("/api/auth/users").json()["users"]
        self.assertEqual({u["username"] for u in users}, {"maxi", "helper"})

        user_id = created.json()["user"]["id"]
        self.assertEqual(self.client.delete(f"/api/auth/users/{user_id}").status_code, 200)
        self.assertEqual(len(self.client.get("/api/auth/users").json()["users"]), 1)

    def test_duplicate_usernames_are_refused(self):
        self.client.post("/api/auth/users", json={"username": "helper", "password": PASSWORD})
        again = self.client.post("/api/auth/users", json={"username": "HELPER", "password": PASSWORD})
        self.assertEqual(again.status_code, 409)

    def test_a_plain_user_cannot_manage_accounts(self):
        self.client.post(
            "/api/auth/users", json={"username": "helper", "password": PASSWORD, "role": "user"}
        )
        helper = TestClient(self.client.app)
        helper.post("/api/auth/login", json={"username": "helper", "password": PASSWORD})
        self.assertEqual(helper.get("/api/auth/users").status_code, 403)
        self.assertEqual(helper.post("/api/auth/invites", json={"email": "a@b.co"}).status_code, 403)
        # …but can still look after their own account.
        self.assertEqual(helper.post("/api/auth/email", json={"email": "a@b.co"}).status_code, 200)

    def test_signed_out_visitors_are_refused(self):
        anonymous = TestClient(self.client.app)
        self.assertEqual(anonymous.get("/api/auth/users").status_code, 401)

    def test_the_last_admin_is_protected(self):
        self.assertEqual(
            self.client.delete(f"/api/auth/users/{self.admin_id()}").status_code, 400
        )
        demote = self.client.patch(
            f"/api/auth/users/{self.admin_id()}", json={"role": "user"}
        )
        self.assertEqual(demote.status_code, 400)

    def test_role_changes(self):
        helper = self.client.post(
            "/api/auth/users", json={"username": "helper", "password": PASSWORD}
        ).json()["user"]
        promoted = self.client.patch(f"/api/auth/users/{helper['id']}", json={"role": "admin"})
        self.assertEqual(promoted.json()["user"]["role"], "admin")

        # Even with a second administrator in place, nobody may demote
        # themselves — the other one has to do it, which keeps the change
        # deliberate and visible.
        self.assertEqual(
            self.client.patch(f"/api/auth/users/{self.admin_id()}", json={"role": "user"}).status_code,
            400,
        )
        promoted_client = TestClient(self.client.app)
        promoted_client.post("/api/auth/login", json={"username": "helper", "password": PASSWORD})
        demoted = promoted_client.patch(f"/api/auth/users/{self.admin_id()}", json={"role": "user"})
        self.assertEqual(demoted.json()["user"]["role"], "user")

    def test_admin_password_reset(self):
        helper = self.client.post(
            "/api/auth/users", json={"username": "helper", "password": PASSWORD}
        ).json()["user"]
        reset = self.client.post(
            f"/api/auth/users/{helper['id']}/password", json={"password": "brand-new-password"}
        )
        self.assertEqual(reset.status_code, 200)
        session = TestClient(self.client.app)
        self.assertEqual(
            session.post(
                "/api/auth/login", json={"username": "helper", "password": "brand-new-password"}
            ).status_code,
            200,
        )

    def test_workspaces_differ_per_account(self):
        helper = self.client.post(
            "/api/auth/users", json={"username": "helper", "password": PASSWORD}
        ).json()["user"]
        admin = auth.get_user(self.admin_id())
        self.assertNotEqual(auth.workspace_id(admin), auth.workspace_id(auth.get_user(helper["id"])))


class Invitations(unittest.TestCase):
    def setUp(self):
        self.client = fresh_client()
        self.client.post("/api/auth/setup", json={"username": "maxi", "password": PASSWORD})

    def invite(self, email="beekeeper@example.com", role="user", username=None) -> dict:
        response = self.client.post(
            "/api/auth/invites", json={"email": email, "role": role, "username": username}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_invitation_link_is_returned_when_no_relay_is_configured(self):
        result = self.invite()
        self.assertIn("/?invite=", result["link"])
        self.assertFalse(result["email_sent"])
        self.assertEqual(len(self.client.get("/api/auth/invites").json()["invites"]), 1)

    def test_the_token_is_not_stored_in_the_clear(self):
        token = self.invite()["link"].split("invite=")[1]
        self.assertNotIn(token, Path(os.environ["VD_AUTH_FILE"]).read_text(encoding="utf-8"))

    def test_accepting_an_invitation_creates_the_account_and_signs_in(self):
        token = self.invite(role="user")["link"].split("invite=")[1]
        guest = TestClient(self.client.app)

        preview = guest.get(f"/api/auth/invite/{token}").json()
        self.assertEqual(preview["email"], "beekeeper@example.com")
        self.assertEqual(preview["invited_by"], "maxi")

        accepted = guest.post(
            "/api/auth/invite/accept",
            json={"token": token, "username": "beekeeper", "password": PASSWORD},
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()["user"]["email"], "beekeeper@example.com")
        self.assertTrue(guest.get("/api/auth/status").json()["authenticated"])

        # The invitation is used up, and the token no longer opens anything.
        self.assertEqual(self.client.get("/api/auth/invites").json()["invites"], [])
        self.assertEqual(guest.get(f"/api/auth/invite/{token}").status_code, 404)

    def test_a_pinned_username_cannot_be_changed_by_the_guest(self):
        token = self.invite(username="pinned")["link"].split("invite=")[1]
        guest = TestClient(self.client.app)
        guest.post(
            "/api/auth/invite/accept",
            json={"token": token, "username": "something-else", "password": PASSWORD},
        )
        self.assertEqual(
            {u["username"] for u in self.client.get("/api/auth/users").json()["users"]},
            {"maxi", "pinned"},
        )

    def test_revoking_an_invitation(self):
        invite_id = self.invite()["invite"]["id"]
        token = self.client.get("/api/auth/invites").json()["invites"]
        self.assertEqual(len(token), 1)
        self.assertEqual(self.client.delete(f"/api/auth/invites/{invite_id}").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/invites").json()["invites"], [])

    def test_re_inviting_replaces_the_pending_invitation(self):
        first = self.invite()["link"].split("invite=")[1]
        self.invite()
        invites = self.client.get("/api/auth/invites").json()["invites"]
        self.assertEqual(len(invites), 1)
        guest = TestClient(self.client.app)
        self.assertEqual(guest.get(f"/api/auth/invite/{first}").status_code, 404)

    def test_a_bad_address_is_refused(self):
        response = self.client.post("/api/auth/invites", json={"email": "not-an-address"})
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
