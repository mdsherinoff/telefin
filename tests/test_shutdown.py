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

    class FakeClient:
        def __init__(self):
            self.done = asyncio.Event()
        async def start(self):
            pass
        async def run_until_disconnected(self):
            await self.done.wait()
        async def disconnect(self):
            self.done.set()
        async def get_messages(self, chat_id, ids):
            return SimpleNamespace(id=ids)
        async def download_media(self, message, file, progress_callback=None):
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


def _queued_record(db_path: str, download_dir: str) -> int:
    async def create():
        database = Database(db_path)
        await database.connect()
        record, _ = await database.add_forward(
            download_dir=download_dir, safe_filename="resumed.mkv", size=4,
            media_type="movie", filename="resumed.mkv", sender_id=1,
            chat_id=1, message_id=7,
        )
        await database.close()
        return record["id"]

    return asyncio.run(create())


def _status(db_path: str, download_id: int) -> str:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT status FROM downloads WHERE id = ?", (download_id,)
        ).fetchone()[0]


def test_sigterm_with_open_dashboard_shuts_down_cleanly(tmp_path):
    port = _free_port()
    db_path = str(tmp_path / "t.db")
    download_dir = str(tmp_path / "dl")
    os.makedirs(download_dir)
    download_id = _queued_record(db_path, download_dir)

    script = tmp_path / "run_main.py"
    script.write_text(SCRIPT.format(root=str(ROOT), db=db_path, dl=download_dir, port=port))
    env = {k: v for k, v in os.environ.items() if k != "TELEFIN_DOCKER"}
    proc = subprocess.Popen(
        [sys.executable, str(script)], cwd=tmp_path, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        _wait_for(
            lambda: urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/health", timeout=1
            ).status == 200,
            timeout=30,
        )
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
