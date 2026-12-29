import logging
from pathlib import Path
from telethon import TelegramClient, events

import db
from config import Config
from db import Database
from worker import DownloadQueue, Job
from utils.telegram_helpers import (
    detect_media_type,
    is_allowed_user,
    sanitize_filename,
)

logger = logging.getLogger(__name__)


def build_client(config: Config) -> TelegramClient:
    # Create Telethon userbot client from configuration
    return TelegramClient(config.session_name, config.api_id, config.api_hash)


def _extract_filename(message) -> str | None:
    # Pull original filename out of media document
    media = message.media

    if not media or not hasattr(media, "document"):
        return None

    for attr in media.document.attributes:
        if hasattr(attr, "file_name") and attr.file_name:
            return attr.file_name

    return None


def register_handlers(
    client: TelegramClient,
    config: Config,
    database: Database,
    queue: DownloadQueue,
) -> None:

    @client.on(events.NewMessage(chats=config.watch_chats))
    async def handle_media(event) -> None:
        sender = await event.get_sender()

        if not sender or not is_allowed_user(sender.id, config.allowed_users):
            return

        if not event.message.media:
            return

        filename = _extract_filename(event.message)

        if not filename:
            logger.info("No filename found, skipping")
            return

        extension = Path(filename).suffix.lower()

        if extension not in config.allowed_extensions:
            await _reply(
                event,
                f"Unsupported file type: `{extension}`\n\n"
                f"Allowed: {', '.join(sorted(config.allowed_extensions))}",
            )
            return

        media_type = detect_media_type(filename)
        download_dir = config.download_dir_for(media_type)
        size = _document_size(event.message)

        # Duplicate check, destination choice and insert happen in one
        # step: another file forwarded at the same moment may share the
        # name (see Database.add_forward).
        record, duplicate = await database.add_forward(
            download_dir=download_dir,
            safe_filename=sanitize_filename(Path(filename).name),
            size=size,
            media_type=media_type,
            filename=filename,
            sender_id=sender.id,
            chat_id=event.chat_id,
            message_id=event.message.id,
        )

        if duplicate:
            state = (
                "was already downloaded"
                if duplicate["status"] == db.STATUS_COMPLETED
                else "is already in the queue"
            )
            await _reply(event, f"↩`{filename}` {state}, skipping.")
            return

        # The record is queued either way: without a status message (the
        # reply failed) the job just runs without editing one. Skipping the
        # enqueue would leave the record stuck as "queued" until a restart.
        status = await _reply(event, f"Queued `{filename}`")
        await queue.enqueue(Job(record["id"], status))

    logger.info("Handlers registered on chat(s): %s", config.watch_chats)

async def _reply(event, text: str):
    # A reply can fail (flood wait, no permission to post in the watched
    # chat); that must never stop the file being handled. Returns the sent
    # message, or None.
    try:
        return await event.reply(text, parse_mode="md")
    except Exception as e:
        logger.warning("Could not reply in chat %s: %s", event.chat_id, e)
        return None


def _document_size(message) -> int:
    media = message.media

    if media and hasattr(media, "document") and media.document:
        return getattr(media.document, "size", 0) or 0

    return 0
