import asyncio
import inspect
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import db
from db import Database
from events import EventBus
from tests.factories import make_config
from worker import DownloadQueue, Job


class FakeTelegram:
    # Telethon stand-in for the worker: "downloads" a message by writing its
    # content to the requested file. fail[id] makes the next n attempts
    # raise; hold[id] (an Event) keeps a download running until set.

    def __init__(self):
        self.contents: dict[int, str] = {}
        self.fail: dict[int, int] = {}
        self.hold: dict[int, asyncio.Event] = {}
        self.calls: list[int] = []
        self.lookup_fail: dict[int, int] = {}  # next n lookups raise
        self.missing: set[int] = set()         # deleted messages

    async def get_messages(self, chat_id, ids):
        if self.lookup_fail.get(ids):
            self.lookup_fail[ids] -= 1
            raise ConnectionError("Cannot send requests while disconnected")
        if ids in self.missing:
            return None
        return SimpleNamespace(id=ids)

    async def download_media(self, message, file, progress_callback=None):
        self.calls.append(message.id)
        with open(file, "w") as f:
            f.write("partial")
        if progress_callback:
            await progress_callback(1, 2)
        if message.id in self.hold:
            await self.hold[message.id].wait()
        if self.fail.get(message.id):
            self.fail[message.id] -= 1
            raise RuntimeError("boom")
        with open(file, "w") as f:
            f.write(self.contents.get(message.id, f"file {message.id}"))
        return file


async def until(condition, timeout: float = 5.0) -> None:
    # Polls instead of sleeping a fixed time, so a slow machine only makes
    # the test slower, not flaky.
    async def poll():
        while True:
            result = condition()
            if inspect.isawaitable(result):
                result = await result
            if result:
                return
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), timeout)


class Harness:
    def __init__(self, tmp_path, **config):
        self.tmp_path = tmp_path
        self.dir = str(tmp_path / "dl")
        os.makedirs(self.dir, exist_ok=True)
        config.setdefault("download_dir", self.dir)
        config.setdefault("notify_interval_minutes", 0)
        self.config = make_config(**config)
        self.telegram = FakeTelegram()

    async def __aenter__(self):
        self.db = Database(str(self.tmp_path / "t.db"))
        await self.db.connect()
        self.queue = DownloadQueue(self.telegram, self.db, EventBus(), self.config)
        return self

    async def __aexit__(self, *exc):
        await self.queue.stop()
        await self.db.close()

    async def add(self, name: str, message_id: int, priority: int = 0) -> int:
        record, _ = await self.db.add_forward(
            download_dir=self.dir, safe_filename=name, size=message_id,
            media_type="movie", filename=name, sender_id=1, chat_id=1,
            message_id=message_id,
        )
        if priority:
            await self.db.update_download(record["id"], priority=priority)
        return record["id"]

    async def status(self, download_id: int) -> str:
        return (await self.db.get_download(download_id))["status"]

    async def wait_status(self, download_id: int, status: str) -> None:
        async def reached():
            return await self.status(download_id) == status
        await until(reached)


async def settle() -> None:
    # Let every runnable task reach its next real wait.
    for _ in range(20):
        await asyncio.sleep(0)


