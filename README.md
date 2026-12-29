# TeleFin

## Telegram → Sonarr/Radarr → Jellyfin

A Telegram **userbot** that watches for forwarded media files and automatically imports them into your Jellyfin media stack. Uses the full Telegram client API (MTProto via Telethon), so there is **no file size limit**, works with files up to 4 GB.

---

## Why a Userbot and Not a Bot?

Standard Telegram bots are limited to **20 MB** per file transfer. Since movie and TV show files are much above that size, a regular bot cannot download them.
So, this project uses a **userbot**; a script that logs into your personal Telegram account using the official MTProto API. This gives it the same file access as the regular Telegram app, with a 4 GB limit per file.

---

## Features

- Forward any video file to yourself on Telegram
- Downloads files directly to your server with no size limit
- **Download queue** — files are processed in order, with a configurable concurrency limit instead of racing for bandwidth
- **Live progress** — a progress bar with speed and ETA, both in your Telegram chat and on the web dashboard
- **Web dashboard** (Sonarr/Radarr style) — active queue, history, stats, retry/cancel/remove, live over WebSocket
- **Settings page in the dashboard** — reconfigure Sonarr/Radarr, watch chat, download directories, retry/notify/retention tuning and more without SSH-ing in to edit `.env` by hand
- **Separate movie/TV download directories** (optional) — point each at a different drive/mount so imports are an instant same-disk rename instead of a slow cross-disk copy
- **SQLite history** — every download is recorded; survives restarts
- **Duplicate detection** — a file you already downloaded (or that is already in the queue) is skipped, matched on name and size and aware of movies vs. TV; different files that share a name both download, side by side as `name.mp4` and `name (1).mp4`
- **Crash-safe** — after a restart, queued files resume in order; a download that was mid-transfer is marked failed and can be retried from the dashboard; one that had finished but not yet been handed to Sonarr/Radarr is marked completed; orphaned partial downloads are swept on startup
- **Automatic retry** with backoff on transient failures, including Telegram rate-limit (flood-wait) handling
- **Periodic re-notify** — if Sonarr/Radarr didn't pick up a completed download (e.g. it wasn't requested through Seerr/Overseerr), TeleFin automatically re-announces it on an interval, plus a manual "notify" button per item
- **Optional history retention** — auto-delete old completed/failed records after N days
- **Per-drive disk space** shown right in the dashboard sidebar
- **Pause / resume and priority** — pause the queue from the dashboard, or move a queued item to the top
- **Download window and speed limit** — only start downloads during set hours (e.g. overnight) and cap bandwidth per download
- **Import status** — completed downloads show *Imported* or *Awaiting import*, confirmed against Sonarr/Radarr's history (or inferred from the file leaving the download folder, which is re-checked if the file reappears, e.g. after a drive is remounted)
- **Login page** — set `WEB_USERNAME`/`WEB_PASSWORD` for a Sonarr-style sign-in with a session cookie, Sign out button and lockout after repeated failed attempts
- **Updates page** (System → Updates) — current version, release notes and an update badge; one-click install for git/systemd installs, copy-paste command for Docker
- Restricts downloads to allowed Telegram user IDs
- Auto-detects media type and triggers:
  - Sonarr for TV shows (`S01E01` / `1x01` naming)
  - Radarr for movies
- Jellyfin picks up new files automatically
- Runs as a `systemd` service or in Docker
- Tested on Proxmox Ubuntu LXC

---

## Architecture

```text
Telegram (forward file to Saved Messages)
   ↓
Userbot — Telethon  ──►  enqueue job (SQLite)
   ↓                          │
Download worker(s)  ◄─────────┘
   │  progress ──►  Telegram message + Web dashboard (WebSocket)
   ↓
/srv/media/incoming
   ↓
Sonarr (TV) / Radarr (Movies)
   ↓
/srv/media/tv or /srv/media/movies
   ↓
Jellyfin auto detects
```

Everything runs in **one Python process**: the Telethon userbot, the download
queue, and the FastAPI web dashboard all share a single asyncio event loop.

