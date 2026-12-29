import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import dotenv_values, load_dotenv

from utils.schedule import parse_hhmm

# The .env file next to this module. Bare-metal installs keep all their
# settings here, regardless of the process's current working directory.
ENV_PATH = Path(__file__).resolve().parent / ".env"

# Docker passes .env through Compose's env_file, so there is no file inside
# the container to edit, and anything written to /app is lost when the
# container is recreated. The dashboard's settings live on the /config
# volume instead. TELEFIN_SETTINGS_FILE exists so tests can point it elsewhere.
IN_DOCKER = bool(os.getenv("TELEFIN_DOCKER"))
SETTINGS_PATH = (
    Path(os.getenv("TELEFIN_SETTINGS_FILE", "/config/settings.env"))
    if IN_DOCKER
    else ENV_PATH
)

# The container depends on these (the session and database must stay on the
# volume, and the port is tied to the port mapping and healthcheck), so in
# Docker they come only from the image/Compose, never from the settings file.
DOCKER_LOCKED_KEYS = frozenset({"SESSION_NAME", "DB_PATH", "WEB_HOST", "WEB_PORT"})
LOCKED_KEYS = DOCKER_LOCKED_KEYS if IN_DOCKER else frozenset()

# Defaults for every setting, as strings the way they would appear in .env.
# Config.from_env() and the dashboard's Settings page both read these, so an
# unset (or blank) setting means the same thing in both places.
DEFAULTS = {
    "TELEGRAM_API_ID": "",
    "TELEGRAM_API_HASH": "",
    "ALLOWED_USERS": "",
    "WATCH_CHAT": "me",
    "SESSION_NAME": "userbot_session",
    "DOWNLOAD_DIR": "/srv/media/incoming",
    "DB_PATH": "telefin.db",
    "MAX_CONCURRENT_DOWNLOADS": "1",
    "PROGRESS_INTERVAL": "5",
    "MAX_DOWNLOAD_RETRIES": "3",
    "RETRY_BACKOFF_SECONDS": "10",
    "NOTIFY_INTERVAL_MINUTES": "60",
    "RETENTION_DAYS": "0",
    "WEB_ENABLED": "true",
    "WEB_HOST": "0.0.0.0",
    "WEB_PORT": "8420",
    "MAX_DOWNLOAD_SPEED_KBPS": "0",
    "UPDATE_CHECK": "true",
    "LOG_LEVEL": "INFO",
    "LOG_MAX_BYTES": str(10 * 1024 * 1024),
    "LOG_BACKUP_COUNT": "5",
}


def make_private(path: Path) -> None:
    # Creates path as an empty 0600 file if it doesn't exist (O_EXCL with
    # mode 0600, so there is no moment it is readable by others), and
    # tightens an existing one.
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass

    os.chmod(path, 0o600)


def apply_settings_file(path: Path, environ=os.environ, locked=DOCKER_LOCKED_KEYS) -> None:
    # Docker only: values saved from the dashboard override what Compose
    # passed in, so a save actually takes effect after a restart. Blank
    # values are applied too -- that is how a user clears an optional
    # setting such as an API key that Compose's .env still provides.
    for key, value in dotenv_values(path).items():
        if key in locked or value is None:
            continue

        environ[key] = value


# The environment as the process received it, before .env or settings.env
# were loaded into it. The updater restarts with this, so the new process
# reads those files afresh.
ORIGINAL_ENVIRON = dict(os.environ)

# Load settings once, at import time. Bare metal: .env fills in whatever the
# process environment doesn't already set. Docker: the same (nothing, unless
# someone mounted an .env into /app), then the dashboard's settings file on
# top. With no settings file, Docker starts exactly as it always has.
load_dotenv(ENV_PATH)

if IN_DOCKER and SETTINGS_PATH.is_file():
    # Files saved by earlier versions were created 0644.
    try:
        make_private(SETTINGS_PATH)
    except OSError:
        pass
    apply_settings_file(SETTINGS_PATH)

# Default set of video extensions we are willing to download.
DEFAULT_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".mov",
    ".wmv", ".flv", ".webm", ".m4v",
}
DEFAULTS["ALLOWED_EXTENSIONS"] = ",".join(sorted(e.lstrip(".") for e in DEFAULT_EXTENSIONS))

