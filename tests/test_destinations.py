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


def make_event(message_id: int, filename: str, size: int, content: str = "", reply_error=None):
    async def get_sender():
        await asyncio.sleep(0)
        return SimpleNamespace(id=1)

    async def reply(*args, **kwargs):
        if reply_error:
            raise reply_error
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


    def _forward_all(self, tmp_path, setup, forwards):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            await setup(database, config)
            for event in forwards:
                await telegram.handler(event)
            rows = await database.list_downloads(limit=50)
            await database.close()
            return {r["message_id"]: r["status"] for r in rows}

        return asyncio.run(scenario())

    def test_reforward_while_first_copy_is_on_disk_is_skipped(self, tmp_path):
        async def setup(database, config):
            path = os.path.join(config.download_dir, "video.mp4")
            await _add(database, path, db.STATUS_COMPLETED, size=100)
            open(path, "w").close()

        statuses = self._forward_all(tmp_path, setup, [make_event(9, "video.mp4", 100)])

        assert statuses[9] == db.STATUS_SKIPPED

    def test_match_includes_records_stored_under_a_suffixed_name(self, tmp_path):
        async def setup(database, config):
            first = os.path.join(config.download_dir, "video.mp4")
            second = os.path.join(config.download_dir, "video (1).mp4")
            await _add(database, first, db.STATUS_COMPLETED, size=100)
            await _add(database, second, db.STATUS_COMPLETED, size=200)
            open(first, "w").close()
            open(second, "w").close()

        statuses = self._forward_all(tmp_path, setup, [make_event(9, "video.mp4", 200)])

        assert statuses[9] == db.STATUS_SKIPPED

    def test_same_file_twice_while_queued_is_skipped(self, tmp_path):
        async def setup(database, config):
            pass

        statuses = self._forward_all(tmp_path, setup, [
            make_event(1, "video.mp4", 100), make_event(2, "video.mp4", 100),
        ])

        assert statuses == {1: db.STATUS_QUEUED, 2: db.STATUS_SKIPPED}

    def test_identical_forwards_arriving_together_queue_once(self, tmp_path):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            await asyncio.gather(
                telegram.handler(make_event(1, "video.mp4", 100)),
                telegram.handler(make_event(2, "video.mp4", 100)),
            )
            rows = await database.list_downloads(limit=50)
            await database.close()
            return sorted(r["status"] for r in rows)

        assert asyncio.run(scenario()) == [db.STATUS_QUEUED, db.STATUS_SKIPPED]

    def test_different_files_with_same_name_both_download(self, tmp_path):
        async def setup(database, config):
            pass

        statuses = self._forward_all(tmp_path, setup, [
            make_event(1, "video.mp4", 100), make_event(2, "video.mp4", 200),
        ])

        assert statuses == {1: db.STATUS_QUEUED, 2: db.STATUS_QUEUED}


class TestReplyFailures:
    def test_failed_reply_still_enqueues(self, tmp_path):
        from telethon.errors import FloodWaitError

        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            await telegram.handler(make_event(
                1, "video.mp4", 100, reply_error=FloodWaitError(request=None, capture=30),
            ))
            rows = await database.list_downloads(limit=10)
            await database.close()
            return queue.jobs, rows

        jobs, rows = asyncio.run(scenario())
        assert [(j.download_id, j.status_message) for j in jobs] == [(rows[0]["id"], None)]

    def test_failed_reply_on_skip_or_reject_does_not_raise(self, tmp_path):
        async def scenario():
            database, config, telegram, queue = await _setup(tmp_path)
            err = PermissionError("ChatWriteForbidden")
            await telegram.handler(make_event(1, "video.mp4", 100, reply_error=err))
            await telegram.handler(make_event(2, "video.mp4", 100, reply_error=err))
            await telegram.handler(make_event(3, "notes.txt", 5, reply_error=err))
            rows = await database.list_downloads(limit=10)
            await database.close()
            return sorted(r["status"] for r in rows)

        assert asyncio.run(scenario()) == [db.STATUS_QUEUED, db.STATUS_SKIPPED]


# ---- retry -----------------------------------------------------------------

