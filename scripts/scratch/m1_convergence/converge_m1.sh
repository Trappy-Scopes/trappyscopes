#!/usr/bin/env bash
# converge_m1.sh -- bring M1's GPU firmware and bootloader (EEPROM) to what M2 and the rest of the
# fleet run. The kernel is LEFT ALONE: the fleet's 6.12.47 still has the vchiq message-queue race
# (linux PR #7761), so the whole fleet moves to a fixed kernel together later.
#
# Target, as recorded by collect_diagnostics on M2 (fleet repo inventory/versions_system.csv):
#   GPU firmware  Aug 20 2025, hash cd866525       (M1: Apr 30 2025, 5560078d)
#   bootloader    2025/05/08, hash 69471177        (M1: 2022/04/26, 507b2360)
# M2's apt package versions were never recorded, so the script finds them here: it downloads each
# raspi-firmware / rpi-eeprom version apt offers (download only, nothing installed) and picks the
# one whose start4.elf carries hash cd866525 / which ships pieeprom-2025-05-08.bin.
#
# Run ON M1:
#   ./converge_m1.sh            # dry run: finds the packages, simulates apt, changes nothing
#   ./converge_m1.sh --apply    # backs up, installs the firmware, stages the bootloader
#   sudo reboot                 # the bootloader writes itself at this reboot
#   ./converge_m1.sh --verify   # exits 1 on any mismatch
#
# Does not use rpi-update, does not touch config.txt, cmdline.txt, the kernel, the data drive or the
# network. Installs rpi-eeprom if missing (its automatic boot-time update masked). No apt-mark hold. Backups: /var/backups/converge_m1/<timestamp>.
# Exit codes: 0 ok / in sync, 1 error or mismatch, 2 usage.

set -euo pipefail

WANT_GPU_HASH=cd866525; WANT_GPU_DATE="Aug 20 2025"
WANT_BOOT_DATE=2025-05-08; WANT_BOOT_HASH=69471177
NAME=converge_m1

# Fallback when apt no longer lists the version (its index only carries the newest): the exact .deb
# from Raspberry Pi's own archive, checked against a sha256 recorded on 2026-12-10 after verifying the
# contents (start4.elf VC_BUILD_ID_VERSION cd866525..., Aug 20 2025; rpi-eeprom default/ and latest/
# both hold pieeprom-2025-05-08.bin).
ARCHIVE=https://archive.raspberrypi.com/debian/pool/main/r
FW_DEB=raspi-firmware_1.20250915-1~bookworm_all.deb
FW_SHA=7345483cbc01094af63c69e2e9f0856601e5cbf4493eee4c7fe2d3ac8618dd82
EE_DEB=rpi-eeprom_28.5-1~bookworm_all.deb
EE_SHA=b911998a1728445dac7ce3cb89d905fe3e46e7875ee10ad36e1d89696b1bcda2
fetch_deb() { # dir name sha -> prints path, or nothing
  local dir="$1" name="$2" sha="$3" sub="${2%%_*}"
  mkdir -p "$dir"
  curl -fsSL -o "$dir/$name" "$ARCHIVE/$sub/$name" || return 0
  echo "$sha  $dir/$name" | sha256sum -c --status && echo "$dir/$name"
  return 0
}

MODE=plan; FORCE_BUSY=0
for a in "$@"; do case "$a" in
  --apply) MODE=apply ;; --verify) MODE=verify ;; --force-busy) FORCE_BUSY=1 ;;
  -h|--help) sed -n 2,22p "$0"; exit 0 ;; *) echo "unknown argument: $a" >&2; exit 2 ;; esac; done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"

gpu_hash()  { vcgencmd version 2>/dev/null | awk '/^version/{print substr($2,1,8)}'; }
gpu_date()  { vcgencmd version 2>/dev/null | head -1 | awk '{print $1, $2, $3}'; }
boot_date() { vcgencmd bootloader_version 2>/dev/null | head -1 | awk '{print $1}' | tr / -; }
boot_hash() { vcgencmd bootloader_version 2>/dev/null | awk '/^version/{print substr($2,1,8)}'; }

