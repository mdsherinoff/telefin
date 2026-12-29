import io
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import dotenv
import pytest
from fastapi.testclient import TestClient

import webapp
from config import DOCKER_LOCKED_KEYS, Config, apply_settings_file
from events import EventBus
from tests.factories import make_config
from tests.test_web_escape import APP_JS, _extract

ROOT = Path(__file__).resolve().parent.parent

# The .env from README Step 6: only the required values, nothing else.
MINIMAL_ENV = """\
TELEGRAM_API_ID=12345
TELEGRAM_API_HASH=abcdef
ALLOWED_USERS=123456789
DOWNLOAD_DIR=/srv/media/incoming
SONARR_URL=http://localhost:8989
SONARR_API_KEY=sonarrkey
RADARR_URL=http://localhost:7878
RADARR_API_KEY=radarrkey
"""


def _clear_env(monkeypatch):
    for key in webapp.SETTINGS_KEYS | {"LOG_LEVEL"}:
        monkeypatch.delenv(key, raising=False)


def _env_from_file(monkeypatch, path: Path) -> None:
    # What the next start would see: a clean environment plus the file.
    _clear_env(monkeypatch)
    for key, value in dotenv.dotenv_values(path).items():
        monkeypatch.setenv(key, value or "")


def _client(monkeypatch, settings_path: Path, locked=frozenset()) -> TestClient:
    monkeypatch.setattr(webapp, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(webapp, "LOCKED_KEYS", frozenset(locked))
    app = webapp.create_app(make_config(), database=None, bus=EventBus(), queue=None)
    return TestClient(app)


class TestBlankValuesFallBackToDefaults:
    # Files damaged by the old Settings page have lines like SESSION_NAME=''.
    def test_blank_values_use_defaults(self, monkeypatch):
        _clear_env(monkeypatch)
        for key in (
            "SESSION_NAME", "DB_PATH", "DOWNLOAD_DIR", "WEB_HOST", "WATCH_CHAT",
            "WEB_ENABLED", "UPDATE_CHECK", "WEB_PORT", "MAX_CONCURRENT_DOWNLOADS",
        ):
            monkeypatch.setenv(key, "")

        config = Config.from_env()

        assert config.session_name == "userbot_session"
        assert config.db_path == "telefin.db"
        assert config.download_dir == "/srv/media/incoming"
        assert config.web_host == "0.0.0.0"
        assert config.watch_chats == ["me"]
        assert config.web_enabled is True
        assert config.update_check is True
        assert config.web_port == 8420
        assert config.max_concurrent_downloads == 1

    def test_blank_optional_settings_stay_unset(self, monkeypatch):
        _clear_env(monkeypatch)
        for key in ("SONARR_URL", "SONARR_API_KEY", "DOWNLOAD_DIR_TV"):
            monkeypatch.setenv(key, "")

        config = Config.from_env()

        assert config.sonarr_url is None
        assert config.sonarr_api_key is None
        assert config.download_dir_tv is None

    def test_blank_log_level_logs_at_info(self, monkeypatch):
        import logging

        from utils import telegram_helpers

        monkeypatch.setenv("LOG_LEVEL", "")
        calls = {}
        monkeypatch.setattr(logging, "basicConfig", lambda **kw: calls.update(kw))

        telegram_helpers.setup_logging()

        assert calls["level"] == logging.INFO


class TestSettingsPageShowsEffectiveValues:
    def test_unset_settings_show_defaults(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(MINIMAL_ENV)

        values = _client(monkeypatch, env_path).get("/api/settings").json()["values"]

        assert values["WEB_ENABLED"] == "true"
        assert values["UPDATE_CHECK"] == "true"
        assert values["LOG_LEVEL"] == "INFO"
        assert values["SESSION_NAME"] == "userbot_session"
        assert values["DB_PATH"] == "telefin.db"
        assert values["WEB_PORT"] == "8420"
        assert values["DOWNLOAD_DIR_TV"] == ""
        assert values["LOG_FILE"] == ""

    def test_blank_line_in_file_shows_default(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text("SESSION_NAME=''\nWEB_ENABLED=''\n")

        values = _client(monkeypatch, env_path).get("/api/settings").json()["values"]

        assert values["SESSION_NAME"] == "userbot_session"
        assert values["WEB_ENABLED"] == "true"


def _node_payload(values: dict, locked: list, edits: str) -> dict:
    # Runs the real readSettingsForm/collectSettingsPayload from app.js
    # against stand-in form controls initialised the way
    # renderSettingsForm would fill them.
    source = APP_JS.read_text()
    helpers = "\n".join(
        _extract(source, name) for name in (
            "SETTINGS_SCHEMA", "TRUE_VALUES", "readSettingsForm",
            "collectSettingsPayload",
        )
    )
    script = f"""
const state = {{}};
{helpers}
const values = {json.dumps(values)};
const locked = new Set({json.dumps(locked)});
const controls = {{}};
for (const f of SETTINGS_SCHEMA) {{
  const v = values[f.key] ?? "";
  controls[f.key] = f.type === "checkbox"
    ? {{ checked: TRUE_VALUES.has(v.toLowerCase()), disabled: locked.has(f.key) }}
    : {{ value: v, disabled: locked.has(f.key) }};
}}
const document = {{
  querySelector: (sel) => controls[sel.match(/data-key="([^"]+)"/)[1]],
}};
state.settingsInitial = readSettingsForm();
const untouched = collectSettingsPayload();
{edits}
console.log(JSON.stringify({{ untouched, edited: collectSettingsPayload() }}));
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
class TestSavingOnlyWritesChangedFields:
    def test_save_with_minimal_env_keeps_install_working(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(MINIMAL_ENV)
        client = _client(monkeypatch, env_path)
        body = client.get("/api/settings").json()

        result = _node_payload(
            body["values"], body["locked"],
            'controls.RADARR_API_KEY.value = "newkey"; controls.DOWNLOAD_DIR_TV.value = "/tv";',
        )

        assert result["untouched"] == {}
        assert result["edited"] == {"RADARR_API_KEY": "newkey", "DOWNLOAD_DIR_TV": "/tv"}

        assert client.post("/api/settings", json=result["edited"]).status_code == 200
        saved = dotenv.dotenv_values(env_path)
        original = dotenv.dotenv_values(stream=io.StringIO(MINIMAL_ENV))
        assert set(saved) == set(original) | {"DOWNLOAD_DIR_TV"}

        _env_from_file(monkeypatch, env_path)
        config = Config.from_env()
        assert config.web_enabled is True
        assert config.update_check is True
        assert config.session_name == "userbot_session"
        assert config.db_path == "telefin.db"
        assert config.radarr_api_key == "newkey"
        assert config.download_dir_tv == "/tv"

    def test_user_can_clear_optional_settings(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(MINIMAL_ENV + "DOWNLOAD_DIR_TV=/tv\nLOG_FILE=/x.log\n")
        client = _client(monkeypatch, env_path)
        body = client.get("/api/settings").json()

        result = _node_payload(
            body["values"], body["locked"],
            'controls.SONARR_API_KEY.value = ""; controls.DOWNLOAD_DIR_TV.value = "";'
            'controls.LOG_FILE.value = "";',
        )

        assert result["edited"] == {"SONARR_API_KEY": "", "DOWNLOAD_DIR_TV": "", "LOG_FILE": ""}
        assert client.post("/api/settings", json=result["edited"]).status_code == 200

        _env_from_file(monkeypatch, env_path)
        config = Config.from_env()
        assert config.sonarr_api_key is None
        assert config.download_dir_tv is None
        assert not os.environ.get("LOG_FILE")

    def test_locked_fields_are_never_sent(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        monkeypatch.setenv("WEB_PORT", "8420")
        client = _client(monkeypatch, tmp_path / "settings.env", DOCKER_LOCKED_KEYS)
        body = client.get("/api/settings").json()

        result = _node_payload(
            body["values"], body["locked"], 'controls.WEB_PORT.value = "9999";',
        )

        assert result["edited"] == {}


class TestDockerSettingsFile:
    def test_api_shows_compose_values_and_locks_container_keys(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        monkeypatch.setenv("SESSION_NAME", "/config/userbot_session")
        monkeypatch.setenv("WEB_PORT", "8420")
        monkeypatch.setenv("SONARR_URL", "http://compose:8989")
        settings = tmp_path / "config" / "settings.env"
        client = _client(monkeypatch, settings, DOCKER_LOCKED_KEYS)

        body = client.get("/api/settings").json()

        assert body["values"]["SESSION_NAME"] == "/config/userbot_session"
        assert body["values"]["SONARR_URL"] == "http://compose:8989"
        assert set(body["locked"]) == {"SESSION_NAME", "DB_PATH", "WEB_HOST", "WEB_PORT"}

        for key in DOCKER_LOCKED_KEYS:
            res = client.post("/api/settings", json={key: "x"})
            assert res.status_code == 400, key
        assert not settings.exists()

        res = client.post("/api/settings", json={"SONARR_URL": "http://saved:8989"})
        assert res.status_code == 200
        assert dotenv.dotenv_values(settings) == {"SONARR_URL": "http://saved:8989"}

        body = client.get("/api/settings").json()
        assert body["values"]["SONARR_URL"] == "http://saved:8989"

    def test_settings_file_overrides_environment_except_locked_keys(self, tmp_path):
        settings = tmp_path / "settings.env"
        settings.write_text(
            "SONARR_URL='http://saved:8989'\nRADARR_API_KEY=''\n"
            "SESSION_NAME='/tmp/elsewhere'\nWEB_PORT='1'\n"
        )
        environ = {
            "SONARR_URL": "http://compose:8989", "RADARR_API_KEY": "composekey",
            "SESSION_NAME": "/config/userbot_session", "WEB_PORT": "8420",
        }

        apply_settings_file(settings, environ)

        assert environ == {
            "SONARR_URL": "http://saved:8989", "RADARR_API_KEY": "",
            "SESSION_NAME": "/config/userbot_session", "WEB_PORT": "8420",
        }


def _start_in_docker_mode(tmp_path, settings_file: Path, extra_env: dict) -> dict:
    # Import config in a fresh interpreter, the way the container starts,
    # and report what it resolved -- including LOG_LEVEL, which
    # setup_logging() reads straight from the environment.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "TELEFIN_DOCKER": "1",
        "TELEFIN_SETTINGS_FILE": str(settings_file),
        **extra_env,
    }
    code = (
        "import json, os; from config import Config, SETTINGS_PATH; c = Config.from_env();"
        "print(json.dumps({'path': str(SETTINGS_PATH), 'session': c.session_name,"
        " 'db': c.db_path, 'port': c.web_port, 'sonarr': c.sonarr_url,"
        " 'radarr_key': c.radarr_api_key, 'log_level': os.environ.get('LOG_LEVEL')}))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


COMPOSE_ENV = {
    "SESSION_NAME": "/config/userbot_session",
    "DB_PATH": "/config/telefin.db",
    "WEB_PORT": "8420",
    "SONARR_URL": "http://compose:8989",
    "RADARR_API_KEY": "composekey",
    "LOG_LEVEL": "INFO",
}


class TestDockerStartup:
    def test_without_settings_file_starts_as_before(self, tmp_path):
        result = _start_in_docker_mode(tmp_path, tmp_path / "missing.env", COMPOSE_ENV)

        assert result == {
            "path": str(tmp_path / "missing.env"),
            "session": "/config/userbot_session", "db": "/config/telefin.db",
            "port": 8420, "sonarr": "http://compose:8989",
            "radarr_key": "composekey", "log_level": "INFO",
        }

    def test_saved_settings_win_over_compose(self, tmp_path):
        settings = tmp_path / "settings.env"
        settings.write_text(
            "SONARR_URL='http://saved:8989'\nRADARR_API_KEY=''\nLOG_LEVEL='DEBUG'\n"
            "SESSION_NAME=''\nDB_PATH='/tmp/x.db'\nWEB_PORT='1'\n"
        )

        result = _start_in_docker_mode(tmp_path, settings, COMPOSE_ENV)

        assert result["sonarr"] == "http://saved:8989"
        assert result["radarr_key"] is None
        assert result["log_level"] == "DEBUG"
        assert result["session"] == "/config/userbot_session"
        assert result["db"] == "/config/telefin.db"
        assert result["port"] == 8420


GOOD_ENV = MINIMAL_ENV + "WEB_USERNAME=admin\nWEB_PASSWORD=secret\n"


class TestSaveRefusesBrokenStartup:
    def _client(self, tmp_path, monkeypatch, text=GOOD_ENV):
        _clear_env(monkeypatch)
        env_path = tmp_path / ".env"
        env_path.write_text(text)
        return _client(monkeypatch, env_path), env_path

    @pytest.mark.parametrize("change", [
        {"DOWNLOAD_WINDOW_START": "01:00"},
        {"ALLOWED_USERS": ""},
        {"TELEGRAM_API_HASH": ""},
        {"TELEGRAM_API_ID": ""},
        {"WEB_PORT": "70000"},
        {"WEB_PORT": "0"},
        {"WEB_PASSWORD": ""},
    ])
    def test_rejected_and_nothing_written(self, tmp_path, monkeypatch, change):
        client, env_path = self._client(tmp_path, monkeypatch)

        res = client.post("/api/settings", json={**change, "SONARR_URL": "http://x"})

        assert res.status_code == 400
        assert res.json()["detail"].startswith("Not saved:")
        assert env_path.read_text() == GOOD_ENV

    def test_both_window_ends_together_are_fine(self, tmp_path, monkeypatch):
        client, _ = self._client(tmp_path, monkeypatch)

        res = client.post("/api/settings", json={
            "DOWNLOAD_WINDOW_START": "01:00", "DOWNLOAD_WINDOW_END": "07:00",
        })

        assert res.status_code == 200

    def test_already_broken_config_can_be_fixed_step_by_step(self, tmp_path, monkeypatch):
        # Credentials and users missing, and only half a window set: each
        # save that doesn't add a new problem goes through.
        broken = "DOWNLOAD_WINDOW_START=01:00\nWEB_USERNAME=admin\n"
        client, env_path = self._client(tmp_path, monkeypatch, broken)

        steps = [
            {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h"},
            {"ALLOWED_USERS": "5"},
            {"DOWNLOAD_WINDOW_END": "07:00"},
            {"SONARR_URL": "http://x"},
            {"WEB_PASSWORD": "pw"},
        ]
        for step in steps:
            assert client.post("/api/settings", json=step).status_code == 200, step

        _env_from_file(monkeypatch, env_path)
        config = Config.from_env()
        assert config.problems(require_users=True) == []
        assert not config.auth_half_configured()


class TestSettingsFilePermissions:
    def _docker_client(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        monkeypatch.setattr(webapp, "IN_DOCKER", True)
        for line in GOOD_ENV.splitlines():
            key, _, value = line.partition("=")
            monkeypatch.setenv(key, value)
        settings = tmp_path / "config" / "settings.env"
        return _client(monkeypatch, settings, DOCKER_LOCKED_KEYS), settings

    def test_new_settings_file_is_private(self, tmp_path, monkeypatch):
        client, settings = self._docker_client(tmp_path, monkeypatch)
        old_umask = os.umask(0o022)
        try:
            assert client.post("/api/settings", json={"SONARR_URL": "http://x"}).status_code == 200
            assert client.post("/api/settings", json={"RADARR_URL": "http://y"}).status_code == 200
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(settings.stat().st_mode) == 0o600

    def test_existing_world_readable_file_is_tightened(self, tmp_path, monkeypatch):
        client, settings = self._docker_client(tmp_path, monkeypatch)
        settings.parent.mkdir()
        settings.write_text("SONARR_URL=http://x\n")
        settings.chmod(0o644)

        assert client.post("/api/settings", json={"RADARR_URL": "http://y"}).status_code == 200

        assert stat.S_IMODE(settings.stat().st_mode) == 0o600

    def test_startup_tightens_existing_file(self, tmp_path):
        settings = tmp_path / "settings.env"
        settings.write_text("SONARR_URL='http://saved'\n")
        settings.chmod(0o644)

        _start_in_docker_mode(tmp_path, settings, COMPOSE_ENV)

        assert stat.S_IMODE(settings.stat().st_mode) == 0o600

    def test_bare_metal_env_keeps_its_mode(self, tmp_path, monkeypatch):
        _clear_env(monkeypatch)
        monkeypatch.setattr(webapp, "IN_DOCKER", False)
        env_path = tmp_path / ".env"
        env_path.write_text(GOOD_ENV)
        env_path.chmod(0o640)

        res = _client(monkeypatch, env_path).post("/api/settings", json={"SONARR_URL": "http://x"})

        assert res.status_code == 200
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o640
