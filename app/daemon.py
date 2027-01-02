from __future__ import annotations

import asyncio
import ctypes
import fcntl
import gc
import html
import logging
import os
import random
import signal
import time
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
from telethon import TelegramClient, events
from telethon.errors import (
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.tl.types import Channel, Chat, InputMessagesFilterVideo, User

from .bot import ManagementBot, verify_bot_token
from .config import DATA_DIR, SESSION_PATH, SOCK_PATH, StateStore
from .i18n import SUPPORTED_LANGS, mode_label, t
from .relay import is_video_message, relay_video_zero_disk, video_filename

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("tgworker.daemon")


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw.strip()))
    except ValueError:
        return default


# Gentle anti-FloodWait pacing for live-monitored channels (overridable via env vars).
LIVE_DELAY_MIN_SEC = _env_float("TGWORKER_LIVE_DELAY_MIN", 8.0, minimum=0.0)
LIVE_DELAY_MAX_SEC = max(LIVE_DELAY_MIN_SEC, _env_float("TGWORKER_LIVE_DELAY_MAX", 12.0, minimum=0.0))
LIVE_CHUNK_DELAY_SEC = _env_float("TGWORKER_LIVE_CHUNK_DELAY", 0.2, minimum=0.0)
HISTORY_DELAY_SEC = _env_float("TGWORKER_HISTORY_DELAY", 1.5, minimum=0.0)
FLOOD_EXTRA_COOLDOWN_SEC = _env_float("TGWORKER_FLOOD_COOLDOWN", 15.0, minimum=0.0)


def _release_unused_memory() -> None:
    # Telegram messages can form cycles. Return free heap pages to Linux after a burst.
    gc.collect()
    trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
    if trim is not None:
        trim(0)


def _esc(text: Any) -> str:
    return html.escape(str(text or ""))


@dataclass
class WorkerRuntime:
    worker_id: int
    source_id: int
    phase: str = "starting"
    current_file: str = ""
    done_bytes: int = 0
    total_bytes: int = 0
    catchup_remaining: int = 0
    live_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None

    def to_status(self) -> dict[str, Any]:
        pct = int(self.done_bytes * 100 / self.total_bytes) if self.total_bytes > 0 else 0
        queued = self.live_queue.qsize() + self.catchup_remaining + (1 if self.phase == "queued" else 0)
        return {
            "running": self.task is not None and not self.task.done(),
            "phase": self.phase,
            "current_file": self.current_file,
            "done_bytes": self.done_bytes,
            "total_bytes": self.total_bytes,
            "progress_pct": min(100, pct),
            "queued_count": queued,
        }