def _get_str(env, name: str) -> str:
    # A blank value counts as unset, so a line like SESSION_NAME= falls back
    # to the default instead of handing an empty string on (Telethon then
    # uses an in-memory session, SQLite a temporary database).
    raw = (env.get(name) or "").strip()
    return raw or DEFAULTS.get(name, "")

def _get_optional(env, name: str) -> str | None:
    return (env.get(name) or "").strip() or None

def _get_bool(env, name: str, default: bool) -> bool:
    raw = env.get(name)

    if raw is None or not raw.strip():
        return default

    return raw.strip().lower() in ("1", "true", "yes", "on")

def _get_int(env, name: str, default: int) -> int:
    raw = env.get(name)

    if raw is None or not raw.strip():
        return default

    try:
        return int(raw)
    except ValueError:
        return default

def _get_time(env, name: str) -> str | None:
    # HH:MM (24h), or None when unset/invalid so a typo can't lock
    # downloads out forever.
    raw = (env.get(name) or "").strip()

    return raw if parse_hhmm(raw) is not None else None

def _parse_extensions(raw: str) -> set[str]:
    extensions = set()

    for item in raw.split(","):
        item = item.strip().lower()

        if not item:
            continue

        if not item.startswith("."):
            item = "." + item

        extensions.add(item)

    return extensions or set(DEFAULT_EXTENSIONS)

def _parse_chats(raw: str) -> list:
    # WATCH_CHAT may name one or more sources, comma separated:
    #   "me"                    -> your own Saved Messages
    #   "-1001234567890"        -> a (super)group / channel, by numeric ID
    #   "@somegroup"            -> a public username
    #   "me,-1001234567890"     -> watch both at once
    # Numeric entries must become ints, otherwise Telethon treats them as
    # usernames and fails to resolve the group.
    chats: list = []

    for item in raw.split(","):
        item = item.strip()

        if not item:
            continue

        if re.fullmatch(r"-?\d+", item):
            chats.append(int(item))
        else:
            chats.append(item)

    return chats or ["me"]

