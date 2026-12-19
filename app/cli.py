from __future__ import annotations

import asyncio
import sys
from typing import Any

import aiohttp
from rich import box
from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

from .config import SOCK_PATH

console = Console()

MODE_LABELS = {
    "both": "Geçmiş + Yeni",
    "live": "Sadece Yeni",
    "history": "Sadece Geçmiş",
}

PHASE_BADGES = {
    "starting": "[yellow]● Başlıyor[/yellow]",
    "history": "[cyan]● Geçmiş taranıyor[/cyan]",
    "live": "[green]● Canlı dinliyor[/green]",
    "copying": "[bold magenta]⬆ Aktarılıyor[/bold magenta]",
    "completed": "[blue]✓ Tamamlandı[/blue]",
    "paused": "[dim]⏸ Duraklatıldı[/dim]",
    "idle": "[dim]○ Bekliyor[/dim]",
    "error": "[bold red]✖ Hata[/bold red]",
}

KIND_LABELS = {
    "channel": "[cyan]Kanal[/cyan]",
    "supergroup": "[blue]Süper Grup[/blue]",
    "group": "[blue]Grup[/blue]",
    "saved": "[green]Kayıtlı[/green]",
}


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


def pause_enter(msg: str = "Devam etmek için Enter'a basın") -> None:
    Prompt.ask(f"[dim]{msg}[/dim]", default="", show_default=False)


def render_header(status: dict[str, Any]) -> None:
    console.clear()
    acc = status.get("account")
    if status.get("authorized") and acc:
        uname = f"@{acc['username']}" if acc.get("username") else acc.get("phone", "")
        account_line = f"[bold green]● Bağlı[/bold green]  [white]{acc['name']}[/white] [dim]({uname})[/dim]"
    else:
        account_line = "[bold yellow]○ Oturum açılmadı[/bold yellow]  [dim]İlk kurulum gerekiyor[/dim]"

    bot = status.get("bot") or {}
    if bot.get("running"):
        bot_badge = f"[bold green]● Aktif[/bold green] [dim](@{bot.get('username') or 'bot'})[/dim]"
    elif bot.get("enabled"):
        bot_badge = "[yellow]● Başlatılıyor[/yellow]"
    else:
        bot_badge = "[dim]○ Kapalı (opsiyonel)[/dim]"

    worker_line = (
        f"[cyan]Arka Plan Servisi:[/cyan] [bold green]Çalışıyor[/bold green]   "
        f"[cyan]Worker:[/cyan] [bold white]{status.get('enabled_count', 0)}[/bold white]"
        f"[dim] / {status.get('worker_count', 0)} aktif[/dim]   "
        f"[cyan]Bot:[/cyan] {bot_badge}"
    )

    body_lines = [
        "[bold cyan]TGWORKER[/bold cyan]  [dim]Telegram Sıfır-Disk Kanal Video Aktarım Aracı[/dim]",
        account_line,
        worker_line,
    ]

    transfers = status.get("active_transfers") or []
    if transfers:
        t = transfers[0]
        body_lines.append(
            f"[bold magenta]⬆ Aktif Aktarım:[/bold magenta] [white]W#{t['worker_id']}[/white] · "
            f"{t.get('current_file', '')} · [bold]{t.get('progress_pct', 0)}%[/bold] "
            f"[dim]({format_bytes(t.get('done_bytes', 0))} / {format_bytes(t.get('total_bytes', 0))})[/dim]"
        )

    console.print(
        Panel(
            "\n".join(body_lines),
            border_style="bright_blue",
            box=box.ROUNDED,
            padding=(1, 2),
        )
    )


