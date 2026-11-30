# p6_tool — Roland P-6 Backup & Restore

A guided terminal utility for backing up and restoring the **Roland P-6** via its USB storage modes. No GUI, no desktop required. Works on macOS, Linux, and Windows.

---

## ⚠️ DISCLAIMER — PLEASE READ

**This is a self-developed tool provided AS-IS with NO WARRANTY whatsoever.**

**BY USING THIS TOOL, YOU ACCEPT FULL RESPONSIBILITY FOR ANY AND ALL OUTCOMES, INCLUDING BUT NOT LIMITED TO:**

- **Complete data loss** — samples, patterns, settings, or other firmware data
- **Device breaking or corruption** — rendering your P-6 inoperable or requiring factory reset
- **Sample/pattern corruption or overwriting** — permanent loss of irreplaceable sounds
- **USB communication failures** — incomplete transfers, corrupted files, or interrupted backups/restores
- **Platform-specific issues** — unexpected behavior on your specific macOS version, Linux distribution, or WSL setup
- **File system inconsistencies** — orphaned files, manifest corruption, or archive integrity issues

**I assume NO LIABILITY for:**
- Hardware damage to your P-6 or computer
- Loss of irreplaceable creative work
- Time or productivity loss
- Any direct, indirect, incidental, or consequential damages arising from use of this tool

**You are solely responsible for:**
- Backing up your backups before using this tool
- Testing on non-critical data first
- Verifying all backups before deleting originals
- Understanding the risks of USB mass-storage device communication
- Compliance with Roland's terms of service for your P-6

**Testing Status:** Currently tested on:
- macOS Apple Silicon (Mac Mini m4) — P-6 firmware v1.02 (2× backup, 1× restore)
- Linux support is in development; WSL support is untested for full functionality
- Windows 11 — drive detection, backup (patterns + Banks A/B), and selective single-bank restore (Bank A) tested on real P-6 hardware; pattern and multi-bank restore pending
- Linux/macOS — changed code paths are platform-isolated; hardware testing requested

**Use at your own risk. Always test in a safe environment first.**

---

---

## At a glance

```bash
python p6_tool.py backup                              # prompts for folder + name
python p6_tool.py restore --name <name> [--dir DIR]
python p6_tool.py list [--dir DIR]
python p6_tool.py diagnostic
python p6_tool.py midi-status
```

**Default backup folder:**
- macOS: `~/Music/P6`
- Linux: `~/p6_backups`
- Windows: `%USERPROFILE%\p6_backups`

On the first `backup` run you can enter any folder; it is then remembered in a
per-user `config.json` and used by `backup`, `list`, and `restore` from then on:
- Windows: `%APPDATA%\p6_tool\config.json`
- macOS: `~/Library/Application Support/p6_tool/config.json`
- Linux: `$XDG_CONFIG_HOME/p6_tool/config.json` (or `~/.config/p6_tool/config.json`)

To change it, enter a different folder at the next `backup` prompt (or delete the
file). `list` and `restore` also accept `--dir` to use a one-off folder.

**Each backup contains:**
- `patterns/` — Export patterns mode (Hold PLAY)
- `BANK_A…BANK_H/` — per-bank export modes (Hold A … Hold SAMPLING+D)
- `manifest.json` — step completion record
- `<name>.7z` — compressed archive created alongside the folder

---

## What it does

The P-6 exposes its content as a USB mass-storage device across 9 startup modes (one per bank export + pattern export). `p6_tool` walks you through each mode step by step, copies the files to a local folder, then compresses everything into a `.7z` archive.

Restore is the reverse: two modes (sample import + pattern import), guided the same way.

---

## Backup folder structure

Example backup created at `~/Music/P6/P6_BACKUP_20260527_143000/`:

```
P6_BACKUP_20260527_143000/
├── patterns/          (Hold PLAY on power-on)
├── BANK_A/            (Hold A on power-on)
├── BANK_B/            (Hold B on power-on)
├── BANK_C/            (Hold C on power-on)
├── BANK_D/            (Hold D on power-on)
├── BANK_E/            (Hold SAMPLING + A on power-on)
├── BANK_F/            (Hold SAMPLING + B on power-on)
├── BANK_G/            (Hold SAMPLING + C on power-on)
├── BANK_H/            (Hold SAMPLING + D on power-on)
├── manifest.json      (completion record with file counts and timestamps)
└── ../P6_BACKUP_20260527_143000.7z  (compressed archive)
```

