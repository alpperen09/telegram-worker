import asyncio
import fcntl
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.tl.types import InputPeerSelf

from app import daemon
from app.bot import ManagementBot
from app.config import StateStore
from app.relay import PART_SIZE, RelayStats, relay_video_zero_disk


def video(mid):
    return SimpleNamespace(id=mid, media=True, document=SimpleNamespace(
        size=1024, mime_type="video/mp4", attributes=[]))


class FakeClient:
    async def get_input_entity(self, peer):
        return peer

    async def iter_messages(self, peer, *, min_id, **kwargs):
        for mid in (1, 2, 3):
            if mid > min_id:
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

    async def asyncTearDown(self):
        await self.worker._stop_all_workers()
        if self.worker._cleanup_timer:
            self.worker._cleanup_timer.cancel()

    def add(self, mode):
        return self.store.create_worker(name=mode, source_id=11, source_title="a",
            source_username="", source_protected=False, target_id=22, target_title="b",
            target_username="", mode=mode, strip_spoiler=True, keep_caption=False)["id"]

    async def emit(self, mid):
        await self.worker._on_new_message(SimpleNamespace(chat_id=11, message=video(mid)))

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
        self.assertTrue(self.relay.await_args.kwargs["strip_spoiler"])
        self.assertFalse(self.relay.await_args.kwargs["keep_caption"])
        row = self.store.get_worker(wid)
        self.assertEqual((row["last_msg_id"], row["history_done"], row["copied_count"]), (3, 1, 4))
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
