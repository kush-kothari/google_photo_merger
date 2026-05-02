"""
Merge photos (JPEG) and videos from multiple source trees into:
  {destination}/{Year}/Photos|Videos/{filename}

Year: EXIF (images). Videos: ISO BMFF mvhd/tkhd/mdhd (Windows 'Media created'), else
TinyTag, else file modification time.

Sources are never deleted—only copied. Destination files with the same path are
replaced when copying (see audit log: copy / overwrite / dry_run_*).

CLI: pass --sources and --dest. Run with no arguments to open the GUI.

Audit log: by default each run creates a new file
``<destination>/merge_media_audit_YYYYMMDD_HHMMSS_microseconds.csv`` (or ``.txt`` if log format is text).
Use ``--log-file`` (CLI) or the log path field (GUI) to override.
"""

from __future__ import annotations

import argparse
import csv
import queue
import shutil
import sys
import threading
from collections.abc import Callable
from typing import Any
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image
from tinytag import TinyTag

PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg"})
DEFAULT_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov"})
def _default_audit_log_path(dest_root: Path, log_format: str) -> Path:
    """New file per run in destination root; extension follows log_format (csv or text)."""
    now = datetime.now()
    # Date, time, and microseconds so two runs in the same second get different files.
    ts = f"{now.strftime('%Y%m%d_%H%M%S')}_{now.microsecond:06d}"
    ext = ".txt" if log_format.lower().strip() == "text" else ".csv"
    return dest_root / f"merge_media_audit_{ts}{ext}"

_EXIF_DATETIME_ORIGINAL = 36867
_EXIF_DATETIME_DIGITIZED = 36868
_EXIF_DATETIME = 306


def _parse_exif_datetime(value: str) -> datetime | None:
    value = value.strip()
    if not value:
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value[:19], fmt)
        except ValueError:
            continue
    return None


def _year_from_image_exif(path: Path) -> int | None:
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return None
            for tag_id in (_EXIF_DATETIME_ORIGINAL, _EXIF_DATETIME_DIGITIZED, _EXIF_DATETIME):
                raw = exif.get(tag_id)
                if raw:
                    dt = _parse_exif_datetime(str(raw))
                    if dt:
                        return dt.year
            # Exif IFD (some cameras store DateTimeOriginal only here)
            try:
                ifd = exif.get_ifd(0x8769)
                if ifd:
                    for tag_id in (_EXIF_DATETIME_ORIGINAL, _EXIF_DATETIME_DIGITIZED):
                        raw = ifd.get(tag_id)
                        if raw:
                            dt = _parse_exif_datetime(str(raw))
                            if dt:
                                return dt.year
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
    except OSError:
        return None
    return None


