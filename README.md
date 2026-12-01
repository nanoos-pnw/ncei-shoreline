# NANOOS Shoreline Profile Pipeline (Oregon DOGAMI + Washington Ecology)

A Python pipeline that turns NANOOS beach and shoreline profile surveys into NCEI archive packages and ERDDAP-ready NetCDF files.

| Region | Data provider | Catalog `provider` | Source of `.mat` files |
|--------|---------------|--------------------|------------------------|
| Oregon | Oregon Department of Geology and Mineral Industries (DOGAMI) | `DOGAMI-NANOOS` | NANOOS WebDAV: `https://coho.nanoos.org/dav/BeachProfile_data/` |
| Washington | Washington State Department of Ecology, Coastal Monitoring and Analysis Program (CMAP) | `WA-ECOLOGY` | URLs listed in `data/waecy_profiles_urls_ncei.csv` (a newer copy is fetched from Ecology on each run) |

The pipeline has three stages. An orchestrator script can run them in sequence:

1. **Download.** Fetch new or updated `.mat` transect files and file them under `data/<cell>/`.
2. **Package.** Convert each littoral cell's data to CSV, GeoJSON, README and FGDC XML, then write one NCEI tarball (`exports/<cell>.tar.gz`) and its manifest (`exports/<cell>.tar.gz.mnf`).
3. **NetCDF.** Write one CF/ACDD/IOOS NetCDF file per transect for ERDDAP.

---

## Contents

