#!/usr/bin/env python3
"""Run end-to-end DOGAMI data processing.

Workflow:
  1. Run download_latest_beach_data.py to fetch new .mat files from the WebDAV
     server and sync them into the data/ directory.
  2. Inspect moved_data_log.csv to see whether any files were moved into data/
     during this run.  If none were moved (and --force-bagit is not set), the
     pipeline exits early to save time.
  3. Snapshot the BagIt package-tracking file, then run
     generate_ncei_bagit_packages.py to rebuild any stale packages.
  4. Compare the tracking file before and after to identify which littoral cells
     were newly packaged, then run generate_erddap_netcdfs.py for only those cells.

This script is designed for periodic execution (for example, via Windows Task
Scheduler or a cron job).  When a step fails and --email-on-failure is set, a
diagnostic email is sent to the configured recipient before the exception is
re-raised so the calling environment still sees a non-zero exit code.

Usage examples:
    # Normal run (all defaults):
    python run_data_processing_pipeline.py

    # Force all steps even if no new remote data is found:
    python run_data_processing_pipeline.py --force-bagit --force-netcdf

    # Dry run (no files written or packages updated):
    python run_data_processing_pipeline.py --dry-run

    # Use a non-default base directory:
    python run_data_processing_pipeline.py --base-dir /mnt/data/DOGAMI
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def parse_utc_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime.

    Handles strings ending in 'Z' (which Python < 3.11 does not accept natively)
    by substituting the '+00:00' form before calling fromisoformat().

    Args:
        value: ISO-8601 string (e.g. '2024-07-15T12:34:56Z' or
               '2024-07-15T12:34:56+00:00').  None or empty string returns None.

    Returns:
        Timezone-aware UTC datetime, or None if the value is absent/unparseable.
    """
    if not value:
        return None

    # Replace the 'Z' UTC suffix with the explicit +00:00 offset recognised by
    # datetime.fromisoformat() in all Python 3.7+ versions.
    normalized = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def run_command(command: list[str], cwd: Path) -> None:
    """Run a subprocess command and raise RuntimeError on non-zero exit.

    Output from the child process (stdout/stderr) is inherited so it appears
    directly in the terminal or log file of the calling process.

    Args:
        command: Tokenised command list as passed to subprocess.run().
        cwd:     Working directory for the subprocess.

    Raises:
        RuntimeError: When the subprocess exits with a non-zero return code.
    """
    print(f"Running: {' '.join(command)}")
    completed = subprocess.run(command, cwd=str(cwd), check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {completed.returncode}: {' '.join(command)}")


def normalize_folder_to_catalog_key(folder_name: str, catalog: dict[str, Any]) -> str:
    """Normalize an on-disk folder name to a catalog key.

    Tries exact match, then adding/removing the 'LC' suffix to handle
    differences between catalog keys and folder naming.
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
    """Extract the littoral cell folder name from a move-log destination path.

    Uses two strategies:
      1. Look for a 'data' segment in the path and return the directory
         immediately following it (e.g. 'data/Bayocean/Bay1_ReducedData.mat'
         -> 'Bayocean').
      2. If no 'data' segment exists, return the second-to-last path component
         (the immediate parent directory of the file).

    Args:
        destination_path: Windows or POSIX-style path string from the move log.
        catalog: Optional catalog dict used to normalize on-disk folder names
                 to catalog keys.

    Returns:
        Folder name of the littoral cell, or None when the path is empty or
        has fewer than two components.
    """
    # Normalise to forward slashes so the logic works on both Windows and POSIX.
    normalized = destination_path.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return None

    folder_name = None

    # Strategy 1: explicit 'data' ancestor segment.
    if "data" in parts:
        data_idx = parts.index("data")
        if data_idx + 1 < len(parts):
            folder_name = parts[data_idx + 1]

    # Strategy 2: generic parent-directory fallback.
    if folder_name is None and len(parts) >= 2:
        folder_name = parts[-2]

    if folder_name is None:
        return None

    if catalog:
        return normalize_folder_to_catalog_key(folder_name, catalog)
    return folder_name


def read_tracking(tracking_file: Path) -> dict[str, Any]:
    """Load the BagIt package-tracking JSON from disk.

    The tracking file records the last-packaged timestamp for each littoral cell.
    Returns an empty dict when the file does not yet exist (first run).
    """
    if not tracking_file.exists():
        return {}

    with tracking_file.open("r", encoding="utf-8") as ftrack:
        return json.load(ftrack)


def moved_cells_since(
    moved_log_file: Path,
    run_start_utc: datetime,
    catalog: dict[str, Any] | None = None,
) -> set[str]:
    """Return the set of littoral cells that had files moved into them during this run.

    Reads moved_data_log.csv and collects the cell name from every row whose
    status is 'moved' and whose timestamp_utc is at or after run_start_utc.
    Rows written by previous pipeline runs (older timestamps) are ignored.

    If a catalog is provided, extracted folder names are normalized to catalog keys,
    handling 'LC' suffix inconsistencies.

    Args:
        moved_log_file:  Path to the move log CSV.
        run_start_utc:   Timestamp recorded at the start of main(); used to
                          filter out events from prior runs.
        catalog:         Optional catalog dict for normalizing cell names to catalog keys.

    Returns:
        Set of catalog keys (or folder names) (e.g. {'ClatsopP', 'NeskowinLC'}).
        Empty when no new files were moved.
    """
    cells: set[str] = set()
    if not moved_log_file.exists():
        return cells

    with moved_log_file.open("r", encoding="utf-8", newline="") as flog:
        reader = csv.DictReader(flog)
        for row in reader:
            if row.get("status") != "moved":
                continue  # 'unchanged' and other statuses are not relevant

            moved_ts = parse_utc_timestamp(row.get("timestamp_utc"))
            if moved_ts is None or moved_ts < run_start_utc:
                continue  # event predates this pipeline run; skip it

            cell = extract_littoral_cell_from_destination(
                row.get("destination_path", ""),
                catalog=catalog,
            )
            if cell:
                cells.add(cell)

    return cells


def packaged_cells_from_tracking_diff(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Identify cells whose last_packaged_utc timestamp changed during this run.

    Compares two snapshots (before and after running the BagIt script) of the
    package-tracking JSON.  Any cell whose timestamp appeared or changed is
    considered newly packaged.

    Args:
        before: Tracking dict read before the BagIt script ran.
        after:  Tracking dict read after the BagIt script ran.

    Returns:
        Sorted list of cell names that were newly packaged.
    """
    packaged: list[str] = []
    for cell, after_state in after.items():
        after_ts = (after_state or {}).get("last_packaged_utc")
        before_ts = (before.get(cell) or {}).get("last_packaged_utc")
        if after_ts and after_ts != before_ts:
            # This cell's timestamp advanced — it was packaged during this run.
            packaged.append(cell)

    packaged.sort()
    return packaged

def send_emailreport(msgtxt, subj, fromaddr=None, toaddr=None,
                     login=None, passwd=None, smtpserver=None, htmlflag=False):
    """Send an email report via SMTP with STARTTLS authentication.

    Used by send_failure_email() to notify the data manager when the pipeline
    fails.  All address/credential parameters are optional so that a single
    missing field causes a graceful no-op with a printed warning rather than
    an exception.

    Args:
        msgtxt:     Body of the email (plain text or HTML).
        subj:       Subject line.
        fromaddr:   Sender email address.
        toaddr:     Recipient email address.
        login:      SMTP account username.
        passwd:     SMTP account password.
        smtpserver: Hostname or 'host:port' string for the SMTP server.
                    When a port is embedded (e.g. 'smtp.example.com:587') it is
                    parsed out; otherwise the SMTP default port is used.
        htmlflag:   When True the message body is sent as text/html.
    """
    import smtplib
    from email.message import EmailMessage

    if (fromaddr is None) or (toaddr is None) or (login is None) or (passwd is None) or (smtpserver is None):
        print('Not enough email parameters provided - email not sent.')
        return

    # Build the RFC 2822 message object.
    msg = EmailMessage()
    msg['Subject'] = subj
    msg['From'] = fromaddr
    msg['To'] = toaddr
    if htmlflag:
        msg.set_content(msgtxt, subtype='html')
    else:
        msg.set_content(msgtxt)

    # Connect to the SMTP server, supporting optional 'host:port' notation.
    if isinstance(smtpserver, str) and ":" in smtpserver:
        host, port_str = smtpserver.rsplit(":", 1)
        server = smtplib.SMTP(host, int(port_str))
    else:
        server = smtplib.SMTP(smtpserver)

    # Upgrade the connection to TLS and authenticate.
    server.ehlo()
    server.starttls()
    server.ehlo()  # re-identify after STARTTLS upgrade
    server.login(login, passwd)

    server.send_message(msg)
    server.quit()


def load_email_user_info(user_info_file: Path, toaddr: str = 'setht1@uw.edu') -> dict[str, str]:
    """Load and normalise SMTP credentials from a JSON file.

    Expected JSON structure::

        {
            "email_login":   "user@example.com",
            "email_passwd":  "secret",
            "email_fromaddr": "sender@example.com",
            "email_toaddr": "recipient@example.com",  // optional; defaults to fromaddr
            "smtpserver":   "smtp.example.com:587"
        }

    All values are coerced to strings.  email_toaddr falls back to email_fromaddr
    when absent.  Returns an empty dict when the file does not exist, which causes
    send_failure_email() to skip sending.
    """
    if not user_info_file.exists():
        return {}

    with user_info_file.open("r", encoding="utf-8") as finfo:
        raw = json.load(finfo)

    return {
        "email_login":    str(raw.get("email_login", "")),
        "email_passwd":   str(raw.get("email_passwd", "")),
        "email_fromaddr": str(raw.get("email_fromaddr", "")),
        # Recipient defaults to sender when email_toaddr is absent.
        "email_toaddr":   toaddr if toaddr else str(raw.get("email_toaddr", raw.get("email_fromaddr", ""))),
        "smtpserver":     str(raw.get("smtpserver", "")),
    }


def send_failure_email(
    base_dir: Path,
    args: argparse.Namespace,
    err: Exception,
    toaddr: str = "setht1@uw.edu",
) -> None:
    """Send a failure notification email if --email-on-failure is enabled.

    Builds a plain-text message containing the failure timestamp, base directory,
    CLI arguments, error message, and full traceback, then delegates to
    send_emailreport() for delivery.  Any error during delivery is caught and
    printed rather than allowed to propagate, so the original exception is always
    re-raised by the caller.

    Args:
        base_dir: Resolved project root directory.
        args:     Parsed CLI arguments (provides email_on_failure, user_info_file).
        err:      The exception that caused the pipeline to fail.
        toaddr:   Recipient email address for failure notifications.  Defaults to
                  'setht1@uw.edu'; overridden by --failure-toaddr on the command line.
    """
    if not args.email_on_failure:
        return  # feature disabled; skip silently

    user_info_path = (base_dir / args.user_info_file).resolve()
    user_info = load_email_user_info(user_info_path, toaddr=toaddr)

    if not user_info:
        print(f"Email notification skipped: user info file not found: {user_info_path}")
        return

    subject = "DOGAMI pipeline failure"
    msg = (
        f"The DOGAMI processing pipeline failed at {datetime.now(timezone.utc).isoformat()}\n\n"
        f"Base directory: {base_dir}\n"
        f"Command args: {sys.argv[1:]}\n"
        f"Error: {err}\n\n"
        "Traceback:\n"
        f"{traceback.format_exc()}"
    )

    try:
        send_emailreport(
            msgtxt=msg,
            subj=subject,
            fromaddr=user_info.get("email_fromaddr"),
            toaddr=user_info.get("email_toaddr"),
            login=user_info.get("email_login"),
            passwd=user_info.get("email_passwd"),
            smtpserver=user_info.get("smtpserver"),
            htmlflag=False,
        )
        print("Failure email notification sent.")
    except Exception as email_exc:
        print(f"Failure email notification failed: {email_exc}")


def send_bagit_update_email(
    base_dir: Path,
    args: argparse.Namespace,
    packaged_cells: list[str],
    toaddr: str = "setht1@uw.edu",
) -> None:
    """Send a notification email when BagIt packages were updated in this run.

    The email is sent only when --email-on-bagit-update is enabled and at least
    one littoral cell package was updated.

    Args:
        base_dir:       Resolved project root directory.
        args:           Parsed CLI arguments.
        packaged_cells: List of cells whose package timestamps advanced.
        toaddr:         Recipient email address for update notifications.
    """
    if not args.email_on_bagit_update:
        return
    if not packaged_cells:
        return

    user_info_path = (base_dir / args.user_info_file).resolve()
    user_info = load_email_user_info(user_info_path, toaddr=toaddr)

    if not user_info:
        print(f"BagIt update email skipped: user info file not found: {user_info_path}")
        return

    selected_scope = "all" if args.all_cells else (args.littoral_cell if args.littoral_cell else "all")
    subject = "DOGAMI BagIt packages updated"
    msg = (
        f"BagIt package update completed at {datetime.now(timezone.utc).isoformat()}\n\n"
        f"Base directory: {base_dir}\n"
        f"Selected scope: {selected_scope}\n"
        f"Updated package count: {len(packaged_cells)}\n"
        f"Updated littoral cells: {', '.join(packaged_cells)}\n"
    )

    try:
        send_emailreport(
            msgtxt=msg,
            subj=subject,
            fromaddr=user_info.get("email_fromaddr"),
            toaddr=user_info.get("email_toaddr"),
            login=user_info.get("email_login"),
            passwd=user_info.get("email_passwd"),
            smtpserver=user_info.get("smtpserver"),
            htmlflag=False,
        )
        print("BagIt update email notification sent.")
    except Exception as email_exc:
        # Notification failures should not fail the pipeline run.
        print(f"BagIt update email notification failed: {email_exc}")



def parse_args() -> argparse.Namespace:
    """Parse command-line arguments for the pipeline runner.

    Key arguments:
      --base-dir:           Root project directory (default '.').
      --download-script:    Path to the downloader script relative to base-dir.
      --bagit-script:       Path to the BagIt generator script relative to base-dir.
      --netcdf-script:      Path to the NetCDF generator script relative to base-dir.
      --moved-data-log:     CSV log of moved files written by the downloader.
      --tracking-dir/file:  Location of the BagIt package-tracking JSON.
    --littoral-cell:      Process only one specified littoral cell.
    --all-cells:          Process all littoral cells (default behavior).
      --user-info-file:     JSON file with SMTP credentials for failure emails.
      --email-on-failure:   Enable failure email notification (default True).
      --no-email-on-failure: Disable failure email notification.
      --failure-toaddr:     Recipient address for failure emails (default 'setht1@uw.edu').
    --email-on-bagit-update: Send email when BagIt packages are updated.
    --no-email-on-bagit-update: Disable BagIt update emails.
    --bagit-update-toaddr: Recipient address for BagIt update emails.
      --force-bagit:        Run BagIt even when no new moved data is found.
    --force-netcdf:       Run NetCDF generation for the selected scope (all or one cell).
      --dry-run:            Pass --dry-run through to all sub-scripts.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-dir", default=".", help="Project base directory.")

    parser.add_argument(
        "--download-script",
        default="download_latest_beach_data.py",
        help="Downloader script path relative to base-dir.",
    )
    parser.add_argument(
        "--bagit-script",
        default="generate_ncei_bagit_packages.py",
        help="BagIt generation script path relative to base-dir.",
    )
    parser.add_argument(
        "--netcdf-script",
        default="generate_erddap_netcdfs.py",
        help="NetCDF generation script path relative to base-dir.",
    )

    parser.add_argument("--catalog-file", default="info_jsons/LittoralCell_Catalog.json")
    parser.add_argument("--output-dir", default="data/latest_beach_data")
    parser.add_argument("--existing-data-dir", default="data")
    parser.add_argument("--moved-data-log", default="data/moved_data_log.csv")
    parser.add_argument("--tracking-dir", default="data/package_tracking")
    parser.add_argument("--tracking-file", default="bagit_package_tracking.json")
    parser.add_argument("--exports-dir", default="exports")
    parser.add_argument(
        "--littoral-cell",
        default=None,
        help=(
            "Process only this littoral cell key (e.g. NeskowinLC). "
            "If omitted, all cells are processed."
        ),
    )
    parser.add_argument(
        "--all-cells",
        action="store_true",
        help="Explicitly process all littoral cells (default when --littoral-cell is omitted).",
    )
    parser.add_argument(
        "--user-info-file",
        default="info_jsons/user_info.json",
        help="JSON file containing SMTP credentials and sender/recipient addresses.",
    )
    parser.add_argument(
        "--email-on-failure",
        action="store_true",
        default=True,
        help="Send an email report if pipeline execution fails.",
    )
    parser.add_argument(
        "--no-email-on-failure",
        action="store_false",
        dest="email_on_failure",
        help="Disable failure email notifications.",
    )
    parser.add_argument(
        "--failure-toaddr",
        default="setht1@uw.edu",
        help="Recipient email address for failure notifications (default: setht1@uw.edu).",
    )
    parser.add_argument(
        "--email-on-bagit-update",
        action="store_true",
        default=False,
        help="Send an email report when BagIt packages are updated.",
    )
    parser.add_argument(
        "--no-email-on-bagit-update",
        action="store_false",
        dest="email_on_bagit_update",
        help="Disable BagIt update email notifications.",
    )
    parser.add_argument(
        "--bagit-update-toaddr",
        default="setht1@uw.edu",
        help="Recipient email address for BagIt update notifications.",
    )

    parser.add_argument(
        "--force-bagit",
        action="store_true",
        help="Run BagIt generation even if downloader moved no files in this run.",
    )
    parser.add_argument(
        "--force-netcdf",
        action="store_true",
        help=(
            "Run NetCDF generation for the selected scope (all cells by default, "
            "or only --littoral-cell when provided) regardless of what was packaged."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass dry-run mode to the processing scripts.",
    )
    return parser.parse_args()


def main() -> int:
    """Orchestrate the full DOGAMI data processing pipeline.

    Runs the four pipeline stages in sequence::

        download  ->  (gate: any moved data?)  ->  bagit  ->  netcdf

    Gating logic:
      - After the downloader runs, if no files appeared in moved_data_log.csv
        for this run's timestamp window, the BagIt and NetCDF steps are skipped
        (unless --force-bagit is supplied).
      - After BagIt runs, only cells with updated last_packaged_utc timestamps
        are passed to the NetCDF step (unless --force-netcdf is supplied).

    Returns:
        0 on success; non-zero when a subprocess raises RuntimeError.
    """
    args = parse_args()
    base_dir = Path(args.base_dir).resolve()

    download_script = base_dir / args.download_script
    bagit_script = base_dir / args.bagit_script
    netcdf_script = base_dir / args.netcdf_script

    moved_data_log = (base_dir / args.moved_data_log).resolve()
    tracking_file = (base_dir / args.tracking_dir / args.tracking_file).resolve()

    # Record the wall-clock time just before the downloader runs.  This timestamp
    # is used to filter the move log so only events from *this* run are counted.
    run_start_utc = datetime.now(timezone.utc)

    # Load catalog for cell name normalization (gracefully handles missing file).
    catalog_for_norm = None
    try:
        catalog_path = (base_dir / args.catalog_file).resolve()
        with catalog_path.open("r", encoding="utf-8") as fcat:
            catalog_for_norm = json.load(fcat)
    except (FileNotFoundError, json.JSONDecodeError):
        pass  # Graceful degradation: use raw folder names if catalog unavailable

    selected_cell = None if args.all_cells else args.littoral_cell
    if selected_cell and catalog_for_norm and selected_cell not in catalog_for_norm:
        available = ", ".join(sorted(catalog_for_norm.keys()))
        raise ValueError(
            f"Unknown littoral cell '{selected_cell}'. Available values: {available}"
        )

    download_cmd = [
        sys.executable,
        str(download_script),
        "--output-dir",
        args.output_dir,
        "--existing-data-dir",
        args.existing_data_dir,
        "--catalog-file",
        args.catalog_file,
        "--move-log-file",
        args.moved_data_log,
    ]
    if selected_cell:
        download_cmd.extend(["--littoral-cell", selected_cell])
    if args.dry_run:
        download_cmd.append("--dry-run")
    run_command(download_cmd, cwd=base_dir)

    moved_cells = moved_cells_since(moved_data_log, run_start_utc, catalog=catalog_for_norm)
    print(f"Moved-data cells in this run: {', '.join(sorted(moved_cells)) if moved_cells else 'none'}")

    # If a specific cell was requested, only consider move events for that cell.
    if selected_cell:
        moved_cells = {selected_cell} if selected_cell in moved_cells else set()
        print(
            f"Moved-data status for selected cell {selected_cell}: "
            f"{'moved' if moved_cells else 'none'}"
        )

    # Gate: skip expensive BagIt and NetCDF steps when nothing was downloaded
    # unless the caller explicitly requested them with --force-bagit.
    if not moved_cells and not args.force_bagit:
        print("No newly moved data found in this run. Skipping BagIt and NetCDF steps.")
        return 0

    # Snapshot the tracking file *before* BagIt runs so we can diff it afterward.
    tracking_before = read_tracking(tracking_file)

    bagit_cmd = [
        sys.executable,
        str(bagit_script),
        "--base-dir",
        str(base_dir),
        "--catalog-file",
        args.catalog_file,
        "--tracking-dir",
        args.tracking_dir,
        "--tracking-file",
        args.tracking_file,
        "--moved-data-log",
        args.moved_data_log,
    ]
    if selected_cell:
        bagit_cmd.extend(["--littoral-cell", selected_cell])
    else:
        bagit_cmd.append("--all")
    if args.dry_run:
        bagit_cmd.append("--dry-run")
    if args.force_bagit:
        bagit_cmd.append("--force")
    run_command(bagit_cmd, cwd=base_dir)

    # Read the updated tracking file and compare with the pre-BagIt snapshot.
    tracking_after = read_tracking(tracking_file)
    packaged_cells = packaged_cells_from_tracking_diff(tracking_before, tracking_after)
    print(f"Packaged cells in this run: {', '.join(packaged_cells) if packaged_cells else 'none'}")
    send_bagit_update_email(
        base_dir,
        args,
        packaged_cells,
        toaddr=args.bagit_update_toaddr,
    )

    if args.force_netcdf:
        netcdf_cmd = [
            sys.executable,
            str(netcdf_script),
            "--base-dir",
            str(base_dir),
            "--catalog-file",
            args.catalog_file,
            "--exports-dir",
            args.exports_dir,
        ]
        if selected_cell:
            netcdf_cmd.extend(["--littoral-cell", selected_cell])
        else:
            netcdf_cmd.append("--all")
        if args.dry_run:
            netcdf_cmd.append("--dry-run")
        run_command(netcdf_cmd, cwd=base_dir)
        return 0

    # Gate: skip NetCDF generation when BagIt produced no updated packages.
    if not packaged_cells:
        print("No cells were newly packaged in this run. Skipping NetCDF generation.")
        return 0

    # Build a cell-specific NetCDF command (avoids regenerating unchanged cells).
    netcdf_cmd = [
        sys.executable,
        str(netcdf_script),
        "--base-dir",
        str(base_dir),
        "--catalog-file",
        args.catalog_file,
        "--exports-dir",
        args.exports_dir,
    ]
    for cell in packaged_cells:
        netcdf_cmd.extend(["--littoral-cell", cell])
    if args.dry_run:
        netcdf_cmd.append("--dry-run")
    run_command(netcdf_cmd, cwd=base_dir)

    return 0


if __name__ == "__main__":
    # Top-level exception handler: send an email notification when the pipeline
    # fails, then re-raise so the process exits with a non-zero code.  This
    # ensures Task Scheduler / cron can detect failures while still delivering
    # a diagnostic email to the data manager.
    try:
        raise SystemExit(main())
    except Exception as exc:
        cli_args = parse_args()
        base_path = Path(cli_args.base_dir).resolve()
        send_failure_email(base_path, cli_args, exc, toaddr=cli_args.failure_toaddr)
        raise