async def run_setup_wizard(api: DaemonAPI, status: dict[str, Any]) -> bool:
    console.print(
        Panel(
            "[bold]İlk Kurulum — Telegram API Bilgileri[/bold]\n\n"
            "1. [cyan]https://my.telegram.org[/cyan] adresinden telefon numaranızla giriş yapın.\n"
            "2. [bold]API development tools[/bold] bölümünden [green]api_id[/green] ve [green]api_hash[/green] alın.\n"
            "3. Bilgiler yalnızca sunucunuzdaki [dim]data/state.db[/dim] ve [dim]data/session.session[/dim] içinde saklanır.",
            title="Kurulum",
            border_style="yellow",
            box=box.ROUNDED,
        )
    )

    default_api_id = str(status["api_id"]) if status.get("api_id") else ""
    default_phone = status.get("phone") or ""

    while True:
        api_id = Prompt.ask("[cyan]Telegram API ID[/cyan]", default=default_api_id or None).strip()
        if not api_id.isdigit() or int(api_id) <= 0:
            console.print("[red]API ID pozitif bir sayı olmalıdır.[/red]")
            continue

        api_hash = Prompt.ask("[cyan]Telegram API Hash[/cyan]").strip()
        if len(api_hash) < 16:
            console.print("[red]API Hash geçersiz görünüyor (en az 16 karakter).[/red]")
            continue

        phone = Prompt.ask("[cyan]Telefon Numarası (örn. +905551112233)[/cyan]", default=default_phone or None).strip()
        if not phone:
            console.print("[red]Telefon numarası boş olamaz.[/red]")
            continue

        with console.status("[cyan]Telegram'a bağlanılıyor ve doğrulama kodu isteniyor...[/cyan]"):
            res = await api.request("POST", "/setup/start", {"api_id": api_id, "api_hash": api_hash, "phone": phone})

        if not res.get("ok"):
            console.print(f"[bold red]Hata:[/bold red] {res.get('error', 'Bağlantı başarısız.')}")
            if not Confirm.ask("Tekrar denemek ister misiniz?", default=True):
                return False
            continue

        if res.get("already_authorized"):
            console.print("[bold green]✓ Mevcut Telegram oturumu doğrulandı![/bold green]")
            await asyncio.sleep(0.8)
            await maybe_setup_bot_onboarding(api)
            return True

        console.print("[green]✓ Doğrulama kodu Telegram uygulamanıza gönderildi.[/green]")
        for _ in range(3):
            code = Prompt.ask("[cyan]Telegram doğrulama kodu[/cyan]").strip()
            with console.status("[cyan]Kod doğrulanıyor...[/cyan]"):
                ver = await api.request("POST", "/setup/verify", {"code": code})
            if ver.get("ok"):
                console.print("[bold green]✓ Telegram hesabına başarıyla giriş yapıldı![/bold green]")
                await asyncio.sleep(0.8)
                await maybe_setup_bot_onboarding(api)
                return True
            if ver.get("need_password"):
                console.print("[yellow]Hesabınızda İki Adımlı Doğrulama (2FA) aktif.[/yellow]")
                for _ in range(3):
                    pwd = Prompt.ask("[cyan]2FA Şifresi[/cyan]", password=True)
                    with console.status("[cyan]2FA şifresi doğrulanıyor...[/cyan]"):
                        ver2 = await api.request("POST", "/setup/verify", {"password": pwd})
                    if ver2.get("ok"):
                        console.print("[bold green]✓ Telegram hesabına başarıyla giriş yapıldı![/bold green]")
                        await asyncio.sleep(0.8)
                        await maybe_setup_bot_onboarding(api)
                        return True
                    console.print(f"[red]Hata:[/red] {ver2.get('error', 'Şifre hatalı.')}")
                break
            console.print(f"[red]Hata:[/red] {ver.get('error', 'Kod doğrulanamadı.')}")

        if not Confirm.ask("Giriş işlemini baştan denemek ister misiniz?", default=True):
            return False