class WorkerDaemon:
    """Single-owner Telethon daemon that runs 24/7 in Docker Compose and serves CLI + optional ManagementBot."""

    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.store = StateStore()
        self.client: TelegramClient | None = None
        self.authorized: bool = False
        self.me: User | None = None
        self.bot: ManagementBot | None = None
        self._pending_phone: str = ""
        self._pending_hash: str = ""
        self._handler_attached: bool = False
        self._runtimes: dict[int, WorkerRuntime] = {}
        self._listeners: dict[int, dict[int, WorkerRuntime]] = {}
        self._cleanup_timer: asyncio.TimerHandle | None = None
        # Strict global serialization: only one transfer runs at a time across all source channels.
        self._relay_lock = asyncio.Lock()
        self._last_relay_end: float = 0.0
        self._flood_cooldown_until: float = 0.0
        self._setup_lock = asyncio.Lock()
        self._bot_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()

    @property
    def lang(self) -> str:
        return self.store.get_language()

    def _t(self, key: str, **kwargs: Any) -> str:
        return t(self.lang, key, **kwargs)

    def _schedule_cleanup(self) -> None:
        if self._cleanup_timer:
            self._cleanup_timer.cancel()
        self._cleanup_timer = asyncio.get_running_loop().call_later(15, self._cleanup_if_idle)

    def _cleanup_if_idle(self) -> None:
        self._cleanup_timer = None
        if not any(rt.phase in ("copying", "queued", "catchup", "history") for rt in self._runtimes.values()):
            _release_unused_memory()

    def _log(self, level: str, message: str, worker_id: int | None = None) -> None:
        self.store.add_log(level, message, worker_id)
        prefix = f"[W#{worker_id}] " if worker_id is not None else ""
        emit = log.warning if level == "WARN" else getattr(log, level.lower(), log.info)
        emit("%s%s", prefix, message)

    def _notify_async(self, text: str, *, throttle_key: str | None = None, throttle_sec: float = 0.0) -> None:
        if not self.bot or not self.bot.running:
            return
        asyncio.create_task(
            self.bot.send_notification(text, throttle_key=throttle_key, throttle_sec=throttle_sec)
        )

    def _account_info(self) -> dict[str, Any] | None:
        if not self.me:
            return None
        name = " ".join(p for p in [self.me.first_name, self.me.last_name] if p).strip()
        return {
            "id": int(self.me.id),
            "name": name or str(self.me.id),
            "username": self.me.username or "",
            "phone": self.me.phone or self.store.get_setting("phone", ""),
        }

    def _bot_status_payload(self) -> dict[str, Any]:
        cfg = self.store.get_bot_config()
        token = cfg.get("token") or ""
        masked = f"{token[:8]}...{token[-4:]}" if len(token) > 14 else ("***" if token else "")
        return {
            "enabled": cfg["enabled"],
            "running": bool(self.bot and self.bot.running),
            "username": (self.bot.username if self.bot and self.bot.username else cfg["username"]),
            "admin_id": (int(self.me.id) if self.me else cfg["admin_id"]),
            "notify_chat_id": cfg["notify_chat_id"],
            "token_masked": masked,
        }

    async def _start_bot_if_configured(self) -> None:
        async with self._bot_lock:
            cfg = self.store.get_bot_config()
            if not cfg["enabled"] or not cfg["token"]:
                return
            admin_id = int(self.me.id) if self.me else cfg["admin_id"]
            if not admin_id:
                return
            if cfg["admin_id"] != admin_id:
                self.store.set_setting("bot_admin_id", str(admin_id))
            if self.bot:
                await self.bot.stop()
                self.bot = None
            bot = ManagementBot(
                self,
                token=cfg["token"],
                username=cfg["username"],
                admin_id=admin_id,
                notify_chat_id=cfg["notify_chat_id"],
            )
            await bot.start()
            self.bot = bot
            if bot.username and bot.username != cfg["username"]:
                self.store.set_setting("bot_username", bot.username)
            self._log("INFO", self._t("log_bot_started", username=bot.username or "?"))

    async def _stop_bot(self) -> None:
        async with self._bot_lock:
            if self.bot:
                await self.bot.stop()
                self.bot = None

    async def startup(self) -> None:
        creds = self.store.get_credentials()
        if not creds:
            self._log("INFO", self._t("log_daemon_ready"))
            await self._start_bot_if_configured()
            return
        try:
            await self._connect_client(creds["api_id"], creds["api_hash"])
            if self.client and await self.client.is_user_authorized():
                await self._on_authorized(notify_startup=True)
            else:
                self._log("WARN", self._t("log_session_unverified"))
                await self._start_bot_if_configured()
        except Exception as exc:
            self._log("ERROR", self._t("log_startup_err", exc=exc))
            await self._start_bot_if_configured()
            self._notify_async(self._t("notif_startup_err", exc=_esc(exc)))

    async def _connect_client(self, api_id: int, api_hash: str) -> None:
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
            self._handler_attached = False
        self.client = TelegramClient(
            str(SESSION_PATH),
            int(api_id),
            api_hash,
            connection_retries=None,
            retry_delay=3,
            auto_reconnect=True,
        )
        await self.client.connect()

    async def _on_authorized(self, *, notify_startup: bool = False) -> None:
        assert self.client is not None
        self.authorized = True
        self.me = await self.client.get_me()
        try:
            async for _ in self.client.iter_dialogs(limit=200):
                pass  # Populate Telethon's entity cache without retaining all dialogs.
        except Exception:
            pass
        if not self._handler_attached:
            self.client.add_event_handler(self._on_new_message, events.NewMessage())
            self._handler_attached = True
        acc = self._account_info() or {}
        self._log("INFO", self._t("log_session_opened", name=acc.get("name", ""), username=acc.get("username", "-")))
        # Start the management bot BEFORE launching workers so startup catch-up notifications are delivered.
        await self._start_bot_if_configured()
        if notify_startup and self.bot and self.bot.running:
            workers = self.store.list_workers()
            active = sum(1 for w in workers if w["enabled"])
            self._notify_async(
                self._t("notif_daemon_started", name=_esc(acc.get("name", "")), active=active, total=len(workers))
            )
        await self._sync_workers()
        self._schedule_cleanup()

    async def _on_new_message(self, event: events.NewMessage.Event) -> None:
        listeners = self._listeners.get(event.chat_id)
        if not listeners or not is_video_message(event.message):
            return
        for rt in listeners.values():
            if rt.task and not rt.task.done():
                rt.live_queue.put_nowait(event.message)

    async def _sync_workers(self) -> None:
        if not self.authorized or not self.client:
            return
        workers = self.store.list_workers()
        active_ids = {w["id"] for w in workers if w["enabled"]}
        for wid in list(self._runtimes.keys()):
            if wid not in active_ids:
                await self._stop_worker(wid)
        for w in workers:
            if w["enabled"] and w["id"] not in self._runtimes:
                self._start_worker(w)

    def _start_worker(self, worker: dict[str, Any]) -> None:
        wid = int(worker["id"])
        rt = WorkerRuntime(worker_id=wid, source_id=int(worker["source_id"]), phase="starting")
        self._runtimes[wid] = rt
        if worker["mode"] in ("live", "both"):
            # Register before history starts, so incoming videos queue during the scan.
            self._listeners.setdefault(rt.source_id, {})[wid] = rt
        rt.task = asyncio.create_task(self._run_worker(wid, rt), name=f"worker-{wid}")

    async def _stop_worker(self, worker_id: int) -> None:
        rt = self._runtimes.pop(worker_id, None)
        if not rt:
            return
        listeners = self._listeners.get(rt.source_id)
        if listeners:
            listeners.pop(worker_id, None)
            if not listeners:
                del self._listeners[rt.source_id]
        rt.phase = "paused"
        if rt.task and not rt.task.done():
            rt.task.cancel()
            try:
                await rt.task
            except asyncio.CancelledError:
                pass

    async def _stop_all_workers(self) -> None:
        for wid in list(self._runtimes.keys()):
            await self._stop_worker(wid)

    async def _get_latest_channel_msg_id(self, src_entity: Any) -> int:
        if not self.client:
            return 0
        try:
            async for msg in self.client.iter_messages(src_entity, limit=1):
                return int(msg.id)
        except Exception:
            pass
        return 0

    async def _seed_worker_checkpoint(self, worker_id: int, source_id: int) -> int:
        if not self.authorized or not self.client:
            return 0
        try:
            src_entity = await self.client.get_input_entity(int(source_id))
        except Exception:
            try:
                async for _ in self.client.iter_dialogs(limit=300):
                    pass
                src_entity = await self.client.get_input_entity(int(source_id))
            except Exception:
                return 0
        latest_id = await self._get_latest_channel_msg_id(src_entity)
        if latest_id > 0:
            self.store.update_checkpoint(worker_id, latest_id)
        return latest_id

    async def _wait_relay_cooldown(self, *, is_history: bool) -> None:
        """Space consecutive transfers calmly across all channels to prevent FloodWait."""
        now = time.monotonic()
        flood_rem = self._flood_cooldown_until - now
        if flood_rem > 0:
            await asyncio.sleep(flood_rem)
            now = time.monotonic()

        if self._last_relay_end <= 0.0:
            return

        if is_history:
            target_gap = HISTORY_DELAY_SEC
        elif LIVE_DELAY_MAX_SEC > LIVE_DELAY_MIN_SEC:
            target_gap = random.uniform(LIVE_DELAY_MIN_SEC, LIVE_DELAY_MAX_SEC)
        else:
            target_gap = LIVE_DELAY_MIN_SEC

        remaining = target_gap - (now - self._last_relay_end)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _run_worker(self, worker_id: int, rt: WorkerRuntime) -> None:
        assert self.client is not None
        worker = self.store.get_worker(worker_id)
        if not worker:
            return
        self._log(
            "INFO",
            self._t(
                "log_worker_started",
                src=worker["source_title"],
                dst=worker["target_title"],
                mode=mode_label(self.lang, worker["mode"]),
            ),
            worker_id,
        )

        try:
            src_entity = await self.client.get_input_entity(int(worker["source_id"]))
            dst_entity = await self.client.get_input_entity(int(worker["target_id"]))
        except Exception:
            try:
                async for _ in self.client.iter_dialogs(limit=300):
                    pass
                src_entity = await self.client.get_input_entity(int(worker["source_id"]))
                dst_entity = await self.client.get_input_entity(int(worker["target_id"]))
            except Exception as exc:
                rt.phase = "error"
                err_msg = self._t("log_channel_resolve_err", exc=exc)
                self.store.record_failure(worker_id, err_msg)
                self._log("ERROR", err_msg, worker_id)
                self._notify_async(
                    self._t("notif_worker_resolve_err", wid=worker_id, name=_esc(worker["name"]), exc=_esc(exc))
                )
                return

        async def process_video(msg: Any, *, is_history: bool) -> str:
            current = self.store.get_worker(worker_id)
            if not current or not current["enabled"]:
                return "skipped"
            if self.store.is_copied(worker_id, int(msg.id)):
                self.store.update_checkpoint(worker_id, int(msg.id))
                return "skipped"

            fname = video_filename(msg)
            total = int(getattr(getattr(msg, "document", None), "size", 0) or 0)
            rt.phase = "queued"
            rt.current_file = fname
            rt.done_bytes = 0
            rt.total_bytes = total

            try:
                async with self._relay_lock:
                    current = self.store.get_worker(worker_id)
                    if not current or not current["enabled"]:
                        return "skipped"
                    if self.store.is_copied(worker_id, int(msg.id)):
                        self.store.update_checkpoint(worker_id, int(msg.id))
                        return "skipped"

                    await self._wait_relay_cooldown(is_history=is_history)

                    current = self.store.get_worker(worker_id)
                    if not current or not current["enabled"]:
                        return "skipped"

                    rt.phase = "copying"
                    rt.current_file = fname
                    rt.done_bytes = 0
                    rt.total_bytes = total
                    had_flood = False

                    def on_progress(done: int, size: int) -> None:
                        rt.done_bytes = done
                        rt.total_bytes = size

                    def on_log(text: str) -> None:
                        nonlocal had_flood
                        self._log("WARN", text, worker_id)
                        if "FloodWait" in text:
                            had_flood = True
                            self._notify_async(
                                self._t("notif_flood_wait", wid=worker_id, name=_esc(current["name"]), text=_esc(text)),
                                throttle_key=f"flood:{worker_id}",
                                throttle_sec=90.0,
                            )

                    try:
                        stats = await relay_video_zero_disk(
                            self.client,
                            msg,
                            src_entity,
                            dst_entity,
                            source_protected=bool(current["source_protected"]),
                            keep_caption=bool(current["keep_caption"]),
                            strip_spoiler=bool(current.get("strip_spoiler", 0)),
                            sequential=not is_history,
                            chunk_delay_sec=0.0 if is_history else LIVE_CHUNK_DELAY_SEC,
                            progress_cb=on_progress,
                            log_cb=on_log,
                            lang=self.lang,
                        )
                        self.store.mark_copied(worker_id, int(msg.id), update_checkpoint=True)
                        if stats.method == "forwarded":
                            self._log("INFO", self._t("log_forwarded", msg_id=msg.id, fname=fname, sec=stats.elapsed_sec), worker_id)
                        else:
                            mb = stats.total_bytes / (1024 * 1024)
                            log_key = "log_streamed_seq" if stats.sequential else "log_streamed"
                            self._log(
                                "INFO",
                                self._t(log_key, msg_id=msg.id, fname=fname, mb=mb, sec=stats.elapsed_sec, speed=stats.speed_mbps),
                                worker_id,
                            )
                        return "copied"
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.store.record_failure(worker_id, str(exc))
                        self._log("ERROR", self._t("log_transfer_failed", msg_id=msg.id, fname=fname, exc=exc), worker_id)
                        self._notify_async(
                            self._t(
                                "notif_transfer_err",
                                wid=worker_id,
                                name=_esc(current["name"]),
                                msg_id=msg.id,
                                fname=_esc(fname),
                                exc=_esc(exc),
                            ),
                            throttle_key=f"err:{worker_id}",
                            throttle_sec=30.0,
                        )
                        self._flood_cooldown_until = max(self._flood_cooldown_until, time.monotonic() + 3.0)
                        return "failed"
                    finally:
                        now = time.monotonic()
                        self._last_relay_end = now
                        if had_flood:
                            self._flood_cooldown_until = max(self._flood_cooldown_until, now + FLOOD_EXTRA_COOLDOWN_SEC)
            finally:
                rt.current_file = ""
                rt.done_bytes = 0
                rt.total_bytes = 0
                self._schedule_cleanup()

        try:
            worker = self.store.get_worker(worker_id)
            ran_history = False
            if worker and worker["mode"] in ("history", "both") and not worker["history_done"]:
                ran_history = True
                rt.phase = "history"
                min_id = int(worker["last_msg_id"])
                self._log("INFO", self._t("log_scanning_history", min_id=min_id), worker_id)
                async for msg in self.client.iter_messages(
                    src_entity,
                    filter=InputMessagesFilterVideo,
                    reverse=True,
                    min_id=min_id,
                ):
                    if not is_video_message(msg):
                        continue
                    await process_video(msg, is_history=True)
                    rt.phase = "history"
                self.store.mark_history_done(worker_id)
                latest_id = await self._get_latest_channel_msg_id(src_entity)
                if latest_id > 0:
                    self.store.update_checkpoint(worker_id, latest_id)
                self._schedule_cleanup()
                updated = self.store.get_worker(worker_id) or worker
                self._log("INFO", self._t("log_history_done"), worker_id)
                self._notify_async(
                    self._t(
                        "notif_history_done",
                        wid=worker_id,
                        name=_esc(updated["name"]),
                        copied=updated.get("copied_count", 0),
                        failed=updated.get("failed_count", 0),
                    )
                    + (self._t("notif_history_done_live") if updated["mode"] == "both" else "")
                )

            worker = self.store.get_worker(worker_id)
            if not worker or worker["mode"] == "history":
                rt.phase = "completed"
                return

            # Offline catch-up scan for live-listening workers ("live" or post-history "both").
            if not ran_history:
                min_id = int(worker["last_msg_id"])
                if worker.get("catchup_missed") and min_id > 0:
                    rt.phase = "catchup"
                    missed: list[Any] = []
                    async for msg in self.client.iter_messages(
                        src_entity,
                        filter=InputMessagesFilterVideo,
                        reverse=True,
                        min_id=min_id,
                    ):
                        if not is_video_message(msg):
                            continue
                        if self.store.is_copied(worker_id, int(msg.id)):
                            self.store.update_checkpoint(worker_id, int(msg.id))
                            continue
                        missed.append(msg)

                    if missed:
                        total_missed = len(missed)
                        self._log("INFO", self._t("log_catchup_found", count=total_missed), worker_id)
                        self._notify_async(
                            self._t(
                                "notif_catchup_found",
                                wid=worker_id,
                                name=_esc(worker["name"]),
                                count=total_missed,
                            )
                        )
                        copied_ok = 0
                        failed_ok = 0
                        try:
                            for idx, msg in enumerate(missed):
                                rt.catchup_remaining = total_missed - idx - 1
                                outcome = await process_video(msg, is_history=False)
                                if outcome == "copied":
                                    copied_ok += 1
                                elif outcome == "failed":
                                    failed_ok += 1
                                rt.phase = "catchup"
                        finally:
                            rt.catchup_remaining = 0

                        latest_worker = self.store.get_worker(worker_id) or worker
                        self._log(
                            "INFO",
                            self._t("log_catchup_done", copied=copied_ok, total=total_missed, failed=failed_ok),
                            worker_id,
                        )
                        self._notify_async(
                            self._t(
                                "notif_catchup_done",
                                wid=worker_id,
                                name=_esc(latest_worker["name"]),
                                copied=copied_ok,
                                total=total_missed,
                                failed=failed_ok,
                            )
                        )
                        if failed_ok == 0:
                            latest_id = await self._get_latest_channel_msg_id(src_entity)
                            if latest_id > 0:
                                self.store.update_checkpoint(worker_id, latest_id)
                        self._schedule_cleanup()
                    else:
                        latest_id = await self._get_latest_channel_msg_id(src_entity)
                        if latest_id > 0:
                            self.store.update_checkpoint(worker_id, latest_id)
                else:
                    # First start for a new live worker (min_id == 0) or catch-up disabled:
                    # anchor checkpoint to the current channel head so future catch-up starts cleanly from now.
                    latest_id = await self._get_latest_channel_msg_id(src_entity)
                    if latest_id > 0:
                        self.store.update_checkpoint(worker_id, latest_id)

            rt.phase = "live"
            self._log("INFO", self._t("log_live_listening"), worker_id)
            while True:
                msg = None  # Drop the previous message before blocking on the queue.
                msg = await rt.live_queue.get()
                try:
                    await process_video(msg, is_history=False)
                finally:
                    rt.live_queue.task_done()
                    rt.phase = "live"
        except asyncio.CancelledError:
            rt.phase = "paused"
            self._log("INFO", self._t("log_worker_stopped"), worker_id)
            raise
        except Exception as exc:
            rt.phase = "error"
            self.store.record_failure(worker_id, str(exc))
            self._log("ERROR", self._t("log_worker_unexpected_err", exc=exc), worker_id)
            latest = self.store.get_worker(worker_id) or worker
            self._notify_async(
                self._t("notif_worker_crashed", wid=worker_id, name=_esc(latest["name"]), exc=_esc(exc))
            )

    # --- Shared Domain Helpers (used by both HTTP API and ManagementBot) ---
    def build_status_payload(self) -> dict[str, Any]:
        creds = self.store.get_credentials()
        workers = self.store.list_workers()
        active_transfers = [
            {"worker_id": wid, **rt.to_status()}
            for wid, rt in self._runtimes.items()
            if rt.phase == "copying"
        ]
        queued_count = sum(rt.to_status()["queued_count"] for rt in self._runtimes.values())
        return {
            "lang": self.lang,
            "configured": creds is not None,
            "authorized": self.authorized,
            "api_id": creds["api_id"] if creds else None,
            "phone": creds["phone"] if creds else "",
            "account": self._account_info(),
            "bot": self._bot_status_payload(),
            "worker_count": len(workers),
            "enabled_count": sum(1 for w in workers if w["enabled"]),
            "active_transfers": active_transfers,
            "queued_count": queued_count,
        }

    def build_workers_payload(self) -> list[dict[str, Any]]:
        workers = self.store.list_workers()
        enriched = []
        for w in workers:
            rt = self._runtimes.get(int(w["id"]))
            status = rt.to_status() if rt else {
                "running": False,
                "phase": "paused" if not w["enabled"] else ("completed" if w["mode"] == "history" and w["history_done"] else "idle"),
                "current_file": "",
                "done_bytes": 0,
                "total_bytes": 0,
                "progress_pct": 0,
                "queued_count": 0,
            }
            enriched.append({**w, "runtime": status})
        return enriched

    async def list_channels(self) -> list[dict[str, Any]]:
        if not self.authorized or not self.client or not self.me:
            raise RuntimeError(self._t("err_not_authorized"))
        items: list[dict[str, Any]] = [
            {
                "id": int(self.me.id),
                "title": self._t("saved_messages_title"),
                "username": self.me.username or "",
                "kind": "saved",
                "protected": False,
                "can_post": True,
            }
        ]
        seen = {int(self.me.id)}
        async for dialog in self.client.iter_dialogs(limit=300):
            entity = dialog.entity
            did = int(dialog.id)
            if did in seen:
                continue
            if isinstance(entity, Channel):
                seen.add(did)
                is_broadcast = bool(getattr(entity, "broadcast", False))
                protected = bool(getattr(entity, "noforwards", False))
                admin_rights = getattr(entity, "admin_rights", None)
                banned = getattr(entity, "default_banned_rights", None)
                if is_broadcast:
                    can_post = bool(entity.creator or (admin_rights and admin_rights.post_messages))
                    kind = "channel"
                else:
                    can_post = bool(
                        entity.creator
                        or admin_rights
                        or not (banned and (getattr(banned, "send_media", False) or getattr(banned, "send_videos", False)))
                    )
                    kind = "supergroup"
                items.append(
                    {
                        "id": did,
                        "title": dialog.name or getattr(entity, "title", str(did)),
                        "username": getattr(entity, "username", None) or "",
                        "kind": kind,
                        "protected": protected,
                        "can_post": can_post,
                    }
                )
            elif isinstance(entity, Chat):
                if getattr(entity, "deactivated", False) or getattr(entity, "left", False):
                    continue
                seen.add(did)
                banned = getattr(entity, "default_banned_rights", None)
                can_post = not (banned and (getattr(banned, "send_media", False) or getattr(banned, "send_videos", False)))
                items.append(
                    {
                        "id": did,
                        "title": dialog.name or getattr(entity, "title", str(did)),
                        "username": "",
                        "kind": "group",
                        "protected": bool(getattr(entity, "noforwards", False)),
                        "can_post": can_post,
                    }
                )
        self._schedule_cleanup()
        return items

    def create_and_start_worker(
        self,
        *,
        name: str,
        source_id: int,
        source_title: str,
        source_username: str,
        source_protected: bool,
        target_id: int,
        target_title: str,
        target_username: str,
        mode: str = "both",
        keep_caption: bool = True,
        strip_spoiler: bool = False,
        catchup_missed: bool = True,
    ) -> dict[str, Any]:
        worker = self.store.create_worker(
            name=name,
            source_id=source_id,
            source_title=source_title,
            source_username=source_username,
            source_protected=source_protected,
            target_id=target_id,
            target_title=target_title,
            target_username=target_username,
            mode=mode,
            keep_caption=keep_caption,
            strip_spoiler=strip_spoiler,
            catchup_missed=catchup_missed,
        )
        self._start_worker(worker)
        return worker

    async def toggle_worker_catchup_by_id(
        self,
        worker_id: int,
        enabled: bool | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        worker = self.store.get_worker(worker_id)
        if not worker:
            return None, self._t("err_worker_not_found")
        if worker["mode"] not in ("live", "both"):
            return None, self._t("err_catchup_live_only")
        new_state = (not bool(worker.get("catchup_missed", 0))) if enabled is None else bool(enabled)
        updated = self.store.set_worker_catchup(worker_id, new_state)
        if new_state and updated and updated["history_done"] and int(updated["last_msg_id"]) == 0:
            await self._seed_worker_checkpoint(worker_id, int(updated["source_id"]))
            updated = self.store.get_worker(worker_id)
        if updated:
            log_key = "log_catchup_enabled" if new_state else "log_catchup_disabled"
            self._log("INFO", self._t(log_key), worker_id)
        return updated, None

    async def toggle_worker_by_id(self, worker_id: int) -> dict[str, Any] | None:
        worker = self.store.get_worker(worker_id)
        if not worker:
            return None
        new_state = not bool(worker["enabled"])
        updated = self.store.set_worker_enabled(worker_id, new_state)
        if new_state and self.authorized:
            await self._stop_worker(worker_id)
            assert updated is not None
            self._start_worker(updated)
        else:
            await self._stop_worker(worker_id)
        return updated

    def rename_worker_by_id(self, worker_id: int, new_name: str) -> dict[str, Any] | None:
        existing = self.store.get_worker(worker_id)
        if not existing:
            return None
        clean = new_name.strip()
        if not clean:
            return None
        updated = self.store.rename_worker(worker_id, clean)
        if updated and updated["name"] != existing["name"]:
            self._log("INFO", self._t("log_worker_renamed", old=existing["name"], new=updated["name"]), worker_id)
        return updated

    async def delete_worker_by_id(self, worker_id: int) -> bool:
        await self._stop_worker(worker_id)
        deleted = self.store.delete_worker(worker_id)
        if deleted:
            self._log("WARN", self._t("log_worker_deleted"), worker_id)
        return deleted

    # --- HTTP over Unix Socket Control API ---
    async def handle_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self.build_status_payload())

    async def handle_set_language(self, request: web.Request) -> web.Response:
        body = await request.json()
        raw = str(body.get("lang", "")).strip().lower()
        if raw not in SUPPORTED_LANGS:
            return web.json_response({"ok": False, "error": self._t("err_invalid_lang")}, status=400)
        lang = self.store.set_language(raw)
        if self.bot and self.bot.running:
            await self.bot.refresh_commands()
        self._log("INFO", self._t("log_lang_changed", lang_name=self._t("lang_name")))
        return web.json_response({"ok": True, "lang": lang})

    async def handle_setup_start(self, request: web.Request) -> web.Response:
        async with self._setup_lock:
            body = await request.json()
            try:
                api_id = int(str(body.get("api_id", "")).strip())
                api_hash = str(body.get("api_hash", "")).strip()
                phone = str(body.get("phone", "")).strip()
                if api_id <= 0 or len(api_hash) < 16 or not phone:
                    return web.json_response({"ok": False, "error": self._t("err_invalid_creds")}, status=400)
            except ValueError:
                return web.json_response({"ok": False, "error": self._t("err_api_id_numeric")}, status=400)

            await self._stop_all_workers()
            self.authorized = False
            self.me = None
            self.store.set_setting("api_id", str(api_id))
            self.store.set_setting("api_hash", api_hash)
            self.store.set_setting("phone", phone)

            try:
                await self._connect_client(api_id, api_hash)
                assert self.client is not None
                if await self.client.is_user_authorized():
                    await self._on_authorized()
                    return web.json_response({"ok": True, "already_authorized": True, "account": self._account_info()})
                sent = await self.client.send_code_request(phone)
                self._pending_phone = phone
                self._pending_hash = sent.phone_code_hash
                return web.json_response({"ok": True, "already_authorized": False})
            except PhoneNumberInvalidError:
                return web.json_response({"ok": False, "error": self._t("err_invalid_phone")}, status=400)
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_setup_verify(self, request: web.Request) -> web.Response:
        async with self._setup_lock:
            if not self.client:
                return web.json_response({"ok": False, "error": self._t("err_login_first")}, status=400)
            body = await request.json()
            code = str(body.get("code", "")).strip()
            password = str(body.get("password", ""))
            try:
                if password:
                    await self.client.sign_in(password=password)
                else:
                    if not code:
                        return web.json_response({"ok": False, "error": self._t("err_empty_code")}, status=400)
                    await self.client.sign_in(
                        phone=self._pending_phone,
                        code=code,
                        phone_code_hash=self._pending_hash,
                    )
                self._pending_hash = ""
                await self._on_authorized()
                return web.json_response({"ok": True, "account": self._account_info()})
            except SessionPasswordNeededError:
                return web.json_response({"ok": False, "need_password": True})
            except PhoneCodeInvalidError:
                return web.json_response({"ok": False, "error": self._t("err_invalid_code")}, status=400)
            except PhoneCodeExpiredError:
                return web.json_response({"ok": False, "error": self._t("err_expired_code")}, status=400)
            except PasswordHashInvalidError:
                return web.json_response({"ok": False, "error": self._t("err_invalid_2fa")}, status=400)
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_setup_reset(self, _request: web.Request) -> web.Response:
        async with self._setup_lock:
            await self._stop_all_workers()
            await self._stop_bot()
            if self.client:
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                self.client = None
            self.authorized = False
            self.me = None
            self._handler_attached = False
            self.store.clear_settings()
            for suffix in ("", ".session", ".session-journal", ".session-wal", ".session-shm"):
                p = DATA_DIR / f"session{suffix}"
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            self._log("WARN", self._t("log_session_reset"))
            return web.json_response({"ok": True})

    async def handle_bot_status(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "bot": self._bot_status_payload()})

    async def handle_bot_configure(self, request: web.Request) -> web.Response:
        body = await request.json()
        current = self.store.get_bot_config()
        token = str(body.get("token", "")).strip() or current["token"]
        if not token:
            return web.json_response({"ok": False, "error": self._t("err_bot_token_required")}, status=400)

        verified = await verify_bot_token(token, lang=self.lang)
        if not verified.get("ok"):
            return web.json_response({"ok": False, "error": verified.get("error", self._t("err_bot_verify_failed"))}, status=400)

        notify_chat = str(body["notify_chat_id"]).strip() if "notify_chat_id" in body else current["notify_chat_id"]
        admin_id = int(self.me.id) if self.me else current["admin_id"]
        if body.get("admin_id") and str(body["admin_id"]).lstrip("-").isdigit():
            admin_id = int(body["admin_id"])
        if not admin_id:
            return web.json_response(
                {"ok": False, "error": self._t("err_admin_id_missing")},
                status=400,
            )

        self.store.set_bot_config(
            token=token,
            username=verified.get("username", ""),
            admin_id=admin_id,
            notify_chat_id=notify_chat,
        )
        await self._start_bot_if_configured()
        return web.json_response({"ok": True, "bot": self._bot_status_payload()})

    async def handle_bot_test(self, _request: web.Request) -> web.Response:
        if not self.bot or not self.bot.running:
            return web.json_response({"ok": False, "error": self._t("err_bot_not_active")}, status=400)
        res = await self.bot.send_notification(self._t("notif_bot_test"))
        if not res.get("ok"):
            err = res.get("error", self._t("err_notify_failed"))
            if "chat not found" in err.lower() or "bot can't initiate" in err.lower():
                err += self._t("err_notify_start_hint", username=self.bot.username)
            return web.json_response({"ok": False, "error": err}, status=400)
        return web.json_response({"ok": True})

    async def handle_bot_disable(self, _request: web.Request) -> web.Response:
        await self._stop_bot()
        self.store.clear_bot_config()
        self._log("INFO", self._t("log_bot_disabled"))
        return web.json_response({"ok": True, "bot": self._bot_status_payload()})

    async def handle_channels(self, _request: web.Request) -> web.Response:
        try:
            items = await self.list_channels()
            return web.json_response({"ok": True, "channels": items})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=401)

    async def handle_list_workers(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "workers": self.build_workers_payload()})

    async def handle_create_worker(self, request: web.Request) -> web.Response:
        if not self.authorized or not self.client:
            return web.json_response({"ok": False, "error": self._t("err_not_authorized")}, status=401)
        body = await request.json()
        try:
            source_id = int(body["source_id"])
            target_id = int(body["target_id"])
        except (KeyError, ValueError, TypeError):
            return web.json_response({"ok": False, "error": self._t("err_channel_ids_required")}, status=400)
        if source_id == target_id:
            return web.json_response({"ok": False, "error": self._t("err_same_channel")}, status=400)

        worker = self.create_and_start_worker(
            name=str(body.get("name", "")),
            source_id=source_id,
            source_title=str(body.get("source_title", source_id)),
            source_username=str(body.get("source_username", "")),
            source_protected=bool(body.get("source_protected", False)),
            target_id=target_id,
            target_title=str(body.get("target_title", target_id)),
            target_username=str(body.get("target_username", "")),
            mode=str(body.get("mode", "both")),
            keep_caption=bool(body.get("keep_caption", True)),
            strip_spoiler=bool(body.get("strip_spoiler", False)),
            catchup_missed=bool(body.get("catchup_missed", True)),
        )
        return web.json_response({"ok": True, "worker": worker})

    async def handle_toggle_worker(self, request: web.Request) -> web.Response:
        wid = int(request.match_info["id"])
        updated = await self.toggle_worker_by_id(wid)
        if not updated:
            return web.json_response({"ok": False, "error": self._t("err_worker_not_found")}, status=404)
        return web.json_response({"ok": True, "worker": updated})

    async def handle_toggle_catchup(self, request: web.Request) -> web.Response:
        wid = int(request.match_info["id"])
        enabled: bool | None = None
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict) and "enabled" in body:
                    enabled = bool(body["enabled"])
            except Exception:
                pass
        updated, err = await self.toggle_worker_catchup_by_id(wid, enabled=enabled)
        if not updated:
            status = 404 if err == self._t("err_worker_not_found") else 400
            return web.json_response({"ok": False, "error": err or self._t("err_worker_not_found")}, status=status)
        return web.json_response({"ok": True, "worker": updated})

    async def handle_rename_worker(self, request: web.Request) -> web.Response:
        wid = int(request.match_info["id"])
        body = await request.json()
        new_name = str(body.get("name", "")).strip()
        if not new_name:
            return web.json_response({"ok": False, "error": self._t("err_empty_worker_name")}, status=400)
        if not self.store.get_worker(wid):
            return web.json_response({"ok": False, "error": self._t("err_worker_not_found")}, status=404)
        updated = self.rename_worker_by_id(wid, new_name)
        return web.json_response({"ok": True, "worker": updated})

    async def handle_delete_worker(self, request: web.Request) -> web.Response:
        wid = int(request.match_info["id"])
        deleted = await self.delete_worker_by_id(wid)
        if not deleted:
            return web.json_response({"ok": False, "error": self._t("err_worker_not_found")}, status=404)
        return web.json_response({"ok": True})

    async def handle_logs(self, request: web.Request) -> web.Response:
        limit = int(request.query.get("limit", "40"))
        wid_raw = request.query.get("worker_id")
        worker_id = int(wid_raw) if wid_raw and wid_raw.isdigit() else None
        return web.json_response({"ok": True, "logs": self.store.list_logs(limit=limit, worker_id=worker_id)})

    async def run(self) -> None:
        app = web.Application()
        app.add_routes(
            [
                web.get("/status", self.handle_status),
                web.post("/settings/language", self.handle_set_language),
                web.post("/setup/start", self.handle_setup_start),
                web.post("/setup/verify", self.handle_setup_verify),
                web.post("/setup/reset", self.handle_setup_reset),
                web.get("/bot", self.handle_bot_status),
                web.post("/bot/configure", self.handle_bot_configure),
                web.post("/bot/test", self.handle_bot_test),
                web.post("/bot/disable", self.handle_bot_disable),
                web.get("/channels", self.handle_channels),
                web.get("/workers", self.handle_list_workers),
                web.post("/workers", self.handle_create_worker),
                web.post("/workers/{id:\\d+}/toggle", self.handle_toggle_worker),
                web.post("/workers/{id:\\d+}/catchup", self.handle_toggle_catchup),
                web.post("/workers/{id:\\d+}/rename", self.handle_rename_worker),
                web.delete("/workers/{id:\\d+}", self.handle_delete_worker),
                web.get("/logs", self.handle_logs),
            ]
        )

        if SOCK_PATH.exists():
            SOCK_PATH.unlink()

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.UnixSite(runner, str(SOCK_PATH))
        await site.start()
        try:
            os.chmod(SOCK_PATH, 0o600)
        except OSError:
            pass

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except NotImplementedError:
                pass

        await self.startup()
        log.info("tgworker daemon active (%s)", SOCK_PATH)

        try:
            await self._stop_event.wait()
        finally:
            log.info("tgworker daemon shutting down...")
            await self._stop_bot()
            await self._stop_all_workers()
            if self._cleanup_timer:
                self._cleanup_timer.cancel()
            if self.client:
                await self.client.disconnect()
            await runner.cleanup()
            if SOCK_PATH.exists():
                try:
                    SOCK_PATH.unlink()
                except OSError:
                    pass
            self.store.close()


def main() -> None:
    os.umask(0o077)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Lock before opening SQLite or unlinking an existing control socket.
    fd = os.open(DATA_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another tgworker daemon owns this data directory.") from None
        asyncio.run(WorkerDaemon().run())
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
