"""
MicroPython device management: flashing MicroPython itself, and syncing
pico_firmware onto an already-flashed device. Per this session's rule for
core/installer/: this module declares nothing -- the locked MicroPython
version, the firmware image, and the pico_firmware repo location all come
from config.micropython (see core/permaconfig/default_config.yaml), never
hardcoded here.

Flashing: picotool (PICOBOOT protocol, no OS-level mount needed) if it's on
PATH, else a direct fallback -- scan mounted volumes for INFO_UF2.TXT (the
RP2040 bootloader's own marker file; this is the exact mechanism Thonny's
uf2dialog.py uses, verified by reading its source) and copy the firmware
image onto it directly. Getting a device that's already running some
MicroPython into BOOTSEL uses machine.bootloader() over the existing
core.external.pyboard connection; a blank chip needs the physical button.

Sync: wraps hive.processorgroups.micropython.SerialMPDevice.sync_files()
rather than reimplementing file transfer -- that already does incremental
sync (skip_unchanged) and dry_run. Its exclude lists (SKIP_DIRS/SKIP_FILES)
are read from the firmware repo's own sync_what.yaml when present (an
allow-by-default, deny-list manifest -- new files in that repo sync
automatically unless it says otherwise), falling back to SerialMPDevice's
existing hardcoded defaults if the manifest doesn't exist yet. Note this
inherits sync_files()'s own matching granularity: excludes are bare
directory/file names, not full paths -- a same-named directory nested
inside the one you meant to keep (e.g. a stale duplicate copy) can't be
excluded without also excluding the real one. That's a reason to not have
such a duplicate in the repo, not something this tool special-cases around.
"""

import fnmatch
import os
import shutil
import subprocess

import yaml
from rich.console import Console
from rich.prompt import Confirm, IntPrompt

from core.external import pyboard
from core.idioms import devicetree
from core.permaconfig.config import TrappyConfig


def _mpy_config():
    return (TrappyConfig().get().get("config") or {}).get("micropython") or {}


def pick_device(console, candidates=None, preselected=None):
    """
    A device to act on. `preselected` (a port string, e.g. from the
    launcher's MicroPython submenu remembering a prior "Select device")
    is used directly if it's still among the current candidates -- no
    prompt at all in that case. Otherwise prompts (or auto-picks if
    there's only one candidate). Returns a ListPortInfo, or None.
    """
    if candidates is None:
        candidates = devicetree.micropython_candidates()
    if not candidates:
        console.print("[dim]No MicroPython-looking serial devices found.[/dim]")
        return None
    if preselected:
        for p in candidates:
            if p.device == preselected:
                return p
        console.print(f"[yellow]{preselected} is no longer connected -- pick again.[/yellow]")
    if len(candidates) == 1:
        return candidates[0]
    console.print("[bold]MicroPython devices found:[/bold]")
    for i, p in enumerate(candidates, start=1):
        console.print(f"  {i}. {p.device}  [dim]{p.serial_number or ''}[/dim]")
    choice = IntPrompt.ask("Which device?", choices=[str(i) for i in range(1, len(candidates) + 1)])
    return candidates[choice - 1]


# ----------------------------------------------------------------- flash ---

def _uf2_volumes():
    """Mounted volumes that are an RP2040 in BOOTSEL mode -- identified the
    same way Thonny's uf2dialog.py does: a file named INFO_UF2.TXT at the
    volume's root. No port is opened; this is a filesystem-level check."""
    import psutil
    volumes = []
    for part in psutil.disk_partitions(all=True):
        marker = os.path.join(part.mountpoint, "INFO_UF2.TXT")
        if os.path.isfile(marker):
            volumes.append(part.mountpoint)
    return volumes


def _enter_bootloader(port, console):
    """machine.bootloader() over the existing raw-REPL connection -- the
    device must already be running some MicroPython. Returns True if the
    reset command was sent successfully (not proof it landed in BOOTSEL;
    caller still waits for a UF2 volume to appear)."""
    board_ = None
    try:
        board_ = pyboard.Pyboard(port, 115200)
        board_.enter_raw_repl()
        board_.exec_raw_no_follow("import machine\nmachine.bootloader()")
        return True
    except Exception as e:
        console.print(f"[red]Could not enter bootloader mode: {e}[/red]")
        return False
    finally:
        if board_ is not None:
            try:
                board_.close()
            except Exception:
                pass


def _copy_uf2(image_path, volume, console, dry_run=False, chunk_size=8192):
    dest = os.path.join(volume, os.path.basename(image_path))
    console.print(f"Copying {image_path} -> {dest} ...")
    if dry_run:
        return True
    try:
        with open(image_path, "rb") as src, open(dest, "wb") as dst:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        return True
    except OSError as e:
        console.print(f"[red]Copy failed: {e}[/red]")
        return False


