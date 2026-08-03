# Users, authentication and exposing the service

The browser interface started life as a single-user tool bound to `localhost`.
Setting `VD_AUTH=1` turns it into a small multi-user service instead: everybody
signs in, everybody gets their own workspace, and administrators manage the
accounts from inside the interface.

Nothing changes unless you switch it on. With `VD_AUTH` unset the server behaves
exactly as it always has — one anonymous workspace per browser, no sign-in — so
an existing local installation keeps working after an update.

- [What accounts change](#what-accounts-change)
- [Turning it on](#turning-it-on)
- [The first visit](#the-first-visit)
- [Roles](#roles)
- [Managing users](#managing-users)
- [Invitations by e-mail](#invitations-by-e-mail)
- [Settings](#settings)
- [Putting it on the internet](#putting-it-on-the-internet)
- [Where the accounts live](#where-the-accounts-live)
- [Recovering a locked-out server](#recovering-a-locked-out-server)
- [The API](#the-api)
- [What this is not](#what-this-is-not)
- [Tests](#tests)

## What accounts change

| | `VD_AUTH` unset (default) | `VD_AUTH=1` |
| --- | --- | --- |
| Who may open the page | anybody who can reach the port | anybody, but only the sign-in screen |
| Workspace | one per browser, held by a cookie | one per account, the same on every device |
| Saved runs | shared: `data/results/<run>/` | per account: `data/results/<username>/<run>/` |
| Pictures of other people | not applicable | never listed, never downloadable |
| User management | none | administrators, in the interface |

Signing in on a second device shows the same pictures, boxes and thresholds,
because the workspace follows the account rather than the browser. Clearing
cookies no longer loses the work.

## Turning it on

In `compose.yaml`:

```yaml
services:
  varrodetector:
    environment:
      VD_AUTH: "1"
      VD_COOKIE_SECURE: "1"   # when a proxy in front serves HTTPS
```

or, running it directly:

```bash
VD_AUTH=1 python web/app.py
```

The startup banner says which mode the server came up in:

```
VarroDetector browser interface
  listening on   http://0.0.0.0:7860
  accounts       on (0 accounts, /data/auth/users.json)
                 first visit creates the administrator
```

## The first visit

The first person to open a server with no accounts gets a setup wizard and
becomes the administrator. There is no default password to change and no
account that exists before you create it — but it also means the window between
starting the server and finishing the wizard is open to whoever reaches it
first. Start the service and claim it in the same sitting, or keep the port
closed until you have.

## Roles

There are two, which is all a counting tool needs:

| Role | May do |
| --- | --- |
| **User** | Everything the interface does: upload, analyse, edit boxes, thresholds, string detection, ROIs, save runs, download them. Their own account: e-mail address, password. |
| **Administrator** | All of the above, plus: create accounts, invite people by e-mail, revoke invitations, change roles, reset a password and delete accounts. |

Two guards stop a server from being locked out of its own administration: you
cannot delete your own account, and you cannot take the administrator role away
from yourself. Somebody else with the role has to do it, so the last
administrator can never disappear by accident.

## Managing users

Sign in as an administrator, open **👤 <your name>** in the top right, then
**👥 Users**. From there you can:

- see every account, its role, its e-mail address and when it last signed in;
- invite somebody by e-mail (see below);
- create an account outright by choosing a username and password, which is the
  quickest route when you can hand the password over in person;
- switch an account between *User* and *Administrator*;
- reset the password of somebody who is locked out — every session that account
  had stops working immediately;
- delete an account.

Deleting an account does **not** delete its pictures or its saved runs. Its
workspace stays under `data/work/<id>` and its runs under
`data/results/<username>/`, so nobody's unsaved counting work vanishes with a
mis-click. Remove those folders by hand once you are sure.

## Invitations by e-mail

**Users → Invite somebody by e-mail** creates a one-off link that lets somebody
choose their own username and password. The link is valid for seven days
(`VD_INVITE_TTL_HOURS`) and works once.

- With a relay configured the invitation is e-mailed, and the link is shown in
  the interface as well so it can be passed on another way if the mail bounces.
- With no relay configured — the default — the interface simply shows the link
  and you send it yourself. Nothing else about invitations depends on e-mail.

Only a hash of the token is stored, exactly as for passwords, so a copy of
`users.json` cannot be used to claim a pending invitation. Inviting the same
address again replaces the pending invitation rather than adding a second one,
and **Revoke** removes it.

If the link is opened from a different address than the service knows about
(behind a proxy, say), set `VD_PUBLIC_URL` so the invitation carries the address
people can actually reach.

## Settings

Accounts:

| Variable | Default | What it does |
| --- | --- | --- |
| `VD_AUTH` | off | `1` requires a login for everything. |
| `VD_AUTH_FILE` | `<data>/auth/users.json` | Where accounts and invitations are stored. |
| `VD_SESSION_TTL_HOURS` | `168` | How long a sign-in lasts before it has to be repeated. |
| `VD_COOKIE_SECURE` | off | Marks the session cookie `Secure`. Set it whenever the service is reached over HTTPS. |
| `VD_MIN_PASSWORD_LENGTH` | `10` | Shortest password accepted. |
| `VD_LOGIN_ATTEMPTS` | `10` | Failed sign-ins allowed per client address per 15 minutes. |
| `VD_INVITE_TTL_HOURS` | `168` | How long an invitation link stays valid. |
| `VD_TRUST_PROXY` | off | Take the client address from `X-Forwarded-For`. Only set this when a proxy you control really is in front — the header is trivial to forge. |
| `VD_PUBLIC_URL` | derived from the request | Address used to build invitation links. |

Invitation e-mail (all optional):

| Variable | Default | What it does |
| --- | --- | --- |
| `VD_SMTP_ENABLED` | off | `1` turns e-mail delivery on. |
| `VD_SMTP_HOST` | – | Relay host. |
| `VD_SMTP_PORT` | `587` | Relay port. |
| `VD_SMTP_USERNAME` | – | Login for the relay; leave empty for an open internal relay. |
| `VD_SMTP_PASSWORD` | – | Password for the relay. Keep it in an `env_file` or a Docker secret, not in `compose.yaml`. |
| `VD_SMTP_TLS` | off | Implicit TLS (SMTPS, usually port 465). |
| `VD_SMTP_STARTTLS` | on | Upgrade a plain connection with STARTTLS (usually port 587). |
| `VD_SMTP_FROM` | the username | Sender address. |
| `VD_SMTP_FROM_NAME` | `VarroDetector` | Sender name. |
| `VD_SMTP_TIMEOUT_SECONDS` | `20` | How long to wait for the relay. |

## Putting it on the internet

A login is one of the things a public service needs, not all of them. Before
moving the published port off `127.0.0.1`:

1. **Terminate HTTPS in front of it** — Caddy, nginx, Traefik, a tunnel,
   anything. Session cookies and passwords cross the wire in cleartext without
   it. Then set `VD_COOKIE_SECURE=1`, so the cookie is never sent over plain
   HTTP, and `VD_TRUST_PROXY=1`, so the login throttle sees real client
   addresses instead of the proxy's.
2. **Set `VD_PUBLIC_URL`** to the address people type, so invitation links point
   at it.
3. **Give it room.** Analysis is memory-hungry and runs one picture at a time
   for the whole server: several people pressing *Analyse* at once are queued,
   not run in parallel. Each of them sees their own progress bar, but a queued
   run does sit there. A handful of beekeepers sharing a machine is what this is
   for; a public sign-up service it is not.
4. **Watch the disk.** Every account keeps its own uploaded pictures, converted
   JPGs and thumbnails under `data/work`, and its saved runs under
   `data/results`. Nothing is ever deleted automatically.
5. **Back up `users.json`** with the rest of the data volume, and keep it out of
   any bundle you hand to somebody else: it holds the password hashes and the
   cookie-signing secret.

There is no rate limit on analysis, no upload quota and no e-mail confirmation
of addresses. Everything an account can do, it can do to a machine you own —
which is why accounts are created by an administrator or by invitation, never by
self-registration.

## Where the accounts live

One JSON file on the data volume, `/data/auth/users.json` by default:

```json
{
  "version": 1,
  "secret": "…",
  "next_id": 3,
  "users": [
    {
      "id": 1,
      "username": "maxi",
      "password_hash": "pbkdf2_sha256$200000$…",
      "role": "admin",
      "email": "maxi@example.org",
      "created_at": "2026-08-03T09:12:44+00:00",
      "last_login_at": "2026-08-03T09:40:02+00:00"
    }
  ],
  "invites": []
}
```

- Passwords are salted PBKDF2-HMAC-SHA256 hashes (200 000 iterations), never the
  password itself.
- `secret` signs the session cookies. Deleting it signs everybody out;
  it is generated on first use and kept so sessions survive a restart.
- The file is written atomically and re-read when it changes, so editing it by
  hand while the server runs is safe.
- Sessions are HMAC-signed cookie tokens carrying a fingerprint of the password
  hash, which is why changing or resetting a password signs every other browser
  out at once.

All of it uses the Python standard library, so accounts add no dependency to the
container.

## Recovering a locked-out server

Nobody can sign in, or the last administrator is gone:

- **Reset everything.** Stop the container, delete `data/auth/users.json`, start
  it again: the next visit is the setup wizard once more. Workspaces and saved
  runs are untouched, and reappear under the accounts that are recreated with
  the same usernames.
- **Promote an existing account.** Stop the container, open the file, change
  that account's `"role"` to `"admin"`, start it again.
- **Turn accounts off again.** Remove `VD_AUTH` and bind the port back to
  `127.0.0.1`. The anonymous workspace is a different folder, so the pictures
  inside the accounts are not lost — they are simply not reachable until
  accounts are switched back on.

## The API

Everything the interface does is an ordinary HTTP call carrying the session
cookie. Endpoints marked *admin* answer `403` to a signed-in user and `401` to
nobody at all; all of them answer `404` when `VD_AUTH` is off, so an installation
without accounts looks like one that never had the feature.

| Method | Path | Who | What |
| --- | --- | --- | --- |
| `GET` | `/api/auth/status` | anybody | Whether accounts are on, whether setup is needed, who is signed in. |
| `POST` | `/api/auth/setup` | anybody, once | Create the first administrator. |
| `POST` | `/api/auth/login` | anybody | Sign in. Throttled per client address. |
| `POST` | `/api/auth/logout` | anybody | Sign out. |
| `POST` | `/api/auth/password` | signed in | Change your own password (needs the current one). |
| `POST` | `/api/auth/email` | signed in | Set or clear your own contact address. |
| `GET` | `/api/auth/users` | admin | List the accounts. |
| `POST` | `/api/auth/users` | admin | Create an account. |
| `PATCH` | `/api/auth/users/{id}` | admin | Change a role. |
| `POST` | `/api/auth/users/{id}/password` | admin | Reset somebody's password. |
| `DELETE` | `/api/auth/users/{id}` | admin | Delete an account. |
| `GET` | `/api/auth/invites` | admin | List pending invitations. |
| `POST` | `/api/auth/invites` | admin | Invite by e-mail; returns the link. |
| `DELETE` | `/api/auth/invites/{id}` | admin | Revoke an invitation. |
| `GET` | `/api/auth/invite/{token}` | anybody | What an invitation is for, before accepting it. |
| `POST` | `/api/auth/invite/accept` | anybody | Turn an invitation into an account and sign in. |

Every other `/api/…` endpoint requires a session once accounts are on and
answers `401` without one. The browser interface treats that `401` as "your
session ended" and puts the sign-in screen back up.

## What this is not

- **Not a tenant boundary against a determined attacker.** Workspaces and saved
  runs are kept apart per account, but everybody shares one process, one model
  and one disk. Give accounts to people you would give a login to.
- **Not self-service.** There is no public sign-up, no password-reset mail and
  no e-mail verification. An administrator creates or invites, and resets
  passwords.
- **Not multi-worker.** The accounts file is guarded within one process. Run the
  container as it ships — a single Uvicorn process — rather than behind several
  workers.

## Tests

The account handling is tested on its own, without the detection stack:

```bash
pip install fastapi httpx
python web/test_auth.py
```

23 tests cover the setup wizard, sign-in and throttling, session invalidation on
a password change, the role and last-administrator guards, and the invitation
lifecycle.
