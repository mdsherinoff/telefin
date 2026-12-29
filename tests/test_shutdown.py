import asyncio
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
import urllib.request
from pathlib import Path

import pytest

from db import Database

ROOT = Path(__file__).resolve().parent.parent

websockets_sync = pytest.importorskip("websockets.sync.client")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

# Runs the real main.run() with a fake Telegram client, then prints markers
# from the cleanup in run()'s finally block.
SCRIPT = textwrap.dedent('''
    import asyncio, sys
    from types import SimpleNamespace
    sys.path.insert(0, {root!r})

    import main
    from db import Database
    from tests.factories import make_config
    from worker import DownloadQueue

    HOLD = {hold!r}  # message ids whose download only ends on disconnect
    START_FAILS = {start_fails!r}

    class FakeClient:
        # Like Telethon: once disconnected, every request raises.
        def __init__(self):
            self.done = asyncio.Event()
        def _check(self):
            if self.done.is_set():
                raise ConnectionError("Cannot send requests while disconnected")
        async def start(self):
            if START_FAILS:
                # A revoked session with no terminal to log in again.
                raise EOFError("EOF when reading a line")
        async def run_until_disconnected(self):
            await self.done.wait()
        async def disconnect(self):
            self.done.set()
        async def get_messages(self, chat_id, ids):
            self._check()
            return SimpleNamespace(id=ids)
        async def download_media(self, message, file, progress_callback=None):
            self._check()
            open(file, "w").write("partial")
            if message.id in HOLD:
                await self.done.wait()
                self._check()
            open(file, "w").write("data")
            return file

    config = make_config(
        db_path={db!r}, download_dir={dl!r}, web_host="127.0.0.1",
        web_port={port}, notify_interval_minutes=0,
    )
    main.Config.from_env = classmethod(lambda cls, environ=None: config)
    main.build_client = lambda c: FakeClient()
    main.register_handlers = lambda *a: None

    original_stop, original_close = DownloadQueue.stop, Database.close
    async def stop(self):
        await original_stop(self)
        print("MARK queue stopped", flush=True)
    async def close(self):
        await original_close(self)
        print("MARK database closed", flush=True)
    DownloadQueue.stop, Database.close = stop, close

    main.main()
    print("MARK exited", flush=True)
''')


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(check, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise AssertionError("timed out")


def _queued_records(db_path: str, download_dir: str, count: int = 1) -> list[int]:
    async def create():
        database = Database(db_path)
        await database.connect()
        ids = []
        for n in range(1, count + 1):
            record, _ = await database.add_forward(
                download_dir=download_dir, safe_filename=f"file{n}.mkv", size=n,
                media_type="movie", filename=f"file{n}.mkv", sender_id=1,
                chat_id=1, message_id=n,
            )
            ids.append(record["id"])
        await database.close()
        return ids

    return asyncio.run(create())


def _rows(db_path: str) -> dict[int, tuple]:
    with sqlite3.connect(db_path) as conn:
        return {
            row[0]: row[1:]
            for row in conn.execute("SELECT id, status, error FROM downloads")
        }


def _status(db_path: str, download_id: int) -> str:
    return _rows(db_path)[download_id][0]


def _spawn(tmp_path, port, db_path, download_dir, hold=(), start_fails=False):
    script = tmp_path / "run_main.py"
    script.write_text(SCRIPT.format(
        root=str(ROOT), db=db_path, dl=download_dir, port=port, hold=set(hold),
        start_fails=start_fails,
    ))
    env = {k: v for k, v in os.environ.items() if k != "TELEFIN_DOCKER"}
    return subprocess.Popen(
        [sys.executable, str(script)], cwd=tmp_path, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def _start(tmp_path, port, db_path, download_dir, hold=()):
    proc = _spawn(tmp_path, port, db_path, download_dir, hold)
    _wait_for(
        lambda: proc.poll() is not None or urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/health", timeout=1
        ).status == 200,
        timeout=30,
    )
    return proc


def test_sigterm_with_open_dashboard_shuts_down_cleanly(tmp_path):
    port = _free_port()
    db_path = str(tmp_path / "t.db")
    download_dir = str(tmp_path / "dl")
    os.makedirs(download_dir)
    [download_id] = _queued_records(db_path, download_dir)
    proc = _start(tmp_path, port, db_path, download_dir)

    try:
        # The file left queued by the "previous run" is resumed.
        _wait_for(lambda: _status(db_path, download_id) == "completed", timeout=10)

        with websockets_sync.connect(f"ws://127.0.0.1:{port}/ws"):
            proc.send_signal(signal.SIGTERM)
            output, _ = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 0, output
    assert "MARK queue stopped" in output
    assert "MARK database closed" in output
    assert "MARK exited" in output
    assert "Resumed 1 queued download(s)" in output


def test_shutdown_keeps_queued_files_queued(tmp_path):
    # One file downloading, five waiting behind it (one worker). A normal
    # shutdown must leave the five queued for the next start, and the
    # in-flight one must not turn into a retry or a failure of the others.
    port = _free_port()
    db_path = str(tmp_path / "t.db")
    download_dir = str(tmp_path / "dl")
    os.makedirs(download_dir)
    ids = _queued_records(db_path, download_dir, count=6)
    proc = _start(tmp_path, port, db_path, download_dir, hold={1})

    try:
        _wait_for(lambda: _status(db_path, ids[0]) == "downloading", timeout=10)
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 0, output
    rows = _rows(db_path)
    assert all(rows[i] == ("queued", None) for i in ids[1:]), rows
    assert rows[ids[0]] == ("downloading", None), rows
    assert not [f for f in os.listdir(download_dir) if f.endswith(".part")]

    # What the next start does with them (see README "Crash-safe").
    async def restart():
        database = Database(db_path)
        await database.connect()
        result = await database.recover_after_restart()
        await database.close()
        return result

    result = asyncio.run(restart())
    assert [r["id"] for r in result["queued"]] == ids[1:]
    assert _status(db_path, ids[0]) == "failed"


def test_failed_telegram_login_exits_instead_of_hanging(tmp_path):
    db_path = str(tmp_path / "t.db")
    download_dir = str(tmp_path / "dl")
    proc = _spawn(tmp_path, _free_port(), db_path, download_dir, start_fails=True)

    try:
        output, _ = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        output, _ = proc.communicate()
        raise AssertionError("TeleFin hung after client.start() failed:\n" + output)

    assert proc.returncode != 0
    assert "EOFError" in output
    assert "MARK database closed" in output
