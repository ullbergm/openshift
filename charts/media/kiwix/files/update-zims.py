#!/usr/bin/env python3
"""
Kiwix ZIM Updater
Fetches the official Kiwix library catalog (library_zim.xml), finds the
latest version of each configured book by its "name" attribute (e.g.
wikipedia_en_all_mini), downloads any missing or updated ZIM files, and
removes outdated versions.

Books renamed upstream can be listed in ZIM_SUPERSEDED as "new=old" pairs
(old being the previous filename prefix); once the new book is on disk the
old-named files are dropped from the library and deleted.

Large files come from the fastest mirror, timed on a short read (the
metalink priority is often far from it). Downloads resume: an interrupted
download leaves <file>.part behind and the next run continues it with an HTTP
Range request. Each download gets at most ZIM_DOWNLOAD_BUDGET_HOURS per run and
the whole run ZIM_RUN_BUDGET_HOURS, so a huge book is fetched over several runs
without holding up the others. Books are handled smallest first. A download
(or a file already on disk) whose size does not match the catalog is not
trusted.

Every run ends by reconciling library.xml with the disk: entries for missing
files are dropped, only the newest version of a book is served, and a book
whose newest file is not registered gets registered.
"""
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

LIBRARY_URL = "https://download.kiwix.org/library/library_zim.xml"
DATA_DIR = Path(os.environ.get("ZIM_DATA_DIR", "/data"))
ZIM_BOOKS = [b.strip() for b in os.environ.get("ZIM_BOOKS", "").split(",") if b.strip()]
# {new book name: old filename prefix} for books renamed in the catalog.
ZIM_SUPERSEDED = dict(
    pair.strip().split("=", 1)
    for pair in os.environ.get("ZIM_SUPERSEDED", "").split(",")
    if "=" in pair
)

METALINK_NS = "urn:ietf:params:xml:ns:metalink"

STARTED = time.monotonic()
RUN_BUDGET = float(os.environ.get("ZIM_RUN_BUDGET_HOURS", "20")) * 3600
DOWNLOAD_BUDGET = float(os.environ.get("ZIM_DOWNLOAD_BUDGET_HOURS", "6")) * 3600
DOWNLOAD_ATTEMPTS = 5
# Mirrors are timed before downloads larger than PROBE_MIN_SIZE.
PROBE_MIN_SIZE = 100 * 1024 * 1024
PROBE_BYTES = 16 * 1024 * 1024
PROBE_SECONDS = 15

# "<book>[_<flavour>]_<YYYY-MM>[<letter>].zim"; the letter marks a re-release
# (gutenberg_mul_all_2026-11c). kiwix-serve serves a file under its name
# without the date, so two versions of a book collide on one URL.
DATE_SUFFIX = re.compile(r"_\d{4}-\d{2}[a-z]?\.zim$")


def url_name(zim_name):
    """The URL path kiwix-serve gives a ZIM file: its name without the date."""
    return DATE_SUFFIX.sub("", zim_name)


def version_key(zim_name):
    """Sort key putting the newest version of a book last."""
    m = DATE_SUFFIX.search(zim_name)
    return m.group(0) if m else ""


def book_files(book, suffix=".zim"):
    """Files on disk that are versions of `book` (any flavour)."""
    version_re = re.compile(
        rf"{re.escape(book)}(_[a-z]+)?_\d{{4}}-\d{{2}}[a-z]?{re.escape(suffix)}"
    )
    return [f for f in DATA_DIR.glob(f"{book}_*{suffix}") if version_re.fullmatch(f.name)]


def remaining_budget():
    return RUN_BUDGET - (time.monotonic() - STARTED)

# Preferred flavour order when a book is published in several; lower wins.
# Books without a flavour only come in one variant and rank with maxi.
FLAVOUR_RANK = {"maxi": 0, "": 0, "nopic": 1, "mini": 2}


def fetch_latest_entries(book_names):
    """
    Stream-parse the Kiwix library_zim.xml catalog and return the entry
    of the preferred flavour (maxi, then nopic, then mini) for each
    requested book name, taking the newest date within that flavour.

    Book names use underscores and match the "name" XML attribute, e.g.:
      wikipedia_en_all_mini, wiktionary_en_all, ifixit_mul_all
    """
    wanted = set(book_names)
    # best[name] = {"url": ..., "date": ..., "title": ..., "rank": ...}
    best = {}

    print(f"Fetching Kiwix library catalog from {LIBRARY_URL} ...")
    try:
        req = urllib.request.Request(
            LIBRARY_URL, headers={"User-Agent": "kiwix-zim-updater/1.0"}
        )
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=120, context=ctx) as resp:
            for event, elem in ET.iterparse(resp, events=["end"]):
                if elem.tag != "book":
                    continue
                name = elem.get("name", "")
                if name not in wanted:
                    elem.clear()
                    continue
                url = elem.get("url", "")
                date = elem.get("date", "")
                if not url:
                    elem.clear()
                    continue
                rank = FLAVOUR_RANK.get(elem.get("flavour", ""), len(FLAVOUR_RANK))
                current = best.get(name)
                if current is None or (rank, current["date"]) < (current["rank"], date):
                    best[name] = {
                        "url": url,
                        "date": date,
                        "title": elem.get("title", name),
                        "rank": rank,
                        # The catalog gives sizes in KiB.
                        "size": int(elem.get("size") or 0) * 1024,
                    }
                elem.clear()
    except Exception as e:
        print(f"ERROR: Failed to fetch library catalog: {e}")
        return {}

    return best