async def configure_bot_flow(api: DaemonAPI, *, ask_token: bool = True) -> None:
    console.print(
        Panel(
            "[bold]Telegram Yönetim Botu (Opsiyonel)[/bold]\n\n"
            "1. Telegram'da [cyan]@BotFather[/cyan] ile yeni bir bot oluşturun ([bold]/newbot[/bold]) ve token alın.\n"
            "2. Bot yalnızca [bold]kendi Telegram hesabınızın ID'sine[/bold] yanıt verir (başkaları erişemez).\n"
            "3. Hata ve aktarım bildirimleri doğrudan bot sohbetine veya isteğe bağlı bir bildirim kanalına gider.",
            title="Yönetim Botu Kurulumu",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )
    payload: dict[str, Any] = {}
    if ask_token:
        token = Prompt.ask("[cyan]Bot Token (@BotFather'dan alınan, iptal için boş bırakın)[/cyan]", default="").strip()
        if not token:
            console.print("[yellow]Bot kurulumu atlandı.[/yellow]")
            return
        payload["token"] = token

    notify_chat = Prompt.ask(
        "[cyan]Bildirim kanalı ID/@kanal (botla özel sohbet için boş bırakıp Enter'a basın)[/cyan]",
        default="",
    ).strip()
    payload["notify_chat_id"] = notify_chat

    with console.status("[cyan]Bot doğrulanıyor ve başlatılıyor...[/cyan]"):
        res = await api.request("POST", "/bot/configure", payload)

    if not res.get("ok"):
        console.print(f"[bold red]Hata:[/bold red] {res.get('error', 'Bot ayarlanamadı.')}")
        pause_enter()
        return

    bot = res.get("bot") or {}
    uname = bot.get("username") or "bot"
    target_desc = bot.get("notify_chat_id") or f"Özel sohbet (Admin ID: {bot.get('admin_id')})"
    console.print(
        Panel(
            f"[bold green]✓ Yönetim botu aktif edildi: @{uname}[/bold green]\n"
            f"[bold]Bildirim hedefi:[/bold] {target_desc}\n\n"
            f"[yellow]Önemli:[/yellow] Telegram'da [bold cyan]@{uname}[/bold cyan] botunu açıp [bold]/start[/bold] tuşuna basın"
            + (" (ayrı bildirim kanalı girdiyseniz botu o kanala yönetici ekleyin)." if bot.get("notify_chat_id") else "."),
            border_style="green",
            box=box.ROUNDED,
        )
    )
    if Confirm.ask("[cyan]Şimdi test bildirimi gönderilsin mi?[/cyan]", default=True):
        with console.status("[cyan]Test bildirimi gönderiliyor...[/cyan]"):
            test_res = await api.request("POST", "/bot/test")
        if test_res.get("ok"):
            console.print("[bold green]✓ Test bildirimi gönderildi! Telegram'ınızı kontrol edin.[/bold green]")
        else:
            console.print(f"[bold yellow]Test bildirimi gönderilemedi:[/bold yellow] {test_res.get('error', '')}")
    pause_enter()


async def maybe_setup_bot_onboarding(api: DaemonAPI) -> None:
    bot_res = await api.request("GET", "/bot")
    if (bot_res.get("bot") or {}).get("enabled"):
        return
    if Confirm.ask(
        "[cyan]Telefondan yönetim ve hata bildirimleri için Telegram Yönetim Botu eklemek ister misiniz? (Opsiyonel)[/cyan]",
        default=False,
    ):
        await configure_bot_flow(api, ask_token=True)


async def action_bot_settings(api: DaemonAPI) -> None:
    while True:
        res = await api.request("GET", "/bot")
        bot = res.get("bot") or {}
        console.clear()
        status_str = (
            f"[bold green]● Aktif (@{bot.get('username') or 'bot'})[/bold green]"
            if bot.get("running")
            else ("[yellow]● Yapılandırıldı (başlatılıyor)[/yellow]" if bot.get("enabled") else "[dim]○ Kapalı[/dim]")
        )
        notify_str = bot.get("notify_chat_id") or f"Bot özel sohbeti (ID: {bot.get('admin_id') or '-'})"
        console.print(
            Panel(
                f"[bold]Durum:[/bold] {status_str}\n"
                f"[bold]Bot Token:[/bold] {bot.get('token_masked') or '-'}\n"
                f"[bold]Yetkili Admin ID:[/bold] {bot.get('admin_id') or '-'}\n"
                f"[bold]Bildirim Hedefi:[/bold] {notify_str}",
                title="Telegram Yönetim Botu Ayarları",
                border_style="cyan",
                box=box.ROUNDED,
            )
        )
        menu = Text()
        menu.append("  [1] ", style="bold yellow")
        menu.append("Bot Token ekle / değiştir\n", style="bold white")
        if bot.get("enabled"):
            menu.append("  [2] ", style="bold yellow")
            menu.append("Bildirim kanalını değiştir (DM veya kanal ID)\n", style="bold white")
            menu.append("  [3] ", style="bold yellow")
            menu.append("Test bildirimi gönder\n", style="bold white")
            menu.append("  [4] ", style="bold red")
            menu.append("Yönetim botunu kapat ve kaldır\n", style="red")
        menu.append("  [0] ", style="bold green")
        menu.append("Ana menüye dön", style="green")
        console.print(Panel(menu, border_style="blue", box=box.ROUNDED))

        valid = ["0", "1", "2", "3", "4"] if bot.get("enabled") else ["0", "1"]
        choice = Prompt.ask("[cyan]Seçiminiz[/cyan]", choices=valid, default="0")
        if choice == "0":
            return
        if choice == "1":
            await configure_bot_flow(api, ask_token=True)
        elif choice == "2":
            await configure_bot_flow(api, ask_token=False)
        elif choice == "3":
            with console.status("[cyan]Test bildirimi gönderiliyor...[/cyan]"):
                test_res = await api.request("POST", "/bot/test")
            if test_res.get("ok"):
                console.print("[bold green]✓ Test bildirimi başarıyla gönderildi![/bold green]")
            else:
                console.print(f"[bold red]Hata:[/bold red] {test_res.get('error', 'Gönderilemedi.')}")
            pause_enter()
        elif choice == "4":
            if Confirm.ask("[bold red]Yönetim botu kapatılıp token silinsin mi?[/bold red]", default=False):
                await api.request("POST", "/bot/disable")
                console.print("[yellow]Yönetim botu kapatıldı.[/yellow]")
                await asyncio.sleep(0.8)


def pick_channel(
    channels: list[dict[str, Any]],
    *,
    title: str,
    subtitle: str,
    writable_only: bool = False,
    exclude_id: int | None = None,
) -> dict[str, Any] | None:
    pool = [
        ch
        for ch in channels
        if (not writable_only or ch.get("can_post")) and (exclude_id is None or ch["id"] != exclude_id)
    ]
    if not pool:
        console.print("[bold red]Uygun kanal bulunamadı.[/bold red]")
        pause_enter()
        return None

    filtered = pool
    query = ""
    while True:
        table = Table(
            title=f"{title}" + (f" [dim](filtre: '{query}')[/dim]" if query else ""),
            caption=subtitle,
            box=box.ROUNDED,
            header_style="bold cyan",
            border_style="blue",
            expand=True,
        )
        table.add_column("#", justify="right", style="bold yellow", width=4)
        table.add_column("Tür", width=11)
        table.add_column("Kanal / Sohbet Adı", style="bold white")
        table.add_column("Kullanıcı Adı", style="dim")
        table.add_column("Özellik", width=18)

        shown = filtered[:40]
        for idx, ch in enumerate(shown, start=1):
            flags = []
            if ch.get("protected"):
                flags.append("[yellow]🔒 Korumalı[/yellow]")
            else:
                flags.append("[green]Açık[/green]")
            if ch.get("can_post"):
                flags.append("[cyan]✎ Yazılabilir[/cyan]")
            uname = f"@{ch['username']}" if ch.get("username") else str(ch["id"])
            table.add_row(
                str(idx),
                KIND_LABELS.get(ch.get("kind", ""), ch.get("kind", "")),
                ch["title"],
                uname,
                " ".join(flags),
            )

        console.print(table)
        if len(filtered) > 40:
            console.print(f"[dim]İlk 40 kayıt gösteriliyor (toplam {len(filtered)}). Aramak için metin yazın.[/dim]")

        choice = Prompt.ask(
            "[cyan]Numara seçin, arama metni yazın, [bold]*[/bold] ile filtreyi temizleyin veya [bold]0[/bold] iptal[/cyan]"
        ).strip()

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
            console.print("[red]Geçersiz numara.[/red]")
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
            console.print(f"[yellow]'{choice}' için eşleşen kanal bulunamadı.[/yellow]")
            query = ""
            filtered = pool
        else:
            filtered = matches


async def action_add_worker(api: DaemonAPI) -> None:
    with console.status("[cyan]Telegram hesabındaki kanallar yükleniyor...[/cyan]"):
        res = await api.request("GET", "/channels")

    if not res.get("ok"):
        console.print(f"[bold red]Kanallar alınamadı:[/bold red] {res.get('error', 'Bilinmeyen hata')}")
        pause_enter()
        return

    channels = res.get("channels") or []
    console.rule("[bold cyan]Adım 1/3 · Kaynak Kanal Seçimi[/bold cyan]")
    source = pick_channel(
        channels,
        title="Kaynak Kanallar (Videoların Alınacağı Kanal)",
        subtitle="Korumalı kanallardaki videolar sıfır-disk RAM akışıyla aktarılır.",
        writable_only=False,
    )
    if not source:
        return

    console.rule("[bold cyan]Adım 2/3 · Hedef Kanal Seçimi[/bold cyan]")
    target = pick_channel(
        channels,
        title="Hedef Kanallar (Videoların Kopyalanacağı Kanal)",
        subtitle="Yalnızca gönderim yetkiniz olan kanallar ve Kayıtlı Mesajlar listelenir.",
        writable_only=True,
        exclude_id=source["id"],
    )
    if not target:
        return

    console.rule("[bold cyan]Adım 3/3 · Worker Seçenekleri[/bold cyan]")
    console.print(
        "  [bold yellow]1[/bold yellow] · Geçmiş videolar + yeni gelenler [dim](önerilen)[/dim]\n"
        "  [bold yellow]2[/bold yellow] · Sadece yeni gelen videolar [dim](canlı takip)[/dim]\n"
        "  [bold yellow]3[/bold yellow] · Sadece geçmiş videolar [dim](tek seferlik arşiv)[/dim]"
    )
    mode_choice = Prompt.ask("[cyan]Kopyalama modu[/cyan]", choices=["1", "2", "3"], default="1")
    mode = {"1": "both", "2": "live", "3": "history"}[mode_choice]
    keep_caption = Confirm.ask("[cyan]Orijinal video açıklaması (caption) korunsun mu?[/cyan]", default=True)
    default_name = f"{source['title']} → {target['title']}"
    name = Prompt.ask("[cyan]Worker adı[/cyan]", default=default_name).strip() or default_name

    method_note = (
        "Sıfır-disk MTProto RAM akışı (korumalı kanal)"
        if source.get("protected")
        else "Sunucu-içi anında kopyalama (korumasız) / sıfır-disk yedek"
    )
    console.print(
        Panel(
            f"[bold]Worker Adı:[/bold] {name}\n"
            f"[bold]Kaynak Kanal:[/bold] {source['title']} [dim]({source['id']})[/dim]\n"
            f"[bold]Hedef Kanal:[/bold] {target['title']} [dim]({target['id']})[/dim]\n"
            f"[bold]Mod:[/bold] {MODE_LABELS[mode]}\n"
            f"[bold]Açıklama (Caption):[/bold] {'Korunacak' if keep_caption else 'Kaldırılacak'}\n"
            f"[bold]Aktarım Yöntemi:[/bold] [cyan]{method_note}[/cyan]",
            title="Özet Onay",
            border_style="green",
            box=box.ROUNDED,
        )
    )
    if not Confirm.ask("[bold green]Bu worker oluşturulsun ve hemen başlatılsın mı?[/bold green]", default=True):
        console.print("[yellow]İptal edildi.[/yellow]")
        pause_enter()
        return

    with console.status("[cyan]Worker oluşturuluyor...[/cyan]"):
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
            },
        )
    if created.get("ok"):
        w = created["worker"]
        console.print(f"[bold green]✓ Worker #{w['id']} oluşturuldu ve arka planda çalışmaya başladı![/bold green]")
    else:
        console.print(f"[bold red]Hata:[/bold red] {created.get('error', 'Worker oluşturulamadı.')}")
    pause_enter()


