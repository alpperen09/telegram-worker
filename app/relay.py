from __future__ import annotations

import asyncio
import math
import os
import time
from dataclasses import dataclass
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
    InputDocument,
    InputFile,
    InputFileBig,
    InputMediaDocument,
    InputMediaUploadedDocument,
    Message,
    PhotoSize,
    PhotoSizeProgressive,
)

from .i18n import t

PART_SIZE = 512 * 1024  # 512 KiB — Telegram's max/exact MTProto upload & Telethon direct download chunk size
BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB

# Option 2 tuning: pipelined parallel chunks over the single MTProto connection.
# Bounded queue (6 x 512 KiB = 3 MiB) caps peak RAM at ~5-7 MiB even on 2-4 GB videos, with 0 bytes on disk.
DOWNLOAD_WORKERS = 4
UPLOAD_WORKERS = 4
PIPELINE_QUEUE_SIZE = 6


@dataclass
class RelayStats:
    method: str  # "forwarded" | "streamed"
    total_bytes: int
    elapsed_sec: float
    sequential: bool = False

    @property
    def speed_mbps(self) -> float:
        """Throughput in MiB/s."""
        if self.elapsed_sec <= 0 or self.total_bytes <= 0:
            return 0.0
        return (self.total_bytes / (1024 * 1024)) / self.elapsed_sec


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


async def _invoke_with_flood(
    client: TelegramClient,
    request: Any,
    log_cb: Callable[[str], None] | None = None,
    *,
    lang: str = "tr",
) -> Any:
    for attempt in range(5):
        try:
            return await client(request)
        except FloodWaitError as exc:
            wait = min(max(1, int(exc.seconds) + 2), 600)
            if log_cb:
                log_cb(t(lang, "flood_wait", wait=wait))
            await asyncio.sleep(wait)
        except (TimeoutError, ConnectionError, OSError):
            if attempt >= 4:
                raise
            await asyncio.sleep(1.5 * (2**attempt))
    return await client(request)


async def _upload_thumb_in_ram(
    client: TelegramClient,
    msg: Message,
    log_cb: Callable[[str], None] | None = None,
    *,
    lang: str = "tr",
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
            lang=lang,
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
    strip_spoiler: bool = False,
    sequential: bool = False,
    chunk_delay_sec: float = 0.0,
    progress_cb: Callable[[int, int], None] | None = None,
    log_cb: Callable[[str], None] | None = None,
    lang: str = "tr",
) -> RelayStats:
    """
    Copy a Telegram video directly to target channel with ZERO disk writes.
    1) Unprotected channels: instant server-side ForwardMessagesRequest (drop_author=True),
       or zero-byte InputMediaDocument(spoiler=False) when strip_spoiler=True on spoilered videos.
    2) Protected (noforwards) channels:
       - sequential=True (live mode): single-threaded 1x1 MTProto streaming (download 1 chunk ->
         upload 1 chunk -> optional gentle pause -> sequential thumb -> SendMediaRequest) to
         minimize FloodWait risk.
       - sequential=False (history mode): Option 2 parallel pipelined MTProto streaming
         (4x parallel 512 KiB download workers -> bounded 3 MiB RAM queue -> 4x parallel
         512 KiB upload workers + concurrent thumbnail copy -> SendMediaRequest).
    """
    started = time.monotonic()
    size = int(getattr(getattr(msg, "document", None), "size", 0) or 0)
    has_spoiler = bool(getattr(getattr(msg, "media", None), "spoiler", False))

    # Tier 1: Zero-byte instant server-side copy for unprotected channels.
    if not source_protected and not getattr(msg, "noforwards", False):
        if strip_spoiler and has_spoiler and getattr(msg, "document", None) is not None:
            for ref_attempt in range(2):
                try:
                    doc = msg.document
                    caption = (msg.message or "") if keep_caption else ""
                    entities = msg.entities if (keep_caption and caption and msg.entities) else None
                    await _invoke_with_flood(
                        client,
                        SendMediaRequest(
                            peer=dst_entity,
                            media=InputMediaDocument(
                                id=InputDocument(
                                    id=doc.id,
                                    access_hash=doc.access_hash,
                                    file_reference=doc.file_reference,
                                ),
                                spoiler=False,
                            ),
                            message=caption,
                            entities=entities,
                            random_id=_random_long(),
                        ),
                        log_cb,
                        lang=lang,
                    )
                    if progress_cb and size > 0:
                        progress_cb(size, size)
                    return RelayStats("forwarded", size, max(0.001, time.monotonic() - started))
                except FileReferenceExpiredError:
                    if ref_attempt >= 1:
                        break
                    refreshed = await client.get_messages(src_entity, ids=msg.id)
                    if not refreshed or not is_video_message(refreshed):
                        break
                    msg = refreshed
                except (ChatForwardsRestrictedError, MessageIdInvalidError):
                    break
                except Exception as exc:
                    up = str(exc).upper()
                    if "FORWARDS_RESTRICTED" in up or "PROTECTED" in up or "MEDIA_EMPTY" in up:
                        break
                    raise
        else:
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
                    lang=lang,
                )
                if progress_cb and size > 0:
                    progress_cb(size, size)
                return RelayStats("forwarded", size, max(0.001, time.monotonic() - started))
            except (ChatForwardsRestrictedError, MessageIdInvalidError):
                pass
            except Exception as exc:
                if "FORWARDS_RESTRICTED" not in str(exc).upper() and "PROTECTED" not in str(exc).upper():
                    raise

    # Tier 2: Zero-disk MTProto relay (single-stream sequential for live, 4x4 pipelined for history).
    for ref_attempt in range(2):
        try:
            if sequential:
                total = await _stream_chunks_sequential(
                    client,
                    msg,
                    dst_entity,
                    keep_caption=keep_caption,
                    strip_spoiler=strip_spoiler,
                    chunk_delay_sec=chunk_delay_sec,
                    progress_cb=progress_cb,
                    log_cb=log_cb,
                    lang=lang,
                )
            else:
                total = await _stream_chunks_pipelined(
                    client,
                    msg,
                    dst_entity,
                    keep_caption=keep_caption,
                    strip_spoiler=strip_spoiler,
                    progress_cb=progress_cb,
                    log_cb=log_cb,
                    lang=lang,
                )
            return RelayStats("streamed", total, max(0.001, time.monotonic() - started), sequential=sequential)
        except FileReferenceExpiredError:
            if ref_attempt >= 1:
                raise
            refreshed = await client.get_messages(src_entity, ids=msg.id)
            if not refreshed or not is_video_message(refreshed):
                raise
            msg = refreshed

    return RelayStats("streamed", size, max(0.001, time.monotonic() - started), sequential=sequential)


