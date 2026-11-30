#!/usr/bin/env python3
"""p6_tool.py — Roland P-6 guided backup and restore utility.

Serializes the P-6's 11 USB storage startup modes into an interactive
terminal session. Runs on macOS, Linux, and Windows. No GUI required.

Usage:
    python p6_tool.py backup                              # prompts for folder + name
    python p6_tool.py restore --name <name> [--dir DIR]
    python p6_tool.py list [--dir DIR]
    python p6_tool.py diagnostic
    python p6_tool.py midi-status

Default backup folder:  ~/Music/P6  (macOS)   ~/p6_backups  (Linux + Windows)
Each backup contains:
    patterns/       — Export patterns mode (Hold PLAY)
    BANK_A…BANK_H/  — per-bank export modes (Hold A … Hold SAMPLING+D)
    manifest.json   — step completion record
    <name>.7z       — compressed archive created alongside the folder
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime
from typing import Optional

from rich.console import Console
from rich.table import Table
from rich.text import Text
from rich import box

# Windows: redirected output may fall back to a legacy codepage; the UI uses
# characters (✓, em dashes) that such codepages cannot encode.
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

console = Console()

# ── P-6 volume label candidates ───────────────────────────────────
P6_LABELS = {"P-6", "AIRAP6", "ROLANDP6", "P6"}

# Mount roots to scan (macOS + Linux)
SCAN_ROOTS = ["/Volumes", "/media", "/run/media", "/mnt"]

MOUNT_TIMEOUT_S = 180  # P-6 can take 1-2 min to boot into each storage mode
POLL_INTERVAL_S = 1.0

# ── Backup steps: (step_key, label, instruction) ─────────────────
BACKUP_STEPS = [
    ("patterns", "Export patterns",    "Hold [bold]PLAY[/bold] and power on"),
    ("BANK_A",   "Export Bank A",      "Hold [bold]A[/bold] and power on"),
    ("BANK_B",   "Export Bank B",      "Hold [bold]B[/bold] and power on"),
    ("BANK_C",   "Export Bank C",      "Hold [bold]C[/bold] and power on"),
    ("BANK_D",   "Export Bank D",      "Hold [bold]D[/bold] and power on"),
    ("BANK_E",   "Export Bank E",      "Hold [bold]SAMPLING + A[/bold] and power on"),
    ("BANK_F",   "Export Bank F",      "Hold [bold]SAMPLING + B[/bold] and power on"),
    ("BANK_G",   "Export Bank G",      "Hold [bold]SAMPLING + C[/bold] and power on"),
    ("BANK_H",   "Export Bank H",      "Hold [bold]SAMPLING + D[/bold] and power on"),
]

# ── Restore steps: (step_key, label, instruction, src_dirs, dst_root) ──
# src_dirs: subdirs of the backup to read from (BANK_* for samples, patterns for patterns)
# dst_root: folder name to create on the P-6 mount
RESTORE_STEPS = [
    ("samples_AD", "Load samples (Banks A-D)", "Hold [bold]SAMPLING[/bold] and power on",
     ["BANK_A", "BANK_B", "BANK_C", "BANK_D"], "IMPORT"),
    ("samples_EH", "Load samples (Banks E-H)", "Hold [bold]SAMPLING[/bold] and power on",
     ["BANK_E", "BANK_F", "BANK_G", "BANK_H"], "IMPORT"),
    ("patterns",   "Load patterns",            "Hold [bold]REC[/bold] and power on",
     ["patterns"], "RESTORE"),
]


# ── Mount detection ───────────────────────────────────────────────

def _is_p6_volume(path: str, label: str) -> bool:
    """Return True if this directory looks like a P-6 USB volume."""
    if label.upper() in P6_LABELS:
        return True
    # Fallback: presence of known P-6 directories
    for marker in ("EXPORT", "BACKUP", "IMPORT", "RESTORE"):
        if os.path.isdir(os.path.join(path, marker)):
            return True
    return False


def _windows_volume_label(root: str) -> Optional[str]:
    """Return the volume label for a Windows drive root, or None if unreadable."""
    import ctypes

    label = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root), label, len(label),
        None, None, None, None, 0,
    )
    return label.value if ok else None


def _scan_windows_volumes() -> list[tuple[str, str]]:
    """Return (drive_root, label) for candidate P-6 drives on Windows.

    Removable drives are checked by label and by the P-6 marker folders;
    fixed drives only by label, so an unrelated C:\\EXPORT folder cannot
    be mistaken for the device.
    """
    import ctypes

    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    found = []
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(ord('A') + i)}:\\"
        drive_type = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        # DRIVE_REMOVABLE=2, DRIVE_FIXED=3; skip network, CD-ROM, unknown.
        if drive_type not in (2, 3):
            continue
        label = _windows_volume_label(root)
        if label is None:
            continue  # empty card reader / unreadable media
        if drive_type == 2:
            if _is_p6_volume(root, label):
                found.append((root, label))
        elif label.upper() in P6_LABELS:
            found.append((root, label))
    return found


def _print_windows_drives() -> None:
    """Print all visible drive letters, types, and labels."""
    import ctypes

    names = {0: "unknown", 1: "no root", 2: "removable", 3: "fixed",
             4: "network", 5: "cdrom", 6: "ramdisk"}
    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    console.print("[dim]Visible drives:[/dim]")
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(ord('A') + i)}:\\"
        drive_type = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        label = _windows_volume_label(root) if drive_type in (2, 3, 6) else None
        kind = names.get(drive_type, str(drive_type))
        console.print(f"  {root}  {kind:<10} {label or ''}")


def _scan_volumes() -> list[tuple[str, str]]:
    """Return list of (mount_point, label) for all candidate P-6 volumes."""
    if platform.system() == "Windows":
        return _scan_windows_volumes()

    found = []
    seen: set[str] = set()

    # On macOS, /Volumes contains direct subdirs per volume
    # On Linux, /media/<user>/<label> or /run/media/<user>/<label>
    for root in SCAN_ROOTS:
        if not os.path.isdir(root):
            continue
        try:
            for entry in os.listdir(root):
                candidate = os.path.join(root, entry)
                if candidate in seen or not os.path.isdir(candidate):
                    continue
                seen.add(candidate)
                if _is_p6_volume(candidate, entry):
                    found.append((candidate, entry))
                else:
                    # One level deeper (Linux: /media/<user>/<label>)
                    try:
                        for sub in os.listdir(candidate):
                            sub_path = os.path.join(candidate, sub)
                            if sub_path in seen or not os.path.isdir(sub_path):
                                continue
                            seen.add(sub_path)
                            if _is_p6_volume(sub_path, sub):
                                found.append((sub_path, sub))
                    except PermissionError:
                        pass
        except PermissionError:
            pass
    return found


def _wait_for_mount(timeout_s: int = MOUNT_TIMEOUT_S) -> Optional[str]:
    """Poll until a P-6 volume appears; return its mount point or None."""
    deadline = time.monotonic() + timeout_s
    with console.status("[cyan]Waiting for P-6 to mount…[/cyan]") as status:
        while time.monotonic() < deadline:
            volumes = _scan_volumes()
            if volumes:
                mount_point, label = volumes[0]
                status.stop()
                console.print(
                    Text.from_markup("[green]✓[/green] Detected: ")
                    + Text(mount_point, style="bold")
                    + Text(f" (label: {label})")
                )
                return mount_point
            time.sleep(POLL_INTERVAL_S)
    return None


def _sync() -> None:
    """Flush the page cache where the OS exposes it (no-op on Windows)."""
    sync = getattr(os, "sync", None)
    if sync is None:
        return
    try:
        sync()
    except OSError:
        pass


def _eject(mount_point: str, write_back: bool = False) -> None:
    """Flush writes and eject the volume where the OS supports it.

    write_back=True means the host wrote to the P-6 volume (restore), where
    releasing it matters. Backup volumes are read-only, and on Windows a
    power-off releases them, so no eject is attempted there.
    """
    _sync()
    system = platform.system()

    if system == "Darwin":
        try:
            subprocess.run(["diskutil", "eject", mount_point],
                           check=False, capture_output=True)
        except OSError:
            pass
        # Wait for the volume to disappear before asking for a power-off
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and os.path.exists(mount_point):
            time.sleep(0.3)
        console.print("[dim]Ejected.[/dim]")
    elif system == "Windows":
        if write_back:
            # Windows has no reliable non-admin eject for this device; files
            # are fsynced, so Explorer's "Eject" is the manual equivalent.
            console.print("[dim]Writes flushed. Eject the drive in Explorer "
                          "before pressing KYBD.[/dim]")
    else:
        # Linux mount points can linger after power-off; writes are flushed.
        console.print("[dim]Writes flushed.[/dim]")


# ── Copy helpers ──────────────────────────────────────────────────

def _copy_file(src: str, dst: str, flush: bool = False) -> None:
    """Copy a single file; flush=True forces it to disk before returning."""
    if platform.system() != "Windows" or not flush:
        shutil.copy2(src, dst)
        return
    # Windows writes back to the P-6: fsync each file so an immediate
    # power-off cannot lose data, without admin rights for a volume flush.
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        shutil.copyfileobj(fsrc, fdst)
        fdst.flush()
        os.fsync(fdst.fileno())
    shutil.copystat(src, dst)


def _copy_dir(src: str, dst: str) -> int:
    """Copy all files from src tree to dst, returning file count."""
    count = 0
    os.makedirs(dst, exist_ok=True)
    for dirpath, _, filenames in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        dst_dir = os.path.join(dst, rel)
        os.makedirs(dst_dir, exist_ok=True)
        for fname in filenames:
            _copy_file(os.path.join(dirpath, fname), os.path.join(dst_dir, fname))
            count += 1
    return count


def _dir_size_mb(path: str) -> float:
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return total / (1024 * 1024)


# ── Location + compression helpers ──────────────────────────────────────────

CONFIG_DIRNAME = "p6_tool"
CONFIG_FILENAME = "config.json"


def _config_dir() -> str:
    """Return the per-user config directory for this OS."""
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif system == "Darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, CONFIG_DIRNAME)


def _config_path() -> str:
    return os.path.join(_config_dir(), CONFIG_FILENAME)


def _load_config() -> dict:
    """Read the config file; return {} if it is missing or unreadable."""
    try:
        with open(_config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_config(patch: dict) -> None:
    """Merge patch into the config file; never fail the current run."""
    data = _load_config()
    data.update(patch)
    path = _config_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


def _platform_backup_dir() -> str:
    """Return the built-in default backup folder for this OS."""
    if platform.system() == "Darwin":
        return os.path.expanduser("~/Music/P6")
    return os.path.expanduser("~/p6_backups")


def _default_backup_dir() -> str:
    """Return the remembered backup folder, or the platform default."""
    saved = _load_config().get("backup_dir")
    if isinstance(saved, str) and saved.strip():
        return os.path.expanduser(saved)
    return _platform_backup_dir()


def _prompt_backup_location() -> tuple[str, str]:
    """Interactively ask for backup folder and archive name."""
    default_dir = _default_backup_dir()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    default_name = f"P6_BACKUP_{ts}"

    console.print("\n[bold]Backup location[/bold]")
    dir_input = input(f"  Folder [{default_dir}]: ").strip()
    base_dir = os.path.expanduser(dir_input) if dir_input else default_dir

    name_input = input(f"  Archive name [{default_name}]: ").strip()
    archive_name = name_input if name_input else default_name
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in archive_name).strip("_") or "P6_BACKUP"

    console.print()
    return base_dir, safe_name


def _compress_to_7z(src_dir: str, archive_path: str) -> bool:
    """Compress src_dir into a .7z archive alongside the source folder."""
    try:
        import py7zr
    except ImportError:
        console.print("[yellow]py7zr not installed — skipping compression.[/yellow]")
        console.print("  Install with: pip install py7zr")
        return False
    with console.status(f"[cyan]Compressing to {os.path.basename(archive_path)}…[/cyan]"):
        try:
            with py7zr.SevenZipFile(archive_path, "w") as z:
                z.writeall(src_dir, arcname=os.path.basename(src_dir))
        except Exception as exc:
            console.print(f"[red]Compression failed:[/red] {exc}")
            console.print("  The uncompressed backup folder is intact.")
            return False
    size_mb = os.path.getsize(archive_path) / (1024 * 1024)
    console.print(f"[green]✓[/green] Archive: [bold]{archive_path}[/bold] ({size_mb:.1f} MB)")
    return True


# ── Backup command ────────────────────────────────────────────────

def cmd_backup() -> None:
    console.rule("[bold]P-6 Full Backup[/bold]")

    base_dir, archive_name = _prompt_backup_location()
    try:
        os.makedirs(base_dir, exist_ok=True)
    except OSError as exc:
        console.print(f"[red]Cannot create backup folder:[/red] {base_dir}")
        console.print(f"  {exc}")
        console.print("Connect the drive or choose another folder, then run again.")
        sys.exit(1)
    _save_config({"backup_dir": os.path.abspath(base_dir)})
    dest = os.path.join(base_dir, archive_name)
    os.makedirs(dest, exist_ok=True)
    console.print(f"Working folder: [dim]{dest}[/dim]\n")

    manifest: dict[str, dict] = {}
    total_steps = len(BACKUP_STEPS)
    pos = 0

    while pos < total_steps:
        idx = pos + 1
        step_key, label, instruction = BACKUP_STEPS[pos]
        pos += 1

        console.rule(f"Step {idx}/{total_steps}: [bold]{label}[/bold]")
        if idx == 1:
            console.print(f"  Power [bold]OFF[/bold] the P-6, then {instruction}")
        else:
            console.print(f"  {instruction}")
        console.print()

        while True:
            mount_point = _wait_for_mount()
            if mount_point is None:
                console.print("[red]Timed out.[/red] ", end="")
                retry = input("Retry? [y/n] ").strip().lower()
                if retry != "y":
                    console.print(f"[yellow]Skipping {label}.[/yellow]")
                    manifest[step_key] = {"skipped": True}
                    break
                continue

            # Determine source folder on the device
            step_dst = os.path.join(dest, step_key)
            if step_key == "patterns":
                src_folder = os.path.join(mount_point, "BACKUP")
            else:
                bank_letter = step_key[-1]  # "A" from "BANK_A"
                src_folder = os.path.join(mount_point, "EXPORT", f"BANK_{bank_letter}")

            if not os.path.isdir(src_folder):
                console.print(
                    f"[yellow]Wrong mode: {os.path.relpath(src_folder, mount_point)} "
                    f"is not on {mount_point}.[/yellow]")
                _eject(mount_point)
                console.print(f"  Power OFF the P-6, then {instruction}, and reconnect.")
                input("Press Enter to look for the volume again… ")
                continue

            with console.status(f"[cyan]Copying {label}…[/cyan]"):
                count = _copy_dir(src_folder, step_dst)
            size_mb = _dir_size_mb(step_dst)
            console.print(f"[green]✓[/green] Copied {count} files ({size_mb:.1f} MB) → {step_key}/")

            manifest[step_key] = {
                "files": count,
                "size_mb": round(size_mb, 2),
                "timestamp": datetime.now().isoformat(),
            }

            _eject(mount_point)
            break

        # Between steps: let the user skip unused banks or finish early.
        if pos < total_steps:
            console.print()
            while pos < total_steps:
                next_key, next_label, _ = BACKUP_STEPS[pos]
                answer = input(
                    f"Power OFF the P-6. Enter = {next_label}, "
                    "s = skip it, done = finish now: "
                ).strip().lower()
                if answer in ("s", "skip"):
                    console.print(f"[yellow]Skipping {next_label}.[/yellow]")
                    manifest[next_key] = {"skipped": True}
                    pos += 1
                    continue
                if answer in ("done", "q", "quit", "finish"):
                    for rest_key, rest_label, _ in BACKUP_STEPS[pos:]:
                        console.print(f"[yellow]Skipping {rest_label}.[/yellow]")
                        manifest[rest_key] = {"skipped": True}
                    pos = total_steps
                break

    # Write manifest
    ts_final = datetime.now().strftime("%Y%m%d_%H%M%S")
    with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"name": archive_name, "timestamp": ts_final, "steps": manifest}, f, indent=2)

    completed = sum(1 for v in manifest.values() if not v.get("skipped"))
    total_mb = _dir_size_mb(dest)
    console.rule()
    console.print(f"\n[bold green]Backup finished![/bold green]  {completed}/{total_steps} steps, {total_mb:.1f} MB raw\n")

    # Compress to 7z (folder is kept alongside for restore convenience)
    archive_path = os.path.join(base_dir, f"{archive_name}.7z")
    _compress_to_7z(dest, archive_path)
    console.print()


# ── Restore command ───────────────────────────────────────────────

def _find_backup(name: str, backup_dir: str = "") -> Optional[str]:
    """Find a backup directory by name or prefix."""
    search_dir = backup_dir or _default_backup_dir()
    if not os.path.isdir(search_dir):
        return None
    matches = []
    for entry in os.listdir(search_dir):
        path = os.path.join(search_dir, entry)
        if not os.path.isdir(path):
            continue
        manifest_path = os.path.join(path, "manifest.json")
        if os.path.exists(manifest_path):
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    meta = json.load(f)
                if meta.get("name") == name:
                    matches.append(path)
                    continue
            except Exception:
                pass
        if entry == name or entry.startswith(name + "_"):
            matches.append(path)
    if not matches:
        return None
    return sorted(matches)[-1]


def _dir_has_files(path: str) -> bool:
    """Return True if the directory exists and contains at least one file."""
    for _, _, files in os.walk(path):
        if files:
            return True
    return False


def _restore_samples(mount_point: str, backup_path: str, banks: str = "ABCDEFGH") -> int:
    """Write specified bank backups into IMPORT/BANK_X/PAD_N/ on the mounted P-6."""
    import_root = os.path.join(mount_point, "IMPORT")
    count = 0
    for bank_letter in banks:
        bank_src = os.path.join(backup_path, f"BANK_{bank_letter}")
        if not os.path.isdir(bank_src):
            continue
        bank_dst = os.path.join(import_root, f"BANK_{bank_letter}")
        # bank_src structure: PAD_1/P6_X-N.WAV + .PRM
        for pad_dir in sorted(os.listdir(bank_src)):
            pad_src = os.path.join(bank_src, pad_dir)
            if not os.path.isdir(pad_src):
                continue
            pad_dst = os.path.join(bank_dst, pad_dir)
            os.makedirs(pad_dst, exist_ok=True)
            for fname in os.listdir(pad_src):
                _copy_file(os.path.join(pad_src, fname),
                           os.path.join(pad_dst, fname), flush=True)
                count += 1
    return count


def _restore_patterns(mount_point: str, backup_path: str) -> int:
    """Write pattern files back to RESTORE/ on the mounted P-6."""
    patterns_src = os.path.join(backup_path, "patterns")
    if not os.path.isdir(patterns_src):
        return 0
    # Patterns must be imported from RESTORE on the device, not BACKUP
    patterns_dst = os.path.join(mount_point, "RESTORE")
    os.makedirs(patterns_dst, exist_ok=True)
    count = 0
    for fname in os.listdir(patterns_src):
        _copy_file(os.path.join(patterns_src, fname),
                   os.path.join(patterns_dst, fname), flush=True)
        count += 1
    return count


def _parse_bank_selection(answer: str, available: list[str]) -> str:
    """Parse a bank selection.

    Returns the selected letters, "" to skip the step, "DONE" to finish,
    or "INVALID" for an unparsable/unknown selection.
    """
    answer = answer.strip().lower()
    if answer in ("done", "q", "quit", "finish"):
        return "DONE"
    if answer in ("s", "skip", "none", "-", "0"):
        return ""
    if answer in ("", "all", "*"):
        return "".join(available)
    letters = [c.upper() for c in answer if c.isalpha()]
    if not letters or any(c not in available for c in letters):
        return "INVALID"
    return "".join(dict.fromkeys(letters))


def cmd_restore(name: str, backup_dir: str = "") -> None:
    backup_path = _find_backup(name, backup_dir)
    if backup_path is None:
        search_dir = backup_dir or _default_backup_dir()
        console.print(f"[red]No backup found for '{name}' in {search_dir}.[/red]")
        console.print("Run `list` (or `list --dir PATH`) to see available backups.")
        sys.exit(1)

    console.rule(f"[bold]P-6 Restore — {name}[/bold]")
    console.print(f"Restoring from: [dim]{backup_path}[/dim]\n")

    steps = [
        ("samples_AD", "Load samples (Banks A-D)", "Hold [bold]SAMPLING[/bold] and power on", "samples", "ABCD"),
        ("samples_EH", "Load samples (Banks E-H)", "Hold [bold]SAMPLING[/bold] and power on", "samples", "EFGH"),
        ("patterns",   "Load patterns",            "Hold [bold]REC[/bold] and power on",      "patterns", ""),
    ]

    stop = False
    wrote_any = False
    for idx, (step_key, label, instruction, kind, group) in enumerate(steps, 1):
        if stop:
            break

        selected = ""
        if kind == "samples":
            available = [b for b in group
                         if _dir_has_files(os.path.join(backup_path, f"BANK_{b}"))]
            if not available:
                console.print(f"[yellow]Skipping {label}: no data in this backup.[/yellow]")
                continue
            console.print(f"[bold]{label}[/bold] — backup has: "
                          + ", ".join(f"BANK_{b}" for b in available))
            while True:
                answer = console.input(
                    "Banks to restore (Enter = all, letters e.g. AB, "
                    "s = skip, done = finish): "
                )
                selected = _parse_bank_selection(answer, available)
                if selected != "INVALID":
                    break
                console.print(f"[yellow]Use letters from {''.join(available)}, s, or done.[/yellow]")
            if selected == "DONE":
                stop = True
                break
            if not selected:
                console.print(f"[yellow]Skipping {label}.[/yellow]")
                continue
        else:
            if not _dir_has_files(os.path.join(backup_path, "patterns")):
                console.print(f"[yellow]Skipping {label}: no data in this backup.[/yellow]")
                continue
            console.print(f"[bold]{label}[/bold] — backup has: patterns")
            action = ""
            while True:
                answer = console.input(
                    "Restore patterns? Enter = yes, s = skip, done = finish: "
                ).strip().lower()
                if answer in ("", "y", "yes"):
                    action = "yes"
                    break
                if answer in ("s", "skip"):
                    action = "skip"
                    break
                if answer in ("done", "q", "quit", "finish"):
                    action = "done"
                    break
                console.print("[yellow]Enter, s, or done.[/yellow]")
            if action == "done":
                stop = True
                break
            if action == "skip":
                console.print(f"[yellow]Skipping {label}.[/yellow]")
                continue

        console.rule(f"Step {idx}/{len(steps)}: [bold]{label}[/bold]")
        console.print(f"  1. Power [bold]OFF[/bold] the P-6")
        console.print(f"  2. {instruction}")
        console.print()

        while True:
            mount_point = _wait_for_mount()
            if mount_point is None:
                retry = console.input("[red]Timed out.[/red] Retry? [y/n] ").strip().lower()
                if retry != "y":
                    console.print(f"[yellow]Skipping {label}.[/yellow]")
                    break
                continue

            expected_root = "IMPORT" if kind == "samples" else "RESTORE"
            if not os.path.isdir(os.path.join(mount_point, expected_root)):
                console.print(
                    f"[yellow]Wrong mode: {expected_root}\\ is not on "
                    f"{mount_point}.[/yellow]")
                _eject(mount_point)
                console.print(f"  Power OFF the P-6, then {instruction}, and reconnect.")
                console.input("Press Enter to look for the volume again… ")
                continue

            with console.status(f"[cyan]Writing {label}…[/cyan]"):
                if kind == "samples":
                    count = _restore_samples(mount_point, backup_path, selected)
                else:
                    count = _restore_patterns(mount_point, backup_path)

            if kind == "samples":
                console.print(f"[green]✓[/green] Wrote {count} files (banks {selected})")
            else:
                console.print(f"[green]✓[/green] Wrote {count} files")
            wrote_any = wrote_any or count > 0
            _eject(mount_point, write_back=True)

            console.print("\n[bold yellow]Action required on the P-6:[/bold yellow]")
            console.print("  1. Press the [bold]KYBD[/bold] button to import the data into internal memory.")
            console.print("  2. Wait for the step buttons to light up and the display to show [bold]donE[/bold].")

            if idx < len(steps):
                console.print()
                console.input("[dim]Power OFF the P-6, then press Enter for next step…[/dim]")
            break

    console.rule()
    if stop:
        console.print("\n[bold yellow]Restore stopped early.[/bold yellow]  Power on the P-6 normally.\n")
    elif not wrote_any:
        console.print("\n[bold yellow]Nothing was restored.[/bold yellow]\n")
    else:
        console.print("\n[bold green]Restore complete![/bold green]  Power on the P-6 normally.\n")


# ── List command ──────────────────────────────────────────────────

def cmd_list(backup_dir: str = "") -> None:
    search_dir = backup_dir or _default_backup_dir()
    if not os.path.isdir(search_dir):
        console.print(f"[dim]No backups found in {search_dir}[/dim]")
        return

    table = Table(title=f"P-6 Backups — {search_dir}", box=box.SIMPLE_HEAVY)
    table.add_column("Name", style="bold")
    table.add_column("Date", style="dim")
    table.add_column("Steps", justify="center")
    table.add_column("Size", justify="right")
    table.add_column(".7z", justify="center")
    table.add_column("Folder", style="dim")

    step_keys = [s[0] for s in BACKUP_STEPS]

    for entry in sorted(os.listdir(search_dir), reverse=True):
        path = os.path.join(search_dir, entry)
        if not os.path.isdir(path):
            continue
        manifest_path = os.path.join(path, "manifest.json")
        name = entry
        date_str = ""
        completed = 0
        if os.path.exists(manifest_path):
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    meta = json.load(f)
                name = meta.get("name", entry)
                ts = meta.get("timestamp", "")
                if ts:
                    date_str = ts.replace("T", " ")[:16]
                steps_done = meta.get("steps", {})
                completed = sum(1 for k in step_keys if steps_done.get(k) and not steps_done[k].get("skipped"))
            except Exception:
                pass

        size_mb = _dir_size_mb(path)
        steps_str = f"{completed}/{len(step_keys)}"
        color = "green" if completed == len(step_keys) else "yellow" if completed > 0 else "red"
        archive_path = os.path.join(search_dir, f"{entry}.7z")
        archive_str = "[green]✓[/green]" if os.path.exists(archive_path) else "[dim]—[/dim]"
        table.add_row(name, date_str, f"[{color}]{steps_str}[/{color}]",
                      f"{size_mb:.1f} MB", archive_str, path)

    console.print(table)


# ── Diagnostic command ────────────────────────────────────────────

def cmd_diagnostic() -> None:
    console.print("[bold]Scanning for P-6 volumes…[/bold]")
    volumes = _scan_volumes()
    if not volumes:
        console.print("[yellow]No P-6 volume detected.[/yellow]")
        if platform.system() == "Windows":
            _print_windows_drives()
        console.print("Connect the P-6 in any USB storage mode and run again.")
        return

    for mount_point, label in volumes:
        console.print(f"\n[bold green]Found:[/bold green] {mount_point}  (label: {label})\n")
        for dirpath, dirnames, filenames in os.walk(mount_point):
            dirnames.sort()
            rel = os.path.relpath(dirpath, mount_point)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            indent = "  " * depth
            folder_name = os.path.basename(dirpath) if rel != "." else mount_point
            console.print(f"{indent}[cyan]{folder_name}/[/cyan]")
            for fname in sorted(filenames):
                fpath = os.path.join(dirpath, fname)
                try:
                    size = os.path.getsize(fpath)
                    size_str = f"{size / 1024:.1f} KB"
                except OSError:
                    size_str = "?"
                console.print(f"{indent}  {fname}  [dim]{size_str}[/dim]")


# ── MIDI status command ───────────────────────────────────────────

def cmd_midi_status() -> None:
    try:
        import rtmidi
    except ImportError:
        console.print("[red]python-rtmidi not installed.[/red] Run: pip install python-rtmidi")
        sys.exit(1)

    mid_in = rtmidi.MidiIn()
    mid_out = rtmidi.MidiOut()

    in_ports = mid_in.get_ports()
    out_ports = mid_out.get_ports()

    console.print("\n[bold]MIDI Ports:[/bold]")
    p6_in = p6_out = None
    for i, name in enumerate(in_ports):
        marker = ""
        if any(h in name.upper() for h in ("P-6", "AIRA", "ROLAND")):
            marker = "  [green]← P-6[/green]"
            p6_in = i
        console.print(f"  IN  {i}: {name}{marker}")
    for i, name in enumerate(out_ports):
        marker = ""
        if any(h in name.upper() for h in ("P-6", "AIRA", "ROLAND")):
            marker = "  [green]← P-6[/green]"
            p6_out = i
        console.print(f"  OUT {i}: {name}{marker}")

    if p6_in is None or p6_out is None:
        console.print("\n[yellow]P-6 MIDI port not found.[/yellow] Power on normally (no button held).")
        return

    mid_in.open_port(p6_in)
    mid_out.open_port(p6_out)
    mid_in.ignore_types(sysex=False)

    # Send Universal SysEx identity request
    mid_out.send_message([0xF0, 0x7E, 0x7F, 0x06, 0x01, 0xF7])

    received = []
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        msg = mid_in.get_message()
        if msg:
            received.append(msg[0])
        time.sleep(0.01)

    mid_in.close_port()
    mid_out.close_port()

    if received:
        console.print("\n[bold]Identity reply:[/bold]")
        for msg in received:
            console.print("  " + " ".join(f"{b:02X}" for b in msg))
    else:
        console.print("\n[yellow]No identity reply received.[/yellow]")


# ── Entry point ───────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="p6_tool",
        description="Roland P-6 guided backup and restore utility",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("backup", help="Guided 9-step full backup (prompts for folder + name)")

    p_restore = sub.add_parser("restore", help="Guided 3-step restore")
    p_restore.add_argument("--name", required=True, help="Backup name to restore from")
    p_restore.add_argument("--dir", default="", metavar="FOLDER",
                           help="Backup folder (default: ~/Music/P6 on macOS, ~/p6_backups on Linux)")

    p_list = sub.add_parser("list", help="List available backups")
    p_list.add_argument("--dir", default="", metavar="FOLDER",
                        help="Backup folder (default: ~/Music/P6 on macOS, ~/p6_backups on Linux)")

    sub.add_parser("diagnostic", help="Dump directory tree of mounted P-6 volume")
    sub.add_parser("midi-status", help="Show MIDI ports and query P-6 identity")

    args = parser.parse_args()

    if args.command == "backup":
        cmd_backup()
    elif args.command == "restore":
        cmd_restore(args.name, args.dir)
    elif args.command == "list":
        cmd_list(args.dir)
    elif args.command == "diagnostic":
        cmd_diagnostic()
    elif args.command == "midi-status":
        cmd_midi_status()


if __name__ == "__main__":
    main()