def build_workers_table(workers: list[dict[str, Any]]) -> Table:
    table = Table(
        title="Kayıtlı Workerlar",
        box=box.ROUNDED,
        header_style="bold cyan",
        border_style="blue",
        expand=True,
    )
    table.add_column("ID", justify="right", style="bold yellow", width=4)
    table.add_column("Worker", style="bold white")
    table.add_column("Kaynak → Hedef")
    table.add_column("Mod", width=13)
    table.add_column("Durum / İlerleme", width=22)
    table.add_column("Aktarılan", justify="right", style="green", width=10)
    table.add_column("Hata", justify="right", style="red", width=6)

    for w in workers:
        rt = w.get("runtime") or {}
        phase = rt.get("phase", "idle")
        badge = PHASE_BADGES.get(phase, phase)
        if phase == "copying":
            fname = (rt.get("current_file") or "")[:18]
            badge = f"{badge}\n[dim]{rt.get('progress_pct', 0)}% · {fname}[/dim]"
        elif w.get("last_error") and phase == "error":
            badge = f"{badge}\n[dim red]{w['last_error'][:26]}[/dim red]"

        lock = "🔒 " if w.get("source_protected") else ""
        route = f"{lock}{w['source_title']}\n[dim]↳ {w['target_title']}[/dim]"
        cap = "" if w.get("keep_caption") else "\n[dim](açıklamasız)[/dim]"
        table.add_row(
            str(w["id"]),
            w["name"],
            route,
            MODE_LABELS.get(w["mode"], w["mode"]) + cap,
            badge,
            str(w.get("copied_count", 0)),
            str(w.get("failed_count", 0)),
        )
    return table