def resolve_meta4(meta4_url):
    """
    Fetch a MirrorBrain .meta4 Metalink 4 file and return its HTTP URLs in
    priority order. Falls back to the URL without .meta4 if the file cannot
    be fetched or parsed.
    """
    try:
        req = urllib.request.Request(
            meta4_url, headers={"User-Agent": "kiwix-zim-updater/1.0"}
        )
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            tree = ET.parse(resp)
    except Exception as e:
        print(f"  WARNING: could not fetch meta4 ({e}), falling back to direct URL")
        return [meta4_url.removesuffix(".meta4")]

    root = tree.getroot()
    candidates = []
    for file_elem in root.findall(f"{{{METALINK_NS}}}file"):
        for url_elem in file_elem.findall(f"{{{METALINK_NS}}}url"):
            href = (url_elem.text or "").strip()
            if not href.startswith("http"):
                continue
            priority = int(url_elem.get("priority", 999))
            candidates.append((priority, href))

    if not candidates:
        print("  WARNING: no HTTP URLs in meta4, falling back to direct URL")
        return [meta4_url.removesuffix(".meta4")]

    candidates.sort(key=lambda x: x[0])
    return [href for _, href in candidates]


def probe_speed(url, nbytes=PROBE_BYTES, timeout=PROBE_SECONDS):
    """Bytes per second fetching the first `nbytes` of `url`; 0 on failure."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "kiwix-zim-updater/1.0", "Range": f"bytes=0-{nbytes - 1}"}
    )
    start = time.monotonic()
    got = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as resp:
            while got < nbytes and time.monotonic() - start < timeout:
                chunk = resp.read(min(1024 * 1024, nbytes - got))
                if not chunk:
                    break
                got += len(chunk)
    except Exception:
        return 0
    return got / max(time.monotonic() - start, 0.001)


def rank_mirrors(urls, size):
    """
    Order mirrors fastest first. MirrorBrain's priority is often far from the
    fastest (one mirror gave 0.3 MB/s, another 11 MB/s for the same file), so
    for large files each mirror is timed on a short ranged read.
    """
    if len(urls) < 2 or size < PROBE_MIN_SIZE:
        return urls
    speeds = {u: probe_speed(u) for u in urls}
    ranked = sorted(urls, key=lambda u: speeds[u], reverse=True)
    for u in ranked:
        print(f"  Mirror {speeds[u] / (1024 * 1024):6.1f} MB/s  {u}")
    return [u for u in ranked if speeds[u] > 0] or urls


def size_matches(actual, expected):
    """The catalog rounds sizes to KiB; accept anything within that."""
    return not expected or abs(actual - expected) < 1024


def download_file(mirrors, dest, expected_size=0):
    """
    Download `dest` from the first of `mirrors` through <dest>.part, resuming
    a .part left by an earlier run and moving to the next mirror when one
    fails. Returns "done", "deferred" (out of time; the .part is kept for the
    next run) or "failed".
    """
    tmp = Path(str(dest) + ".part")
    budget = min(DOWNLOAD_BUDGET, remaining_budget())
    deadline = time.monotonic() + budget
    print(f"  Downloading {dest.name} (budget {budget / 3600:.1f} h) ...")
    ctx = ssl.create_default_context()

    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        url = mirrors[(attempt - 1) % len(mirrors)]
        if attempt == 1 or len(mirrors) > 1:
            print(f"  From {url}")
        have = tmp.stat().st_size if tmp.exists() else 0
        headers = {"User-Agent": "kiwix-zim-updater/1.0"}
        if have:
            headers["Range"] = f"bytes={have}-"
            print(f"  Resuming at {have // (1024 * 1024)} MB")
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=300, context=ctx) as resp:
                if have and resp.status != 206:
                    print("  Server ignored the range request; starting over")
                    have = 0
                length = int(resp.headers.get("Content-Length", 0))
                total = have + length if length else expected_size
                downloaded = have
                last_report = have
                with open(tmp, "ab" if have else "wb") as f:
                    while True:
                        if time.monotonic() > deadline:
                            print(
                                f"  Out of time at {downloaded // (1024 * 1024)} MB"
                                + (f" of {total // (1024 * 1024)} MB" if total else "")
                                + "; the next run resumes it"
                            )
                            return "deferred"
                        chunk = resp.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total and downloaded - last_report >= 1024 * 1024 * 1024:
                            print(
                                f"  Progress: {downloaded * 100 // total}% "
                                f"({downloaded // (1024 * 1024)} MB / {total // (1024 * 1024)} MB)",
                                flush=True,
                            )
                            last_report = downloaded
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:
                # The .part is already complete (or longer than the file).
                m = re.search(r"/(\d+)", e.headers.get("Content-Range", ""))
                if m and int(m.group(1)) == have:
                    total = downloaded = have
                else:
                    print("  Stale partial download; starting over")
                    tmp.unlink(missing_ok=True)
                    continue
            else:
                print(f"  ERROR: download failed (attempt {attempt}): {e}")
                if time.monotonic() > deadline:
                    return "deferred"
                time.sleep(min(60 * attempt, 300))
                continue
        except Exception as e:
            # A dropped connection: keep what we have and resume.
            print(f"  ERROR: download interrupted (attempt {attempt}): {e}")
            if time.monotonic() > deadline:
                return "deferred"
            time.sleep(min(60 * attempt, 300))
            continue

        size = tmp.stat().st_size
        if (total and size != total) or not size_matches(size, expected_size):
            # The stream ended early without an error; resume from here.
            print(
                f"  Incomplete: {size} bytes, expected {total or expected_size}"
                f" (attempt {attempt})"
            )
            continue
        tmp.rename(dest)
        print(f"  Done: {dest.name} ({size // (1024 * 1024)} MB)")
        return "done"

    print(f"  ERROR: giving up on {dest.name} for this run; the .part is kept")
    return "failed"


def add_to_library(zim_path):
    """Register a ZIM file with the Kiwix library XML via kiwix-manage."""
    library_xml = DATA_DIR / "library.xml"
    cmd = ["kiwix-manage", str(library_xml), "add", str(zim_path)]
    print(f"  Updating library: kiwix-manage library.xml add {zim_path.name}")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            print(f"  ERROR: kiwix-manage add failed: {(result.stderr or result.stdout).strip()}")
            return False
        print("  Library updated successfully.")
        return True
    except FileNotFoundError:
        print("  WARNING: kiwix-manage not found; skipping library update")
    except Exception as e:
        print(f"  WARNING: kiwix-manage error: {e}")
    return False


def library_books():
    """[(id, file name)] of every book in library.xml."""
    try:
        root = ET.parse(DATA_DIR / "library.xml").getroot()
    except Exception as e:
        print(f"  WARNING: could not read library.xml: {e}")
        return []
    return [
        (b.get("id"), Path(b.get("path", "")).name)
        for b in root.iter("book")
        if b.get("id")
    ]


def library_ids_for(zim_path):
    """Return the library.xml book IDs whose path points at the given ZIM file."""
    library_xml = DATA_DIR / "library.xml"
    try:
        root = ET.parse(library_xml).getroot()
    except Exception as e:
        print(f"  WARNING: could not read library.xml: {e}")
        return []
    return [
        b.get("id")
        for b in root.iter("book")
        if b.get("id") and Path(b.get("path", "")).name == zim_path.name
    ]


def remove_from_library(zim_path):
    """Remove a ZIM file entry from the Kiwix library XML via kiwix-manage."""
    library_xml = DATA_DIR / "library.xml"
    # kiwix-manage removes by ZIM ID, not by path.
    ids = library_ids_for(zim_path)
    if not ids:
        print(f"  No library entry for {zim_path.name}")
        return
    cmd = ["kiwix-manage", str(library_xml), "remove", *ids]
    print(f"  Updating library: kiwix-manage library.xml remove {zim_path.name}")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            print(f"  WARNING: kiwix-manage remove failed: {result.stderr.strip()}")
        else:
            print("  Library entry removed successfully.")
    except FileNotFoundError:
        print("  WARNING: kiwix-manage not found; skipping library cleanup")
    except Exception as e:
        print(f"  WARNING: kiwix-manage remove error: {e}")


def remove_superseded(book):
    """Drop files left behind under a book's pre-rename filename prefix."""
    old_prefix = ZIM_SUPERSEDED.get(book)
    if not old_prefix:
        return
    for old in sorted(DATA_DIR.glob(f"{old_prefix}_*.zim")):
        print(f"  Removing superseded file: {old.name}")
        remove_from_library(old)
        old.unlink(missing_ok=True)


