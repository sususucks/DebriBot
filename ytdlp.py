"""Optional yt-dlp support for video/audio sites (YouTube, Vimeo, …).

Not a required dependency: only used if YTDLP=true and the package is
installed (`pip install yt-dlp`). ffmpeg is recommended for merging video+audio.

If YTDLP_REENCODE_H264=true (default), after downloading the file is re-encoded to
H.264 + AAC in MP4 when it isn't already QuickTime compatible.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable
from urllib.parse import urlparse

from debrid.base import UnrestrictedLink

log = logging.getLogger("bot.ytdlp")

PROVIDER_NAME = "yt-dlp"

# Typical heights offered in the menu (utube-bot style)
_QUALITY_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)

# Extensions treated as audio-only (no H.264 re-encode)
_AUDIO_EXTS = frozenset(
    {".m4a", ".mp3", ".opus", ".ogg", ".oga", ".flac", ".wav", ".aac", ".wma"}
)

# Reasonable CRF / preset: good quality without taking forever on CPU
_H264_CRF = "23"
_H264_PRESET = "fast"
_AAC_BITRATE = "192k"


class YtDlpError(Exception):
    """Failed to extract or download with yt-dlp."""


@dataclass
class QualityOption:
    key: str
    label: str
    format_selector: str
    size: int | None = None
    height: int | None = None
    kind: str = "video"  # video | audio
    ext: str = "mp4"


@dataclass
class MediaProbe:
    url: str
    title: str
    host: str
    duration: int | None = None
    thumbnail: str | None = None
    options: list[QualityOption] = field(default_factory=list)


@dataclass(frozen=True)
class StreamTarget:
    """Temporary origin that the relay can request with its headers."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)


def available() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except ImportError:
        return False


@lru_cache(maxsize=512)
def supports_url(url: str) -> bool:
    """True if a specific yt-dlp extractor recognizes the URL.

    The generic extractor is excluded because it accepts practically any
    page and would make yt-dlp run before debrid for hosters.
    """
    try:
        from yt_dlp.extractor import gen_extractor_classes
    except ImportError:
        return False

    for extractor in gen_extractor_classes():
        if extractor.IE_NAME == "generic":
            continue
        try:
            if extractor.suitable(url):
                return True
        except Exception:
            # A broken extractor must not prevent trying the others.
            continue
    return False


def ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _safe_filename(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f]", "", name)
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    return name or f"media_{uuid.uuid4().hex[:8]}"


def _base_opts(format_selector: str | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "ignoreconfig": True,
        "logger": logging.getLogger("yt_dlp"),
    }
    if format_selector:
        opts["format"] = format_selector
    return opts


def _pick_info(info: dict) -> dict:
    """If it's a playlist, takes the first valid entry."""
    if not info:
        raise YtDlpError("yt-dlp returned no information")
    if "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise YtDlpError("The playlist has no entries")
        info = entries[0]
    return info


def _filename_from_info(info: dict, ext_override: str | None = None) -> str:
    title = (info.get("title") or info.get("id") or "media").strip()
    ext = ext_override or (info.get("ext") or "mp4")
    ext = str(ext).strip().lstrip(".")
    requested = info.get("requested_downloads") or []
    if not ext_override and requested and requested[0].get("ext"):
        ext = requested[0]["ext"]
    return _safe_filename(f"{title}.{ext}")


def _size_from_info(info: dict) -> int | None:
    for key in ("filesize", "filesize_approx"):
        value = info.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    total = 0
    found = False
    for fmt in info.get("requested_formats") or []:
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if isinstance(size, (int, float)) and size > 0:
            total += int(size)
            found = True
    return total if found else None


def _host_from_info(info: dict, url: str) -> str:
    extractor = (info.get("extractor_key") or info.get("extractor") or "").strip()
    if extractor:
        return extractor
    return (urlparse(url).hostname or "yt-dlp").lower()


def _fmt_size(size: int | None) -> str:
    if not size or size <= 0:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return ""


def _format_duration(seconds: int | None) -> str | None:
    if not seconds or seconds < 0:
        return None
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _is_storyboard(fmt: dict) -> bool:
    note = (fmt.get("format_note") or "").lower()
    fid = str(fmt.get("format_id") or "")
    return "storyboard" in note or fid.startswith("sb")


def _vcodec_ok(fmt: dict) -> bool:
    vcodec = fmt.get("vcodec")
    return bool(vcodec) and vcodec != "none"


def _acodec_ok(fmt: dict) -> bool:
    acodec = fmt.get("acodec")
    return bool(acodec) and acodec != "none"


