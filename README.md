# Photo / video merge by year

`merge_media_by_year.py` copies **JPEG** photos and **video** files from one or more folder trees into a **single destination**, grouped by **calendar year** and split into **Photos** vs **Videos** subfolders. It is intended for cleaning up Google Drive / Takeout–style backups without deleting your originals.

---

## Requirements

- **Python 3** (3.10+ recommended)
- Dependencies ([requirements.txt](requirements.txt)):
  - **Pillow** — EXIF date for images
  - **tinytag** — fallback metadata for some videos

Install:

```powershell
cd path\to\photomerger
python -m pip install -r requirements.txt
```

On Linux, the GUI needs Tk (`python3-tk` on Debian/Ubuntu).

---

## Quick start

**GUI** (folder pickers):

```powershell
python merge_media_by_year.py
```

**Command line**:

```powershell
python merge_media_by_year.py --sources "D:\Backup\AlbumA" "D:\Backup\AlbumB" --dest "D:\MergedOutput"
```

Dry run (no copies; shows planned actions):

```powershell
python merge_media_by_year.py --sources "D:\Backup" --dest "D:\MergedOutput" --dry-run
```

Help:

```powershell
python merge_media_by_year.py --help
```

---

## Output layout

Under your chosen **destination** root:

```text
{Destination}\
  {Year}\
    Photos\     ← .jpg, .jpeg (case-insensitive)
    Videos\     ← .mp4, .mov by default (see below)
  Unknown\      ← rare; when year cannot be resolved
```

Files are **flattened**: everything for a year ends up directly under `Photos` or `Videos` (original subfolders are not recreated). Only the **file name** is kept at the destination; paths under the source are ignored.

---

## How the year is chosen

| Media | Order of preference |
|--------|---------------------|
| **Photos (JPEG)** | EXIF `DateTimeOriginal` → `DateTimeDigitized` → `DateTime` (including Exif IFD when present) → file **modification time** |
| **Videos** | ISO BMFF **mvhd / tkhd / mdhd** creation times (aligns with Windows Explorer **Media created** for typical MP4/MOV) → **TinyTag** → file **modification time** |

Timezone: EXIF and many container timestamps are interpreted as stored (often no timezone offset).

---

## Files included

- **Photos:** `.jpg`, `.jpeg` only (other formats such as HEIC/PNG are skipped unless you extend the script).
- **Videos:** `.mp4`, `.mov` by default. Add more with `--video-ext` (repeatable), e.g. `--video-ext webm`.

Use **`--no-videos`** to copy only JPEGs.

---

## Sources and recursion

- Each **source** is a **root folder**. The script walks **all nested subfolders** under that root.
- You can pass **multiple** sources. **Order matters** when two files map to the same destination path (same year + same `Photos`/`Videos` + same filename): **later** sources / later files **overwrite** earlier ones at the destination.

**Important:** Do not set the **destination** to a folder **inside** a source tree for the same run; you can accidentally treat already-merged files as new inputs. Prefer a separate output directory.

---

## Copies, overwrites, and safety

- **Sources are never deleted** — only **copied** (`shutil.copy2`).
- If the destination file already exists, it is **replaced** (overwrite). The audit log records `overwrite` / `dry_run_overwrite` with full source and destination paths so you can review collisions.

---

## Audit log

Each run can produce a detailed log of every operation.

### Default (no custom path)

If you do **not** set a log file (CLI: omit `--log-file`; GUI: leave the override field blank), a **new** file is created in the **destination** root:

```text
merge_media_audit_YYYYMMDD_HHMMSS_microseconds.csv
```

(or `.txt` if log format is **text**). Microseconds avoid collisions if two runs start in the same second.

### Custom path

- **CLI:** `--log-file "D:\path\my_audit.csv"`
- **GUI:** fill **Log file (optional override)**

Appends to that path if you reuse it (standard CSV/text columns).

### Formats

- **`csv`** (default): columns `action`, `source`, `destination`, `year`, `year_source`
- **`text`**: same columns, tab-separated

### Actions

| `action` | Meaning |
|----------|---------|
| `copy` | Copied to destination (destination did not exist) |
| `overwrite` | Destination existed; replaced |
| `dry_run_copy` | Would copy |
| `dry_run_overwrite` | Would replace existing destination |
| `error` | Copy failed (see console/GUI log for message) |

Filter **overwrite** / **dry_run_overwrite** in Excel or a spreadsheet to audit replacements.

---

## CLI reference

| Option | Description |
|--------|-------------|
| `--sources PATH [PATH ...]` | One or more source roots (recursive) |
| `--dest PATH` | Destination root (required in CLI mode) |
| `--dry-run` | Log actions only; no copies |
| `--no-videos` | JPEG only |
| `--video-ext EXT` | Extra video extension (repeatable) |
| `--sources-file FILE` | UTF-8 file: one source path per line (`#` comments allowed) |
| `--log-file PATH` | Override audit log path |
| `--log-format {csv,text}` | Audit file format (default: `csv`) |

With **no arguments**, the script opens the **GUI**.

---

## GUI

- **Add folder…** — each pick appends a source (order = overwrite priority).
- **Destination** — output root.
- **Log file** — leave blank for default timestamped log under destination; or set an override.
- **Log format** — CSV or Text (tab).
- **Include videos** / **Dry run** — same meaning as CLI.

Long merges run in a **background thread** so the window stays responsive.

---

## Incremental / repeated runs

The tool does **not** remember previous runs. Each execution only processes the **sources you select** for that run.

- Point **new** backup folders at the **same destination** to keep filling `Year/Photos` and `Year/Videos`.
- Re-running with the same sources and destination **overwrites** matching destination paths again.

---

## License / project

Private utility script in this repository; adjust as needed for your use case.
