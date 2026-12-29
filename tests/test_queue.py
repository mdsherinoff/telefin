import asyncio
import inspect
import os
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
            await h.db.update_download(a, import_status=db.IMPORT_MOVED)
            open(path, "w").close()  # the drive was remounted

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
            await h.db.update_download(a, import_status=db.IMPORT_CONFIRMED)
            open(path, "w").close()

        # History no longer lists it (scrolled past 200 entries).
        result = self._check(tmp_path, monkeypatch, build, history=set())
        assert result == db.IMPORT_CONFIRMED

    def test_history_confirms_import(self, tmp_path, monkeypatch):
        async def build(h, a, path):
            open(path, "w").close()
            history.add(path)

        history = set()
        assert self._check(tmp_path, monkeypatch, build, history=history) == db.IMPORT_CONFIRMED