async def action_view_workers(api: DaemonAPI) -> None:
    while True:
        res = await api.request("GET", "/workers")
        workers = res.get("workers") or []
        console.clear()
        if not workers:
            console.print(Panel("[dim]Henüz kayıtlı worker yok. Ana menüden yeni worker ekleyebilirsiniz.[/dim]", border_style="blue"))
            pause_enter()
            return

        console.print(build_workers_table(workers))
        console.print(
            "[dim]Seçenekler:[/dim]  "
            "[bold yellow]r[/bold yellow] Yenile   "
            "[bold yellow]p[/bold yellow] Duraklat/Devam   "
            "[bold yellow]l[/bold yellow] Worker logları   "
            "[bold yellow]Enter[/bold yellow] Ana menü"
        )
        cmd = Prompt.ask("[cyan]İşlem[/cyan]", default="", show_default=False).strip().lower()
        if cmd == "":
            return
        if cmd == "r":
            continue
        if cmd == "p":
            wid = Prompt.ask("[cyan]Duraklatılacak/devam ettirilecek Worker ID[/cyan]").strip()
            if wid.isdigit():
                toggled = await api.request("POST", f"/workers/{wid}/toggle")
                if toggled.get("ok"):
                    state = "aktif edildi" if toggled["worker"]["enabled"] else "duraklatıldı"
                    console.print(f"[green]✓ Worker #{wid} {state}.[/green]")
                else:
                    console.print(f"[red]Hata:[/red] {toggled.get('error', 'İşlem başarısız.')}")
                await asyncio.sleep(0.8)
            continue
        if cmd == "l":
            wid = Prompt.ask("[cyan]Logları görüntülenecek Worker ID[/cyan]").strip()
            if wid.isdigit():
                await action_view_logs(api, worker_id=int(wid))
            continue


