# DOGAMI Shoreline Data Pipeline

Operational Python pipeline for DOGAMI/NANOOS shoreline transect processing:

1. Download latest `.mat` transect files from NANOOS WebDAV.
2. Build NCEI-style BagIt export packages and metadata artifacts.
3. Generate ERDDAP-ready NetCDF files.
4. Optionally orchestrate all steps in one run.

## Repository Contents

- `download_latest_beach_data.py`: WebDAV crawler/downloader and data sync into local `data/` folders.
- `generate_ncei_bagit_packages.py`: Converts `.mat` files to CSV/GeoJSON inventory, fills README template, copies FGDC XML, creates BagIt package state.
- `generate_erddap_netcdfs.py`: Converts BagIt-export CSV data into CF/ACDD/IOOS-compatible NetCDF outputs.
- `run_data_processing_pipeline.py`: End-to-end orchestrator with run gating and failure email support.
- `info_jsons/LittoralCell_Catalog.json`: Primary littoral cell/transect catalog used by all scripts.
- `bagit_README_template.md`: Template used when building per-cell README files in exports.
- `metadata/`: FGDC metadata XML files consumed by the BagIt script.
- `data/`: Raw/source transect `.mat` files and logs.
- `exports/`: Generated outputs (CSV, GeoJSON, README, NetCDF), usually not committed.

## Requirements

- Conda (Miniconda or Anaconda)
- Python 3.11 (managed via `environment.yml`)
- Network access to `https://coho.nanoos.org/dav/BeachProfile_data/`

## Setup

Create and activate the conda environment:

```bash
conda env create -f environment.yml
conda activate dogami-shoreline
```

Quick sanity check:

```bash
python download_latest_beach_data.py --help
python generate_ncei_bagit_packages.py --help
python generate_erddap_netcdfs.py --help
python run_data_processing_pipeline.py --help
```

## Typical Run Modes

### 1) Full pipeline (recommended)

```bash
python run_data_processing_pipeline.py --base-dir .
```

Useful flags:

```bash
python run_data_processing_pipeline.py --dry-run
python run_data_processing_pipeline.py --force-bagit --force-netcdf
python run_data_processing_pipeline.py --no-email-on-failure
```

### 2) Manual staged execution

Step A: Download/sync latest data

```bash
python download_latest_beach_data.py \
  --catalog-file info_jsons/LittoralCell_Catalog.json \
  --output-dir data/latest_beach_data \
  --existing-data-dir data
```

Step B: Build BagIt exports

```bash
python generate_ncei_bagit_packages.py --all --base-dir .
```

Step C: Build NetCDF outputs

```bash
python generate_erddap_netcdfs.py --all --base-dir .
```

## Configuration Notes

- Catalog path defaults are `info_jsons/LittoralCell_Catalog.json`.
- Pipeline failure email settings are loaded from `info_jsons/user_info.json`.
- Copy `info_jsons/user_info.example.json` to `info_jsons/user_info.json` and fill in your SMTP values.
- Keep credentials out of version control.

Expected `info_jsons/user_info.json` keys:

```json
{
  "email_login": "user@example.com",
  "email_passwd": "app-password-or-secret",
  "email_fromaddr": "sender@example.com",
  "email_toaddr": "recipient@example.com",
  "smtpserver": "smtp.example.com:587"
}
```

## Data and Output Layout

- Input data: `data/<cell>/*_ReducedData.mat`
- Download staging: `data/latest_beach_data/`
- Move log: `data/moved_data_log.csv`
- Package tracking: `data/package_tracking/bagit_package_tracking.json`
- Exports: `exports/<cell>/data/csv/*.csv`, `exports/<cell>/data/*.geojson`
- NetCDFs: `exports/<cell>/data/netCDF/*.nc`

## GitHub Packaging Guidance

The repository includes `.gitignore` tuned for generated artifacts and local secrets. Before first push, review whether you want to keep historical contents under `data/` and `exports/` or move large data to release assets / object storage.

Suggested first push workflow:

```bash
git init
git add .
git status
# optionally unstage large data if needed
git commit -m "Initial DOGAMI shoreline pipeline repository"
git branch -M main
git remote add origin <your-github-repo-url>
git push -u origin main
```

## Validation Checklist

- `python run_data_processing_pipeline.py --dry-run` completes successfully.
- `data/moved_data_log.csv` updates after downloader run.
- `exports/<cell>/` contains README, inventory, transect CSVs after BagIt run.
- `exports/<cell>/data/netCDF/` contains `.nc` files after NetCDF run.

## License / Attribution

Dataset and processing context: DOGAMI and NANOOS.
Add your preferred repository license (for code) before public release.
