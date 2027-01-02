<div align="center">

![Telegram Worker](https://img.shields.io/badge/TELEGRAM_WORKER-229ED9?style=for-the-badge&logo=telegram&logoColor=white)
![Platform](https://img.shields.io/badge/Linux-Docker_Compose-0078D7?style=for-the-badge&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/LICENSE-GPLv3-2EA043?style=for-the-badge&logo=github&logoColor=white)
![Tests](https://img.shields.io/badge/TESTS-11_PASSED-0EA5E9?style=for-the-badge&logo=python&logoColor=white)
![Python](https://img.shields.io/badge/PYTHON-3.12-F97316?style=for-the-badge&logo=python&logoColor=white)
![Version](https://img.shields.io/badge/VERSION-v0.5-F97316?style=for-the-badge&logo=rocket&logoColor=white)

<h3>Telegram Worker • Video archiving and live transfers for Telegram channels</h3>

<p>
  <a href="#features">Features</a> •
  <a href="#floodwait-protection--best-practices">FloodWait Protection</a> •
  <a href="#ui-gallery">UI Gallery</a> •
  <a href="#installation">Installation</a> •
  <a href="#shortcuts">Shortcuts</a> •
  <a href="#management-bot">Management Bot</a> •
  <a href="#faq">FAQ</a> •
  <a href="#upgrading">Upgrading</a> •
  <a href="https://github.com/alpperen09/telegram-worker/releases/download/v0.5/telegram-worker-v0.5.zip">Download</a>
</p>

<p>
  <a href="./README.md">Türkçe</a> &nbsp;|&nbsp; <strong>English</strong>
</p>

<br>

<img src="docs/screenshots/en/menu.svg" alt="Telegram Worker main menu" width="620">

</div>

---

## What is Telegram Worker?

**Telegram Worker** copies videos from selected channels to your own channel or **Saved Messages**. Each worker pairs a source with a destination. You can archive past lessons from one channel while following only new uploads from another.

The service runs in the background with Docker Compose. Transfers continue when you close SSH. Manage workers from the terminal or the optional Telegram bot.

**Sister project · [tgvdownloader](https://github.com/alpperen09/tgvdownloader/blob/main/README.en.md)** — Use this Chrome extension to select videos in Telegram Web, download them individually or in batches, or send them to your own channel.

> [!IMPORTANT]
> Only transfer content you have permission to access and share.

---

## UI Gallery

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/screenshots/en/progress.svg" alt="Transfer progress" width="100%">
      <br><strong>Live status</strong> — File name, size and progress
    </td>
    <td align="center" width="50%">
      <img src="docs/screenshots/en/workers.svg" alt="Worker table" width="100%">
      <br><strong>Worker management</strong> — Routes and counters
    </td>
  </tr>
</table>

_These previews use the actual terminal interface with sample data. Click an image to enlarge it._

---

## Features

| Transfer mode | Past videos | New videos |
| --- | :---: | :---: |
| **History + Live** | ✓ | ✓ |
| **Live only** | — | ✓ |
| **History only** | ✓ | — |

- **Transfer method** — Eligible videos are copied within Telegram. When streaming is necessary, the service moves 512 KiB chunks through RAM with zero temporary video files: 4×4 pipelined streaming for history archives, and **single-stream (1×1 sequential)** streaming for live and catch-up transfers to minimize `FloodWait` risk.
- **Global sequential multi-channel queue** — Even if multiple source channels post videos at the same time, transfers run strictly one at a time via a single global lock, with an unhurried 8–12s jittered cooldown between consecutive live videos.
- **Offline catch-up** — Configurable on both new and active `History + Live` / `Live only` workers. When a worker resumes or the server restarts, videos posted while offline are automatically detected, reported with their count via the management bot, and transferred sequentially in single-stream mode.
- **Captions and spoilers** — Choose whether to keep captions and remove spoiler blur for each worker.
- **History scans** — SQLite stores the scan position and copied message IDs per worker. A scan resumes from its saved position after a restart.
- **Live monitoring** — The table refreshes every two seconds during transfers and displays queued counts (`⏳ Queued`). The bot notifies you about errors, rate limits, offline catch-up counts, and completed scans.
- **Idle operation** — Workers wait on message queues. A bot request can remain open for up to 50 seconds and return as soon as a command arrives. After 15 quiet seconds following transfers, the service tries to release unused memory.

---

## FloodWait Protection & Best Practices

To minimize Telegram API rate limits (`FloodWaitError`), the daemon combines built-in pacing protections with practical operational guidelines.

### Built-in Protections

- **Single-stream (1×1) live transfers** — Parallel download/upload chunk workers are disabled for live-monitored channels and offline catch-up. Each 512 KiB chunk is downloaded and uploaded strictly one at a time with a **0.2s** gentle pause between parts; thumbnails are uploaded sequentially too.
- **Global serialization across channels** — Only **1 video** transfers across the entire daemon at any instant, even when two or more source channels receive videos simultaneously. Waiting workers appear as `⏳ Queued` and take turns fairly.
- **Jittered inter-video pacing** — Consecutive live videos wait a randomized **8–12s** cooldown between transfers. Isolated single videos start immediately when no recent transfer occurred.
- **Automatic FloodWait backoff & cooldown** — If Telegram returns `FloodWaitError`, the relay sleeps up to 600s, resumes from the exact part where it paused, and adds an extra **15s** cooldown across all workers after the transfer finishes.

You can tune all pacing values via `environment` in `docker-compose.yml`:

| Environment Variable | Default | Description |
| --- | :---: | --- |
| `TGWORKER_LIVE_DELAY_MIN` | `8.0` | Minimum delay between consecutive live videos (seconds) |
| `TGWORKER_LIVE_DELAY_MAX` | `12.0` | Maximum delay between consecutive live videos (seconds) |
| `TGWORKER_LIVE_CHUNK_DELAY` | `0.2` | Delay between 512 KiB parts in single-stream live mode (seconds) |
| `TGWORKER_HISTORY_DELAY` | `1.5` | Delay between videos during history archive scans (seconds) |
| `TGWORKER_FLOOD_COOLDOWN` | `15.0` | Extra global cooldown applied after a `FloodWait` warning (seconds) |

### Account & Server (AWS / VPS) Recommendations

- **Avoid running other tools on the same account** — Rate limits apply per Telegram account; running another script, userbot, or bulk downloader on the same phone number drains the shared quota.
- **Account age & Telegram Premium** — Newly created accounts hit `FloodWait` much faster. Aged accounts and **Telegram Premium** accounts have significantly higher upload/download and messaging limits.
- **Use relaxed pacing on cloud IPs (AWS EC2 / VPS)** — Fixed-interval bursts from datacenter IP blocks trigger rate limits more readily. For high-volume channels, raising `TGWORKER_LIVE_DELAY_MIN` / `MAX` to 12–20s adds extra headroom.
- **Avoid mixing heavy history archives with busy live bursts** — History mode uses faster 4×4 pipelined streaming; finishing large one-time archives before stacking many high-volume live channels keeps account quota healthy.
- **Do not duplicate workers to speed up catch-up** — Offline catch-up intentionally drains missed videos calmly one by one; adding duplicate workers on the same source only increases API pressure.

---

## Installation

Use a Linux host such as Ubuntu with Docker and Docker Compose. The same steps work on AWS EC2. The control interface uses a local Unix socket and requires no inbound application port.

### 1. Get the project

```bash
git clone https://github.com/alpperen09/telegram-worker.git tgworker
cd tgworker
chmod +x startcli.sh
./startcli.sh
```

<details>
<summary><strong>Alternative installation • Download ZIP</strong></summary>

```bash
curl -fL https://github.com/alpperen09/telegram-worker/releases/download/v0.5/telegram-worker-v0.5.zip -o telegram-worker.zip
unzip telegram-worker.zip
cd telegram-worker
chmod +x startcli.sh
./startcli.sh
```

</details>

### 2. Connect your Telegram account

1. Get your **API ID** and **API Hash** from [my.telegram.org](https://my.telegram.org).
2. Choose a language on first launch. Enter the API credentials and your phone number with its country code.
3. Enter the Telegram login code and your two-step verification password if enabled. You can skip bot setup for now.

### 3. Create your first worker

Select **[1] Add new worker**. Search for the source by name, then choose a destination where you can post. Confirm the transfer mode, caption and spoiler options. Press **[2]** to monitor progress.

---

## Shortcuts

| Main menu | Action |
| :---: | --- |
| **1** | Add a worker |
| **2** | View and manage workers |
| **3** | Delete a worker |
| **4** | View logs |
| **5** | Telegram account and API settings |
| **6** | Configure the management bot |
| **7** | Switch between Turkish and English |
| **0** | Exit and leave the service running |

**Worker screen** • **r** refresh • **p** pause or resume • **c** toggle offline catch-up • **a** rename • **l** view logs • **Enter** return to menu

## Management Bot

Create a bot with [@BotFather](https://t.me/BotFather). Send **/start** to your bot, save its token in menu **[6]** and send a test notification. Only the connected Telegram account can issue commands. To route notifications to a separate channel, grant the bot permission to post there.

| Command | Action |
| --- | --- |
| `/start` | Main panel |
| `/workers` | List and manage workers |
| `/add` | New worker wizard |
| `/logs` | Recent logs |
| `/status` | Account and transfer status |

---

## Upgrading

> [!WARNING]
> The `data/` directory contains your Telegram session, API credentials and any configured bot token. Keep backups private. Never run two services against the same directory.

For Git installations, check **[2]** for active transfers. Once transfers finish, stop the old service from your project directory.

```bash
docker compose stop -t 60 tgworker
docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' tgworker
```

Wait for `exited 0`. Back up the entire data directory before updating.

```bash
(umask 077 && sudo tar -C "$PWD" -czf - data > "$HOME/tgworker-$(date +%Y%m%d-%H%M%S).tar.gz") &&
git pull --ff-only &&
docker compose up -d --build
```

For ZIP installations, follow the same stop and backup steps. Extract the new archive separately. Update the application files while keeping the existing `data/` directory in place, then run `docker compose up -d --build`. In either case, open `./startcli.sh` to check the session, worker states and counters.

## FAQ

<details>
<summary><strong>Can I close SSH during a transfer?</strong></summary>

Yes. Press **[0]** to close the terminal interface. Use `docker compose ps` to check service status and `docker compose logs -f` to follow logs. Run `docker compose down` to stop the service completely.
</details>

<details>
<summary><strong>Why am I asked to log in again after an upgrade?</strong></summary>

Check your working directory before resetting the account. The Telegram session lives in `data/session.session`. Settings and transfer history live in `data/state.db`. Compose should mount this directory at `/app/data`.
</details>

<details>
<summary><strong>Should I delete a worker to stop it temporarily?</strong></summary>

Use **[2] → p** to pause. Deleting a worker also removes its copied message records. A new worker will have its own history.
</details>

---

## Changelog

<details open>
<summary><strong>Latest</strong> — FloodWait-safe live transfers and offline catch-up</summary>

- Single-stream (1×1 sequential) live transfers, 8–12s jittered inter-video pacing, and a single global lock serializing simultaneous source channels.
- Configurable **Offline Catch-Up** for `History + Live` and `Live only` workers with proactive management bot notifications reporting missed video counts on startup/resume.
- Toggle catch-up on new and active workers from CLI (`c`) and Telegram bot (`🔄 Enable/Disable Catch-Up`), plus 11 automated tests.
</details>

<details>
<summary><strong>v0.5</strong> — Idle resource usage and Docker</summary>

- Route messages by source and release unused memory after transfers.
- Lock the data directory against a second service and allow 60 seconds for shutdown.
- Exclude session files from Docker builds and add seven automated tests.
</details>

<details>
<summary><strong>v0.4 – v0.0</strong> — Previous versions</summary>

- **v0.4** — Turkish and English interfaces with saved language preferences.
- **v0.3** — Live renaming, spoiler controls and two-second screen refresh.
- **v0.2** — Parallel downloads and uploads with transfer speed logging.
- **v0.1** — Management bot and error notifications.
- **v0.0** — Initial release.
</details>

## Architecture, Tests and Contributions

```text
app/
├── daemon.py   # Telegram connection, workers and Unix socket
├── relay.py    # Video copying and in-memory transfers
├── config.py   # SQLite, settings and history
├── cli.py      # Terminal screens
├── bot.py      # Management bot and notifications
└── i18n.py     # Turkish and English strings
```

Tests use a temporary database and a fake Telegram client. No real session is required.

```bash
docker build -t tgworker-test:local .
docker run --rm --network none -v "$PWD/tests:/tests:ro" tgworker-test:local python -m unittest discover -s /tests -v
```

When [reporting an issue](https://github.com/alpperen09/telegram-worker/issues), include steps to reproduce it and relevant logs. Redact phone numbers, channel details, API credentials and bot tokens. Never share a session file.

### License

[GNU General Public License v3.0](./LICENSE)

---

<div align="center">
  <sub>Telegram Worker • Linux and Docker Compose • <a href="./README.md">Türkçe Belgeler</a></sub>
</div>