async def action_delete_worker(api: DaemonAPI) -> None:
    res = await api.request("GET", "/workers")
    workers = res.get("workers") or []
    if not workers:
        console.print("[yellow]Silinecek worker bulunmuyor.[/yellow]")
        pause_enter()
        return

    console.print(build_workers_table(workers))
    wid = Prompt.ask("[cyan]Silinecek Worker ID (iptal için 0)[/cyan]", default="0").strip()
    if wid == "0" or not wid.isdigit():
        return
    target = next((w for w in workers if int(w["id"]) == int(wid)), None)
    if not target:
        console.print("[red]Bu ID ile worker bulunamadı.[/red]")
        pause_enter()
        return

    if not Confirm.ask(
        f"[bold red]Worker #{target['id']} ({target['name']}) kalıcı olarak silinsin mi?[/bold red]",
        default=False,
    ):
        return

    deleted = await api.request("DELETE", f"/workers/{wid}")
    if deleted.get("ok"):
        console.print(f"[bold green]✓ Worker #{wid} durduruldu ve silindi.[/bold green]")
    else:
        console.print(f"[red]Hata:[/red] {deleted.get('error', 'Silinemedi.')}")
    pause_enter()


async def action_view_logs(api: DaemonAPI, worker_id: int | None = None) -> None:
    while True:
        qs = f"?limit=45&worker_id={worker_id}" if worker_id is not None else "?limit=45"
        res = await api.request("GET", f"/logs{qs}")
        logs = res.get("logs") or []
        console.clear()
        title = f"Worker #{worker_id} Logları" if worker_id is not None else "Sistem Logları (Son 45)"
        table = Table(title=title, box=box.SIMPLE_HEAVY, header_style="bold cyan", expand=True)
        table.add_column("Zaman (UTC)", style="dim", width=19)
        table.add_column("Seviye", width=7)
        table.add_column("Kaynak", width=7)
        table.add_column("Mesaj")

        level_styles = {"INFO": "green", "WARN": "yellow", "ERROR": "bold red"}
        for row in logs:
            lvl = row.get("level", "INFO")
            style = level_styles.get(lvl, "white")
            src = f"W#{row['worker_id']}" if row.get("worker_id") is not None else "SYS"
            table.add_row(row.get("ts", ""), f"[{style}]{lvl}[/{style}]", src, row.get("message", ""))

        if not logs:
            console.print(Panel("[dim]Henüz log kaydı yok.[/dim]", title=title, border_style="blue"))
        else:
            console.print(table)

        cmd = Prompt.ask("[dim][r] Yenile · [Enter] Geri[/dim]", default="", show_default=False).strip().lower()
        if cmd != "r":
            return