def _fmt_size_bytes(fmt: dict) -> int | None:
    for key in ("filesize", "filesize_approx"):
        value = fmt.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    return None


def _rank_video(fmt: dict) -> tuple:
    """Mayor = mejor candidato dentro de la misma altura."""
    ext = (fmt.get("ext") or "").lower()
    vcodec = (fmt.get("vcodec") or "").lower()
    proto = (fmt.get("protocol") or "").lower()
    tbr = fmt.get("tbr") or 0
    # prefer mp4/h264 and non-HLS for more predictable sizes
    ext_score = 3 if ext == "mp4" else 2 if ext in ("webm", "mkv") else 1
    codec_score = 3 if "avc" in vcodec or vcodec.startswith("h264") else 2 if "vp9" in vcodec else 1
    proto_score = 0 if "m3u8" in proto or "hls" in proto else 1
    has_audio = 1 if _acodec_ok(fmt) else 0
    return (ext_score, codec_score, proto_score, has_audio, tbr)


def _best_audio(formats: list[dict]) -> dict | None:
    audio_only = [
        f
        for f in formats
        if _acodec_ok(f) and not _vcodec_ok(f) and not _is_storyboard(f)
    ]
    if not audio_only:
        return None

    def rank(f: dict) -> tuple:
        ext = (f.get("ext") or "").lower()
        abr = f.get("abr") or f.get("tbr") or 0
        ext_score = 3 if ext in ("m4a", "mp4") else 2 if ext == "webm" else 1
        return (ext_score, abr)

    return max(audio_only, key=rank)


def _build_quality_options(info: dict) -> list[QualityOption]:
    formats = [f for f in (info.get("formats") or []) if f and not _is_storyboard(f)]
    if not formats:
        # info already resolved to a single format
        return [
            QualityOption(
                key="best",
                label="🎬 Best quality",
                format_selector="bv*+ba/b",
                size=_size_from_info(info),
                height=info.get("height"),
                kind="video",
                ext=(info.get("ext") or "mp4"),
            )
        ]

    audio = _best_audio(formats)
    audio_size = _fmt_size_bytes(audio) if audio else None

    # Best video format by exact height
    by_height: dict[int, dict] = {}
    for fmt in formats:
        if not _vcodec_ok(fmt):
            continue
        height = fmt.get("height")
        if not isinstance(height, int) or height <= 0:
            continue
        prev = by_height.get(height)
        if prev is None or _rank_video(fmt) > _rank_video(prev):
            by_height[height] = fmt

    options: list[QualityOption] = []

    # Mejor calidad global
    best_size = None
    if by_height:
        top = by_height[max(by_height)]
        best_size = _fmt_size_bytes(top)
        if best_size and audio_size and not _acodec_ok(top):
            best_size += audio_size
    size_txt = _fmt_size(best_size)
    options.append(
        QualityOption(
            key="best",
            label="🎬 Best" +(f" · ~{size_txt}" if size_txt else ""),
            format_selector="bv*+ba/b",
            size=best_size,
            height=max(by_height) if by_height else None,
            kind="video",
            ext="mp4",
        )
    )

    # Audio only
    if audio:
        a_ext = (audio.get("ext") or "m4a").lower()
        if a_ext == "mp4":
            a_ext = "m4a"
        abr = audio.get("abr") or audio.get("tbr")
        a_size = audio_size
        parts = ["🎵 Audio"]
        if abr:
            parts.append(f"{int(abr)}kbps")
        a_txt = _fmt_size(a_size)
        if a_txt:
            parts.append(f"~{a_txt}")
        options.append(
            QualityOption(
                key="audio",
                label=" · ".join(parts),
                format_selector="ba/b",
                size=a_size,
                height=None,
                kind="audio",
                ext=a_ext,
            )
        )

    # Qualities by height (picks the closest available height <= requested,
    # but only lists heights that exist to avoid duplicates)
    for height in sorted(by_height.keys(), reverse=True):
        if height not in _QUALITY_HEIGHTS and height < 240:
            continue
        fmt = by_height[height]
        v_size = _fmt_size_bytes(fmt)
        total = v_size
        if total and audio_size and not _acodec_ok(fmt):
            total += audio_size
        ext = (fmt.get("ext") or "mp4").lower()
        # video-only + audio → mp4 after merge
        if not _acodec_ok(fmt):
            ext = "mp4"
        size_txt = _fmt_size(total)
        note = (fmt.get("format_note") or "").strip()
        # etiqueta compacta: "1080p · ~45.2 MB"
        label = f"{height}p"
        if note and note.lower() not in label.lower() and len(note) <= 12:
            # p.ej. "Premium", "HDR" — omitir basura larga
            if note.lower() not in ("medium", "small", "large", "tiny"):
                pass  # no meter notes raras
        if size_txt:
            label += f" · ~{size_txt}"
        # selector: best video at that height + best audio; fall back to progressive
        selector = (
            f"bv*[height={height}]+ba/"
            f"b[height={height}]/"
            f"bv*[height<={height}]+ba/"
            f"b[height<={height}]"
        )
        options.append(
            QualityOption(
                key=str(height),
                label=label,
                format_selector=selector,
                size=total,
                height=height,
                kind="video",
                ext=ext if ext in ("mp4", "webm", "mkv") else "mp4",
            )
        )

    # Limitar botones: best + audio + hasta 8 calidades
    video_opts = [o for o in options if o.kind == "video" and o.key != "best"]
    audio_opts = [o for o in options if o.kind == "audio"]
    best_opts = [o for o in options if o.key == "best"]
    return best_opts + audio_opts + video_opts[:8]