async def _send_uploaded_video(
    client: TelegramClient,
    msg: Message,
    dst_entity: Any,
    *,
    file_id: int,
    total_parts: int,
    is_big: bool,
    fname: str,
    mime_type: str,
    uploaded_thumb: InputFile | None,
    keep_caption: bool,
    strip_spoiler: bool,
    log_cb: Callable[[str], None] | None,
    lang: str = "tr",
) -> None:
    doc = msg.document
    if is_big:
        input_file: Any = InputFileBig(id=file_id, parts=total_parts, name=fname)
    else:
        input_file = InputFile(id=file_id, parts=total_parts, name=fname, md5_checksum="")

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
    has_spoiler = bool(getattr(getattr(msg, "media", None), "spoiler", False))
    target_spoiler = has_spoiler and (not strip_spoiler)

    await _invoke_with_flood(
        client,
        SendMediaRequest(
            peer=dst_entity,
            media=InputMediaUploadedDocument(
                file=input_file,
                mime_type=mime_type,
                attributes=attributes,
                spoiler=target_spoiler,
                thumb=uploaded_thumb,
            ),
            message=caption,
            entities=entities,
            random_id=_random_long(),
        ),
        log_cb,
        lang=lang,
    )


async def _stream_chunks_sequential(
    client: TelegramClient,
    msg: Message,
    dst_entity: Any,
    *,
    keep_caption: bool,
    strip_spoiler: bool,
    chunk_delay_sec: float = 0.0,
    progress_cb: Callable[[int, int], None] | None,
    log_cb: Callable[[str], None] | None,
    lang: str = "tr",
) -> int:
    """
    Single-threaded, unhurried zero-disk MTProto streaming (1x1):
    downloads one 512 KiB chunk, uploads that exact chunk, optionally pauses briefly,
    then moves to the next chunk. Thumbnail is uploaded sequentially after video parts.
    Guarantees at most 1 MTProto request in flight to avoid FloodWait.
    """
    doc = msg.document
    total_size = int(getattr(doc, "size", 0) or 0)
    if total_size <= 0:
        raise ValueError(t(lang, "empty_video"))

    mime_type = getattr(doc, "mime_type", None) or "video/mp4"
    fname = video_filename(msg)
    is_big = total_size >= BIG_FILE_THRESHOLD
    total_parts = math.ceil(total_size / PART_SIZE)
    file_id = _random_long()

    part_idx = 0
    uploaded_bytes = 0
    last_report = 0.0
    download_attempts = 0

    while part_idx < total_parts:
        stream = client.iter_download(
            msg.media,
            offset=part_idx * PART_SIZE,
            chunk_size=PART_SIZE,
            request_size=PART_SIZE,
            file_size=total_size,
        )
        aiter_stream = stream.__aiter__()
        reconnect = False
        try:
            while part_idx < total_parts:
                try:
                    raw_chunk = await aiter_stream.__anext__()
                except StopAsyncIteration:
                    break
                except FloodWaitError as exc:
                    download_attempts += 1
                    if download_attempts > 4:
                        raise
                    wait = min(max(1, int(exc.seconds) + 2), 600)
                    if log_cb:
                        log_cb(t(lang, "flood_wait", wait=wait))
                    await asyncio.sleep(wait)
                    reconnect = True
                    break
                except (TimeoutError, ConnectionError, OSError):
                    download_attempts += 1
                    if download_attempts > 3:
                        raise
                    await asyncio.sleep(1.5 * (2 ** (download_attempts - 1)))
                    reconnect = True
                    break

                data = bytes(raw_chunk)
                expected_len = min(PART_SIZE, total_size - part_idx * PART_SIZE)
                if len(data) != expected_len:
                    raise RuntimeError(
                        t(lang, "chunk_size_mismatch", part=part_idx, expected=expected_len, got=len(data))
                    )
                if is_big:
                    req: Any = SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        file_total_parts=total_parts,
                        bytes=data,
                    )
                else:
                    req = SaveFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        bytes=data,
                    )
                await _invoke_with_flood(client, req, log_cb, lang=lang)
                part_len = len(data)
                del data  # Release 512 KiB RAM buffer immediately.
                uploaded_bytes += part_len
                part_idx += 1
                download_attempts = 0
                if progress_cb:
                    now = time.monotonic()
                    if now - last_report >= 0.15 or uploaded_bytes >= total_size:
                        last_report = now
                        progress_cb(min(uploaded_bytes, total_size), total_size)
                if chunk_delay_sec > 0 and part_idx < total_parts:
                    await asyncio.sleep(chunk_delay_sec)
        finally:
            if hasattr(stream, "close"):
                try:
                    await stream.close()
                except Exception:
                    pass
        if reconnect:
            continue
        if part_idx < total_parts:
            raise RuntimeError(t(lang, "incomplete_transfer", done=part_idx, total=total_parts))

    if chunk_delay_sec > 0:
        await asyncio.sleep(chunk_delay_sec)
    uploaded_thumb = await _upload_thumb_in_ram(client, msg, log_cb, lang=lang)
    if chunk_delay_sec > 0 and uploaded_thumb is not None:
        await asyncio.sleep(chunk_delay_sec)

    await _send_uploaded_video(
        client,
        msg,
        dst_entity,
        file_id=file_id,
        total_parts=total_parts,
        is_big=is_big,
        fname=fname,
        mime_type=mime_type,
        uploaded_thumb=uploaded_thumb,
        keep_caption=keep_caption,
        strip_spoiler=strip_spoiler,
        log_cb=log_cb,
        lang=lang,
    )
    return total_size


