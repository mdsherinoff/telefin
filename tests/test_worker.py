import asyncio

from telethon.errors import FloodWaitError

import db
from events import EventBus
from tests.factories import make_config
from worker import DownloadQueue, Job


class FakeDatabase:
    # Minimal in-memory stand-in for db.Database, just enough of the
    # interface DownloadQueue.cancel_queued() touches.

    def __init__(self):
        self._rows: dict[int, dict] = {}
        self._next_id = 1

    def add(self, **fields) -> dict:
        row_id = self._next_id
        self._next_id += 1
        row = {"id": row_id, **fields}
        self._rows[row_id] = row
        return row

    async def get_download(self, download_id: int) -> dict | None:
        row = self._rows.get(download_id)
        return dict(row) if row else None

    async def update_download(self, download_id: int, **fields) -> None:
        if download_id in self._rows:
            self._rows[download_id].update(fields)

    async def file_owner(self, dest_path: str) -> int | None:
        ids = [r["id"] for r in self._rows.values() if r.get("dest_path") == dest_path]
        return max(ids) if ids else None

    async def cancel_if_queued(self, download_id: int, error: str) -> bool:
        row = self._rows.get(download_id)
        if not row or row["status"] != db.STATUS_QUEUED:
            return False
        row.update(status=db.STATUS_CANCELLED, error=error)
        return True

    async def list_downloads(self, status: str | None = None, **_ignored) -> list[dict]:
        rows = self._rows.values()
        if status is not None:
            rows = [r for r in rows if r["status"] == status]
        return [dict(r) for r in rows]


def make_queue() -> tuple[DownloadQueue, FakeDatabase]:
    fake_db = FakeDatabase()
    queue = DownloadQueue(client=None, database=fake_db, bus=EventBus(), config=make_config())
    return queue, fake_db


class TestCancelQueued:
    def test_cancels_a_queued_job(self):
        queue, fake_db = make_queue()
        record = fake_db.add(status=db.STATUS_QUEUED, filename="movie.mkv")

        cancelled = asyncio.run(queue.cancel_queued(record["id"]))

        assert cancelled is True
        stored = fake_db._rows[record["id"]]
        assert stored["status"] == db.STATUS_CANCELLED
        assert stored["error"] == "Cancelled by user"

    def test_refuses_when_not_queued(self):
        queue, fake_db = make_queue()
        record = fake_db.add(status=db.STATUS_DOWNLOADING, filename="movie.mkv")

        cancelled = asyncio.run(queue.cancel_queued(record["id"]))

        assert cancelled is False
        assert fake_db._rows[record["id"]]["status"] == db.STATUS_DOWNLOADING

    def test_refuses_when_missing(self):
        queue, _ = make_queue()

        cancelled = asyncio.run(queue.cancel_queued(999))

        assert cancelled is False


class TestCancelSignal:
    def test_marks_download_id_for_in_flight_cancellation(self):
        queue, _ = make_queue()
        queue._cancellable.add(42)

        assert queue.cancel(42) is True
        assert 42 in queue._cancel_requested

    def test_ignores_a_download_no_worker_is_running(self):
        # Otherwise the stale request would cancel a later retry at once.
        queue, _ = make_queue()

        assert queue.cancel(42) is False
        assert 42 not in queue._cancel_requested


class TestRenotify:
    def test_raises_lookup_error_when_missing(self):
        queue, _ = make_queue()

        try:
            asyncio.run(queue.renotify(999))
            assert False, "expected LookupError"
        except LookupError:
            pass

    def test_raises_value_error_when_not_completed(self):
        queue, fake_db = make_queue()
        record = fake_db.add(status=db.STATUS_QUEUED, filename="movie.mkv", dest_path="/x")

        try:
            asyncio.run(queue.renotify(record["id"]))
            assert False, "expected ValueError"
        except ValueError:
            pass

    def test_raises_value_error_when_file_missing(self, tmp_path):
        queue, fake_db = make_queue()
        missing = str(tmp_path / "gone.mkv")
        record = fake_db.add(
            status=db.STATUS_COMPLETED, filename="movie.mkv",
            dest_path=missing, media_type="movie",
        )

        try:
            asyncio.run(queue.renotify(record["id"]))
            assert False, "expected ValueError"
        except ValueError:
            pass

    def test_retriggers_when_file_still_present(self, tmp_path):
        queue, fake_db = make_queue()
        dest = tmp_path / "movie.mkv"
        dest.write_bytes(b"x")
        record = fake_db.add(
            status=db.STATUS_COMPLETED, filename="movie.mkv",
            dest_path=str(dest), media_type="movie", arr_result="stale",
        )

        result = asyncio.run(queue.renotify(record["id"]))

        assert result == "Radarr scan failed"  # no RADARR_URL configured in tests
        assert fake_db._rows[record["id"]]["arr_result"] == result


