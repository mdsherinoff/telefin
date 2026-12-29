import asyncio
import os
from types import SimpleNamespace

from fastapi.testclient import TestClient

import db
from bot import register_handlers
from db import Database
from events import EventBus
from tests.factories import make_config
from utils.telegram_helpers import cleanup_orphaned_partials
from webapp import create_app
from worker import DownloadQueue, Job


# ---- fakes -----------------------------------------------------------------

class FakeTelegram:
    # Stands in for the Telethon client: captures the registered handler and
    # "downloads" each message by writing its text to the requested file,
    # yielding in between so concurrent downloads interleave.

    def __init__(self):
        self.handler = None
        self.messages = {}

    def on(self, _event):
        def register(func):
            self.handler = func
            return func
        return register

    async def get_messages(self, chat_id, ids):
        return self.messages[ids]

    async def download_media(self, message, file, progress_callback=None):
        await asyncio.sleep(0.01)
        with open(file, "w") as f:
            f.write(message.content)
        await asyncio.sleep(0.01)
        return file


class FakeReply:
    async def edit(self, *args, **kwargs):
        pass


class FakeQueue:
    def __init__(self):
        self.jobs = []

    async def enqueue(self, job):
        self.jobs.append(job)


def make_event(message_id: int, filename: str, size: int, content: str = ""):
    async def get_sender():
        await asyncio.sleep(0)
        return SimpleNamespace(id=1)

    async def reply(*args, **kwargs):
        return FakeReply()

    document = SimpleNamespace(
        attributes=[SimpleNamespace(file_name=filename)], size=size,
    )
    message = SimpleNamespace(
        id=message_id, media=SimpleNamespace(document=document), content=content,
    )
    return SimpleNamespace(
        get_sender=get_sender, reply=reply, message=message, chat_id=42,
    )