def _probe_sync(url: str) -> MediaProbe:
    import yt_dlp

    opts = _base_opts()
    opts["skip_download"] = True
    # no "format" so that all formats are listed
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise YtDlpError(str(exc).splitlines()[-1] if str(exc) else "download error") from exc
    except Exception as exc:
        raise YtDlpError(str(exc) or type(exc).__name__) from exc

    info = _pick_info(info)
    title = (info.get("title") or info.get("id") or "media").strip()
    duration = info.get("duration")
    if isinstance(duration, float):
        duration = int(duration)
    elif not isinstance(duration, int):
        duration = None

    return MediaProbe(
        url=url,
        title=title,
        host=_host_from_info(info, url),
        duration=duration,
        thumbnail=info.get("thumbnail"),
        options=_build_quality_options(info),
    )


def _extract_sync(url: str, format_selector: str) -> dict:
    import yt_dlp

    opts = _base_opts(format_selector)
    opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise YtDlpError(str(exc).splitlines()[-1] if str(exc) else "download error") from exc
    except Exception as exc:
        raise YtDlpError(str(exc) or type(exc).__name__) from exc
    return _pick_info(info)


def _stream_target(info: dict, url: str, fallback: dict | None = None) -> StreamTarget:
    raw_headers = {}
    if fallback:
        raw_headers.update(fallback.get("http_headers") or {})
    raw_headers.update(info.get("http_headers") or {})
    headers = {
        str(key): str(value)
        for key, value in raw_headers.items()
        if value is not None
    }
    return StreamTarget(url=str(url), headers=headers)


def _stream_target_sync(url: str, format_selector: str) -> StreamTarget:
    """Best direct URL for a single file (progressive); if none, the main format's."""
    import yt_dlp

    # Try the requested selector; if it yields a dual/HLS stream, look for progressive
    try:
        info = _extract_sync(url, format_selector)
        direct = info.get("url")
        # requested_formats = merge of several streams → no single useful URL
        if direct and not info.get("requested_formats"):
            return _stream_target(info, direct)
    except YtDlpError:
        pass

    progressive = (
        "best[protocol^=http][protocol!=m3u8_native][protocol!=m3u8]/"
        "best[ext=mp4]/best"
    )
    opts = _base_opts(progressive)
    opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = _pick_info(ydl.extract_info(url, download=False))
    except Exception as exc:
        raise YtDlpError(
            "No usable direct URL (segmented stream). Use the 📤 File option."
        ) from exc

    direct = info.get("url")
    if direct and not info.get("requested_formats"):
        return _stream_target(info, direct)
    for fmt in reversed(info.get("formats") or []):
        candidate = fmt.get("url")
        if candidate and _vcodec_ok(fmt):
            return _stream_target(fmt, candidate, info)
    for fmt in reversed(info.get("formats") or []):
        if fmt.get("url"):
            return _stream_target(fmt, fmt["url"], info)
    raise YtDlpError(
        "No usable direct URL (segmented stream). Use the 📤 File option."
    )


def _probe_codecs(path: str) -> tuple[str | None, str | None]:
    """Returns (vcodec, acodec) in lowercase, or None if that stream doesn't exist."""
    if not shutil.which("ffprobe"):
        return None, None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name",
                "-of",
                "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("ffprobe failed on %s: %s", path, exc)
        return None, None
    if proc.returncode != 0:
        log.warning("ffprobe error en %s: %s", path, (proc.stderr or "").strip())
        return None, None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None, None
    vcodec = acodec = None
    for stream in data.get("streams") or []:
        ctype = (stream.get("codec_type") or "").lower()
        name = (stream.get("codec_name") or "").lower() or None
        if ctype == "video" and vcodec is None and name not in ("mjpeg", "png", "bmp"):
            vcodec = name
        elif ctype == "audio" and acodec is None:
            acodec = name
    return vcodec, acodec


