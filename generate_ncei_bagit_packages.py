#!/usr/bin/env python3
"""Generate NCEI tar.gz archive packages for NANOOS shoreline profile data.

This script is a callable version of the notebook workflow and supports
processing one littoral cell, multiple cells, or all cells from the catalog.

Data flow overview:
  1. Read the littoral cell catalog (info_jsons/LittoralCell_Catalog.json) to
     obtain the list of transect names, state plane projection, and other metadata
     for each littoral cell.
  2. For each selected cell, read the per-transect MATLAB .mat files from the
     data/ directory.  Each .mat file contains a Profile_data matrix where each
     column holds one survey (date string + array of easting/northing/distance/
     elevation measurements).
  3. Convert raw data to a tidy pandas DataFrame, compute lon/lat coordinates via
     a pyproj EPSG:32126/32127 -> EPSG:4326 transform, and write per-transect CSV
     exports together with a GeoJSON inventory and a README to the exports/ folder.
  4. Package each cell as exports/<cell>.tar.gz containing ALL of the cell's
     data (changed or not): the FGDC XML, inventory GeoJSON and README.md at the
     archive root plus the 'csv' subdirectory.  No BagIt files are generated.
     Alongside each tarball, write exports/<cell>.tar.gz.mnf containing one line:
     '<file_name>,<checksum>,<size_in_bytes>'.  Then update the JSON
     package-tracking file so subsequent runs can skip cells with no new data.

Usage examples:
    # Package a single cell:
    python generate_ncei_bagit_packages.py --littoral-cell BayoceanLC

    # Package all cells (skip those with no new moved data):
    python generate_ncei_bagit_packages.py --all

    # Force re-packaging even without new data:
    python generate_ncei_bagit_packages.py --all --force

    # Preview what would happen without writing files:
    python generate_ncei_bagit_packages.py --all --dry-run
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import tarfile
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
import scipy.io as sio
from pyproj import Transformer
from shapely.geometry import LineString

from provider_profiles import get_provider_profile, measurement_approach, projection_name



# Per-cell NCEI package naming: exports/<cell>.tar.gz + exports/<cell>.tar.gz.mnf
TAR_SUFFIX = ".tar.gz"
MANIFEST_SUFFIX = ".mnf"


@dataclass
class ProcessResult:
    """Outcome of attempting to process a single littoral cell.

    Returned by process_littoral_cell() and collected in main() for the final
    summary printout and tracking-file update.

    Attributes:
        littoral_cell:  Short catalog key (e.g. 'BayoceanLC').
        export_dir:     Absolute path to the cell's export directory.
        transect_count: Number of transects successfully read from .mat files.
        was_processed:  True when the cell was fully processed; False when it
                        was intentionally skipped (e.g. no new data or missing
                        .mat files).
        reason:         Short machine-readable skip reason, empty on success.
                        Current values: 'no_new_data', 'missing_data'.
        tar_path:       Path of the cell's .tar.gz package (None when skipped).
        manifest_path:  Path of the tarball's .mnf manifest (None when skipped).
    """
    littoral_cell: str
    export_dir: Path
    transect_count: int
    was_processed: bool = True
    reason: str = ""
    tar_path: Path | None = None
    manifest_path: Path | None = None


def read_catalog(base_dir: Path, catalog_file: str) -> dict[str, Any]:
    """Load the littoral cell catalog JSON and return it as a dictionary.

    The catalog maps short cell keys (e.g. 'BayoceanLC') to an object with
    fields: name, state, provider, projection (EPSG string), and transects
    (ordered list of transect short names such as 'Bay1').

    Args:
        base_dir:     Absolute project root directory.
        catalog_file: Catalog file path relative to base_dir.

    Returns:
        Dict keyed by littoral cell short name.
    """
    with (base_dir / catalog_file).open("r", encoding="utf-8") as fcat:
        return json.load(fcat)


def load_package_tracking(tracking_file: Path) -> dict[str, Any]:
    """Load the package-tracking JSON that records the last packaging time per cell.

    The tracking file is keyed by littoral cell short name.  Each value is a dict
    with at least 'last_packaged_utc' (an ISO-8601 string) so that subsequent runs
    can determine whether new data has arrived since the previous package was made.

    Returns an empty dict if the file does not exist yet (first run).
    """
    if not tracking_file.exists():
        # No tracking state yet — treat every cell as needing its first package.
        return {}

    with tracking_file.open("r", encoding="utf-8") as ftrack:
        return json.load(ftrack)


def save_package_tracking(tracking_file: Path, tracking_data: dict[str, Any]) -> None:
    """Persist the updated package-tracking dictionary to disk as JSON.

    Creates the parent directory if it does not exist.  Keys are sorted so the
    file is human-readable and produces clean diffs in version control.
    """
    tracking_file.parent.mkdir(parents=True, exist_ok=True)
    with tracking_file.open("w", encoding="utf-8") as ftrack:
        json.dump(tracking_data, ftrack, indent=2, sort_keys=True)


def parse_utc_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string and return a timezone-aware UTC datetime.

    Handles both 'Z' suffix and '+00:00' offset formats produced by
    datetime.isoformat().  Returns None for empty or unparseable input so callers
    can treat it as "never".
    """
    if not value:
        return None

    # Python's fromisoformat() does not accept the 'Z' suffix before 3.11;
    # normalise to +00:00 for broad compatibility.
    normalized = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    # If the string had no timezone info, assume it was recorded in UTC.
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_folder_to_catalog_key(folder_name: str, catalog: dict[str, Any]) -> str | None:
    """Normalize an on-disk folder name to a catalog key.

    On-disk folder names may omit the 'LC' suffix that catalog keys include.
    This function tries to find a matching catalog key by testing:
      1. Exact match (folder_name already matches a key)
      2. Add 'LC' suffix (e.g. 'Neskowin' -> 'NeskowinLC')
      3. Strip 'LC' suffix (e.g. 'NeskowinLC' -> 'Neskowin')

    Args:
        folder_name: Name of the on-disk folder (e.g. 'Neskowin' or 'NeskowinLC').
        catalog:     Littoral cell catalog dict.

    Returns:
        The catalog key if found, otherwise the original folder_name.
    """
    if folder_name in catalog:
        return folder_name
    if folder_name + "LC" in catalog:
        return folder_name + "LC"
    if folder_name.endswith("LC"):
        stripped = folder_name[:-2]
        if stripped in catalog:
            return stripped
    return folder_name