@dataclass
class Config:
    # Telegram
    api_id: int
    api_hash: str
    session_name: str
    watch_chats: list
    allowed_users: list[int]

    # Storage
    download_dir: str
    download_dir_movies: str | None
    download_dir_tv: str | None
    db_path: str

    # Downloads
    allowed_extensions: set[str]
    max_concurrent_downloads: int
    progress_interval: int
    max_download_retries: int
    retry_backoff_seconds: int

    # Sonarr / Radarr
    sonarr_url: str | None
    sonarr_api_key: str | None
    radarr_url: str | None
    radarr_api_key: str | None
    notify_interval_minutes: int
    retention_days: int

    # Web dashboard
    web_enabled: bool
    web_host: str
    web_port: int
    web_username: str | None
    web_password: str | None

    # Download window / bandwidth. Defaults keep the old behaviour
    # (download any time, unlimited speed).
    download_window_start: str | None = None
    download_window_end: str | None = None
    max_download_speed_kbps: int = 0

    # Ask GitHub for new releases (shown on the dashboard's Updates page).
    update_check: bool = True

    @classmethod
    def from_env(cls, environ=None) -> "Config":
        # environ defaults to the process environment; the Settings page
        # passes a proposed one to check a save before writing it.
        env = os.environ if environ is None else environ
        raw_extensions = env.get("ALLOWED_EXTENSIONS", "")
        num = lambda name: _get_int(env, name, int(DEFAULTS[name]))

        return cls(
            api_id=_get_int(env, "TELEGRAM_API_ID", 0),
            api_hash=_get_str(env, "TELEGRAM_API_HASH"),
            session_name=_get_str(env, "SESSION_NAME"),
            watch_chats=_parse_chats(_get_str(env, "WATCH_CHAT")),
            allowed_users=_parse_users(env.get("ALLOWED_USERS", "")),
            download_dir=_get_str(env, "DOWNLOAD_DIR"),
            download_dir_movies=_get_optional(env, "DOWNLOAD_DIR_MOVIES"),
            download_dir_tv=_get_optional(env, "DOWNLOAD_DIR_TV"),
            db_path=_get_str(env, "DB_PATH"),
            allowed_extensions=(
                _parse_extensions(raw_extensions)
                if raw_extensions
                else set(DEFAULT_EXTENSIONS)
            ),
            max_concurrent_downloads=num("MAX_CONCURRENT_DOWNLOADS"),
            progress_interval=num("PROGRESS_INTERVAL"),
            max_download_retries=num("MAX_DOWNLOAD_RETRIES"),
            retry_backoff_seconds=num("RETRY_BACKOFF_SECONDS"),
            sonarr_url=_get_optional(env, "SONARR_URL"),
            sonarr_api_key=_get_optional(env, "SONARR_API_KEY"),
            radarr_url=_get_optional(env, "RADARR_URL"),
            radarr_api_key=_get_optional(env, "RADARR_API_KEY"),
            notify_interval_minutes=num("NOTIFY_INTERVAL_MINUTES"),
            retention_days=num("RETENTION_DAYS"),
            web_enabled=_get_bool(env, "WEB_ENABLED", True),
            web_host=_get_str(env, "WEB_HOST"),
            web_port=num("WEB_PORT"),
            web_username=env.get("WEB_USERNAME") or None,
            web_password=env.get("WEB_PASSWORD") or None,
            download_window_start=_get_time(env, "DOWNLOAD_WINDOW_START"),
            download_window_end=_get_time(env, "DOWNLOAD_WINDOW_END"),
            max_download_speed_kbps=max(0, num("MAX_DOWNLOAD_SPEED_KBPS")),
            update_check=_get_bool(env, "UPDATE_CHECK", True),
        )

    def download_dir_for(self, media_type: str) -> str:
        # media_type is "tv" or "movie" (see detect_media_type). Falls back
        # to the shared DOWNLOAD_DIR when a per-type override isn't set, so
        # single-drive setups keep working unchanged.
        if media_type == "tv" and self.download_dir_tv:
            return self.download_dir_tv

        if media_type == "movie" and self.download_dir_movies:
            return self.download_dir_movies

        return self.download_dir

    def all_download_dirs(self) -> list[str]:
        return [
            d for d in (
                self.download_dir, self.download_dir_movies, self.download_dir_tv,
            )
            if d
        ]

    def problems(self, require_users: bool = False) -> list[str]:
        # Settings that would stop TeleFin from starting (validate() raises
        # on them at startup; the Settings page refuses to save them).
        problems = []

        if not self.api_id or not self.api_hash:
            problems.append(
                "TELEGRAM_API_ID / TELEGRAM_API_HASH are missing. Get them "
                "from https://my.telegram.org (API development tools) and "
                "put them in your .env file."
            )

        if require_users and not self.allowed_users:
            problems.append(
                "ALLOWED_USERS is empty, so every message would be ignored. "
                "Message https://t.me/userinfobot on Telegram to get your "
                "numeric user ID and set ALLOWED_USERS=<that id> in .env."
            )

        if bool(self.download_window_start) != bool(self.download_window_end):
            problems.append(
                "DOWNLOAD_WINDOW_START and DOWNLOAD_WINDOW_END must both be "
                "set (as HH:MM) or both be blank."
            )

        if self.web_enabled and not 1 <= self.web_port <= 65535:
            problems.append(
                f"WEB_PORT must be between 1 and 65535, got {self.web_port}."
            )

        return problems

    def auth_half_configured(self) -> bool:
        # Only one of WEB_USERNAME / WEB_PASSWORD set leaves the dashboard
        # open, which is easy to miss.
        return bool(self.web_username) != bool(self.web_password)

    def validate(self, require_users: bool = False) -> None:
        problems = self.problems(require_users)

        if problems:
            raise ValueError("\n".join(f"- {p}" for p in problems))

def _parse_users(raw: str) -> list[int]:
    users = []

    for user_id in raw.split(","):
        user_id = user_id.strip()

        if not user_id:
            continue

        try:
            users.append(int(user_id))
        except ValueError:
            continue

    return users
