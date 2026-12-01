# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A Python pipeline that turns NANOOS beach/shoreline profile surveys (MATLAB `.mat` files, one per transect) into NCEI archive packages and ERDDAP NetCDFs. It covers Oregon (DOGAMI) and Washington (WA Dept. of Ecology) littoral cells. There is no build step, test suite, or linter. Each script is a standalone CLI.

## Environment and commands

```bash
conda env create -f environment.yml
conda activate dogami-shoreline
```

All scripts support `--help` and `--dry-run`. Run them from the repo root (default paths are relative to it).

```bash
# Full pipeline: download -> package -> NetCDF
python run_data_processing_pipeline.py --base-dir .
python run_data_processing_pipeline.py --dry-run --no-email-on-failure
python run_data_processing_pipeline.py --force-bagit --force-netcdf          # rebuild regardless of new data
python run_data_processing_pipeline.py --littoral-cell NeskowinLC            # one cell end-to-end

# Individual stages
python download_latest_beach_data.py [--state oregon|washington] [--littoral-cell X] [--dry-run]
python generate_ncei_bagit_packages.py --littoral-cell X [--force] | --all
python generate_erddap_netcdfs.py --littoral-cell X | --all
```

To test packaging or NetCDF changes without touching real outputs, pass absolute `--exports-dir` and `--tracking-dir` (the packaging script), or `--output-dir`/`--existing-data-dir`/`--log-file` (the downloader), pointing at a scratch directory.

## Architecture

### Catalog is the source of truth
`info_jsons/LittoralCell_Catalog.json` maps each cell key (e.g. `NeskowinLC`, `ClatsopP`, `NorthBeach`) to `state`, `provider`, `projection` (`epsg:3212x`) and its `transects` list. Every script loads it. A cell's catalog key, its `data/<cell>/` folder, `metadata/<cell>_FGDC_Metadata.xml`, and its `exports/<cell>` name must all agree. Historically some data folders dropped the `LC` suffix (e.g. `Bayocean` vs `BayoceanLC`), so several helpers normalize names by adding or stripping `LC` (`normalize_folder_to_catalog_key`, `infer_existing_subfolder`, `resolve_littoral_data_dir`). Keep that tolerance when changing path logic.

### Stage 1: `download_latest_beach_data.py`
Two source paths feed one shared download/sync flow, chosen by `--state` or by the catalog `state` of `--littoral-cell`:
- **Oregon:** crawls the WebDAV tree at `https://coho.nanoos.org/dav/BeachProfile_data/`. Files belonging to Washington catalog cells are excluded.
- **Washington:** first tries to refresh `data/waecy_profiles_urls_ncei.csv` from the WA Ecology server (`--wa-url-list-url`) and falls back to the local copy on any failure. It then downloads each URL listed. Filenames look like `<Cell><N>_ReducedData.mat`. The cell comes from a catalog transect lookup, falling back to the prefix with trailing digits removed.

Files are downloaded into `data/latest_beach_data/<cell>/` only when the remote `Last-Modified` time is newer. `sync_staged_to_existing()` then moves them into `data/<cell>/`, skipping files with the same size and mtime. Every real move is upserted into `data/moved_data_log.csv` (one row per destination).

### Change detection across stages
- **Downloader → packaging gate:** the orchestrator records `run_start_utc` before the downloader runs. It reads `moved_data_log.csv` for `moved` rows newer than that and takes the cell from the path segment after `data/`. If no cells moved and `--force-bagit` isn't set, it stops.
- **Packaging skip:** `generate_ncei_bagit_packages.py` independently skips a cell unless the log's latest move time for that cell is newer than `last_packaged_utc` in `data/package_tracking/bagit_package_tracking.json` (or `--force` is set).
- **Packaging → NetCDF:** the orchestrator compares the tracking JSON before and after packaging. Only cells whose `last_packaged_utc` changed go on to NetCDF generation (unless `--force-netcdf`).

Changing the log columns, tracking JSON keys, or the `data/<cell>/file` path layout breaks this chain.

### Stage 2: `generate_ncei_bagit_packages.py` (the name is historical: BagIt is no longer used)
For each cell it parses each `.mat` `Profile_data` matrix (`transect_mat_to_df`), converts State Plane coordinates to lon/lat with pyproj, and rebuilds `exports/<cell>/` from scratch:
- `<cell>_FGDC_Metadata.xml` (copied from `metadata/`)
- `<cell>_littoralcell_inventory.geojson`
- `README.md` (filled from `bagit_README_template.md` `^^TOKEN^^` placeholders)
- `csv/<cell>_<transect>_transect_data_prj_epsg<code>.csv` and `csv/<cell>_littoralcell_inventory.csv`

It then writes the NCEI deliverables to the top level of `exports/`, following NCEI's instructions:
- `<cell>.tar.gz`: always all of the cell's data, changed or not. Members sit at the archive root plus `csv/`, with no BagIt files. It is built from an explicit file list, so other folders such as `netCDF/` are never included.
- `<cell>.tar.gz.mnf`: a single line `<file_name>,<checksum>,<size_in_bytes>` with no spaces. MD5 by default (`--checksum-algorithm`).

### Stage 3: `generate_erddap_netcdfs.py`
Reads `exports/<cell>/csv/` plus the FGDC XML (parsed with xmltodict into CF/ACDD/IOOS global attributes) and writes one `.nc` per transect to `exports/<cell>/netCDF/`. It also accepts the legacy BagIt layout `exports/<cell>/data/`. The NetCDF script rebuilds the transect CSV filename from the inventory's `projection` column. Keep that naming convention in sync with the packaging script.

### Orchestrator: `run_data_processing_pipeline.py`
Runs the three scripts as subprocesses and stops on the first non-zero exit. On failure it can email the data manager, and it can email when packages update. SMTP credentials come from `info_jsons/user_info.json` (gitignored; template in `user_info.example.json`).

### Provider-specific text: `provider_profiles.py`
Anything that differs between DOGAMI (Oregon) and WA Ecology lives in `PROVIDER_PROFILES`, keyed by the catalog `provider`. That covers:
- the README template tokens (`^^PROGRAM_TITLE^^`, `^^METHODS^^`, `^^REGION^^`, and so on)
- NetCDF title, creator and contributor attributes
- `PROJECTION_NAMES`
- the `measurement_approach` rule: DOGAMI surveys before 2004 are `LIDAR`; WA surveys are always `GPS` (RTK-GNSS)

Organization-level contact, abstract and accuracy fields are still read from the FGDC XML. Never hardcode provider wording in the scripts or template; add it to the profile instead.

## Gotchas

- Washington `.mat` coordinates are in NAD83 Washington State Plane South (`epsg:32149`), not Oregon North. If transects plot offshore, the catalog `projection` is wrong.
- Change detection only notices new `.mat` data. After editing the catalog, FGDC XML, template or provider profiles, rebuild the affected cells with `--force`.
- `exports/` and `data/latest_beach_data/` are gitignored, as is `*.mat`.
- The download staging folder is emptied by each sync, so every run downloads all remote files again. Unchanged files are then caught at the move step by comparing size and mtime.