### Project layout

```text
telefin/
├── main.py          entrypoint — wires bot + queue + web into one loop
├── config.py        environment configuration
├── bot.py           Telethon client + new-message handler (enqueues jobs)
├── worker.py        download queue + workers + progress
├── db.py            SQLite (queue + history)
├── events.py        in-process pub/sub for live updates
├── webapp.py        FastAPI REST + WebSocket
├── web/             dashboard (static HTML/CSS/JS, no build step)
└── utils/           sonarr / radarr triggers, helpers
```

---

## Running with Docker (recommended)

The whole stack ships as a single container. A `docker-compose.yml` is
included at the repo root, and builds the image locally by default. To use
the pre-built image from Docker Hub instead (faster, no local build step),
edit `docker-compose.yml` and replace the `build: .` line with
`image: xherxn/telefin:latest`.

### 1. Configure

```bash
cp .env.example .env
nano .env          # fill in API creds, ALLOWED_USERS, *arr keys
```

Two things that matter for Docker specifically:

- **`DOWNLOAD_DIR`** must be a path that is (a) mounted into the container and
  (b) the exact same path Sonarr/Radarr see. Otherwise the scan trigger points
  at a directory they can't find. With the default `/srv/media` mount, use
  something like `DOWNLOAD_DIR=/srv/media/incoming`.
- **`SONARR_URL` / `RADARR_URL`** — if the \*arr apps run directly on the host,
  address them as `http://host.docker.internal:8989` (the Compose file already
  wires up `host.docker.internal`). If they run in Docker too, use their
  service names on a shared network instead.

The session file and SQLite database are stored on the `./config` volume, so
they survive rebuilds. You don't set `SESSION_NAME`/`DB_PATH` for Docker —
Compose points them at `/config` automatically.

Changes made later on the dashboard's **Settings** page are saved to
`./config/settings.env` (on the volume, so they survive `docker compose up
--build` and container recreation), not to `.env`. At startup, a value in
`settings.env` **wins** over the same value from `.env`/Compose. Without a
`settings.env` (the default), the container uses `.env` and Compose exactly
as before. To undo a dashboard change, delete its line from
`./config/settings.env` (or the whole file) and restart. `SESSION_NAME`,
`DB_PATH`, `WEB_HOST` and `WEB_PORT` are fixed by the container and shown
read-only on the Settings page; change `WEB_PORT` in `docker-compose.yml`
(together with the port mapping) if you need to.

### 2. One-time Telegram login

Telethon needs an interactive login once to create the session file. Run the
helper (it prompts for your phone number and the code Telegram sends):

```bash
docker compose run --rm telefin python login.py
```

You only ever do this once — the session lands in `./config`.

### 3. Start

```bash
docker compose up -d
```

Dashboard: `http://YOUR_SERVER_IP:8420`. Logs: `docker compose logs -f`.

To update after pulling changes: `docker compose up -d --build`.

