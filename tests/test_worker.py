import asyncio
import fcntl
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.tl.types import InputPeerSelf

from app import daemon, i18n, relay
from app.bot import ManagementBot
from app.config import StateStore
from app.relay import PART_SIZE, RelayStats, relay_video_zero_disk


def video(mid):
    return SimpleNamespace(id=mid, media=True, document=SimpleNamespace(
        size=1024, mime_type="video/mp4", attributes=[]))


class FakeClient:
    def __init__(self, messages_by_peer=None):
        self.messages_by_peer = messages_by_peer or {11: [1, 2, 3]}

    async def get_me(self):
        return SimpleNamespace(id=777, first_name="Test", last_name="", username="tester", phone="123")

    async def iter_dialogs(self, limit=200):
        if False:
            yield None

    def add_event_handler(self, cb, ev):
        pass

    async def get_input_entity(self, peer):
        return peer

    async def iter_messages(self, peer, *, min_id=0, reverse=False, limit=None, **kwargs):
        mids = [mid for mid in self.messages_by_peer.get(peer, ()) if mid > min_id]
        if not reverse:
            mids = list(reversed(mids))
        if limit is not None:
            mids = mids[:limit]
        for mid in mids:
            yield video(mid)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.store = StateStore(self.path / "state.db")
        self.addCleanup(self.store.close)
        with patch.object(daemon, "DATA_DIR", self.path), patch.object(daemon, "StateStore", return_value=self.store):
            self.worker = daemon.WorkerDaemon()
        self.worker.client = FakeClient()
        self.worker.authorized = True
        self.relay = self.enterContext(patch.object(
            daemon, "relay_video_zero_disk", new=AsyncMock(return_value=RelayStats("forwarded", 1024, 0.1))))
        self.enterContext(patch.object(daemon, "LIVE_DELAY_MIN_SEC", 0.01))
        self.enterContext(patch.object(daemon, "LIVE_DELAY_MAX_SEC", 0.01))
        self.enterContext(patch.object(daemon, "LIVE_CHUNK_DELAY_SEC", 0.005))
        self.enterContext(patch.object(daemon, "HISTORY_DELAY_SEC", 0.01))
        self.enterContext(patch.object(daemon, "FLOOD_EXTRA_COOLDOWN_SEC", 0.05))

    async def asyncTearDown(self):
        await self.worker._stop_all_workers()
        if self.worker._cleanup_timer:
            self.worker._cleanup_timer.cancel()

    def add(self, mode, *, source_id=11, target_id=22, catchup_missed=True):
        return self.store.create_worker(name=mode, source_id=source_id, source_title="a",
            source_username="", source_protected=False, target_id=target_id, target_title="b",
            target_username="", mode=mode, strip_spoiler=True, keep_caption=False,
            catchup_missed=catchup_missed)["id"]

    async def emit(self, mid, *, chat_id=11):
        await self.worker._on_new_message(SimpleNamespace(chat_id=chat_id, message=video(mid)))

    async def test_history_resume_live_overlap_and_dedup(self):
        wid = self.add("both")
        self.store.mark_copied(wid, 1, update_checkpoint=True)
        self.store.mark_copied(wid, 2)
        await self.worker._sync_workers()
        await self.emit(3)
        await self.emit(4)
        await self.emit(4)
        rt = self.worker._runtimes[wid]
        await asyncio.wait_for(rt.live_queue.join(), timeout=10)
        self.assertEqual(rt.phase, "live")
        self.assertEqual([c.args[1].id for c in self.relay.await_args_list], [3, 4])
        self.assertFalse(self.relay.await_args_list[0].kwargs["sequential"])
        self.assertTrue(self.relay.await_args_list[1].kwargs["sequential"])
        self.assertTrue(self.relay.await_args.kwargs["strip_spoiler"])
        self.assertFalse(self.relay.await_args.kwargs["keep_caption"])
        row = self.store.get_worker(wid)
        self.assertEqual((row["last_msg_id"], row["history_done"], row["copied_count"]), (4, 1, 4))
        with closing(StateStore(self.path / "state.db")) as other:
            self.assertTrue(other.is_copied(wid, 4))

    async def test_shared_source_pause_resume_delete_and_history_only(self):
        a, b, h = (self.add(mode) for mode in ("live", "live", "history"))
        self.store.mark_history_done(h)
        await self.worker._sync_workers()
        with patch.object(daemon, "is_video_message") as check:
            await self.worker._on_new_message(SimpleNamespace(chat_id=99, message=None))
            check.assert_not_called()
        await self.emit(8)
        runtimes = self.worker._runtimes
        self.assertEqual([runtimes[i].live_queue.qsize() for i in (a, b, h)], [1, 1, 0])
        await self.worker.toggle_worker_by_id(a)
        self.assertEqual(set(self.worker._listeners[11]), {b})
        await self.worker.toggle_worker_by_id(a)
        self.assertEqual(set(self.worker._listeners[11]), {a, b})
        await self.worker.delete_worker_by_id(a)
        await self.worker.delete_worker_by_id(b)
        self.assertFalse(self.worker._listeners)
        self.assertEqual(runtimes[h].phase, "completed")

    async def test_cleanup_is_one_shot_and_skips_active_transfers(self):
        with patch.object(daemon, "_release_unused_memory") as release:
            self.worker._schedule_cleanup()
            first = self.worker._cleanup_timer
            self.worker._schedule_cleanup()
            self.assertTrue(first.cancelled())
            self.worker._cleanup_timer.cancel()
            rt = daemon.WorkerRuntime(1, 11, phase="copying")
            self.worker._runtimes[1] = rt
            self.worker._cleanup_if_idle()
            release.assert_not_called()
            rt.phase = "queued"
            self.worker._cleanup_if_idle()
            release.assert_not_called()
            rt.phase = "catchup"
            self.worker._cleanup_if_idle()
            release.assert_not_called()
            rt.phase = "live"
            self.worker._cleanup_if_idle()
            release.assert_called_once()
            self.assertIsNone(self.worker._cleanup_timer)

    async def test_log_retention_with_gaps(self):
        for i in range(505):
            self.store.add_log("INFO", str(i))
            if i == 100:
                self.store._conn.execute("DELETE FROM logs WHERE id = 90")
        self.assertEqual(self.store._conn.execute("SELECT count(*), min(id) FROM logs").fetchone()[:], (500, 5))

    async def test_stream_in_memory_and_partial_last_part(self):
        parts = {}
        sent = []

        class Upload:
            async def iter_download(self, media, *, offset, stride, file_size, **kwargs):
                for pos in range(offset, file_size, stride):
                    yield bytes(min(PART_SIZE, file_size - pos))

            async def __call__(self, request):
                if hasattr(request, "file_part"):
                    parts[request.file_part] = len(request.bytes)
                else:
                    sent.append(request)

        msg = video(12)
        msg.message = "caption"
        msg.entities = None
        msg.document.size = 9 * PART_SIZE + 123
        msg.media = SimpleNamespace(spoiler=True)
        stats = await relay_video_zero_disk(Upload(), msg, 11, InputPeerSelf(),
            source_protected=True, strip_spoiler=True)
        self.assertEqual(stats.total_bytes, msg.document.size)
        self.assertEqual([parts[i] for i in range(10)], [PART_SIZE] * 9 + [123])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].message, "caption")
        self.assertFalse(sent[0].media.spoiler)

    async def test_bot_long_poll_and_admin_filter(self):
        bot = ManagementBot(self.worker, token="fake", username="test", admin_id=12)
        bot._running = True

        async def poll(method, payload, *, timeout_sec):
            self.assertEqual(method, "getUpdates")
            self.assertGreater(timeout_sec, payload["timeout"])
            bot._running = False
            return [{"update_id": uid, "message": {"from": {"id": uid}, "chat": {"id": uid}, "text": "/status"}}
                    for uid in (11, 12)]

        with patch.object(bot, "_api", poll), patch.object(bot, "_handle_message") as handle:
            await bot._poll_loop()
            handle.assert_awaited_once_with(12, "/status")
            self.assertEqual(bot._offset, 13)

    async def test_lock_blocks_second_owner_before_store_open(self):
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with patch.object(daemon, "DATA_DIR", self.path), patch.object(daemon, "WorkerDaemon") as create, \
                patch.object(os, "umask"), self.assertRaisesRegex(SystemExit, "Another tgworker"):
            daemon.main()
        create.assert_not_called()

    async def test_sequential_live_stream_single_in_flight_and_chunk_delay(self):
        in_flight = 0
        max_in_flight = 0
        events = []
        parts = {}

        class SeqUpload:
            async def iter_download(self, media, *, offset, file_size, chunk_size=PART_SIZE, **kwargs):
                nonlocal in_flight, max_in_flight
                pos = offset
                while pos < file_size:
                    idx = pos // chunk_size
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    events.append(f"dl:{idx}")
                    await asyncio.sleep(0.003)
                    in_flight -= 1
                    yield bytes(min(chunk_size, file_size - pos))
                    pos += chunk_size

            async def __call__(self, request):
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                if hasattr(request, "file_part"):
                    events.append(f"ul:{request.file_part}")
                    parts[request.file_part] = len(request.bytes)
                else:
                    events.append("send")
                await asyncio.sleep(0.003)
                in_flight -= 1

        msg = video(15)
        msg.message = "seq"
        msg.entities = None
        msg.document.size = 3 * 1024 + 100
        msg.media = SimpleNamespace(spoiler=False)
        with patch.object(relay, "PART_SIZE", 1024):
            t0 = time.monotonic()
            stats = await relay_video_zero_disk(
                SeqUpload(),
                msg,
                11,
                InputPeerSelf(),
                source_protected=True,
                sequential=True,
                chunk_delay_sec=0.02,
            )
            elapsed = time.monotonic() - t0
        self.assertTrue(stats.sequential)
        self.assertEqual(max_in_flight, 1)
        self.assertEqual(events, ["dl:0", "ul:0", "dl:1", "ul:1", "dl:2", "ul:2", "dl:3", "ul:3", "send"])
        self.assertEqual([parts[i] for i in range(4)], [1024, 1024, 1024, 100])
        self.assertGreaterEqual(elapsed, 0.07)

    async def test_multi_channel_live_serialization_and_cooldown(self):
        active = 0
        max_active = 0
        records = []

        async def slow_relay(client, msg, src, dst, **kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            start = time.monotonic()
            await asyncio.sleep(0.025)
            if msg.id == 201:
                kwargs["log_cb"]("Telegram hız sınırı (FloodWait): 5 sn bekleniyor...")
            end = time.monotonic()
            active -= 1
            records.append((src, msg.id, start, end, kwargs["sequential"], kwargs["chunk_delay_sec"]))
            return RelayStats("streamed", 1024, end - start, sequential=kwargs["sequential"])

        self.worker.client = FakeClient({11: [10], 12: [20]})
        with patch.object(daemon, "relay_video_zero_disk", side_effect=slow_relay), \
                patch.object(daemon, "LIVE_DELAY_MIN_SEC", 0.06), \
                patch.object(daemon, "LIVE_DELAY_MAX_SEC", 0.07), \
                patch.object(daemon, "FLOOD_EXTRA_COOLDOWN_SEC", 0.14):
            w1 = self.add("live", source_id=11, target_id=21)
            w2 = self.add("live", source_id=12, target_id=22)
            await self.worker._sync_workers()
            await asyncio.sleep(0.03)
            await self.emit(101, chat_id=11)
            await self.emit(102, chat_id=11)
            await self.emit(201, chat_id=12)
            await self.emit(202, chat_id=12)
            await asyncio.wait_for(self.worker._runtimes[w1].live_queue.join(), timeout=5)
            await asyncio.wait_for(self.worker._runtimes[w2].live_queue.join(), timeout=5)

        self.assertEqual(len(records), 4)
        self.assertEqual(max_active, 1)
        for rec in records:
            self.assertTrue(rec[4])
            self.assertEqual(rec[5], 0.005)
        for prev, cur in zip(records, records[1:]):
            gap = cur[2] - prev[3]
            self.assertGreaterEqual(gap, 0.05)
            if prev[1] == 201:
                self.assertGreaterEqual(gap, 0.12)

    async def test_offline_catchup_notifications_and_toggle(self):
        msgs = {11: [10, 20]}
        self.worker.client = FakeClient(msgs)
        notifications = []

        class FakeBot:
            running = True
            username = "mgr_bot"

            async def send_notification(self, text, *, throttle_key=None, throttle_sec=0.0):
                notifications.append(text)
                return {"ok": True}

            async def stop(self):
                pass

        self.worker.bot = FakeBot()
        wid = self.add("live", source_id=11, target_id=22, catchup_missed=True)
        await self.worker._sync_workers()
        await asyncio.sleep(0.05)
        self.assertEqual(self.relay.await_count, 0)
        self.assertEqual(self.store.get_worker(wid)["last_msg_id"], 20)
        self.assertEqual(notifications, [])

        # Simulate server shutdown while 2 new videos arrive, then startup.
        await self.worker._stop_all_workers()
        msgs[11].extend([21, 22])

        async def start_bot():
            self.worker.bot = FakeBot()

        with patch.object(self.worker, "_start_bot_if_configured", side_effect=start_bot):
            await self.worker._on_authorized(notify_startup=True)

        deadline = time.monotonic() + 3.0
        while self.relay.await_count < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.06)

        self.assertEqual([c.args[1].id for c in self.relay.await_args_list], [21, 22])
        self.assertTrue(all(c.kwargs["sequential"] for c in self.relay.await_args_list))
        self.assertEqual(self.store.get_worker(wid)["last_msg_id"], 22)
        self.assertGreaterEqual(len(notifications), 3)
        self.assertIn("<b>2</b> yeni video bulundu", notifications[1])
        self.assertIn("<b>2</b> / 2", notifications[2])

        # Disable catch-up on active worker -> missed video while paused must be skipped.
        upd, err = await self.worker.toggle_worker_catchup_by_id(wid)
        self.assertIsNone(err)
        self.assertEqual(upd["catchup_missed"], 0)
        await self.worker.toggle_worker_by_id(wid)  # pause
        msgs[11].append(23)
        await self.worker.toggle_worker_by_id(wid)  # resume
        await asyncio.sleep(0.05)
        self.assertEqual(self.relay.await_count, 2)
        self.assertEqual(self.store.get_worker(wid)["last_msg_id"], 23)

        # History-only worker cannot enable catch-up.
        hid = self.add("history", source_id=11, target_id=22, catchup_missed=True)
        self.assertEqual(self.store.get_worker(hid)["catchup_missed"], 0)
        upd_h, err_h = await self.worker.toggle_worker_catchup_by_id(hid)
        self.assertIsNone(upd_h)
        self.assertIsNotNone(err_h)

    async def test_catchup_schema_migration_and_i18n_parity(self):
        self.assertEqual(set(i18n.MESSAGES["tr"]), set(i18n.MESSAGES["en"]))
        legacy_db = self.path / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE workers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, source_id INTEGER NOT NULL, source_title TEXT NOT NULL,
                source_username TEXT NOT NULL DEFAULT '', source_protected INTEGER NOT NULL DEFAULT 0,
                target_id INTEGER NOT NULL, target_title TEXT NOT NULL,
                target_username TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'both',
                keep_caption INTEGER NOT NULL DEFAULT 1, strip_spoiler INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1, last_msg_id INTEGER NOT NULL DEFAULT 0,
                history_done INTEGER NOT NULL DEFAULT 0, copied_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
                last_activity TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
            );
            CREATE TABLE copied_messages (
                worker_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, copied_at TEXT NOT NULL,
                PRIMARY KEY (worker_id, msg_id)
            );
            INSERT INTO workers (name, source_id, source_title, target_id, target_title, mode, history_done, last_msg_id, created_at)
            VALUES ('old', 11, 's', 22, 'd', 'live', 1, 0, '2026-01-01 00:00:00');
            INSERT INTO copied_messages VALUES (1, 95, '2026-01-01 00:00:01');
            """
        )
        conn.commit()
        conn.close()
        with closing(StateStore(legacy_db)) as migrated:
            row = migrated.get_worker(1)
            self.assertEqual((row["catchup_missed"], row["last_msg_id"]), (0, 95))
