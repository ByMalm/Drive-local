# Wallpapers Drive

Keep a local wallpaper folder synchronized with a folder in Google Drive.

Files are uploaded with sequential names like `01-Wallpaper.png`,
`02-Wallpaper.jpg`, and so on. The numbering continues from the highest index
already present in the Drive folder. Before uploading, each file's content
(MD5) is checked against the Drive folder, so the same file is never uploaded
twice, even if it was renamed.

## Features

- **Initial sync** – uploads files that already exist in the local folder on startup.
- **Live watching** – waits for new files (created or moved/renamed into the folder) and uploads them automatically.
- **Sequential naming** – configurable template (default `{index:02d}-Wallpaper{suffix}`) continuing the Drive numbering.
- **Duplicate detection** – compares file content by MD5 checksum; duplicates are skipped.
- **Safe uploads** – waits until a file stops growing before uploading, uses resumable uploads and retries with exponential backoff.
- **Configurable** – defaults work out of the box; override via TOML config file, environment variables or CLI flags.
- **Tested core** – naming, config, state, stability checks, folder resolution and upload logic are covered by unit tests.

## Requirements

- Python 3.10 or newer
- A Google account with Google Drive
- A Google Cloud project with the **Google Drive API** enabled and an OAuth
  client ID of type **Desktop app**

## Installation

```bash
git clone <your-repository-url>
cd Wallpapers-drive

python3 -m venv .venv
source .venv/bin/activate        # fish: source .venv/bin/activate.fish
pip install -e .
```

For development (includes `pytest`):

```bash
pip install -e ".[dev]"
```

## Google Cloud setup

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and
   create or select a project.
2. Enable the **Google Drive API**.
3. Go to **APIs & Services → OAuth consent screen** and configure it
   (add your Google account as a test user if the app is in testing mode).
4. Go to **APIs & Services → Credentials → Create credentials → OAuth client ID**,
   choose **Desktop app**, and download the JSON file.
5. Save that file as `~/.config/wallpapers-drive/credentials.json`.

On the first run the app opens your browser to authorize access and stores the
token in `~/.config/wallpapers-drive/token.json` (permissions `0600`).
Subsequent runs refresh the token automatically.

> **Security:** `credentials.json`, `token.json` and `state.json` contain
> sensitive data. They live outside the repository and are listed in
> `.gitignore`. Never commit them.

## Usage

```bash
wallpapers-sync              # sync existing files, then watch for new ones
wallpapers-sync --once       # sync existing files and exit
wallpapers-sync --dry-run    # show what would be uploaded, upload nothing
wallpapers-sync --verbose    # debug logging
```

Useful options:

| Option | Description |
| --- | --- |
| `--config PATH` | Path to a TOML configuration file |
| `--local-dir PATH` | Local directory to scan and watch |
| `--folder-name NAME` | Destination Google Drive folder name |
| `--once` | Upload pending files and exit |
| `--dry-run` | Preview uploads without uploading (implies `--once`) |
| `--verbose` | Enable debug logging |
| `--version` | Show version and exit |

The package can also be run as a module: `python -m wallpapers_drive`.

## Configuration

All settings have sensible defaults. To customize them, copy
[`config.example.toml`](config.example.toml) to
`~/.config/wallpapers-drive/config.toml`, or create the same file anywhere and
pass it with `--config`.

Precedence (lowest to highest):

1. Built-in defaults
2. TOML configuration file
3. Environment variables prefixed with `WALLPAPERS_DRIVE_`
   (e.g. `WALLPAPERS_DRIVE_LOCAL_DIR`, `WALLPAPERS_DRIVE_MAX_RETRIES`,
   `WALLPAPERS_DRIVE_IGNORED_SUFFIXES=".part,.tmp"`)
4. Command-line flags

Key options (see `config.example.toml` for the full list):

| Option | Default | Description |
| --- | --- | --- |
| `local_dir` | `~/Pictures/Wallpapers` | Local directory to scan and watch |
| `drive_folder_name` | `wallpapers` | Drive folder to upload into (matched case-insensitively; created if missing) |
| `filename_template` | `{index:02d}-Wallpaper{suffix}` | Remote filename template (`{index}` and `{suffix}` placeholders) |
| `ignored_suffixes` | `.part`, `.crdownload`, `.tmp`, `.swp`, `.temp` | Suffixes (and hidden files) to ignore |
| `stable_checks` / `stable_interval` / `stable_timeout` | `2` / `1.0` / `120.0` | Stabilization detection before uploading |
| `max_retries` / `retry_backoff` | `3` / `2.0` | Upload retry policy |
| `credentials_file` | `~/.config/wallpapers-drive/credentials.json` | OAuth client secret |
| `token_file` | `~/.config/wallpapers-drive/token.json` | Saved OAuth token |
| `state_file` | `~/.local/state/wallpapers-drive/state.json` | Cached Drive folder ID |

Default paths follow the XDG base directory specification
(`XDG_CONFIG_HOME`, `XDG_STATE_HOME`).

## How naming works

- The app lists the files in the destination Drive folder and finds the highest
  index matching the filename template (`01-Wallpaper.png` → `1`).
- New files are named starting from that index + 1, zero-padded to two digits
  by default (`13-Wallpaper.png`, `14-Wallpaper.jpg`, ...).
- If a candidate name is already taken, the next free number is used.
- The original extension is kept (lowercased) and the MIME type is guessed
  from the local filename for the upload.

## Project structure

```text
.
├── pyproject.toml              # Package metadata, dependencies, entry point
├── config.example.toml         # Documented configuration example
├── README.md
├── .gitignore
├── src/wallpapers_drive/
│   ├── __init__.py
│   ├── __main__.py             # python -m wallpapers_drive
│   ├── cli.py                  # Argument parsing and entry point
│   ├── config.py               # Config dataclass + TOML/env/CLI loading
│   ├── auth.py                 # OAuth token loading, refresh, browser flow
│   ├── drive.py                # Drive API wrapper and folder resolution
│   ├── uploader.py             # Remote index, numbered uploads, dedupe, retries
│   ├── watcher.py              # Watchdog event handler and upload worker
│   ├── stability.py            # Wait until a file stops growing
│   ├── files.py                # MD5 hashing and file filtering
│   ├── naming.py               # Filename template formatting/parsing
│   ├── state.py                # Persistent folder ID store
│   ├── service.py              # SyncService orchestration
│   └── errors.py               # Application exceptions
└── tests/                      # Unit tests (pytest)
```

Design notes:

- Each module has a single responsibility; the Drive API surface is wrapped by
  `DriveClient`, and `SyncService` composes the pieces.
- `NamingScheme`, `RemoteIndex`, `DriveUploader`, `Config` and the stability
  check are independent and reusable in other scripts or tests.
- All external side effects (time/sleep, Drive API, filesystem watching) are
  injectable, which keeps the core logic deterministic and testable.

## Development

```bash
pip install -e ".[dev]"
pytest
```

## Troubleshooting

- **`Google OAuth client file not found`** – place the downloaded OAuth client
  JSON at `~/.config/wallpapers-drive/credentials.json`.
- **`Local directory does not exist`** – create the folder or pass
  `--local-dir` / set `local_dir`.
- **Files are not uploaded** – files still being written are skipped until
  their size is stable; hidden files and ignored suffixes are never uploaded.
- **The Drive folder is not visible** – the app needs the full
  `https://www.googleapis.com/auth/drive` scope to see folders created
  manually in the Drive web interface. If you change `scopes`, delete
  `~/.config/wallpapers-drive/token.json` and authorize again.