async def _stream_chunks_pipelined(
    client: TelegramClient,
    msg: Message,
    dst_entity: Any,
    *,
    keep_caption: bool,
    strip_spoiler: bool,
    progress_cb: Callable[[int, int], None] | None,
    log_cb: Callable[[str], None] | None,
    lang: str = "tr",
) -> int:
    doc = msg.document
    total_size = int(getattr(doc, "size", 0) or 0)
    if total_size <= 0:
        raise ValueError(t(lang, "empty_video"))

    mime_type = getattr(doc, "mime_type", None) or "video/mp4"
    fname = video_filename(msg)
    is_big = total_size >= BIG_FILE_THRESHOLD
    total_parts = math.ceil(total_size / PART_SIZE)
    file_id = _random_long()

    dl_workers = min(DOWNLOAD_WORKERS, total_parts)
    ul_workers = min(UPLOAD_WORKERS, total_parts)

    # Copy original thumbnail (~15 KiB) concurrently in RAM while video parts stream.
    thumb_task = asyncio.create_task(_upload_thumb_in_ram(client, msg, log_cb, lang=lang))

    queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=PIPELINE_QUEUE_SIZE)
    uploaded_bytes = 0
    uploaded_parts = 0
    last_report = 0.0
    first_error: BaseException | None = None

    async def download_worker(worker_idx: int) -> None:
        nonlocal first_error
        part_indices = range(worker_idx, total_parts, dl_workers)
        expected_count = len(part_indices)
        if expected_count <= 0:
            return
        step = 0
        # Use public iter_download with offset + stride so N workers pull distinct 512 KiB
        # parts concurrently over Telethon's single MTProto connection with full DC/CDN/fileref handling.
        stream = client.iter_download(
            msg.media,
            offset=worker_idx * PART_SIZE,
            stride=dl_workers * PART_SIZE,
            limit=expected_count,
            chunk_size=PART_SIZE,
            request_size=PART_SIZE,
            file_size=total_size,
        )
        try:
            async for raw_chunk in stream:
                if first_error is not None:
                    return
                if step >= expected_count:
                    break
                part_idx = worker_idx + step * dl_workers
                data = bytes(raw_chunk)
                expected_len = min(PART_SIZE, total_size - part_idx * PART_SIZE)
                if len(data) != expected_len:
                    raise RuntimeError(t(lang, "chunk_size_mismatch", part=part_idx, expected=expected_len, got=len(data)))
                await queue.put((part_idx, data))
                step += 1
        finally:
            if hasattr(stream, "close"):
                try:
                    await stream.close()
                except Exception:
                    pass
        if first_error is None and step != expected_count:
            raise RuntimeError(t(lang, "incomplete_stream", worker=worker_idx, step=step, expected=expected_count))

    async def upload_worker() -> None:
        nonlocal uploaded_bytes, uploaded_parts, last_report
        while True:
            item = await queue.get()
            try:
                if item is None:
                    return
                part_idx, part_data = item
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
                await _invoke_with_flood(client, req, log_cb, lang=lang)
                part_len = len(part_data)
                del part_data  # Release 512 KiB RAM buffer immediately.
                uploaded_bytes += part_len
                uploaded_parts += 1
                if progress_cb:
                    now = time.monotonic()
                    if now - last_report >= 0.15 or uploaded_bytes >= total_size:
                        last_report = now
                        progress_cb(min(uploaded_bytes, total_size), total_size)
            finally:
                queue.task_done()

    dl_tasks = [asyncio.create_task(download_worker(i)) for i in range(dl_workers)]
    ul_tasks = [asyncio.create_task(upload_worker()) for _ in range(ul_workers)]

    async def feed_sentinels() -> None:
        # Wait for all downloaders; if any fails, abort immediately.
        await asyncio.gather(*dl_tasks)
        for _ in range(ul_workers):
            await queue.put(None)

    feeder = asyncio.create_task(feed_sentinels())
    all_tasks = [feeder, *ul_tasks]
    try:
        done, pending = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            exc = task.exception()
            if exc is not None:
                first_error = exc
                for t in (*dl_tasks, *ul_tasks, feeder):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*dl_tasks, *ul_tasks, feeder, return_exceptions=True)
                raise exc
        if pending:
            await asyncio.gather(*pending)
    except BaseException:
        for t in (*dl_tasks, *ul_tasks, feeder, thumb_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(*dl_tasks, *ul_tasks, feeder, thumb_task, return_exceptions=True)
        raise

    if uploaded_parts != total_parts:
        thumb_task.cancel()
        raise RuntimeError(t(lang, "incomplete_transfer", done=uploaded_parts, total=total_parts))

    uploaded_thumb = await thumb_task

    await _send_uploaded_video(
        client,
        msg,
        dst_entity,
        file_id=file_id,
        total_parts=total_parts,
        is_big=is_big,
        fname=fname,
        mime_type=mime_type,
        uploaded_thumb=uploaded_thumb,
        keep_caption=keep_caption,
        strip_spoiler=strip_spoiler,
        log_cb=log_cb,
        lang=lang,
    )
    return total_size
