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
for c in vcgencmd apt-get dpkg-deb; do command -v "$c" >/dev/null || die "$c missing"; done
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
FW_PKG=""; FW_VER=""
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
  [ -n "$FW_VER" ] || die "no $FW_PKG version offered by apt carries GPU firmware $WANT_GPU_HASH; nothing changed"
  # refuse if installing it would change the kernel
  sim="$(apt-get install -s --allow-downgrades "$FW_PKG=$FW_VER" 2>&1)"
  printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | sed 's/^/   apt would: /'
  if printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | grep -qE 'linux-(image|headers|kbuild)'; then
    die "installing $FW_PKG=$FW_VER would also change the kernel packages; stopping"; fi
fi

# ---- find pieeprom-2025-05-08.bin --------------------------------------------------------------------------
# rpi-eeprom (rpi-eeprom-update, the images) was never installed on M1/M6, which is why their
# bootloaders stayed at 2022. If missing, install the rpi-eeprom version that ships the 2025-05-08 image
# and mask rpi-eeprom-update.service, which would otherwise update the EEPROM to the package's newest
# image at the next boot -- past 2025-05-08 and away from the fleet.
IMG=""; EE_VER=""; NEED_EE=0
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
      if [ -n "$f" ]; then IMG="$f"; EE_VER="$v"; say "   $v  MATCH"; break; else say "   $v  no"; fi
    done
  fi
  [ -n "$IMG" ] || die "pieeprom-$WANT_BOOT_DATE.bin not found locally or in any rpi-eeprom apt offers; nothing changed"
  say "   image: $IMG"
  if [ "$NEED_EE" -eq 1 ]; then
    sim="$(apt-get install -s "rpi-eeprom=$EE_VER" 2>&1)"
    printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | sed 's/^/   apt would: /'
    if printf '%s\n' "$sim" | grep -E '^(Inst|Remv)' | grep -qE 'linux-(image|headers|kbuild)|raspi-firmware'; then
      die "installing rpi-eeprom=$EE_VER would also change kernel/firmware packages; stopping"; fi
  fi
fi

if [ -z "$FW_VER" ] && [ -z "$IMG" ]; then say "nothing to do"; verify; exit $?; fi

if [ "$MODE" = plan ]; then
  say; say "== dry run: nothing changed. With --apply this would:"
  say "   1. back up versions, EEPROM config, config.txt, cmdline.txt, dpkg -l to /var/backups/$NAME/<time>"
  [ -n "$FW_VER" ] && say "   2. apt-get install --allow-downgrades $FW_PKG=$FW_VER   (GPU firmware $WANT_GPU_HASH)"
  [ "$NEED_EE" -eq 1 ] && say "   2b. apt-get install rpi-eeprom=$EE_VER, then systemctl mask rpi-eeprom-update.service (no automatic EEPROM updates)"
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
  say "== install $FW_PKG=$FW_VER"
  $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "$FW_PKG=$FW_VER"
fi
if [ -n "$IMG" ]; then
  $SUDO cp "$IMG" "$BK/"
  if [ "$NEED_EE" -eq 1 ]; then
    say "== install rpi-eeprom=$EE_VER (automatic EEPROM updates masked)"
    # mask first, so the package's own postinst/boot service cannot move the EEPROM on its own
    $SUDO systemctl mask rpi-eeprom-update.service >/dev/null 2>&1 || true
    $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y "rpi-eeprom=$EE_VER"
    $SUDO systemctl mask rpi-eeprom-update.service
  fi
  say "== stage bootloader $WANT_BOOT_DATE"
  # -d: keep the EEPROM config already on the board (BOOT_ORDER etc.)
  $SUDO rpi-eeprom-update -d -f "$BK/$(basename "$IMG")"
fi
say; say "DONE. Reboot:  sudo reboot     then:  $0 --verify"
