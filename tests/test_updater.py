import asyncio

import pytest

from utils import updater
from utils.updater import build_status, parse_version

RELEASES = [
    {"version": "v0.6.0", "name": "v0.6.0", "date": None, "body": "", "url": None},
    {"version": "v0.5.0", "name": "v0.5.0", "date": None, "body": "", "url": None},
]


class TestParseVersion:
    def test_plain_tag(self):
        assert parse_version("v0.5.0") == (0, 5, 0)

    def test_git_describe_past_tag(self):
        assert parse_version("v0.5.0-3-gabc123") == (0, 5, 0)

    def test_unparseable(self):
        assert parse_version("dev") is None
        assert parse_version(None) is None

    def test_compares_numerically_not_lexically(self):
        assert parse_version("v0.10.0") > parse_version("v0.9.0")


class TestBuildStatus:
    def test_update_available(self):
        status = build_status("v0.5.0", RELEASES)
        assert status["update_available"] is True
        assert status["latest"] == "v0.6.0"

    def test_up_to_date(self):
        assert build_status("v0.6.0", RELEASES)["update_available"] is False

    def test_dev_build_is_not_comparable(self):
        status = build_status("dev", RELEASES)
        assert status["update_available"] is False
        assert status["current_known"] is False

    def test_github_unreachable(self):
        status = build_status("v0.5.0", None)
        assert status["check_ok"] is False
        assert status["update_available"] is False


class TestInstall:
    def test_rejects_non_git_install(self, monkeypatch):
        monkeypatch.setattr(updater, "install_method", lambda: "docker")
        with pytest.raises(updater.UpdateError):
            asyncio.run(updater.install("v0.6.0"))

    def test_rejects_malformed_tag(self, monkeypatch):
        monkeypatch.setattr(updater, "install_method", lambda: "git")
        with pytest.raises(updater.UpdateError):
            asyncio.run(updater.install("main; rm -rf /"))

    def test_refuses_dirty_tree(self, monkeypatch):
        monkeypatch.setattr(updater, "install_method", lambda: "git")

        async def fake_run(*args):
            return " M worker.py" if args[:2] == ("git", "status") else ""

        monkeypatch.setattr(updater, "_run", fake_run)

        with pytest.raises(updater.UpdateError):
            asyncio.run(updater.install("v0.6.0"))


# ---- real git repositories ---------------------------------------------------

import os
import subprocess


def git(cwd, *args) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
         "-c", "init.defaultBranch=main", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def install_dir(tmp_path, monkeypatch):
    # origin (bare) has main with v0.5.0 then v0.6.0; the install is a clone
    # sitting at v0.5.0 on main, like a fresh install of the older release.
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "--quiet")
    (work / "requirements.txt").write_text("old-requirements\n")
    git(work, "add", ".")
    git(work, "commit", "--quiet", "-m", "v0.5.0")
    git(work, "tag", "v0.5.0")
    (work / "requirements.txt").write_text("new-requirements\n")
    git(work, "commit", "--quiet", "-am", "v0.6.0")
    git(work, "tag", "v0.6.0")
    git(tmp_path, "clone", "--quiet", "--bare", str(work), "origin.git")

    install = tmp_path / "install"
    git(tmp_path, "clone", "--quiet", "origin.git", str(install))
    git(install, "reset", "--quiet", "--hard", "v0.5.0")

    pip_calls = []

    async def fake_pip():
        pip_calls.append((install / "requirements.txt").read_text().strip())
        if os.environ.get("FAKE_PIP_FAIL") == pip_calls[-1]:
            raise updater.UpdateError("pip exploded")

    monkeypatch.setattr(updater, "APP_DIR", install)
    monkeypatch.setattr(updater, "install_method", lambda: "git")
    monkeypatch.setattr(updater, "_pip_install", fake_pip)
    return install, pip_calls


