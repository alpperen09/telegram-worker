from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from .daemon import WorkerDaemon

log = logging.getLogger("tgworker.bot")

BOT_API_BASE = "https://api.telegram.org"
PAGE_SIZE = 8

MODE_LABELS = {
    "both": "Geçmiş + Yeni",
    "live": "Sadece Yeni",
    "history": "Sadece Geçmiş",
}

PHASE_ICONS = {
    "starting": "🟡 Başlıyor",
    "history": "🔵 Geçmiş taranıyor",
    "live": "🟢 Canlı dinliyor",
    "copying": "⬆️ Aktarılıyor",
    "completed": "✅ Tamamlandı",
    "paused": "⏸️ Duraklatıldı",
    "idle": "⚪ Bekliyor",
    "error": "🔴 Hata",
}


def _esc(text: Any) -> str:
    return html.escape(str(text or ""))


def _fmt_bytes(size: int) -> str:
    val = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{size} B"


def _scrub(text: str, token: str) -> str:
    return text.replace(token, "[bot-token]") if token else text


async def verify_bot_token(token: str) -> dict[str, Any]:
    """Verify a Bot API token via getMe without starting long polling."""
    clean = token.strip()
    if not clean or ":" not in clean:
        return {"ok": False, "error": "Geçersiz Bot Token formatı (örn. 123456:AAH...)."}
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{BOT_API_BASE}/bot{clean}/getMe") as resp:
                data = await resp.json()
                if not resp.ok or not data.get("ok"):
                    return {"ok": False, "error": _scrub(data.get("description") or f"HTTP {resp.status}", clean)}
                res = data["result"]
                return {
                    "ok": True,
                    "id": res.get("id"),
                    "username": res.get("username") or "",
                    "first_name": res.get("first_name") or "",
                }
    except Exception as exc:
        return {"ok": False, "error": _scrub(str(exc), clean)}