verify() {
  local bad=0
  chk() { if [ "$2" = "$3" ]; then printf '  ok       %-12s %s\n' "$1" "$2"
          else printf '  MISMATCH %-12s have %s, want %s\n' "$1" "$2" "$3"; bad=1; fi; }
  say "verify $(hostname) against M2"
  chk gpu-hash   "$(gpu_hash)"  "$WANT_GPU_HASH"
  chk gpu-date   "$(gpu_date)"  "$WANT_GPU_DATE"
  chk boot-date  "$(boot_date)" "$WANT_BOOT_DATE"
  chk boot-hash  "$(boot_hash)" "$WANT_BOOT_HASH"
  say "  info     kernel       $(uname -r) (left alone)"
  [ "$bad" -eq 0 ] && say "in sync" || say "NOT in sync"
  return "$bad"
}
[ "$MODE" = verify ] && { verify; exit $?; }

# ---- preflight ---------------------------------------------------------------------------------------------
say "== preflight on $(hostname)"
grep -q "Raspberry Pi 4" /proc/device-tree/model || die "not a Pi 4"
for c in vcgencmd apt-get dpkg-deb curl sha256sum; do command -v "$c" >/dev/null || die "$c missing"; done
case "$(hostname)" in *[Mm]1|*[Mm]1[!0-9]*) ;; *) say "   WARNING: hostname $(hostname) does not look like M1" ;; esac
if [ "$FORCE_BUSY" -eq 0 ] && pgrep -af "trappyscope|startup\.py|capture|rpicam|libcamera" >/dev/null 2>&1; then
  pgrep -af "trappyscope|startup\.py|capture|rpicam|libcamera" | head -5 >&2
  die "a recording/camera process seems to be running (--force-busy only if you are sure)"
fi
[ "$(df -Pm / | awk 'NR==2{print $4}')" -ge 1500 ] || die "under 1500 MB free on /"
[ "$(df -Pm /boot/firmware | awk 'NR==2{print $4}')" -ge 150 ] || die "under 150 MB free on /boot/firmware"
say "   gpu firmware  have $(gpu_date) $(gpu_hash)   want $WANT_GPU_DATE $WANT_GPU_HASH"
say "   bootloader    have $(boot_date) $(boot_hash)   want $WANT_BOOT_DATE $WANT_BOOT_HASH"
say "   kernel        $(uname -r) (left alone)"

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
$SUDO apt-get update -qq

