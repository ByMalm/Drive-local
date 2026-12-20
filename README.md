# Wallpapers Drive

Keep a local wallpaper folder synchronized with a folder in Google Drive.

Files are uploaded with sequential names like `01-Wallpaper.png`,
`02-Wallpaper.jpg`, and so on. The numbering continues from the highest index
already present in the Drive folder. Before uploading, each file's content
(MD5) is checked against the Drive folder, so the same file is never uploaded
twice, even if it was renamed.

## Features

- **Desktop GUI (tray + window)** – `wallpapers-tray` opens a PySide6 window with
  the local sync tree, a pending-operations panel and a system tray icon.
- **Full Google Drive monitoring (metadata only)** – at startup, on reconnect,
  when opening the window and periodically while running, the app scans the
  entire Google Drive (all folders, files and Google Docs/Sheets/Slides) and
  keeps the metadata in SQLite. The **Google Drive** tab lets you browse every
  folder and file, filter by name/type and open items in the browser without
  downloading anything to disk. The cached snapshot remains available offline
  with its last-sync timestamp.
- **Multi-selection and context menu** – both trees support multi-selection
  (Ctrl/Shift-click). Right-clicking any file or folder opens a file-manager
  context menu with **New folder**, **New file/document**, **Move to...**,
  **Cut**, **Copy**, **Paste**, **Rename** and **Delete** as appropriate;
  right-clicking empty space offers **New folder**, **New file/document** and
  **Paste**. New files/folders and renames work offline and are replayed when
  connectivity returns.
- **Drag and drop** – drag one or more selected files/folders onto a folder in
  the main view to move them without dialogs; the drop target is highlighted
  while hovering. You can also drop on empty space to move to the root, or use
  the always-visible **Places** sidebar for cross-section transfers.
- **Offline-first queue** – every local change (new folder, new/edited file,
  rename, move, delete) is stored in a persistent SQLite queue. Drive-wide
  **create folder**, **create file** and **rename** actions from the Google
  Drive tab are queued too, applied optimistically to the cached snapshot and
  replayed automatically as soon as connectivity returns. Cross-section moves
  and copies (local → Drive and Drive → local) also work offline: the source
  metadata, source/destination paths and move/copy intent are saved in the
  queue, and the real upload/download and source removal only happen when the
  connection returns. If Google Drive is unreachable, operations stay queued
  instead of failing.
- **Manual online mode** – uncheck **Online mode** in the toolbar (or toggle it
  from the tray menu) to work fully offline: no network requests are made, the
  cached Drive snapshot remains browsable and local changes keep queueing. Enable
  it again to replay everything that was queued.
- **Bidirectional mapping** – local folders and files are mirrored in the
  configured Drive folder; local deletes move the matching Drive items to the
  Drive trash.
- **Initial sync** – uploads files that already exist in the local folder on startup.
- **Live watching** – waits for new files (created or moved/renamed into the folder) and uploads them automatically.
- **Sequential naming** – configurable template (default `{index:02d}-Wallpaper{suffix}`) continuing the Drive numbering (CLI workflow).
- **Duplicate detection** – compares file content by MD5 checksum; duplicates are skipped.
- **Safe uploads** – waits until a file stops growing before uploading, uses resumable uploads and retries with exponential backoff.
- **Configurable** – defaults work out of the box; override via TOML config file, environment variables or CLI flags.
- **Tested core** – naming, config, state, stability checks, folder resolution, drive mapping, offline queue and GUI smoke tests are covered by pytest.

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

> **Security:** `credentials.json`, `token.json`, `state.json` and `sync.db`
> contain sensitive data. They live outside the repository and are listed in
> `.gitignore`. Never commit them.

## Usage

### Graphical app (tray + window)

```bash
wallpapers-tray
```

Use **Select folder...** to choose the local folder to mirror. The tree shows
the local folder; use the toolbar buttons to create folders (created locally and
in Google Drive), create files, rename, move and delete items. Both trees allow
**multi-selection** (Ctrl/Shift-click): **Delete**, **Move** and drag-and-drop
act on every selected item, while **Rename** applies only when exactly one item
is selected. The right panel lists pending operations (offline queue), and the
status bar shows connectivity and pending count. Uncheck **Online mode** in the
top bar (or toggle it from the tray menu) to pause all network activity and sync
work while still queueing local changes; check it again to sync automatically.
The choice is saved between runs. Closing the window keeps the app in the
system tray; choose **Quit** from the tray menu to exit.