def _is_h264(vcodec: str | None) -> bool:
    if not vcodec:
        return False
    return vcodec in ("h264", "avc", "avc1") or vcodec.startswith("avc")


def _is_aac(acodec: str | None) -> bool:
    if not acodec:
        return True  # no audio: OK
    return acodec in ("aac", "mp4a") or acodec.startswith("mp4a")


def needs_h264_reencode(path: str) -> bool:
    """True if the file has video and isn't already H.264+AAC in a usable .mp4."""
    ext = os.path.splitext(path)[1].lower()
    if ext in _AUDIO_EXTS:
        return False
    vcodec, acodec = _probe_codecs(path)
    if vcodec is None and acodec is not None:
        # audio-only packaged as mp4/mkv/webm
        return False
    if vcodec is None:
        # probe failed completely: re-encode only if it looks like a video container
        return ext in (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".flv")
    if not _is_h264(vcodec):
        return True
    if not _is_aac(acodec):
        return True
    # H.264+AAC but odd container → remux to mp4
    if ext not in (".mp4", ".m4v", ".mov"):
        return True
    return False


def reencode_to_h264(path: str) -> str:
    """Re-encodes (or remuxes) to H.264 + AAC in .mp4. Replaces the original file.

    - If already H.264+AAC in MP4: no-op.
    - If it's H.264 but the audio isn't AAC: copies video and re-encodes audio.
    - If the video isn't H.264: re-encodes everything.
    - Audio-only: no-op.
    """
    if not os.path.isfile(path):
        raise YtDlpError(f"File not found for re-encode: {path}")

    ext = os.path.splitext(path)[1].lower()
    if ext in _AUDIO_EXTS:
        return path

    if not ffmpeg_available():
        raise YtDlpError(
            "YTDLP_REENCODE_H264=true requires ffmpeg and ffprobe in PATH "
            "(brew install ffmpeg / apt install ffmpeg)"
        )

    if not needs_h264_reencode(path):
        log.info("yt-dlp: already H.264+AAC, no re-encode: %s", os.path.basename(path))
        return path

    vcodec, acodec = _probe_codecs(path)
    base, _ = os.path.splitext(path)
    out_path = f"{base}.h264.mp4"
    # avoid collision
    if os.path.exists(out_path):
        out_path = f"{base}.{uuid.uuid4().hex[:6]}.h264.mp4"

    video_copy = _is_h264(vcodec)
    audio_copy = bool(acodec) and _is_aac(acodec)

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", path]
    if video_copy:
        cmd += ["-c:v", "copy"]
    else:
        cmd += [
            "-c:v",
            "libx264",
            "-preset",
            _H264_PRESET,
            "-crf",
            _H264_CRF,
            "-pix_fmt",
            "yuv420p",
        ]
    if acodec is None:
        cmd += ["-an"]
    elif audio_copy:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", _AAC_BITRATE]
    # a single v/a pair by default; faststart for streaming/QuickTime
    cmd += ["-movflags", "+faststart", out_path]

    mode = "remux/copy" if video_copy and (audio_copy or acodec is None) else "re-encode"
    if video_copy and not audio_copy and acodec is not None:
        mode = "audio→AAC"
    elif not video_copy:
        mode = "H.264+AAC"
    log.info(
        "yt-dlp: %s → MP4 (%s) v=%s a=%s",
        mode,
        os.path.basename(path),
        vcodec,
        acodec,
    )

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600 * 6,  # long videos
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        raise YtDlpError("Timeout re-encoding to H.264") from exc
    except OSError as exc:
        raise YtDlpError(f"Could not run ffmpeg: {exc}") from exc

    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        err = (proc.stderr or proc.stdout or "ffmpeg failed").strip()
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        raise YtDlpError(f"H.264 re-encode failed: {err.splitlines()[-1] if err else 'error'}")

    # replace the original with the final .mp4
    final = f"{base}.mp4"
    if os.path.abspath(final) == os.path.abspath(path):
        # same name: delete the original and rename the temp file
        try:
            os.remove(path)
        except OSError:
            pass
        os.replace(out_path, final)
    else:
        try:
            os.remove(path)
        except OSError:
            log.debug("could not delete original %s", path, exc_info=True)
        if os.path.exists(final) and os.path.abspath(final) != os.path.abspath(out_path):
            try:
                os.remove(final)
            except OSError:
                pass
        os.replace(out_path, final)

    log.info(
        "yt-dlp: re-encode listo → %s (%s bytes)",
        os.path.basename(final),
        os.path.getsize(final),
    )
    return final


