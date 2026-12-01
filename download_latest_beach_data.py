#!/usr/bin/env python3
"""Download the latest beach profile data files for Oregon and Washington.

Two data pathways feed the same download/sync logic:
  - Oregon (DOGAMI): recursively scans the NANOOS WebDAV BeachProfile_data
    directory for .mat files.
  - Washington (WA Ecology): first tries to download a newer copy of
    waecy_profiles_urls_ncei.csv from the WA Ecology server (keeping the
    existing local copy if that fails), then reads .mat file URLs from
    data/waecy_profiles_urls_ncei.csv.  Each file is named
    '<Cell><N>_ReducedData.mat' and is assigned to its littoral cell via the
    catalog (or the filename prefix with trailing digits removed).
Local files are only updated when the remote version is newer based on the
Last-Modified response header.

Data flow overview:
  1. Collect remote .mat URLs: crawl the WebDAV tree (Oregon) and/or read
     the WA URL list (Washington), per --state / --littoral-cell.
  2. For each remote file, compare the Last-Modified header against the local
     file's mtime.  Skip files that are already current.
  3. Download new/updated files into data/latest_beach_data/ (the staging area).
  4. After downloading, call sync_staged_to_existing() to move each .mat file
     from the staging area into the correct subfolder of data/ (the permanent
     working directory), using the littoral cell catalog to determine folder names.
  5. Log every download and move event to CSV files so the BagIt packager and
     pipeline orchestrator can detect which cells have new data.

Usage examples:
    # Normal run (download and sync):
    python download_latest_beach_data.py

    # Download/sync only one littoral cell:
    python download_latest_beach_data.py --littoral-cell NeskowinLC

    # Run only the Washington pathway:
    python download_latest_beach_data.py --state washington

    # Preview what would be downloaded without writing files:
    python download_latest_beach_data.py --dry-run

    # Use a different catalog or output location:
    python download_latest_beach_data.py --catalog-file info_jsons/LittoralCell_Catalog.json
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlparse, unquote
from urllib.request import Request, urlopen


# Base URL of the NANOOS WebDAV server that hosts the DOGAMI beach profile data.
# The trailing slash is required for correct urljoin() behaviour in crawl_remote_files.
DEFAULT_BASE_URL = "https://coho.nanoos.org/dav/BeachProfile_data/"
# CSV listing the Washington Dept. of Ecology .mat file URLs (one URL per row).
DEFAULT_WA_URL_FILE = "data/waecy_profiles_urls_ncei.csv"
# Remote copy of that CSV; a newer version is fetched before each Washington run.
DEFAULT_WA_URL_LIST_URL = (
    "https://fortress.wa.gov/ecy/gispublic/appresources/SEA/nanoos/wa_data_ncei/"
    "waecy_profiles_urls_ncei.csv"
)
# Number of seconds to wait for a server response before giving up.
DEFAULT_TIMEOUT_SECONDS = 30
# Catalog 'state' values that select each data processing pathway.
OREGON_STATE = "Oregon"
WASHINGTON_STATE = "Washington"


class LinkParser(HTMLParser):
    """Minimal HTML parser that extracts href values from anchor (<a>) tags.

    Used to scrape the directory-listing pages returned by the WebDAV server.
    Only href attributes are collected; the link text is ignored.
    """

    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []  # accumulated list of href strings

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return  # only interested in anchor tags
        href = dict(attrs).get("href")
        if href:
            self.links.append(href)


@dataclass
class RemoteFile:
    """Represents a single file discovered on the remote WebDAV server.

    Attributes:
        url:           Full URL to download the file.
        relative_path: Path of the file relative to the WebDAV base URL,
                       used to construct the local staging path.
    """
    url: str
    relative_path: Path


def normalize_base_url(base_url: str) -> str:
    """Ensure the base URL ends with a trailing slash.

    urljoin() requires the base to end with '/' when constructing child URLs;
    without it the last path segment is treated as a filename and is replaced.
    """
    if not base_url.endswith("/"):
        return base_url + "/"
    return base_url


def fetch_index_links(url: str, timeout: int) -> list[str]:
    """Fetch a directory-listing page and return all href values found.

    Sends a GET request to the URL and parses the HTML for anchor tag hrefs.
    Returns an empty list when the response is not HTML (e.g. a binary file),
    which prevents accidentally processing non-directory responses.

    Args:
        url:     URL of the directory index page to fetch.
        timeout: HTTP request timeout in seconds.

    Returns:
        List of raw href strings parsed from anchor tags.
    """
    request = Request(url, method="GET")
    with urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get("Content-Type", "")
        if "html" not in content_type.lower():
            # Not an HTML listing page; skip silently.
            return []
        html = response.read().decode("utf-8", errors="replace")

    parser = LinkParser()
    parser.feed(html)
    return parser.links


def crawl_remote_files(base_url: str, timeout: int, extension: str) -> list[RemoteFile]:
    """Recursively crawl a WebDAV directory tree and return matching file entries.

    Uses a breadth-/depth-first search starting from base_url.  Directory links
    (hrefs ending with '/') are pushed onto the pending queue; file links matching
    the given extension are collected as RemoteFile records.

    Safety checks prevent the crawler from following links that:
      - Point outside the base URL's scheme/host (cross-origin links).
      - Lead to paths above the base URL (e.g. '../') by checking that the
        target path starts with the base path.
      - Have already been visited (cycle detection via seen_dirs).

    Args:
        base_url:  Root WebDAV URL to start crawling from.
        timeout:   HTTP request timeout in seconds.
        extension: Only files whose path ends with this extension (case-insensitive)
                   are collected.  Pass an empty string to collect all files.

    Returns:
        Sorted list of RemoteFile records (sorted by relative_path, case-insensitive).
    """
    parsed_base = urlparse(base_url)
    base_path = parsed_base.path  # used to reject links that escape the base

    pending_dirs = [base_url]          # directories yet to be visited
    seen_dirs: set[str] = set()        # visited directories (cycle guard)
    files: list[RemoteFile] = []

    while pending_dirs:
        current_dir = pending_dirs.pop()
        if current_dir in seen_dirs:
            continue  # already crawled; skip to prevent infinite loops
        seen_dirs.add(current_dir)

        for href in fetch_index_links(current_dir, timeout=timeout):
            # Skip the standard './' and '../' navigation entries.
            if href in {"../", "./"}:
                continue

            target_url = urljoin(current_dir, href)
            parsed_target = urlparse(target_url)

            # Reject cross-origin links (different scheme or host).
            if parsed_target.scheme != parsed_base.scheme or parsed_target.netloc != parsed_base.netloc:
                continue
            # Reject links that would escape above the base directory.
            if not parsed_target.path.startswith(base_path):
                continue

            if href.endswith("/"):
                # It's a subdirectory; queue it for crawling.
                pending_dirs.append(target_url)
                continue

            # Skip files that don't match the requested extension.
            if extension and not parsed_target.path.lower().endswith(extension.lower()):
                continue

            # Compute the path relative to the base URL for use as the local path.
            relative = unquote(parsed_target.path[len(base_path):]).lstrip("/")
            files.append(RemoteFile(url=target_url, relative_path=Path(relative)))

    files.sort(key=lambda item: str(item.relative_path).lower())
    return files


def cell_name_from_filename(file_name: str, transect_to_catalog_cell: dict[str, str]) -> str:
    """Return the littoral cell for a Washington '<Cell><N>_ReducedData.mat' file.

    The littoral cell name is the part of the filename before '_ReducedData.mat'
    (e.g. 'NorthBeach1').  The catalog lists these as transects of the cell
    (e.g. 'NorthBeach1' -> 'NorthBeach'), so the catalog is consulted first.
    If the file is not in the catalog, trailing digits are stripped from the
    prefix ('LongBeach49' -> 'LongBeach').
    """
    prefix = extract_transect_name(file_name)
    catalog_cell = transect_to_catalog_cell.get(prefix)
    if catalog_cell is not None:
        return catalog_cell
    return prefix.rstrip("0123456789") or prefix


def refresh_wa_url_file(list_url: str, url_file: Path, timeout: int, dry_run: bool) -> None:
    """Try to replace the local Washington URL list with the remote copy.

    The remote CSV is used only if it downloads successfully and contains at
    least one http(s) URL.  On any failure (e.g. 404, network error, empty or
    non-CSV response) the existing local file is kept and a message is printed.
    In dry-run mode the remote file is fetched and checked but not written.
    """
    try:
        with urlopen(Request(list_url, method="GET"), timeout=timeout) as response:
            content = response.read()
    except Exception as exc:
        print(f"[Washington] Could not download URL list from {list_url} ({exc}); using existing {url_file}.")
        return

    text = content.decode("utf-8-sig", errors="replace")
    url_count = sum(
        1
        for row in csv.reader(text.splitlines())
        if any(cell.strip().lower().startswith(("http://", "https://")) for cell in row)
    )
    if url_count == 0:
        print(f"[Washington] Remote URL list at {list_url} has no URLs; using existing {url_file}.")
        return

    if url_file.exists() and url_file.read_bytes() == content:
        print(f"[Washington] URL list is up to date ({url_count} URLs).")
        return

    if dry_run:
        print(f"[Washington] Dry run: would update {url_file} from {list_url} ({url_count} URLs).")
        return

    url_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = url_file.with_name(url_file.name + ".tmp")
    tmp_path.write_bytes(content)
    tmp_path.replace(url_file)
    print(f"[Washington] Updated {url_file} from {list_url} ({url_count} URLs).")


def read_wa_url_list(
    url_file: Path,
    extension: str,
    transect_to_catalog_cell: dict[str, str],
) -> list[RemoteFile]:
    """Read the Washington .mat file URLs from a CSV and return RemoteFile records.

    The first cell of each row that looks like an http(s) URL is used, so the
    file may or may not have a header row.  Each file is staged under a folder
    named for its littoral cell (e.g. 'NorthBeach/NorthBeach1_ReducedData.mat')
    so sync_staged_to_existing() places it in data/<cell>/.
    """
    files: list[RemoteFile] = []
    seen: set[str] = set()
    with url_file.open("r", newline="", encoding="utf-8-sig") as fin:
        for row in csv.reader(fin):
            url = next(
                (cell.strip() for cell in row if cell.strip().lower().startswith(("http://", "https://"))),
                None,
            )
            if url is None or url in seen:
                continue
            seen.add(url)

            file_name = unquote(Path(urlparse(url).path).name)
            if extension and not file_name.lower().endswith(extension.lower()):
                continue

            cell = cell_name_from_filename(file_name, transect_to_catalog_cell)
            files.append(RemoteFile(url=url, relative_path=Path(cell) / file_name))

    files.sort(key=lambda item: str(item.relative_path).lower())
    return files


def get_remote_last_modified(url: str, timeout: int) -> datetime | None:
    """Retrieve the Last-Modified timestamp for a remote file using a HEAD request.

    Returns None when the request fails or the header is missing/unparseable,
    in which case callers should fall back to a conservative 'always download'
    policy (see should_download).

    Args:
        url:     Full URL of the file to check.
        timeout: HTTP request timeout in seconds.

    Returns:
        Timezone-aware UTC datetime, or None on any failure.
    """
    try:
        request = Request(url, method="HEAD")
        with urlopen(request, timeout=timeout) as response:
            header = response.headers.get("Last-Modified")
    except Exception:
        return None

    if not header:
        return None

    try:
        dt = parsedate_to_datetime(header)
        if dt.tzinfo is None:
            # Some servers omit timezone info; assume UTC.
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def should_download(remote_time: datetime | None, local_path: Path) -> bool:
    """Decide whether a remote file needs to be downloaded.

    Rules:
      - If no local copy exists, always download.
      - If the remote Last-Modified time is unknown (None), skip to avoid
        clobbering a potentially newer local file with an unknown remote file.
      - If the remote is strictly newer than the local file's mtime, download.

    Args:
        remote_time: Last-Modified timestamp from the HTTP HEAD response, or None.
        local_path:  Path to the local file (may not exist).

    Returns:
        True if the file should be (re-)downloaded.
    """
    if not local_path.exists():
        return True
    if remote_time is None:
        # Cannot determine recency; conservatively skip to avoid data loss.
        return False

    local_mtime = datetime.fromtimestamp(local_path.stat().st_mtime, tz=timezone.utc)
    return remote_time > local_mtime


def download_file(url: str, local_path: Path, timeout: int) -> None:
    """Download a remote file to a local path, streaming in 1 MB chunks.

    Creates any missing parent directories before writing.  Streaming avoids
    loading the entire file into memory at once, which is important for large
    .mat files.

    Args:
        url:        Full URL to download.
        local_path: Destination file path (will be created or overwritten).
        timeout:    HTTP request timeout in seconds.
    """
    local_path.parent.mkdir(parents=True, exist_ok=True)

    request = Request(url, method="GET")
    with urlopen(request, timeout=timeout) as response, local_path.open("wb") as out_file:
        while True:
            chunk = response.read(1024 * 1024)  # read in 1 MB blocks
            if not chunk:
                break
            out_file.write(chunk)


def update_mtime(local_path: Path, remote_time: datetime | None) -> None:
    """Set a local file's modification time to match the remote Last-Modified time.

    Keeping the local mtime in sync with the remote server means future runs of
    should_download() will correctly identify files that have not changed.
    Does nothing when remote_time is None.
    """
    if remote_time is None:
        return
    ts = remote_time.timestamp()
    os.utime(local_path, (ts, ts))  # (atime, mtime)


def upsert_download_log_entry(log_path: Path, relative_path: Path, source_url: str) -> None:
    """Record only the latest successful download timestamp for each file.

    The download log is maintained as one row per relative_path. When a file is
    downloaded again, its row is updated in place (by rewrite) with the new
    timestamp_utc and source_url rather than appending another attempt record.

    Columns: timestamp_utc, relative_path, source_url
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    normalized_relpath = str(relative_path).replace("\\", "/")

    rows_by_path: dict[str, dict[str, str]] = {}
    if log_path.exists():
        with log_path.open("r", newline="", encoding="utf-8") as log_file:
            reader = csv.DictReader(log_file)
            for row in reader:
                relpath = (row.get("relative_path") or "").strip()
                if not relpath:
                    continue
                rows_by_path[relpath] = {
                    "timestamp_utc": (row.get("timestamp_utc") or "").strip(),
                    "relative_path": relpath,
                    "source_url": (row.get("source_url") or "").strip(),
                }

    rows_by_path[normalized_relpath] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "relative_path": normalized_relpath,
        "source_url": source_url,
    }

    with log_path.open("w", newline="", encoding="utf-8") as log_file:
        writer = csv.DictWriter(
            log_file,
            fieldnames=["timestamp_utc", "relative_path", "source_url"],
        )
        writer.writeheader()
        for relpath in sorted(rows_by_path.keys()):
            writer.writerow(rows_by_path[relpath])


