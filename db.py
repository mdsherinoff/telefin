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
    import_status TEXT
);

CREATE INDEX IF NOT EXISTS idx_downloads_status ON downloads(status);
CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at);
"""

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
        ):
            if column not in existing:
                await self._conn.execute(
                    f"ALTER TABLE downloads ADD COLUMN {column} {ddl}"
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

    async def create_queued_download(self, *, download_dir: str, safe_filename: str, **fields) -> dict:
        # Like create_download, but picks a destination in download_dir that
        # no other queued/downloading/importing record and no file on disk
        # already uses, and inserts the row before anyone else can pick it.
        async with self._path_lock:
            dest_path = await self._unique_path(download_dir, safe_filename)
            return await self.create_download(
                safe_filename=os.path.basename(dest_path),
                dest_path=dest_path,
                **fields,
            )

    async def requeue_download(self, download_id: int, **fields) -> dict | None:
        # Puts a finished record back in the queue (the dashboard's Retry).
        # Its old path may have been taken since it ran -- by a newer record
        # or a file that landed there -- so keep it only if this record
        # still owns it, otherwise move it to a fresh unique name.
        async with self._path_lock:
            record = await self.get_download(download_id)

            if not record:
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
                )

            await self.update_download(download_id, status=STATUS_QUEUED, **fields)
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

        if os.path.exists(dest_path + ".part"):
            return False

        if not os.path.exists(dest_path):
            return True

        # A file is already there. It is this record's own only if this is
        # the newest completed record for the path (an older record whose
        # file was imported away may share the path with a newer one).
        cursor = await self._conn.execute(
            """
            SELECT id FROM downloads
            WHERE dest_path = ? AND status = ?
            ORDER BY id DESC LIMIT 1
            """,
            (dest_path, STATUS_COMPLETED),
        )
        row = await cursor.fetchone()
        return row is not None and row["id"] == record["id"]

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
        query += " LIMIT ?"
        params.append(limit)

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

    async def find_completed_duplicate(
        self,
        safe_filename: str,
        size: int,
        media_type: str,
    ) -> dict | None:
        # media_type is part of the match: movies and TV episodes now land
        # in separate directories (see Config.download_dir_for), so an
        # identical filename+size no longer implies the same physical file
        # the way it did when everything shared one download directory.
        cursor = await self._conn.execute(
            """
            SELECT * FROM downloads
            WHERE safe_filename = ? AND status = ? AND media_type = ?
            ORDER BY id DESC LIMIT 1
            """,
            (safe_filename, STATUS_COMPLETED, media_type),
        )
        row = await cursor.fetchone()

        if not row:
            return None

        existing = dict(row)

        if size and existing["size"] and existing["size"] != size:
            return None

        return existing

    async def reset_interrupted(self) -> list[dict]:
        placeholders = ", ".join("?" for _ in NON_TERMINAL)

        cursor = await self._conn.execute(
            f"SELECT * FROM downloads WHERE status IN ({placeholders})",
            NON_TERMINAL,
        )
        rows = [dict(row) for row in await cursor.fetchall()]

        if rows:
            await self._conn.execute(
                f"""
                UPDATE downloads
                SET status = ?, error = 'Interrupted by restart'
                WHERE status IN ({placeholders})
                """,
                (STATUS_FAILED, *NON_TERMINAL),
            )
            await self._conn.commit()

        return rows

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
            "total_bytes": total_row["total"] if total_row else 0,
        }