class TestConcurrentRetries:
    def test_only_one_of_simultaneous_retries_requeues(self, tmp_path):
        async def scenario():
            database = Database(str(tmp_path / "test.db"))
            await database.connect()
            os.makedirs(tmp_path / "dl", exist_ok=True)
            row = await _add(database, str(tmp_path / "dl" / "v.mp4"), db.STATUS_FAILED)
            results = await asyncio.gather(*(
                database.requeue_download(row["id"], error=None) for _ in range(6)
            ))
            await database.close()
            return results

        results = asyncio.run(scenario())
        assert sum(r is not None for r in results) == 1

    def test_endpoint_returns_409_when_requeue_loses(self):
        class FakeDatabase:
            async def get_download(self, download_id):
                return {"id": download_id, "status": db.STATUS_FAILED}

            async def requeue_download(self, download_id, **fields):
                return None  # another retry got there first

        class Queue:
            async def enqueue(self, job):
                raise AssertionError("must not enqueue")

        client = TestClient(create_app(make_config(), FakeDatabase(), EventBus(), Queue()))

        assert client.post("/api/downloads/1/retry").status_code == 409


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
            own = await _add(database, path, db.STATUS_QUEUED)
            open(path, "w").close()
            await database.mark_file_written(own["id"], status=db.STATUS_COMPLETED)
            return own["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] == path

    def test_file_written_by_another_record_is_not_reused(self, tmp_path):
        async def build(database, path):
            old = await _add(database, path, db.STATUS_QUEUED)
            new = await _add(database, path, db.STATUS_QUEUED)
            await database.mark_file_written(old["id"], status=db.STATUS_COMPLETED)
            await database.mark_file_written(new["id"], status=db.STATUS_COMPLETED)
            open(path, "w").close()
            return old["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] != path
        assert record["owns_file"] == 0

    def test_failed_retry_keeps_ownership_of_earlier_file(self, tmp_path):
        # Review A2(b): a completed record is retried, the retry fails
        # (its file from the first run is still there), then retried again.
        async def build(database, path):
            own = await _add(database, path, db.STATUS_QUEUED)
            open(path, "w").close()
            await database.mark_file_written(own["id"], status=db.STATUS_COMPLETED)
            await database.requeue_download(own["id"])
            await database.update_download(own["id"], status=db.STATUS_FAILED)
            return own["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] == path

    def test_orphaned_partial_does_not_force_a_new_name(self, tmp_path):
        async def build(database, path):
            old = await _add(database, path, db.STATUS_FAILED)
            open(path + ".part", "w").close()
            return old["id"]

        path, record = self._requeue(tmp_path, build)

        assert record["dest_path"] == path

    def test_retries_take_turns_without_overwriting(self, tmp_path):
        # Review A1: two completed+imported video.mp4 records (file gone).
        # Retrying 1 rewrites the file; retrying 2 must not overwrite it.
        async def scenario():
            database = Database(str(tmp_path / "test.db"))
            await database.connect()
            os.makedirs(tmp_path / "dl", exist_ok=True)
            path = str(tmp_path / "dl" / "video.mp4")
            telegram = FakeTelegram()
            ids = []
            for n in (1, 2):
                row = await _add(database, path, db.STATUS_QUEUED)
                telegram.messages[n] = SimpleNamespace(content=f"file {n}")
                await database.update_download(row["id"], message_id=n)
                await database.mark_file_written(row["id"], status=db.STATUS_COMPLETED)
                ids.append(row["id"])

            worker = DownloadQueue(telegram, database, EventBus(), make_config())
            await database.requeue_download(ids[0])
            await worker._process(Job(ids[0]))
            await database.requeue_download(ids[1])
            await worker._process(Job(ids[1]))

            rows = [await database.get_download(i) for i in ids]
            contents = [open(r["dest_path"]).read() for r in rows]
            await database.close()
            return path, rows, contents

        path, rows, contents = asyncio.run(scenario())

        assert rows[0]["dest_path"] == path
        assert rows[1]["dest_path"] != path
        assert contents == ["file 1", "file 2"]
        assert [r["owns_file"] for r in rows] == [1, 1]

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

    def test_retry_endpoint_refuses_in_flight_records(self):
        class FakeDatabase:
            status = None

            async def get_download(self, download_id):
                return {"id": download_id, "status": self.status}

        database = FakeDatabase()
        client = TestClient(create_app(make_config(), database, EventBus(), None))

        for status in db.NON_TERMINAL:
            database.status = status
            assert client.post("/api/downloads/1/retry").status_code == 409, status


def test_startup_cleanup_still_removes_partials(tmp_path):
    (tmp_path / "video.mp4.part").write_text("x")
    (tmp_path / "video (1).mp4.part").write_text("x")
    (tmp_path / "video.mp4").write_text("keep")

    assert cleanup_orphaned_partials([str(tmp_path)]) == 2
    assert sorted(os.listdir(tmp_path)) == ["video.mp4"]