In Local sync, clicking **Move to...** on selected files or folders sends them
directly to the root of Google Drive (**My Drive**) with a single click, without
destination dialogs. Previously synced items are updated/moved in Drive instead
of being duplicated. The local copy is always kept and its sync mapping is
updated so no duplicate is uploaded.

Both main trees support **drag and drop** the way a file manager does: select
one or more files/folders and drag them onto a folder to move them directly,
with no destination dialog or path list. The folder under the cursor is
highlighted while dragging. Dropping on empty space moves the items to the root
of that tree (the local sync folder or My Drive). Dragging a local item onto a
Drive folder sends it to Drive (recursively for folders, keeping the local
copy), and dragging Drive items onto a local folder downloads/copies them
(recursively; Google Docs/Sheets/Slides/Drawings are exported to Office/PNG
formats). While dragging, hovering over the **Local sync** or **Google Drive**
tab switches to that section so you can drop directly on any folder in either
direction (local → Drive and Drive → local). Dropping directly on a tab or on
the always-visible **Places** sidebar (**Local sync** / **Google Drive**) sends
the dragged items to that section's root. Hovering over **Local sync** or
**Google Drive** in Places while dragging unfolds **only its main (direct
child) folders** right inside Places; nested subfolders stay hidden so the
list remains compact. You can then drop onto one of those main folders to use
it as the exact destination in either direction, without opening the section.

Right-click a selected file or folder in either tab for a standard context menu:
**New folder**, **New file**, **Move to...**, **Cut**, **Copy**, **Paste** (on
folders or empty space), **Rename** (only with a single item selected) and
**Delete**. **Move to...**
moves the selection to the destination root in one click without listing folder
paths (Drive root for local items; My Drive root for Drive items). For any
other folder destination, drag the selection onto that folder. Cut/Copy uses an
internal clipboard that works within a section and across sections: pasting a
cut local item into Google Drive moves it out of the local folder, pasting a cut
Drive item into a local folder downloads and trashes the Drive copy, and
copying between local and Drive keeps the original. Local copy operations create
unique names such as `photo (2).png`; Drive folder copies are recursive.

The **Google Drive** tab shows the latest cached inventory of the whole Drive
(folders, files, Google Docs/Sheets/Slides, sizes, modification dates). Files are
only listed by metadata and are never downloaded. Double-clicking an item opens
it in the browser via its Drive link. If there is no internet, the last saved
snapshot is shown with its timestamp and refreshed automatically when the
connection returns.

The Google Drive tab also has its own **New folder / New file / Rename / Delete /
Move to...** toolbar and matching right-click actions. Creating empty
files/folders and renaming work offline: changes are shown immediately in the
cached Drive tree, added to the pending queue and sent to Google Drive when the
connection returns (temporary IDs are replaced with the real Drive IDs in both
the cache and any later queued operations). **Delete** and **Move to...**
operate directly on Google Drive through the API and still require a
connection. Cross-section transfers (local ↔ Drive) also queue offline with
their stored source and destination metadata and replay automatically once
online. **Move to...** never opens a folder-path list, and dragging onto a
folder picks that folder as the destination.

### Command line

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
| `database_file` | `~/.local/state/wallpapers-drive/sync.db` | Offline operation queue and Drive item mappings (GUI) |
| `connectivity_host` / `connectivity_port` | `drive.googleapis.com` / `443` | Endpoint probed to detect online/offline transitions |
| `connectivity_timeout` / `connectivity_interval` | `1.0` / `1.5` | Probe timeout and polling interval in seconds |
| `max_operation_attempts` | `5` | Attempts before dropping an operation with a permanent error |
| `drive_monitor_interval` | `30.0` | Seconds between incremental full-Drive metadata refreshes while running |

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
│   ├── drive.py                # Drive API wrapper (list/create/move/trash/upload)
│   ├── database.py             # SQLite offline queue and Drive item mappings
│   ├── connectivity.py         # Online/offline connectivity monitor
│   ├── drive_monitor.py        # Full Drive metadata inventory + changes cache
│   ├── drive_actions.py        # Direct remote CRUD and recursive transfers
│   ├── drive_queue.py          # Persistent offline queue for Drive actions and transfers
│   ├── clipboard.py            # Cut/copy clipboard state for the GUI
│   ├── dnd.py                  # Drag-and-drop trees, places sidebar and MIME payloads
│   ├── sync_engine.py          # Offline-first sync engine (watcher + queue worker)
│   ├── gui.py                  # PySide6 tray icon + main window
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
  `DriveClient`, `SyncService` composes the numbered-upload CLI workflow, and
  `SyncEngine` drives the offline-first GUI mirror using `SyncDatabase` and
  `ConnectivityMonitor`.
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
