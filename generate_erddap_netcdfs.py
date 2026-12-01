#!/usr/bin/env python3
"""Generate ERDDAP-ready NetCDF files from littoral cell transect CSV exports.

This script is a callable version of GenerateERDDAPnetCDFs.ipynb.
It processes one, multiple, or all littoral cells under an exports directory.

Data flow overview:
  1. Read the littoral cell catalog to validate which cells exist and obtain
     their projection EPSG codes.
  2. For each cell, open its exports/<cell>/ directory which was populated
     by generate_ncei_bagit_packages.py.
  3. Read the per-cell inventory CSV and FGDC metadata XML to populate NetCDF
     global attributes with study-level descriptive metadata.
  4. For each transect CSV file, transform the NAD83 State Plane
     easting/northing coordinates to WGS84 lon/lat and write one NetCDF file
     following the CF-1.6 / ACDD-1.3 / IOOS-1.2 conventions.

Output files are written to exports/<cell>/netCDF/<cell>_<transect>_transect_data.nc.

Usage examples:
    # Generate NetCDFs for a single cell:
    python generate_erddap_netcdfs.py --littoral-cell BayoceanLC

    # Generate NetCDFs for all cells with export data present:
    python generate_erddap_netcdfs.py --all

    # Preview what would be generated without writing files:
    python generate_erddap_netcdfs.py --all --dry-run
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pandas as pd
import xmltodict
from netCDF4 import Dataset
from pyproj import Transformer

from provider_profiles import get_provider_profile, projection_name


def read_catalog(base_dir: Path, catalog_file: str) -> dict:
    """Load the littoral cell catalog from a JSON file.

    The catalog maps short cell keys (e.g. 'BayoceanLC') to metadata including
    the cell name, state, provider, and projection EPSG code.

    Args:
        base_dir:     Absolute project root directory.
        catalog_file: Catalog path relative to base_dir.

    Returns:
        Dict keyed by littoral cell short name.
    """
    with (base_dir / catalog_file).open("r", encoding="utf-8") as fcat:
        return json.load(fcat)


def transect_inventory_lonlat(df: pd.DataFrame, epsg_code: str | int) -> list[tuple[float, float]]:
    """Transform every easting/northing point in a transect DataFrame to lon/lat.

    Converts from the transect's NAD83 State Plane projection to WGS84
    geographic coordinates (EPSG:4326) using pyproj.

    This function performs a per-point transform over every row in the DataFrame,
    which is necessary to write accurate lat/lon values into the NetCDF output.
    Note: performing bulk per-point transforms may trigger ZIPDecode warnings
    from the PROJ datum-grid loader; these are cosmetic and do not affect the
    correctness of the transformed coordinates.

    Args:
        df:         DataFrame for one transect containing easting_meters and
                    northing_meters columns.
        epsg_code:  Source CRS as an EPSG string (e.g. 'epsg:32126') or integer
                    (e.g. 32126).  The 'epsg:' prefix is stripped if present.

    Returns:
        List of (lon, lat) tuples in WGS84, one entry per DataFrame row.
    """
    # Strip any 'epsg:' prefix so Transformer.from_crs receives a plain code.
    epsg_value = str(epsg_code).replace("epsg:", "")
    transformer_tolatlon = Transformer.from_crs(f"epsg:{epsg_value}", "epsg:4326", always_xy=True)

    eastings = df["easting_meters"]
    northings = df["northing_meters"]
    # Transform each point individually and collect results as a list of tuples.
    return [
        transformer_tolatlon.transform(float(eastings.iloc[ii]), float(northings.iloc[ii]))
        for ii in range(len(eastings))
    ]


def create_transect_netcdf(
    transect_netcdf_path: Path,
    transect_df: pd.DataFrame,
    metadict: dict,
    survey_refdates: list[int],
) -> None:
    """Write one NetCDF file for a single transect using CF/ACDD/IOOS conventions.

    The file follows a trajectory CDM type where each record in the 'time'
    dimension corresponds to one survey measurement point.  The trajectory
    identifier is survey_number, which groups points belonging to the same
    field survey.

    Global attributes are sourced from:
      - Provider-specific titles/creator/contributor values (provider_profiles.py)
        plus the NANOOS publisher block.
      - The FGDC metadata XML file (read via metadict) for study-level
        information such as abstract, purpose, and accuracy statements.

    Dimensions:
        time (n_rows)      — one entry per measurement point across all surveys.
        transect_id (1)    — scalar dimension identifying the transect.

    Variables written:
        littoral_cell, transect_id  — string identifiers (transect_id dim)
        survey_number               — integer trajectory ID (time dim)
        time                        — seconds since 1970-01-01 UTC (time dim)
        point_number                — integer point index within each survey
        latitude, longitude         — WGS84 degrees (transect_id x time)
        elevation                   — NAVD88 metres (transect_id x time)
        distance                    — horizontal distance from survey start (m)
        easting_meters              — NAD83 State Plane easting (m)
        northing_meters             — NAD83 State Plane northing (m)
        crs                         — projection name string
        measurement_approach        — 'LIDAR' or 'GPS' based on survey year

    Args:
        transect_netcdf_path: Absolute path where the .nc file will be written.
        transect_df:          DataFrame containing all survey rows for the transect,
                              including pre-computed latitude/longitude columns.
        metadict:             Parsed FGDC XML as a nested dict (via xmltodict).
        survey_refdates:      List of integer Unix timestamps (seconds since epoch)
                              aligned row-for-row with transect_df.
    """
    dataset = Dataset(str(transect_netcdf_path), "w")
    fillValue = -999
    # Provider-specific titles/people (DOGAMI vs WA Ecology) and the readable
    # name of the transect's State Plane projection.
    profile = get_provider_profile(transect_df.loc[0, "provider"])
    prj_name = projection_name(transect_df.loc[0, "projection"])

    try:
        # --- Global attributes (CF/ACDD/IOOS-required) ---
        dataset.title = profile["netcdf_title"]
        # Pull abstract and purpose text directly from the FGDC XML so metadata
        # remains the single source of truth across all output formats.
        dataset.summary = metadict["metadata"]["idinfo"]["descript"]["abstract"]
        dataset.purpose = metadict["metadata"]["idinfo"]["descript"]["purpose"]
        dataset.conventions = "CF-1.6, ACDD-1.3, IOOS-1.2"
        dataset.institution = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntorgp"]["cntorg"]

        # The second cntinfo block contains the individual contact person;
        # the email address is embedded in the free-text cntper field.
        cntper = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][1]["cntperp"]["cntper"]
        if "email:" in cntper:
            dataset.contact = cntper[cntper.find("email:") + 6:].strip()  # text after 'email:'
        else:
            # No contact person email (e.g. WA Ecology XML lists 'TBD'); use the org email.
            dataset.contact = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntemail"]

        dataset.contributor_email = profile["contributor_email"]
        dataset.contributor_name = profile["contributor_name"]
        dataset.contributor_role = profile["contributor_role"]
        dataset.contributor_role_vocabulary = "https://vocab.nerc.ac.uk/collection/G04/current/"
        dataset.contributor_url = profile["contributor_url"]

        dataset.creator_address = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntaddr"]["address"]
        dataset.creator_city = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntaddr"]["city"]
        dataset.creator_country = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntaddr"]["country"]
        dataset.creator_email = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntemail"]
        dataset.creator_institution = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntorgp"]["cntorg"]
        dataset.creator_name = profile["creator_name"]
        dataset.creator_postalcode = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntaddr"]["postal"]
        dataset.creator_sector = profile["creator_sector"]
        dataset.create_state = metadict["metadata"]["idinfo"]["ptcontac"]["cntinfo"][0]["cntaddr"]["state"]
        dataset.creator_type = profile["creator_type"]

        dataset.publisher_address = "Henderson Hall, 616 NE Northlake Place, Seattle, WA 98105"
        dataset.publisher_city = "Seattle"
        dataset.publisher_country = "USA"
        dataset.publisher_email = "setht1 at uw.edu"
        dataset.publisher_institution = "Northwest Association of Networked Ocean Observing Systems (NANOOS)"
        dataset.publisher_name = "Seth Travis"
        dataset.publisher_postalcode = "98105"
        dataset.publisher_sector = "academic"
        dataset.publisher_state = "WA"
        dataset.publisher_type = "person"
        dataset.publisher_url = "https://www.nanoos.org/"
        dataset.ror = "https://ror.org/01a258x16"

        dataset.position_accuracy = metadict["metadata"]["dataqual"]["posacc"]["horizpa"]["horizpar"]
        dataset.horizontal_accuracy = metadict["metadata"]["dataqual"]["posacc"]["horizpa"]["qhorizpa"]["horizpav"]
        dataset.vertical_accuracy = metadict["metadata"]["dataqual"]["posacc"]["vertacc"]["qvertpa"]["vertaccv"]

        # CDM trajectory type: each survey is a separate trajectory identified
        # by survey_number.  height (elevation) is the altitude proxy variable.
        dataset.cdm_data_type = "trajectory"
        dataset.cdm_trajectory_variables = "survey_number"
        dataset.cdm_altitude_proxy = "height"

        # --- Dimensions ---
        # 'time' spans all measurement points across every survey for this transect.
        # 'transect_id' is a scalar dimension used for transect-level string variables.
        nrows = len(transect_df)
        dataset.createDimension("time", nrows)
        dataset.createDimension("transect_id", 1)

        # --- Variables ---
        # Scalar string identifiers for the littoral cell and transect.
        littoral = dataset.createVariable("littoral_cell", str, ("transect_id",))
        littoral.long_name = "littoral_cell"
        littoral.description = "Littoral cell for a collection of transect surveys"
        littoral.units = "1"
        littoral.ioos_category = "Identifier"
        littoral[0] = transect_df.loc[0, "littoralcell_fullname"]

        transect = dataset.createVariable("transect_id", str, ("transect_id",))
        transect.long_name = "transect_id"
        transect.description = "Transect ID within a littoral cell"
        transect.units = "1"
        transect.ioos_category = "Identifier"
        transect[0] = transect_df.loc[0, "transect_name"]

        # survey_number serves as the CF trajectory_id: every row belonging to
        # the same survey has the same integer value.
        survey = dataset.createVariable("survey_number", "i4", ("time",))
        survey.long_name = "survey_number"
        survey.description = "Survey number for a given beach profile at a given transect"
        survey.cf_role = "trajectory_id"
        survey.units = "1"
        survey.ioos_category = "Identifier"
        survey[:] = transect_df.loc[:, "survey_number"]

        surveytime = dataset.createVariable("time", "f8", ("time",))
        surveytime.long_name = "survey_time"
        surveytime.description = "sampling time of a given beach profile"
        surveytime.units = "seconds since 1970-01-01 00:00:00"
        surveytime.timezone = "UTC"
        surveytime.calendar = "gregorian"
        surveytime[:] = survey_refdates

        ptnum = dataset.createVariable("point_number", "i4", ("time",))
        ptnum.long_name = "point_number"
        ptnum.description = "Point number in a survey for a given beach profile"
        ptnum.units = "1"
        ptnum.ioos_category = "Identifier"
        ptnum[:] = transect_df.loc[:, "point_number"]

        latitude = dataset.createVariable("latitude", "f8", ("transect_id", "time"))
        latitude.long_name = "latitude"
        latitude.description = "Latitude position in degrees North"
        latitude.units = "degrees"
        latitude[:] = np.expand_dims(transect_df.loc[:, "latitude"].to_numpy(), axis=0)

        longitude = dataset.createVariable("longitude", "f8", ("transect_id", "time"))
        longitude.long_name = "longitude"
        longitude.description = "Longitude position in degrees East"
        longitude.units = "degrees"
        longitude[:] = np.expand_dims(transect_df.loc[:, "longitude"].to_numpy(), axis=0)

        elev = dataset.createVariable("elevation", "f8", ("transect_id", "time"))
        elev.long_name = "height above the geoid"
        elev.standard_name = "height"
        elev.description = "Vertical distance above reference level"
        elev.units = "meters"
        elev.vertical_datum = "NAVD88"
        elev.fill_value = fillValue
        elev.missing_value = fillValue
        elev[:] = np.expand_dims(transect_df.loc[:, "elevation_meters"].to_numpy(), axis=0)

        dist = dataset.createVariable("distance", "f8", ("transect_id", "time"))
        dist.long_name = "horizontal_distance"
        dist.description = "Horizontal distance in meters from the survey start point (0)"
        dist.units = "meters"
        dist.fill_value = fillValue
        dist.missing_value = fillValue
        dist[:] = np.expand_dims(transect_df.loc[:, "distance_meters"].to_numpy(), axis=0)

        easting = dataset.createVariable("easting_meters", "f8", ("transect_id", "time"))
        easting.long_name = "easting_meters"
        easting.description = f"{prj_name} easting (meters) coordinate in the transect projection"
        easting.units = "meters"
        easting.grid_mapping = transect_df.loc[0, "projection"]
        easting.fill_value = fillValue
        easting.missing_value = fillValue
        easting[:] = np.expand_dims(transect_df.loc[:, "easting_meters"].to_numpy(), axis=0)

        northing = dataset.createVariable("northing_meters", "f8", ("transect_id", "time"))
        northing.long_name = "northing_meters"
        northing.description = f"{prj_name} northing (meters) coordinate in the transect projection"
        northing.units = "meters"
        northing.grid_mapping = transect_df.loc[0, "projection"]
        northing.fill_value = fillValue
        northing.missing_value = fillValue
        northing[:] = np.expand_dims(transect_df.loc[:, "northing_meters"].to_numpy(), axis=0)

        crs = dataset.createVariable("crs", str, ("transect_id", "time"))
        crs.long_name = "coordinate_reference_system"
        crs.description = "State Plane projection used in the transect data easting and northing coordinates"
        crs.units = "1"
        crs[:] = np.expand_dims(transect_df["projection"].to_numpy().squeeze(), axis=0)

        meastype = dataset.createVariable("measurement_approach", str, ("transect_id", "time"))
        meastype.long_name = "measurement_approach"
        meastype.description = "Method by which elevation and position measurements were taken"
        meastype.units = "1"
        meastype[:] = np.expand_dims(transect_df["measurement_approach"].to_numpy().squeeze(), axis=0)

    finally:
        # Always close the Dataset to flush buffers and release the file lock,
        # even if an exception occurs mid-write.
        dataset.close()


def process_littoralcell(base_exports_dir: Path, sitename: str, dry_run: bool = False) -> tuple[int, int]:
    """Generate NetCDF files for all transects in one littoral cell's export folder.

    Reads the inventory CSV and transect CSVs from exports/<cell>/csv/ and the
    FGDC metadata XML from exports/<cell>/ (falling back to the legacy BagIt
    layout under exports/<cell>/data/),
    then iterates over the transect entries in the inventory.  For each transect,
    it locates the corresponding transect-data CSV, computes WGS84 coordinates,
    converts survey dates to Unix timestamps, and writes a NetCDF file to
    exports/<cell>/netCDF/ (not included in the NCEI tarball).

    Missing transect CSVs are logged and counted as skipped rather than raising
    an exception so that a partially-exported cell still produces outputs for the
    transects that do exist.

    Args:
        base_exports_dir: Absolute path to the exports/ directory.
        sitename:         Littoral cell short name (e.g. 'BayoceanLC').
        dry_run:          If True, print what would be created without writing files.

    Returns:
        Tuple (created_count, skipped_count) where created_count is the number of
        NetCDF files written and skipped_count is the number of transects whose
        CSV was not found.
    """
    loc_basedir = base_exports_dir / sitename
    # Current layout: exports/<cell>/{xml,geojson,README.md,csv/}.
    # Legacy BagIt layout nested the same files under exports/<cell>/data/.
    locdir = loc_basedir if (loc_basedir / "csv").is_dir() else loc_basedir / "data"
    csvdir = locdir / "csv" if (locdir / "csv").exists() else locdir
    savedir = locdir / "netCDF"       # where we write the .nc output files

    if not locdir.exists():
        # Cell has not been packaged yet or the export is missing; skip gracefully.
        print(f"   Skip {sitename}: missing data directory {locdir}")
        return 0, 0

    if not dry_run:
        savedir.mkdir(parents=True, exist_ok=True)

    # Collect all transect-data CSV files from the preferred CSV folder.
    locfiles = sorted(
        [
            file
            for file in os.listdir(csvdir)
            if file.endswith(".csv") and "transect_data" in file
        ]
    )

    # The inventory CSV lists one row per transect with projection and lon/lat info.
    loc_inventory_path = csvdir / f"{sitename}_littoralcell_inventory.csv"
    loc_inventory = pd.read_csv(loc_inventory_path)

    # Parse the FGDC metadata XML into a nested dict so we can read descriptive
    # metadata (abstract, purpose, contact info) into the NetCDF global attributes.
    loc_xmlpath = locdir / f"{sitename}_FGDC_Metadata.xml"
    tree = ET.parse(loc_xmlpath)
    root = tree.getroot()
    metadict = xmltodict.parse(ET.tostring(root))

    created_count = 0
    skipped_count = 0

    for transect_fileind in range(len(loc_inventory)):
        transect_name = loc_inventory.loc[transect_fileind, "transect"]
        projection = str(loc_inventory.loc[transect_fileind, "projection"])
        # Reconstruct the expected CSV filename using the same naming convention as
        # generate_ncei_bagit_packages.py (cell_transect_..._prj_epsgNNNN.csv).
        expected_csv = (
            f"{sitename}_{transect_name}_transect_data_prj_"
            f"{projection.replace(':', '')}.csv"
        )
        print(expected_csv)

        if expected_csv not in locfiles:
            skipped_count += 1
            print(f"   Skip missing transect CSV: {expected_csv}")
            continue

        transect_df = pd.read_csv(csvdir / expected_csv)
        # Add extra columns that create_transect_netcdf expects but that are not
        # present in the raw CSV (they come from the inventory instead).
        transect_df["littoralcell_fullname"] = loc_inventory.loc[transect_fileind, "littoralcell_fullname"]
        transect_df["transect_name"] = transect_name
        transect_df["projection"] = projection
        transect_df["provider"] = loc_inventory.loc[transect_fileind, "provider"]

        # Convert the projected easting/northing values to WGS84 lon/lat for each row.
        transect_lonlats = transect_inventory_lonlat(transect_df.copy(), projection)
        transect_lons, transect_lats = zip(*transect_lonlats)
        transect_df["longitude"] = transect_lons
        transect_df["latitude"] = transect_lats

        # Convert survey dates to integer Unix timestamps (seconds since 1970-01-01).
        # These are stored in the NetCDF 'time' variable.
        survey_refdate = datetime.datetime(1970, 1, 1)
        survey_dates = pd.to_datetime(transect_df["survey_date"]).dt.to_pydatetime()
        survey_refdates = [int((sdate - survey_refdate).total_seconds()) for sdate in survey_dates]

        transect_netcdf_filename = f"{sitename}_{transect_name}_transect_data.nc"
        transect_netcdf_path = savedir / transect_netcdf_filename
        print(f"   Create {transect_netcdf_filename}")
        if not dry_run:
            create_transect_netcdf(transect_netcdf_path, transect_df, metadict, survey_refdates)
            created_count += 1

    return created_count, skipped_count


def discover_littoral_cells(base_exports_dir: Path) -> list[str]:
    """Return a sorted list of littoral cell names for which export data exists.

    A cell is considered exportable when exports/<cell>/csv/ (current layout
    written by generate_ncei_bagit_packages.py) or exports/<cell>/data/ (legacy
    BagIt layout) exists.
    Cells that have been added to the catalog but not yet packaged will not
    appear in this list.
    """
    cells: list[str] = []
    if not base_exports_dir.exists():
        return cells

    for child in sorted(base_exports_dir.iterdir()):
        if child.is_dir() and ((child / "csv").is_dir() or (child / "data").is_dir()):
            cells.append(child.name)
    return cells


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate ERDDAP NetCDF files for one or more littoral cells."
    )
    parser.add_argument(
        "--base-dir",
        default=".",
        help="Project base directory containing the littoral catalog and exports folder.",
    )
    parser.add_argument(
        "--catalog-file",
        default="info_jsons/LittoralCell_Catalog.json",
        help="Littoral cell catalog JSON file relative to --base-dir.",
    )
    parser.add_argument(
        "--exports-dir",
        default="exports",
        help="Base exports directory containing littoral cell subfolders.",
    )
    parser.add_argument(
        "--littoral-cell",
        dest="littoral_cells",
        action="append",
        default=[],
        help="Littoral cell folder name to process. Repeat flag to process multiple cells.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Process all littoral cell folders found under --exports-dir.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be generated without writing NetCDF files.",
    )
    return parser.parse_args()


def resolve_littoral_cells(catalog: dict, requested_cells: list[str], process_all: bool) -> list[str]:
    """Validate and return the final ordered list of littoral cells to process.

    When --all is set, returns every key present in the catalog (sorted).
    Otherwise, validates requested_cells against the catalog and raises ValueError
    on any unknown cell name so typos produce a clear error message.

    Args:
        catalog:         Parsed catalog dictionary.
        requested_cells: Cells specified via --littoral-cell on the command line.
        process_all:     True if --all was passed.

    Returns:
        Ordered list of cell names to process.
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
    """Entry point: parse arguments and generate NetCDF files for each cell.

    Validates requested cells against the catalog, warns about any cells for
    which export data is not yet available, then calls process_littoralcell()
    for each cell in turn.

    Returns:
        0 on success.
    """
    args = parse_args()
    base_dir = Path(args.base_dir).resolve()
    base_exports_dir = (base_dir / args.exports_dir).resolve()
    catalog = read_catalog(base_dir, args.catalog_file)

    littoral_cells = resolve_littoral_cells(
        catalog,
        requested_cells=args.littoral_cells,
        process_all=args.all,
    )

    discovered_cells = set(discover_littoral_cells(base_exports_dir))
    missing_exports = [cell for cell in littoral_cells if cell not in discovered_cells]
    if missing_exports:
        print(
            "Warning: missing exports/data folders for: "
            f"{', '.join(missing_exports)}. These cells will fail if processed."
        )

    print(f"Base directory: {base_dir}")
    print(f"Catalog file: {base_dir / args.catalog_file}")
    print(f"Exports directory: {base_exports_dir}")
    print(f"Dry run: {args.dry_run}")
    print(f"Littoral cells: {', '.join(littoral_cells)}")

    for sitename in littoral_cells:
        print(f"Begin processing data for: {sitename}")
        created_count, skipped_count = process_littoralcell(base_exports_dir, sitename, dry_run=args.dry_run)
        print(f"Finished {sitename}: created={created_count}, skipped_missing={skipped_count}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
