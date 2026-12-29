import asyncio
import itertools
import logging
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from telethon.errors import FloodWaitError
from telethon.tl.types import MessageEmpty

import db
from config import Config
from db import Database
from events import EventBus
from utils.arr_status import fetch_imported_paths
from utils.radarr import trigger_radarr_scan
from utils.schedule import in_window
from utils.sonarr import trigger_sonarr_scan
from utils.telegram_helpers import (
    format_size,
    format_speed,
    make_progress_bar,
)

logger = logging.getLogger(__name__)

# How often to re-check whether the queue was resumed / the download window
# opened, and how often to look for completed imports.
GATE_POLL_SECONDS = 30
IMPORT_CHECK_SECONDS = 120


class DownloadCancelled(Exception):
    # Raised from inside the Telethon progress_callback to abort an
    # in-flight download when the user deletes it from the web dashboard.
    pass


@dataclass
class Job:
    # A unit of work handed to a worker: which record to process, and the
    # Telegram status message to keep editing (None for web-triggered retries).
    download_id: int
    status_message: object | None = None
    attempt: int = 0


class DownloadQueue:
    # Owns the asyncio queue and a pool of workers that download files one
    # (or a few) at a time, update the database, edit the Telegram status
    # message, and broadcast progress to the web dashboard.

    def __init__(
        self,
        client,
        database: Database,
        bus: EventBus,
        config: Config,
    ) -> None:
        self.client = client
        self.db = database
        self.bus = bus
        self.config = config

        # Entries are (-priority, seq, download_id), so the highest priority
        # runs first (the order the dashboard shows: priority DESC, id ASC)
        # and seq keeps FIFO order within a priority. A record has at most
        # one live entry, the one in _entries with the same seq; older ones
        # (e.g. left behind by a promote) are skipped when dequeued.
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._entries: dict[int, tuple[int, Job]] = {}
        # Jobs waiting out a retry backoff or Telegram flood wait. The wait
        # runs as its own task so it doesn't hold a worker.
        self._delayed: dict[int, tuple[asyncio.Task, Job]] = {}
        self._paused = False
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._import_task: asyncio.Task | None = None
        self._workers: list[asyncio.Task] = []
        self._cancel_requested: set[int] = set()
        # Records a worker is handling, and the subset a cancel can still
        # take effect on (dropped once the job's outcome is decided: the
        # finished file is being moved into place, or a failure is being
        # recorded).
        self._running: set[int] = set()
        self._cancellable: set[int] = set()
        self._notify_task: asyncio.Task | None = None
        self._retention_task: asyncio.Task | None = None

    # lifecycle
    def start(self) -> None:
        count = max(1, self.config.max_concurrent_downloads)

        for index in range(count):
            task = asyncio.create_task(self._run_worker(index))
            self._workers.append(task)

        logger.info("Started %d download worker(s)", count)

        if self.config.notify_interval_minutes > 0:
            self._notify_task = asyncio.create_task(self._run_periodic_notify())
            logger.info(
                "Re-notifying Sonarr/Radarr about pending files every %d minute(s)",
                self.config.notify_interval_minutes,
            )

        self._import_task = asyncio.create_task(self._run_import_checker())

        if self.config.retention_days > 0:
            self._retention_task = asyncio.create_task(self._run_periodic_retention())
            logger.info(
                "Pruning download history older than %d day(s) daily",
                self.config.retention_days,
            )

    async def stop(self) -> None:
        tasks = [*self._workers, *(task for task, _ in self._delayed.values())]
        tasks += [
            t for t in (self._notify_task, self._retention_task, self._import_task)
            if t
        ]

        for task in tasks:
            task.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._delayed.clear()

    async def enqueue(self, job: Job, priority: int = 0) -> None:
        self._put(job, priority)
        await self._publish(job.download_id, "queued")

    def _put(self, job: Job, priority: int = 0) -> None:
        # Replaces any earlier entry or pending delayed requeue for the
        # record, so it is never in the queue twice.
        delayed = self._delayed.pop(job.download_id, None)

        if delayed and delayed[0] is not asyncio.current_task():
            delayed[0].cancel()

        seq = next(self._seq)
        self._entries[job.download_id] = (seq, job)
        self._queue.put_nowait((-priority, seq, job.download_id))

    def forget(self, download_id: int) -> None:
        # The record was deleted: drop its queue entry and any delayed retry.
        self._entries.pop(download_id, None)
        delayed = self._delayed.pop(download_id, None)

        if delayed:
            delayed[0].cancel()

    # pause / schedule
    @property
    def paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        # Only gates *starting* jobs; a download already in flight finishes.
        self._paused = True
        self._resume_event.clear()
        self._broadcast_state()

    def resume(self) -> None:
        self._paused = False
        self._resume_event.set()
        self._broadcast_state()

    def in_download_window(self) -> bool:
        return in_window(
            datetime.now().time(),
            self.config.download_window_start,
            self.config.download_window_end,
        )

    def state(self) -> dict:
        return {
            "paused": self._paused,
            "in_window": self.in_download_window(),
            "window_start": self.config.download_window_start,
            "window_end": self.config.download_window_end,
            "speed_limit_kbps": self.config.max_download_speed_kbps,
        }

    def _broadcast_state(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        loop.create_task(self.bus.publish({"type": "queue", **self.state()}))

    def _allowed(self) -> bool:
        return not self._paused and self.in_download_window()

    async def _wait_until_allowed(self) -> None:
        while not self._allowed():
            if self._paused:
                await self._resume_event.wait()
            else:
                await asyncio.sleep(GATE_POLL_SECONDS)

    async def promote(self, download_id: int) -> bool:
        # Moves a queued download to the front by giving it a priority above
        # every other record and re-adding it at that priority. Its previous
        # entry goes stale; a pending delayed retry is replaced and runs now.
        record = await self.db.get_download(download_id)

        if not record or record["status"] != db.STATUS_QUEUED:
            return False

        await self.db.promote_download(download_id)
        record = await self.db.get_download(download_id)
        current = self._entries.get(download_id) or self._delayed.get(download_id)
        job = current[1] if current else Job(download_id)
        self._put(job, record["priority"])
        await self._publish(download_id, "queued")
        return True

    def cancel(self, download_id: int) -> bool:
        # Interrupts an in-flight download: the progress callback raises on
        # its next tick, and a download that ends any other way first is
        # recorded as cancelled too. Returns False when no worker is
        # running the record (anymore), so a cancel can't linger and hit a
        # later retry of it.
        if download_id not in self._cancellable:
            return False

        self._cancel_requested.add(download_id)
        return True

    async def cancel_queued(self, download_id: int) -> bool:
        # Cancels a job that hasn't started downloading yet (including one
        # waiting out a retry delay), preserving its history (unlike delete,
        # which removes the row entirely). The status change is conditional,
        # so it can't race a worker claiming the record; if a worker won,
        # the cancel goes to the running download instead.
        if await self.db.cancel_if_queued(download_id, error="Cancelled by user"):
            self.forget(download_id)
            await self._publish(download_id, "cancelled")
            return True

        return self.cancel(download_id)

    async def renotify(self, download_id: int) -> str:
        # The Sonarr/Radarr scan command is fire-and-forget: if the title
        # wasn't requested through Seerr, the *arr app just ignores it and
        # the file sits in the incoming folder untouched. Re-triggering the
        # scan is what lets a later Seerr request pick it up without
        # restarting telefin. Raises LookupError (record missing) or
        # ValueError (not eligible) for the caller to translate into an
        # HTTP status.
        record = await self.db.get_download(download_id)

        if not record:
            raise LookupError(f"Download {download_id} not found")

        if record["status"] != db.STATUS_COMPLETED:
            raise ValueError(f"Cannot notify a {record['status']} download")

        dest_path = record["dest_path"]

        if not dest_path or not os.path.exists(dest_path):
            raise ValueError(
                "File is no longer at the download path "
                "(already imported, or removed)"
            )

        if await self.db.file_owner(dest_path) != download_id:
            raise ValueError(
                "The file at this path now belongs to another download"
            )

        arr_result = await self._trigger_arr(record["media_type"], dest_path)
        await self.db.update_download(
            download_id, arr_result=arr_result, import_status=db.IMPORT_PENDING
        )
        await self._publish(download_id, "completed")
        return arr_result

    async def _run_periodic_notify(self) -> None:
        interval = self.config.notify_interval_minutes * 60

        while True:
            try:
                await asyncio.sleep(interval)
                await self._renotify_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Periodic Sonarr/Radarr re-notify sweep failed")

    async def _renotify_pending(self) -> None:
        # Completed downloads whose file is still sitting at dest_path
        # haven't been imported by Sonarr/Radarr yet (a successful import
        # moves the file out), so re-announce just those.
        records = await self.db.list_downloads(status=db.STATUS_COMPLETED, limit=1000)
        pending = [
            r for r in records
            if r["dest_path"]
            and os.path.exists(r["dest_path"])
            and r.get("import_status") != db.IMPORT_CONFIRMED
            # A file another record wrote there later is that record's.
            and await self.db.file_owner(r["dest_path"]) == r["id"]
        ]

        if not pending:
            return

        logger.info(
            "Re-notifying Sonarr/Radarr about %d file(s) still pending import",
            len(pending),
        )

        for record in pending:
            try:
                arr_result = await self._trigger_arr(
                    record["media_type"], record["dest_path"]
                )
                await self.db.update_download(
                    record["id"], arr_result=arr_result, import_status=db.IMPORT_PENDING
                )
                await self._publish(record["id"], "completed")
            except Exception as e:
                logger.warning("Re-notify failed for %s: %s", record["id"], e)

    async def _run_import_checker(self) -> None:
        while True:
            try:
                await asyncio.sleep(IMPORT_CHECK_SECONDS)
                await self._check_imports()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Import status sweep failed")

    async def _check_imports(self) -> None:
        # Confirmed "imported" means Sonarr/Radarr's history shows the path
        # imported after this record's file was written there (an older
        # entry for the same path is an earlier file's import); that is
        # final. "moved" only means this record's file has left dest_path,
        # which an unmounted drive (often still an empty mount point) looks
        # like too, so it goes back to "pending" if the file reappears --
        # but only for the record that owns the file: a different record's
        # new file at the same path doesn't make an old one pending again.
        # When the download directory itself is missing, nothing is known
        # and the status is left alone.
        records = await self.db.list_downloads(status=db.STATUS_COMPLETED, limit=1000)
        waiting = [
            r for r in records if r.get("import_status") != db.IMPORT_CONFIRMED
        ]

        if not waiting:
            return

        history: dict[str, dict | None] = {}

        for record in waiting:
            media_type = record["media_type"]

            if media_type not in history:
                if media_type == "tv":
                    url, key = self.config.sonarr_url, self.config.sonarr_api_key
                else:
                    url, key = self.config.radarr_url, self.config.radarr_api_key

                history[media_type] = await fetch_imported_paths(url, key)

            imported = history[media_type]
            dest_path = record["dest_path"]

            if imported and dest_path in imported and _imported_after_write(
                imported[dest_path], record,
            ):
                new_status = db.IMPORT_CONFIRMED
            elif not dest_path:
                new_status = db.IMPORT_MOVED
            elif not os.path.isdir(os.path.dirname(dest_path)):
                continue
            elif (
                os.path.exists(dest_path)
                and await self.db.file_owner(dest_path) == record["id"]
            ):
                new_status = db.IMPORT_PENDING
            else:
                new_status = db.IMPORT_MOVED

            if new_status != record.get("import_status"):
                await self.db.update_download(record["id"], import_status=new_status)
                await self._publish(record["id"], "completed")

    async def _run_periodic_retention(self) -> None:
        while True:
            try:
                removed = await self.db.delete_old_downloads(self.config.retention_days)
                if removed:
                    logger.info(
                        "Pruned %d old download record(s) (retention: %d day(s))",
                        removed, self.config.retention_days,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Retention sweep failed")

            await asyncio.sleep(24 * 3600)

    # worker loop
    async def _run_worker(self, index: int) -> None:
        while True:
            await self._wait_until_allowed()
            entry = await self._queue.get()

            try:
                _, seq, download_id = entry
                current = self._entries.get(download_id)

                if current is None or current[0] != seq:
                    continue  # superseded (promoted, cancelled or deleted)

                if not self._allowed():
                    # Paused, or the window closed, while this worker sat
                    # in get(). Put the same entry back (it keeps its place)
                    # and wait for the gate again instead of starting it.
                    self._queue.put_nowait(entry)
                    continue

                del self._entries[download_id]
                await self._run_job(index, current[1])
            finally:
                self._queue.task_done()

    async def _run_job(self, index: int, job: Job) -> None:
        self._running.add(job.download_id)
        self._cancellable.add(job.download_id)

        try:
            await self._process(job)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # A cancel requested mid-download wins over whatever else ended
            # it (e.g. a network error before the next progress tick).
            if job.download_id in self._cancel_requested:
                e = DownloadCancelled(f"Download {job.download_id} cancelled")
            # Decided: a cancel arriving from here on would be ignored (the
            # job may be about to go back into the queue), so refuse it
            # instead. Once the record is queued again, cancelling it works
            # the normal way.
            self._cancellable.discard(job.download_id)
            await self._record_failure(index, job, e)
        finally:
            self._running.discard(job.download_id)
            self._cancellable.discard(job.download_id)
            self._cancel_requested.discard(job.download_id)

    async def _record_failure(self, index: int, job: Job, error: Exception) -> None:
        try:
            if isinstance(error, DownloadCancelled):
                logger.info("Job %s cancelled", job.download_id)
                await self.db.update_download(
                    job.download_id,
                    status=db.STATUS_CANCELLED,
                    error="Cancelled by user",
                    completed_at=_now_iso(),
                )
                await self._publish(job.download_id, "cancelled")
                await self._edit(job.status_message, "Download cancelled")
            elif isinstance(error, FloodWaitError):
                await self._retry_after_flood_wait(job, error)
            else:
                logger.error(
                    "Worker %d failed on job %s", index, job, exc_info=error,
                )

                if job.attempt < self.config.max_download_retries:
                    await self._retry_after_backoff(job, error)
                else:
                    await self._fail(job, str(error))
        except asyncio.CancelledError:
            raise
        except Exception:
            # Recording the outcome failed too (e.g. the database errored).
            # Log it and keep the worker alive for the next job.
            logger.exception(
                "Worker %d could not record the outcome of job %s",
                index, job.download_id,
            )

    async def _retry_after_backoff(self, job: Job, error: Exception) -> None:
        delay = self.config.retry_backoff_seconds * (2 ** job.attempt)
        next_job = Job(job.download_id, job.status_message, job.attempt + 1)

        logger.info(
            "Retrying job %s in %ds (attempt %d/%d) after: %s",
            job.download_id, delay, next_job.attempt,
            self.config.max_download_retries, error,
        )

        await self._requeue_after(
            next_job, delay,
            error=f"Retrying after error: {error}",
            notice=(
                f"Download failed, retrying in {delay}s "
                f"(attempt {next_job.attempt}/{self.config.max_download_retries})\n\n"
                f"`{error}`"
            ),
        )

    async def _retry_after_flood_wait(self, job: Job, error: FloodWaitError) -> None:
        # Telegram tells us exactly how long to back off; this doesn't
        # count against max_download_retries (it's rate limiting, not a
        # failure) and the job keeps its original attempt count.
        delay = error.seconds + 1

        logger.warning(
            "Job %s hit a Telegram flood-wait, retrying in %ds",
            job.download_id, delay,
        )

        await self._requeue_after(
            job, delay,
            error=f"Waiting on Telegram rate limit ({delay}s)",
            notice=f"Telegram rate limit hit, retrying in {delay}s...",
        )

    async def _requeue_after(self, job: Job, delay: float, *, error: str, notice: str) -> None:
        # Marks the record queued straight away (so cancel and promote work
        # on it during the wait) and puts the job back after `delay` from a
        # separate task, leaving this worker free for other jobs.
        await self.db.update_download(
            job.download_id, status=db.STATUS_QUEUED, error=error,
        )

        # Registered right after the status change (no await in between),
        # so a queued record always has an entry, a delayed requeue or a
        # worker, and a cancel from now on finds and stops this one.
        previous = self._delayed.pop(job.download_id, None)
        if previous:
            previous[0].cancel()

        task = asyncio.create_task(self._put_later(job, delay))
        self._delayed[job.download_id] = (task, job)

        await self._publish(job.download_id, "queued")
        await self._edit(job.status_message, notice)

    async def _put_later(self, job: Job, delay: float) -> None:
        await asyncio.sleep(delay)

        record = await self.db.get_download(job.download_id)

        # Only now leave _delayed, with no await before _put below, so the
        # record is never queued in the database without a queue entry.
        current = self._delayed.get(job.download_id)
        if not current or current[0] is not asyncio.current_task():
            return  # replaced or cancelled meanwhile

        del self._delayed[job.download_id]

        # Deleted, cancelled or already re-added meanwhile: nothing to do.
        if (
            not record
            or record["status"] != db.STATUS_QUEUED
            or job.download_id in self._entries
        ):
            return

        self._put(job, record.get("priority") or 0)

    async def _process(self, job: Job) -> None:
        record = await self.db.get_download(job.download_id)

        if not record:
            logger.warning("Job %s has no record, skipping", job.download_id)
            return

        # Claim the record atomically: if it was cancelled, or another
        # worker already started it, the claim fails and the job is dropped.
        if not await self.db.claim_download(record["id"]):
            logger.info(
                "Job %s no longer queued (status=%s), skipping",
                job.download_id, record["status"],
            )
            return

        await self._publish(record["id"], "downloading")

        message = await self._resolve_source_message(record)

        if message is None:
            await self._fail(job, "Source message is no longer available")
            return

        space_error = self._check_disk_space(record)

        if space_error:
            await self._fail(job, space_error)
            return

        status = job.status_message
        await self._edit(status, f"⬇️ Downloading `{record['filename']}`...")

        tracker = _ProgressTracker(self.config.progress_interval)

        async def on_progress(current: int, total: int) -> None:
            await self._on_progress(record, status, tracker, current, total)

        dest_path = record["dest_path"]
        tmp_path = dest_path + ".part"

        try:
            downloaded = await self.client.download_media(
                message,
                file=tmp_path,
                progress_callback=on_progress,
            )
            # Telethon returns the path it actually wrote. Paths are unique
            # per record (see Database.add_forward), so this is
            # tmp_path; if it ever isn't, move the file that was written.
            if isinstance(downloaded, str) and downloaded != tmp_path:
                tmp_path = downloaded

            # Last point a cancel can take effect: one accepted after the
            # final progress tick still wins. From here on cancel() refuses
            # (the endpoint answers 409), so an accepted cancel never ends
            # in a completed download.
            if record["id"] in self._cancel_requested:
                raise DownloadCancelled(f"Download {record['id']} cancelled")
            self._cancellable.discard(record["id"])

            os.replace(tmp_path, dest_path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

        size = os.path.getsize(dest_path) if os.path.exists(dest_path) else 0
        await self.db.mark_file_written(
            record["id"],
            status=db.STATUS_IMPORTING,
            downloaded=size,
            size=size or record["size"],
        )
        await self._publish(record["id"], "importing")

        arr_result = await self._trigger_arr(record["media_type"], dest_path)

        await self.db.update_download(
            record["id"],
            status=db.STATUS_COMPLETED,
            arr_result=arr_result,
            import_status=db.IMPORT_PENDING,
            completed_at=_now_iso(),
        )
        await self._publish(record["id"], "completed")

        await self._edit(
            status,
            f"✅ Download complete\n\n"
            f"Type: {_media_label(record['media_type'])}\n"
            f"File: `{record['filename']}`\n"
            f"Size: {format_size(size)}\n"
            f"Path: `{dest_path}`\n\n"
            f"{arr_result}",
        )

    # helpers
    def _check_disk_space(self, record: dict) -> str | None:
        # record["size"] is 0 when Telegram didn't report a document size
        # up front; nothing to compare against, so let the download proceed.
        expected = record["size"]

        if not expected:
            return None

        try:
            free = shutil.disk_usage(os.path.dirname(record["dest_path"])).free
        except OSError as e:
            logger.warning("Could not check free disk space: %s", e)
            return None

        if free < expected:
            return (
                f"Not enough disk space: need {format_size(expected)}, "
                f"only {format_size(free)} free"
            )

        return None

    async def _resolve_source_message(self, record: dict):
        # The message, or None if it no longer exists (Telethon returns None,
        # or MessageEmpty, for a deleted message): only that is a permanent
        # failure. Errors (no connection, flood wait, server errors) are
        # raised into the normal retry path.
        message = await self.client.get_messages(
            record["chat_id"],
            ids=record["message_id"],
        )

        if message is None or isinstance(message, MessageEmpty):
            return None

        return message

    async def _on_progress(
        self,
        record: dict,
        status,
        tracker: "_ProgressTracker",
        current: int,
        total: int,
    ) -> None:
        if record["id"] in self._cancel_requested:
            raise DownloadCancelled(f"Download {record['id']} cancelled")

        delay = tracker.throttle_delay(
            current, self.config.max_download_speed_kbps * 1024
        )

        if delay > 0:
            await asyncio.sleep(delay)

        if not tracker.should_update(current):
            return

        speed = tracker.speed(current)
        fraction = (current / total) if total else 0.0

        await self.db.update_download(
            record["id"],
            downloaded=current,
            size=total or record["size"],
        )

        await self.bus.publish({
            "type": "progress",
            "id": record["id"],
            "downloaded": current,
            "size": total,
            "speed": speed,
        })

        bar = make_progress_bar(fraction)
        percent = int(fraction * 100)

        await self._edit(
            status,
            f"⬇️ Downloading `{record['filename']}`\n\n"
            f"{bar} {percent}%\n"
            f"{format_size(current)} / {format_size(total)}"
            f" • {format_speed(speed)}",
        )

    async def _trigger_arr(self, media_type: str, path: str) -> str:
        if media_type == "tv":
            ok = await trigger_sonarr_scan(
                path, self.config.sonarr_url, self.config.sonarr_api_key
            )
            return "Sonarr notified" if ok else "Sonarr scan failed"

        ok = await trigger_radarr_scan(
            path, self.config.radarr_url, self.config.radarr_api_key
        )
        return "Radarr notified" if ok else "Radarr scan failed"

    async def _fail(self, job: Job, error: str) -> None:
        await self.db.update_download(
            job.download_id,
            status=db.STATUS_FAILED,
            error=error,
            completed_at=_now_iso(),
        )
        await self._publish(job.download_id, "failed")
        await self._edit(job.status_message, f"Download failed\n\n`{error}`")

    async def _edit(self, message, text: str) -> None:
        if message is None:
            return

        try:
            await message.edit(text, parse_mode="md")
        except Exception:
            # Ignore "message not modified" and transient edit failures.
            pass

    async def _publish(self, download_id: int, status: str) -> None:
        record = await self.db.get_download(download_id)

        if record:
            await self.bus.publish({
                "type": "status",
                "status": status,
                "download": record,
            })


class _ProgressTracker:
    # Throttles updates and estimates transfer speed between samples.

    def __init__(self, interval: int) -> None:
        self.interval = max(1, interval)
        self._last_time = time.monotonic()
        self._last_bytes = 0
        self._speed = 0.0
        self._started = self._last_time

    def throttle_delay(self, current: int, limit_bytes_per_sec: int) -> float:
        # Seconds to sleep so the average rate since this download began
        # stays at or below the limit. 0 means unlimited. Applied per
        # download, so total bandwidth is limit * concurrent downloads.
        if limit_bytes_per_sec <= 0:
            return 0.0

        elapsed = time.monotonic() - self._started
        return max(0.0, current / limit_bytes_per_sec - elapsed)

    def should_update(self, current: int) -> bool:
        now = time.monotonic()

        if now - self._last_time < self.interval:
            return False

        elapsed = now - self._last_time

        if elapsed > 0:
            self._speed = (current - self._last_bytes) / elapsed

        self._last_time = now
        self._last_bytes = current
        return True

    def speed(self, current: int) -> float:
        return max(0.0, self._speed)


# How far Sonarr/Radarr's clock may be behind ours when comparing an import
# time with when the file was written.
CLOCK_SKEW = timedelta(minutes=2)


def _imported_after_write(imported_at: datetime | None, record: dict) -> bool:
    # A history entry counts for this record only if it is newer than the
    # record's file (minus some clock skew). An entry without a date can't
    # be told apart from an earlier import of the same path, so it doesn't
    # count; the file leaving dest_path still marks the record "moved".
    written = _parse_iso(record.get("written_at") or record.get("completed_at"))

    if written is None:
        # No time known for the file at all (written_at is only recorded
        # from this version on, and completed_at is missing): as before, a
        # path match is enough.
        return True

    return imported_at is not None and imported_at >= written - CLOCK_SKEW


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None

    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _media_label(media_type: str) -> str:
    return "TV Show" if media_type == "tv" else "Movie"
