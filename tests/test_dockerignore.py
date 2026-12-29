import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKERIGNORE = ROOT / ".dockerignore"

# Dummy stand-ins for the secrets a real checkout accumulates. Never real
# data: the build below only copies these into a throwaway directory.
SECRETS = [
    ".env",
    ".env.local",
    "config/userbot_session.session",
    "config/userbot_session.session-journal",
    "config/telefin.db",
    "config/telefin.db-wal",
    "config/telefin.db-shm",
    "config/settings.env",
    "nested/other.session",
    "nested/other.db",
    "nested/.env",
    ".claude/settings.local.json",
]
KEPT = ["config.py", "main.py", "utils/helper.py"]


def _patterns() -> set[str]:
    return {
        line.strip()
        for line in DOCKERIGNORE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }


def test_secret_patterns_are_not_root_only():
    # A bare "*.session" only matches the context root; the Compose volume
    # keeps the session and database under config/.
    patterns = _patterns()
    assert "config/" in patterns
    assert ".claude/" in patterns
    for pattern in ("**/*.session", "**/*.session-journal", "**/*.db", "**/.env"):
        assert pattern in patterns
    assert "config.py" not in patterns


def _docker_works() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(
            ["docker", "info"], capture_output=True, timeout=20
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_works(), reason="docker daemon not available")
def test_real_build_context_excludes_secrets(tmp_path):
    # Let Docker itself apply .dockerignore: FROM scratch + COPY . / exported
    # with -o shows exactly what `COPY . .` in the real Dockerfile would see.
    context = tmp_path / "context"
    out = tmp_path / "out"

    for name in SECRETS + KEPT:
        path = context / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("dummy\n")

    shutil.copy(DOCKERIGNORE, context / ".dockerignore")
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /\n")

    subprocess.run(
        ["docker", "build", "-q", "-o", str(out), str(context)],
        check=True, capture_output=True, timeout=300,
    )

    copied = {
        str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()
    }
    assert not copied & set(SECRETS), copied
    assert set(KEPT) <= copied
