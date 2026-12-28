# Server for custom themes

A single Python program ([`app.py`](app.py)), standard library only plus `jsonschema`.
It takes themes from Display Engine, validates them and shows them in a dashboard for
manual approval. Approved themes are written into this repository.

```
Display Engine ──(GitHub login, upload)──▶ Server ──(after approval)──▶ GitHub repository
                                            ▲                             │
                              Administration: /admin              index.json → "Discover"
```

- Display Engine: `POST /api/submissions` (upload), `GET /api/submissions` (own submissions),
  `GET /api/config`.
- Dashboard: `/admin`. Login with GitHub, only names from `ADMINS`. Shows preview, every
  file (images, videos, sounds), all texts and `theme.json`. Buttons **Approve**, **Reject**
  (with reason) and **Block**.
- After a decision the uploaded file is deleted on the server; only the metadata
  remains.

## 1. GitHub OAuth App

GitHub → *Settings* → *Developer settings* → *OAuth Apps* → *New OAuth App*:

| Field | Value |
|---|---|
| Application name | Display Engine |
| Homepage URL | `https://github.com/VeridonNetzwerk/display-engine` |
| Authorization callback URL | `https://themes.example.org/admin/callback` |
| **Enable Device Flow** | check it |

Then *Generate a new client secret*. The **Client ID** goes into `GITHUB_CLIENT_ID`, the
secret into `GITHUB_CLIENT_SECRET`.

The Client ID is not secret. Display Engine queries it from the server (`/api/config`), so it
does not have to be built into the program. The app requests no permissions (empty
scope), it only reads the public name.

## 2. Bot token

GitHub → *Settings* → *Developer settings* → *Personal access tokens* → *Fine-grained tokens* →
*Generate new token*:

- *Repository access*: **Only select repositories** → `display-engine-themes`
- *Permissions* → *Repository permissions* → **Contents: Read and write** (Metadata: read
  is set automatically). Nothing else.
- Set an expiration date and renew it in time. If the token expires, only publishing fails;
  nothing is lost.

The token goes into `GITHUB_BOT_TOKEN`.

## 3. Hosting (example: Pterodactyl)

The server runs anywhere Python 3 runs. As an example, a Pterodactyl server with a generic
**Python egg** (e.g. "Python Generic" from the Pelican-/Parkervcp eggs). The names of the egg
variables may differ depending on the version; what is meant is:

| Egg variable | Value |
|---|---|
| Git Repo Address (`GIT_ADDRESS`) | `https://github.com/VeridonNetzwerk/display-engine-themes` |
| Install Branch (`BRANCH`) | `main` |
| Auto Update (`AUTO_UPDATE`) | `1`. Fetches the latest version at startup |
| App py file (`PY_FILE`) | `server/app.py` |
| Requirements file (`REQUIREMENTS_FILE`) | `server/requirements.txt` |

- **Port:** The server listens on the assigned port (`SERVER_PORT` is set by Pterodactyl itself).
- **Resources:** 256 MB RAM and 1 CPU are enough. Storage: space for the pending themes
  (at most `MAX_PENDING_TOTAL` × `MAX_UPLOAD_MB`, i.e. 5 GB with the specified settings).
- **Repository disk space:** Under Pterodactyl the server removes themes, preview images and their
  Git history from the container after the first start (`server/slim.py`) and no longer downloads
  them on later updates either. For rules and duplicate detection it keeps small excerpts in
  `data/katalog/`. To disable: `SLIM_CHECKOUT=0`.
- **Settings:** Pterodactyl only passes the egg's variables into the container. Therefore copy
  `server/server.env.example` in the file manager as **`server.env`** into the main folder
  (next to `README.md`) and fill it out. The file is listed in `.gitignore`, so a `git pull`
  leaves it alone.
- **Data:** in `data/` (submissions, ban list, sessions, ratings in `votes.json`, reports in
  `reports.json`). Back up this folder; without it pending submissions and bans are gone, but the
  published themes are on GitHub anyway.

On startup the server writes to the console which settings are missing. Without
`GITHUB_CLIENT_ID` or `GITHUB_BOT_TOKEN`, `/api/config` reports "not configured", and
Display Engine shows this to the user.

### Security on a shared server

- The container only sees its own folder, not the rest of the server.
- The server does not execute anything from uploaded themes: it reads the ZIP, checks the files
  by their content and stores it unchanged. Videos and images are only displayed in the dashboard,
  with a Content-Security-Policy that forbids scripts.
- Uploads are limited to `MAX_UPLOAD_MB`; without GitHub login nothing is accepted.

## 4. HTTPS and address

Display Engine only speaks HTTPS. The Python server itself cannot do HTTPS. In front of it there
needs to be a reverse proxy that holds the certificate:

1. **DNS:** your address (here `themes.example.org`) as an A record pointing to the public IP of
   the server (or as a CNAME to a name that already points there).
