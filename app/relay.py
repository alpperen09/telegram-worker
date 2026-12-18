from __future__ import annotations

import asyncio
import math
import os
from typing import Any, Callable

from telethon import TelegramClient
from telethon.errors import (
    ChatForwardsRestrictedError,
    FileReferenceExpiredError,
    FloodWaitError,
    MessageIdInvalidError,
)
from telethon.tl.functions.messages import ForwardMessagesRequest, SendMediaRequest
from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    InputFile,
    InputFileBig,
    InputMediaUploadedDocument,
    Message,
    PhotoSize,
    PhotoSizeProgressive,
)

PART_SIZE = 512 * 1024  # 512 KiB — Telegram's max/exact MTProto upload part size
BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB


def _random_long() -> int:
    return int.from_bytes(os.urandom(8), "big", signed=True)


def is_video_message(msg: Message) -> bool:
    """Return True for regular video messages (excluding GIFs and video stickers)."""
    if not msg or not msg.media or not getattr(msg, "document", None):
        return False
    if getattr(msg, "gif", False) or getattr(msg, "sticker", False):
        return False
    doc = msg.document
    for attr in getattr(doc, "attributes", None) or ():
        if isinstance(attr, DocumentAttributeAnimated):
            return False
    mime = (getattr(doc, "mime_type", None) or "").lower()
    return bool(getattr(msg, "video", False) or mime.startswith("video/"))


def video_filename(msg: Message) -> str:
    doc = getattr(msg, "document", None)
    if doc:
        for attr in getattr(doc, "attributes", None) or ():
            if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                return attr.file_name
    return f"video_{msg.id}.mp4"


async def _invoke_with_flood(client: TelegramClient, request: Any, log_cb: Callable[[str], None] | None = None) -> Any:
    for attempt in range(4):
        try:
            return await client(request)
        except FloodWaitError as exc:
            wait = min(int(exc.seconds) + 1, 120)
            if log_cb:
                log_cb(f"Telegram hız sınırı (FloodWait): {wait} sn bekleniyor...")
            await asyncio.sleep(wait)
        except (TimeoutError, ConnectionError, OSError):
            if attempt >= 3:
                raise
            await asyncio.sleep(1.5 * (2**attempt))
    return await client(request)


async def _upload_thumb_in_ram(
    client: TelegramClient,
    msg: Message,
    log_cb: Callable[[str], None] | None = None,
) -> InputFile | None:
    """Copy original video thumbnail (~15 KiB) purely in RAM with 0 disk writes."""
    doc = getattr(msg, "document", None)
    thumbs = getattr(doc, "thumbs", None) or []
    best = None
    for thumb in thumbs:
        if isinstance(thumb, (PhotoSize, PhotoSizeProgressive)) and getattr(thumb, "type", "") != "i":
            best = thumb
    if best is None:
        return None
    try:
        raw = await client.download_media(msg, file=bytes, thumb=best)
        if not raw or not isinstance(raw, (bytes, bytearray)) or len(raw) > PART_SIZE:
            return None
        thumb_id = _random_long()
        await _invoke_with_flood(
            client,
            SaveFilePartRequest(file_id=thumb_id, file_part=0, bytes=bytes(raw)),
            log_cb,
        )
        return InputFile(id=thumb_id, parts=1, name="thumb.jpg", md5_checksum="")
    except Exception:
        return None


