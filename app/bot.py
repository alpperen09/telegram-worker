from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from .i18n import bot_phase_badge, mode_label, t

if TYPE_CHECKING:
    from .daemon import WorkerDaemon

log = logging.getLogger("tgworker.bot")

BOT_API_BASE = "https://api.telegram.org"
PAGE_SIZE = 8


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


async def verify_bot_token(token: str, *, lang: str = "tr") -> dict[str, Any]:
    """Verify a Bot API token via getMe without starting long polling."""
    clean = token.strip()
    if not clean or ":" not in clean:
        return {"ok": False, "error": t(lang, "bot_invalid_token_fmt")}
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

    def _t(self, key: str, **kwargs: Any) -> str:
        return t(self.daemon.lang, key, **kwargs)

    def _mode(self, mode: str) -> str:
        return mode_label(self.daemon.lang, mode)

    def _phase(self, phase: str) -> str:
        return bot_phase_badge(self.daemon.lang, phase)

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

    async def refresh_commands(self) -> None:
        try:
            await self._api(
                "setMyCommands",
                {
                    "commands": [
                        {"command": "start", "description": self._t("cmd_start")},
                        {"command": "workers", "description": self._t("cmd_workers")},
                        {"command": "add", "description": self._t("cmd_add")},
                        {"command": "logs", "description": self._t("cmd_logs")},
                        {"command": "status", "description": self._t("cmd_status")},
                    ]
                },
                timeout_sec=15,
            )
        except Exception as exc:
            log.warning("setMyCommands failed: %s", exc)

    async def start(self) -> None:
        if self.running:
            return
        self._running = True
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        try:
            me = await self._api("getMe", timeout_sec=15)
            self.username = me.get("username") or self.username
            await self.refresh_commands()
        except Exception as exc:
            log.warning("Management bot pre-config warning: %s", exc)
        self._task = asyncio.create_task(self._poll_loop(), name="tgworker-bot")
        log.info("Management bot active: @%s (admin=%s)", self.username or "?", self.admin_id)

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
            return {"ok": False, "error": self._t("bot_not_configured")}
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
            log.warning("Failed to send bot notification (%s): %s", target, msg)
            return {"ok": False, "error": msg}

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                updates = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 50,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout_sec=65,
                )
                for upd in updates:
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
                    try:
                        await self._handle_update(upd)
                    except Exception as exc:
                        log.warning("Bot update handling error: %s", exc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("Bot polling error (retrying in 5s): %s", exc)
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
                    await self._api("answerCallbackQuery", {"callback_query_id": cb["id"], "text": self._t("bot_unauthorized"), "show_alert": True})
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
        elif data.startswith("wcatchup:"):
            wid = int(data.split(":")[1])
            await self.daemon.toggle_worker_catchup_by_id(wid)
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
            if self._wizard.get("mode") in ("both", "live"):
                self._wizard["step"] = "pick_catchup"
                await self._render_catchup_step(chat_id, message_id=mid)
            else:
                self._wizard["catchup_missed"] = False
                self._wizard["step"] = "confirm"
                await self._render_confirm_step(chat_id, message_id=mid)
        elif data.startswith("add:cu:"):
            self._wizard["catchup_missed"] = data.split(":")[2] == "1"
            self._wizard["step"] = "confirm"
            await self._render_confirm_step(chat_id, message_id=mid)
        elif data == "add:confirm":
            await self._commit_wizard_worker(chat_id, message_id=mid)

    # --- Screens ---
    async def _show_main_menu(self, chat_id: int, *, message_id: int | None = None) -> None:
        st = self.daemon.build_status_payload()
        acc = st.get("account") or {}
        uname = f"@{acc['username']}" if acc.get("username") else acc.get("phone", "")
        acc_str = f"🟢 {_esc(acc.get('name', '-'))} ({_esc(uname)})" if st.get("authorized") else self._t("bot_session_closed")

        lines = [
            self._t("bot_panel_title"),
            "",
            self._t("bot_account_label", acc=acc_str),
            self._t("bot_workers_label", active=st.get("enabled_count", 0), total=st.get("worker_count", 0)),
        ]
        transfers = st.get("active_transfers") or []
        if transfers:
            tr = transfers[0]
            lines.append(
                self._t(
                    "bot_active_transfer",
                    wid=tr["worker_id"],
                    fname=_esc(tr.get("current_file", "")),
                    pct=tr.get("progress_pct", 0),
                )
            )
        kb = [
            [{"text": self._t("btn_add_worker"), "callback_data": "add:start"}],
            [
                {"text": self._t("btn_workers"), "callback_data": "workers"},
                {"text": self._t("btn_status"), "callback_data": "status"},
            ],
            [
                {"text": self._t("btn_logs"), "callback_data": "logs"},
                {"text": self._t("btn_refresh"), "callback_data": "menu"},
            ],
        ]
        await self._send_or_edit(chat_id, "\n".join(lines), kb, message_id=message_id)

    async def _show_status(self, chat_id: int, *, message_id: int | None = None) -> None:
        st = self.daemon.build_status_payload()
        workers = self.daemon.build_workers_payload()
        total_copied = sum(int(w.get("copied_count", 0)) for w in workers)
        total_failed = sum(int(w.get("failed_count", 0)) for w in workers)
        lines = [
            self._t("bot_status_title"),
            "",
            self._t("bot_tg_session", state=self._t("bot_connected") if st.get("authorized") else self._t("bot_disconnected")),
            self._t("bot_active_workers", active=st.get("enabled_count", 0), total=st.get("worker_count", 0)),
            self._t("bot_total_copied", count=total_copied),
            self._t("bot_total_failed", count=total_failed),
            self._t("bot_notify_target", target=_esc(self._effective_notify_chat())),
        ]
        transfers = st.get("active_transfers") or []
        if transfers:
            lines.append("")
            lines.append(self._t("bot_active_transfers"))
            for tr in transfers:
                prog = self._t("bot_worker_prog", pct=tr.get("progress_pct", 0)).strip()
                lines.append(
                    f"• W#{tr['worker_id']}: {_esc(tr.get('current_file', ''))} — "
                    f"{prog} ({_fmt_bytes(tr.get('done_bytes', 0))} / {_fmt_bytes(tr.get('total_bytes', 0))})"
                )
        kb = [
            [{"text": self._t("btn_refresh"), "callback_data": "status"}, {"text": self._t("btn_main_menu"), "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, "\n".join(lines), kb, message_id=message_id)

    async def _show_workers(self, chat_id: int, *, message_id: int | None = None) -> None:
        workers = self.daemon.build_workers_payload()
        if not workers:
            kb = [
                [{"text": self._t("btn_add_worker"), "callback_data": "add:start"}],
                [{"text": self._t("btn_main_menu"), "callback_data": "menu"}],
            ]
            await self._send_or_edit(
                chat_id,
                self._t("bot_no_workers"),
                kb,
                message_id=message_id,
            )
            return

        active_count = sum(1 for w in workers if w.get("enabled"))
        total_copied = sum(int(w.get("copied_count", 0)) for w in workers)
        total_failed = sum(int(w.get("failed_count", 0)) for w in workers)

        summary = self._t("bot_summary_videos", active=active_count, total=len(workers), copied=total_copied)
        if total_failed:
            summary += self._t("bot_summary_errors", failed=total_failed)

        header = f"{self._t('bot_workers_title')}\n{summary}"
        cards: list[str] = []
        kb: list[list[dict[str, str]]] = []
        status_dots = {
            "starting": "🟡",
            "history": "🔵",
            "catchup": "🔄",
            "live": "🟢",
            "queued": "⏳",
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
            badge = self._phase(phase)
            dot = status_dots.get(phase, "⚙️")
            lock = "🔒 " if w.get("source_protected") else ""
            queued_count = int(rt.get("queued_count", 0))
            prog = self._t("bot_worker_prog", pct=rt.get("progress_pct", 0)) if phase == "copying" else ""
            if queued_count > 0 and phase in ("copying", "queued", "catchup"):
                prog += self._t("bot_worker_queued", count=queued_count)
            mode_lbl = self._mode(w.get("mode", ""))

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
            parts.append(self._t("bot_omitted_workers", count=omitted))

        kb.append([{"text": self._t("btn_new_worker"), "callback_data": "add:start"}, {"text": self._t("btn_refresh"), "callback_data": "workers"}])
        kb.append([{"text": self._t("btn_main_menu"), "callback_data": "menu"}])
        await self._send_or_edit(chat_id, "\n\n".join(parts), kb, message_id=message_id)

    async def _show_worker_detail(self, chat_id: int, worker_id: int, *, message_id: int | None = None) -> None:
        workers = self.daemon.build_workers_payload()
        w = next((item for item in workers if int(item["id"]) == worker_id), None)
        if not w:
            await self._show_workers(chat_id, message_id=message_id)
            return
        rt = w.get("runtime") or {}
        phase = rt.get("phase", "idle")
        queued_count = int(rt.get("queued_count", 0))
        badge = self._phase(phase)
        if queued_count > 0 and phase in ("copying", "queued", "catchup"):
            badge += self._t("bot_worker_queued", count=queued_count)
        cu_val = (
            (self._t("val_on") if w.get("catchup_missed") else self._t("val_off"))
            if w.get("mode") in ("both", "live")
            else self._t("val_na")
        )
        lines = [
            self._t("bot_worker_detail_title", wid=w["id"], name=_esc(w["name"])),
            "",
            self._t("bot_src_label", lock="🔒 " if w.get("source_protected") else "", title=_esc(w["source_title"]), cid=w["source_id"]),
            self._t("bot_dst_label", title=_esc(w["target_title"]), cid=w["target_id"]),
            self._t("bot_mode_label", mode=self._mode(w["mode"])),
            self._t("bot_caption_label", val=self._t("val_keeping") if w.get("keep_caption") else self._t("val_removing")),
            self._t("bot_spoiler_label", val=self._t("val_removing") if w.get("strip_spoiler") else self._t("val_keeping")),
            self._t("bot_catchup_label", val=cu_val),
            self._t("bot_state_label", badge=badge),
            self._t("bot_stats_label", copied=w.get("copied_count", 0), failed=w.get("failed_count", 0)),
        ]
        if phase == "copying":
            lines.append(
                self._t(
                    "bot_current_transfer",
                    fname=_esc(rt.get("current_file", "")),
                    pct=rt.get("progress_pct", 0),
                    done=_fmt_bytes(rt.get("done_bytes", 0)),
                    total=_fmt_bytes(rt.get("total_bytes", 0)),
                )
            )
        if w.get("last_error"):
            lines.append(self._t("bot_last_error", err=_esc(w["last_error"])))

        toggle_label = self._t("btn_pause") if w.get("enabled") else self._t("btn_resume")
        kb = [
            [
                {"text": toggle_label, "callback_data": f"wtoggle:{worker_id}"},
                {"text": self._t("btn_worker_logs"), "callback_data": f"wlog:{worker_id}"},
            ],
        ]
        if w.get("mode") in ("both", "live"):
            cu_btn = self._t("btn_catchup_off") if w.get("catchup_missed") else self._t("btn_catchup_on")
            kb.append([{"text": cu_btn, "callback_data": f"wcatchup:{worker_id}"}])
        kb.extend(
            [
                [
                    {"text": self._t("btn_delete_worker"), "callback_data": f"wdelask:{worker_id}"},
                    {"text": self._t("btn_refresh"), "callback_data": f"wview:{worker_id}"},
                ],
                [{"text": self._t("btn_workers_list"), "callback_data": "workers"}, {"text": self._t("btn_main_menu"), "callback_data": "menu"}],
            ]
        )
        await self._send_or_edit(chat_id, "\n".join(lines), kb, message_id=message_id)

    async def _confirm_delete_worker(self, chat_id: int, worker_id: int, *, message_id: int | None = None) -> None:
        w = self.daemon.store.get_worker(worker_id)
        if not w:
            await self._show_workers(chat_id, message_id=message_id)
            return
        kb = [
            [{"text": self._t("btn_confirm_delete"), "callback_data": f"wdel:{worker_id}"}],
            [{"text": self._t("btn_cancel"), "callback_data": f"wview:{worker_id}"}],
        ]
        await self._send_or_edit(
            chat_id,
            self._t("bot_delete_confirm", wid=worker_id, name=_esc(w["name"])),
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
        title = self._t("bot_worker_logs_title", wid=worker_id) if worker_id is not None else self._t("bot_sys_logs_title")
        if not logs:
            text = self._t("bot_no_logs", title=title)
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
        back_btn = (
            {"text": self._t("btn_back_worker"), "callback_data": f"wview:{worker_id}"}
            if worker_id is not None
            else {"text": self._t("btn_main_menu"), "callback_data": "menu"}
        )
        kb = [[{"text": self._t("btn_refresh"), "callback_data": refresh_cb}, back_btn]]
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
                self._t("bot_session_required_cli"),
                [[{"text": self._t("btn_main_menu"), "callback_data": "menu"}]],
                message_id=message_id,
            )
            return
        await self._send_or_edit(chat_id, self._t("bot_loading_channels"), message_id=message_id)
        try:
            channels = await self.daemon.list_channels()
        except Exception as exc:
            await self._send_or_edit(
                chat_id,
                self._t("bot_channels_err", exc=_esc(exc)),
                [[{"text": self._t("btn_main_menu"), "callback_data": "menu"}]],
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
            header = self._t("bot_wiz_2", title=_esc(source["title"]))
            prefix = "add:dst:"
        else:
            header = self._t("bot_wiz_1")
            prefix = "add:src:"

        sub = self._t("bot_wiz_filter_active", query=_esc(query)) if query else self._t("bot_wiz_filter_hint")
        if not chunk:
            text = self._t("bot_wiz_no_match", header=header, sub=sub)
        else:
            text = self._t("bot_wiz_page", header=header, sub=sub, page=page + 1, pages=total_pages, total=len(pool))

        kb: list[list[dict[str, str]]] = []
        for ch in chunk:
            lock = "🔒 " if ch.get("protected") else ""
            label = f"{lock}{ch['title']}"
            if ch.get("username"):
                label += f" (@{ch['username']})"
            kb.append([{"text": label[:52], "callback_data": f"{prefix}{ch['id']}"}])

        nav: list[dict[str, str]] = []
        if page > 0:
            nav.append({"text": self._t("btn_prev"), "callback_data": f"add:page:{page - 1}"})
        if page + 1 < total_pages:
            nav.append({"text": self._t("btn_next"), "callback_data": f"add:page:{page + 1}"})
        if nav:
            kb.append(nav)

        bottom: list[dict[str, str]] = []
        if query:
            bottom.append({"text": self._t("btn_clear_filter"), "callback_data": "add:clearfilter"})
        bottom.append({"text": self._t("btn_cancel_x"), "callback_data": "menu"})
        kb.append(bottom)
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_mode_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        src = self._wizard["source"]
        dst = self._wizard["target"]
        text = self._t(
            "bot_wiz_3",
            lock="🔒 " if src.get("protected") else "",
            src=_esc(src["title"]),
            dst=_esc(dst["title"]),
        )
        kb = [
            [{"text": self._t("btn_mode_both"), "callback_data": "add:mode:both"}],
            [{"text": self._t("btn_mode_live"), "callback_data": "add:mode:live"}],
            [{"text": self._t("btn_mode_history"), "callback_data": "add:mode:history"}],
            [{"text": self._t("btn_cancel_x"), "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_caption_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        text = self._t("bot_wiz_4")
        kb = [
            [
                {"text": self._t("btn_cap_yes"), "callback_data": "add:cap:1"},
                {"text": self._t("btn_cap_no"), "callback_data": "add:cap:0"},
            ],
            [{"text": self._t("btn_cancel_x"), "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_spoiler_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        text = self._t("bot_wiz_5")
        kb = [
            [
                {"text": self._t("btn_sp_yes"), "callback_data": "add:sp:1"},
                {"text": self._t("btn_sp_no"), "callback_data": "add:sp:0"},
            ],
            [{"text": self._t("btn_cancel_x"), "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_catchup_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        text = self._t("bot_wiz_6")
        kb = [
            [{"text": self._t("btn_cu_yes"), "callback_data": "add:cu:1"}],
            [{"text": self._t("btn_cu_no"), "callback_data": "add:cu:0"}],
            [{"text": self._t("btn_cancel_x"), "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _render_confirm_step(self, chat_id: int, *, message_id: int | None = None) -> None:
        src = self._wizard["source"]
        dst = self._wizard["target"]
        mode = self._wizard["mode"]
        keep = self._wizard["keep_caption"]
        strip_sp = bool(self._wizard.get("strip_spoiler", False))
        catchup = bool(self._wizard.get("catchup_missed", mode in ("both", "live")))
        cu_val = (
            (self._t("val_on") if catchup else self._t("val_off"))
            if mode in ("both", "live")
            else self._t("val_na")
        )
        method = self._t("bot_method_protected") if src.get("protected") else self._t("bot_method_open")
        text = self._t(
            "bot_wiz_confirm_body",
            lock="🔒 " if src.get("protected") else "",
            src=_esc(src["title"]),
            dst=_esc(dst["title"]),
            mode=self._mode(mode),
            cap=self._t("val_will_keep") if keep else self._t("val_will_remove"),
            sp=self._t("val_will_remove") if strip_sp else self._t("val_will_keep"),
            cu=cu_val,
            method=method,
        )
        kb = [
            [{"text": self._t("btn_create_start"), "callback_data": "add:confirm"}],
            [{"text": self._t("btn_cancel_x"), "callback_data": "menu"}],
        ]
        await self._send_or_edit(chat_id, text, kb, message_id=message_id)

    async def _commit_wizard_worker(self, chat_id: int, *, message_id: int | None = None) -> None:
        src = self._wizard.get("source")
        dst = self._wizard.get("target")
        mode = self._wizard.get("mode", "both")
        keep = bool(self._wizard.get("keep_caption", True))
        strip_sp = bool(self._wizard.get("strip_spoiler", False))
        catchup = bool(self._wizard.get("catchup_missed", mode in ("both", "live")))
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
            catchup_missed=catchup,
        )
        self._wizard.clear()
        await self._send_or_edit(
            chat_id,
            self._t(
                "bot_worker_created",
                wid=w["id"],
                src=_esc(src["title"]),
                dst=_esc(dst["title"]),
                mode=self._mode(mode),
            ),
            [
                [{"text": self._t("btn_worker_detail", wid=w["id"]), "callback_data": f"wview:{w['id']}"}],
                [{"text": self._t("btn_workers_list_menu"), "callback_data": "workers"}, {"text": self._t("btn_main_menu"), "callback_data": "menu"}],
            ],
            message_id=message_id,
        )