def _flash_with_picotool(image_path, console, dry_run=False):
    command = ["picotool", "load", "-x", image_path]
    console.print(f"$ {' '.join(command)}")
    if dry_run:
        return True
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        console.print(f"[red]picotool failed:[/red] {result.stderr.strip()}")
        return False
    return True


def _firmware_cache_dir():
    cache_dir = os.path.join(os.path.expanduser("~"), "trappyverse", "state", "firmware_cache")
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def _download_firmware(url, console, dry_run=False):
    """
    Download a firmware image into the local cache, if it isn't there
    already. The cache key is just the URL's own filename -- for
    micropython.org's own downloads that already encodes the version and
    build date (e.g. RPI_PICO_W-20230426-v1.20.0.uf2), so re-running this
    against the same URL reuses the cached file rather than re-fetching.

    Never silent: a real download only happens after an explicit
    confirmation -- same rule as the Miniforge installer in
    core/installer/environment.py -- since this then gets flashed onto
    real hardware, a worse failure mode than a bad software install if
    the download were ever wrong or corrupted.
    """
    filename = os.path.basename(url.split("?")[0])
    cached_path = os.path.join(_firmware_cache_dir(), filename)

    if os.path.isfile(cached_path):
        console.print(f"[dim]Using cached firmware: {cached_path}[/dim]")
        return cached_path

    console.print(f"Firmware image not cached locally: {url}")
    if not Confirm.ask("Download this firmware image?", default=False):
        return None

    if dry_run:
        console.print(f"[dim]Dry run -- would download to {cached_path}[/dim]")
        return cached_path

    import requests
    tmp_path = cached_path + ".part"
    try:
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()
        with open(tmp_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        os.rename(tmp_path, cached_path)
        console.print(f"[green]Downloaded to {cached_path}[/green]")
        return cached_path
    except requests.RequestException as e:
        console.print(f"[red]Download failed: {e}[/red]")
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        return None


def _resolve_firmware_image(image_path, console, dry_run=False):
    """A local path passes through unchanged; a URL is downloaded (once,
    cached) via _download_firmware(). Returns None if a download was
    needed and declined or failed."""
    if image_path.startswith(("http://", "https://")):
        return _download_firmware(image_path, console, dry_run=dry_run)
    return os.path.expanduser(image_path)


def flash(console=None, dry_run=False, port=None):
    """
    Flash config.micropython.firmware_image onto a device, skipping it if
    the device already reports config.micropython.version, unless the user
    asks to reflash anyway. A board listed under config.micropython.boards
    (by its board.name) uses that entry's version/firmware_image instead. `port` (from the launcher's "Select device")
    is used directly if it's still connected, skipping the picker -- see
    pick_device(). Uses picotool
    if it's on PATH (verified this session: neither Homebrew on Intel Mac
    nor Debian stable's apt has it, but raspberrypi/pico-sdk-tools ships a
    prebuilt binary for every real target here except 32-bit Raspberry Pi
    OS -- see the picotool/Thonny discussion in this session's notes),
    otherwise the direct UF2-copy fallback.
    """
    console = console or Console()
    cfg = _mpy_config()

    candidates = devicetree.micropython_candidates()
    device_port = None
    info = None
    if candidates:
        chosen = pick_device(console, candidates, preselected=port)
        if chosen is None:
            return
        device_port = chosen.device
        info = devicetree.probe_micropython(device_port)

    ## AI Generated -- a board that needs a different build (e.g. the keypad
    ## Pico on Pimoroni's MicroPython) declares it under
    ## config.micropython.boards.<board.name>; any key it leaves out, and every
    ## board without an entry, falls back to the default version/image above.
    board_name = (info or {}).get("board_name")
    override = ((cfg.get("boards") or {}).get(board_name) or {}) if board_name else {}
    locked_version = override.get("version", cfg.get("version"))
    image_path = override.get("firmware_image", cfg.get("firmware_image"))
    if override:
        console.print(f"[cyan]{board_name}: using config.micropython.boards.{board_name}[/cyan] "
                      f"(MicroPython {locked_version}, {image_path})")
    elif board_name:
        console.print(f"[dim]{board_name}: no entry in config.micropython.boards -- "
                      f"default image ({locked_version}).[/dim]")

    if not image_path:
        console.print("[red]No firmware image set (config.micropython.firmware_image, or "
                       "boards.<name>.firmware_image) -- nothing to flash.[/red]")
        return

    if locked_version and info and info.get("mpy_version") == str(locked_version):
        console.print(f"[green]{device_port} already reports MicroPython "
                       f"{locked_version}.[/green]")
        if not Confirm.ask("Reflash anyway?", default=False):
            return

    ## Resolved (and, if it's a URL, downloaded) only now -- after the
    ## skip-if-already-current check -- so a device that turns out not to
    ## need flashing never costs a download.
    image_path = _resolve_firmware_image(image_path, console, dry_run=dry_run)
    if not image_path or not (dry_run or os.path.isfile(image_path)):
        console.print("[red]No firmware image available -- nothing to flash.[/red]")
        return

    if device_port:
        console.print(f"Resetting {device_port} into bootloader mode ...")
        if not _enter_bootloader(device_port, console):
            return
    else:
        console.print("[yellow]No running MicroPython device found -- "
                       "put the board in BOOTSEL mode manually "
                       "(hold BOOTSEL while plugging it in).[/yellow]")

    console.print("Waiting for a UF2 volume to appear ...")
    ## The board re-enumerates as a USB drive and the desktop mounts it a
    ## second or two after the reset: poll instead of checking once.
    import time
    deadline = time.monotonic() + 15
    volumes = _uf2_volumes()
    while not volumes and time.monotonic() < deadline:
        time.sleep(0.5)
        volumes = _uf2_volumes()
    if not volumes:
        if not Confirm.ask("No UF2 volume detected yet. Check again?", default=True):
            return
        volumes = _uf2_volumes()
    if not volumes:
        console.print("[red]No UF2 volume found -- is the device in BOOTSEL mode?[/red]")
        return
    volume = volumes[0]
    console.print(f"Found: {volume}")

    if shutil.which("picotool"):
        ok = _flash_with_picotool(image_path, console, dry_run=dry_run)
    else:
        console.print("[yellow]picotool not found on PATH -- falling back to a direct "
                       "file copy (see docs/notes/devices.md for known reliability "
                       "caveats with this method).[/yellow]")
        ok = _copy_uf2(image_path, volume, console, dry_run=dry_run)

    if ok:
        console.print("[green]Flash complete.[/green]" if not dry_run else "[dim]Dry run -- nothing written.[/dim]")


# ------------------------------------------------------------------ sync ---

def _load_sync_manifest(firmware_dir):
    path = os.path.join(firmware_dir, "sync_what.yaml")
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        return yaml.safe_load(f) or {}


def _sync_roots(firmware_dir, manifest):
    """
    [(local_source, device_dest), ...] -- one pair per manifest 'include'
    entry, each a subdirectory name relative to firmware_dir, synced onto
    the same-named path under the device's root (so "pico_firmware" ->
    firmware_dir/pico_firmware synced to /pico_firmware). No 'include', or
    no manifest at all: a single (firmware_dir, "/") pair -- the whole repo
    root mirrored onto the device root, the original default from before
    this manifest mechanism existed.

    Restricting to named subdirectories, not the whole repo root, is also
    what makes the stale-nested-duplicate problem solvable: scoped to
    firmware_dir/pico_firmware, a directory also named "pico_firmware" can
    now only be the duplicate *inside* it -- never the sync root itself --
    so excluding that bare name (see _resolve_excludes()) is unambiguous
    here in a way it wasn't when the whole repo root was walked at once.
    """
    include = (manifest or {}).get("include")
    if not include:
        return [(firmware_dir, "/")]
    return [(os.path.join(firmware_dir, name), f"/{name}") for name in include]


def _resolve_excludes(root, manifest):
    """
    (skip_dirs, skip_files) for SerialMPDevice.sync_files() -- resolved
    against `root` (whichever tree is actually about to be walked, per
    _sync_roots() -- not necessarily firmware_dir itself), from the
    firmware repo's own sync_what.yaml if it declares an 'exclude' block
    (patterns expanded against the real directory listing, since
    sync_files() checks bare-name membership, not glob patterns), else
    SerialMPDevice's own current defaults.
    """
    from hive.processorgroups.micropython import SerialMPDevice

    exclude = (manifest or {}).get("exclude")
    if not exclude:
        return SerialMPDevice.SKIP_DIRS, SerialMPDevice.SKIP_FILES

    dir_patterns = exclude.get("dirs") or []
    file_patterns = exclude.get("files") or []

    all_dir_names, all_file_names = set(), set()
    for _r, dirs, files in os.walk(root):
        all_dir_names.update(dirs)
        all_file_names.update(files)

    skip_dirs = tuple(sorted(
        name for name in all_dir_names
        if any(fnmatch.fnmatch(name, pat) for pat in dir_patterns)
    ))
    skip_files = tuple(sorted(
        name for name in all_file_names
        if any(fnmatch.fnmatch(name, pat) for pat in file_patterns)
    ))
    return skip_dirs, skip_files


_RUN_MAIN_SCRIPT = "exec(open('pico_firmware/main.py').read())"


def sync(console=None, dry_run=False, port=None):
    """
    `port` (from the launcher's "Select device") is used directly if
    it's still connected, skipping the picker -- see pick_device().

    Sync config.micropython.firmware_dir onto a device via
    SerialMPDevice.sync_files() -- incremental (skip_unchanged), so this
    works for both a fresh device and updating one already running it.
    What actually gets synced -- the whole repo root, or just specific
    named subdirectories/files -- and what's excluded within that, both
    come from the repo's own sync_what.yaml (see _sync_roots()/
    _resolve_excludes()). An 'include' entry that names a file (e.g.
    boot.py) rather than a directory is sent directly via fs_put --
    sync_files() itself only ever walks a directory tree.

    Once everything is copied, pico_firmware/main.py is executed over the
    same connection (not a device reset -- keeps the connection usable,
    and matches configure_board.py's own regenerate-board.py mechanism).
    This is what actually emits board.py/boot.py/webrepl_cfg.py/vault the
    first time they're missing, and re-initialises whatever circuit_id is
    currently configured either way -- effectively the same verification
    step as a reboot, without losing the connection to see the result.
    """
    from hive.processorgroups.micropython import SerialMPDevice

    console = console or Console()
    cfg = _mpy_config()
    firmware_dir = cfg.get("firmware_dir")
    if not firmware_dir:
        console.print("[red]config.micropython.firmware_dir is not set.[/red]")
        return
    firmware_dir = os.path.expanduser(firmware_dir)
    if not os.path.isdir(firmware_dir):
        console.print(f"[red]firmware_dir does not exist: {firmware_dir}[/red]")
        return

    chosen = pick_device(console, preselected=port)
    if chosen is None:
        return

    manifest = _load_sync_manifest(firmware_dir)
    roots = _sync_roots(firmware_dir, manifest)

    device = SerialMPDevice(name=chosen.device, connect=True, port=chosen.device)
    device.connect(chosen.device)
    if not device.connected:
        console.print(f"[red]Could not connect to {chosen.device}.[/red]")
        return

    original = (SerialMPDevice.SKIP_DIRS, SerialMPDevice.SKIP_FILES)
    try:
        for local_source, device_dest in roots:
            if not os.path.isfile(local_source) and not os.path.isdir(local_source):
                console.print(f"[red]sync_what.yaml names a path that doesn't "
                               f"exist: {local_source}[/red]")
                continue
            ## sync_files() itself now handles a single-file local_source
            ## (used for a file-type include: entry like boot.py) as well
            ## as a directory -- same skip_unchanged/resilience/reporting
            ## either way, so no separate fs_put() branch is needed here.
            ## _resolve_excludes() is a no-op for a file (os.walk() on a
            ## non-directory yields nothing), harmless to call regardless.
            skip_dirs, skip_files = _resolve_excludes(local_source, manifest)
            SerialMPDevice.SKIP_DIRS, SerialMPDevice.SKIP_FILES = skip_dirs, skip_files
            device.sync_files(local_source, device_dest, dry_run=dry_run, verbose=True)

        if dry_run:
            console.print(f"[dim]Dry run -- would run {_RUN_MAIN_SCRIPT}[/dim]")
        else:
            console.print("Completing configuration (running pico_firmware/main.py) ...")
            try:
                device.device.exec_(_RUN_MAIN_SCRIPT)
                console.print("[green]Configuration complete.[/green]")
            except Exception as e:
                console.print(f"[red]Running pico_firmware/main.py failed: {e}[/red]")
    finally:
        SerialMPDevice.SKIP_DIRS, SerialMPDevice.SKIP_FILES = original
        device.disconnect()


# ------------------------------------------------------------------ wipe ---

_WIPE_SCRIPT = (
    "import os\n"
    "def _rm(path):\n"
    "    try:\n"
    "        os.remove(path)\n"
    "    except OSError:\n"
    "        for entry in os.listdir(path):\n"
    "            _rm(path + '/' + entry)\n"
    "        os.rmdir(path)\n"
    "for entry in os.listdir('/'):\n"
    "    _rm('/' + entry)\n"
    "print('wiped')\n"
)


## The board's own files: written on the device (configure board, first
## boot), never in the firmware repo, so a wipe would lose them. Kept by
## default -- read to the host before the wipe, written back after it, and
## a copy left in KEEP_BACKUP_DIR. 10 Dec 2026, AI Generated (Claude).
KEEP_FILES = ("board.py", "secrets.py", "webrepl_cfg.py")
KEEP_BACKUP_DIR = os.path.join(os.path.expanduser("~"), "pico_backups")


def _backup_kept(board_, chosen, console, names=KEEP_FILES):
    """{name: bytes} of the KEEP_FILES the device has; each also saved under
    KEEP_BACKUP_DIR/<serial>/<timestamp>/ so nothing depends on the device
    surviving the wipe."""
    import time
    kept = {}
    for name in names:
        try:
            if board_.fs_exists(name):
                kept[name] = board_.fs_readfile(name)
        except Exception as e:
            console.print(f"[yellow]Could not read {name}: {e}[/yellow]")
    if kept:
        where = os.path.join(KEEP_BACKUP_DIR, chosen.serial_number or "unknown",
                             time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(where, exist_ok=True)
        for name, data in kept.items():
            with open(os.path.join(where, name), "wb") as f:
                f.write(data)
        console.print(f"[dim]Kept {', '.join(kept)} -- copy in {where}[/dim]")
    return kept


def wipe(console=None, dry_run=False, port=None, keep=None, resync=None):
    """
    `port` (from the launcher's "Select device") is used directly if
    it's still connected, skipping the picker -- see pick_device().

    Recursively delete everything on a device's filesystem, over the
    existing raw-REPL connection -- no reflashing needed. Firmware
    flashing doesn't touch the separate filesystem region at all, so
    that's not a route to reclaiming space here; the dedicated tool for
    that (flash_nuke.uf2) is a whole extra firmware image to flash and
    then reflash away from, a bigger and more roundabout thing to reach
    for than a few lines of MicroPython run once over the connection this
    tool already has open.

    For exactly the situation this session actually hit: a sync that
    failed partway with ENOSPC leaves orphaned files on the device that a
    normal sync can never clean up on its own (sync_files() only adds or
    updates, it never deletes) -- confirmed the hard way, not
    speculatively.

    keep (asked if None, default yes): the board's own files (KEEP_FILES --
    board.py with its name and circuit_id, secrets.py, webrepl_cfg.py) are
    read first, backed up on the host and written back after the wipe, so
    a clean firmware folder does not mean configuring the board again.
    resync (asked if None, default yes): sync pico_firmware straight after.
    """
    console = console or Console()
    chosen = pick_device(console, preselected=port)
    if chosen is None:
        return

    if keep is None:
        keep = Confirm.ask(f"Keep the board's own files ({', '.join(KEEP_FILES)})?",
                           default=True)
    console.print(f"[red]This deletes "
                  f"{'everything else' if keep else 'EVERYTHING'} on "
                  f"{chosen.device}'s filesystem.[/red]")
    if not Confirm.ask("Proceed?", default=False):
        return
    wiped = False

    board_ = None
    try:
        board_ = pyboard.Pyboard(chosen.device, 115200)
        board_.enter_raw_repl()
        kept = _backup_kept(board_, chosen, console) if keep else {}
        if dry_run:
            console.print("[dim]Dry run -- would delete everything under /"
                          + (f" and write back {', '.join(kept)}" if kept else "") + "[/dim]")
            return
        output = board_.exec_(_WIPE_SCRIPT).decode().strip()
        if output == "wiped":
            wiped = True
            console.print(f"[green]{chosen.device} filesystem wiped.[/green]")
        else:
            console.print(f"[yellow]Unexpected output: {output}[/yellow]")
        for name, data in kept.items():
            try:
                board_.fs_writefile(name, data)
                console.print(f"[green]{name} written back.[/green]")
            except Exception as e:
                console.print(f"[red]{name} NOT written back ({e}) -- the copy is in "
                              f"{KEEP_BACKUP_DIR}.[/red]")
        if "board.py" in kept:
            console.print("[dim]board.py:[/dim]")
            console.print(kept["board.py"].decode(errors="replace"), markup=False)
    except Exception as e:
        console.print(f"[red]Wipe failed: {e}[/red]")
    finally:
        if board_ is not None:
            try:
                board_.exit_raw_repl()
            except Exception:
                pass
            try:
                board_.close()
            except Exception:
                pass
    if wiped and not dry_run:
        if resync is None:
            resync = Confirm.ask("Sync pico_firmware onto it now?", default=True)
        if resync:
            sync(console=console, port=chosen.device)


if __name__ == "__main__":
    pass