class TestInstallWithGit:
    def test_stays_on_branch_so_git_pull_still_works(self, install_dir):
        install, pip_calls = install_dir

        asyncio.run(updater.install("v0.6.0"))

        assert git(install, "symbolic-ref", "--short", "HEAD") == "main"
        assert git(install, "rev-parse", "HEAD") == git(install, "rev-parse", "v0.6.0^{commit}")
        assert git(install, "pull", "--ff-only") is not None  # raises if it fails
        assert pip_calls == ["new-requirements"]

    def test_recovers_detached_head_left_by_older_versions(self, install_dir):
        install, _ = install_dir
        git(install, "checkout", "--quiet", "v0.5.0")  # what the old updater did

        asyncio.run(updater.install("v0.6.0"))

        assert git(install, "symbolic-ref", "--short", "HEAD") == "main"
        assert git(install, "rev-parse", "HEAD") == git(install, "rev-parse", "v0.6.0^{commit}")
        git(install, "pull", "--ff-only")

    def test_refuses_and_keeps_local_commits(self, install_dir):
        install, pip_calls = install_dir
        (install / "local.txt").write_text("mine")
        git(install, "add", "local.txt")
        git(install, "commit", "--quiet", "-m", "local change")
        before = git(install, "rev-parse", "HEAD")

        with pytest.raises(updater.UpdateError):
            asyncio.run(updater.install("v0.6.0"))

        assert git(install, "rev-parse", "HEAD") == before
        assert git(install, "symbolic-ref", "--short", "HEAD") == "main"
        assert pip_calls == []

    def test_rollback_restores_branch_and_requirements(self, install_dir, monkeypatch):
        install, pip_calls = install_dir
        before = git(install, "rev-parse", "HEAD")
        monkeypatch.setenv("FAKE_PIP_FAIL", "new-requirements")

        with pytest.raises(updater.UpdateError):
            asyncio.run(updater.install("v0.6.0"))

        assert git(install, "rev-parse", "HEAD") == before
        assert git(install, "symbolic-ref", "--short", "HEAD") == "main"
        # The new requirements failed, then the old ones were reinstalled.
        assert pip_calls == ["new-requirements", "old-requirements"]

    def test_rollback_from_detached_head_restores_it(self, install_dir, monkeypatch):
        install, pip_calls = install_dir
        git(install, "checkout", "--quiet", "v0.5.0")
        main_before = git(install, "rev-parse", "main")
        monkeypatch.setenv("FAKE_PIP_FAIL", "new-requirements")

        with pytest.raises(updater.UpdateError):
            asyncio.run(updater.install("v0.6.0"))

        assert git(install, "rev-parse", "HEAD") == git(install, "rev-parse", "v0.5.0^{commit}")
        assert git(install, "rev-parse", "main") == main_before
        assert pip_calls == ["new-requirements", "old-requirements"]


class TestRestartEnvironment:
    def test_restart_uses_the_original_environment(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(os, "execve", lambda path, argv, env: captured.update(env=env))
        monkeypatch.setattr(updater, "ORIGINAL_ENVIRON", {"PATH": "/bin"})
        monkeypatch.setenv("SONARR_URL", "loaded-from-env-file")

        updater.restart()

        assert captured["env"] == {"PATH": "/bin"}

    def test_original_environment_excludes_loaded_settings(self, tmp_path):
        import json
        import sys
        from pathlib import Path

        settings = tmp_path / "settings.env"
        settings.write_text("SONARR_URL='http://saved'\n")
        out = subprocess.run(
            [sys.executable, "-c",
             "import json, os, config; print(json.dumps(["
             "'SONARR_URL' in config.ORIGINAL_ENVIRON, os.environ.get('SONARR_URL')]))"],
            cwd=Path(__file__).resolve().parent.parent,
            env={"PATH": os.environ.get("PATH", ""), "TELEFIN_DOCKER": "1",
                 "TELEFIN_SETTINGS_FILE": str(settings)},
            capture_output=True, text=True, timeout=60,
        )
        assert out.returncode == 0, out.stderr
        assert json.loads(out.stdout) == [False, "http://saved"]
