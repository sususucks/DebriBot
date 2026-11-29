"""Pick the main content file(s) of a torrent from its file list (plain rules, no AI).

TorBox (like most debrids) downloads the whole torrent; what we can choose is which files
get a download link. `select_main` ranks the files so the bot can go straight to the right
link and hide samples, NFOs, artwork and subtitles by default. Nothing is deleted or changed:
the hidden files are one tap away ("Show all files").
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

VIDEO = {".mkv", ".mp4", ".avi", ".webm", ".mov", ".wmv", ".m4v", ".ts", ".m2ts", ".mpg", ".mpeg", ".flv", ".vob", ".m2v"}
AUDIO = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".ape", ".wma", ".alac"}
SUBTITLE = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"}
JUNK = {
    ".nfo", ".txt", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".sfv", ".url", ".html", ".htm",
    ".md5", ".sha1", ".crc", ".srr", ".diz", ".ini", ".db", ".lnk", ".log", ".cue", ".m3u", ".xml",
}
ISO = {".iso", ".img", ".mdf", ".nrg"}
EXECUTABLE = {".exe", ".msi", ".dmg", ".pkg", ".apk", ".appimage", ".deb", ".rpm", ".run"}
ARCHIVE = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".bin"}

_SAMPLE_RE = re.compile(r"(?:^|[\\/._\s-])(?:sample|proof|trailer)(?:[\\/._\s-]|$)", re.I)
_EXTRAS_DIR_RE = re.compile(
    r"(?:^|[\\/])(?:extras?|featurettes?|bonus|behind the scenes|deleted scenes|samples?|proof|screens?|scans?|artwork)[\\/]", re.I
)
_EPISODE_RE = re.compile(r"\bs\d{1,2}[ ._-]?e\d{1,3}\b|\b\d{1,2}x\d{2,3}\b|(?:^|[\s._\[])-?[ ._]?e(?:p)?\d{2,3}\b| - \d{1,3}(?:v\d)?(?=[\s._(\[]|$)", re.I)
_PART_RE = re.compile(r"(?:cd|disc|disk|part|pt)[ ._-]?\d+|\d+", re.I)
_RAR_PART_RE = re.compile(r"\.(r\d{2,3}|\d{3}|part\d+\.rar)$", re.I)
_INSTALLER_RE = re.compile(r"(?:^|[\\/._\s-])(setup|install|installer|launcher)(?:[\\/._\s-]|\.|$)", re.I)


@dataclass
class Selection:
    main: list[int] = field(default_factory=list)      # indexes into the file list, best first
    ignored: list[int] = field(default_factory=list)   # samples, NFO, artwork, subtitles, extras...
    confident: bool = False                            # False -> let the user confirm
    kind: str = "other"                                # movie / tv / music / software / other
    reason: str = ""

    @property
    def single(self) -> bool:
        return self.confident and len(self.main) == 1


def _ext(file) -> str:
    name = file.name.lower()
    if _RAR_PART_RE.search(name):
        return ".rar"
    if name.endswith(".tar.gz"):
        return ".gz"
    return os.path.splitext(name)[1]


def _path(file) -> str:
    return file.path or file.name


def _size(file) -> int:
    return file.size or 0


def _describe_ignored(files, ignored: list[int]) -> str:
    if not ignored:
        return ""
    kinds = []
    for label, test in (
        ("samples", lambda f: _SAMPLE_RE.search(_path(f)) or _EXTRAS_DIR_RE.search(_path(f))),
        ("subtitles", lambda f: _ext(f) in SUBTITLE),
        ("NFO/TXT/images", lambda f: _ext(f) in JUNK),
    ):
        if any(test(files[i]) for i in ignored):
            kinds.append(label)
    return f"{len(ignored)} extra file(s) hidden" + (f" ({', '.join(kinds)})" if kinds else "")


def select_main(files: list, torrent_name: str = "") -> Selection:
    """Choose the main content file(s). Indexes refer to `files`."""
    n = len(files)
    if n == 0:
        return Selection()
    if n == 1:
        return Selection(main=[0], confident=True, kind="other", reason="single file")

    exts = [_ext(f) for f in files]
    junk = {i for i, f in enumerate(files) if exts[i] in JUNK or exts[i] in SUBTITLE}
    extras = {i for i, f in enumerate(files) if _SAMPLE_RE.search(_path(f)) or _EXTRAS_DIR_RE.search(_path(f))}

    videos_all = [i for i in range(n) if exts[i] in VIDEO]
    biggest_video = max((_size(files[i]) for i in videos_all), default=0)
    samples = set(extras)
    for i in videos_all:  # tiny clip next to a real feature, without "sample" in its name
        if biggest_video and _size(files[i]) and _size(files[i]) < 0.03 * biggest_video and _size(files[i]) < 300 * 1024 ** 2:
            samples.add(i)
    videos = [i for i in videos_all if i not in samples]
    audio = [i for i in range(n) if exts[i] in AUDIO and i not in extras]

    def done(main: list[int], confident: bool, kind: str, why: str) -> Selection:
        ignored = [i for i in range(n) if i not in set(main)]
        reason = why
        hidden = _describe_ignored(files, ignored)
        if hidden:
            reason = f"{why}; {hidden}" if why else hidden
        return Selection(main=main, ignored=ignored, confident=confident, kind=kind, reason=reason)

    # ---- video: movie or TV
    if videos:
        episodes = [i for i in videos if _EPISODE_RE.search(_path(files[i]))]
        is_tv = bool(re.search(r"\bs\d{1,2}\b|season|complete series", torrent_name, re.I)) or len(episodes) >= 2 or (
            len(videos) == 1 and bool(episodes)
        )
        if is_tv:
            order = sorted(videos, key=lambda i: _path(files[i]).lower())
            numbers = [_EPISODE_RE.search(_path(files[i])).group(0).lower() if i in episodes else None for i in order]
            seen = [x for x in numbers if x]
            dup = len(seen) != len(set(seen))
            if len(order) == 1:
                return done(order, True, "tv", "single episode")
            return done(order, not dup, "tv", f"{len(order)} episodes" if not dup else "several versions of the same episodes")
        largest = max(videos, key=lambda i: _size(files[i]))
        top = _size(files[largest])
        close = [i for i in videos if not top or _size(files[i]) >= 0.25 * top]
        if len(close) == 1:
            return done([largest], True, "movie", "main video")
        stems = {re.sub(r"\s+", " ", _PART_RE.sub("", os.path.splitext(files[i].name)[0].lower())).strip() for i in close}
        if len(stems) == 1:
            return done(sorted(close, key=lambda i: files[i].name.lower()), True, "movie", "multi-part movie")
        ordered = sorted(close, key=lambda i: -_size(files[i]))
        return done(ordered, False, "movie", "several large videos (different cuts or versions?)")

    # ---- music
    if audio:
        return done(audio, True, "music", f"{len(audio)} audio file(s)")

    # ---- games / software
    useful = [i for i in range(n) if i not in junk and i not in extras]
    isos = [i for i in useful if exts[i] in ISO]
    execs = [i for i in useful if exts[i] in EXECUTABLE]
    archives = [i for i in useful if exts[i] in ARCHIVE]
    if isos:
        best = max(isos, key=lambda i: _size(files[i]))
        return done([best], len(isos) == 1, "software", "disc image")
    if archives and len(archives) >= len(execs):
        setup = [i for i in execs if _INSTALLER_RE.search(_path(files[i]))]  # repacks: setup.exe + data parts
        return done(sorted(set(archives) | set(setup)), True, "software", f"{len(archives)} archive file(s)" + (" + installer" if setup else ""))
    if execs:
        installers = [i for i in execs if _INSTALLER_RE.search(_path(files[i]))]
        if len(useful) <= 12:
            return done(useful, True, "software", "installer files")
        if installers:
            return done(installers, False, "software", "installer found among many files")
        return done([max(execs, key=lambda i: _size(files[i]))], False, "software", "many files, largest executable suggested")

    # ---- anything else
    if len(useful) == 1:
        return done(useful, True, "other", "only non-extra file")
    if useful:
        return done(useful, len(useful) <= 5, "other", f"{len(useful)} file(s)")
    return done(list(range(n)), False, "other", "only supplementary files")