async def _setup(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    config = make_config(download_dir=str(tmp_path / "dl"))
    os.makedirs(config.download_dir, exist_ok=True)
    telegram = FakeTelegram()
    queue = FakeQueue()
    register_handlers(telegram, config, database, queue)
    return database, config, telegram, queue


async def _add(database, dest_path, status, filename="video.mp4", size=100):
    return await database.create_download(
        filename=filename, safe_filename=os.path.basename(dest_path),
        media_type="movie", dest_path=dest_path, sender_id=1, chat_id=42,
        message_id=1, status=status, size=size,
    )


# ---- queueing --------------------------------------------------------------

class TestConcurrentForwards:
    def test_same_named_files_get_distinct_paths_and_both_survive(self, tmp_path):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            first = make_event(1, "video.mp4", 100, "first file")
            second = make_event(2, "video.mp4", 200, "second file")
            telegram.messages = {1: first.message, 2: second.message}

            # Both handlers run together, interleaving at every await.
            await asyncio.gather(telegram.handler(first), telegram.handler(second))

            records = [await database.get_download(j.download_id) for j in queue.jobs]
            worker = DownloadQueue(telegram, database, EventBus(), config)
            await asyncio.gather(*(worker._process(Job(r["id"])) for r in records))

            records = [await database.get_download(r["id"]) for r in records]
            contents = {}
            for r in records:
                with open(r["dest_path"]) as f:
                    contents[os.path.basename(r["dest_path"])] = f.read()
            await database.close()
            return records, contents

        records, contents = asyncio.run(scenario())

        assert len({r["dest_path"] for r in records}) == 2
        assert {r["status"] for r in records} == {db.STATUS_COMPLETED}
        assert sorted(contents.values()) == ["first file", "second file"]
        assert sorted(contents) == ["video (1).mp4", "video.mp4"]
        assert {r["safe_filename"] for r in records} == set(contents)

    def test_name_in_use_by_queued_record_is_not_reused(self, tmp_path):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            taken = os.path.join(config.download_dir, "video.mp4")
            await _add(database, taken, db.STATUS_QUEUED)

            await telegram.handler(make_event(2, "video.mp4", 200))

            record = await database.get_download(queue.jobs[0].download_id)
            await database.close()
            return taken, record

        taken, record = asyncio.run(scenario())

        assert record["dest_path"] != taken
        assert record["dest_path"].endswith("video (1).mp4")

    def test_leftover_partial_counts_as_taken(self, tmp_path):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            partial = os.path.join(config.download_dir, "video.mp4.part")
            open(partial, "w").close()

            await telegram.handler(make_event(1, "video.mp4", 100))

            record = await database.get_download(queue.jobs[0].download_id)
            await database.close()
            return record

        record = asyncio.run(scenario())

        assert record["dest_path"].endswith("video (1).mp4")


class TestDuplicatesStillSkipped:
    def test_reforward_of_imported_file_is_skipped(self, tmp_path):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            gone = os.path.join(config.download_dir, "video.mp4")
            await _add(database, gone, db.STATUS_COMPLETED, size=100)

            await telegram.handler(make_event(2, "video.mp4", 100))

            rows = await database.list_downloads(limit=10)
            await database.close()
            return queue.jobs, rows

        jobs, rows = asyncio.run(scenario())

        assert jobs == []
        assert rows[0]["status"] == db.STATUS_SKIPPED


# ---- retry -----------------------------------------------------------------

class TestRequeue:
    def _requeue(self, tmp_path, build):
        async def scenario():
            database = Database(str(tmp_path / "test.db"))
            await database.connect()
            os.makedirs(tmp_path / "dl", exist_ok=True)
            path = str(tmp_path / "dl" / "video.mp4")
            target_id = await build(database, path)
            record = await database.requeue_download(target_id, error=None)
            await database.close()
            return path, record

        return asyncio.run(scenario())

    def test_keeps_its_path_when_still_free(self, tmp_path):
        async def build(database, path):
            return (await _add(database, path, db.STATUS_FAILED))["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] == path
        assert record["status"] == db.STATUS_QUEUED

    def test_moves_when_another_record_now_owns_the_path(self, tmp_path):
        async def build(database, path):
            old = await _add(database, path, db.STATUS_FAILED)
            await _add(database, path, db.STATUS_QUEUED)
            return old["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] == str(tmp_path / "dl" / "video (1).mp4")
        assert record["safe_filename"] == "video (1).mp4"

    def test_moves_when_a_file_now_sits_at_the_path(self, tmp_path):
        async def build(database, path):
            old = await _add(database, path, db.STATUS_CANCELLED)
            with open(path, "w") as f:
                f.write("someone else's file")
            return old["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] != path
        with open(path) as f:
            assert f.read() == "someone else's file"

    def test_completed_record_may_reuse_its_own_file(self, tmp_path):
        async def build(database, path):
            own = await _add(database, path, db.STATUS_COMPLETED)
            open(path, "w").close()
            return own["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] == path

    def test_older_completed_record_does_not_own_a_newer_file(self, tmp_path):
        async def build(database, path):
            old = await _add(database, path, db.STATUS_COMPLETED)
            await _add(database, path, db.STATUS_COMPLETED)
            open(path, "w").close()
            return old["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] != path

    def test_retry_endpoint_uses_requeue(self, tmp_path):
        # The endpoint must go through requeue_download (not a bare status
        # update that keeps a path someone else now owns).
        calls = []

        class FakeDatabase:
            async def get_download(self, download_id):
                return {"id": download_id, "status": db.STATUS_FAILED}

            async def requeue_download(self, download_id, **fields):
                calls.append(download_id)
                return {"id": download_id}

        class Queue:
            async def enqueue(self, job):
                calls.append(("enqueue", job.download_id))

        app = create_app(make_config(), FakeDatabase(), EventBus(), Queue())
        res = TestClient(app).post("/api/downloads/7/retry")

        assert res.status_code == 200
        assert calls == [7, ("enqueue", 7)]


def test_startup_cleanup_still_removes_partials(tmp_path):
    (tmp_path / "video.mp4.part").write_text("x")
    (tmp_path / "video (1).mp4.part").write_text("x")
    (tmp_path / "video.mp4").write_text("keep")

    assert cleanup_orphaned_partials([str(tmp_path)]) == 2
    assert sorted(os.listdir(tmp_path)) == ["video.mp4"]
