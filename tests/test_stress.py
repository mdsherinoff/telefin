import asyncio
import os
import random
from types import SimpleNamespace

import pytest

import db
import worker
from db import Database
from events import EventBus
from tests.factories import make_config
from worker import DownloadQueue, Job

# Random mixes of enqueue, pause/resume, promote, cancel, retry, delete and
# a restart across two workers, checking the queue's invariants:
# - no record is downloaded twice at the same time;
# - no file is overwritten by a different record's download;
# - no accepted cancel ends in a completed download;
# - while running, a queued record always has a queue entry, a pending
#   delayed retry, or a worker handling it;
# - at the end nothing is left queued and every owned file holds its own
#   record's content.

NAMES = ["video.mp4", "movie.mkv", "show.s01e01.mkv"]


class Violations(list):
    def add(self, text: str) -> None:
        self.append(text)


class StressTelegram:
    def __init__(self, rng: random.Random, violations: Violations):
        self.rng = rng
        self.violations = violations
        self.active: set[int] = set()

    async def get_messages(self, chat_id, ids):
        await self._jitter()
        if self.rng.random() < 0.05:
            raise ConnectionError("lookup dropped")
        return SimpleNamespace(id=ids)

    async def download_media(self, message, file, progress_callback=None):
        if message.id in self.active:
            self.violations.add(f"message {message.id} downloaded twice at once")
        self.active.add(message.id)
        try:
            with open(file, "w") as f:
                f.write("partial")
            for step in range(3):
                await self._jitter()
                if progress_callback:
                    await progress_callback(step, 3)
            if self.rng.random() < 0.1:
                raise ConnectionError("connection reset")
            with open(file, "w") as f:
                f.write(f"msg {message.id}")
            return file
        finally:
            self.active.discard(message.id)

    async def _jitter(self):
        for _ in range(self.rng.randint(0, 3)):
            await asyncio.sleep(0)
        if self.rng.random() < 0.1:
            await asyncio.sleep(0.001)


async def _stress(tmp_path, seed: int, steps: int = 250) -> Violations:
    rng = random.Random(seed)
    violations = Violations()
    download_dir = str(tmp_path / "dl")
    os.makedirs(download_dir)
    config = make_config(
        download_dir=download_dir, max_concurrent_downloads=2,
        retry_backoff_seconds=0, max_download_retries=2,
        notify_interval_minutes=0, progress_interval=1,
    )
    database = Database(str(tmp_path / "t.db"))
    await database.connect()
    telegram = StressTelegram(rng, violations)
    queue = DownloadQueue(telegram, database, EventBus(), config)
    queue.start()

    cancelled: set[int] = set()   # accepted cancels not undone by a retry
    deleted: set[int] = set()
    ids: list[int] = []
    next_message = 1

    async def check_running(q: DownloadQueue) -> None:
        for record in await database.list_downloads(status=db.STATUS_QUEUED, limit=500):
            i = record["id"]
            if i not in q._entries and i not in q._delayed and i not in q._running:
                violations.add(f"record {i} queued with no queue entry")

    async def check_cancels() -> None:
        for i in cancelled:
            record = await database.get_download(i)
            if record and record["status"] == db.STATUS_COMPLETED:
                violations.add(f"record {i} completed after an accepted cancel")

    real_replace = os.replace

    def guarded_replace(src, dst):
        # A download may only replace a file it wrote itself (a retry of
        # the same record), never another record's.
        if os.path.exists(dst):
            with open(dst) as f:
                old = f.read()
            with open(src) as f:
                new = f.read()
            if old != new and old.startswith("msg "):
                violations.add(f"{dst}: {old!r} overwritten by {new!r}")
        real_replace(src, dst)

    worker.os.replace = guarded_replace
    try:
        for step in range(steps):
            op = rng.random()
            live = [i for i in ids if i not in deleted]

            if op < 0.35 or not live:
                name = rng.choice(NAMES)
                record, _ = await database.add_forward(
                    download_dir=download_dir, safe_filename=name,
                    size=next_message, media_type="movie", filename=name,
                    sender_id=1, chat_id=1, message_id=next_message,
                )
                next_message += 1
                ids.append(record["id"])
                await queue.enqueue(Job(record["id"]))
            elif op < 0.42:
                queue.pause() if not queue.paused else queue.resume()
            elif op < 0.52:
                await queue.promote(rng.choice(live))
            elif op < 0.67:
                target = rng.choice(live)
                if await queue.cancel_queued(target):
                    cancelled.add(target)
            elif op < 0.82:
                target = rng.choice(live)
                requeued = await database.requeue_download(
                    target, error=None, downloaded=0, arr_result=None,
                    started_at=None, completed_at=None, import_status=None,
                    priority=0,
                )
                if requeued:
                    cancelled.discard(target)
                    await queue.enqueue(Job(target))
            elif op < 0.9:
                target = rng.choice(live)
                record = await database.delete_download(target)
                if record:
                    deleted.add(target)
                    cancelled.discard(target)
                    if record["status"] == db.STATUS_DOWNLOADING:
                        queue.cancel(target)
                    else:
                        queue.forget(target)
            elif op < 0.92:
                # Restart: stop everything, recover, start a fresh queue.
                await queue.stop()
                recovered = await database.recover_after_restart()
                queue = DownloadQueue(telegram, database, EventBus(), config)
                queue.start()
                for record in recovered["queued"]:
                    await queue.enqueue(Job(record["id"]), record["priority"])
            else:
                await asyncio.sleep(0.002)

            await check_running(queue)
            await check_cancels()

        # Let everything finish.
        queue.resume()
        for _ in range(500):
            await asyncio.sleep(0.01)
            await check_running(queue)
            remaining = await database.list_downloads(active=True, limit=500)
            if not remaining and not queue._delayed:
                break
        else:
            violations.add(f"still in flight at the end: {[r['id'] for r in remaining]}")

        await check_cancels()

        for record in await database.list_downloads(limit=500):
            path = record["dest_path"]
            if record["owns_file"] and path and os.path.exists(path):
                with open(path) as f:
                    content = f.read()
                if content != f"msg {record['message_id']}":
                    violations.add(f"{path} holds {content!r}, owner is record {record['id']}")

        leftovers = [f for f in os.listdir(download_dir) if f.endswith(".part")]
        if leftovers:
            violations.add(f"partial files left: {leftovers}")
    finally:
        worker.os.replace = real_replace
        await queue.stop()
        await database.close()

    return violations


@pytest.mark.parametrize("seed", range(8))
def test_queue_invariants_under_random_operations(tmp_path, seed):
    violations = asyncio.run(_stress(tmp_path, seed))
    assert violations == [], violations[:10]
