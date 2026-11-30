# DebridBot

**Async** Telegram bot for multi-debrid services: send it a hoster link, a magnet or a `.torrent` file and choose between getting the **direct link** or having the bot **upload the file** to Telegram.

## Features

- ⚡ Fully asynchronous (kurigram/pyrogram + aiohttp).
- 🧩 Multi-service: **Real-Debrid**, **AllDebrid**, **TorBox**, **Premiumize**, **Debrid-Link**, **Mega-Debrid**, **Deepbrid** and **High-Way** (use one or several, switch with `/service`).
- 🔗 **Option 1 — Link**: unlocks the link and gives you the premium direct download.
- 📤 **File** (yt-dlp media only): downloads on the server and uploads to Telegram with a progress bar (2 GB limit). It is not offered for debrid links: a bot can't write to your disk, and the 🔗 Link already makes your own browser download straight from the service. `/wget` and 💧 DripFiles transfers show a **🚫 Cancel** button while they run (partial files are deleted).
- 🧲 **Torrents**: accepts magnets and `.torrent` files, shows live progress and offers each file with the same two options when finished.
- 🎯 **Smart file selection**: when a finished torrent has several files, the bot finds the main content (movie video, TV episodes, installer/ISO/archive sets, music) and ignores samples, NFO/TXT, images, subtitles and extras. One clear main file goes straight to its Link / File / DripFiles buttons; several main files are listed on their own; if it is unsure, you get the full list with a ⭐ suggestion. "Show all files" is always one tap away. Nothing is deleted: debrid services download the whole torrent, this only chooses which links to offer.
- 📊 **Download queue** (`/queue` and the Mini App's Queue tab): active, queued, failed and completed torrents straight from your debrid, with progress, speed and ETA (live-refreshing), cancel (removes it from the service, with confirmation), retry (restart, or re-add the magnet if the service can't restart it), and "Clear completed" (only hides them from the queue). Adding a magnet that is already in your account reuses it instead of adding a duplicate, and search results already in your account are marked 📥.
- 📚 **My Library** (`/library [words]` and the Mini App's Library tab): everything in your debrid account, live from the service (no local copy). Search by words, filter by category (Movies, TV Shows, Games, Anime, Software, Other), sort by newest / oldest / name / size, see size, date, status and file count, and spot duplicate entries (♊, the same title/year or episode in several releases). Opening an item uses the existing file picker and link generation (Link / File / DripFiles); in the Mini App "Open" sends that to the chat, so download links never pass through the web page.
- 🧭 **Main menu and settings**: `/menu` (also under `/start`) with Search, Downloads, My Library, Queue and Settings, a 🏠 Menu button on every view, and `/settings`: preferred resolution, quality and codec, max size, cached-only, default sort, recommendations on/off and push notifications when a download finishes or fails. Stored in `data/state.json`.
- 🛰 **Indexer health** (admins only: `/indexers`, the menu's 📡 Indexers button and Settings): Prowlarr's indexer count, active/failing/disabled, average response time, failure rate, plus what this bot saw in real searches (last result per indexer, last success/error per source). Only names and numbers are shown, never URLs or keys.
- 🎞 **TMDB (optional, `TMDB_API_KEY`)**: recognises the movie/show behind a search, shows its poster and synopsis (up to four "About" buttons, one per matching title, so you can pick the right one, and poster thumbnails in the Mini App), lists seasons with how many episodes you already have in your debrid library, lets you search a whole season or a single episode, and labels season packs and episodes in results. Without a key none of this appears and nothing else changes.
- 🛠 **Torrent manager** (`/torrents`): browse your torrents, check progress, get links, restart (AllDebrid, Premiumize) or delete them with inline buttons.
- 🔍 **Torrent search** (`/search query`): searches several torrent sources at once (Knaben meta-search, The Pirate Bay; optionally Nyaa, YTS, a native Prowlarr instance and any Torznab/Jackett endpoint), merges duplicates, sorts by seeders and lets you add a result to your active debrid with one tap — then it works like any other torrent. Configure with `SEARCH_SOURCES`, mirrors (`APIBAY_URL`, `NYAA_URL`, `YTS_URL`) `PROWLARR_URL`/`PROWLARR_API_KEY` and `TORZNAB_URL`/`TORZNAB_API_KEY`. With TorBox as the active service, results already cached are marked ⚡. Releases are parsed (resolution, source, codec, HDR, audio) and scored; the best one gets a ⭐ Recommended badge with a short reason (weights configurable via `SCORE_WEIGHTS`). Choose a category (Movies, TV Shows, Games, Anime, Software, Other) with `/search`, switch it or the sort order (Recommended, Cached first, Quality, Seeders, Smallest, Largest) from the result buttons; recent searches are kept in `data/state.json`. Optional **Mini App**: with `WEBAPP_TUNNEL=true` (Cloudflare quick tunnel) or `WEBAPP_URL`, `/search` shows an "Open Results" button that opens a mobile web view with category, quality, format and size filters, a ⚡ Cached-only checkbox and sorting (Group versions defaults to the `/settings` toggle, off by default). Each result shows its file types (🗂 MKV, ISO, ZIP…): the real ones for torrents TorBox has cached, otherwise guessed from the title when it names one; the chat list stays available via "Show in chat". Searches go through `DEBRID_PROXY` if set, which helps when your ISP blocks torrent sites.
- 📋 **controlc.com pastes**: extracts the links from the paste (prioritizes the hosts in `PASTE_HOST_PRIORITY` in `controlc.py`) and unlocks them all.
- 🔐 **filecrypt.cc folders**: extracts links via CNL2 (Click'n'Load, same idea as JDownloader). Password: send it after the URL. Captcha folders open **Chrome with uBlock Origin** (+ a small popup guard) so ads don't kick you out of the container.
- ⬇️ **`/wget URL [name]`**: plain download, wget style — skips debrid, yt-dlp and the "does this look like a file?" heuristics, so it also grabs HTML pages or anything the server returns, then uploads it to Telegram (2 GB limit). Optional second argument renames the file (`wget -O`).
- 🪞 Mirror rewriting (e.g. `turb.to` → `turbobit.net`) — edit `MIRRORS` in `main.py`.
- 👥 **Multi-user** (one shared debrid account, per-user data): the bot is private. Unknown users see a **Request access** button; admins get the request with Approve/Reject buttons (no duplicate requests; a rejected user can ask again after 24 h). `ADMIN_USER_IDS` sets admins; `ALLOWED_USER_IDS` still works as an always-authorized list (if `ADMIN_USER_IDS` is empty its first id is the admin; people who used the bot before this feature are imported as users, and the first one becomes admin if none is configured). **Note:** an empty `ALLOWED_USER_IDS` no longer means "anyone may use the bot".
  - Admin commands: `/users`, `/adduser ID`, `/removeuser ID`, `/userinfo ID` (limits, usage, recent searches/downloads), `/stats`, `/downloads [ID]` (every user's downloads, with cancel), `/setlimit ID active|daily|size|search VALUE`. Users get `/usage`.
  - **Ownership is enforced by the bot, not by TorBox** (TorBox has no users): every torrent added through the bot is recorded with the Telegram user who added it (`data/debridbot.db`, SQLite, standard library). Users only see/open/delete their own torrents in `/torrents`, `/queue`, `/library`, the Mini App and every button; other ids look like "Torrent not found". Two users adding the same infohash share one torrent; it is deleted from TorBox only when the last owner removes it. Admins see everything (with owner labels) and can cancel anything. Torrents that were in the account before this feature are assigned to the first admin.
  - Limits (admins are exempt, `0` = unlimited): `USER_MAX_ACTIVE_DOWNLOADS`, `USER_DAILY_DOWNLOADS` (rolling 24 h), `USER_MAX_SIZE_GB`, `USER_SEARCHES_PER_MINUTE` are the defaults (all `0` = unlimited out of the box); `/setlimit` overrides them per user. The size limit is checked up front when the indexer reports a size, otherwise as soon as TorBox knows it (the torrent is then removed); torrents that already completed are never removed retroactively.
  - The Mini App takes the user only from the signed Telegram `initData` (never from the page), uses the same access check, and goes through the same ownership layer.
- 🧦 Optional proxy for debrid traffic only (`DEBRID_PROXY`): SOCKS5/SOCKS4/HTTP. Useful on VPSes whose datacenter IPs are blocked by AllDebrid & co. — API calls **and** file downloads go through the proxy, Telegram stays direct.
- 🎯 Per-hoster routing (`HOST_RULES`): pin a hoster to a specific service, e.g. `rapidgator:torbox` unlocks every rapidgator link with TorBox regardless of the active service.
- 🛟 Automatic failover (`FAILOVER`, on by default): if the chosen service can't unlock a link, the bot silently tries your other configured services and answers with the first one that works.
- 🔁 Optional link relay (`LINK_PROXY`): instead of a raw debrid or yt-dlp CDN URL you get a URL served by the bot itself (`http://bot_ip:8845/dl/…`). The bot streams the file and resolves yt-dlp's expiring URL when the download starts. The debrid only ever sees one IP (the server's), which avoids "downloads from multiple IPs" bans when the bot runs on a VPS. Supports resume/Range. Remember to open the port.
- 🎬 Optional **yt-dlp** (`YTDLP=true`): [yt-dlp](https://github.com/yt-dlp/yt-dlp) for YouTube, Vimeo, Instagram and many other sites. URLs recognized by a specific yt-dlp extractor are tried **before debrid**; generic links and hosters keep debrid/direct first. Quality picker (best / 1080p / 720p / audio…) then Link or File. Not installed by default — `pip install yt-dlp` (ffmpeg recommended). By default (`YTDLP_REENCODE_H264=true`) file downloads are re-encoded to **H.264 + AAC** for QuickTime/macOS.
- 📺 **AllDebrid stream qualities**: when unlock returns multiple stream resolutions (Instagram/YouTube/etc. via AD), the bot shows a quality menu and calls `/link/streaming` (plus delayed-link polling if needed).
- 💧 **DripFiles** button (`DRIPFILES=true` by default): after unlocking, upload the file to [DripFiles](https://dripfiles.com) via their free public API (no key, ~2 GB, links expire in ~2 days) and get a share URL. Optional description via `DRIPFILES_MESSAGE` (`{filename}`, `{host}`, `{size}` → API field `message`).
- 💧 **DripFiles downloads**: send a share URL (`https://dripfiles.com/XXXXXXXX`) and the bot reads the share page, lists its files and offers each one with the usual Link / File / DripFiles buttons (up to 20 files per share). Single-file shares are also resolved inside pastes and filecrypt folders.

## Commands

| Command | Description |
|---|---|
| `/wget URL [name]` | Download the URL as-is (no debrid, no checks) and upload it here; optional name works like `wget -O` |
| `/service` | Choose the active debrid service |
| `/search query` | Search torrents on several sites and add one to your debrid |
| `/library [words]` | Browse, search, filter and sort everything in your debrid |
| `/menu` · `/settings` | Main menu · preferences |
| `/indexers` (admins only) | Indexer health |
| `/queue` | Active, queued, completed and failed downloads with speed/ETA, cancel and retry |
| `/torrents` | Manage your torrents: progress, links, restart, delete |
| `/usage` | Your limits and usage |
| `/adduser` · `/removeuser` · `/addprivate` · `/removeprivate` · `/openprivate` · `/approvegroup` · `/removegroup` · `/groups` (admins only) | Access control, see [Telegram groups](#telegram-groups) |
| `/help` | Help |

## Telegram groups

Telegram groups are the main way to use the bot. Everything that works in a private chat works in an **authorized group**, always for the member who typed it (never for the group).

- **Three separate permissions, all controlled by the admin** (no PINs, no passwords):
  - the **group** must be authorized (`/approvegroup`, `/removegroup`);
  - the **member** needs group access (`/adduser`, `/removeuser`, or an access request approved with an inline button);
  - a **private chat** needs its own grant (`/addprivate`, `/removeprivate`). By default nobody except the admins has it; everyone else gets "🔒 Private access is disabled. Please return to the official group to access DebriBot." An admin can open private chats to **everybody** with `/openprivate on` (`/openprivate off` closes them again, no argument shows the state); `PRIVATE_OPEN=true` in `.env` sets the starting value. Open users get the default limits; admins are never limited.
- **Admin commands** (work inside the group and in the admin's private chat): `/adduser`, `/removeuser`, `/addprivate`, `/removeprivate` take `@username`, a numeric ID, a tapped name mention, or work as a reply to the member's message. `/approvegroup` and `/removegroup` act on the current group, or take a chat id (`/approvegroup -1001234567890`). `/groups` (private) lists groups. The 🛡 admin panel (`/admin`) has buttons to open/close private access for everybody and a **Group access** screen to authorize or remove groups. The admin panels (`/admin`, `/users`, `/stats`, `/downloads`, `/userinfo`, `/setlimit`) list other people's data and only work in a private chat.
- **Usernames are only pointers.** The numeric Telegram id is the identity. `@username` is resolved by Telegram at that moment; if Telegram can't resolve it, a name seen earlier is used only after the admin confirms it with a button (and the confirmation is refused if the name moved to someone else meanwhile). Unknown or ambiguous names change nothing: reply to the member's message or use the ID.
- **Unapproved members** who address the bot in the group get a *Request access* button; the admin receives the request with ✅ Approve / ❌ Reject buttons and the answer is posted in the group, tagging the member.
- **Unauthorized groups**: Telegram can't stop someone from adding a bot to a group (BotFather `/setjoingroups` is all-or-nothing), so the bot answers once that the group needs administrator approval, tells the admin (Authorize / Leave buttons), ignores everything in that group and leaves after `GROUP_LEAVE_AFTER` seconds (default 600; `0` = at once) unless approved. Existing deployments: groups that worked before must be approved once.
- **Revocation is immediate**: access is checked on every message and every button press, so `/removeuser`, `/removegroup` and `/removeprivate` also disable menus that are already open, stop that person's (or that group's) running transfers and close the Mini App for them.
- **Replies and tags**: the bot replies to your message; results, link cards and DripFiles links are posted in the group and tag you. Buttons only work for the member their message was made for, so simultaneous users never mix.
- **Natural search**: type a movie or show name (`dune part two`, `breaking bad s01`). Only text that looks like a title triggers a search; greetings, questions, sentences, links and forwarded messages are ignored. Unsolicited searches are rate-limited per member and per group. `@YourBot any title` and replies to the bot always count; plain links are only processed when you mention the bot or reply to it.
- **Mini App in groups**: Telegram only allows `web_app` buttons in private chats, so register the Mini App with @BotFather `/newapp` and set `WEBAPP_DIRECT_LINK=YourBot/appshortname`: groups then get an "Open Results" button that opens the Mini App through a `t.me` Direct Link. Its actions (add, retry, open from the library) are answered in the group the member came from. Results stay per member. With Docker, `docker compose --profile tunnel up -d` also starts a `cloudflared` service (set `CLOUDFLARE_TUNNEL_TOKEN` and `WEBAPP_URL` in `.env`; in the Cloudflare tunnel's public hostname point the service at `http://debridbot:8850`). No domain? `docker compose --profile tailscale up -d` starts a Tailscale Funnel (free, permanent `https://debridbot.<tailnet>.ts.net`, no warning page; set `TS_AUTHKEY` and `WEBAPP_URL`).
- **BotFather**: for plain-text searches turn privacy mode off (`/setprivacy` -> your bot -> *Disable*), then remove and re-add the bot to existing groups. With privacy on, commands, `@mentions` and replies still work.
- Options (`.env`): `GROUP_SUPPORT` (default on), `GROUP_NATURAL_SEARCH` (default on), `GROUP_ALLOWED_CHATS` (groups authorized from the `.env`, can't be removed in the bot; empty = none, approve with `/approvegroup`), `GROUP_LEAVE_AFTER`, `PRIVATE_USER_IDS` (users allowed in a private chat besides the admins), `PRIVATE_OPEN` (default `false`: let anybody use the bot in a private chat; `/openprivate on|off` overrides it at runtime).

## Setup

1. Copy the config file and fill it in:

   ```bash
   cp .env.example .env
   ```

   - `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`: [my.telegram.org/apps](https://my.telegram.org/apps)
   - `TELEGRAM_BOT_TOKEN`: [@BotFather](https://t.me/BotFather)
   - At least one API key from: [Real-Debrid](https://real-debrid.com/apitoken), [AllDebrid](https://alldebrid.com/apikeys), [TorBox](https://torbox.app/settings), [Premiumize](https://www.premiumize.me/account), [Debrid-Link](https://debrid-link.com/webapp/apikey), [Mega-Debrid](https://www.mega-debrid.eu/index.php?page=moncompte) (app API key **or** `MEGADEBRID_LOGIN`/`MEGADEBRID_PASSWORD`), [Deepbrid](https://www.deepbrid.com/account), [High-Way](https://high-way.me) (`HIGHWAY_LOGIN`/`HIGHWAY_PASSWORD`)

2. Install and run:

   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   playwright install chromium   # or use the system Google Chrome
   # Optional: YouTube/Vimeo/etc. → pip install yt-dlp  and YTDLP=true in .env
   python main.py
   ```

   Filecrypt with a captcha opens **Playwright's Chromium** (not the system
   Chrome: that one ignores `--load-extension`) with **uBlock Origin Lite (MV3)**
   and **Filecrypt Guard**. Classic uBlock (MV2) no longer loads in modern Chrome.
   On headless servers it won't be able to solve captchas.

### Docker

```bash
docker build -t debrid-bot .
docker run -d --env-file .env -p 8845:8845 -v debrid_downloads:/app/downloads debrid-bot
```

- `-p 8845:8845` is only needed if you enable `LINK_PROXY`.
- Add `--build-arg INSTALL_BROWSER=true` to bundle Playwright's Chromium (~700 MB extra) for filecrypt. Note that captcha-protected folders still need a display, so on a headless VPS they won't work either way — CNL2 folders (no captcha) work fine without the browser.
- Add `--build-arg INSTALL_YTDLP=true` to install `yt-dlp` + `ffmpeg` in the image, then set `YTDLP=true` in `.env`.
- The `.env` file is passed at runtime and never baked into the image.
- Group support needs no extra Docker setup: `groups.py` and `accessctl.py` are part of the image, and `GROUP_SUPPORT`, `GROUP_NATURAL_SEARCH`, `GROUP_ALLOWED_CHATS`, `GROUP_LEAVE_AFTER`, `PRIVATE_USER_IDS` and `PRIVATE_OPEN` come from `.env` (`docker-compose.yml` passes them explicitly with the defaults). After pulling these changes, rebuild so the container runs the new code (see Docker Compose below).

#### Docker Compose

`docker-compose.yml` runs the bot together with Prowlarr (and optional Cloudflare Tunnel / Tailscale sidecars for the Mini App, via `--profile tunnel` / `--profile tailscale`). `Dockerfile.compose` is a thin layer over the project image `debrid-bot-base` that adds the Linux `cloudflared` binary, so build the base image first:

```bash
docker build -t debrid-bot-base .
docker compose up -d --build
```

The compose file reuses your `.env`, `data/`, `downloads/` and `session/` folders (so the Telegram session survives rebuilds) and overrides only host-specific values such as `PROWLARR_URL`.

## Project layout

```
main.py            # Telegram bot (handlers, progress, upload)
config.py          # Configuration via environment variables / .env
controlc.py        # controlc.com paste link extraction
linkproxy.py      # optional link relay (LINK_PROXY): serves debrid links from the bot's own IP
filecrypt.py       # filecrypt.cc (CNL2 + Chrome/uBlock for captcha)
ytdlp.py           # optional yt-dlp fallback (YouTube, Vimeo, …)
users.py           # multi-user: roles, access requests, ownership, limits, usage (SQLite)
scoped.py          # per-user view of the shared debrid account (ownership checks)
adminbot.py        # access-request flow, admin commands, /usage
groups.py          # Telegram groups: natural-search filter, message ownership, throttles
accessctl.py       # admin access control: /adduser /approvegroup ..., @username resolution, group join/leave
tests/             # test_categories.py, test_changes.py, test_multiuser.py, test_groups.py, test_access.py (run each with python tests/<name>.py)
settings.py        # per-user preferences
health.py          # indexer health
tmdb.py            # optional TMDB identification
library.py         # My Library: categories, duplicates, search, sort
dlqueue.py         # download-queue grouping/formatting
fileselect.py      # picks the main file(s) of a torrent
release.py         # release-name parsing, scoring, categories, sorting
store.py           # tiny JSON store: search history, preferences
webapp.py          # /search Mini App server (+ webapp/index.html)
torrentsearch.py   # /search: Knaben, ApiBay, Nyaa, YTS, Torznab, Prowlarr sources
dripfiles.py       # DripFiles: free API client (upload) + share page reader (download)
extensions/
  ublock/          # uBlock Origin (auto-downloaded if missing)
  fc-guard/        # closes ad popups
debrid/
  base.py          # Common provider interface
  realdebrid.py    # Real-Debrid
  alldebrid.py     # AllDebrid (API v4/v4.1)
  torbox.py        # TorBox (API v1)
  premiumize.py    # Premiumize
  debridlink.py    # Debrid-Link (API v2)
  megadebrid.py    # Mega-Debrid
  deepbrid.py      # Deepbrid
  highway.py       # High-Way (link debrid + torrent list; adding torrents is web-only)
```

## Architecture

```
Telegram user ──► main.py (Pyrogram/Kurigram handlers)
                     │
                     ├─ auth + access control ── users.py / adminbot.py / scoped.py ── SQLite (data/debridbot.db)
                     ├─ input detection ──────── hoster link · direct URL · magnet/.torrent · yt-dlp site
                     │                           · DripFiles share · controlc paste · filecrypt folder
                     ├─ unlocking ────────────── debrid/*.py (one provider class per service, common interface in base.py)
                     │                           with host rules and automatic failover between services
                     ├─ delivery ─────────────── direct link (optionally via linkproxy.py) or upload to Telegram / DripFiles
                     └─ search + library ─────── torrentsearch.py · release.py · library.py · tmdb.py · webapp.py (Mini App)
```

- **Single process, fully async** (`asyncio` + `aiohttp`). Long operations (downloads, torrent monitoring) run as background tasks that edit a progress message in place.
- **Providers are interchangeable.** Every service implements the interface in `debrid/base.py` (unlock a link, add a magnet/torrent, list torrents and files). Adding a service means adding one module and registering it in `main.py`.
- **Multi-user.** Each user has a role, an active debrid service, preferences and ownership of their downloads; admins approve access requests and set limits.
- **Local state only.** The SQLite database, search history/preferences (`data/state.json`), Telegram session files and downloads live on disk, are never part of the repository, and are listed in `.gitignore`.
- **Optional components.** yt-dlp, ffmpeg, Playwright/Chromium (filecrypt captchas), `cloudflared` (Mini App tunnel; install separately or set `CLOUDFLARED_PATH`), TMDB, DripFiles.

## Development workflow

GitHub (`main` branch) is the source of truth.

1. Make changes locally and run the tests: `python tests/test_categories.py`, `python tests/test_changes.py`, `python tests/test_multiuser.py`, `python tests/test_groups.py`, `python tests/test_access.py` (inside the virtualenv).
2. Commit with a descriptive message (what changed and why).
3. Push to `origin main` once the change is complete and tested.
4. Never commit `.env`, API keys, Telegram tokens, `*.session` files, databases, `data/`, logs or downloads. `.gitignore` covers these; check `git status` before every commit.

## Credits

Original base by [Oihalitz](https://github.com/Oihalitz/DebridBot) (formerly RealDebridTelegram), uploader by [StarMade✨](https://github.com/StarMadeThis) inspired by [Anasty17](https://github.com/anasty17).