Each bank folder contains the P-6's exported samples. The `manifest.json` tracks which steps completed successfully. The `.7z` archive alongside the folder is optional but recommended for archival.

---

## Install

```bash
pip install -r requirements.txt
```

Core requirements: `rich`, `py7zr` (Python 3.11+).

`midi-status` additionally needs `python-rtmidi`:

```bash
pip install -r requirements-midi.txt
```

On Windows, `python-rtmidi` wheels exist for CPython 3.8–3.12; on 3.13/3.14 pip would build it from source (Visual C++ Build Tools required). Backup and restore do not need it.

---

## Usage

### Backup

```bash
python p6_tool.py backup
```

The tool prompts for a folder and archive name, then walks through all 9 export modes one by one. For each step:
1. Power off the P-6
2. Hold the indicated button and power on
3. Wait for it to mount (~30-90 s)
4. The tool copies the files automatically, then tells you to power off for the next step

At the prompt between steps you can skip banks you do not use:
- **Enter** — continue with the next step
- **s** — skip that step and ask again for the following one
- **done** — mark every remaining step as skipped and go straight to compression

Skipped steps are recorded in `manifest.json` and shown by the `list` command.

### Restore

```bash
python p6_tool.py restore --name P6_BACKUP_20260527_143000
```

Three steps:
1. **Load samples (Banks A–D)** — Hold SAMPLING and power on → tool writes Banks A–D to `IMPORT/`
2. **Load samples (Banks E–H)** — Hold SAMPLING and power on → tool writes Banks E–H to `IMPORT/`
3. **Load patterns** — Hold REC and power on → tool writes pattern files to `RESTORE/`

After each sample step, press **KYBD** on the P-6 and wait for the display to show `donE` before powering off for the next step.

For each sample step the tool lists the banks found in the backup and asks what to write:

- **Enter** — all available banks
- **letters**, e.g. `A` or `AB` — only those banks; the rest keep their current content
- **`s`** — skip this step
- **`done`** — finish the restore now

The patterns step asks the same (`Enter` / `s` / `done`).

Steps whose source folders are missing or empty in the selected backup are skipped automatically, so a one-bank backup does not ask for the other banks or patterns.

Use `--dir /path/to/folder` if your backups are not in the default location.

### List backups

```bash
python p6_tool.py list
python p6_tool.py list --dir /Volumes/ExternalDrive/P6
```

Shows a table with name, date, completed steps, raw size, and whether a `.7z` archive exists.

### Diagnostic

```bash
python p6_tool.py diagnostic
```

Connects to the currently-mounted P-6 (any mode) and prints the full directory tree with file sizes. Useful for verifying the volume structure before a backup or after a restore.

### MIDI status

```bash
python p6_tool.py midi-status
```

Lists all MIDI ports, highlights P-6 ports, and sends a Universal SysEx identity request to confirm the device responds.

---

## Notes

- The tool auto-detects P-6 volumes by label (`P-6`, `AIRAP6`, `ROLANDP6`, `P6`) and by the presence of `EXPORT`, `BACKUP`, or `IMPORT` directories. It scans `/Volumes`, `/media`, `/run/media`, and `/mnt` on macOS/Linux, and enumerates drive letters (removable drives, plus fixed drives whose label matches) on Windows.
- After copying, it flushes writes before asking you to power off. On macOS it runs `diskutil eject`; on Windows, backup volumes are read-only and a power-off releases them, so no eject is attempted. Restore writes are fsynced file by file, and the tool asks you to eject the drive in Explorer before pressing KYBD (Windows has no reliable non-admin automatic eject for this device).
- On Windows, `diagnostic` also lists all visible drive letters, types, and labels when no P-6 volume is detected.
- The raw folder is kept alongside the `.7z` so you can restore directly without decompressing.
- `py7zr` is optional -- if it is missing, the folder is kept but no archive is created.

---

## License

MIT
