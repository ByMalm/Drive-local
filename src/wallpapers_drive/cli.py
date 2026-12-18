"""Command-line interface for wallpapers-drive."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import load_config
from .errors import AuthenticationError, ConfigError, WallpapersDriveError
from .service import SyncService

logger = logging.getLogger("wallpapers_drive")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wallpapers-sync",
        description=(
            "Synchronize a local picture folder with a Google Drive folder, "
            "storing files as numbered names such as 01-Wallpaper.png."
        ),
    )
    parser.add_argument("--config", type=Path, help="Path to a TOML configuration file")
    parser.add_argument("--local-dir", type=Path, help="Local directory to watch")
    parser.add_argument(
        "--folder-name",
        dest="drive_folder_name",
        help="Destination folder name in Google Drive",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Upload pending files and exit without watching for new ones",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be uploaded without uploading anything (implies --once)",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(args.verbose)

    overrides: dict[str, object] = {}
    if args.local_dir is not None:
        overrides["local_dir"] = args.local_dir
    if args.drive_folder_name is not None:
        overrides["drive_folder_name"] = args.drive_folder_name

    try:
        config = load_config(config_file=args.config, overrides=overrides)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if not config.local_dir.is_dir():
        logger.error("Local directory does not exist: %s", config.local_dir)
        return 1

    try:
        service = SyncService.create(config)
        if args.dry_run:
            service.sync_existing_files(dry_run=True)
        elif args.once:
            service.sync_existing_files()
        else:
            service.sync_existing_files()
            service.watch()
    except AuthenticationError as exc:
        logger.error("Authentication error: %s", exc)
        return 1
    except KeyboardInterrupt:
        logger.info("Stopped.")
    except WallpapersDriveError as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