def main():
    if not ZIM_BOOKS:
        print("No ZIM books configured. Set ZIM_BOOKS environment variable.")
        print("Example: ZIM_BOOKS=wikipedia_en_all_mini,wiktionary_en_all")
        sys.exit(0)

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    catalog = fetch_latest_entries(ZIM_BOOKS)
    if not catalog:
        sys.exit(1)

    errors, deferred = [], []

    # Smallest first, so the large books cannot hold up the rest.
    books = sorted(ZIM_BOOKS, key=lambda b: catalog.get(b, {}).get("size", 0))
    for book in books:
        print(f"\n=== {book} ===")
        entry = catalog.get(book)
        if not entry:
            print(
                f"  Not found in catalog. Check the name against:\n"
                f"    {LIBRARY_URL}"
            )
            errors.append(book)
            continue

        # library_zim.xml urls are .zim.meta4 MirrorBrain metalink files.
        # Parse the meta4 to get the best mirror URL for the actual ZIM.
        meta4_url = entry["url"]
        filename = meta4_url.split("/")[-1].split("?")[0].removesuffix(".meta4")
        dest = DATA_DIR / filename
        expected = entry["size"]

        # A partial download of an older release can never be resumed.
        for stale in book_files(book, ".zim.part"):
            if stale.name != filename + ".part":
                print(f"  Removing stale partial download: {stale.name}")
                stale.unlink(missing_ok=True)

        if dest.exists():
            if size_matches(dest.stat().st_size, expected):
                print(f"  Already present: {filename} (catalog date: {entry['date']})")
                remove_superseded(book)
                continue
            print(
                f"  {filename} is {dest.stat().st_size} bytes, the catalog says "
                f"{expected}: it is truncated, downloading it again"
            )
            remove_from_library(dest)
            dest.unlink()

        if remaining_budget() <= 0:
            print("  Run budget used up; deferred to the next run")
            deferred.append(book)
            continue

        print(f"  Resolving {meta4_url.split('/')[-1]} ...")
        mirrors = rank_mirrors(resolve_meta4(meta4_url), expected)

        # Old versions; one previous file is kept as a rollback cache.
        old_versions = [f for f in book_files(book) if f != dest]

        result = download_file(mirrors, dest, expected)
        if result == "deferred":
            deferred.append(book)
            continue
        if result != "done":
            errors.append(book)
            continue
        if not add_to_library(dest):
            # Keep serving the old version; the new file is probably damaged.
            print(f"  Not registered; removing {filename} and keeping the old version")
            dest.unlink(missing_ok=True)
            errors.append(book)
            continue

        if old_versions:
            old_versions.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            keep_previous, removable = old_versions[0], old_versions[1:]
            # Keep one rollback file on disk, but not in library.xml.
            print(f"  Keeping one previous version on disk: {keep_previous.name}")
            remove_from_library(keep_previous)
            for old in removable:
                remove_from_library(old)
                print(f"  Removing old version: {old.name}")
                old.unlink(missing_ok=True)

        remove_superseded(book)

    reconcile_library(books)

    if deferred:
        print(f"\nDeferred to the next run (partial downloads kept): {deferred}")
    if errors:
        print(f"\nErrors for: {errors}")
        sys.exit(1)


