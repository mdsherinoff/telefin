import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
import aiosqlite

from utils.telegram_helpers import sanitize_filename

logger = logging.getLogger(__name__)

STATUS_QUEUED = "queued"
STATUS_DOWNLOADING = "downloading"
STATUS_IMPORTING = "importing"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_CANCELLED = "cancelled"

# Statuses that are still "in flight" and should be reset on a fresh start.
NON_TERMINAL = (STATUS_QUEUED, STATUS_DOWNLOADING, STATUS_IMPORTING)

# Finished statuses eligible for retention pruning.
TERMINAL = (STATUS_COMPLETED, STATUS_FAILED, STATUS_SKIPPED, STATUS_CANCELLED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    filename      TEXT    NOT NULL,
    safe_filename TEXT    NOT NULL,
    size          INTEGER NOT NULL DEFAULT 0,
    downloaded    INTEGER NOT NULL DEFAULT 0,
    status        TEXT    NOT NULL DEFAULT 'queued',
    media_type    TEXT    NOT NULL DEFAULT 'unknown',
    dest_path     TEXT,
    error         TEXT,
    arr_result    TEXT,
    sender_id     INTEGER,
    chat_id       INTEGER,
    message_id    INTEGER,
    created_at    TEXT    NOT NULL,
    started_at    TEXT,
    completed_at  TEXT,
    priority      INTEGER NOT NULL DEFAULT 0,
    import_status TEXT,
    owns_file     INTEGER NOT NULL DEFAULT 0,
    written_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_downloads_status ON downloads(status);
CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at);
CREATE INDEX IF NOT EXISTS idx_downloads_dest ON downloads(dest_path);
"""

# import_status values. "imported" is confirmed by Sonarr/Radarr's history
# and final; "moved" is only inferred from the file having left dest_path
# (which an unmounted drive also looks like), so it flips back to "pending"
# if the file reappears.
IMPORT_PENDING = "pending"
IMPORT_CONFIRMED = "imported"
IMPORT_MOVED = "moved"

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        # Held from choosing a destination path until the row that owns it
        # is written, so two files forwarded together (whose handlers
        # interleave at every await) can't both pick the same free name.
        self._path_lock = asyncio.Lock()

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row

        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

        logger.info("Database ready at %s", self.path)

    async def _migrate(self) -> None:
        # CREATE TABLE IF NOT EXISTS leaves databases from older versions
        # without newer columns, so add whatever is missing.
        cursor = await self._conn.execute("PRAGMA table_info(downloads)")
        existing = {row["name"] for row in await cursor.fetchall()}

        for column, ddl in (
            ("priority", "INTEGER NOT NULL DEFAULT 0"),
            ("import_status", "TEXT"),
            ("owns_file", "INTEGER NOT NULL DEFAULT 0"),
            ("written_at", "TEXT"),
        ):
            if column not in existing:
                await self._conn.execute(
                    f"ALTER TABLE downloads ADD COLUMN {column} {ddl}"
                )

        if "owns_file" not in existing:
            # Older versions didn't record who wrote the file at a path, and
            # their retries could rewrite another record's file, so only
            # claim ownership where it is unambiguous: a finished download
            # that is the only record ever to use its path. Everything else
            # starts unowned, which at worst makes a retry pick a new name.
            await self._conn.execute(
                """
                UPDATE downloads SET owns_file = 1
                WHERE status IN (?, ?) AND dest_path IN (
                    SELECT dest_path FROM downloads
                    WHERE dest_path IS NOT NULL
                    GROUP BY dest_path HAVING COUNT(*) = 1
                )
                """,
                (STATUS_COMPLETED, STATUS_IMPORTING),
            )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()

    async def create_download(
        self,
        *,
        filename: str,
        safe_filename: str,
        media_type: str,
        dest_path: str,
        sender_id: int | None,
        chat_id: int | None,
        message_id: int | None,
        status: str = STATUS_QUEUED,
        size: int = 0,
    ) -> dict:
        cursor = await self._conn.execute(
            """
            INSERT INTO downloads (
                filename, safe_filename, size, status, media_type,
                dest_path, sender_id, chat_id, message_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                filename, safe_filename, size, status, media_type,
                dest_path, sender_id, chat_id, message_id, _now(),
            ),
        )
        await self._conn.commit()

        return await self.get_download(cursor.lastrowid)

    async def requeue_download(self, download_id: int, **fields) -> dict | None:
        # Puts a finished record back in the queue (the dashboard's Retry).
        # Its old path may have been taken since it ran -- by a newer record
        # or a file that landed there -- so keep it only if this record
        # still owns it, otherwise move it to a fresh unique name.
        async with self._path_lock:
            record = await self.get_download(download_id)

            # Only a finished record goes back in the queue; under the lock,
            # so of several retries sent at once only the first succeeds.
            if not record or record["status"] not in TERMINAL:
                return None

            if not await self._owns_path(record):
                # Start again from the original name, so a retried
                # "video (1).mp4" becomes "video (2).mp4" rather than
                # "video (1) (1).mp4".
                directory = os.path.dirname(record["dest_path"] or "") or "."
                dest_path = await self._unique_path(
                    directory,
                    sanitize_filename(os.path.basename(record["filename"])),
                    exclude_id=download_id,
                )
                fields.update(
                    dest_path=dest_path,
                    safe_filename=os.path.basename(dest_path),
                    owns_file=0,
                )

            placeholders = ", ".join("?" for _ in TERMINAL)
            columns = "".join(f", {key} = ?" for key in fields)
            cursor = await self._conn.execute(
                f"""
                UPDATE downloads SET status = ?{columns}
                WHERE id = ? AND status IN ({placeholders})
                """,
                (STATUS_QUEUED, *fields.values(), download_id, *TERMINAL),
            )
            await self._conn.commit()

            if cursor.rowcount != 1:
                return None

            return await self.get_download(download_id)

    async def _active_owner(self, dest_path: str, exclude_id: int | None) -> bool:
        placeholders = ", ".join("?" for _ in NON_TERMINAL)
        cursor = await self._conn.execute(
            f"""
            SELECT 1 FROM downloads
            WHERE dest_path = ? AND status IN ({placeholders}) AND id != ?
            LIMIT 1
            """,
            (dest_path, *NON_TERMINAL, exclude_id if exclude_id is not None else -1),
        )
        return await cursor.fetchone() is not None

    async def _path_taken(self, dest_path: str, exclude_id: int | None = None) -> bool:
        # Taken if a file or partial download is on disk there, or another
        # in-flight record will write there.
        return (
            os.path.exists(dest_path)
            or os.path.exists(dest_path + ".part")
            or await self._active_owner(dest_path, exclude_id)
        )

    async def _unique_path(
        self, directory: str, safe_filename: str, exclude_id: int | None = None,
    ) -> str:
        stem, ext = os.path.splitext(safe_filename)
        candidate = os.path.join(directory, safe_filename)
        counter = 1

        while await self._path_taken(candidate, exclude_id):
            candidate = os.path.join(directory, f"{stem} ({counter}){ext}")
            counter += 1

        return candidate

    async def _owns_path(self, record: dict) -> bool:
        dest_path = record["dest_path"]

        if not dest_path:
            return False

        if await self._active_owner(dest_path, record["id"]):
            return False

        # With no in-flight record on the path, a leftover .part is an
        # orphan that nobody will finish, so it doesn't block reuse (the
        # download overwrites it). A finished file does: it is this
        # record's own only if this record was the last to write it.
        if not os.path.exists(dest_path):
            return True

        return bool(record.get("owns_file"))

    async def mark_file_written(self, download_id: int, **fields) -> None:
        # Called once the download has been moved into place: this record
        # now owns the file at its path, and any older record that had
        # written there before no longer does.
        await self._conn.execute(
            """
            UPDATE downloads SET owns_file = (id = ?)
            WHERE id = ? OR dest_path = (SELECT dest_path FROM downloads WHERE id = ?)
            """,
            (download_id, download_id, download_id),
        )
        await self.update_download(download_id, written_at=_now(), **fields)

    async def file_owner(self, dest_path: str) -> int | None:
        # The record whose download is the file now at dest_path, if known.
        cursor = await self._conn.execute(
            "SELECT id FROM downloads WHERE dest_path = ? AND owns_file = 1 LIMIT 1",
            (dest_path,),
        )
        row = await cursor.fetchone()

        if row:
            return row["id"]

        # Nobody is marked (rows from before ownership was recorded, where
        # the migration couldn't tell): the newest completed record with
        # the path is the last one that could have written it.
        cursor = await self._conn.execute(
            """
            SELECT id FROM downloads WHERE dest_path = ? AND status = ?
            ORDER BY id DESC LIMIT 1
            """,
            (dest_path, STATUS_COMPLETED),
        )
        row = await cursor.fetchone()
        return row["id"] if row else None

    async def cancel_if_queued(self, download_id: int, error: str) -> bool:
        # Conditional, like claim_download: exactly one of a cancel and a
        # worker's claim wins.
        cursor = await self._conn.execute(
            """
            UPDATE downloads SET status = ?, error = ?, completed_at = ?
            WHERE id = ? AND status = ?
            """,
            (STATUS_CANCELLED, error, _now(), download_id, STATUS_QUEUED),
        )
        await self._conn.commit()
        return cursor.rowcount == 1

    async def claim_download(self, download_id: int) -> bool:
        # Atomically moves a queued record to downloading. Exactly one
        # caller wins, so a record queued twice (a promoted copy plus its
        # original entry) can never be downloaded twice at once.
        cursor = await self._conn.execute(
            """
            UPDATE downloads SET status = ?, started_at = ?, error = NULL
            WHERE id = ? AND status = ?
            """,
            (STATUS_DOWNLOADING, _now(), download_id, STATUS_QUEUED),
        )
        await self._conn.commit()
        return cursor.rowcount == 1

    async def update_download(self, download_id: int, **fields) -> None:
        if not fields:
            return

        columns = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values())
        values.append(download_id)

        await self._conn.execute(
            f"UPDATE downloads SET {columns} WHERE id = ?",
            values,
        )
        await self._conn.commit()

    async def get_download(self, download_id: int) -> dict | None:
        cursor = await self._conn.execute(
            "SELECT * FROM downloads WHERE id = ?",
            (download_id,),
        )
        row = await cursor.fetchone()

        return dict(row) if row else None

    async def list_downloads(
        self,
        status: str | None = None,
        active: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        query = "SELECT * FROM downloads"
        params: list = []
        clauses: list[str] = []

        if active:
            placeholders = ", ".join("?" for _ in NON_TERMINAL)
            clauses.append(f"status IN ({placeholders})")
            params.extend(NON_TERMINAL)
        elif status:
            clauses.append("status = ?")
            params.append(status)

        if clauses:
            query += " WHERE " + " AND ".join(clauses)

        query += (
            " ORDER BY priority DESC, id ASC" if active else " ORDER BY id DESC"
        )
        query += " LIMIT ? OFFSET ?"
        params.extend((limit, offset))

        cursor = await self._conn.execute(query, params)
        rows = await cursor.fetchall()

        return [dict(row) for row in rows]

    async def promote_download(self, download_id: int) -> None:
        # Puts a download ahead of everything else queued by giving it a
        # priority above the current maximum.
        await self._conn.execute(
            """
            UPDATE downloads
            SET priority = (SELECT COALESCE(MAX(priority), 0) + 1 FROM downloads)
            WHERE id = ?
            """,
            (download_id,),
        )
        await self._conn.commit()

    async def find_duplicate(
        self,
        safe_filename: str,
        size: int,
        media_type: str,
    ) -> dict | None:
        # A forward is a duplicate of a completed download with the same
        # name (sizes must agree when both are known), or of one still
        # queued/downloading/importing with the same name and the same
        # known size. "Same name" compares the sanitized original filename,
        # not the stored safe_filename, which gets a " (1)" suffix when the
        # first copy was still on disk. media_type is part of the match:
        # movies and TV land in separate directories (see
        # Config.download_dir_for), so a name+size match across them isn't
        # the same physical file.
        statuses = (STATUS_COMPLETED, *NON_TERMINAL)
        placeholders = ", ".join("?" for _ in statuses)
        cursor = await self._conn.execute(
            f"""
            SELECT * FROM downloads
            WHERE media_type = ? AND status IN ({placeholders})
            AND (size = ? OR size = 0 OR ? = 0)
            ORDER BY id DESC
            """,
            (media_type, *statuses, size, size),
        )

        for row in await cursor.fetchall():
            existing = dict(row)

            if sanitize_filename(os.path.basename(existing["filename"])) != safe_filename:
                continue

            if existing["status"] == STATUS_COMPLETED:
                return existing

            # Still in flight: only an exact repeat counts, so a different
            # file that happens to share the name still downloads.
            if size and existing["size"] == size:
                return existing

        return None

    async def add_forward(
        self, *, download_dir: str, safe_filename: str, size: int,
        media_type: str, **fields,
    ) -> tuple[dict, dict | None]:
        # Records a forwarded file: skipped if it duplicates an existing
        # download, otherwise queued at a unique destination. Done under
        # the path lock, so two identical forwards arriving together can't
        # both pass the duplicate check. Returns (record, duplicate).
        async with self._path_lock:
            duplicate = await self.find_duplicate(safe_filename, size, media_type)

            if duplicate:
                record = await self.create_download(
                    safe_filename=safe_filename,
                    dest_path=os.path.join(download_dir, safe_filename),
                    media_type=media_type, size=size,
                    status=STATUS_SKIPPED, **fields,
                )
                return record, duplicate

            dest_path = await self._unique_path(download_dir, safe_filename)
            record = await self.create_download(
                safe_filename=os.path.basename(dest_path),
                dest_path=dest_path, media_type=media_type, size=size,
                **fields,
            )
            return record, None

    async def recover_after_restart(self) -> dict:
        # Startup clean-up of records a previous run left in flight:
        # - downloading: the partial file is gone (startup deletes *.part),
        #   so they fail and can be retried.
        # - importing: the file was already moved into place, so if it is
        #   still there the download succeeded; mark it completed and let
        #   the import checker / re-notify take it from there.
        # - queued: left queued; returned in run order for the caller to
        #   hand back to the download queue.
        # Returns {"failed": n, "completed": n, "queued": [records]}.
        cursor = await self._conn.execute(
            "SELECT * FROM downloads WHERE status = ?", (STATUS_IMPORTING,),
        )
        recovered = 0

        for row in await cursor.fetchall():
            record = dict(row)

            if record["owns_file"] and record["dest_path"] and os.path.exists(record["dest_path"]):
                await self._conn.execute(
                    """
                    UPDATE downloads
                    SET status = ?, import_status = ?, completed_at = ?,
                        arr_result = COALESCE(arr_result, 'Not notified (restarted)')
                    WHERE id = ?
                    """,
                    (STATUS_COMPLETED, IMPORT_PENDING, _now(), record["id"]),
                )
                recovered += 1

        cursor = await self._conn.execute(
            """
            UPDATE downloads SET status = ?, error = 'Interrupted by restart'
            WHERE status IN (?, ?)
            """,
            (STATUS_FAILED, STATUS_DOWNLOADING, STATUS_IMPORTING),
        )
        failed = cursor.rowcount
        await self._conn.commit()

        cursor = await self._conn.execute(
            "SELECT * FROM downloads WHERE status = ? ORDER BY priority DESC, id ASC",
            (STATUS_QUEUED,),
        )
        queued = [dict(row) for row in await cursor.fetchall()]

        return {"failed": failed, "completed": recovered, "queued": queued}

    async def delete_download(self, download_id: int) -> dict | None:
        record = await self.get_download(download_id)

        if record:
            await self._conn.execute(
                "DELETE FROM downloads WHERE id = ?",
                (download_id,),
            )
            await self._conn.commit()

        return record

    async def delete_old_downloads(self, days: int) -> int:
        # Prunes finished (terminal-status) records older than `days`, using
        # completed_at when set and falling back to created_at for rows that
        # never got one (e.g. skipped duplicates). Doesn't touch files on
        # disk -- only the history row.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        placeholders = ", ".join("?" for _ in TERMINAL)

        cursor = await self._conn.execute(
            f"""
            DELETE FROM downloads
            WHERE status IN ({placeholders})
            AND COALESCE(completed_at, created_at) < ?
            """,
            (*TERMINAL, cutoff),
        )
        await self._conn.commit()

        return cursor.rowcount

    async def get_stats(self) -> dict:
        cursor = await self._conn.execute(
            "SELECT status, COUNT(*) AS count FROM downloads GROUP BY status"
        )
        by_status = {
            row["status"]: row["count"]
            for row in await cursor.fetchall()
        }

        cursor = await self._conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM downloads "
            "WHERE status = ?",
            (STATUS_COMPLETED,),
        )
        total_row = await cursor.fetchone()

        return {
            "by_status": by_status,
            "completed": by_status.get(STATUS_COMPLETED, 0),
            "failed": by_status.get(STATUS_FAILED, 0),
            "active": sum(by_status.get(s, 0) for s in NON_TERMINAL),
            "total": sum(by_status.values()),
            "total_bytes": total_row["total"] if total_row else 0,
        }
