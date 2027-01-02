from __future__ import annotations

import asyncio
import os
import select
import sys
import time
from typing import Any, Awaitable, Callable

import aiohttp
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

try:
    import termios
    import tty
except ImportError:  # Windows non-POSIX fallback
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

from .config import DB_PATH, SOCK_PATH, StateStore
from .i18n import DEFAULT_LANG, cli_phase_badge, kind_label, mode_label, normalize_lang, t

LIVE_REFRESH_SEC = 2.0

console = Console()
_current_lang: str = DEFAULT_LANG


def _set_lang(value: str | None) -> str:
    global _current_lang
    _current_lang = normalize_lang(value)
    return _current_lang


def _read_saved_lang() -> str:
    if not DB_PATH.exists():
        return DEFAULT_LANG
    store: StateStore | None = None
    try:
        store = StateStore()
        return _set_lang(store.get_language())
    except Exception:
        return DEFAULT_LANG
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def format_bytes(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


class DaemonAPI:
    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "DaemonAPI":
        connector = aiohttp.UnixConnector(path=str(SOCK_PATH))
        timeout = aiohttp.ClientTimeout(total=120)
        self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self

    async def __aexit__(self, *_args: Any) -> None:
        if self._session:
            await self._session.close()

    async def request(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self._session is not None
        async with self._session.request(method, f"http://localhost{path}", json=json_body) as resp:
            data = await resp.json()
            data["_status"] = resp.status
            return data


def pause_enter(lang: str | None = None, msg: str | None = None) -> None:
    text = msg or t(lang or _current_lang, "cli_press_enter")
    Prompt.ask(f"[dim]{text}[/dim]", default="", show_default=False)


def build_header_panel(status: dict[str, Any], lang: str | None = None) -> Panel:
    code = normalize_lang(lang or status.get("lang") or _current_lang)
    acc = status.get("account")
    if status.get("authorized") and acc:
        uname = f"@{acc['username']}" if acc.get("username") else acc.get("phone", "")
        account_line = t(code, "cli_connected", name=acc["name"], uname=uname)
    else:
        account_line = t(code, "cli_not_logged_in")

    bot = status.get("bot") or {}
    if bot.get("running"):
        bot_badge = t(code, "cli_bot_active", uname=bot.get("username") or "bot")
    elif bot.get("enabled"):
        bot_badge = t(code, "cli_bot_starting")
    else:
        bot_badge = t(code, "cli_bot_off")

    worker_line = t(
        code,
        "cli_worker_line",
        enabled=status.get("enabled_count", 0),
        total=status.get("worker_count", 0),
        bot=bot_badge,
    )

    body_lines = [
        f"[bold cyan]TGWORKER[/bold cyan]  [dim]{t(code, 'cli_subtitle')}[/dim]",
        account_line,
        worker_line,
    ]

    transfers = status.get("active_transfers") or []
    for tr in transfers:
        body_lines.append(
            t(
                code,
                "cli_active_transfer",
                wid=tr["worker_id"],
                fname=tr.get("current_file", ""),
                pct=tr.get("progress_pct", 0),
                done=format_bytes(tr.get("done_bytes", 0)),
                total=format_bytes(tr.get("total_bytes", 0)),
            )
        )

    return Panel(
        "\n".join(body_lines),
        border_style="bright_blue",
        box=box.ROUNDED,
        padding=(1, 2),
    )


def render_header(status: dict[str, Any], lang: str | None = None) -> None:
    console.clear()
    console.print(build_header_panel(status, lang=lang))


def build_main_menu_panel(lang: str) -> Panel:
    menu = Text()
    menu.append("  [1] ", style="bold yellow")
    menu.append(t(lang, "cli_menu_1") + "\n", style="bold white")
    menu.append("  [2] ", style="bold yellow")
    menu.append(t(lang, "cli_menu_2") + "\n", style="bold white")
    menu.append("  [3] ", style="bold yellow")
    menu.append(t(lang, "cli_menu_3") + "\n", style="bold white")
    menu.append("  [4] ", style="bold yellow")
    menu.append(t(lang, "cli_menu_4") + "\n", style="bold white")
    menu.append("  [5] ", style="bold yellow")
    menu.append(t(lang, "cli_menu_5") + "\n", style="bold white")
    menu.append("  [6] ", style="bold yellow")
    menu.append(t(lang, "cli_menu_6") + "\n", style="bold white")
    menu.append("  [7] ", style="bold cyan")
    menu.append(t(lang, "cli_menu_7") + "\n", style="cyan")
    menu.append("  [0] ", style="bold green")
    menu.append(t(lang, "cli_menu_0"), style="green")
    return Panel(menu, title=t(lang, "cli_menu_title"), border_style="cyan", box=box.ROUNDED, padding=(1, 1))


def _status_snapshot(status: dict[str, Any]) -> Any:
    bot = status.get("bot") or {}
    transfers = tuple(
        (
            tr.get("worker_id"),
            tr.get("current_file"),
            tr.get("progress_pct"),
            tr.get("done_bytes"),
            tr.get("total_bytes"),
        )
        for tr in (status.get("active_transfers") or [])
    )
    return (
        status.get("lang"),
        bool(status.get("authorized")),
        status.get("enabled_count"),
        status.get("worker_count"),
        bool(bot.get("running")),
        bot.get("username"),
        int(status.get("queued_count", 0)),
        transfers,
    )


def _workers_snapshot(workers: list[dict[str, Any]]) -> Any:
    return tuple(
        (
            w.get("id"),
            w.get("name"),
            w.get("enabled"),
            bool(w.get("catchup_missed", 0)),
            w.get("copied_count"),
            w.get("failed_count"),
            w.get("last_error"),
            (w.get("runtime") or {}).get("phase"),
            (w.get("runtime") or {}).get("progress_pct"),
            (w.get("runtime") or {}).get("current_file"),
            (w.get("runtime") or {}).get("queued_count", 0),
        )
        for w in workers
    )


async def live_prompt(
    fetch: Callable[[], Awaitable[tuple[Any, Any, Any, bool]]],
    prompt_markup: str,
    *,
    fallback_prompt: str,
    choices: list[str] | None = None,
    default: str = "",
    show_default: bool = True,
    interval: float = LIVE_REFRESH_SEC,
    lang: str = DEFAULT_LANG,
) -> tuple[str, Any]:
    """
    Display a live Rich screen that refreshes every `interval` seconds while transfers
    are active (or when daemon state changes) without interrupting keyboard input.
    """
    renderable, payload, snap, is_transferring = await fetch()

    if termios is None or tty is None or not sys.stdin.isatty() or not sys.stdout.isatty():
        console.clear()
        console.print(renderable)
        val = Prompt.ask(
            fallback_prompt,
            choices=choices,
            default=default if (default != "" or not show_default) else ...,
            show_default=show_default,
        ).strip()
        return val, payload

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    loop = asyncio.get_running_loop()
    key_queue: asyncio.Queue[bytes] = asyncio.Queue()

    def on_stdin_ready() -> None:
        try:
            chunk = os.read(fd, 64)
        except OSError:
            chunk = b""
        key_queue.put_nowait(chunk)

    def compose(cur_renderable: Any, buf: str, err_msg: str) -> Group:
        prompt_text = Text.from_markup(prompt_markup)
        prompt_text.append(buf)
        items: list[Any] = [cur_renderable]
        if err_msg:
            items.append(Text.from_markup(f"[red]{err_msg}[/red]"))
        items.append(prompt_text)
        return Group(*items)

    def refresh_live(live: Live, cur_renderable: Any, buf: str, err_msg: str) -> None:
        console.show_cursor(False)
        live.update(compose(cur_renderable, buf, err_msg), refresh=True)
        console.show_cursor(True)

    buf = ""
    err_msg = ""
    was_transferring = is_transferring
    last_poll = time.monotonic()

    console.clear()
    tty.setcbreak(fd)
    loop.add_reader(fd, on_stdin_ready)
    try:
        with Live(
            compose(renderable, buf, err_msg),
            console=console,
            auto_refresh=False,
            vertical_overflow="visible",
        ) as live:
            console.show_cursor(True)
            while True:
                remaining = max(0.05, interval - (time.monotonic() - last_poll))
                try:
                    raw = await asyncio.wait_for(key_queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    last_poll = time.monotonic()
                    try:
                        new_renderable, new_payload, new_snap, new_transferring = await fetch()
                    except Exception:
                        continue
                    if new_transferring or was_transferring or new_snap != snap:
                        renderable = new_renderable
                        payload = new_payload
                        snap = new_snap
                        was_transferring = new_transferring
                        refresh_live(live, renderable, buf, err_msg)
                    continue

                if raw == b"":
                    raise EOFError

                # Process bytes received from stdin.
                i = 0
                submitted: str | None = None
                while i < len(raw):
                    b = raw[i]
                    if b == 3:  # Ctrl+C
                        raise KeyboardInterrupt
                    if b == 4:  # Ctrl+D
                        raise EOFError
                    if b in (10, 13):  # Enter
                        candidate = buf.strip() or default
                        if choices is not None and candidate not in choices:
                            err_msg = t(lang, "cli_invalid_choice", choices=", ".join(choices))
                            buf = ""
                        else:
                            submitted = candidate
                            break
                        i += 1
                    elif b in (8, 127):  # Backspace
                        buf = buf[:-1]
                        err_msg = ""
                        i += 1
                    elif b == 27:  # Escape / arrow key sequence
                        # Skip rest of CSI/SS3 escape sequence in buffer or drain quickly.
                        i += 1
                        if i < len(raw) and raw[i] in (ord("["), ord("O")):
                            i += 1
                            while i < len(raw) and not (64 <= raw[i] <= 126):
                                i += 1
                            if i < len(raw):
                                i += 1
                        else:
                            while select.select([fd], [], [], 0.01)[0]:
                                _ = os.read(fd, 32)
                    else:
                        # Decode printable UTF-8 character(s).
                        j = i + 1
                        while j < len(raw) and raw[j] >= 32 and raw[j] != 127:
                            j += 1
                        text_chunk = raw[i:j].decode("utf-8", errors="ignore")
                        if text_chunk:
                            buf += text_chunk
                            err_msg = ""
                        i = j

                if submitted is not None:
                    live.update(compose(renderable, submitted, ""), refresh=True)
                    return submitted, payload

                refresh_live(live, renderable, buf, err_msg)
    finally:
        console.show_cursor(True)
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


async def run_setup_wizard(api: DaemonAPI, status: dict[str, Any], lang: str) -> bool:
    if not status.get("configured"):
        default_pick = "1" if lang == "tr" else "2"
        picked = Prompt.ask(
            "[cyan]Dil / Language[/cyan] ([bold]1[/bold] Türkçe / [bold]2[/bold] English)",
            choices=["1", "2"],
            default=default_pick,
        )
        chosen_lang = "tr" if picked == "1" else "en"
        if chosen_lang != lang:
            res_lang = await api.request("POST", "/settings/language", {"lang": chosen_lang})
            if res_lang.get("ok"):
                lang = _set_lang(res_lang.get("lang", chosen_lang))
                status = await api.request("GET", "/status")
                render_header(status, lang=lang)

    console.print(
        Panel(
            t(lang, "cli_setup_panel"),
            title=t(lang, "cli_setup_title"),
            border_style="yellow",
            box=box.ROUNDED,
        )
    )

    default_api_id = str(status["api_id"]) if status.get("api_id") else ""
    default_phone = status.get("phone") or ""

    while True:
        api_id = Prompt.ask(t(lang, "cli_api_id_prompt"), default=default_api_id or None).strip()
        if not api_id.isdigit() or int(api_id) <= 0:
            console.print(t(lang, "cli_api_id_err"))
            continue

        api_hash = Prompt.ask(t(lang, "cli_api_hash_prompt")).strip()
        if len(api_hash) < 16:
            console.print(t(lang, "cli_api_hash_err"))
            continue

        phone = Prompt.ask(t(lang, "cli_phone_prompt"), default=default_phone or None).strip()
        if not phone:
            console.print(t(lang, "cli_phone_err"))
            continue

        with console.status(t(lang, "cli_connecting")):
            res = await api.request("POST", "/setup/start", {"api_id": api_id, "api_hash": api_hash, "phone": phone})

        if not res.get("ok"):
            console.print(f"{t(lang, 'cli_err_bold')} {res.get('error', t(lang, 'cli_conn_failed'))}")
            if not Confirm.ask(t(lang, "cli_retry_ask"), default=True):
                return False
            continue

        if res.get("already_authorized"):
            console.print(t(lang, "cli_already_auth"))
            await asyncio.sleep(0.8)
            await maybe_setup_bot_onboarding(api, lang)
            return True

        console.print(t(lang, "cli_code_sent"))
        for _ in range(3):
            code = Prompt.ask(t(lang, "cli_code_prompt")).strip()
            with console.status(t(lang, "cli_verifying_code")):
                ver = await api.request("POST", "/setup/verify", {"code": code})
            if ver.get("ok"):
                console.print(t(lang, "cli_login_ok"))
                await asyncio.sleep(0.8)
                await maybe_setup_bot_onboarding(api, lang)
                return True
            if ver.get("need_password"):
                console.print(t(lang, "cli_2fa_active"))
                for _ in range(3):
                    pwd = Prompt.ask(t(lang, "cli_2fa_prompt"), password=True)
                    with console.status(t(lang, "cli_verifying_2fa")):
                        ver2 = await api.request("POST", "/setup/verify", {"password": pwd})
                    if ver2.get("ok"):
                        console.print(t(lang, "cli_login_ok"))
                        await asyncio.sleep(0.8)
                        await maybe_setup_bot_onboarding(api, lang)
                        return True
                    console.print(f"{t(lang, 'cli_err')} {ver2.get('error', t(lang, 'cli_pwd_err'))}")
                break
            console.print(f"{t(lang, 'cli_err')} {ver.get('error', t(lang, 'cli_code_err'))}")

        if not Confirm.ask(t(lang, "cli_retry_login_ask"), default=True):
            return False


async def configure_bot_flow(api: DaemonAPI, lang: str, *, ask_token: bool = True) -> None:
    console.print(
        Panel(
            t(lang, "cli_bot_panel"),
            title=t(lang, "cli_bot_setup_title"),
            border_style="cyan",
            box=box.ROUNDED,
        )
    )
    payload: dict[str, Any] = {}
    if ask_token:
        token = Prompt.ask(t(lang, "cli_bot_token_prompt"), default="").strip()
        if not token:
            console.print(t(lang, "cli_bot_skipped"))
            return
        payload["token"] = token

    notify_chat = Prompt.ask(
        t(lang, "cli_bot_notify_prompt"),
        default="",
    ).strip()
    payload["notify_chat_id"] = notify_chat

    with console.status(t(lang, "cli_bot_verifying")):
        res = await api.request("POST", "/bot/configure", payload)

    if not res.get("ok"):
        console.print(f"{t(lang, 'cli_err_bold')} {res.get('error', t(lang, 'cli_bot_cfg_err'))}")
        pause_enter(lang)
        return

    bot = res.get("bot") or {}
    uname = bot.get("username") or "bot"
    target_desc = bot.get("notify_chat_id") or t(lang, "cli_bot_dm_target", aid=bot.get("admin_id"))
    hint = t(lang, "cli_bot_channel_hint") if bot.get("notify_chat_id") else "."
    console.print(
        Panel(
            t(lang, "cli_bot_enabled_panel", uname=uname, target=target_desc, hint=hint),
            border_style="green",
            box=box.ROUNDED,
        )
    )
    if Confirm.ask(t(lang, "cli_bot_test_ask"), default=True):
        with console.status(t(lang, "cli_bot_testing")):
            test_res = await api.request("POST", "/bot/test")
        if test_res.get("ok"):
            console.print(t(lang, "cli_bot_test_ok"))
        else:
            console.print(f"{t(lang, 'cli_bot_test_fail')} {test_res.get('error', '')}")
    pause_enter(lang)


async def maybe_setup_bot_onboarding(api: DaemonAPI, lang: str) -> None:
    bot_res = await api.request("GET", "/bot")
    if (bot_res.get("bot") or {}).get("enabled"):
        return
    if Confirm.ask(t(lang, "cli_bot_onboard_ask"), default=False):
        await configure_bot_flow(api, lang, ask_token=True)


async def action_bot_settings(api: DaemonAPI, lang: str) -> None:
    while True:
        res = await api.request("GET", "/bot")
        bot = res.get("bot") or {}
        console.clear()
        status_str = (
            t(lang, "cli_bot_status_active", uname=bot.get("username") or "bot")
            if bot.get("running")
            else (t(lang, "cli_bot_status_starting") if bot.get("enabled") else t(lang, "cli_bot_status_off"))
        )
        notify_str = bot.get("notify_chat_id") or t(lang, "cli_bot_dm_chat", aid=bot.get("admin_id") or "-")
        console.print(
            Panel(
                t(
                    lang,
                    "cli_bot_info_panel",
                    status=status_str,
                    token=bot.get("token_masked") or "-",
                    aid=bot.get("admin_id") or "-",
                    notify=notify_str,
                ),
                title=t(lang, "cli_bot_settings_title"),
                border_style="cyan",
                box=box.ROUNDED,
            )
        )
        menu = Text()
        menu.append("  [1] ", style="bold yellow")
        menu.append(t(lang, "cli_bot_m1") + "\n", style="bold white")
        if bot.get("enabled"):
            menu.append("  [2] ", style="bold yellow")
            menu.append(t(lang, "cli_bot_m2") + "\n", style="bold white")
            menu.append("  [3] ", style="bold yellow")
            menu.append(t(lang, "cli_bot_m3") + "\n", style="bold white")
            menu.append("  [4] ", style="bold red")
            menu.append(t(lang, "cli_bot_m4") + "\n", style="red")
        menu.append("  [0] ", style="bold green")
        menu.append(t(lang, "cli_bot_m0"), style="green")
        console.print(Panel(menu, border_style="blue", box=box.ROUNDED))

        valid = ["0", "1", "2", "3", "4"] if bot.get("enabled") else ["0", "1"]
        choice = Prompt.ask(t(lang, "cli_choice_cyan"), choices=valid, default="0")
        if choice == "0":
            return
        if choice == "1":
            await configure_bot_flow(api, lang, ask_token=True)
        elif choice == "2":
            await configure_bot_flow(api, lang, ask_token=False)
        elif choice == "3":
            with console.status(t(lang, "cli_bot_testing")):
                test_res = await api.request("POST", "/bot/test")
            if test_res.get("ok"):
                console.print(t(lang, "cli_bot_test_ok2"))
            else:
                console.print(f"{t(lang, 'cli_err_bold')} {test_res.get('error', t(lang, 'cli_bot_send_err'))}")
            pause_enter(lang)
        elif choice == "4":
            if Confirm.ask(t(lang, "cli_bot_disable_ask"), default=False):
                await api.request("POST", "/bot/disable")
                console.print(t(lang, "cli_bot_disabled_msg"))
                await asyncio.sleep(0.8)


def pick_channel(
    channels: list[dict[str, Any]],
    *,
    lang: str,
    title: str,
    subtitle: str,
    step_header: str = "",
    context_line: str = "",
    writable_only: bool = False,
    exclude_id: int | None = None,
) -> dict[str, Any] | None:
    pool = [
        ch
        for ch in channels
        if (not writable_only or ch.get("can_post")) and (exclude_id is None or ch["id"] != exclude_id)
    ]
    if not pool:
        console.print(t(lang, "cli_no_channels"))
        pause_enter(lang)
        return None

    filtered = pool
    query = ""
    notice = ""
    while True:
        console.clear()
        if step_header:
            console.rule(step_header)
        if context_line:
            console.print(context_line)
        if notice:
            console.print(notice)
            notice = ""

        table = Table(
            title=f"{title}" + (t(lang, "cli_filter_suffix", query=query) if query else ""),
            caption=subtitle,
            box=box.ROUNDED,
            header_style="bold cyan",
            border_style="blue",
            expand=True,
        )
        table.add_column("#", justify="right", style="bold yellow", width=4)
        table.add_column(t(lang, "col_type"), width=11)
        table.add_column(t(lang, "col_channel"), style="bold white")
        table.add_column(t(lang, "col_username"), style="dim")
        table.add_column(t(lang, "col_flags"), width=18)

        shown = filtered[:40]
        for idx, ch in enumerate(shown, start=1):
            flags = []
            if ch.get("protected"):
                flags.append(t(lang, "flag_protected"))
            else:
                flags.append(t(lang, "flag_open"))
            if ch.get("can_post"):
                flags.append(t(lang, "flag_writable"))
            uname = f"@{ch['username']}" if ch.get("username") else str(ch["id"])
            table.add_row(
                str(idx),
                kind_label(lang, ch.get("kind", "")),
                ch["title"],
                uname,
                " ".join(flags),
            )

        console.print(table)
        if len(filtered) > 40:
            console.print(t(lang, "cli_showing_40", total=len(filtered)))

        choice = Prompt.ask(t(lang, "cli_pick_prompt")).strip()

        if choice == "0":
            return None
        if choice == "*":
            query = ""
            filtered = pool
            continue
        if choice.isdigit():
            num = int(choice)
            if 1 <= num <= len(shown):
                return shown[num - 1]
            notice = t(lang, "cli_invalid_num")
            continue

        query = choice.lower()
        matches = [
            ch
            for ch in pool
            if query in ch["title"].lower()
            or query in (ch.get("username") or "").lower()
            or query in str(ch["id"])
        ]
        if not matches:
            notice = t(lang, "cli_no_match", choice=choice)
            query = ""
            filtered = pool
        else:
            filtered = matches


async def action_add_worker(api: DaemonAPI, lang: str) -> None:
    with console.status(t(lang, "cli_loading_channels")):
        res = await api.request("GET", "/channels")

    if not res.get("ok"):
        console.print(f"{t(lang, 'cli_channels_err')} {res.get('error', t(lang, 'cli_unknown_err'))}")
        pause_enter(lang)
        return

    channels = res.get("channels") or []
    source = pick_channel(
        channels,
        lang=lang,
        title=t(lang, "cli_src_title"),
        subtitle=t(lang, "cli_src_sub"),
        step_header=t(lang, "cli_step1"),
        writable_only=False,
    )
    if not source:
        return

    target = pick_channel(
        channels,
        lang=lang,
        title=t(lang, "cli_dst_title"),
        subtitle=t(lang, "cli_dst_sub"),
        step_header=t(lang, "cli_step2"),
        context_line=t(lang, "cli_selected_src", title=source["title"]),
        writable_only=True,
        exclude_id=source["id"],
    )
    if not target:
        return

    console.clear()
    console.rule(t(lang, "cli_step3"))
    console.print(t(lang, "cli_modes_list"))
    mode_choice = Prompt.ask(t(lang, "cli_mode_prompt"), choices=["1", "2", "3"], default="1")
    mode = {"1": "both", "2": "live", "3": "history"}[mode_choice]
    keep_caption = Confirm.ask(t(lang, "cli_cap_ask"), default=True)
    strip_spoiler = Confirm.ask(t(lang, "cli_sp_ask"), default=True)
    catchup_missed = Confirm.ask(t(lang, "cli_catchup_ask"), default=True) if mode in ("both", "live") else False
    default_name = f"{source['title']} → {target['title']}"
    name = Prompt.ask(t(lang, "cli_worker_name_prompt"), default=default_name).strip() or default_name

    method_note = t(lang, "cli_method_protected") if source.get("protected") else t(lang, "cli_method_open")
    cu_val = (
        (t(lang, "val_on") if catchup_missed else t(lang, "val_off"))
        if mode in ("both", "live")
        else t(lang, "val_na")
    )
    console.print(
        Panel(
            t(
                lang,
                "cli_summary_panel",
                name=name,
                src=source["title"],
                src_id=source["id"],
                dst=target["title"],
                dst_id=target["id"],
                mode=mode_label(lang, mode),
                cap=t(lang, "val_will_keep") if keep_caption else t(lang, "val_will_remove"),
                sp=t(lang, "val_will_remove") if strip_spoiler else t(lang, "val_will_keep"),
                cu=cu_val,
                method=method_note,
            ),
            title=t(lang, "cli_summary_title"),
            border_style="green",
            box=box.ROUNDED,
        )
    )
    if not Confirm.ask(t(lang, "cli_create_confirm"), default=True):
        console.print(t(lang, "cli_cancelled"))
        pause_enter(lang)
        return

    with console.status(t(lang, "cli_creating_worker")):
        created = await api.request(
            "POST",
            "/workers",
            {
                "name": name,
                "source_id": source["id"],
                "source_title": source["title"],
                "source_username": source.get("username", ""),
                "source_protected": bool(source.get("protected", False)),
                "target_id": target["id"],
                "target_title": target["title"],
                "target_username": target.get("username", ""),
                "mode": mode,
                "keep_caption": keep_caption,
                "strip_spoiler": strip_spoiler,
                "catchup_missed": catchup_missed,
            },
        )
    if created.get("ok"):
        w = created["worker"]
        console.print(t(lang, "cli_worker_created", wid=w["id"]))
    else:
        console.print(f"{t(lang, 'cli_err_bold')} {created.get('error', t(lang, 'cli_worker_create_err'))}")
    pause_enter(lang)


def build_workers_table(workers: list[dict[str, Any]], lang: str) -> Table:
    table = Table(
        title=t(lang, "cli_workers_title"),
        box=box.ROUNDED,
        header_style="bold cyan",
        border_style="blue",
        expand=True,
    )
    table.add_column("ID", justify="right", style="bold yellow", width=4)
    table.add_column(t(lang, "col_worker"), style="bold white")
    table.add_column(t(lang, "col_route"))
    table.add_column(t(lang, "col_mode"), width=15)
    table.add_column(t(lang, "col_status"), width=22)
    table.add_column(t(lang, "col_copied"), justify="right", style="green", width=10)
    table.add_column(t(lang, "col_errors"), justify="right", style="red", width=6)

    for w in workers:
        rt = w.get("runtime") or {}
        phase = rt.get("phase", "idle")
        queued_count = int(rt.get("queued_count", 0))
        badge = cli_phase_badge(lang, phase)
        if phase == "copying":
            fname = (rt.get("current_file") or "")[:18]
            extra = f" · +{queued_count}" if queued_count > 0 else ""
            badge = f"{badge}\n[dim]{rt.get('progress_pct', 0)}% · {fname}{extra}[/dim]"
        elif phase == "queued":
            fname = (rt.get("current_file") or "")[:18]
            detail = t(lang, "cli_queued_count", count=queued_count) if queued_count > 0 else fname
            badge = f"{badge}\n[dim]{detail}[/dim]"
        elif w.get("last_error") and phase == "error":
            badge = f"{badge}\n[dim red]{w['last_error'][:26]}[/dim red]"

        lock = "🔒 " if w.get("source_protected") else ""
        route = f"{lock}{w['source_title']}\n[dim]↳ {w['target_title']}[/dim]"
        mode_lines = [mode_label(lang, w["mode"])]
        if w.get("mode") in ("both", "live"):
            mode_lines.append(t(lang, "tag_catchup_on" if w.get("catchup_missed") else "tag_catchup_off"))
        tags: list[str] = []
        if not w.get("keep_caption"):
            tags.append(t(lang, "tag_no_caption"))
        if w.get("strip_spoiler"):
            tags.append(t(lang, "tag_no_blur"))
        if tags:
            mode_lines.append(f"[dim]({', '.join(tags)})[/dim]")
        table.add_row(
            str(w["id"]),
            w["name"],
            route,
            "\n".join(mode_lines),
            badge,
            str(w.get("copied_count", 0)),
            str(w.get("failed_count", 0)),
        )
    return table


async def action_view_workers(api: DaemonAPI, lang: str) -> None:
    footer_markup = t(lang, "cli_workers_footer")

    async def fetch_workers() -> tuple[Any, list[dict[str, Any]], Any, bool]:
        res = await api.request("GET", "/workers")
        ws = res.get("workers") or []
        transferring = any(
            (w.get("runtime") or {}).get("phase") in ("copying", "queued", "catchup", "history", "starting")
            for w in ws
        )
        screen = Group(build_workers_table(ws, lang), Text.from_markup(footer_markup))
        return screen, ws, _workers_snapshot(ws), transferring

    while True:
        res = await api.request("GET", "/workers")
        workers = res.get("workers") or []
        if not workers:
            console.clear()
            console.print(Panel(t(lang, "cli_no_workers"), border_style="blue"))
            pause_enter(lang)
            return

        cmd_raw, workers = await live_prompt(
            fetch_workers,
            t(lang, "cli_action_markup"),
            fallback_prompt=t(lang, "cli_action_prompt"),
            default="",
            show_default=False,
            interval=LIVE_REFRESH_SEC,
            lang=lang,
        )
        cmd = cmd_raw.lower()
        if cmd == "":
            return
        if cmd == "r":
            continue
        if cmd == "p":
            wid = Prompt.ask(t(lang, "cli_toggle_prompt")).strip()
            if wid.isdigit():
                toggled = await api.request("POST", f"/workers/{wid}/toggle")
                if toggled.get("ok"):
                    state = t(lang, "cli_state_enabled") if toggled["worker"]["enabled"] else t(lang, "cli_state_paused")
                    console.print(t(lang, "cli_toggle_ok", wid=wid, state=state))
                else:
                    console.print(f"{t(lang, 'cli_err')} {toggled.get('error', t(lang, 'cli_op_failed'))}")
                await asyncio.sleep(0.8)
            continue
        if cmd in ("t", "c"):
            wid = Prompt.ask(t(lang, "cli_catchup_prompt")).strip()
            if wid.isdigit():
                toggled = await api.request("POST", f"/workers/{wid}/catchup")
                if toggled.get("ok"):
                    state = t(lang, "cli_catchup_on") if toggled["worker"].get("catchup_missed") else t(lang, "cli_catchup_off")
                    console.print(t(lang, "cli_catchup_ok", wid=wid, state=state))
                else:
                    console.print(f"{t(lang, 'cli_err')} {toggled.get('error', t(lang, 'cli_op_failed'))}")
                await asyncio.sleep(0.8)
            continue
        if cmd in ("a", "n"):
            wid = Prompt.ask(t(lang, "cli_rename_id_prompt")).strip()
            if wid.isdigit():
                target = next((w for w in workers if int(w["id"]) == int(wid)), None)
                if not target:
                    console.print(t(lang, "cli_worker_not_found"))
                    await asyncio.sleep(0.8)
                    continue
                console.print(t(lang, "cli_current_name", name=target["name"]))
                new_name = Prompt.ask(t(lang, "cli_new_name_prompt"), default="", show_default=False).strip()
                if not new_name:
                    continue
                renamed = await api.request("POST", f"/workers/{wid}/rename", {"name": new_name})
                if renamed.get("ok"):
                    console.print(t(lang, "cli_rename_ok", wid=wid, name=renamed["worker"]["name"]))
                else:
                    console.print(f"{t(lang, 'cli_err')} {renamed.get('error', t(lang, 'cli_op_failed'))}")
                await asyncio.sleep(0.8)
            continue
        if cmd == "l":
            wid = Prompt.ask(t(lang, "cli_logs_id_prompt")).strip()
            if wid.isdigit():
                await action_view_logs(api, lang, worker_id=int(wid))
            continue


async def action_delete_worker(api: DaemonAPI, lang: str) -> None:
    res = await api.request("GET", "/workers")
    workers = res.get("workers") or []
    if not workers:
        console.print(t(lang, "cli_no_delete_workers"))
        pause_enter(lang)
        return

    console.print(build_workers_table(workers, lang))
    wid = Prompt.ask(t(lang, "cli_delete_id_prompt"), default="0").strip()
    if wid == "0" or not wid.isdigit():
        return
    target = next((w for w in workers if int(w["id"]) == int(wid)), None)
    if not target:
        console.print(t(lang, "cli_worker_not_found"))
        pause_enter(lang)
        return

    if not Confirm.ask(
        t(lang, "cli_delete_confirm", wid=target["id"], name=target["name"]),
        default=False,
    ):
        return

    deleted = await api.request("DELETE", f"/workers/{wid}")
    if deleted.get("ok"):
        console.print(t(lang, "cli_delete_ok", wid=wid))
    else:
        console.print(f"{t(lang, 'cli_err')} {deleted.get('error', t(lang, 'cli_delete_err'))}")
    pause_enter(lang)


async def action_view_logs(api: DaemonAPI, lang: str, worker_id: int | None = None) -> None:
    while True:
        qs = f"?limit=45&worker_id={worker_id}" if worker_id is not None else "?limit=45"
        res = await api.request("GET", f"/logs{qs}")
        logs = res.get("logs") or []
        console.clear()
        title = t(lang, "cli_worker_logs_title", wid=worker_id) if worker_id is not None else t(lang, "cli_sys_logs_title")
        table = Table(title=title, box=box.SIMPLE_HEAVY, header_style="bold cyan", expand=True)
        table.add_column(t(lang, "col_time"), style="dim", width=19)
        table.add_column(t(lang, "col_level"), width=7)
        table.add_column(t(lang, "col_source"), width=7)
        table.add_column(t(lang, "col_message"))

        level_styles = {"INFO": "green", "WARN": "yellow", "ERROR": "bold red"}
        for row in logs:
            lvl = row.get("level", "INFO")
            style = level_styles.get(lvl, "white")
            src = f"W#{row['worker_id']}" if row.get("worker_id") is not None else "SYS"
            table.add_row(row.get("ts", ""), f"[{style}]{lvl}[/{style}]", src, row.get("message", ""))

        if not logs:
            console.print(Panel(t(lang, "cli_no_logs"), title=title, border_style="blue"))
        else:
            console.print(table)

        cmd = Prompt.ask(t(lang, "cli_logs_footer"), default="", show_default=False).strip().lower()
        if cmd != "r":
            return


async def action_account_settings(api: DaemonAPI, status: dict[str, Any], lang: str) -> None:
    acc = status.get("account") or {}
    console.print(
        Panel(
            t(
                lang,
                "cli_account_panel",
                api_id=status.get("api_id", "-"),
                name=acc.get("name", "-"),
                uname=acc.get("username") or "-",
                phone=acc.get("phone") or status.get("phone") or "-",
                auth=t(lang, "cli_auth_yes") if status.get("authorized") else t(lang, "cli_auth_no"),
            ),
            title=t(lang, "cli_account_title"),
            border_style="cyan",
            box=box.ROUNDED,
        )
    )
    if Confirm.ask(t(lang, "cli_reset_confirm"), default=False):
        await api.request("POST", "/setup/reset")
        console.print(t(lang, "cli_reset_done"))
        new_status = await api.request("GET", "/status")
        cur_lang = _set_lang(new_status.get("lang"))
        await run_setup_wizard(api, new_status, cur_lang)
    else:
        pause_enter(lang)


def print_safe_exit(lang: str | None = None) -> None:
    code = normalize_lang(lang or _current_lang)
    console.print()
    console.print(
        Panel(
            t(code, "cli_safe_exit_panel"),
            border_style="green",
            box=box.ROUNDED,
        )
    )


async def run_cli() -> None:
    if not SOCK_PATH.exists():
        lang = _read_saved_lang()
        console.print(
            Panel(
                t(lang, "cli_daemon_down"),
                border_style="red",
            )
        )
        sys.exit(1)

    async with DaemonAPI() as api:
        async def fetch_main_menu() -> tuple[Any, dict[str, Any], Any, bool]:
            st = await api.request("GET", "/status")
            cur_lang = _set_lang(st.get("lang"))
            transferring = bool(st.get("active_transfers")) or int(st.get("queued_count", 0)) > 0
            screen = Group(build_header_panel(st, lang=cur_lang), build_main_menu_panel(cur_lang))
            return screen, st, _status_snapshot(st), transferring

        while True:
            status = await api.request("GET", "/status")
            lang = _set_lang(status.get("lang"))

            if not status.get("authorized"):
                render_header(status, lang=lang)
                ok = await run_setup_wizard(api, status, lang)
                if not ok:
                    print_safe_exit(_current_lang)
                    return
                continue

            choice, status = await live_prompt(
                fetch_main_menu,
                t(lang, "cli_choice_markup"),
                fallback_prompt=t(lang, "cli_choice_label"),
                choices=["0", "1", "2", "3", "4", "5", "6", "7"],
                default="2",
                show_default=True,
                interval=LIVE_REFRESH_SEC,
                lang=lang,
            )
            lang = _set_lang(status.get("lang"))

            if choice == "1":
                await action_add_worker(api, lang)
            elif choice == "2":
                await action_view_workers(api, lang)
            elif choice == "3":
                await action_delete_worker(api, lang)
            elif choice == "4":
                await action_view_logs(api, lang)
            elif choice == "5":
                await action_account_settings(api, status, lang)
            elif choice == "6":
                await action_bot_settings(api, lang)
            elif choice == "7":
                new_lang = "en" if lang == "tr" else "tr"
                res = await api.request("POST", "/settings/language", {"lang": new_lang})
                if res.get("ok"):
                    _set_lang(res.get("lang", new_lang))
            elif choice == "0":
                print_safe_exit(lang)
                return


def main() -> None:
    try:
        asyncio.run(run_cli())
    except (KeyboardInterrupt, EOFError):
        print_safe_exit()


if __name__ == "__main__":
    main()