- [How it works](#how-it-works)
- [Installation](#installation)
- [Configuration](#configuration)
- [Manual operation](#manual-operation)
- [Automated operation (Linux cron)](#automated-operation-linux-cron)
- [Outputs](#outputs)
- [Troubleshooting](#troubleshooting)

---

## How it works

```
                    Oregon: crawl NANOOS WebDAV
                    Washington: refresh + read waecy_profiles_urls_ncei.csv
                                      │
download_latest_beach_data.py ────────┤  download only if remote Last-Modified is newer
                                      ▼
            data/latest_beach_data/<cell>/*.mat   (staging)
                                      │  move new/changed files
                                      ▼
            data/<cell>/*_ReducedData.mat   ──►  data/moved_data_log.csv
                                      │
generate_ncei_bagit_packages.py ──────┤  only cells with newly moved data (or --force)
                                      ▼
            exports/<cell>/{XML, GeoJSON, README.md, csv/}
            exports/<cell>.tar.gz  +  exports/<cell>.tar.gz.mnf
                                      │  ──►  data/package_tracking/bagit_package_tracking.json
generate_erddap_netcdfs.py ───────────┤  only cells packaged in this run (or --force-netcdf)
                                      ▼
            exports/<cell>/netCDF/*.nc
```

### Key files

| File | Purpose |
|------|---------|
| `run_data_processing_pipeline.py` | Orchestrator. Runs all three stages, skips later stages when nothing changed, and emails on failure. |
| `download_latest_beach_data.py` | Stage 1. Downloads Oregon and Washington data and moves it into `data/`. |
| `generate_ncei_bagit_packages.py` | Stage 2. Builds the NCEI tarball and manifest for each cell. The name is historical: BagIt is no longer used. |
| `generate_erddap_netcdfs.py` | Stage 3. Writes NetCDF files for ERDDAP. |
| `provider_profiles.py` | Provider-specific text and settings (program names, README wording, NetCDF creator/contributor attributes, LIDAR/GPS rules, projection names). |
| `info_jsons/LittoralCell_Catalog.json` | **Source of truth** for littoral cells: name, state, provider, projection and transect list. |
| `metadata/<cell>_FGDC_Metadata.xml` | FGDC metadata for each cell. Copied into packages and read for NetCDF global attributes. |
| `bagit_README_template.md` | Template for each cell's README.md. Values are filled into `^^TOKEN^^` placeholders. |
| `data/waecy_profiles_urls_ncei.csv` | Washington `.mat` file URLs, one per row. Refreshed from Ecology automatically. |

### Change detection

Each run only repeats the work that new data requires:

- The downloader logs every file it moves into `data/` in `data/moved_data_log.csv`.
- The packaging stage rebuilds a cell only if the log shows a move newer than that cell's `last_packaged_utc` in `data/package_tracking/bagit_package_tracking.json`.
- The orchestrator runs NetCDF generation only for cells whose `last_packaged_utc` changed during the run.

When a cell is rebuilt, its tarball always contains **all** of that cell's data, not just the files that changed.

---

## Installation

Requirements:

- Conda (Miniconda, Miniforge or Anaconda)
- Outbound HTTPS access to `coho.nanoos.org` and `fortress.wa.gov`
- Enough free disk space for the source data, exports and NetCDFs. A full rebuild of all cells needs a few hundred MB of headroom.

```bash
git clone <repository-url> ncei-shoreline
cd ncei-shoreline
conda env create -f environment.yml
conda activate dogami-shoreline
```

Check that each script starts:

```bash
python run_data_processing_pipeline.py --help
python download_latest_beach_data.py --help
python generate_ncei_bagit_packages.py --help
python generate_erddap_netcdfs.py --help
```

To update an existing environment after `environment.yml` changes:

```bash
conda env update -f environment.yml --prune
```

---

## Configuration

### Email notifications

The orchestrator emails a report when a run fails. It can also email when packages are updated (`--email-on-bagit-update`). SMTP settings are read from `info_jsons/user_info.json`, which git ignores:

```bash
cp info_jsons/user_info.example.json info_jsons/user_info.json
chmod 600 info_jsons/user_info.json   # Linux: keep credentials private
```

```json
{
  "email_login": "user@example.com",
  "email_passwd": "app-password-or-secret",
  "email_fromaddr": "sender@example.com",
  "email_toaddr": "recipient@example.com",
  "smtpserver": "smtp.example.com:587"
}
```

The recipients can be overridden with `--failure-toaddr` and `--bagit-update-toaddr`.

### Littoral cell catalog

Each entry in `info_jsons/LittoralCell_Catalog.json` looks like this:

```json
"NorthBeach": {
    "name": "North Beach",
    "state": "Washington",
    "provider": "WA-ECOLOGY",
    "projection": "epsg:32149",
    "transects": ["NorthBeach1", "NorthBeach2", "..."]
}
```

- `state` decides which download path is used. `Washington` cells come from the URL list; all other cells come from WebDAV.
- `provider` must match a key in `provider_profiles.py`.
- `projection` is the NAD83 State Plane CRS of the `.mat` easting/northing values:

  | Projection | EPSG code |
  |------------|-----------|
  | Oregon North | `epsg:32126` |
  | Oregon South | `epsg:32127` |
  | Washington South | `epsg:32149` |

**To add a littoral cell:**

1. Add its catalog entry.
2. Add `metadata/<cell>_FGDC_Metadata.xml`.
3. Make sure its `.mat` files will land in `data/<cell>/`. For Washington, add the URLs to the CSV.
4. Run the packaging stage with `--force` for that cell.

---

## Manual operation

Run all commands from the repository root with the conda environment active. Every script accepts `--dry-run`, which shows what would happen without writing files.

### Run the full pipeline once

```bash
python run_data_processing_pipeline.py --base-dir .
```

Common options:

```bash
python run_data_processing_pipeline.py --dry-run --no-email-on-failure   # preview, no emails
python run_data_processing_pipeline.py --littoral-cell NeskowinLC        # one cell, all stages
python run_data_processing_pipeline.py --force-bagit --force-netcdf      # rebuild even without new data
python run_data_processing_pipeline.py --email-on-bagit-update           # email when packages change
```

### Run stages individually

**Stage 1: download and sync**

```bash
python download_latest_beach_data.py                          # Oregon + Washington
python download_latest_beach_data.py --state oregon           # WebDAV only
python download_latest_beach_data.py --state washington       # URL list only
python download_latest_beach_data.py --littoral-cell LongBeach
```

- `--wa-url-list-url` changes where the Washington URL list is refreshed from. Pass `--wa-url-list-url ""` to skip the refresh and use the local CSV as is.
- `--wa-url-file` points at a different local CSV.

**Stage 2: build NCEI packages**

```bash
python generate_ncei_bagit_packages.py --all                     # cells with new data only
python generate_ncei_bagit_packages.py --all --force             # every cell
python generate_ncei_bagit_packages.py --littoral-cell NorthBeach --littoral-cell LongBeach --force
```

`--checksum-algorithm sha256` switches the manifest checksum from the default MD5.

**Stage 3: build NetCDFs**

```bash
python generate_erddap_netcdfs.py --all
python generate_erddap_netcdfs.py --littoral-cell GraylandPlains
```

### Common manual tasks

**Rebuild Washington packages after a catalog or metadata change.** For example, the Washington projection was corrected from `epsg:32126` to `epsg:32149`. Change detection doesn't notice edits like this, so force a rebuild:

```bash
python generate_ncei_bagit_packages.py --force \
  --littoral-cell NorthBeach --littoral-cell GraylandPlains --littoral-cell LongBeach
python generate_erddap_netcdfs.py \
  --littoral-cell NorthBeach --littoral-cell GraylandPlains --littoral-cell LongBeach
```

**Test changes without touching real outputs.** Point the outputs at a scratch directory:

```bash
python generate_ncei_bagit_packages.py --littoral-cell ClatsopP --force \
  --exports-dir /tmp/ncei-test/exports --tracking-dir /tmp/ncei-test/tracking
python generate_erddap_netcdfs.py --littoral-cell ClatsopP --exports-dir /tmp/ncei-test/exports
```

**Check a package before sending it to NCEI.** The manifest line should match the tarball's checksum and size:

```bash
cat exports/NeskowinLC.tar.gz.mnf
md5sum exports/NeskowinLC.tar.gz && stat -c %s exports/NeskowinLC.tar.gz
tar tzf exports/NeskowinLC.tar.gz
```

---

## Automated operation (Linux cron)

`run_data_processing_pipeline.py` is designed to run unattended:

- Runs with no new data finish quickly. Stages 2 and 3 are skipped when nothing new was downloaded.
- A failed stage sends a failure email (if `user_info.json` is configured) and exits with a non-zero status.

The recommended setup is a small wrapper script called from cron.

### 1. Find the environment's Python

Cron runs with a minimal environment and does not run `conda activate`. Call the environment's Python by its absolute path:

```bash
conda activate dogami-shoreline
which python        # e.g. /home/<user>/miniforge3/envs/dogami-shoreline/bin/python
```

### 2. Create a wrapper script

Save this as, for example, `~/bin/run_ncei_shoreline.sh`, and adjust the three paths at the top:

```bash
#!/usr/bin/env bash
# Unattended run of the NANOOS shoreline pipeline (intended for cron).
set -uo pipefail

REPO_DIR="/opt/ncei-shoreline"                                        # repository root
PYTHON="/home/<user>/miniforge3/envs/dogami-shoreline/bin/python"    # from step 1
LOG_DIR="/var/log/ncei-shoreline"                                     # must be writable by the cron user

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/pipeline_$(date -u +%Y%m%d).log"
exec >>"$LOG_FILE" 2>&1

# Do not start if a previous run is still going (e.g. slow downloads).
exec 9>"$LOG_DIR/pipeline.lock"
if ! flock -n 9; then
    echo "$(date -u +%FT%TZ) Previous run still in progress; skipping."
    exit 0
fi

echo "=== $(date -u +%FT%TZ) pipeline start ==="
cd "$REPO_DIR" || exit 1
"$PYTHON" run_data_processing_pipeline.py --base-dir "$REPO_DIR" "$@"
status=$?
echo "=== $(date -u +%FT%TZ) pipeline end (exit $status) ==="

# Keep 90 days of logs.
find "$LOG_DIR" -name 'pipeline_*.log' -mtime +90 -delete

exit $status
```

```bash
chmod +x ~/bin/run_ncei_shoreline.sh
~/bin/run_ncei_shoreline.sh --dry-run --no-email-on-failure    # test it once by hand
tail -n 50 /var/log/ncei-shoreline/pipeline_$(date -u +%Y%m%d).log
```

Any arguments passed to the wrapper go to the orchestrator, so the same script can handle both routine and forced runs.

### 3. Add the cron job

Edit the crontab of the user that owns the repository (`crontab -e`):

```cron
# NANOOS shoreline pipeline
# The pipeline sends its own failure emails, so silence cron's mail.
MAILTO=""
CRON_TZ=America/Los_Angeles

# Daily at 06:15: download new data; package and build NetCDFs only if something changed.
15 6 * * *  /home/<user>/bin/run_ncei_shoreline.sh

# Optional: also email when NCEI packages are updated.
# 15 6 * * *  /home/<user>/bin/run_ncei_shoreline.sh --email-on-bagit-update

# Optional: monthly full rebuild of every package and NetCDF (1st of the month, 03:00).
# 0 3 1 * *  /home/<user>/bin/run_ncei_shoreline.sh --force-bagit --force-netcdf
```

Notes:

- `crontab -l` lists the installed jobs. The cron schedule format is `minute hour day-of-month month day-of-week`.
- `CRON_TZ` is supported by cronie (RHEL, Fedora, Rocky). On Debian/Ubuntu cron it is ignored and times are in the system timezone.
- Run the job as a user that can write to `data/`, `exports/` and the log directory. Don't run it as root.
- Survey data changes at most a few times a year, so a daily or weekly schedule is plenty.

### 4. Monitor

- **Logs:** each run appends to `pipeline_YYYYMMDD.log` in `LOG_DIR`. A run with no new data ends with `No newly moved data found in this run. Skipping BagIt and NetCDF steps.`
- **Failures:** if `info_jsons/user_info.json` is configured, a failure email is sent. The log also shows `pipeline end (exit N)` with a non-zero `N`.
- **What changed:** see `data/moved_data_log.csv` (files moved into `data/`) and `data/package_tracking/bagit_package_tracking.json` (when each cell was last packaged, with its tarball and manifest paths).
- **Cron itself:** `grep CRON /var/log/syslog` (Debian/Ubuntu) or `journalctl -u crond` (RHEL family) confirms the job started.

### Disabling or pausing

Comment out the line with `crontab -e`, or remove all of this user's jobs with `crontab -r` (careful: this deletes the whole crontab). A run that is already going finishes normally. The lock file stops a new run from starting on top of it.

---

## Outputs

| Path | Contents |
|------|----------|
| `data/<cell>/*_ReducedData.mat` | Source transect data (one file per transect) |
| `data/latest_beach_data/` | Download staging area (emptied after each sync) |
| `data/latest_beach_data/download_log.csv` | Latest download time per file |
| `data/moved_data_log.csv` | Latest time each file was moved into `data/` |
| `data/package_tracking/bagit_package_tracking.json` | Per-cell `last_packaged_utc`, tarball and manifest paths |
| `exports/<cell>/` | Unpacked package contents, plus `netCDF/` |
| `exports/<cell>.tar.gz` | **NCEI submission package** for the cell |
| `exports/<cell>.tar.gz.mnf` | **NCEI manifest** for the tarball |
| `exports/<cell>/netCDF/*.nc` | ERDDAP NetCDF files (not included in the tarball) |

### NCEI package format

Each `exports/<cell>.tar.gz` contains, at the top level of the archive:

```
<cell>_FGDC_Metadata.xml
<cell>_littoralcell_inventory.geojson
README.md
csv/
    <cell>_littoralcell_inventory.csv
    <cell>_<transect>_transect_data_prj_epsg<code>.csv
    ...
```

The matching `<cell>.tar.gz.mnf` holds one line with no spaces:

```
<file_name>,<file_checksum_value>,<file_size_in_bytes>
NeskowinLC.tar.gz,b2e5cf078a4ee4a839d7705efce963d4,2952127
```

`generate_erddap_netcdfs.py` also accepts the old BagIt layout (`exports/<cell>/data/...`). The first time a cell is rebuilt, its leftover BagIt files are removed.

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---------|--------------------|
| `[Washington] Could not download URL list ... using existing ...` | Ecology hasn't published the CSV at that URL, or it couldn't be reached. This is not an error: the local `data/waecy_profiles_urls_ncei.csv` is used. |
| `No newly moved data found in this run. Skipping BagIt and NetCDF steps.` | Normal when there is no new data. Use `--force-bagit --force-netcdf` to rebuild anyway. |
| A cell is skipped with `no_new_data` after editing the catalog, metadata or template | Change detection only notices new `.mat` data. Re-run packaging with `--force` for that cell. |
| `Unknown littoral cell '...'` | The name must be a catalog key exactly (e.g. `NeskowinLC`, not `Neskowin`). |
| `No provider profile for '...'` | A catalog `provider` value has no entry in `provider_profiles.py`. Add one. |
| `[Errno 28] No space left on device` | The disk is full. Free space before re-running. Partial tarballs are never left in place, because they are written to `*.tmp` first. |
| Transect lon/lat in the wrong place (e.g. offshore) | The catalog `projection` doesn't match the CRS of the `.mat` coordinates. Fix it, then force a rebuild of the affected cells. |
| Cron job never runs | Check the absolute paths in the wrapper, that it is executable (`chmod +x`), and the cron service log (see [Monitor](#4-monitor)). |

---

## License / attribution

The data comes from DOGAMI (Oregon) and the Washington State Department of Ecology (Washington), and is published through NANOOS. See `LICENSE` for the code license.