The dashboard's **Updates** page shows when a new release is out. For the
Docker Hub image, run `docker compose pull && docker compose up -d`. (A
container can't safely replace itself, so Docker installs update this way.)
Local `build: .` images report their version as `dev` and can't be compared.

On a bare-metal install the Updates page has an **Install** button: it
fast-forwards your branch to the release tag (so a later `git pull` still
works), installs that release's requirements and restarts, rolling back the
code and the previous requirements if anything fails. It never discards
commits: if your branch has commits that aren't in the release, it refuses
and you update with git instead. It's only offered when `WEB_USERNAME`/`WEB_PASSWORD` are set,
and it waits until no downloads are active. Set `UPDATE_CHECK=false` to stop
TeleFin contacting GitHub.

> Prefer a bare-metal / systemd install instead? Skip this section and follow
> the manual steps below.

---

## Requirements

- Python 3.10+
- `python3.12-venv` (on Debian/Ubuntu)
- Sonarr
- Radarr
- Jellyfin
- Telegram account
- Telegram API credentials (find from my.telegram.org)

### Recommended media folder layout

```text
/srv/media/
├── incoming/
├── movies/
└── tv/
```

---

## Step 1 — Get Telegram API Credentials

1. Go to **https://my.telegram.org**
2. Log in with your phone number
3. Click **"API development tools"**
4. Fill in the form; app name and platform can be anything
5. Save your `api_id` (a number) and `api_hash` (a long string)

---

## Step 2 — Get Your Telegram User ID

Message this bot on Telegram: **https://t.me/userinfobot**

Save your numeric user ID, for example `123456789`.

---

## Step 3 — Clone the Repository

```bash
git clone https://github.com/mdsherinoff/telefin.git /opt/telefin
```

---

## Step 4 — Install Python venv

```bash
apt install python3.12-venv -y
```

---

## Step 5 — Create Virtual Environment and Install Dependencies

```bash
cd /opt/telefin
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

---

## Step 6 — Create .env

Copy the example file and fill in your values:

```bash
cd /opt/telefin
cp .env.example .env
nano .env
```

The required values:

```env
TELEGRAM_API_ID=your_api_id_here
TELEGRAM_API_HASH=your_api_hash_here

ALLOWED_USERS=123456789

DOWNLOAD_DIR=/srv/media/incoming

SONARR_URL=http://localhost:8989
SONARR_API_KEY=your_sonarr_api_key

RADARR_URL=http://localhost:7878
RADARR_API_KEY=your_radarr_api_key
```

Everything else in `.env.example` (retry/backoff tuning, re-notify interval,
history retention, log rotation, and the optional `DOWNLOAD_DIR_MOVIES` /
`DOWNLOAD_DIR_TV` split for running movies and TV shows off separate
drives) has a sensible default — leave it alone for now. Once TeleFin is
running, all of it can be changed from **Dashboard → Settings** instead of
editing this file again (see [Settings Page](#settings-page) below).

---

## Step 7 — Create Media Directories

```bash
mkdir -p /srv/media/incoming /srv/media/movies /srv/media/tv
```

---

## Step 8 — First Run (Interactive Login)

The first run requires an interactive login. Telethon will ask for your phone number and the confirmation code Telegram sends you. **This only needs to be done once.**

```bash
cd /opt/telefin
source venv/bin/activate
python main.py
```

You will see:

```text
Please enter your phone number: +31612345678
Please enter the code you received: 12345
Signed in successfully as Your Name
```

After login, a `userbot_session.session` file is created in the project folder. This stores your authentication, **do not delete it** or you will need to log in again.

Once signed in, stop the process with `Ctrl+C` and move on to the next step.

---

## Step 9 — Install systemd Service

Copy the service file:

```bash
cp /opt/telefin/services/telefin.service /etc/systemd/system/telefin.service
```

The service file has `User=root` set and expects the repo at `/opt/telefin`. If you cloned somewhere else or want to run as a different user, edit it first:

```bash
nano /etc/systemd/system/telefin.service
```

Enable and start:

```bash
systemctl daemon-reload
systemctl enable telefin
systemctl start telefin
```

Check it is running:

```bash
systemctl status telefin
```

View live logs:

```bash
journalctl -u telefin -f
```

---

## Web Dashboard

Once the service is running, open:

```text
http://YOUR_SERVER_IP:8420
```

You get a Sonarr/Radarr-style interface (dark theme, sidebar navigation,
flat table) with:

- **Queue** — files currently downloading, with live progress, speed and ETA;
  cancel a queued or in-progress download without losing its history
- **History** — everything downloaded, with the Sonarr/Radarr result and a
  manual **Notify** button to re-announce a completed download that Sonarr/
  Radarr never picked up
- **Failed** — anything that errored, with a one-click **Retry**
- **Settings** — see below
- Live stats (active / completed / failed / total downloaded) and free space
  per configured drive
- Filename filter box and live page counters

The dashboard updates in real time over a WebSocket — no refreshing needed.

### Optional: protect the dashboard

For access beyond your LAN, set **both** HTTP Basic auth credentials in `.env`:

```env
WEB_USERNAME=admin
WEB_PASSWORD=a_long_random_password
```

Leave them blank for open LAN-only access. You can also change the port
(`WEB_PORT`) or disable the dashboard entirely (`WEB_ENABLED=false`).

---

## Settings Page

`Dashboard → Settings` lets you view and edit most of `.env` from the
browser instead of SSH-ing in — grouped into **Basic** (chat/watch config,
download directories, Sonarr/Radarr URLs and API keys) and an **Advanced**
section (retry/backoff, re-notify interval, history retention, log
settings, the web server's own host/port/credentials). Secret fields
(API hash, API keys, dashboard password) are masked with a show/hide
toggle.

**What it can't do:** your Telegram API credentials and the one-time
interactive login can't be set up this way — the dashboard itself doesn't
start until those are already valid in `.env` (see
[Step 6](#step-6--create-env) and [Step 8](#step-8--first-run-interactive-login)),
and the Telegram login prompt (phone number, confirmation code) only works
in a terminal. Everything else, once TeleFin is running for the first time,
is fair game from this page.

The page shows the value each setting will actually use, including the
built-in default for anything you never set. Saving writes **only the fields
you changed**, so untouched settings keep following their defaults. Clearing
an optional field (an API key, `DOWNLOAD_DIR_TV`, `LOG_FILE`, …) saves it as
blank, which turns it off; a blank required setting (such as `SESSION_NAME`
or `DB_PATH`) falls back to its default.

**Saves are checked first.** A save that would stop TeleFin from starting
(missing Telegram credentials or `ALLOWED_USERS`, only one end of the
download window, a `WEB_PORT` outside 1–65535) or would switch the login off
by leaving only one of `WEB_USERNAME`/`WEB_PASSWORD` set is refused with the
reason, and nothing is written. If the configuration already has such a
problem, saves that don't add a new one still go through, so you can fix it
one field at a time. In Docker, `settings.env` is created readable by its
owner only (mode 600), since it holds API keys and the dashboard password.

**Where it saves:** on a bare-metal install, straight to `.env` beside
`config.py` (values set in the process environment, e.g. by systemd, still
take precedence there, as they always have). In Docker, to
`./config/settings.env`, which takes precedence over `.env`/Compose — see
[Running with Docker](#running-with-docker-recommended).

**Changes require a restart.** Nothing hot-reloads — the page tells you
this after saving. Restart the same way you would after any other config
change (see [Updating](#updating) below for the exact commands).

---

## Sonarr Setup

Settings → Download Clients → enable **Completed Download Handling**

Settings → Media Management → Root Folders → add:

```text
/srv/media/tv
```

---

## Radarr Setup

Settings → Download Clients → enable **Completed Download Handling**

Settings → Media Management → Root Folders → add:

```text
/srv/media/movies
```

---

## Jellyfin Setup

Add libraries pointing to:

```text
/srv/media/movies
/srv/media/tv
```

Enable:

- Real Time Monitoring
- Library Auto Scan

---

## How to Use

1. Find a video file in any Telegram chat
2. Forward it to your **Saved Messages** (your own chat with yourself)
3. The userbot detects the file and starts downloading it to your server
4. You receive a reply in Saved Messages:

```
Download complete

Type: Movie
File: The.Movie.2024.mkv
Path: /srv/media/incoming/The.Movie.2024.mkv

Radarr notified
```

5. Sonarr or Radarr renames and moves the file, Jellyfin picks it up automatically

---

## TV Show Detection

Files are detected as TV shows if their filename matches:

```text
Show.Name.S01E01.mkv    ← matched
Show.Name.1x01.mkv      ← matched
The.Movie.2024.mkv      ← treated as movie
```

---

## Supported File Types

```text
.mkv  .mp4  .avi  .mov  .wmv  .flv  .webm  .m4v
```

---

## Updating

Updates never touch your data: the `.env`, the Telegram session file, the
SQLite database and Docker's `settings.env` are all gitignored (and on the
`./config` volume in Docker),
so they survive every update. When a new version needs new database
columns, TeleFin adds them automatically on its first start — no migration
steps needed.

### Docker

```bash
cd /opt/telefin          # wherever you cloned the repo
git pull
docker compose up -d --build
```

### systemd (bare metal)

```bash
cd /opt/telefin          # wherever you cloned the repo
git pull
venv/bin/pip install -r requirements.txt
systemctl restart telefin
```

Then check it came back up:

```bash
systemctl status telefin
journalctl -u telefin -n 30
```

Notes:

- Your existing `/etc/systemd/system/telefin.service` keeps working — updates
  don't require service file changes. (Only replace it if your paths changed.)
- If `git pull` complains about local changes you made on the server, stash
  them first with `git stash`, pull, then `git stash pop`.
- If `git pull` says *You are not currently on a branch*, an older version's
  dashboard update left the checkout on a release tag. Run
  `git checkout main` first (or just use the dashboard's Install button once,
  which moves you back onto `main`).
- Hard-refresh the dashboard afterwards (**Ctrl+Shift+R** / **Cmd+Shift+R**)
  so your browser drops the cached old CSS/JS.

---

## Uninstalling

Uninstalling never touches your media: everything in `/srv/media` (or whatever
`DOWNLOAD_DIR` and your Sonarr/Radarr/Jellyfin libraries point at) stays where
it is.

### Docker

```bash
cd /opt/telefin          # wherever you cloned the repo
docker compose down --rmi local
cd / && rm -rf /opt/telefin
```

This stops and removes the container and image. Deleting the repo folder also
deletes `./config` (the Telegram session file and download history database).

### systemd (bare metal)

```bash
systemctl disable --now telefin
rm /etc/systemd/system/telefin.service
systemctl daemon-reload
rm -rf /opt/telefin      # code, venv, session file, database
```

### Finally: log the userbot out of Telegram

Deleting the session file removes it from your server, but Telegram still
lists the login until you revoke it. In your Telegram app go to
**Settings → Devices** (or **Privacy and Security → Active Sessions**), find
the session created for TeleFin, and terminate it. Done — your account is
exactly as it was before.

---

## Troubleshooting

**The bot ignores my forwarded files.**
Almost always a wrong `ALLOWED_USERS`. It must be your _numeric_ Telegram ID
(from [@userinfobot](https://t.me/userinfobot)), not your username. Also check
you are forwarding to the chat set in `WATCH_CHAT` (default: Saved Messages)
and that the file type is in the supported list.

**Startup fails with "Configuration problem(s) found".**
The message tells you exactly which `.env` value is missing and where to get
it. Fix it and start again.

**"Sonarr scan failed" / "Radarr scan failed" after a download.**

- Wrong `SONARR_URL`/`RADARR_URL` or API key (Settings → General in each app).
- Running in Docker with the \*arr apps on the host? Use
  `http://host.docker.internal:8989`, not `localhost`.
- Path mismatch: Sonarr/Radarr must see `DOWNLOAD_DIR` at the **same path**
  TeleFin writes to. In Docker, mount the media folder identically in all
  containers.

**Telegram asks for a login code every time / session lost.**
The `.session` file was deleted or is not writable. Bare-metal: keep
`userbot_session.session` next to `main.py`. Docker: make sure the `./config`
volume exists and is writable.

**Dashboard loads but shows "reconnecting…".**
A reverse proxy in front of TeleFin must forward WebSocket upgrades for `/ws`
(for nginx: `proxy_set_header Upgrade $http_upgrade; proxy_set_header
Connection "upgrade";`).

**Downloads are slow.**
That's Telegram's server-side per-connection limit, not a bug. Keep
`MAX_CONCURRENT_DOWNLOADS=1` so a single file gets the full rate.

---

## License

MIT License

---

## Disclaimer

Only download and manage media you legally own or are authorized to access.
