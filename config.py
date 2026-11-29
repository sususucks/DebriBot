import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    realdebrid_key: str | None
    alldebrid_key: str | None
    torbox_key: str | None
    premiumize_key: str | None
    debridlink_key: str | None
    deepbrid_key: str | None
    megadebrid_key: str | None
    megadebrid_login: str | None
    megadebrid_password: str | None
    highway_login: str | None
    highway_password: str | None
    allowed_users: frozenset[int]
    download_dir: str
    debrid_proxy: str | None
    link_proxy: bool
    link_proxy_port: int
    link_proxy_url: str | None
    host_rules: tuple[tuple[str, str], ...]
    failover: bool
    ytdlp: bool
    ytdlp_format: str
    # re-encode yt-dlp videos to H.264+AAC (QuickTime / Mac); enabled by default
    ytdlp_reencode_h264: bool
    dripfiles: bool
    # message/description template on DripFiles; placeholders: {filename} {host} {size}
    dripfiles_message: str
    # /search: sources enabled (knaben, apibay, nyaa, yts, torznab, prowlarr); empty = command disabled
    search_sources: tuple[str, ...]
    apibay_url: str | None
    nyaa_url: str | None
    yts_url: str | None
    torznab_url: str | None
    torznab_key: str | None
    prowlarr_url: str | None
    prowlarr_key: str | None
    # Mini App for /search: public https URL, or WEBAPP_TUNNEL=true for a Cloudflare quick tunnel
    webapp_url: str | None
    webapp_port: int
    webapp_tunnel: bool
    cloudflared_path: str
    score_weights: dict
    state_file: str | None
    tmdb_key: str | None
    tmdb_base_url: str
    tmdb_language: str
    # multi-user: admins (Telegram ids), SQLite file, and the default per-user limits (0 = unlimited)
    admin_users: frozenset[int]
    db_file: str
    limit_active: int
    limit_daily: int
    limit_size_gb: float
    limit_search_per_min: int


def _env(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(_env(name) or default))
    except ValueError:
        raise SystemExit(f"{name} must be a whole number (0 = unlimited)")


def _float_env(name: str, default: float) -> float:
    try:
        return max(0.0, float(_env(name) or default))
    except ValueError:
        raise SystemExit(f"{name} must be a number (0 = unlimited)")