def extract_littoral_cell_from_destination(
    destination_path: str,
    catalog: dict[str, Any] | None = None,
) -> str | None:
    """Extract the littoral cell folder name from a destination file path and normalize to catalog key.

    The moved_data_log records paths such as:
        data/BayoceanLC/Bay1_ReducedData.mat
    or absolute Windows paths like:
        C:/Users/.../data/NeskowinLC/Nesk3_ReducedData.mat

    Strategy:
      1. If 'data' appears somewhere in the path, the next component is the
         littoral cell folder name (the primary layout).
      2. Otherwise fall back to the second-to-last path component.
      3. If a catalog is provided, normalize the folder name to the appropriate
         catalog key (handling 'LC' suffix inconsistencies).

    Args:
        destination_path: File path from moved_data_log (may include 'data/' segment).
        catalog:          Optional catalog dict for normalizing folder names to keys.
                          If None, returns the raw on-disk folder name.

    Returns:
        Catalog key (if catalog provided) or on-disk folder name, or None if too short.
    """
    normalized = destination_path.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return None

    folder_name = None
    if "data" in parts:
        data_idx = parts.index("data")
        if data_idx + 1 < len(parts):
            folder_name = parts[data_idx + 1]

    if folder_name is None and len(parts) >= 2:
        folder_name = parts[-2]

    if folder_name is None:
        return None

    if catalog:
        return normalize_folder_to_catalog_key(folder_name, catalog)
    return folder_name


def latest_moved_timestamp_by_cell(
    moved_log_file: Path,
    catalog: dict[str, Any] | None = None,
) -> dict[str, datetime]:
    """Scan moved_data_log.csv and return the most-recent 'moved' timestamp per cell.

    The downloader appends a row with status='moved' each time a .mat file is
    successfully synced from the staging area into the permanent data/ directory.
    This function aggregates those rows so we can compare against the
    last_packaged_utc stored in the tracking file.

    Rows with status other than 'moved' (e.g. 'unchanged') are ignored.

    Args:
        moved_log_file: Path to the CSV log file.
        catalog:        Optional catalog dict for normalizing cell names to catalog keys.

    Returns:
        Dict mapping catalog cell key (or on-disk folder name) -> latest moved UTC datetime.
        Empty dict when the log file does not exist or is empty.
    """
    latest_by_cell: dict[str, datetime] = {}
    if not moved_log_file.exists():
        return latest_by_cell

    with moved_log_file.open("r", encoding="utf-8", newline="") as flog:
        reader = csv.DictReader(flog)
        for row in reader:
            if row.get("status") != "moved":
                continue

            littoral_cell = extract_littoral_cell_from_destination(
                row.get("destination_path", ""),
                catalog=catalog,
            )
            if not littoral_cell:
                continue

            moved_ts = parse_utc_timestamp(row.get("timestamp_utc"))
            if not moved_ts:
                continue

            current_latest = latest_by_cell.get(littoral_cell)
            if current_latest is None or moved_ts > current_latest:
                latest_by_cell[littoral_cell] = moved_ts

    return latest_by_cell


