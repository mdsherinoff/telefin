import asyncio
import logging
import os
import re
import sys
import time

import httpx

from config import ORIGINAL_ENVIRON
from version import APP_DIR, get_version, is_docker

logger = logging.getLogger(__name__)

REPO = "mdsherinoff/telefin"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases"
CACHE_SECONDS = 3600
TAG_PATTERN = re.compile(r"v\d+\.\d+\.\d+")

_cache: dict = {"at": 0.0, "releases": None}


class UpdateError(Exception):
    pass


def parse_version(raw: str | None) -> tuple[int, int, int] | None:
    # "v0.5.0" and "v0.5.0-3-gabc123" (git describe, 3 commits past the
    # tag) both parse to (0, 5, 0); anything else (e.g. "dev") is None.
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", (raw or "").strip())

    return tuple(int(g) for g in match.groups()) if match else None


def install_method() -> str:
    # "docker": replace the container/image; "git": we can check out a tag
    # in place; "manual": unknown layout, show instructions only.
    if is_docker():
        return "docker"

    if (APP_DIR / ".git").exists():
        return "git"

    return "manual"


async def fetch_releases(force: bool = False) -> list[dict] | None:
    # Published (non-draft, non-prerelease) releases, newest first, or None
    # when GitHub can't be reached. Cached so the dashboard polling can't
    # exhaust GitHub's unauthenticated rate limit.
    if (
        not force
        and _cache["releases"] is not None
        and time.monotonic() - _cache["at"] < CACHE_SECONDS
    ):
        return _cache["releases"]

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                RELEASES_URL,
                params={"per_page": 15},
                headers={"Accept": "application/vnd.github+json"},
            )
            response.raise_for_status()
            raw = response.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Could not check for updates: %s", e)
        return _cache["releases"]

    releases = [
        {
            "version": r["tag_name"],
            "name": r.get("name") or r["tag_name"],
            "date": r.get("published_at"),
            "body": r.get("body") or "",
            "url": r.get("html_url"),
        }
        for r in raw
        if not r.get("draft")
        and not r.get("prerelease")
        and parse_version(r.get("tag_name")) is not None
    ]
    releases.sort(key=lambda r: parse_version(r["version"]), reverse=True)

    _cache.update(at=time.monotonic(), releases=releases)
    return releases


def build_status(current: str, releases: list[dict] | None) -> dict:
    current_v = parse_version(current)
    latest = releases[0] if releases else None
    update_available = bool(
        latest
        and current_v is not None
        and parse_version(latest["version"]) > current_v
    )

    return {
        "current": current,
        "current_known": current_v is not None,
        "method": install_method(),
        "check_ok": releases is not None,
        "latest": latest["version"] if latest else None,
        "update_available": update_available,
        "releases": releases or [],
    }


async def get_status(force: bool = False) -> dict:
    return build_status(get_version(), await fetch_releases(force))


async def _exec(*args: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *args, cwd=APP_DIR,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return process.returncode, output.decode(errors="replace").strip()


async def _run(*args: str) -> str:
    code, text = await _exec(*args)

    if code != 0:
        raise UpdateError(f"`{' '.join(args)}` failed: {text[-500:]}")

    return text


async def _try(*args: str) -> str | None:
    # Output of a command that may legitimately fail, or None if it did.
    code, text = await _exec(*args)
    return text if code == 0 else None


async def _is_ancestor(older: str, newer: str) -> bool:
    return await _try("git", "merge-base", "--is-ancestor", older, newer) is not None


async def _default_branch() -> str:
    # The branch origin's HEAD points at ("main" for TeleFin's repository).
    ref = await _try("git", "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    return ref.split("/", 1)[1] if ref and ref.startswith("origin/") else "main"


async def _pip_install() -> None:
    await _run(
        sys.executable, "-m", "pip", "install", "--quiet",
        "-r", "requirements.txt",
    )


async def install(tag: str) -> None:
    # Fast-forwards the install's branch to a release tag and installs its
    # dependencies, so the README's `git pull` keeps working afterwards
    # (checking the tag out directly left a detached HEAD that `git pull`
    # refuses). Never discards commits: if the branch has commits that
    # aren't in the release, it refuses instead. If installing fails, the
    # branch and the previous requirements are restored. The caller
    # restarts the process afterwards.
    if install_method() != "git":
        raise UpdateError("This install can't update itself")

    if not TAG_PATTERN.fullmatch(tag):
        raise UpdateError(f"Invalid version: {tag!r}")

    if await _run("git", "status", "--porcelain", "--untracked-files=no"):
        raise UpdateError(
            "The install directory has local changes; commit or discard "
            "them first"
        )

    await _run("git", "fetch", "--tags", "--force", "origin")
    target = f"refs/tags/{tag}"
    previous = await _run("git", "rev-parse", "HEAD")
    branch = await _try("git", "symbolic-ref", "--quiet", "--short", "HEAD")
    detached = not branch

    if not await _is_ancestor("HEAD", target):
        raise UpdateError(
            f"This install has commits that aren't in {tag} (or is newer "
            "than it); update it with git instead"
        )

    previous_branch_head = None

    if detached:
        # Left detached by an older version's dashboard update: move back
        # onto the default branch, as long as that loses nothing.
        branch = await _default_branch()
        previous_branch_head = await _try(
            "git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
        )

        if previous_branch_head and not await _is_ancestor(previous_branch_head, target):
            raise UpdateError(
                f"Branch {branch} has commits that aren't in {tag}; update "
                "it with git instead"
            )

    try:
        if detached and previous_branch_head:
            await _run("git", "checkout", "--quiet", branch)
        elif detached:
            await _run("git", "checkout", "--quiet", "-b", branch, target)
            await _try("git", "branch", "--quiet", f"--set-upstream-to=origin/{branch}")

        await _run("git", "merge", "--quiet", "--ff-only", target)
        await _pip_install()
    except UpdateError:
        logger.exception("Update to %s failed, rolling back", tag)
        await _roll_back(previous, branch, detached, previous_branch_head)
        raise

    logger.info("Updated to %s", tag)


async def _roll_back(
    previous: str, branch: str, detached: bool, previous_branch_head: str | None,
) -> None:
    try:
        if detached:
            await _run("git", "checkout", "--quiet", "--detach", previous)

            if previous_branch_head:
                await _run("git", "branch", "--quiet", "--force", branch, previous_branch_head)
            else:
                await _try("git", "branch", "--quiet", "-D", branch)
        else:
            await _run("git", "reset", "--quiet", "--keep", previous)
    except UpdateError:
        logger.exception("Rollback to %s failed", previous)
        return

    # Put back the previous version's dependencies too.
    try:
        await _pip_install()
    except UpdateError:
        logger.exception("Reinstalling the previous requirements failed")


def restart() -> None:
    # Replace this process with a fresh interpreter running the new code,
    # with the environment it was originally started with: os.environ now
    # also holds values loaded from .env / settings.env, which would
    # otherwise shadow anything saved since (load_dotenv never overrides).
    # Descriptors are close-on-exec, so the web port and Telegram session
    # are released for the new process.
    logger.info("Restarting TeleFin")
    os.execve(sys.executable, [sys.executable, *sys.argv], ORIGINAL_ENVIRON)