class TestRenotifyPending:
    def test_only_renotifies_files_still_on_disk(self, tmp_path):
        queue, fake_db = make_queue()
        present = tmp_path / "present.mkv"
        present.write_bytes(b"x")

        pending = fake_db.add(
            status=db.STATUS_COMPLETED, filename="present.mkv",
            dest_path=str(present), media_type="movie", arr_result="stale",
        )
        already_imported = fake_db.add(
            status=db.STATUS_COMPLETED, filename="gone.mkv",
            dest_path=str(tmp_path / "gone.mkv"), media_type="movie",
            arr_result="original",
        )

        asyncio.run(queue._renotify_pending())

        assert fake_db._rows[pending["id"]]["arr_result"] == "Radarr scan failed"
        assert fake_db._rows[already_imported["id"]]["arr_result"] == "original"


class TestFloodWaitRetry:
    def test_requeues_without_burning_a_retry_attempt(self):
        async def scenario():
            queue, fake_db = make_queue()
            record = fake_db.add(status=db.STATUS_DOWNLOADING, filename="movie.mkv")
            job = Job(record["id"], status_message=None, attempt=1)
            error = FloodWaitError(request=None, capture=1)

            await queue._retry_after_flood_wait(job, error)

            # The wait runs as its own task, not in the worker.
            _, delayed = queue._delayed[record["id"]]
            status = fake_db._rows[record["id"]]["status"]
            await queue.stop()
            return status, delayed

        status, delayed = asyncio.run(scenario())
        assert status == db.STATUS_QUEUED
        assert delayed.attempt == 1  # unchanged -- flood-wait isn't a failure


class TestPauseAndPromote:
    def test_promoted_job_runs_before_earlier_ones(self):
        async def scenario():
            queue, fake_db = make_queue()
            async def promote_download(download_id):
                top = max(r.get("priority", 0) for r in fake_db._rows.values())
                fake_db._rows[download_id]["priority"] = top + 1

            fake_db.promote_download = promote_download
            first = fake_db.add(status=db.STATUS_QUEUED, filename="a.mkv", priority=0)
            second = fake_db.add(status=db.STATUS_QUEUED, filename="b.mkv", priority=0)
            await queue.enqueue(Job(first["id"]))
            await queue.enqueue(Job(second["id"]))

            assert await queue.promote(second["id"])

            _, _, download_id = await queue._queue.get()
            return download_id, second["id"]

        got, expected = asyncio.run(scenario())
        assert got == expected

    def test_promote_rejects_non_queued(self):
        queue, fake_db = make_queue()
        record = fake_db.add(status=db.STATUS_DOWNLOADING, filename="a.mkv")

        assert asyncio.run(queue.promote(record["id"])) is False

    def test_pause_blocks_gate_until_resume(self):
        async def scenario():
            queue, _ = make_queue()
            queue.pause()
            waiter = asyncio.create_task(queue._wait_until_allowed())
            await asyncio.sleep(0.05)
            blocked = not waiter.done()
            queue.resume()
            await asyncio.wait_for(waiter, timeout=1)
            return blocked

        assert asyncio.run(scenario()) is True

    def test_state_reports_window(self):
        queue, _ = make_queue()
        queue.config.download_window_start = "00:00"
        queue.config.download_window_end = "00:00"  # equal -> always open

        assert queue.state()["in_window"] is True
        assert queue.state()["paused"] is False


class TestThrottle:
    def test_unlimited_has_no_delay(self):
        from worker import _ProgressTracker
        assert _ProgressTracker(5).throttle_delay(10**9, 0) == 0.0

    def test_delay_when_ahead_of_limit(self):
        from worker import _ProgressTracker
        # 10 MB already "downloaded" instantly at a 1 MB/s cap -> ~10s wait.
        delay = _ProgressTracker(5).throttle_delay(10 * 1024 * 1024, 1024 * 1024)
        assert 9 < delay <= 10


class TestCheckImports:
    def test_marks_moved_when_file_gone_and_pending_when_present(self, tmp_path):
        async def scenario():
            queue, fake_db = make_queue()
            present = tmp_path / "here.mkv"
            present.write_text("x")
            gone = fake_db.add(
                status=db.STATUS_COMPLETED, media_type="movie",
                dest_path=str(tmp_path / "gone.mkv"), import_status="pending",
            )
            here = fake_db.add(
                status=db.STATUS_COMPLETED, media_type="movie",
                dest_path=str(present), import_status=None,
            )
            await queue._check_imports()
            return (await fake_db.get_download(gone["id"]),
                    await fake_db.get_download(here["id"]))

        gone, here = asyncio.run(scenario())
        assert gone["import_status"] == db.IMPORT_MOVED
        assert here["import_status"] == "pending"