def load_config() -> Config:
    missing = [
        name
        for name in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_TOKEN")
        if not _env(name)
    ]
    if missing:
        raise SystemExit(f"Faltan variables de entorno: {', '.join(missing)} (revisa .env.example)")

    raw_users = _env("ALLOWED_USER_IDS") or ""
    allowed = frozenset(int(uid) for uid in raw_users.replace(" ", "").split(",") if uid)
    # ADMIN_USER_IDS=111,222. If unset, the first id of ALLOWED_USER_IDS is the admin (so existing
    # single-user setups keep working); with neither, the first existing user / first to write is.
    raw_admins = _env("ADMIN_USER_IDS") or ""
    admins = frozenset(int(uid) for uid in raw_admins.replace(" ", "").split(",") if uid)
    if not admins and raw_users:
        admins = frozenset([int(raw_users.replace(" ", "").split(",")[0])])

    # HOST_RULES=rapidgator:torbox, 1fichier.com:alldebrid
    rules = []
    for part in (_env("HOST_RULES") or "").split(","):
        host, sep, slug = part.strip().lower().partition(":")
        if not sep:
            if part.strip():
                raise SystemExit(f"HOST_RULES: invalid entry '{part.strip()}' (format host:service)")
            continue
        rules.append((host.strip(), slug.strip()))

    proxy = _env("DEBRID_PROXY")
    if proxy and not proxy.startswith(("socks5://", "socks5h://", "socks4://", "http://")):
        raise SystemExit(
            "DEBRID_PROXY must start with socks5://, socks5h://, socks4:// or http:// "
            f"(received: {proxy.split('://')[0]}://...)"
        )

    # SEARCH_SOURCES=knaben,apibay,nyaa,yts,torznab  (TORZNAB_URL set => torznab is added)
    from torrentsearch import ALL_SOURCES, DEFAULT_SOURCES

    raw_sources = _env("SEARCH_SOURCES")
    if raw_sources is None:
        sources = list(DEFAULT_SOURCES)
    else:
        sources = [s.strip().lower() for s in raw_sources.split(",") if s.strip()]
        if sources == ["none"]:
            sources = []
        unknown = [s for s in sources if s not in ALL_SOURCES]
        if unknown:
            raise SystemExit(
                f"SEARCH_SOURCES: unknown source(s) {', '.join(unknown)} "
                f"(valid: {', '.join(ALL_SOURCES)}, or 'none')"
            )
    if _env("TORZNAB_URL") and raw_sources is None:
        sources.append("torznab")
    # PROWLARR_URL + PROWLARR_API_KEY => native Prowlarr search (/api/v1/search)
    if _env("PROWLARR_URL") and raw_sources is None:
        sources.append("prowlarr")
    if "prowlarr" in sources and not (_env("PROWLARR_URL") and _env("PROWLARR_API_KEY")):
        raise SystemExit("SEARCH_SOURCES includes prowlarr but PROWLARR_URL / PROWLARR_API_KEY is not set")
    if "torznab" in sources and not _env("TORZNAB_URL"):
        raise SystemExit("SEARCH_SOURCES includes torznab but TORZNAB_URL is not set")

    from release import parse_weights

    try:
        weights = parse_weights(_env("SCORE_WEIGHTS"))
    except ValueError as exc:
        raise SystemExit(str(exc))

    return Config(
        api_id=int(_env("TELEGRAM_API_ID")),
        api_hash=_env("TELEGRAM_API_HASH"),
        bot_token=_env("TELEGRAM_BOT_TOKEN"),
        realdebrid_key=_env("REALDEBRID_API_KEY"),
        alldebrid_key=_env("ALLDEBRID_API_KEY"),
        torbox_key=_env("TORBOX_API_KEY"),
        premiumize_key=_env("PREMIUMIZE_API_KEY"),
        debridlink_key=_env("DEBRIDLINK_API_KEY"),
        deepbrid_key=_env("DEEPBRID_API_KEY"),
        megadebrid_key=_env("MEGADEBRID_API_KEY"),
        megadebrid_login=_env("MEGADEBRID_LOGIN"),
        megadebrid_password=_env("MEGADEBRID_PASSWORD"),
        highway_login=_env("HIGHWAY_LOGIN"),
        highway_password=_env("HIGHWAY_PASSWORD"),
        allowed_users=allowed,
        download_dir=_env("DOWNLOAD_DIR") or "downloads",
        debrid_proxy=proxy,
        link_proxy=(_env("LINK_PROXY") or "").lower() in ("1", "true", "yes"),
        link_proxy_port=int(_env("LINK_PROXY_PORT") or 8845),
        link_proxy_url=_env("LINK_PROXY_URL"),
        host_rules=tuple(rules),
        failover=(_env("FAILOVER") or "true").lower() in ("1", "true", "yes"),
        # Optional: yt-dlp fallback for YouTube, Vimeo, etc. (pip install yt-dlp)
        ytdlp=(_env("YTDLP") or "").lower() in ("1", "true", "yes"),
        ytdlp_format=_env("YTDLP_FORMAT") or "bv*+ba/b",
        # Default true: after downloading, re-encodes to H.264+AAC if needed (ffmpeg).
        ytdlp_reencode_h264=(_env("YTDLP_REENCODE_H264") or "true").lower()
        in ("1", "true", "yes"),
        # Upload to DripFiles (free API, no key). Enabled by default.
        dripfiles=(_env("DRIPFILES") or "true").lower() in ("1", "true", "yes"),
        dripfiles_message=_env("DRIPFILES_MESSAGE")
        or "{filename}\nHost: {host}",
        search_sources=tuple(sources),
        apibay_url=_env("APIBAY_URL"),
        nyaa_url=_env("NYAA_URL"),
        yts_url=_env("YTS_URL"),
        torznab_url=_env("TORZNAB_URL"),
        torznab_key=_env("TORZNAB_API_KEY"),
        prowlarr_url=_env("PROWLARR_URL"),
        prowlarr_key=_env("PROWLARR_API_KEY"),
        webapp_url=(_env("WEBAPP_URL") or "").rstrip("/") or None,
        webapp_port=int(_env("WEBAPP_PORT") or 8850),
        webapp_tunnel=(_env("WEBAPP_TUNNEL") or "").lower() in ("1", "true", "yes"),
        cloudflared_path=_env("CLOUDFLARED_PATH") or "cloudflared",
        score_weights=weights,
        state_file=_env("STATE_FILE"),
        tmdb_key=_env("TMDB_API_KEY"),
        tmdb_base_url=_env("TMDB_BASE_URL") or "https://api.themoviedb.org/3",
        tmdb_language=_env("TMDB_LANGUAGE") or "en-US",
        admin_users=admins,
        db_file=_env("DB_FILE") or os.path.join("data", "debridbot.db"),
        limit_active=_int_env("USER_MAX_ACTIVE_DOWNLOADS", 0),
        limit_daily=_int_env("USER_DAILY_DOWNLOADS", 0),
        limit_size_gb=_float_env("USER_MAX_SIZE_GB", 0),
        limit_search_per_min=_int_env("USER_SEARCHES_PER_MINUTE", 0),
    )