class TestGate:
    def test_pause_does_not_leak_a_job_to_an_idle_worker(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, max_concurrent_downloads=2) as h:
                h.queue.start()
                await settle()  # both workers now block in queue.get()
                h.queue.pause()

                a = await h.add("a.mkv", 1)
                await h.queue.enqueue(Job(a))
                await asyncio.sleep(0.2)
                leaked = list(h.telegram.calls)

                h.queue.resume()
                await h.wait_status(a, db.STATUS_COMPLETED)
                return leaked

        assert asyncio.run(scenario()) == []

    def test_closed_window_does_not_leak_a_job(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                h.queue.start()
                await settle()
                h.queue.in_download_window = lambda: False

                a = await h.add("a.mkv", 1)
                await h.queue.enqueue(Job(a))
                await asyncio.sleep(0.2)
                return h.telegram.calls, await h.status(a)

        calls, status = asyncio.run(scenario())
        assert calls == []
        assert status == db.STATUS_QUEUED


class TestPromote:
    def test_latest_promotion_runs_first(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                h.queue.pause()
                h.queue.start()
                ids = [await h.add(f"{n}.mkv", n) for n in (1, 2, 3)]
                for i in ids:
                    await h.queue.enqueue(Job(i))

                assert await h.queue.promote(ids[0])
                assert await h.queue.promote(ids[1])
                h.queue.resume()
                await h.wait_status(ids[2], db.STATUS_COMPLETED)

                return h.telegram.calls

        assert asyncio.run(scenario()) == [2, 1, 3]

    def test_promoted_record_downloads_once_with_two_workers(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, max_concurrent_downloads=2) as h:
                h.queue.pause()
                h.queue.start()
                a = await h.add("a.mkv", 1)
                await h.queue.enqueue(Job(a))
                await h.queue.promote(a)
                h.queue.resume()
                await h.wait_status(a, db.STATUS_COMPLETED)
                await settle()
                return h.telegram.calls

        assert asyncio.run(scenario()) == [1]

    def test_claim_lets_only_one_process_run(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                a = await h.add("a.mkv", 1)
                await asyncio.gather(
                    h.queue._process(Job(a)), h.queue._process(Job(a)),
                )
                return h.telegram.calls

        assert asyncio.run(scenario()) == [1]


class TestProcess:
    def test_success_moves_file_into_place(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                a = await h.add("a.mkv", 1)
                await h.queue._process(Job(a))
                return await h.db.get_download(a), os.listdir(h.dir)

        record, files = asyncio.run(scenario())
        assert record["status"] == db.STATUS_COMPLETED
        assert record["owns_file"] == 1
        assert record["import_status"] == db.IMPORT_PENDING
        assert files == ["a.mkv"]

    def test_failure_after_last_retry_cleans_up(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, max_download_retries=0) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await h.wait_status(a, db.STATUS_FAILED)
                return await h.db.get_download(a), os.listdir(h.dir)

        record, files = asyncio.run(scenario())
        assert record["error"] == "boom"
        assert files == []

    def test_cancel_in_flight(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.hold[1] = asyncio.Event()
                await h.queue.enqueue(Job(a))
                await until(lambda: h.telegram.calls)

                assert await h.queue.cancel_queued(a)  # falls through to in-flight
                h.telegram.hold[1].set()  # finishes after the last progress tick
                await h.wait_status(a, db.STATUS_CANCELLED)
                return os.listdir(h.dir)

        assert asyncio.run(scenario()) == []

    def test_cancel_then_network_error_ends_cancelled(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.hold[1] = asyncio.Event()
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await until(lambda: h.telegram.calls)

                assert h.queue.cancel(a)
                h.telegram.hold[1].set()  # then the connection drops
                await h.wait_status(a, db.STATUS_CANCELLED)
                await settle()
                return h.queue._delayed, h.telegram.calls

        delayed, calls = asyncio.run(scenario())
        assert delayed == {}
        assert calls == [1]

    def test_cancel_while_a_failure_is_being_recorded_is_refused(self, tmp_path):
        # Found by test_stress: a cancel accepted after the download failed,
        # but before the retry was scheduled, was silently ignored and the
        # file downloaded anyway. Now it is refused (the dashboard says it
        # is too late) and works again once the record is back in the queue.
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=3600) as h:
                original = h.queue._record_failure
                answers = []

                async def record_failure(index, job, error):
                    answers.append(h.queue.cancel(job.download_id))
                    await original(index, job, error)

                h.queue._record_failure = record_failure
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await until(lambda: a in h.queue._delayed)
                answers.append(await h.queue.cancel_queued(a))
                return answers, await h.status(a)

        answers, status = asyncio.run(scenario())
        assert answers == [False, True]
        assert status == db.STATUS_CANCELLED

    def test_cancel_racing_a_claim_is_honoured(self, tmp_path):
        # Whichever of cancel and the worker's claim wins, the download
        # must not complete once the cancel was accepted.
        async def scenario():
            outcomes = []
            async with Harness(tmp_path) as h:
                h.queue.start()
                for n in range(1, 21):
                    a = await h.add(f"{n}.mkv", n)
                    await h.queue.enqueue(Job(a))
                    for _ in range(n % 4):
                        await asyncio.sleep(0)
                    accepted = await h.queue.cancel_queued(a)
                    outcomes.append((a, accepted))
                for a, _ in outcomes:
                    async def settled(a=a):
                        return await h.status(a) in (db.STATUS_CANCELLED, db.STATUS_COMPLETED)
                    await until(settled)
                return [(accepted, await h.status(a)) for a, accepted in outcomes]

        results = asyncio.run(scenario())
        assert all(status == db.STATUS_CANCELLED for accepted, status in results if accepted)
        assert any(accepted for accepted, _ in results)

    def test_error_then_retry_succeeds(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=0) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await h.wait_status(a, db.STATUS_COMPLETED)
                return h.telegram.calls

        assert asyncio.run(scenario()) == [1, 1]


class TestSourceMessage:
    def test_connection_error_is_retried_not_failed(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=0) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.lookup_fail[1] = 1
                await h.queue.enqueue(Job(a))
                await h.wait_status(a, db.STATUS_COMPLETED)
                return h.telegram.calls

        assert asyncio.run(scenario()) == [1]

    def test_deleted_message_fails_permanently(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=0) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.missing.add(1)
                await h.queue.enqueue(Job(a))
                await h.wait_status(a, db.STATUS_FAILED)
                return await h.db.get_download(a), h.queue._delayed

        record, delayed = asyncio.run(scenario())
        assert record["error"] == "Source message is no longer available"
        assert delayed == {}


class TestRetryWaits:
    def test_backoff_does_not_hold_a_worker(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=3600) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                b = await h.add("b.mkv", 2)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await h.queue.enqueue(Job(b))
                await h.wait_status(b, db.STATUS_COMPLETED)
                return await h.status(a), a in h.queue._delayed

        status, waiting = asyncio.run(scenario())
        assert status == db.STATUS_QUEUED
        assert waiting

    def test_cancel_during_backoff(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=3600) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await until(lambda: a in h.queue._delayed)
                task = h.queue._delayed[a][0]

                assert await h.queue.cancel_queued(a)
                await settle()
                return await h.status(a), h.queue._delayed, task.cancelled()

        status, delayed, cancelled = asyncio.run(scenario())
        assert status == db.STATUS_CANCELLED
        assert delayed == {}
        assert cancelled

    def test_promote_during_backoff_runs_it_now(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=3600) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await until(lambda: a in h.queue._delayed)

                assert await h.queue.promote(a)
                await h.wait_status(a, db.STATUS_COMPLETED)
                await settle()
                return h.telegram.calls, h.queue._delayed

        calls, delayed = asyncio.run(scenario())
        assert calls == [1, 1]
        assert delayed == {}

    def test_delete_during_backoff(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=3600) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await until(lambda: a in h.queue._delayed)

                await h.db.delete_download(a)
                h.queue.forget(a)
                return h.queue._delayed, h.queue._entries

        assert asyncio.run(scenario()) == ({}, {})

    def test_requeue_while_paused_waits_for_resume(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=0) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                await h.db.update_download(a, status=db.STATUS_DOWNLOADING)
                h.queue.pause()

                await h.queue._retry_after_backoff(Job(a), RuntimeError("x"))
                await asyncio.sleep(0.2)
                calls_while_paused = list(h.telegram.calls)

                h.queue.resume()
                await h.wait_status(a, db.STATUS_COMPLETED)
                return calls_while_paused

        assert asyncio.run(scenario()) == []

    def test_stop_cancels_pending_waits(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, retry_backoff_seconds=3600) as h:
                h.queue.start()
                a = await h.add("a.mkv", 1)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await until(lambda: a in h.queue._delayed)
                task = h.queue._delayed[a][0]
                await h.queue.stop()
                return task.done(), h.queue._delayed

        done, delayed = asyncio.run(scenario())
        assert done
        assert delayed == {}

    def test_worker_survives_error_in_its_error_handling(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path, max_download_retries=0) as h:
                async def broken_fail(job, error):
                    raise RuntimeError("database is locked")

                h.queue._fail = broken_fail
                h.queue.start()
                a = await h.add("a.mkv", 1)
                b = await h.add("b.mkv", 2)
                h.telegram.fail[1] = 1
                await h.queue.enqueue(Job(a))
                await h.queue.enqueue(Job(b))
                await h.wait_status(b, db.STATUS_COMPLETED)
                return h.telegram.calls

        assert asyncio.run(scenario()) == [1, 2]


class TestRestartRecovery:
    def test_restart_keeps_queue_and_finished_imports(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                low = await h.add("low.mkv", 1)
                high = await h.add("high.mkv", 2, priority=5)
                running = await h.add("running.mkv", 3)
                await h.db.update_download(running, status=db.STATUS_DOWNLOADING)

                finished = await h.add("finished.mkv", 4)
                record = await h.db.get_download(finished)
                open(record["dest_path"], "w").close()
                await h.db.mark_file_written(finished, status=db.STATUS_IMPORTING)

                lost = await h.add("lost.mkv", 5)
                await h.db.mark_file_written(lost, status=db.STATUS_IMPORTING)

                result = await h.db.recover_after_restart()
                statuses = {i: await h.status(i) for i in (running, finished, lost)}
                return result, statuses, (low, high, running, finished, lost)

        result, statuses, (low, high, running, finished, lost) = asyncio.run(scenario())
        assert [r["id"] for r in result["queued"]] == [high, low]
        assert result["failed"] == 2
        assert result["completed"] == 1
        assert statuses == {
            running: db.STATUS_FAILED,
            finished: db.STATUS_COMPLETED,
            lost: db.STATUS_FAILED,
        }

    def test_retry_after_restart_reuses_own_finished_file(self, tmp_path):
        # Review A2(a): restart while importing, then retry.
        async def scenario():
            async with Harness(tmp_path) as h:
                a = await h.add("a.mkv", 1)
                record = await h.db.get_download(a)
                open(record["dest_path"], "w").close()
                await h.db.mark_file_written(a, status=db.STATUS_IMPORTING)
                await h.db.recover_after_restart()
                retried = await h.db.requeue_download(a)
                return record["dest_path"], retried["dest_path"]

        before, after = asyncio.run(scenario())
        assert after == before


class TestImportStatus:
    def _check(self, tmp_path, monkeypatch, build, history=None):
        import worker

        async def fake_history(url, key):
            return history

        monkeypatch.setattr(worker, "fetch_imported_paths", fake_history)

        async def scenario():
            async with Harness(tmp_path) as h:
                a = await h.add("a.mkv", 1)
                await h.db.update_download(a, status=db.STATUS_COMPLETED)
                path = (await h.db.get_download(a))["dest_path"]
                await build(h, a, path)
                await h.queue._check_imports()
                return (await h.db.get_download(a))["import_status"]

        return asyncio.run(scenario())

    def test_moved_flips_back_when_file_reappears(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await self._written(h, a, path)
            await h.db.update_download(a, import_status=db.IMPORT_MOVED)

        assert self._check(tmp_path, monkeypatch, build) == db.IMPORT_PENDING

    def test_missing_file_is_only_moved(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await h.db.update_download(a, import_status=db.IMPORT_PENDING)

        assert self._check(tmp_path, monkeypatch, build) == db.IMPORT_MOVED

    def test_missing_download_dir_leaves_status_alone(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await h.db.update_download(
                a, import_status=db.IMPORT_PENDING,
                dest_path=str(tmp_path / "unmounted" / "a.mkv"),
            )

        assert self._check(tmp_path, monkeypatch, build) == db.IMPORT_PENDING

    def test_confirmed_import_is_final(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await self._written(h, a, path)
            await h.db.update_download(a, import_status=db.IMPORT_CONFIRMED)

        # History no longer lists it (scrolled past 200 entries).
        result = self._check(tmp_path, monkeypatch, build, history={})
        assert result == db.IMPORT_CONFIRMED

    def _written(self, h, a, path):
        # The record wrote its file now (sets written_at and ownership).
        open(path, "w").close()
        return h.db.mark_file_written(a, status=db.STATUS_COMPLETED)

    def test_history_confirms_import(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await self._written(h, a, path)
            history[path] = datetime.now(timezone.utc)

        history = {}
        assert self._check(tmp_path, monkeypatch, build, history=history) == db.IMPORT_CONFIRMED

    def test_older_import_of_same_path_does_not_confirm(self, tmp_path, monkeypatch):
        # History shows this path imported an hour ago: an earlier file.
        async def build(h, a, path):
            await self._written(h, a, path)
            history[path] = datetime.now(timezone.utc) - timedelta(hours=1)

        history = {}
        assert self._check(tmp_path, monkeypatch, build, history=history) == db.IMPORT_PENDING

    def test_small_clock_skew_still_confirms(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await self._written(h, a, path)
            history[path] = datetime.now(timezone.utc) - timedelta(seconds=30)

        history = {}
        assert self._check(tmp_path, monkeypatch, build, history=history) == db.IMPORT_CONFIRMED

    def test_undated_history_entry_does_not_confirm(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            await self._written(h, a, path)
            history[path] = None

        history = {}
        assert self._check(tmp_path, monkeypatch, build, history=history) == db.IMPORT_PENDING

    def test_another_records_new_file_does_not_revive_old_record(self, tmp_path, monkeypatch):
        # Review 8: an old "moved" record's path now holds a newer record's
        # file. Only the newer one is pending (and re-announced).
        async def build(h, a, path):
            await h.db.update_download(a, import_status=db.IMPORT_MOVED)
            newer = await h.add("a.mkv", 2)
            await h.db.update_download(newer, dest_path=path)
            open(path, "w").close()
            await h.db.mark_file_written(newer, status=db.STATUS_COMPLETED)

        assert self._check(tmp_path, monkeypatch, build) == db.IMPORT_MOVED

    def test_migrated_rows_fall_back_to_newest_completed(self, tmp_path, monkeypatch):
        # No ownership recorded (pre-upgrade rows): the newest completed
        # record with the path is treated as the file's owner.
        async def build(h, a, path):
            newer = await h.add("new.mkv", 3)
            await h.db.update_download(newer, dest_path=path, status=db.STATUS_COMPLETED)
            await h.db.update_download(a, import_status=db.IMPORT_MOVED)
            open(path, "w").close()

        # `newer` is the likelier writer of the file, so `a` stays moved.
        assert self._check(tmp_path, monkeypatch, build) == db.IMPORT_MOVED


class TestArrDates:
    def test_parses_dotnet_dates(self):
        from utils.arr_status import parse_arr_date

        assert parse_arr_date("2024-05-01T12:34:56.1234567Z") == datetime(
            2024, 5, 1, 12, 34, 56, 123456, tzinfo=timezone.utc,
        )
        assert parse_arr_date("2024-05-01T12:34:56Z").tzinfo == timezone.utc
        assert parse_arr_date("2024-05-01T14:34:56+02:00") == datetime(
            2024, 5, 1, 12, 34, 56, tzinfo=timezone.utc,
        )
        assert parse_arr_date(None) is None
        assert parse_arr_date("yesterday") is None

    def test_history_keeps_latest_date_per_path(self, monkeypatch):
        import httpx

        from utils import arr_status

        records = [
            {"date": "2024-05-01T10:00:00Z", "data": {"droppedPath": "/dl/a.mkv"}},
            {"date": "2024-05-03T10:00:00Z", "data": {"droppedPath": "/dl/a.mkv"}},
            {"date": None, "data": {"droppedPath": "/dl/b.mkv"}},
            {"date": "2024-05-02T10:00:00Z", "data": {}},
        ]
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"records": records})
        )
        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            arr_status.httpx, "AsyncClient",
            lambda **kw: real_client(transport=transport, **kw),
        )

        result = asyncio.run(arr_status.fetch_imported_paths("http://arr", "key"))

        assert result == {
            "/dl/a.mkv": datetime(2024, 5, 3, 10, tzinfo=timezone.utc),
            "/dl/b.mkv": None,
        }


class TestRenotifyOwnership:
    def test_only_the_files_owner_is_reannounced(self, tmp_path):
        async def scenario():
            async with Harness(tmp_path) as h:
                old = await h.add("a.mkv", 1)
                path = (await h.db.get_download(old))["dest_path"]
                await h.db.update_download(old, status=db.STATUS_COMPLETED, import_status=db.IMPORT_MOVED)
                new = await h.add("a.mkv", 2)
                await h.db.update_download(new, dest_path=path)
                open(path, "w").close()
                await h.db.mark_file_written(new, status=db.STATUS_COMPLETED)

                await h.queue._renotify_pending()
                rows = {i: await h.db.get_download(i) for i in (old, new)}
                try:
                    await h.queue.renotify(old)
                    manual = "allowed"
                except ValueError:
                    manual = "refused"
                return rows[old]["arr_result"], rows[new]["arr_result"], manual

        old_result, new_result, manual = asyncio.run(scenario())
        assert old_result is None
        assert new_result == "Radarr scan failed"  # no Radarr in tests
        assert manual == "refused"