async def ensure_h264_aac(path: str) -> str:
    """Async version of reencode_to_h264 (background thread)."""
    return await asyncio.to_thread(reencode_to_h264, path)


def _download_sync(
    url: str,
    outtmpl: str,
    format_selector: str,
    progress_hook: Callable[[dict], None] | None = None,
    max_filesize: int | None = None,
) -> str:
    import yt_dlp

    opts = _base_opts(format_selector)
    opts.update(
        {
            "outtmpl": outtmpl,
            "merge_output_format": "mp4",
            "restrictfilenames": False,
            "windowsfilenames": True,
        }
    )
    if max_filesize:
        opts["max_filesize"] = max_filesize
    if progress_hook:
        opts["progress_hooks"] = [progress_hook]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            info = _pick_info(info)
            path = ydl.prepare_filename(info)
            if not os.path.exists(path):
                base, _ = os.path.splitext(path)
                for ext in (".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".opus"):
                    candidate = base + ext
                    if os.path.exists(candidate):
                        path = candidate
                        break
            if not os.path.exists(path):
                for item in info.get("requested_downloads") or []:
                    fp = item.get("filepath")
                    if fp and os.path.exists(fp):
                        path = fp
                        break
            if not os.path.exists(path):
                raise YtDlpError("The download finished but the file can't be found")
            return path
    except YtDlpError:
        raise
    except yt_dlp.utils.DownloadError as exc:
        raise YtDlpError(str(exc).splitlines()[-1] if str(exc) else "download error") from exc
    except Exception as exc:
        raise YtDlpError(str(exc) or type(exc).__name__) from exc


async def probe(url: str) -> MediaProbe:
    """Lists metadata and available qualities without downloading."""
    return await asyncio.to_thread(_probe_sync, url)


async def extract(url: str, format_selector: str = "bv*+ba/b") -> UnrestrictedLink:
    """Extracts metadata with a specific format (e.g. batches without a quality menu)."""
    info = await asyncio.to_thread(_extract_sync, url, format_selector)
    return UnrestrictedLink(
        url=url,
        filename=_filename_from_info(info),
        host=_host_from_info(info, url),
        size=_size_from_info(info),
        via="ytdlp",
        format_selector=format_selector,
    )


def link_from_probe(media: MediaProbe, option: QualityOption) -> UnrestrictedLink:
    """Builds an UnrestrictedLink from a chosen quality."""
    ext = option.ext or ("m4a" if option.kind == "audio" else "mp4")
    return UnrestrictedLink(
        url=media.url,
        filename=_safe_filename(f"{media.title}.{ext}"),
        host=media.host,
        size=option.size,
        via="ytdlp",
        format_selector=option.format_selector,
    )


def describe_media(media: MediaProbe) -> str:
    lines = [f"🎬 **{media.title}**", f"🌐 **{media.host}**"]
    dur = _format_duration(media.duration)
    if dur:
        lines.append(f"⏱ **Duration:** {dur}")
    lines.append("")
    lines.append("Choose the **quality**:")
    return "\n".join(lines)


async def stream_url(url: str, format_selector: str = "bv*+ba/b") -> str:
    """Compatibility: returns only the temporary URL, without its headers."""
    return (await stream_target(url, format_selector)).url


async def stream_target(
    url: str, format_selector: str = "bv*+ba/b"
) -> StreamTarget:
    """Resolves a temporary URL and the headers its CDN requires."""
    return await asyncio.to_thread(_stream_target_sync, url, format_selector)


async def download(
    url: str,
    download_dir: str,
    format_selector: str = "bv*+ba/b",
    on_progress: Callable[[int, int], None] | None = None,
    max_filesize: int | None = None,
) -> str:
    """Downloads with yt-dlp. `on_progress(downloaded, total)` is called from the yt-dlp thread."""
    os.makedirs(download_dir, exist_ok=True)
    prefix = uuid.uuid4().hex[:8]
    outtmpl = os.path.join(download_dir, f"{prefix}_%(title).180B.%(ext)s")

    def hook(d: dict) -> None:
        if not on_progress or d.get("status") != "downloading":
            return
        downloaded = int(d.get("downloaded_bytes") or 0)
        total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        try:
            on_progress(downloaded, total)
        except Exception:
            log.debug("progress hook failed", exc_info=True)

    return await asyncio.to_thread(
        _download_sync,
        url,
        outtmpl,
        format_selector,
        hook if on_progress else None,
        max_filesize,
    )