# QuickTime / ISO BMFF: creation_time is seconds since this instant (UTC).
_QT_EPOCH_UTC = datetime(1904, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

# Boxes that contain nested ISO BMFF boxes (skip mdat etc. by size only).
_BMFF_CONTAINERS = frozenset(
    {
        b"moov",
        b"trak",
        b"edts",
        b"mdia",
        b"minf",
        b"stbl",
        b"moof",
        b"traf",
        b"meta",
        b"udta",
        b"dinf",
    }
)


def _qt_seconds_to_year(seconds: int) -> int | None:
    if seconds == 0:
        return None
    try:
        dt = _QT_EPOCH_UTC + timedelta(seconds=int(seconds))
        y = dt.year
        if 1970 <= y <= 2100:
            return y
    except OverflowError:
        pass
    return None


def _year_from_mvhd_tkhd_mdhd_payload(payload: bytes) -> int | None:
    """
    mvhd / tkhd / mdhd are FullBox + creation_time + modification_time
    (same layout at the start for version 0 or 1).
    """
    if len(payload) < 12:
        return None
    ver = payload[0]
    if ver == 0:
        ct = int.from_bytes(payload[4:8], "big")
        mt = int.from_bytes(payload[8:12], "big")
        for sec in (ct, mt):
            y = _qt_seconds_to_year(sec)
            if y is not None:
                return y
    elif ver == 1:
        if len(payload) < 20:
            return None
        ct = int.from_bytes(payload[4:12], "big")
        mt = int.from_bytes(payload[12:20], "big")
        for sec in (ct, mt):
            y = _qt_seconds_to_year(sec)
            if y is not None:
                return y
    return None


def _walk_bmff_for_media_created_year(f, start: int, end: int, depth: int) -> int | None:
    """Find mvhd / tkhd / mdhd and read QuickTime-style creation times."""
    if depth > 48 or start >= end:
        return None
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size = int.from_bytes(hdr[0:4], "big")
        typ = hdr[4:8]
        header_len = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = int.from_bytes(ext, "big")
            header_len = 16
        elif size == 0:
            size = end - pos
        if size < header_len:
            break
        box_end = pos + size
        if box_end > end:
            break
        data_start = pos + header_len

        if typ in _BMFF_CONTAINERS:
            y = _walk_bmff_for_media_created_year(f, data_start, box_end, depth + 1)
            if y is not None:
                return y
        elif typ in (b"mvhd", b"tkhd", b"mdhd"):
            span = min(256, box_end - data_start)
            if span >= 12:
                f.seek(data_start)
                payload = f.read(span)
                y = _year_from_mvhd_tkhd_mdhd_payload(payload)
                if y is not None:
                    return y

        pos = box_end
    return None


def _year_from_iso_bmff_media_created(path: Path) -> int | None:
    """
    MP4/MOV 'Media created' in Windows Explorer usually matches mvhd / tkhd / mdhd
    creation_time (seconds since 1904-01-01 UTC), not filesystem dates.
    """
    suf = path.suffix.lower()
    if suf not in {".mp4", ".mov", ".m4v", ".m4a"}:
        return None
    try:
        flen = path.stat().st_size
        if flen < 32:
            return None
        with path.open("rb") as f:
            return _walk_bmff_for_media_created_year(f, 0, flen, 0)
    except OSError:
        return None


def _year_from_video_tinytag(path: Path) -> int | None:
    try:
        tag = TinyTag.get(str(path))
        if tag.year is not None:
            y = int(tag.year)
            if 1900 <= y <= 2100:
                return y
    except Exception:
        pass
    return None


def _year_from_mtime(path: Path) -> int:
    return datetime.fromtimestamp(path.stat().st_mtime).year


def resolve_year_and_source(path: Path, media: str) -> tuple[int | None, str]:
    """Returns (year or None for Unknown folder, label for logging)."""
    if media == "photo":
        y = _year_from_image_exif(path)
        if y is not None:
            return y, "exif"
    else:
        # Prefer ISO BMFF headers (Explorer 'Media created'); then TinyTag; then mtime.
        y = _year_from_iso_bmff_media_created(path)
        if y is not None:
            return y, "media_created"
        y = _year_from_video_tinytag(path)
        if y is not None:
            return y, "metadata"
    try:
        return _year_from_mtime(path), "mtime"
    except OSError:
        return None, "none"


def _normalize_video_exts(items: list[str] | None) -> frozenset[str]:
    if not items:
        return DEFAULT_VIDEO_EXTENSIONS
    out: set[str] = set()
    for x in items:
        for part in x.replace(",", " ").split():
            p = part.strip().lower()
            if not p:
                continue
            if not p.startswith("."):
                p = "." + p
            out.add(p)
    return frozenset(out)


def iter_media_files(
    roots: list[Path],
    *,
    include_videos: bool,
    video_exts: frozenset[str],
) -> list[tuple[Path, str]]:
    """Walk each root recursively; return (path, 'photo'|'video') in stable order."""
    found: list[tuple[Path, str]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            suf = path.suffix.lower()
            if suf in PHOTO_EXTENSIONS:
                found.append((path, "photo"))
            elif include_videos and suf in video_exts:
                found.append((path, "video"))
    return found


def destination_subdir(media: str) -> str:
    return "Photos" if media == "photo" else "Videos"


def _path_under_any_root(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


class AuditLog:
    """Append UTF-8 audit rows (CSV or tab-separated text). Flushes after each row."""

    def __init__(self, path: Path, fmt: str) -> None:
        self.path = path
        self.fmt = fmt.lower().strip()
        self._fp = None
        self._csv_writer: Any = None

    def open(self) -> None:
        if self.fmt not in ("csv", "text"):
            raise ValueError(f"Unknown log format: {self.fmt!r} (use csv or text)")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not self.path.exists() or self.path.stat().st_size == 0
        self._fp = open(self.path, "a", encoding="utf-8", newline="")
        if self.fmt == "csv":
            self._csv_writer = csv.writer(self._fp)
            if write_header:
                self._csv_writer.writerow(
                    ["action", "source", "destination", "year", "year_source"]
                )
                self._fp.flush()
        else:
            if write_header:
                self._fp.write("action\tsource\tdestination\tyear\tyear_source\n")
                self._fp.flush()

    def write_row(
        self,
        action: str,
        source: str,
        destination: str,
        year: str,
        year_source: str,
    ) -> None:
        if self._fp is None:
            raise RuntimeError("AuditLog is not open")
        if self.fmt == "csv":
            assert self._csv_writer is not None
            self._csv_writer.writerow([action, source, destination, year, year_source])
        else:
            self._fp.write(f"{action}\t{source}\t{destination}\t{year}\t{year_source}\n")
        self._fp.flush()

    def close(self) -> None:
        if self._fp is not None:
            self._fp.close()
            self._fp = None
            self._csv_writer = None


def merge_media(
    sources: list[Path],
    destination: Path,
    *,
    dry_run: bool = False,
    include_videos: bool = True,
    video_exts: frozenset[str] | None = None,
    log: Callable[[str], None] = print,
    log_file: Path | str | None = None,
    log_format: str = "csv",
) -> dict[str, int]:
    ve = video_exts if video_exts is not None else DEFAULT_VIDEO_EXTENSIONS
    stats: dict[str, int] = {
        "processed": 0,
        "written": 0,
        "overwritten": 0,
        "errors": 0,
    }

    roots = [Path(p).resolve() for p in sources]
    dest_root = Path(destination).resolve()
    items = iter_media_files(roots, include_videos=include_videos, video_exts=ve)

    explicit_log = log_file is not None and str(log_file).strip() != ""
    lp = (
        Path(log_file).expanduser().resolve()
        if explicit_log
        else _default_audit_log_path(dest_root, log_format)
    )

    audit: AuditLog | None = None
    try:
        try:
            audit = AuditLog(lp, log_format)
            audit.open()
        except OSError as e:
            log(f"Cannot open audit log file {lp}: {e}")
            raise
        except ValueError as e:
            log(str(e))
            raise
        if not explicit_log:
            log(f"Audit log (default): {lp}")
        else:
            log(f"Audit log: {lp}")
        if _path_under_any_root(lp, roots):
            log(
                "WARNING: log file is inside a source folder; "
                "re-scans may append duplicate rows or pick up the log if it matches filters."
            )

        if not items:
            log("No matching JPEG or video files found under the given sources.")
            return stats

        for src, media in items:
            stats["processed"] += 1
            year, src_label = resolve_year_and_source(src, media)
            year_part = str(year) if year is not None else "Unknown"
            sub = destination_subdir(media)
            name = src.name
            dest_dir = dest_root / year_part / sub
            dest_file = dest_dir / name
            src_abs = str(Path(src).resolve())
            dest_abs = str(dest_file.resolve())

            try:
                existed = dest_file.is_file()
                msg = f"{src} -> {dest_file}"
                if existed:
                    msg += " [overwrite]"
                    stats["overwritten"] += 1
                if dry_run:
                    action = "dry_run_overwrite" if existed else "dry_run_copy"
                    log(f"[dry-run] {msg}  (year={year_part}, from={src_label})")
                    audit.write_row(action, src_abs, dest_abs, year_part, src_label)
                    continue

                dest_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest_file)
                stats["written"] += 1
                action = "overwrite" if existed else "copy"
                log(f"{msg}  (year={year_part}, from={src_label})")
                audit.write_row(action, src_abs, dest_abs, year_part, src_label)
            except OSError as e:
                stats["errors"] += 1
                log(f"ERROR {src}: {e}")
                audit.write_row("error", src_abs, dest_abs, year_part, src_label)

    finally:
        if audit is not None:
            audit.close()

    return stats


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Copy JPEGs and videos into Year/Photos or Year/Videos by date metadata. "
            "Source files are never deleted; only the destination is written. "
            "Audit log defaults to a new <dest>/merge_media_audit_* file per run "
            "(timestamp + microseconds); override with --log-file."
        )
    )
    p.add_argument(
        "--sources",
        nargs="+",
        metavar="PATH",
        help="One or more source folders (recursive).",
    )
    p.add_argument("--dest", metavar="PATH", help="Destination root folder.")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show actions without copying files.",
    )
    p.add_argument(
        "--no-videos",
        action="store_true",
        help="Only copy JPEG images; ignore video extensions.",
    )
    p.add_argument(
        "--video-ext",
        action="append",
        metavar="EXT",
        help="Extra video extension (e.g. mp4 or .mp4). Can repeat. Default: .mp4 .mov",
    )
    p.add_argument(
        "--sources-file",
        metavar="FILE",
        help="UTF-8 text file: one source folder path per line (# comments ok).",
    )
    p.add_argument(
        "--log-file",
        metavar="PATH",
        help=(
            "Audit log path (UTF-8). If omitted, creates a new <dest>/merge_media_audit_* file "
            "each run (timestamp + microseconds). Columns: action, source, destination, year, year_source."
        ),
    )
    p.add_argument(
        "--log-format",
        choices=["csv", "text"],
        default="csv",
        help="Audit log format (default: csv). text uses tab-separated columns like CSV.",
    )
    return p


