from pathlib import Path

from modules.common import BROWSER_MARKERS

# (artifact_key, magic_bytes, offset)
SIGNATURES = [
    ("evtx", b"ElfFile\x00", 0),
    ("registry", b"regf", 0),
    ("prefetch", b"MAM\x04", 0),
    ("prefetch", b"SCCA", 4),
    ("mft", b"FILE0", 0),
    ("mft", b"FILE*", 0),
]

_SQLITE_MAGIC = b"SQLite format 3\x00"

_HEADER_READ_SIZE = max(
    [offset + len(magic) for _, magic, offset in SIGNATURES] + [len(_SQLITE_MAGIC)]
)


def testFileMagic(item: Path | str, magicBytes: bytes, offset: int = 0) -> bool:
    try:
        with open(item, "rb") as f:
            f.seek(offset)
            return f.read(len(magicBytes)) == magicBytes
    except OSError:
        return False


def _match_header(header: bytes) -> str | None:
    for category, magic, offset in SIGNATURES:
        if header[offset : offset + len(magic)] == magic:
            return category
    return None

def _match_filename(item: Path) -> str | None:
    name = item.name.lower()
    if name.endswith(".csv"):
        return None
    if name == "$j" or name.endswith(("_$j", "-$j")) or ("usnjrnl" in name and "$max" not in name):
        return "usnjrnl"
    if name.startswith("amcache") and name.endswith(".hve"):
        return "amcache"
    if name.endswith((".automaticdestinations-ms", ".customdestinations-ms")):
        return "jumplists"
    return None

def _match_browsing_history(item: Path, header: bytes) -> str | None:
    """Flags browser history stores; the file name and a known browser folder must both match."""
    name = item.name.lower()
    if name == "webcachev01.dat":
        return "browsing"
    if name not in ("history", "places.sqlite"):
        return None
    if not {part.lower() for part in item.parts} & set(BROWSER_MARKERS):
        return None
    if not header.startswith(_SQLITE_MAGIC):
        return None
    return "browsing"

def scanDirectory(directory: Path | str) -> dict[str, list[Path]]:
    target_path = Path(directory)
    files: dict[str, list[Path]] = {
        "evtx": [],
        "registry": [],
        "prefetch": [],
        "mft": [],
        "usnjrnl": [],
        "amcache": [],
        "jumplists": [],
        "browsing": [],
    }

    if not target_path.is_dir():
        return files

    for item in target_path.rglob("*"):
        try:
            if not item.is_file():
                continue
            with item.open("rb") as f:
                header = f.read(_HEADER_READ_SIZE)
        except OSError:
            continue

        # File name wins so Amcache.hve is not swallowed by the generic registry signature
        category = _match_filename(item) or _match_header(header) or _match_browsing_history(item, header)
        if category:
            files[category].append(item)

    return files