def has_new_data_for_cell(
    littoral_cell: str,
    tracking_data: dict[str, Any],
    latest_moved_by_cell: dict[str, datetime],
) -> bool:
    """Return True when a littoral cell has new data that has not yet been packaged.

    Logic:
      - If the cell has *never* been packaged (no tracking entry), it needs packaging.
      - If data has been moved more recently than the last successful package, it
        needs packaging.
      - If no move events exist for this cell in the current log, skip it.

    Args:
        littoral_cell:       Short catalog key to check.
        tracking_data:       Loaded content of bagit_package_tracking.json.
        latest_moved_by_cell: Dict of cell -> most-recent moved timestamp from the log.
    """
    cell_tracking = tracking_data.get(littoral_cell, {})
    last_packaged = parse_utc_timestamp(cell_tracking.get("last_packaged_utc"))

    if last_packaged is None:
        # No previous package record means this cell should be packaged.
        return True

    latest_moved = latest_moved_by_cell.get(littoral_cell)
    if latest_moved is None:
        # No move events in the log for this cell — nothing new to package.
        return False

    # New data exists when the most-recent move is strictly newer than the package.
    return latest_moved > last_packaged


def build_transects_catalog_df(catalog: dict[str, Any], littoral_cell: str) -> pd.DataFrame:
    """Build a DataFrame containing one row per transect for the given littoral cell.

    Each row repeats the cell-level metadata (name, state, provider, projection)
    alongside the transect short name so that downstream merge operations can
    attach survey data without repeatedly looking up the catalog.

    Returns a DataFrame with columns:
        transect, littoralcell, littoralcell_fullname, state, provider, projection
    """
    cell = catalog[littoral_cell]
    # Expand each transect name into a full row by repeating the cell metadata.
    transects = [
        (
            transect,
            littoral_cell,
            cell["name"],         # full human-readable cell name
            cell["state"],        # two-letter state abbreviation (e.g. 'OR')
            cell["provider"],     # data provider organisation
            cell["projection"],   # EPSG string (e.g. 'epsg:32126')
        )
        for transect in cell["transects"]
    ]
    return pd.DataFrame(
        transects,
        columns=[
            "transect",
            "littoralcell",
            "littoralcell_fullname",
            "state",
            "provider",
            "projection",
        ],
    )


def transect_mat_to_df(mat_path: Path, provider: str) -> pd.DataFrame:
    """Parse a transect MATLAB .mat file into a tidy survey DataFrame.

    MAT file structure:
        Profile_data  — MATLAB cell array of shape (n_rows, n_surveys).
        Each column i is a 1-D cell of length 2:
            [0]  date string (e.g. '19940815') for the survey date.
            [1]  numeric array of shape (n_pts, 4 or 5):
                   4-column variant: easting, northing, distance, elevation
                   5-column variant: id, easting, northing, distance, elevation
        When the 4-column format is encountered, a synthetic integer 'id' column
        is inserted so the rest of the pipeline always sees 5 columns.

    Returns:
        A DataFrame with columns:
            survey_number, survey_date, point_number, easting_meters,
            northing_meters, distance_meters, elevation_meters,
            measurement_approach
        where measurement_approach comes from provider_profiles.measurement_approach():
        for DOGAMI, 'LIDAR' before 2004-01-01 and 'GPS' after; for WA Ecology
        (RTK-GNSS ground surveys only), always 'GPS'.

    The calling code should handle a missing file before calling this function.
    """
    mat = sio.loadmat(str(mat_path))
    # Profile_data is the sole variable of interest in the .mat file.
    matpd = mat["Profile_data"]

    survey_number = 0  # incrementing 1-based counter; skips empty survey slots
    survey_dfs: list[pd.DataFrame] = []
    for i in range(matpd.shape[1]):  # iterate over survey columns
        matpd_i = matpd[:, i]
        survey_values = matpd_i[1]
        if survey_values is None or len(survey_values) == 0:
            print(f"  - Empty survey element {i} in {mat_path.name}.")
            continue

        survey_number += 1
        col_count = survey_values.shape[1] if survey_values.ndim > 1 else 0
        if col_count == 5:
            matpd_i_df = pd.DataFrame(
                survey_values,
                columns=[
                    "id",
                    "easting_meters",
                    "northing_meters",
                    "distance_meters",
                    "elevation_meters",
                ],
            )
        elif col_count == 4:
            # Some surveys omit an id column; synthesize one so downstream logic is consistent.
            matpd_i_df = pd.DataFrame(
                survey_values,
                columns=[
                    "easting_meters",
                    "northing_meters",
                    "distance_meters",
                    "elevation_meters",
                ],
            )
            matpd_i_df.insert(0, "id", matpd_i_df.index + 1)
        else:
            print(
                f"  - Unsupported survey column count ({col_count}) "
                f"at element {i} in {mat_path.name}. Skipping."
            )
            continue

        matpd_i_df = matpd_i_df.reindex()
        matpd_i_df.insert(0, "point_number", matpd_i_df.index + 1)
        matpd_i_df.insert(0, "survey_number", survey_number)
        matpd_i_df.insert(1, "date_str", matpd_i[0][0])
        survey_dfs.append(matpd_i_df)

    transect_df = pd.concat(survey_dfs).reindex()
    transect_df.insert(1, "survey_date", pd.to_datetime(transect_df["date_str"]))

    # Assign LIDAR vs GPS measurement approach from the provider's survey history.
    transect_df["measurement_approach"] = transect_df["survey_date"].apply(
        lambda dt: measurement_approach(dt, provider)
    )
    transect_df.drop(columns=["id", "date_str"], inplace=True)
    transect_df = transect_df.round(
        {
            "easting_meters": 3,
            "northing_meters": 3,
            "distance_meters": 3,
            "elevation_meters": 4,
        }
    )
    return transect_df