async def action_account_settings(api: DaemonAPI, status: dict[str, Any]) -> None:
    acc = status.get("account") or {}
    console.print(
        Panel(
            f"[bold]API ID:[/bold] {status.get('api_id', '-')}\n"
            f"[bold]Hesap:[/bold] {acc.get('name', '-')} "
            f"(@{acc.get('username') or '-'})\n"
            f"[bold]Telefon:[/bold] {acc.get('phone') or status.get('phone') or '-'}\n"
            f"[bold]Durum:[/bold] {'Yetkilendirilmiş' if status.get('authorized') else 'Bağlı değil'}",
            title="Telegram Hesap & API Ayarları",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )
    if Confirm.ask("[yellow]Telegram oturumunu ve API bilgilerini sıfırlayıp yeniden giriş yapmak ister misiniz?[/yellow]", default=False):
        await api.request("POST", "/setup/reset")
        console.print("[yellow]Ayarlar sıfırlandı. Yeniden kurulum başlatılıyor...[/yellow]")
        new_status = await api.request("GET", "/status")
        await run_setup_wizard(api, new_status)
    else:
        pause_enter()


def print_safe_exit() -> None:
    console.print()
    console.print(
        Panel(
            "[bold green]✓ Güvenli çıkış yapıldı.[/bold green]\n"
            "Docker Compose [bold cyan]tgworker[/bold cyan] servisi ve tüm aktif workerlar "
            "[bold]arka planda çalışmaya devam ediyor[/bold].\n\n"
            "[dim]Yönetim ekranını tekrar açmak için:[/dim] [bold white]./startcli.sh[/bold white]\n"
            "[dim]Canlı konteyner logları için:[/dim]       [bold white]docker compose logs -f[/bold white]",
            border_style="green",
            box=box.ROUNDED,
        )
    )


async def run_cli() -> None:
    if not SOCK_PATH.exists():
        console.print(
            Panel(
                "[bold red]Arka plan servisi (tgworker) çalışmıyor![/bold red]\n"
                "Lütfen önce [bold white]./startcli.sh[/bold white] veya [bold white]docker compose up -d[/bold white] çalıştırın.",
                border_style="red",
            )
        )
        sys.exit(1)

    async with DaemonAPI() as api:
        while True:
            status = await api.request("GET", "/status")
            render_header(status)

            if not status.get("authorized"):
                ok = await run_setup_wizard(api, status)
                if not ok:
                    print_safe_exit()
                    return
                continue

            menu = Text()
            menu.append("  [1] ", style="bold yellow")
            menu.append("Yeni worker ekle\n", style="bold white")
            menu.append("  [2] ", style="bold yellow")
            menu.append("Workerları görüntüle & yönet\n", style="bold white")
            menu.append("  [3] ", style="bold yellow")
            menu.append("Worker sil\n", style="bold white")
            menu.append("  [4] ", style="bold yellow")
            menu.append("Logları görüntüle\n", style="bold white")
            menu.append("  [5] ", style="bold yellow")
            menu.append("Telegram hesap / API ayarları\n", style="bold white")
            menu.append("  [6] ", style="bold yellow")
            menu.append("Telegram yönetim botu ayarları\n", style="bold white")
            menu.append("  [0] ", style="bold green")
            menu.append("Güvenli çıkış (arka planda çalışmaya devam et)", style="green")

            console.print(Panel(menu, title="Ana Menü", border_style="cyan", box=box.ROUNDED, padding=(1, 1)))
            choice = Prompt.ask("[bold cyan]Seçiminiz[/bold cyan]", choices=["0", "1", "2", "3", "4", "5", "6"], default="2")

            if choice == "1":
                await action_add_worker(api)
            elif choice == "2":
                await action_view_workers(api)
            elif choice == "3":
                await action_delete_worker(api)
            elif choice == "4":
                await action_view_logs(api)
            elif choice == "5":
                await action_account_settings(api, status)
            elif choice == "6":
                await action_bot_settings(api)
            elif choice == "0":
                print_safe_exit()
                return


def main() -> None:
    try:
        asyncio.run(run_cli())
    except (KeyboardInterrupt, EOFError):
        print_safe_exit()


if __name__ == "__main__":
    main()