2. **Proxy** on the server itself (not in the container), e.g. Caddy, which fetches certificates
   itself:

   ```
   themes.example.org {
       reverse_proxy 127.0.0.1:<Pterodactyl-Port>
       request_body {
           max_size 30MB
       }
   }
   ```

   or nginx (certificate e.g. with certbot):

   ```nginx
   server {
       listen 443 ssl;
       server_name themes.example.org;
       ssl_certificate     /etc/letsencrypt/live/themes.example.org/fullchain.pem;
       ssl_certificate_key /etc/letsencrypt/live/themes.example.org/privkey.pem;
       client_max_body_size 30m;
       location / {
           proxy_pass http://127.0.0.1:<Pterodactyl-Port>;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $remote_addr;
           proxy_request_buffering on;
       }
   }
   ```

   If nginx is already running on the server, one additional `server` block is enough.
3. Alternatively a **Cloudflare Tunnel** (`cloudflared`), if port 443 is not directly reachable.
   Then nothing has to be opened on the router. Note: Cloudflare (free tier) only allows
   uploads up to 100 MB; that is sufficient.
4. In `server.env`: `PUBLIC_URL=https://themes.example.org` and `TRUST_PROXY=1`.
   Set `TRUST_PROXY=1` only if the container's port is **not** directly reachable from the
   internet, otherwise someone could spoof their IP. The IP is in any case only hashed and
   truncated when stored on submission; the limits count per GitHub account.

Check: `https://themes.example.org/api/health` must return `"ok": true`, then
open `https://themes.example.org/admin` and log in with GitHub.

## Other address

Display Engine queries the address that was baked in at build time. A separate build can bake in
a different address: set the environment variable `DE_SHARE_URL` at build time.

## Test locally

```
pip install -r server/requirements.txt
PUBLIC_URL=http://127.0.0.1:8080 python server/app.py
```

Without real GitHub data the server starts, but reports "not set up".

## Votes

`GET /api/votes` returns for each theme `[Likes, Dislikes, Likes of the last 30 days,
Dislikes of the last 30 days]` (for "Trending"); with `Authorization: Bearer …`
it also includes your own votes. `POST /api/votes` with `{"theme": "<id>", "vote": 1 | -1 | 0}` sets
or removes your own vote. Voting is only possible when logged in, not with a suspended account, and
only from `MIN_ACCOUNT_DAYS` account age onwards (as with submitting), at most 300 votes per hour and
per account, and only for published themes. Stored per theme is only the GitHub account ID with
its vote.

## Displays

For a display that has never been checked with Display Engine, the app asks once whether everything
looks correct (`GET /api/displays?model=…` says whether it should still ask: up to three
answers per model). The answer is submitted via `POST /api/displays` without an account and appears in the dashboard
under "Displays" (`data/displays.json`).

Against abuse: An answer does not mark anything as checked on its own. Per address (per /64 for IPv6)
one entry per model counts and at most three models; "Discard answers" opens the question again. Whether a display was actually connected cannot be verified by the server.

## Reports

In "Discover" you can report a theme. `POST /api/reports` with
`{"theme": "<id>", "reason": "copyright" | "offensive" | "broken" | "spam" | "other", "text": "…"}`
(text at most 500 characters, required for `other`). Login is optional (`Authorization: Bearer`);
banned accounts may not report. Per IP 20 reports per hour, per IP or account and theme
one open report counts.

In the dashboard under "Reports": **Resolve** closes the reports, the theme stays.
**Remove theme** deletes the file, preview and `meta/<id>.json` in one commit; the catalog
is rebuilt afterwards by the workflow.

## Bans

When banning you choose the duration (1 hour, 1 day, 1 week, 30 days or permanent). Expired
bans no longer apply; in the overview you can unban accounts early.

## Discord

Optionally two webhooks in `server.env` (never into the repository):

- `DISCORD_WEBHOOK_THEMES`: new submissions (with link to the dashboard, without image), published themes and changed catalog entries.
- `DISCORD_WEBHOOK_REPORTS`: new reports and removed themes.

Only addresses `https://discord.com/api/webhooks/…` are allowed. The messages mention nobody.

## Anonymous numbers

`POST /api/stats` with `{"theme": "<id>", "event": "download" | "fav" | "unfav", "client": "<32 hex characters>"}`.
`client` is a random identifier of the installation (not an account); only a
truncated hash of it is stored in `stats.json`. `GET /api/votes` returns the numbers as
`"stats": {"<id>": [Downloads, Favorites]}`. Can be switched off in the app.

## Automatic checks

**Fixed rules** (`tools/rules.py`) run on the server without AI. Every submission shows "Rules: pass",
"uncertain" or "problem" with a reason; the "Catalog" page checks all published themes.
Without server: `python tools/rules.py`.

**Image check** (`tools/worker.py`, optional) runs on your own PC with a local AI (Magnitude) and looks for
hardware names, texts and figures contained in the image. It determines figures in three attempts with
cross-checking; what it does not know, it reports as uncertain. It also compares the images of all themes and reports duplicates.

1. On the PC: `python tools/worker.py --einrichten`. This stores the key in the Windows vault and shows a
   line `WORKER_KEY=…`.
2. Enter this line in `server.env` and restart the server.
3. On the PC: `python tools/worker.py`. Pending submissions come first, then the catalog.

The key only allows `/api/worker/next`, `/theme` and `/report`: fetching themes and submitting reports. Dashboard,
approval and account data are not reachable with it. New key: repeat steps 1 and 2; the old one then no longer works. A human must always make the decision.

Tests: `python server/test_app.py`
