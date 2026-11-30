"""Offline checks: result categories must not mix ISOs, music or books into Movies etc."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import release as r

CASES = [
    ("ubuntu-26.04-desktop-amd64.iso", (2000,), "", "Software"),
    ("ubuntu-24.04.1-desktop-amd64.iso", (), "The Pirate Bay", "Software"),
    ("Hans Zimmer - Inception OST (2010) [FLAC]", (2000,), "", "Other"),
    ("Hans Zimmer - Inception OST (2010) [FLAC]", (), "The Pirate Bay", "Other"),
    ("Inception and Philosophy EPUB", (), "The Pirate Bay", "Books"),
    ("Stephen King 121 Books Epub Collection", (), "The Pirate Bay", "Books"),
    ("The Hobbit audiobook mp3", (), "The Pirate Bay", "Books"),
    ("Some Album FLAC discography", (), "The Pirate Bay", "Other"),
    ("Anything", (7020,), "TSP", "Books"),
    ("Inception.2010.iTALiAN.MD.TS.XviD-FREE", (), "The Pirate Bay", "Movies"),
    ("The Matrix (1999) 1080p BrRip x264 - YIFY", (2040,), "", "Movies"),
    ("The.Matrix.1999.2160p.WEB-DL.H265", (5000, 2045), "Knaben", "Movies"),
    ("Show.S01E02.1080p.WEB-DL", (5000, 2045), "Knaben", "TV Shows"),
    ("Game Pack.iso", (), "", "Games"),
    ("Setup.exe", (2000,), "", "Software"),
]
bad = 0
for title, ids, src, want in CASES:
    got = r.category_of(title, ids, src)
    if got != want:
        bad += 1
        print("FAIL", title, ids, "->", got, "expected", want)

class Item:
    def __init__(self, title, ids=(), source=""):
        self.title, self.category_ids, self.source = title, ids, source

for title, ids, cat, want in [
    ("ubuntu.iso", (), "Movies", False), ("ubuntu.iso", (), "Software", True),
    ("Some Album FLAC", (), "Movies", False), ("Movie.2010.1080p.BluRay", (), "Movies", True),
]:
    if r.matches_category(Item(title, ids), cat) != want:
        bad += 1
        print("FAIL matches_category", title, cat)
print(f"{len(CASES) + 4 - bad} checks passed, {bad} failed")
sys.exit(1 if bad else 0)