def upsert_move_log_entry(
    log_path: Path,
    source_path: Path,
    destination_path: Path,
    reason: str,
) -> None:
    """Record only the latest moved timestamp for each destination file.

    The moved-data log is maintained as one row per destination_path.  When a
    file is moved again, that row is updated (by rewrite) with the latest
    timestamp and source_path, instead of appending another attempt row.

    For compatibility with downstream readers, the existing columns are retained
    and status is always written as 'moved'.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    normalized_source = str(source_path).replace("\\", "/")
    normalized_destination = str(destination_path).replace("\\", "/")

    rows_by_destination: dict[str, dict[str, str]] = {}
    if log_path.exists():
        with log_path.open("r", newline="", encoding="utf-8") as log_file:
            reader = csv.DictReader(log_file)
            for row in reader:
                status = (row.get("status") or "").strip().lower()
                dest_path = (row.get("destination_path") or "").strip()
                if status != "moved" or not dest_path:
                    continue
                rows_by_destination[dest_path] = {
                    "timestamp_utc": (row.get("timestamp_utc") or "").strip(),
                    "status": "moved",
                    "source_path": (row.get("source_path") or "").strip(),
                    "destination_path": dest_path,
                    "reason": (row.get("reason") or "").strip(),
                }

    rows_by_destination[normalized_destination] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "status": "moved",
        "source_path": normalized_source,
        "destination_path": normalized_destination,
        "reason": reason,
    }

    with log_path.open("w", newline="", encoding="utf-8") as log_file:
        writer = csv.DictWriter(
            log_file,
            fieldnames=[
                "timestamp_utc",
                "status",
                "source_path",
                "destination_path",
                "reason",
            ],
        )
        writer.writeheader()
        for destination in sorted(rows_by_destination.keys()):
            writer.writerow(rows_by_destination[destination])


def load_littoral_catalog(catalog_path: Path) -> dict:
    """Load and return the littoral cell catalog JSON from disk.

    Called at startup to populate the transect-to-cell lookup maps used when
    deciding which data/ subfolder a downloaded .mat file belongs to.
    """
    with catalog_path.open("r", encoding="utf-8") as fcat:
        return json.load(fcat)


def build_transect_to_catalog_cell_map(catalog: dict) -> dict[str, str]:
    """Build a flat lookup from transect short name to littoral cell key.

    Iterates over the catalog and inverts the cell -> transects list relationship
    so that 'Bay1' -> 'BayoceanLC', 'Neh1' -> 'NehalemLC', etc.
    Used when a staged file's parent folder name doesn't match any known cell.
    """
    transect_to_cell: dict[str, str] = {}
    for cell_key, cell_info in catalog.items():
        for transect in cell_info.get("transects", []):
            transect_to_cell[transect] = cell_key
    return transect_to_cell


def build_existing_transect_folder_map(
    existing_data_dir: Path,
    extension: str,
) -> dict[str, str]:
    """Scan data/ subdirectories and return a mapping from transect name to folder name.

    For example:
        {'Bay1': 'Bayocean', 'Bay2': 'Bayocean', 'Neh1': 'Nehalem', ...}

    This lets infer_existing_subfolder() use the actual on-disk folder name when
    the catalog key and folder name differ (e.g. 'BayoceanLC' vs 'Bayocean').

    Args:
        existing_data_dir: Root data/ directory containing one subfolder per cell.
        extension:         File extension of interest (e.g. '.mat').

    Returns:
        Dict mapping transect short name to the folder it currently lives in.
        Empty dict when existing_data_dir does not exist.
    """
    transect_to_folder: dict[str, str] = {}
    if not existing_data_dir.exists():
        return transect_to_folder

    for folder in existing_data_dir.iterdir():
        if not folder.is_dir():
            continue
        for file_path in folder.glob(f"*{extension}"):
            transect_name = extract_transect_name(file_path.name)
            transect_to_folder[transect_name] = folder.name

    return transect_to_folder


def extract_transect_name(file_name: str) -> str:
    """Extract the transect short name from a .mat filename.

    The DOGAMI naming convention is '<TransectName>_ReducedData.mat', so for
    'Bay1_ReducedData.mat' this returns 'Bay1'.  Falls back to stem-only
    extraction when the '_ReducedData' marker is absent.
    """
    marker = "_ReducedData"
    if marker in file_name:
        return file_name.split(marker, 1)[0]
    return Path(file_name).stem


def infer_existing_subfolder(
    staged_relative_path: Path,
    transect_to_catalog_cell: dict[str, str],
    existing_transect_folder_map: dict[str, str],
) -> str:
    """Determine which data/ subfolder a newly downloaded .mat file belongs to.

    Resolution priority:
      1. Existing transect folder map — if the transect already exists on disk,
         place the new file in the same folder (preserves the existing layout).
      2. Catalog lookup — derive the folder from the catalog cell key, stripping
         the 'LC' suffix (e.g. 'BayoceanLC' -> 'Bayocean') because the on-disk
         folders typically omit that suffix.
      3. Parent-folder fallback — use the staged file's parent directory name,
         again stripping 'LC' if present.

    Args:
        staged_relative_path:        Path of the file relative to the staging directory.
        transect_to_catalog_cell:    Mapping from transect name to catalog cell key.
        existing_transect_folder_map: Mapping from transect name to existing folder name.

    Returns:
        Name of the subfolder (relative to data/) to move the file into.
    """
    transect_name = extract_transect_name(staged_relative_path.name)

    # Priority 1: maintain consistency with any existing file for this transect.
    if transect_name in existing_transect_folder_map:
        return existing_transect_folder_map[transect_name]

    # Priority 2: use the catalog to map transect -> cell, then strip 'LC'.
    cell_name = transect_to_catalog_cell.get(transect_name)
    if cell_name is not None:
        if cell_name.endswith("LC"):
            return cell_name[:-2]  # 'BayoceanLC' -> 'Bayocean'
        return cell_name

    # Priority 3: fall back to the parent folder name from the remote layout.
    parent_name = staged_relative_path.parent.name
    if parent_name.endswith("LC"):
        return parent_name[:-2]
    return parent_name


def files_are_equivalent(source_path: Path, destination_path: Path) -> bool:
    """Return True if source and destination appear to be the same file content.

    Uses a combination of file size and modification time to compare files
    without reading their contents.  This is fast and sufficient for the
    purpose of detecting whether a .mat file in the staging area is identical
    to the one already in data/.

    A tolerance of 1 second is allowed for mtime differences to account for
    FAT32 / NTFS filesystem precision differences.

    Args:
        source_path:      Path to the staged (incoming) file.
        destination_path: Path to the existing file in data/.

    Returns:
        True when both files exist, have identical sizes, and their mtimes
        agree within 1 second.
    """
    if not destination_path.exists():
        return False

    source_stat = source_path.stat()
    destination_stat = destination_path.stat()
    if source_stat.st_size != destination_stat.st_size:
        return False  # different size is a definitive mismatch

    # Allow small timestamp differences from filesystem precision.
    return abs(source_stat.st_mtime - destination_stat.st_mtime) <= 1.0


def sync_staged_to_existing(
    staged_dir: Path,
    existing_data_dir: Path,
    transect_to_catalog_cell: dict[str, str],
    extension: str,
    move_log_path: Path,
) -> tuple[int, int]:
    """Move newly downloaded files from the staging area into the permanent data/ layout.

    For each file in staged_dir, determines the correct subdirectory under
    existing_data_dir using infer_existing_subfolder() and either moves the file
    (logging status='moved') or records it as unchanged when it is already
    identical to the destination (logging status='unchanged').

    After this function runs, the staging directory will be empty of .mat files
    (they have all been moved) and the move log will contain a row for every file
    examined.

    Args:
        staged_dir:                Temporary staging directory (data/latest_beach_data/).
        existing_data_dir:         Root data/ directory to move files into.
        transect_to_catalog_cell:  Catalog-based transect -> cell mapping.
        extension:                 Only process files with this extension.
        move_log_path:             CSV file to append move-event rows to.

    Returns:
        Tuple (moved_count, unchanged_count).
    """
    moved_count = 0
    unchanged_count = 0
    # Snapshot the existing layout before we start moving so the map is
    # consistent for the entire sync operation.
    existing_transect_folder_map = build_existing_transect_folder_map(existing_data_dir, extension)

    if not staged_dir.exists():
        return moved_count, unchanged_count

    for staged_file in staged_dir.rglob("*"):
        if not staged_file.is_file():
            continue
        if extension and staged_file.suffix.lower() != extension.lower():
            continue  # skip non-.mat files (logs, etc.) in the staging area

        relative_staged = staged_file.relative_to(staged_dir)
        subfolder = infer_existing_subfolder(
            relative_staged,
            transect_to_catalog_cell=transect_to_catalog_cell,
            existing_transect_folder_map=existing_transect_folder_map,
        )
        destination_path = existing_data_dir / subfolder / staged_file.name
        destination_path.parent.mkdir(parents=True, exist_ok=True)

        if files_are_equivalent(staged_file, destination_path):
            # File is unchanged — record it but don't overwrite the destination.
            unchanged_count += 1
            continue

        reason = "new file" if not destination_path.exists() else "updated file"
        if destination_path.exists():
            # Remove the old copy so shutil.move doesn't create a nested folder.
            destination_path.unlink()

        shutil.move(str(staged_file), str(destination_path))
        moved_count += 1
        upsert_move_log_entry(
            move_log_path,
            source_path=staged_file,
            destination_path=destination_path,
            reason=reason,
        )

    return moved_count, unchanged_count


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="Base WebDAV directory URL to crawl for Oregon (DOGAMI) data.",
    )
    parser.add_argument(
        "--wa-url-file",
        default=DEFAULT_WA_URL_FILE,
        help="CSV of Washington (WA Ecology) .mat file URLs, one per row.",
    )
    parser.add_argument(
        "--wa-url-list-url",
        default=DEFAULT_WA_URL_LIST_URL,
        help=(
            "Remote URL of the Washington URL-list CSV.  A newer copy is downloaded "
            "over --wa-url-file before each Washington run; if it cannot be "
            "retrieved the existing local file is used.  Pass '' to skip."
        ),
    )
    parser.add_argument(
        "--state",
        choices=["all", "oregon", "washington"],
        default="all",
        help="Which data pathway(s) to run (default: all).",
    )
    parser.add_argument(
        "--output-dir",
        default="data/latest_beach_data",
        help="Directory where downloaded files are saved.",
    )
    parser.add_argument(
        "--extension",
        default=".mat",
        help="Only download files with this extension (default: .mat).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="HTTP timeout in seconds.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be downloaded without writing files.",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="CSV log file path (default: <output-dir>/download_log.csv).",
    )
    parser.add_argument(
        "--existing-data-dir",
        default="data",
        help="Directory containing existing data folders to receive new files.",
    )
    parser.add_argument(
        "--move-log-file",
        default=None,
        help="CSV log file path for moved data (default: <existing-data-dir>/moved_data_log.csv).",
    )
    parser.add_argument(
        "--catalog-file",
        default="info_jsons/LittoralCell_Catalog.json",
        help="Path to LittoralCell_Catalog.json used for transect lookup.",
    )
    parser.add_argument(
        "--littoral-cell",
        default=None,
        help=(
            "Only process this catalog littoral cell key (e.g. NeskowinLC). "
            "If omitted, all cells are processed."
        ),
    )
    return parser.parse_args(list(argv))


def main(argv: Iterable[str]) -> int:
    """Entry point: download remote .mat files and sync them into the data/ directory.

    Steps:
      1. Load the littoral cell catalog to build the transect-to-cell mapping.
      2. Crawl the remote WebDAV directory for .mat files.
      3. Download files that are newer than (or absent from) the local staging area.
      4. Move staged files into the correct data/ subfolder using catalog-based
         folder inference.
      5. Write download + move audit logs.

    Returns:
        0 on success, 1 if a critical startup error occurs (e.g. catalog unreachable).
    """
    args = parse_args(argv)
    base_url = normalize_base_url(args.base_url)
    output_dir = Path(args.output_dir)
    log_path = Path(args.log_file) if args.log_file else output_dir / "download_log.csv"
    existing_data_dir = Path(args.existing_data_dir)
    move_log_path = (
        Path(args.move_log_file)
        if args.move_log_file
        else existing_data_dir / "moved_data_log.csv"
    )
    catalog_path = Path(args.catalog_file)

    try:
        littoral_catalog = load_littoral_catalog(catalog_path)
        transect_to_catalog_cell = build_transect_to_catalog_cell_map(littoral_catalog)
    except Exception as exc:
        print(f"Failed to read catalog file {catalog_path}: {exc}", file=sys.stderr)
        return 1

    selected_cell = args.littoral_cell
    if selected_cell and selected_cell not in littoral_catalog:
        available = ", ".join(sorted(littoral_catalog.keys()))
        print(
            f"Unknown littoral cell '{selected_cell}'. Available values: {available}",
            file=sys.stderr,
        )
        return 1

    # Decide which pathway(s) to run.  A selected cell implies its own state.
    run_oregon = args.state in {"all", "oregon"}
    run_washington = args.state in {"all", "washington"}
    if selected_cell:
        cell_state = littoral_catalog[selected_cell].get("state")
        run_oregon = run_oregon and cell_state != WASHINGTON_STATE
        run_washington = run_washington and cell_state == WASHINGTON_STATE

    washington_cells = {
        key for key, info in littoral_catalog.items() if info.get("state") == WASHINGTON_STATE
    }

    remote_files: list[RemoteFile] = []

    # Oregon pathway: crawl the NANOOS WebDAV server (DOGAMI data).
    if run_oregon:
        print(f"[Oregon] Scanning remote directory: {base_url}")
        try:
            oregon_files = crawl_remote_files(base_url, timeout=args.timeout, extension=args.extension)
        except Exception as exc:
            print(f"Error while scanning remote files: {exc}", file=sys.stderr)
            return 1
        # Washington cells are sourced from the WA URL list, never from WebDAV.
        oregon_files = [
            remote
            for remote in oregon_files
            if transect_to_catalog_cell.get(extract_transect_name(remote.relative_path.name))
            not in washington_cells
        ]
        print(f"[Oregon] Found {len(oregon_files)} file(s).")
        remote_files.extend(oregon_files)

    # Washington pathway: read file URLs from the WA Ecology CSV list.
    if run_washington:
        wa_url_file = Path(args.wa_url_file)
        if args.wa_url_list_url:
            refresh_wa_url_file(args.wa_url_list_url, wa_url_file, args.timeout, args.dry_run)
        print(f"[Washington] Reading file URLs from: {wa_url_file}")
        try:
            wa_files = read_wa_url_list(wa_url_file, args.extension, transect_to_catalog_cell)
        except Exception as exc:
            print(f"Error while reading Washington URL list {wa_url_file}: {exc}", file=sys.stderr)
            return 1
        print(f"[Washington] Found {len(wa_files)} file(s).")
        remote_files.extend(wa_files)

    if selected_cell:
        remote_files = [
            remote
            for remote in remote_files
            if cell_name_from_filename(remote.relative_path.name, transect_to_catalog_cell) == selected_cell
        ]
        print(
            f"Filtering to littoral cell {selected_cell}: "
            f"{len(remote_files)} matching remote file(s)."
        )

    if not remote_files:
        print("No matching files found.")
        return 0

    downloaded = 0
    skipped = 0

    for remote in remote_files:
        local_path = output_dir / remote.relative_path
        remote_time = get_remote_last_modified(remote.url, timeout=args.timeout)

        if not should_download(remote_time, local_path):
            skipped += 1
            print(f"Skip: {remote.relative_path}")
            continue

        print(f"Download: {remote.relative_path}")
        if args.dry_run:
            downloaded += 1
            continue

        try:
            download_file(remote.url, local_path, timeout=args.timeout)
            update_mtime(local_path, remote_time)
            downloaded += 1
            upsert_download_log_entry(log_path, remote.relative_path, remote.url)
        except Exception as exc:
            print(f"Failed: {remote.relative_path} ({exc})", file=sys.stderr)

    moved = 0
    unchanged = 0
    if args.dry_run:
        print("Dry run enabled: skipping move/sync step into existing data folder.")
    else:
        moved, unchanged = sync_staged_to_existing(
            staged_dir=output_dir,
            existing_data_dir=existing_data_dir,
            transect_to_catalog_cell=transect_to_catalog_cell,
            extension=args.extension,
            move_log_path=move_log_path,
        )

    print(f"Done. Downloaded: {downloaded}, Skipped: {skipped}, Total: {len(remote_files)}")
    print(f"Log written to: {log_path}")
    if not args.dry_run:
        print(
            "Move sync complete. "
            f"Moved: {moved}, Unchanged: {unchanged}. "
            f"Move log written to: {move_log_path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