async def relay_video_zero_disk(
    client: TelegramClient,
    msg: Message,
    src_entity: Any,
    dst_entity: Any,
    *,
    source_protected: bool,
    keep_caption: bool = True,
    progress_cb: Callable[[int, int], None] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> str:
    """
    Copy a Telegram video directly to target channel with ZERO disk writes.
    1) Unprotected channels: instant server-side ForwardMessagesRequest (drop_author=True).
    2) Protected (noforwards) channels: stream 512 KiB chunks purely through RAM
       via iter_download -> SaveBigFilePartRequest / SaveFilePartRequest -> SendMediaRequest.
    Returns 'forwarded' or 'streamed'.
    """
    # Tier 1: Zero-byte instant server-side copy for unprotected channels.
    if not source_protected and not getattr(msg, "noforwards", False):
        try:
            await _invoke_with_flood(
                client,
                ForwardMessagesRequest(
                    from_peer=src_entity,
                    id=[msg.id],
                    to_peer=dst_entity,
                    random_id=[_random_long()],
                    drop_author=True,
                    drop_media_captions=not keep_caption,
                ),
                log_cb,
            )
            size = int(getattr(getattr(msg, "document", None), "size", 0) or 0)
            if progress_cb and size > 0:
                progress_cb(size, size)
            return "forwarded"
        except (ChatForwardsRestrictedError, MessageIdInvalidError):
            pass
        except Exception as exc:
            if "FORWARDS_RESTRICTED" not in str(exc).upper() and "PROTECTED" not in str(exc).upper():
                raise

    # Tier 2: Zero-disk streaming MTProto relay (512 KiB chunks purely in RAM).
    for ref_attempt in range(2):
        try:
            await _stream_chunks_to_target(
                client,
                msg,
                dst_entity,
                keep_caption=keep_caption,
                progress_cb=progress_cb,
                log_cb=log_cb,
            )
            return "streamed"
        except FileReferenceExpiredError:
            if ref_attempt >= 1:
                raise
            refreshed = await client.get_messages(src_entity, ids=msg.id)
            if not refreshed or not is_video_message(refreshed):
                raise
            msg = refreshed

    return "streamed"


async def _stream_chunks_to_target(
    client: TelegramClient,
    msg: Message,
    dst_entity: Any,
    *,
    keep_caption: bool,
    progress_cb: Callable[[int, int], None] | None,
    log_cb: Callable[[str], None] | None,
) -> None:
    doc = msg.document
    total_size = int(getattr(doc, "size", 0) or 0)
    if total_size <= 0:
        raise ValueError("Boş video dosyası")

    mime_type = getattr(doc, "mime_type", None) or "video/mp4"
    fname = video_filename(msg)
    is_big = total_size >= BIG_FILE_THRESHOLD
    total_parts = math.ceil(total_size / PART_SIZE)
    file_id = _random_long()

    # Copy original thumbnail (~15 KiB) in RAM before/alongside video streaming.
    uploaded_thumb = await _upload_thumb_in_ram(client, msg, log_cb)

    buf = bytearray()
    part_idx = 0
    uploaded_bytes = 0

    async def flush_part(part_data: bytes) -> None:
        nonlocal part_idx, uploaded_bytes
        if is_big:
            req = SaveBigFilePartRequest(
                file_id=file_id,
                file_part=part_idx,
                file_total_parts=total_parts,
                bytes=part_data,
            )
        else:
            req = SaveFilePartRequest(
                file_id=file_id,
                file_part=part_idx,
                bytes=part_data,
            )
        await _invoke_with_flood(client, req, log_cb)
        part_idx += 1
        uploaded_bytes += len(part_data)
        if progress_cb:
            progress_cb(min(uploaded_bytes, total_size), total_size)

    async for chunk in client.iter_download(msg.media, chunk_size=PART_SIZE, request_size=PART_SIZE):
        buf.extend(chunk)
        while len(buf) >= PART_SIZE:
            part_bytes = bytes(buf[:PART_SIZE])
            del buf[:PART_SIZE]
            await flush_part(part_bytes)
            del part_bytes

    if buf:
        tail = bytes(buf)
        buf.clear()
        await flush_part(tail)
        del tail

    if part_idx == 0:
        raise ValueError("Video verisi okunamadı")

    if is_big:
        input_file: Any = InputFileBig(id=file_id, parts=part_idx, name=fname)
    else:
        input_file = InputFile(id=file_id, parts=part_idx, name=fname, md5_checksum="")

    # Preserve original video dimensions, duration, and streaming flag.
    video_attr = None
    for attr in getattr(doc, "attributes", None) or ():
        if isinstance(attr, DocumentAttributeVideo):
            video_attr = DocumentAttributeVideo(
                duration=attr.duration,
                w=attr.w,
                h=attr.h,
                round_message=bool(getattr(attr, "round_message", False)),
                supports_streaming=True,
                nosound=bool(getattr(attr, "nosound", False)),
            )
            break

    attributes: list[Any] = []
    if video_attr is not None:
        attributes.append(video_attr)
    attributes.append(DocumentAttributeFilename(file_name=fname))

    caption = (msg.message or "") if keep_caption else ""
    entities = msg.entities if (keep_caption and caption and msg.entities) else None

    await _invoke_with_flood(
        client,
        SendMediaRequest(
            peer=dst_entity,
            media=InputMediaUploadedDocument(
                file=input_file,
                mime_type=mime_type,
                attributes=attributes,
                thumb=uploaded_thumb,
            ),
            message=caption,
            entities=entities,
            random_id=_random_long(),
        ),
        log_cb,
    )