def reconcile_library(books):
    """
    Make library.xml match the disk: drop entries whose file is gone, serve
    only the newest version of each book, and register a configured book's
    newest file when no version of it is registered.
    """
    print("\n=== Reconciling library.xml ===")
    entries = library_books()
    on_disk = {f.name for f in DATA_DIR.glob("*.zim")}
    stale = [(i, n) for i, n in entries if n not in on_disk]
    for i, n in stale:
        print(f"  Dropping entry for missing file {n}")

    groups = {}
    for i, n in entries:
        if n in on_disk:
            groups.setdefault(url_name(n), []).append((i, n))
    shadowed = []
    for members in groups.values():
        members.sort(key=lambda m: version_key(m[1]))
        for i, n in members[:-1]:
            print(f"  Dropping older version {n} (newer: {members[-1][1]})")
            shadowed.append((i, n))

    drop = [i for i, _ in stale + shadowed]
    if drop:
        cmd = ["kiwix-manage", str(DATA_DIR / "library.xml"), "remove", *drop]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print(f"  WARNING: kiwix-manage remove failed: {result.stderr.strip()}")

    registered = {n for _, n in library_books()}
    for book in books:
        files = sorted(book_files(book), key=lambda p: version_key(p.name), reverse=True)
        if not files or any(f.name in registered for f in files):
            continue
        for f in files:
            print(f"  {book} has no registered version; adding {f.name}")
            if add_to_library(f):
                break
    print(f"  {len(drop)} entries dropped")


if __name__ == "__main__":
    main()