def _load_sources_file(path: Path) -> list[str]:
    lines: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        lines.append(s)
    return lines


def main_cli(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    sources: list[str] = []
    if args.sources_file:
        sources.extend(_load_sources_file(Path(args.sources_file)))
    if args.sources:
        sources.extend(args.sources)
    if not sources:
        parser.error("Provide --sources and/or --sources-file with at least one path.")
    if not args.dest:
        parser.error("--dest is required for CLI mode.")

    video_exts = _normalize_video_exts(args.video_ext)
    include_videos = not args.no_videos
    log_path = Path(args.log_file) if args.log_file else None

    try:
        stats = merge_media(
            [Path(s) for s in sources],
            Path(args.dest),
            dry_run=args.dry_run,
            include_videos=include_videos,
            video_exts=video_exts,
            log=print,
            log_file=log_path,
            log_format=args.log_format,
        )
    except (OSError, ValueError):
        return 1

    print("\nSummary:", stats)
    return 0 if stats.get("errors", 0) == 0 else 1


def main_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext

    root = tk.Tk()
    root.title("Merge media by year")
    root.geometry("720x520")

    sources_list: list[str] = []

    frm = tk.Frame(root, padx=8, pady=8)
    frm.pack(fill=tk.BOTH, expand=True)

    tk.Label(frm, text="Source folders (order matters for overwrites):").pack(anchor=tk.W)
    lb_frame = tk.Frame(frm)
    lb_frame.pack(fill=tk.BOTH, expand=True)
    scrollbar = tk.Scrollbar(lb_frame)
    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
    listbox = tk.Listbox(lb_frame, height=8, yscrollcommand=scrollbar.set)
    listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scrollbar.config(command=listbox.yview)

    btn_row = tk.Frame(frm)
    btn_row.pack(fill=tk.X, pady=4)

    def add_source() -> None:
        d = filedialog.askdirectory(mustexist=True)
        if d:
            sources_list.append(d)
            listbox.insert(tk.END, d)

    def remove_source() -> None:
        for i in reversed(list(listbox.curselection())):
            listbox.delete(i)
            del sources_list[i]

    tk.Button(btn_row, text="Add folder…", command=add_source).pack(side=tk.LEFT, padx=(0, 4))
    tk.Button(btn_row, text="Remove selected", command=remove_source).pack(side=tk.LEFT)

    dest_var = tk.StringVar()

    dest_row = tk.Frame(frm)
    dest_row.pack(fill=tk.X, pady=8)
    tk.Label(dest_row, text="Destination:").pack(side=tk.LEFT)
    tk.Entry(dest_row, textvariable=dest_var, width=60).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)

    def browse_dest() -> None:
        d = filedialog.askdirectory(mustexist=False)
        if d:
            dest_var.set(d)

    tk.Button(dest_row, text="Browse…", command=browse_dest).pack(side=tk.LEFT)

    log_path_var = tk.StringVar()
    log_fmt_var = tk.StringVar(value="csv")

    log_row = tk.Frame(frm)
    log_row.pack(fill=tk.X, pady=(4, 0))
    tk.Label(log_row, text="Log file (optional override):").pack(side=tk.LEFT)
    tk.Entry(log_row, textvariable=log_path_var, width=52).pack(
        side=tk.LEFT, fill=tk.X, expand=True, padx=4
    )

    def browse_log() -> None:
        p = filedialog.asksaveasfilename(
            title="Audit log file",
            defaultextension=".csv",
            filetypes=[
                ("CSV", "*.csv"),
                ("Text", "*.txt"),
                ("All files", "*.*"),
            ],
        )
        if p:
            log_path_var.set(p)

    tk.Button(log_row, text="Browse…", command=browse_log).pack(side=tk.LEFT)

    fmt_row = tk.Frame(frm)
    fmt_row.pack(anchor=tk.W)
    tk.Label(fmt_row, text="Log format:").pack(side=tk.LEFT)
    tk.Radiobutton(fmt_row, text="CSV", variable=log_fmt_var, value="csv").pack(
        side=tk.LEFT, padx=(8, 0)
    )
    tk.Radiobutton(fmt_row, text="Text (tab)", variable=log_fmt_var, value="text").pack(
        side=tk.LEFT, padx=(8, 0)
    )

    tk.Label(
        frm,
        text=(
            "If the log path is blank, a new audit file is created each run in the destination root "
            "(merge_media_audit_<timestamp>_<microseconds>.csv or .txt per format below)."
        ),
        justify=tk.LEFT,
        wraplength=680,
    ).pack(anchor=tk.W, pady=(0, 2))

    include_videos_var = tk.BooleanVar(value=True)
    dry_run_var = tk.BooleanVar(value=False)
    opts = tk.Frame(frm)
    opts.pack(anchor=tk.W)
    tk.Checkbutton(
        opts, text="Include videos (.mp4, .mov)", variable=include_videos_var
    ).pack(anchor=tk.W)
    tk.Checkbutton(opts, text="Dry run (no copies)", variable=dry_run_var).pack(anchor=tk.W)

    log_widget = scrolledtext.ScrolledText(frm, height=14, state=tk.DISABLED, wrap=tk.WORD)
    log_widget.pack(fill=tk.BOTH, expand=True, pady=8)

    log_queue: queue.Queue[str | None] = queue.Queue()

    def append_log(line: str) -> None:
        log_widget.configure(state=tk.NORMAL)
        log_widget.insert(tk.END, line + "\n")
        log_widget.see(tk.END)
        log_widget.configure(state=tk.DISABLED)

    run_btn = tk.Button(frm, text="Run")

    def poll_log() -> None:
        try:
            while True:
                msg = log_queue.get_nowait()
                if msg is None:
                    run_btn.configure(state=tk.NORMAL)
                    return
                append_log(msg)
        except queue.Empty:
            pass
        root.after(100, poll_log)

    def thread_log(msg: str) -> None:
        log_queue.put(msg)

    def do_run() -> None:
        if not sources_list:
            messagebox.showwarning("Sources", "Add at least one source folder.")
            return
        dest = dest_var.get().strip()
        if not dest:
            messagebox.showwarning("Destination", "Choose a destination folder.")
            return
        run_btn.configure(state=tk.DISABLED)
        log_widget.configure(state=tk.NORMAL)
        log_widget.delete("1.0", tk.END)
        log_widget.configure(state=tk.DISABLED)

        def worker() -> None:
            try:
                lp = log_path_var.get().strip()
                stats = merge_media(
                    [Path(s) for s in sources_list],
                    Path(dest),
                    dry_run=dry_run_var.get(),
                    include_videos=include_videos_var.get(),
                    video_exts=DEFAULT_VIDEO_EXTENSIONS,
                    log=thread_log,
                    log_file=Path(lp) if lp else None,
                    log_format=log_fmt_var.get(),
                )
                thread_log("\nSummary: " + str(stats))
            except (OSError, ValueError) as e:
                thread_log(f"Cannot open audit log or invalid format: {e}")
            except Exception as e:
                thread_log(f"FATAL: {e}")
            finally:
                log_queue.put(None)

        threading.Thread(target=worker, daemon=True).start()
        root.after(100, poll_log)

    run_btn.configure(command=do_run)
    run_btn.pack(anchor=tk.W, pady=4)

    root.mainloop()


def main() -> int:
    if len(sys.argv) <= 1:
        main_gui()
        return 0
    return main_cli()


if __name__ == "__main__":
    raise SystemExit(main())