class ManagementBot:
    """
    Optional Telegram Bot API remote-control and notification module.
    Runs cleanly inside the daemon process using aiohttp long-polling (zero extra deps),
    strictly locked to the owner's Telegram user ID.
    """

    def __init__(
        self,
        daemon: "WorkerDaemon",
        *,
        token: str,
        username: str,
        admin_id: int,
        notify_chat_id: str = "",
    ) -> None:
        self.daemon = daemon
        self.token = token.strip()
        self.username = username.strip()
        self.admin_id = int(admin_id)
        self.notify_chat_id = str(notify_chat_id or "").strip()
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._running = False
        self._offset = 0
        self._wizard: dict[str, Any] = {}
        self._last_error_notify: dict[str, float] = {}

    @property
    def running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def _effective_notify_chat(self) -> str | int:
        if self.notify_chat_id:
            if self.notify_chat_id.lstrip("-").isdigit():
                return int(self.notify_chat_id)
            return self.notify_chat_id
        return self.admin_id

    async def _api(self, method: str, payload: dict[str, Any] | None = None, *, timeout_sec: float = 20) -> dict[str, Any]:
        if not self._session or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        url = f"{BOT_API_BASE}/bot{self.token}/{method}"
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        try:
            async with self._session.post(url, json=payload or {}, timeout=timeout) as resp:
                data = await resp.json()
                if not data.get("ok"):
                    desc = _scrub(str(data.get("description") or f"HTTP {resp.status}"), self.token)
                    raise RuntimeError(desc)
                return data["result"]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise RuntimeError(_scrub(str(exc), self.token)) from exc

    async def start(self) -> None:
        if self.running:
            return
        self._running = True
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        try:
            me = await self._api("getMe", timeout_sec=15)
            self.username = me.get("username") or self.username
            await self._api(
                "setMyCommands",
                {
                    "commands": [
                        {"command": "start", "description": "Ana kontrol paneli"},
                        {"command": "workers", "description": "Workerları listele ve yönet"},
                        {"command": "add", "description": "Yeni worker ekle"},
                        {"command": "logs", "description": "Son logları görüntüle"},
                        {"command": "status", "description": "Sistem ve aktarım durumu"},
                    ]
                },
                timeout_sec=15,
            )
        except Exception as exc:
            log.warning("Yönetim botu başlatılırken ön ayar uyarısı: %s", exc)
        self._task = asyncio.create_task(self._poll_loop(), name="tgworker-bot")
        log.info("Yönetim botu aktif: @%s (admin=%s)", self.username or "?", self.admin_id)

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def send_notification(
        self,
        text: str,
        *,
        throttle_key: str | None = None,
        throttle_sec: float = 0.0,
    ) -> dict[str, Any]:
        """Send a proactive notification (error, completion, startup, test) to the configured chat."""
        if not self.token:
            return {"ok": False, "error": "Bot yapılandırılmamış."}
        if throttle_key and throttle_sec > 0:
            now = time.monotonic()
            last = self._last_error_notify.get(throttle_key, 0.0)
            if now - last < throttle_sec:
                return {"ok": True, "throttled": True}
            self._last_error_notify[throttle_key] = now

        target = self._effective_notify_chat()
        try:
            await self._api(
                "sendMessage",
                {
                    "chat_id": target,
                    "text": text[:4000],
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout_sec=15,
            )
            return {"ok": True}
        except Exception as exc:
            msg = str(exc)
            log.warning("Bot bildirimi gönderilemedi (%s): %s", target, msg)
            return {"ok": False, "error": msg}

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                updates = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout_sec=35,
                )
                for upd in updates:
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
                    try:
                        await self._handle_update(upd)
                    except Exception as exc:
                        log.warning("Bot güncelleme işleme hatası: %s", exc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("Bot polling hatası (5 sn sonra tekrar): %s", exc)
                await asyncio.sleep(5)

    def _is_authorized_user(self, user_obj: dict[str, Any] | None) -> bool:
        if not user_obj:
            return False
        uid = int(user_obj.get("id", 0))
        expected = self.daemon.me.id if self.daemon.me else self.admin_id
        return uid != 0 and uid == int(expected)

    async def _handle_update(self, upd: dict[str, Any]) -> None:
        if "callback_query" in upd:
            cb = upd["callback_query"]
            if not self._is_authorized_user(cb.get("from")):
                try:
                    await self._api("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "Yetkisiz erişim.", "show_alert": True})
                except Exception:
                    pass
                return
            await self._handle_callback(cb)
            return

        msg = upd.get("message")
        if not msg:
            return
        if not self._is_authorized_user(msg.get("from")):
            return
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if not text:
            return
        await self._handle_message(chat_id, text)

    async def _send_or_edit(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]] | None = None,
        *,
        message_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        if message_id is not None:
            payload["message_id"] = message_id
            try:
                await self._api("editMessageText", payload)
                return
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return
        await self._api("sendMessage", payload)

    # --- Message & Command Handlers ---
    async def _handle_message(self, chat_id: int, text: str) -> None:
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/menu"):
            self._wizard.clear()
            await self._show_main_menu(chat_id)
            return
        if cmd == "/status":
            self._wizard.clear()
            await self._show_status(chat_id)
            return
        if cmd == "/workers":
            self._wizard.clear()
            await self._show_workers(chat_id)
            return
        if cmd == "/add":
            await self._start_add_wizard(chat_id)
            return
        if cmd == "/logs":
            self._wizard.clear()
            await self._show_logs(chat_id)
            return
        if cmd == "/cancel":
            self._wizard.clear()
            await self._show_main_menu(chat_id)
            return

        # Support live text search while inside the Add Worker channel picker.
        step = self._wizard.get("step")
        if step in ("pick_source", "pick_target"):
            self._wizard["query"] = "" if text == "*" else text
            self._wizard["page"] = 0
            await self._render_channel_page(chat_id)
            return

        await self._show_main_menu(chat_id)

    async def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = cb.get("data") or ""
        msg = cb.get("message") or {}
        chat_id = msg.get("chat", {}).get("id", self.admin_id)
        mid = msg.get("message_id")

        try:
            await self._api("answerCallbackQuery", {"callback_query_id": cb_id})
        except Exception:
            pass

        if data == "menu":
            self._wizard.clear()
            await self._show_main_menu(chat_id, message_id=mid)
        elif data == "status":
            await self._show_status(chat_id, message_id=mid)
        elif data == "workers":
            await self._show_workers(chat_id, message_id=mid)
        elif data == "logs":
            await self._show_logs(chat_id, message_id=mid)
        elif data.startswith("wlog:"):
            wid = int(data.split(":")[1])
            await self._show_logs(chat_id, worker_id=wid, message_id=mid)
        elif data.startswith("wview:"):
            wid = int(data.split(":")[1])
            await self._show_worker_detail(chat_id, wid, message_id=mid)
        elif data.startswith("wtoggle:"):
            wid = int(data.split(":")[1])
            await self.daemon.toggle_worker_by_id(wid)
            await self._show_worker_detail(chat_id, wid, message_id=mid)
        elif data.startswith("wdelask:"):
            wid = int(data.split(":")[1])
            await self._confirm_delete_worker(chat_id, wid, message_id=mid)
        elif data.startswith("wdel:"):
            wid = int(data.split(":")[1])
            await self.daemon.delete_worker_by_id(wid)
            await self._show_workers(chat_id, message_id=mid)
        elif data == "add:start":
            await self._start_add_wizard(chat_id, message_id=mid)
        elif data.startswith("add:page:"):
            self._wizard["page"] = int(data.split(":")[2])
            await self._render_channel_page(chat_id, message_id=mid)
        elif data == "add:clearfilter":
            self._wizard["query"] = ""
            self._wizard["page"] = 0
            await self._render_channel_page(chat_id, message_id=mid)
        elif data.startswith("add:src:"):
            cid = int(data.split(":")[2])
            ch = self._find_wizard_channel(cid)
            if not ch:
                await self._start_add_wizard(chat_id, message_id=mid)
                return
            self._wizard["source"] = ch
            self._wizard["step"] = "pick_target"
            self._wizard["query"] = ""
            self._wizard["page"] = 0
            await self._render_channel_page(chat_id, message_id=mid)
        elif data.startswith("add:dst:"):
            cid = int(data.split(":")[2])
            ch = self._find_wizard_channel(cid)
            if not ch:
                await self._start_add_wizard(chat_id, message_id=mid)
                return
            self._wizard["target"] = ch
            self._wizard["step"] = "pick_mode"
            await self._render_mode_step(chat_id, message_id=mid)
        elif data.startswith("add:mode:"):
            mode = data.split(":")[2]
            if mode not in ("both", "live", "history"):
                return
            self._wizard["mode"] = mode
            self._wizard["step"] = "pick_caption"
            await self._render_caption_step(chat_id, message_id=mid)
        elif data.startswith("add:cap:"):
            self._wizard["keep_caption"] = data.split(":")[2] == "1"
            self._wizard["step"] = "pick_spoiler"
            await self._render_spoiler_step(chat_id, message_id=mid)
        elif data.startswith("add:sp:"):
            self._wizard["strip_spoiler"] = data.split(":")[2] == "1"
            self._wizard["step"] = "confirm"
            await self._render_confirm_step(chat_id, message_id=mid)
        elif data == "add:confirm":
            await self._commit_wizard_worker(chat_id, message_id=mid)

    # --- Screens ---
    async def _show_main_menu(self, chat_id: int, *, message_id: int | None = None) -> None:
        st = self.daemon.build_status_payload()
        acc = st.get("account") or {}
        uname = f"@{acc['username']}" if acc.get("username") else acc.get("phone", "")
        acc_str = f"🟢 {_esc(acc.get('name', '-'))} ({_esc(uname)})" if st.get("authorized") else "🟡 Oturum açık değil"

        lines = [
            "🤖 <b>tgworker Yönetim Paneli</b>",
            "",
            f"<b>Hesap:</b> {acc_str}",
            f"<b>Workerlar:</b> {st.get('enabled_count', 0)} aktif / {st.get('worker_count', 0)} toplam",
        ]
        transfers = st.get("active_transfers") or []
        if transfers:
            t = transfers[0]
            lines.append(
                f"<b>Aktif Aktarım:</b> W#{t['worker_id']} · {_esc(t.get('current_file', ''))} "
                f"<b>%{t.get('progress_pct', 0)}</b>"
            )
        kb = [
            [{"text": "➕ Yeni Worker Ekle", "callback_data": "add:start"}],
            [
                {"text": "📋 Workerlar", "callback_data": "workers"},
                {"text": "📊 Durum", "callback_data": "status"},
            ],
            [
                {"text": "📜 Son Loglar", "callback_data": "logs"},
                {"text": "🔄 Yenile", "callback_data": "menu"},
            ],
        ]
        await self._send_or_edit(chat_id, "\n".join(lines), kb, message_id=message_id)

    async def _show_status(self, chat_id: int, *, message_id: int | None = None) -> None:
        st = self.daemon.build_status_payload()
        workers = self.daemon.build_workers_payload()
        total_copied = sum(int(w.get("copied_count", 0)) for w in workers)
        total_failed = sum(int(w.get("failed_count", 0)) for w in workers)
        lines = [
            "📊 <b>Sistem Durumu</b>",
            "",
            f"<b>Telegram Oturumu:</b> {'🟢 Bağlı' if st.get('authorized') else '🔴 Bağlı değil'}",
            f"<b>Aktif Worker:</b> {st.get('enabled_count', 0)} / {st.get('worker_count', 0)}",
            f"<b>Toplam Aktarılan Video:</b> {total_copied}",
            f"<b>Toplam Hata:</b> {total_failed}",
            f"<b>Bildirim Hedefi:</b> <code>{_esc(self._effective_notify_chat())}</code>",
        ]
        transfers = st.get("active_transfers") or []
        if transfers:
            lines.append("")
            lines.append("<b>Aktif Aktarımlar:</b>")
            for t in transfers:
                lines.append(
                    f"• W#{t['worker_id']}: {_esc(t.get('current_file', ''))} — "
                    f"<b>%{t.get('progress_pct', 0)}</b> ({_fmt_bytes(t.get('done_bytes', 0))} / {_fmt_bytes(t.get('total_bytes', 0))})"
                )
        kb = [
            [{"text": "🔄 Yenile", "callback_data": "status"}, {"text": "🏠 Ana Menü", "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, "\n".join(lines), kb, message_id=message_id)

    async def _show_workers(self, chat_id: int, *, message_id: int | None = None) -> None:
        workers = self.daemon.build_workers_payload()
        if not workers:
            kb = [
                [{"text": "➕ Yeni Worker Ekle", "callback_data": "add:start"}],
                [{"text": "🏠 Ana Menü", "callback_data": "menu"}],
            ]
            await self._send_or_edit(
                chat_id,
                "📋 <b>Worker Listesi</b>\n\nHenüz kayıtlı worker yok.",
                kb,
                message_id=message_id,
            )
            return

        active_count = sum(1 for w in workers if w.get("enabled"))
        total_copied = sum(int(w.get("copied_count", 0)) for w in workers)
        total_failed = sum(int(w.get("failed_count", 0)) for w in workers)

        summary = f"<i>{active_count} aktif / {len(workers)} toplam · ✅ {total_copied} video</i>"
        if total_failed:
            summary += f"<i> · ❌ {total_failed} hata</i>"

        header = f"📋 <b>Worker Listesi</b>\n{summary}"
        cards: list[str] = []
        kb: list[list[dict[str, str]]] = []
        status_dots = {
            "starting": "🟡",
            "history": "🔵",
            "live": "🟢",
            "copying": "⬆️",
            "completed": "✅",
            "paused": "⏸️",
            "idle": "⚪",
            "error": "🔴",
        }

        cur_len = len(header)
        omitted = 0
        for w in workers:
            rt = w.get("runtime") or {}
            phase = rt.get("phase", "idle")
            badge = PHASE_ICONS.get(phase, phase)
            dot = status_dots.get(phase, "⚙️")
            lock = "🔒 " if w.get("source_protected") else ""
            prog = f" <b>%{rt.get('progress_pct', 0)}</b>" if phase == "copying" else ""
            mode_lbl = MODE_LABELS.get(w.get("mode", ""), w.get("mode", ""))

            default_route = f"{w['source_title']} → {w['target_title']}"
            name_raw = (w.get("name") or "").strip()
            card_lines: list[str] = []
            if name_raw and name_raw != default_route:
                card_lines.append(f"<b>#{w['id']} · {_esc(name_raw)}</b>")
                card_lines.append(f"{lock}{_esc(w['source_title'])} → {_esc(w['target_title'])}")
            else:
                card_lines.append(f"<b>#{w['id']}</b> · {lock}<b>{_esc(w['source_title'])}</b> → <b>{_esc(w['target_title'])}</b>")

            stats = f"✅ <b>{w.get('copied_count', 0)}</b>"
            if int(w.get("failed_count", 0)) > 0:
                stats += f" · ❌ <b>{w.get('failed_count', 0)}</b>"
            card_lines.append(f"{badge}{prog} · {mode_lbl} · {stats}")

            if phase == "error" and w.get("last_error"):
                err_short = w["last_error"][:80] + ("…" if len(w["last_error"]) > 80 else "")
                card_lines.append(f"<i>{_esc(err_short)}</i>")

            card = "<blockquote>" + "\n".join(card_lines) + "</blockquote>"
            if cur_len + len(card) + 2 <= 3850:
                cards.append(card)
                cur_len += len(card) + 2
            else:
                omitted += 1

            btn_name = name_raw or default_route
            if len(btn_name) > 26:
                btn_name = btn_name[:25] + "…"
            kb.append([{"text": f"{dot} #{w['id']} · {btn_name}", "callback_data": f"wview:{w['id']}"}])

        parts = [header, *cards]
        if omitted:
            parts.append(f"<i>… ve {omitted} worker daha (aşağıdaki butonlardan seçin)</i>")

        kb.append([{"text": "➕ Yeni Worker", "callback_data": "add:start"}, {"text": "🔄 Yenile", "callback_data": "workers"}])
        kb.append([{"text": "🏠 Ana Menü", "callback_data": "menu"}])
        await self._send_or_edit(chat_id, "\n\n".join(parts), kb, message_id=message_id)

    async def _show_worker_detail(self, chat_id: int, worker_id: int, *, message_id: int | None = None) -> None:
        workers = self.daemon.build_workers_payload()
        w = next((item for item in workers if int(item["id"]) == worker_id), None)
        if not w:
            await self._show_workers(chat_id, message_id=message_id)
            return
        rt = w.get("runtime") or {}
        phase = rt.get("phase", "idle")
        badge = PHASE_ICONS.get(phase, phase)
        lines = [
            f"⚙️ <b>Worker #{w['id']} · {_esc(w['name'])}</b>",
            "",
            f"<b>Kaynak:</b> {'🔒 ' if w.get('source_protected') else ''}{_esc(w['source_title'])} (<code>{w['source_id']}</code>)",
            f"<b>Hedef:</b> {_esc(w['target_title'])} (<code>{w['target_id']}</code>)",
            f"<b>Mod:</b> {MODE_LABELS.get(w['mode'], w['mode'])}",
            f"<b>Açıklama (Caption):</b> {'Korunuyor' if w.get('keep_caption') else 'Kaldırılıyor'}",
            f"<b>Blur / Spoiler:</b> {'Kaldırılıyor' if w.get('strip_spoiler') else 'Korunuyor'}",
            f"<b>Durum:</b> {badge}",
            f"<b>Aktarılan / Hata:</b> ✅ {w.get('copied_count', 0)} / ❌ {w.get('failed_count', 0)}",
        ]
        if phase == "copying":
            lines.append(
                f"<b>Anlık Aktarım:</b> {_esc(rt.get('current_file', ''))} — "
                f"<b>%{rt.get('progress_pct', 0)}</b> ({_fmt_bytes(rt.get('done_bytes', 0))} / {_fmt_bytes(rt.get('total_bytes', 0))})"
            )
        if w.get("last_error"):
            lines.append(f"<b>Son Hata:</b> <code>{_esc(w['last_error'])}</code>")

        toggle_label = "⏸️ Duraklat" if w.get("enabled") else "▶️ Devam Ettir"
        kb = [
            [
                {"text": toggle_label, "callback_data": f"wtoggle:{worker_id}"},
                {"text": "📜 Loglar", "callback_data": f"wlog:{worker_id}"},
            ],
            [
                {"text": "🗑️ Worker Sil", "callback_data": f"wdelask:{worker_id}"},
                {"text": "🔄 Yenile", "callback_data": f"wview:{worker_id}"},
            ],
            [{"text": "⬅️ Worker Listesi", "callback_data": "workers"}, {"text": "🏠 Ana Menü", "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, "\n".join(lines), kb, message_id=message_id)

    async def _confirm_delete_worker(self, chat_id: int, worker_id: int, *, message_id: int | None = None) -> None:
        w = self.daemon.store.get_worker(worker_id)
        if not w:
            await self._show_workers(chat_id, message_id=message_id)
            return
        kb = [
            [{"text": "🗑️ Evet, Kalıcı Olarak Sil", "callback_data": f"wdel:{worker_id}"}],
            [{"text": "⬅️ İptal", "callback_data": f"wview:{worker_id}"}],
        ]
        await self._send_or_edit(
            chat_id,
            f"⚠️ <b>Worker #{worker_id} ({_esc(w['name'])})</b> durdurulup silinsin mi?",
            kb,
            message_id=message_id,
        )

    async def _show_logs(
        self,
        chat_id: int,
        *,
        worker_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        logs = self.daemon.store.list_logs(limit=15, worker_id=worker_id)
        title = f"📜 <b>Worker #{worker_id} Logları</b>" if worker_id is not None else "📜 <b>Son Sistem Logları</b>"
        if not logs:
            text = f"{title}\n\nHenüz log kaydı yok."
        else:
            icons = {"INFO": "🔹", "WARN": "⚠️", "ERROR": "🔴"}
            rows = []
            for row in logs:
                icon = icons.get(row.get("level", "INFO"), "🔹")
                tag = f"[W#{row['worker_id']}] " if row.get("worker_id") is not None else ""
                ts = str(row.get("ts", ""))[11:19]
                rows.append(f"{icon} <code>{ts}</code> {tag}{_esc(row.get('message', ''))}")
            text = title + "\n\n" + "\n".join(rows)

        refresh_cb = f"wlog:{worker_id}" if worker_id is not None else "logs"
        back_btn = {"text": "⬅️ Worker", "callback_data": f"wview:{worker_id}"} if worker_id is not None else {"text": "🏠 Ana Menü", "callback_data": "menu"}
        kb = [[{"text": "🔄 Yenile", "callback_data": refresh_cb}, back_btn]]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    # --- Add Worker Interactive Wizard ---
    def _find_wizard_channel(self, channel_id: int) -> dict[str, Any] | None:
        for ch in self._wizard.get("channels") or []:
            if int(ch["id"]) == channel_id:
                return ch
        return None

    async def _start_add_wizard(self, chat_id: int, *, message_id: int | None = None) -> None:
        if not self.daemon.authorized:
            await self._send_or_edit(
                chat_id,
                "⚠️ Telegram kullanıcı oturumu henüz açık değil. Önce sunucuda <code>./startcli.sh</code> ile giriş yapın.",
                [[{"text": "🏠 Ana Menü", "callback_data": "menu"}]],
                message_id=message_id,
            )
            return
        await self._send_or_edit(chat_id, "⏳ Telegram hesabındaki kanallar yükleniyor...", message_id=message_id)
        try:
            channels = await self.daemon.list_channels()
        except Exception as exc:
            await self._send_or_edit(
                chat_id,
                f"🔴 Kanallar alınamadı: <code>{_esc(exc)}</code>",
                [[{"text": "🏠 Ana Menü", "callback_data": "menu"}]],
                message_id=message_id,
            )
            return
        self._wizard = {
            "step": "pick_source",
            "channels": channels,
            "query": "",
            "page": 0,
        }
        await self._render_channel_page(chat_id, message_id=message_id)

    async def _render_channel_page(self, chat_id: int, *, message_id: int | None = None) -> None:
        step = self._wizard.get("step")
        channels = self._wizard.get("channels") or []
        query = (self._wizard.get("query") or "").strip().lower()
        is_target = step == "pick_target"
        source = self._wizard.get("source")

        pool = [
            ch
            for ch in channels
            if (not is_target or ch.get("can_post")) and (not is_target or not source or ch["id"] != source["id"])
        ]
        if query:
            pool = [
                ch
                for ch in pool
                if query in ch["title"].lower()
                or query in (ch.get("username") or "").lower()
                or query in str(ch["id"])
            ]

        total_pages = max(1, (len(pool) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(self._wizard.get("page", 0)), total_pages - 1))
        self._wizard["page"] = page
        chunk = pool[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        if is_target:
            header = f"➕ <b>Yeni Worker (2/5) · Hedef Kanal Seçimi</b>\nKaynak: <b>{_esc(source['title'])}</b>"
            prefix = "add:dst:"
        else:
            header = "➕ <b>Yeni Worker (1/5) · Kaynak Kanal Seçimi</b>"
            prefix = "add:src:"

        sub = f"\n<i>Arama için kanal adı yazabilirsiniz. Filtre: '{_esc(query)}'</i>" if query else "\n<i>Arama yapmak için doğrudan mesaj yazabilirsiniz.</i>"
        if not chunk:
            text = f"{header}{sub}\n\nEşleşen kanal bulunamadı."
        else:
            text = f"{header}{sub}\nSayfa {page + 1} / {total_pages} (Toplam {len(pool)} kanal)"

        kb: list[list[dict[str, str]]] = []
        for ch in chunk:
            lock = "🔒 " if ch.get("protected") else ""
            label = f"{lock}{ch['title']}"
            if ch.get("username"):
                label += f" (@{ch['username']})"
            kb.append([{"text": label[:52], "callback_data": f"{prefix}{ch['id']}"}])

        nav: list[dict[str, str]] = []
        if page > 0:
            nav.append({"text": "◀️ Önceki", "callback_data": f"add:page:{page - 1}"})
        if page + 1 < total_pages:
            nav.append({"text": "Sonraki ▶️", "callback_data": f"add:page:{page + 1}"})
        if nav:
            kb.append(nav)

        bottom: list[dict[str, str]] = []
        if query:
            bottom.append({"text": "🧹 Filtreyi Temizle", "callback_data": "add:clearfilter"})
        bottom.append({"text": "❌ İptal", "callback_data": "menu"})
        kb.append(bottom)
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_mode_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        src = self._wizard["source"]
        dst = self._wizard["target"]
        text = (
            "➕ <b>Yeni Worker (3/5) · Kopyalama Modu</b>\n\n"
            f"<b>Kaynak:</b> {'🔒 ' if src.get('protected') else ''}{_esc(src['title'])}\n"
            f"<b>Hedef:</b> {_esc(dst['title'])}\n\n"
            "Hangi videolar aktarılsın?"
        )
        kb = [
            [{"text": "📦 Geçmiş + Yeni Videolar (Önerilen)", "callback_data": "add:mode:both"}],
            [{"text": "⚡ Sadece Yeni Gelen Videolar", "callback_data": "add:mode:live"}],
            [{"text": "🗂️ Sadece Geçmiş Videolar", "callback_data": "add:mode:history"}],
            [{"text": "❌ İptal", "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_caption_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        text = (
            "➕ <b>Yeni Worker (4/5) · Video Açıklaması (Caption)</b>\n\n"
            "Orijinal video açıklamaları hedef kanala da eklensin mi?"
        )
        kb = [
            [
                {"text": "✅ Evet, Koru", "callback_data": "add:cap:1"},
                {"text": "🚫 Hayır, Açıklamasız", "callback_data": "add:cap:0"},
            ],
            [{"text": "❌ İptal", "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_spoiler_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        text = (
            "➕ <b>Yeni Worker (5/5) · Blur / Spoiler Ayarı</b>\n\n"
            "Blurlu (spoiler) videolardaki bulanıklık hedef kanala aktarılırken kaldırılsın mı?"
        )
        kb = [
            [
                {"text": "✨ Evet, Blur Kaldır", "callback_data": "add:sp:1"},
                {"text": "🌫️ Hayır, Koru", "callback_data": "add:sp:0"},
            ],
            [{"text": "❌ İptal", "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_confirm_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        src = self._wizard["source"]
        dst = self._wizard["target"]
        mode = self._wizard["mode"]
        keep = self._wizard["keep_caption"]
        strip_sp = bool(self._wizard.get("strip_spoiler", True))
        method = "Sıfır-disk MTProto RAM akışı (korumalı)" if src.get("protected") else "Anında sunucu-içi / sıfır-disk yedek"
        text = (
            "✅ <b>Worker Özeti — Onay</b>\n\n"
            f"<b>Kaynak:</b> {'🔒 ' if src.get('protected') else ''}{_esc(src['title'])}\n"
            f"<b>Hedef:</b> {_esc(dst['title'])}\n"
            f"<b>Mod:</b> {MODE_LABELS[mode]}\n"
            f"<b>Açıklama:</b> {'Korunacak' if keep else 'Kaldırılacak'}\n"
            f"<b>Blur / Spoiler:</b> {'Kaldırılacak' if strip_sp else 'Korunacak'}\n"
            f"<b>Yöntem:</b> {method}"
        )
        kb = [
            [{"text": "🚀 Oluştur ve Başlat", "callback_data": "add:confirm"}],
            [{"text": "❌ İptal", "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _commit_wizard_worker(self, chat_id: int, *, message_id: int | None = None) -> None:
        src = self._wizard.get("source")
        dst = self._wizard.get("target")
        mode = self._wizard.get("mode", "both")
        keep = bool(self._wizard.get("keep_caption", True))
        strip_sp = bool(self._wizard.get("strip_spoiler", False))
        if not src or not dst:
            await self._show_main_menu(chat_id, message_id=message_id)
            return
        w = self.daemon.create_and_start_worker(
            name=f"{src['title']} → {dst['title']}",
            source_id=src["id"],
            source_title=src["title"],
            source_username=src.get("username", ""),
            source_protected=bool(src.get("protected", False)),
            target_id=dst["id"],
            target_title=dst["title"],
            target_username=dst.get("username", ""),
            mode=mode,
            keep_caption=keep,
            strip_spoiler=strip_sp,
        )
        self._wizard.clear()
        await self._send_or_edit(
            chat_id,
            f"🎉 <b>Worker #{w['id']} oluşturuldu ve başlatıldı!</b>\n\n"
            f"{_esc(src['title'])} → {_esc(dst['title'])} ({MODE_LABELS[mode]})",
            [
                [{"text": f"⚙️ Worker #{w['id']} Detay", "callback_data": f"wview:{w['id']}"}],
                [{"text": "📋 Worker Listesi", "callback_data": "workers"}, {"text": "🏠 Ana Menü", "callback_data": "menu"}],
            ],
            message_id=message_id,
        )