def transect_inventory_lonlat(
    df: pd.DataFrame,
    epsg_code_str: str,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
    """Compute three representative lon/lat points for a transect inventory row.

    Transforms NAD83 State Plane (catalog 'projection') easting/northing
    coordinates to WGS84 geographic (EPSG:4326) lon/lat using pyproj.

    The three returned points represent:
      - median:  geographic centre of the full transect cloud (all surveys).
      - start:   landward end of the transect — inferred from the direction the
                 transect is oriented (the smaller easting/northing value is
                 treated as start when the last point is further east/north).
      - end:     seaward end of the transect.

    Args:
        df:            DataFrame for a single transect containing all survey rows.
        epsg_code_str: Source CRS as an EPSG string, e.g. 'epsg:32126'.

    Returns:
        Tuple of three (lon, lat) pairs: (median, start, end).

    Note:
        Only three point transforms are performed here (median, start, end) so
        PROJ datum-grid ZIPDecode warnings are kept to a minimum.  The per-point
        bulk transforms in generate_erddap_netcdfs.py trigger more of these
        warnings but they are cosmetic only and do not affect output correctness.
    """
    transformer = Transformer.from_crs(epsg_code_str, "epsg:4326", always_xy=True)

    eastings = df["easting_meters"]
    northings = df["northing_meters"]
    # The median lon/lat represents the geographic centre of all survey points.
    lonlat_median = transformer.transform(eastings.median(), northings.median())

    # Determine which end of the easting range is the 'start' (landward)
    # vs the 'end' (seaward) by looking at the direction of the last survey row
    # relative to the first survey row.
    if eastings.iloc[-1] > eastings.iloc[0]:
        e_start, e_end = eastings.min(), eastings.max()
    else:
        e_start, e_end = eastings.max(), eastings.min()

    if northings.iloc[-1] > northings.iloc[0]:
        n_start, n_end = northings.min(), northings.max()
    else:
        n_start, n_end = northings.max(), northings.min()

    lonlat_start = transformer.transform(e_start, n_start)
    lonlat_end = transformer.transform(e_end, n_end)

    return lonlat_median, lonlat_start, lonlat_end


def readme_template_variable(readme_str: str, name: str, value: str) -> str:
    """Replace a single ^^NAME^^ placeholder in a README template string.

    The bagit_README_template.md file uses ^^TOKEN^^ markers (double carets around a
    token name) to denote values that should be substituted per littoral cell.
    This helper is called in a loop to replace all known tokens.
    """
    return readme_str.replace(f"^^{name}^^", value)


def resolve_littoral_data_dir(base_dir: Path, catalog: dict[str, Any], littoral_cell: str) -> Path:
    """Locate the data subdirectory that holds the .mat files for a littoral cell.

    The filesystem layout does not always match the catalog key exactly.  For
    example, the catalog key 'NeskowinLC' may correspond to a folder named
    'Neskowin' on disk (with the 'LC' suffix stripped off).  This function tries
    a series of candidate paths in order and returns the first one that actually
    contains at least one expected transect .mat file.

    Resolution order:
      1. data/<cell>          — exact catalog key match
      2. data/<cell-LC>       — catalog key with 'LC' suffix stripped
      3. data/<NameNoSpaces>  — cell's full name with spaces removed
      4. Full scan of data/*/ — any subdirectory that contains a matching .mat

    Args:
        base_dir:      Absolute project root.
        catalog:       Parsed catalog dictionary.
        littoral_cell: Short catalog key to look up.

    Returns:
        Path to the directory that contains the transect .mat files.

    Raises:
        FileNotFoundError: When no suitable directory is found.
    """
    data_root = base_dir / "data"
    cell_info = catalog[littoral_cell]
    transects = cell_info.get("transects", [])
    # Build the list of expected .mat filenames from the catalog transect names.
    transect_names = [f"{transect}_ReducedData.mat" for transect in transects]

    # Build the ordered list of candidate directories to check.
    candidates: list[Path] = [data_root / littoral_cell]  # exact match first
    if littoral_cell.endswith("LC"):
        # Many catalog keys append 'LC' but the folder on disk does not.
        candidates.append(data_root / littoral_cell[:-2])

    name_candidate = str(cell_info.get("name", "")).replace(" ", "")
    if name_candidate:
        # e.g. catalog name 'Neskowin' -> data/Neskowin/
        candidates.append(data_root / name_candidate)

    # Check each candidate for the presence of at least one expected .mat file.
    for candidate in candidates:
        if not candidate.exists() or not candidate.is_dir():
            continue
        if not transect_names:
            # No transects defined in catalog — accept the directory as found.
            return candidate
        if any((candidate / transect_name).exists() for transect_name in transect_names):
            return candidate

    # Fallback: scan ALL subdirectories of data/ for any matching transect .mat file.
    # This handles unusual folder names that don't follow any of the patterns above.
    if transect_names and data_root.exists():
        for folder in data_root.iterdir():
            if not folder.is_dir():
                continue
            if any((folder / transect_name).exists() for transect_name in transect_names):
                return folder

    raise FileNotFoundError(
        f"Could not find data folder for {littoral_cell}. "
        f"Checked: {', '.join(str(p) for p in candidates)}"
    )


def process_littoral_cell(
    base_dir: Path,
    exports_dir: Path,
    catalog: dict[str, Any],
    littoral_cell: str,
    floating_point_roundoffdigits: int,
    dry_run: bool,
    checksum_algorithm: str = "md5",
) -> ProcessResult:
    """Process all transects for one littoral cell and build its NCEI tarball.

    Steps:
      1. Build a catalog DataFrame listing every expected transect.
      2. Resolve the data directory on disk (handles naming mismatches).
      3. Read each transect .mat file into a DataFrame; skip individual missing
         files with a warning so partial datasets are still usable.
      4. Write per-transect CSV exports (rounded to floating_point_roundoffdigits).
      5. Compute a spatial inventory (median/start/end lon,lat per transect) and
         write inventory CSV + GeoJSON.
      6. Fill in and write the README from bagit_README_template.md.
      7. Copy the FGDC metadata XML from metadata/<cell>_FGDC_Metadata.xml.
      8. Tar all of the cell's data files into exports/<cell>.tar.gz and write
         the single-line manifest exports/<cell>.tar.gz.mnf.

    In dry_run mode steps 4-8 are skipped; all computation still runs so any
    data issues will surface during a dry run.

    Args:
        base_dir:                   Absolute project root.
        exports_dir:                Absolute path to the exports/ folder.
        catalog:                    Parsed catalog dictionary.
        littoral_cell:              Short catalog key to process.
        floating_point_roundoffdigits: Decimal places for CSV float columns.
        dry_run:                    If True, skip all file writes.

    Returns:
        A ProcessResult describing the outcome.

    Raises:
        FileNotFoundError: When zero transect .mat files are found for the cell.
    """
    transects_catalog_df = build_transects_catalog_df(catalog, littoral_cell)
    epsg_code_str = catalog[littoral_cell]["projection"]  # e.g. 'epsg:32126'
    epsg_code = epsg_code_str.split(":")[1].zfill(5)     # e.g. '32126' or '03212'
    

    export_littoralcell_dir = exports_dir / littoral_cell
    export_csv_dir = export_littoralcell_dir / "csv"
    if not dry_run:
        # Clear any previous export (including old BagIt files) so stale files
        # never end up in the tarball.
        shutil.rmtree(export_littoralcell_dir, ignore_errors=True)
        export_littoralcell_dir.mkdir(parents=True, exist_ok=True)
        export_csv_dir.mkdir(parents=True, exist_ok=True)

    littoralcell_data_dir = resolve_littoral_data_dir(base_dir, catalog, littoral_cell)
    transect_df_dct: dict[str, pd.DataFrame] = {}  # transect_name -> parsed DataFrame
    survey_date_max = pd.Timestamp(date(1900, 1, 1))  # track the most-recent survey date

    # Read each transect .mat file defined in the catalog.  Individual missing
    # files are skipped with a warning so that a partially-collected cell
    # (e.g. one transect not yet surveyed) does not abort the entire run.
    for _, row in transects_catalog_df.iterrows():
        transect_name = row["transect"]
        mat_path = littoralcell_data_dir / f"{transect_name}_ReducedData.mat"
        if not mat_path.exists():
            print(f"  - Missing MAT file for transect {transect_name}. Skipping.")
            continue
        print(f"Transect: {transect_name}")
        transect_df = transect_mat_to_df(mat_path, catalog[littoral_cell]["provider"])
        transect_df_dct[transect_name] = transect_df
        # Keep a running maximum so we can report the last survey date in the summary.
        survey_date_max = max(survey_date_max, transect_df.survey_date.max())

    if not transect_df_dct:
        # If zero transects loaded, there is nothing to export or bag.
        raise FileNotFoundError(
            f"No transect MAT files were found for {littoral_cell} under {littoralcell_data_dir}."
        )

    if not dry_run:
        # Write one CSV per transect; filename encodes both cell and projection so
        # the NetCDF generator can locate files without additional lookup.
        for transect_name, transect_df in transect_df_dct.items():
            fname = f"{littoral_cell}_{transect_name}_transect_data_prj_epsg{epsg_code}.csv"
            transect_df.to_csv(
                export_csv_dir / fname,
                index=False,
                float_format=f"%.{floating_point_roundoffdigits}f",
            )

    # Build one summary row per transect: survey count, date range, and the
    # three representative lon/lat points (median, start, end).  These rows are
    # merged with the catalog DataFrame to produce the inventory CSV and GeoJSON.
    transect_summaries_df_lst: list[pd.DataFrame] = []
    for transect_name, transect_df in transect_df_dct.items():
        coords = transect_inventory_lonlat(transect_df, epsg_code_str)
        summary_df = pd.DataFrame(
            [
                (
                    transect_name,
                    len(transect_df.survey_number.unique()),
                    transect_df.survey_date.min(),
                    transect_df.survey_date.max(),
                    coords[0][0],
                    coords[0][1],
                    coords[1][0],
                    coords[1][1],
                    coords[2][0],
                    coords[2][1],
                )
            ],
            columns=[
                "transect",
                "survey_count",
                "date_first",
                "date_last",
                "longitude",
                "latitude",
                "start_lon",
                "start_lat",
                "end_lon",
                "end_lat",
            ],
        )
        transect_summaries_df_lst.append(summary_df)

    transect_summaries_df = pd.concat(transect_summaries_df_lst).round(
        {
            "longitude": 4,
            "latitude": 4,
            "start_lon": 4,
            "start_lat": 4,
            "end_lon": 4,
            "end_lat": 4,
        }
    )

    # Inner-join the catalog metadata onto the summaries so every inventory row
    # carries both the spatial coordinates and the data-provider information.
    inventory_df = transects_catalog_df.merge(transect_summaries_df, how="inner", on="transect")
    # Create LineString geometries from start to end lon/lat for the GeoJSON output.
    inventory_df["transect_line"] = inventory_df.apply(
        lambda x: LineString([(x.start_lon, x.start_lat), (x.end_lon, x.end_lat)]), axis=1
    )
    inventory_gdf = gpd.GeoDataFrame(
        inventory_df,
        geometry=inventory_df["transect_line"],
        crs="epsg:4326",
    ).drop(columns="transect_line")  # geometry column replaces the explicit line column
    print(inventory_gdf)

    if not dry_run:
        inventory_df.to_csv(
            export_csv_dir / f"{littoral_cell}_littoralcell_inventory.csv",
            index=False,
        )
        inventory_gdf.to_file(
            export_littoralcell_dir / f"{littoral_cell}_littoralcell_inventory.geojson",
            driver="GeoJSON",
        )

        littoralcell_datefirst = inventory_gdf.date_first.min().strftime("%Y-%m-%d")
        littoralcell_datelast = inventory_gdf.date_last.max().strftime("%Y-%m-%d")
        today = date.today().strftime("%Y-%m-%d")
        inventoryrow = inventory_gdf.iloc[0]

        replacements = {
            "TODAY": today,
            "LITTORALCELL": inventoryrow["littoralcell"],
            "LITTORALCELLNAME": inventoryrow["littoralcell_fullname"],
            "TRANSECT0": inventoryrow["transect"],
            "TRANSECT_CNT": str(len(inventory_gdf)),
            "LITTORALCELL_DATEFIRST": littoralcell_datefirst,
            "LITTORALCELL_DATELAST": littoralcell_datelast,
            "EPSGCODE": epsg_code,
            "PROJNAME": projection_name(epsg_code),
            "STATE": inventoryrow["state"],
            "PROVIDER": inventoryrow["provider"],
        }
        profile = get_provider_profile(inventoryrow["provider"])
        replacements.update(
            {
                "PROGRAM_TITLE": profile["program_title"],
                "ORGANIZATION_LINKS": profile["organization_links"],
                "REGION": profile["region"],
                "METHODS": profile["methods"],
                "PROJECTION_INTRO": profile["projection_intro"],
                "CREATOR_CONTACT": profile["creator_contact"],
            }
        )

        with (base_dir / "bagit_README_template.md").open("r", encoding="utf-8") as fr:
            readme_str = fr.read()
            for name, value in replacements.items():
                readme_str = readme_template_variable(readme_str, name, str(value))

        with (export_littoralcell_dir / "README.md").open("w", encoding="utf-8") as fw:
            fw.write(readme_str)

        metadata_fname = f"{littoral_cell}_FGDC_Metadata.xml"
        shutil.copy2(base_dir / "metadata" / metadata_fname, export_littoralcell_dir / metadata_fname)

    tar_path = exports_dir / f"{littoral_cell}{TAR_SUFFIX}"
    manifest_path = tar_path.with_name(tar_path.name + MANIFEST_SUFFIX)
    if not dry_run:
        # Package every file for the cell (changed or not) into one tarball,
        # then write its single-line NCEI manifest.
        write_cell_tarball(export_littoralcell_dir, tar_path)
        write_tar_manifest(tar_path, manifest_path, checksum_algorithm)

    print(
        f"Completed {littoral_cell}: {len(transect_df_dct)} transects, "
        f"last survey date {survey_date_max.date()}"
    )

    return ProcessResult(
        littoral_cell=littoral_cell,
        export_dir=export_littoralcell_dir,
        transect_count=len(transect_df_dct),
        tar_path=tar_path,
        manifest_path=manifest_path,
    )


def collect_package_members(export_littoralcell_dir: Path) -> list[Path]:
    """Return the files to include in a cell's tarball, relative to its export dir.

    Per NCEI's submission guidance the tarball holds only the data: the FGDC
    XML, the inventory GeoJSON and README.md at the top level, plus the 'csv'
    subdirectory of CSV files.  Anything else in the export folder (e.g. NetCDF
    outputs written later by generate_erddap_netcdfs.py) is left out.
    """
    members = [
        path
        for pattern in ("*.xml", "*.geojson", "README.md")
        for path in sorted(export_littoralcell_dir.glob(pattern))
        if path.is_file()
    ]
    members.extend(sorted((export_littoralcell_dir / "csv").glob("*.csv")))
    return [path.relative_to(export_littoralcell_dir) for path in members]


def write_cell_tarball(export_littoralcell_dir: Path, tar_path: Path) -> None:
    """Write a gzip-compressed tarball of the cell's data files.

    Members are stored relative to the cell folder (no top-level directory), so
    the archive root contains the XML, GeoJSON, README.md and the 'csv' folder.
    The archive is written to a temporary file first and then renamed so a
    failed run never leaves a truncated tarball in place.
    """
    members = collect_package_members(export_littoralcell_dir)
    tmp_path = tar_path.with_name(tar_path.name + ".tmp")
    with tarfile.open(tmp_path, "w:gz") as tar:
        tar.add(export_littoralcell_dir / "csv", arcname="csv", recursive=False)
        for rel_path in members:
            tar.add(export_littoralcell_dir / rel_path, arcname=rel_path.as_posix())
    tmp_path.replace(tar_path)
    print(f"  Tarball: {tar_path} ({len(members)} files)")


def file_checksum(path: Path, algorithm: str) -> str:
    """Return the hex digest of a file, read in 1 MB chunks."""
    digest = hashlib.new(algorithm)
    with path.open("rb") as fin:
        for chunk in iter(lambda: fin.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_tar_manifest(tar_path: Path, manifest_path: Path, algorithm: str) -> None:
    """Write the NCEI manifest '<tar name>.mnf' for one tarball.

    The manifest is a single line with no spaces:
        <file_name>,<file_checksum_value>,<file_size_in_bytes>
    The tarball sits at the top of the submission, so <file_name> has no
    subdirectory prefix.
    """
    line = f"{tar_path.name},{file_checksum(tar_path, algorithm)},{tar_path.stat().st_size}"
    manifest_path.write_text(line + "\n", encoding="utf-8")
    print(f"  Manifest: {manifest_path} -> {line}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate NCEI tar.gz packages and manifests for selected littoral cell(s)."
    )
    parser.add_argument(
        "--base-dir",
        default=".",
        help="Project base directory containing data, metadata, and catalog files.",
    )
    parser.add_argument(
        "--exports-dir",
        default="exports",
        help="Exports directory relative to base-dir.",
    )
    parser.add_argument(
        "--catalog-file",
        default="info_jsons/LittoralCell_Catalog.json",
        help="Littoral cell catalog JSON file relative to --base-dir.",
    )
    parser.add_argument(
        "--littoral-cell",
        dest="littoral_cells",
        action="append",
        default=[],
        help="Littoral cell short name. Repeat flag to process multiple cells.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Process all littoral cells found in the catalog JSON.",
    )
    parser.add_argument(
        "--floating-point-roundoffdigits",
        type=int,
        default=3,
        help="Number of decimal digits for floating point values in transect CSV exports.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run processing logic without writing outputs or creating tar packages.",
    )
    parser.add_argument(
        "--checksum-algorithm",
        choices=["md5", "sha256"],
        default="md5",
        help="Checksum algorithm used in each tarball's .mnf manifest (default: md5).",
    )
    parser.add_argument(
        "--moved-data-log",
        default="data/moved_data_log.csv",
        help="Path to moved_data_log.csv used to detect newly moved data per littoral cell.",
    )
    parser.add_argument(
        "--tracking-dir",
        default="data/package_tracking",
        help="Folder to store package tracking JSON state.",
    )
    parser.add_argument(
        "--tracking-file",
        default="bagit_package_tracking.json",
        help="Tracking JSON filename created under --tracking-dir.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Process selected littoral cells even when moved_data_log indicates no new data.",
    )
    return parser.parse_args()


def resolve_littoral_cells(catalog: dict[str, Any], requested_cells: list[str], process_all: bool) -> list[str]:
    """Validate and return the final list of littoral cells to process.

    When --all is passed, every key in the catalog is returned in sorted order.
    Otherwise, the requested_cells list is validated against the catalog keys and
    a ValueError is raised on unknown names so typos are caught immediately.

    Args:
        catalog:         Parsed catalog dictionary.
        requested_cells: Cells named via --littoral-cell on the command line.
        process_all:     True when --all was passed.

    Returns:
        Ordered list of cell short names to process.
    """
    available_cells = sorted(catalog.keys())

    if process_all:
        return available_cells

    if not requested_cells:
        raise ValueError(
            "No littoral cell selected. Use --littoral-cell <name> or --all. "
            f"Available values: {', '.join(available_cells)}"
        )

    invalid = sorted(set(requested_cells) - set(available_cells))
    if invalid:
        raise ValueError(
            f"Unknown littoral cell(s): {', '.join(invalid)}. "
            f"Available values: {', '.join(available_cells)}"
        )

    return requested_cells


def main() -> int:
    """Entry point: parse arguments, iterate over littoral cells, build packages.

    For each cell the function checks whether new data has been moved since the
    last packaging run (using the moved_data_log and tracking file).  Cells
    without new data are skipped unless --force is set.  Results are summarised
    to stdout and the tracking JSON is updated after a successful non-dry run.

    Returns:
        0 on success, non-zero if a fatal misconfiguration is detected.
    """
    args = parse_args()
    base_dir = Path(args.base_dir).resolve()
    exports_dir = (base_dir / args.exports_dir).resolve()
    moved_data_log = (base_dir / args.moved_data_log).resolve()
    tracking_dir = (base_dir / args.tracking_dir).resolve()
    tracking_file = tracking_dir / args.tracking_file

    catalog = read_catalog(base_dir, args.catalog_file)
    littoral_cells = resolve_littoral_cells(catalog, args.littoral_cells, args.all)
    tracking_data = load_package_tracking(tracking_file)         # may be {} on first run
    latest_moved_by_cell = latest_moved_timestamp_by_cell(moved_data_log, catalog=catalog)  # {} if log absent

    print(f"Base directory: {base_dir}")
    print(f"Catalog file: {base_dir / args.catalog_file}")
    print(f"Exports directory: {exports_dir}")
    print(f"Moved-data log: {moved_data_log}")
    print(f"Tracking file: {tracking_file}")
    print(f"Dry run: {args.dry_run}")
    print(f"Force: {args.force}")
    print(f"Littoral cells: {', '.join(littoral_cells)}")

    results: list[ProcessResult] = []
    for littoral_cell in littoral_cells:
        # Decide whether to process this cell, using the --force flag as an
        # override to bypass the moved-data check entirely.
        should_process = args.force or has_new_data_for_cell(
            littoral_cell,
            tracking_data=tracking_data,
            latest_moved_by_cell=latest_moved_by_cell,
        )

        if not should_process:
            print(
                f"\nSkipping littoral cell: {littoral_cell} "
                "(no new moved data since last package)"
            )
            results.append(
                ProcessResult(
                    littoral_cell=littoral_cell,
                    export_dir=exports_dir / littoral_cell,
                    transect_count=0,
                    was_processed=False,
                    reason="no_new_data",
                )
            )
            continue

        print(f"\nProcessing littoral cell: {littoral_cell}")
        try:
            result = process_littoral_cell(
                base_dir=base_dir,
                exports_dir=exports_dir,
                catalog=catalog,
                littoral_cell=littoral_cell,
                floating_point_roundoffdigits=args.floating_point_roundoffdigits,
                dry_run=args.dry_run,
                checksum_algorithm=args.checksum_algorithm,
            )
        except FileNotFoundError as exc:
            print(f"Skipping {littoral_cell}: {exc}")
            results.append(
                ProcessResult(
                    littoral_cell=littoral_cell,
                    export_dir=exports_dir / littoral_cell,
                    transect_count=0,
                    was_processed=False,
                    reason="missing_data",
                )
            )
            continue

        results.append(result)

        if not args.dry_run:
            # Record the packaging timestamp so future runs can detect new data.
            tracking_data[littoral_cell] = {
                "last_packaged_utc": datetime.now(timezone.utc).isoformat(),
                # Also store when the data itself was last moved, for auditability.
                "latest_moved_data_utc": (
                    latest_moved_by_cell.get(littoral_cell).isoformat()
                    if latest_moved_by_cell.get(littoral_cell)
                    else None
                ),
                "export_dir": str(result.export_dir),
                "tar_file": str(result.tar_path),
                "manifest_file": str(result.manifest_path),
            }

    if not args.dry_run:
        save_package_tracking(tracking_file, tracking_data)

    print("\nSummary")
    for result in results:
        if result.was_processed:
            print(f"- {result.littoral_cell}: {result.transect_count} transects")
        else:
            print(f"- {result.littoral_cell}: skipped ({result.reason})")

        if not args.dry_run and result.was_processed:
            print(f"  Package: {result.tar_path}")
            print(f"  Manifest: {result.manifest_path}")

    if not args.dry_run:
        print(f"Tracking state saved to {tracking_file}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