# ---- find the raspi-firmware version that ships GPU firmware cd866525 --------------------------------------
FW_PKG=""; FW_VER=""; FW_SPEC=""
if [ "$(gpu_hash)" = "$WANT_GPU_HASH" ]; then say "   gpu firmware already $WANT_GPU_HASH"
else
  FW_PKG="$(dpkg -S start4.elf 2>/dev/null | head -1 | cut -d: -f1)"; [ -n "$FW_PKG" ] || FW_PKG=raspi-firmware
  say "== looking for $WANT_GPU_HASH in the $FW_PKG versions apt offers"
  for v in $(apt-cache madison "$FW_PKG" | awk '{print $3}' | sort -u); do
    d="$WORK/fw_$v"; mkdir -p "$d"
    ( cd "$d" && apt-get download -qq "$FW_PKG=$v" >/dev/null 2>&1 ) || { say "   $v  (download failed)"; continue; }
    dpkg-deb -x "$d"/*.deb "$d/x"
    elf="$(find "$d/x" -name start4.elf | head -1)"
    if [ -n "$elf" ] && grep -aq "$WANT_GPU_HASH" "$elf"; then FW_VER="$v"; say "   $v  MATCH"; break
    else say "   $v  no"; fi
  done
  if [ -n "$FW_VER" ]; then FW_SPEC="$FW_PKG=$FW_VER"
  else
    say "   not in apt's list; fetching $FW_DEB from archive.raspberrypi.com"
    deb="$(fetch_deb "$WORK/fw_archive" "$FW_DEB" "$FW_SHA")"
    [ -n "$deb" ] || die "could not fetch $FW_DEB or its sha256 did not match; nothing changed"
    dpkg-deb -x "$deb" "$WORK/fw_archive/x"
    elf="$(find "$WORK/fw_archive/x" -name start4.elf | head -1)"
    [ -n "$elf" ] && grep -aq "$WANT_GPU_HASH" "$elf" || die "$FW_DEB does not carry $WANT_GPU_HASH; nothing changed"
    FW_VER="$(dpkg-deb -f "$deb" Version)"; FW_SPEC="$deb"; say "   $FW_VER  MATCH (archive, sha256 ok)"
  fi
  # refuse if installing it would change the kernel
  sim="$(apt-get install -s --allow-downgrades "$FW_SPEC" 2>&1)"
  printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | sed 's/^/   apt would: /'
  if printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | grep -qE 'linux-(image|headers|kbuild)'; then
    die "installing $FW_PKG=$FW_VER would also change the kernel packages; stopping"; fi
fi

# ---- find pieeprom-2025-05-08.bin --------------------------------------------------------------------------
# rpi-eeprom (rpi-eeprom-update, the images) was never installed on M1/M6, which is why their
# bootloaders stayed at 2022. If missing, install the rpi-eeprom version that ships the 2025-05-08 image
# and mask rpi-eeprom-update.service, which would otherwise update the EEPROM to the package's newest
# image at the next boot -- past 2025-05-08 and away from the fleet.
IMG=""; EE_VER=""; EE_SPEC=""; NEED_EE=0
command -v rpi-eeprom-update >/dev/null || NEED_EE=1
if [ "$(boot_date)" = "$WANT_BOOT_DATE" ]; then say "   bootloader already $WANT_BOOT_DATE"
else
  [ "$NEED_EE" -eq 1 ] && say "   rpi-eeprom is not installed; it will be"
  [ "$NEED_EE" -eq 0 ] && IMG="$(find /lib/firmware/raspberrypi/bootloader-2711 -name "pieeprom-$WANT_BOOT_DATE.bin" 2>/dev/null | head -1 || true)"
  if [ -z "$IMG" ]; then
    say "== looking for pieeprom-$WANT_BOOT_DATE.bin in the rpi-eeprom versions apt offers"
    for v in $(apt-cache madison rpi-eeprom | awk '{print $3}' | sort -u); do
      d="$WORK/ee_$v"; mkdir -p "$d"
      ( cd "$d" && apt-get download -qq "rpi-eeprom=$v" >/dev/null 2>&1 ) || { say "   $v  (download failed)"; continue; }
      dpkg-deb -x "$d"/*.deb "$d/x"
      f="$(find "$d/x" -path '*bootloader-2711*' -name "pieeprom-$WANT_BOOT_DATE.bin" | head -1)"
      if [ -n "$f" ]; then IMG="$f"; EE_VER="$v"; EE_SPEC="rpi-eeprom=$v"; say "   $v  MATCH"; break; else say "   $v  no"; fi
    done
    if [ -z "$IMG" ]; then
      say "   not in apt's list; fetching $EE_DEB from archive.raspberrypi.com"
      deb="$(fetch_deb "$WORK/ee_archive" "$EE_DEB" "$EE_SHA")"
      [ -n "$deb" ] || die "could not fetch $EE_DEB or its sha256 did not match; nothing changed"
      dpkg-deb -x "$deb" "$WORK/ee_archive/x"
      IMG="$(find "$WORK/ee_archive/x" -path '*bootloader-2711*' -name "pieeprom-$WANT_BOOT_DATE.bin" | head -1)"
      EE_VER="$(dpkg-deb -f "$deb" Version)"; EE_SPEC="$deb"
      [ -n "$IMG" ] && say "   $EE_VER  MATCH (archive, sha256 ok)"
    fi
  fi
  [ -n "$IMG" ] || die "pieeprom-$WANT_BOOT_DATE.bin not found locally or in any rpi-eeprom apt offers; nothing changed"
  say "   image: $IMG"
  if [ "$NEED_EE" -eq 1 ]; then
    sim="$(apt-get install -s "$EE_SPEC" 2>&1)"
    printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | sed 's/^/   apt would: /'
    if printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | grep -qE 'linux-(image|headers|kbuild)|raspi-firmware'; then
      die "installing rpi-eeprom=$EE_VER would also change kernel/firmware packages; stopping"; fi
  fi
fi

if [ -z "$FW_VER" ] && [ -z "$IMG" ]; then say "nothing to do"; verify; exit $?; fi

if [ "$MODE" = plan ]; then
  say; say "== dry run: nothing changed. With --apply this would:"
  say "   1. back up versions, EEPROM config, config.txt, cmdline.txt, dpkg -l to /var/backups/$NAME/<time>"
  [ -n "$FW_VER" ] && say "   2. apt-get install --allow-downgrades $FW_SPEC   (GPU firmware $WANT_GPU_HASH)"
  [ "$NEED_EE" -eq 1 ] && say "   2b. apt-get install $EE_SPEC, then systemctl mask rpi-eeprom-update.service (no automatic EEPROM updates)"
  [ -n "$IMG" ]    && say "   3. rpi-eeprom-update -d -f pieeprom-$WANT_BOOT_DATE.bin   (written at the next reboot; keeps the board's EEPROM config)"
  exit 0
fi

# ---- apply -------------------------------------------------------------------------------------------------
BK="/var/backups/$NAME/$(date +%Y%m%dT%H%M%S)"; $SUDO mkdir -p "$BK"
say "== backup -> $BK"
{ vcgencmd version; vcgencmd bootloader_version; uname -a; } 2>&1 | $SUDO tee "$BK/versions.txt" >/dev/null
$SUDO sh -c "rpi-eeprom-config > '$BK/eeprom_config.txt' 2>&1" || true
$SUDO cp -a /boot/firmware/config.txt /boot/firmware/cmdline.txt "$BK/"
dpkg -l | $SUDO tee "$BK/dpkg_list.txt" >/dev/null

if [ -n "$FW_VER" ]; then
  case "$FW_SPEC" in /*) $SUDO cp "$FW_SPEC" "$BK/"; FW_SPEC="$BK/$(basename "$FW_SPEC")" ;; esac
  say "== install $FW_SPEC"
  $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "$FW_SPEC"
fi
if [ -n "$IMG" ]; then
  $SUDO cp "$IMG" "$BK/"
  if [ "$NEED_EE" -eq 1 ]; then
    case "$EE_SPEC" in /*) $SUDO cp "$EE_SPEC" "$BK/"; EE_SPEC="$BK/$(basename "$EE_SPEC")" ;; esac
    say "== install $EE_SPEC (automatic EEPROM updates masked)"
    # mask first, so the package's own postinst/boot service cannot move the EEPROM on its own
    $SUDO systemctl mask rpi-eeprom-update.service >/dev/null 2>&1 || true
    $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y "$EE_SPEC"
    $SUDO systemctl mask rpi-eeprom-update.service
  fi
  say "== stage bootloader $WANT_BOOT_DATE"
  # -d: keep the EEPROM config already on the board (BOOT_ORDER etc.)
  $SUDO rpi-eeprom-update -d -f "$BK/$(basename "$IMG")"
fi
say; say "DONE. Reboot:  sudo reboot     then:  $0 --verify"
