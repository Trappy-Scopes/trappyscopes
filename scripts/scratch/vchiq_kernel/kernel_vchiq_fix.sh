#!/usr/bin/env bash
# kernel_vchiq_fix.sh -- move one scope (Pi 4, Raspberry Pi OS Bookworm) to a kernel that has the VideoCore
# message-queue fix (linux PR #7761, merge 80cef20d98eb, rpi-6.18.y), WITHOUT reflashing: rpi-update pinned to
# one rpi-firmware commit, so every scope gets byte-identical kernel + GPU firmware.
#
# Why: the fleet's 6.12.47 (and every Bookworm apt kernel, up to 6.12.119 on 1 Dec 2026) has the race in which
# vc-sm-cma loses VideoCore messages ("vc_sm_cma_vchi_rx_ack: received response ..., throw away"); after 14
# losses the VideoCore stops serving the camera ISP. Bookworm apt will never ship 6.18.
#
# Pinned target (checked 2026-12-18): rpi-firmware 213a90da0983 "kernel: Bump to 6.18.68" (14 Dec 2026),
# kernel git_hash 04e2f7d34355, which contains the fix merge. Also carries the Pi 4 start4.elf fixes of
# 25 Nov - 2 Dec (SD reads, RNG stall).
#
# Run ON the scope, test scope first (M5), the rest only after it has run clean:
#   ./kernel_vchiq_fix.sh             # dry run: checks, shows what would change, changes nothing
#   ./kernel_vchiq_fix.sh --apply     # backup, apt holds, rpi-update <commit>; then: sudo reboot
#   ./kernel_vchiq_fix.sh --verify    # after the reboot: kernel, firmware, camera, vchiq fingerprints
#   ./kernel_vchiq_fix.sh --rollback  # restore /boot/firmware from the backup, drop the holds; then reboot
#
# What --apply changes:
#   - /boot/firmware: kernel*.img, start*.elf/fixup*.dat, dtbs and overlays from the pinned commit
#     (config.txt and cmdline.txt are NOT touched by rpi-update);
#   - /lib/modules/6.18.68-v8+ is added (the 6.12 modules stay, for rollback);
#   - apt-mark hold on the kernel/firmware packages, so `apt upgrade` cannot put a 6.12 kernel back.
# The bootloader EEPROM is not touched. Backups: /var/backups/kernel_vchiq_fix/<timestamp>/.
# Exit codes: 0 ok, 1 error or mismatch, 2 usage.

set -euo pipefail

COMMIT=213a90da0983
WANT_KERNEL=6.18.68-v8+
FIX_NOTE="linux PR #7761 (merge 80cef20d98eb)"
NAME=kernel_vchiq_fix
HOLD_PKGS="raspi-firmware linux-image-rpi-v8 linux-image-rpi-2712 linux-headers-rpi-v8 linux-headers-rpi-2712"

MODE=plan; FORCE_BUSY=0
for a in "$@"; do case "$a" in
  --apply) MODE=apply ;; --verify) MODE=verify ;; --rollback) MODE=rollback ;; --force-busy) FORCE_BUSY=1 ;;
  -h|--help) sed -n 2,30p "$0"; exit 0 ;; *) echo "unknown argument: $a" >&2; exit 2 ;; esac; done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
HERE="$(cd "$(dirname "$0")" && pwd)"
VCHIQ_CHECK="$HERE/../../debug/vchiq_check.sh"

installed_pkgs() { for p in $HOLD_PKGS; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' && echo "$p"; done; }

busy_check() {
  [ "$FORCE_BUSY" -eq 1 ] && return 0
  if pgrep -af "trappyscope|startup\.py|capture|rpicam|libcamera" >/dev/null 2>&1; then
    pgrep -af "trappyscope|startup\.py|capture|rpicam|libcamera" | head -5 >&2
    die "a recording/camera process seems to be running (close the experiment first; --force-busy only if sure)"
  fi
}

# ---- verify ------------------------------------------------------------------------------------------------
if [ "$MODE" = verify ]; then
  bad=0
  say "== verify on $(hostname)"
  k="$(uname -r)"
  if [ "$k" = "$WANT_KERNEL" ]; then say "  ok       kernel        $k"; else say "  MISMATCH kernel        have $k, want $WANT_KERNEL"; bad=1; fi
  say "  info     gpu firmware  $(vcgencmd version | sed -n '1p;3p' | tr '\n' ' ')"
  say "  info     bootloader    $(vcgencmd bootloader_version | head -1)"
  held="$(apt-mark showhold | tr '\n' ' ')"; say "  info     apt holds     ${held:-none}"
  if command -v rpicam-hello >/dev/null; then
    if rpicam-hello --list-cameras 2>&1 | grep -q imx477; then say "  ok       camera        imx477 listed"
    else say "  MISMATCH camera        imx477 not listed by rpicam-hello --list-cameras"; bad=1; fi
  fi
  if dmesg 2>/dev/null | grep -qiE 'vc_sm_cma.*throw away'; then say "  WARNING  vc_sm_cma 'throw away' already in dmesg this boot"; fi
  [ -x "$VCHIQ_CHECK" ] && { say "== vchiq_check.sh"; "$VCHIQ_CHECK" || true; }
  [ "$bad" -eq 0 ] && say "OK: running the pinned kernel with $FIX_NOTE" || say "NOT OK"
  exit "$bad"
fi

# ---- rollback ----------------------------------------------------------------------------------------------
if [ "$MODE" = rollback ]; then
  last="$(ls -1d /var/backups/$NAME/*/ 2>/dev/null | tail -1 || true)"
  [ -n "$last" ] && [ -f "$last/boot_firmware.tar" ] || die "no backup under /var/backups/$NAME"
  busy_check
  say "== restore /boot/firmware from $last"
  $SUDO tar -xpf "$last/boot_firmware.tar" -C /
  # shellcheck disable=SC2046
  $SUDO apt-mark unhold $(cat "$last/held_by_us.txt" 2>/dev/null) >/dev/null 2>&1 || true
  say "DONE. Reboot:  sudo reboot     then check:  uname -r   (expect $(cat "$last/uname_before.txt" 2>/dev/null))"
  exit 0
fi

# ---- preflight (plan and apply) ----------------------------------------------------------------------------
say "== preflight on $(hostname)"
grep -q "Raspberry Pi 4" /proc/device-tree/model || die "not a Pi 4"
[ "$(. /etc/os-release; echo "$VERSION_CODENAME")" = bookworm ] || die "not Raspberry Pi OS Bookworm"
[ -d /boot/firmware ] || die "/boot/firmware missing"
busy_check
[ "$(df -Pm / | awk 'NR==2{print $4}')" -ge 1500 ] || die "under 1500 MB free on /"
[ "$(df -Pm /boot/firmware | awk 'NR==2{print $4}')" -ge 150 ] || die "under 150 MB free on /boot/firmware"
curl -fsS -o /dev/null -m 20 "https://github.com/raspberrypi/rpi-firmware/commit/$COMMIT" \
  || die "cannot reach github.com/raspberrypi/rpi-firmware (rpi-update downloads from there)"
say "   kernel now     $(uname -r)        target $WANT_KERNEL (rpi-firmware $COMMIT, $FIX_NOTE)"
say "   gpu firmware   $(vcgencmd version | sed -n '1p' )"
say "   config.txt     $(grep -E '^\s*(kernel|arm_64bit|auto_initramfs|initramfs)\b' /boot/firmware/config.txt | tr '\n' ' ' || true)"
grep -qE '^\s*kernel=' /boot/firmware/config.txt && die "config.txt sets kernel= explicitly; check it by hand before rpi-update"
PKGS="$(installed_pkgs | tr '\n' ' ')"
say "   apt holds to add: ${PKGS:-none}"

if [ "$MODE" = plan ]; then
  say; say "== dry run: nothing changed. With --apply this would:"
  say "   1. back up /boot/firmware (tar), uname, vcgencmd versions, dpkg -l to /var/backups/$NAME/<time>"
  say "   2. apt-mark hold ${PKGS:-(nothing installed to hold)}"
  say "   3. install rpi-update if missing, then: SKIP_WARNING=1 rpi-update $COMMIT"
  say "   then you reboot and run --verify"
  exit 0
fi

# ---- apply -------------------------------------------------------------------------------------------------
BK="/var/backups/$NAME/$(date +%Y%m%dT%H%M%S)"; $SUDO mkdir -p "$BK"
say "== backup -> $BK"
$SUDO tar -cpf "$BK/boot_firmware.tar" -C / boot/firmware
uname -r | $SUDO tee "$BK/uname_before.txt" >/dev/null
{ vcgencmd version; vcgencmd bootloader_version; } 2>&1 | $SUDO tee "$BK/versions_before.txt" >/dev/null
dpkg -l | $SUDO tee "$BK/dpkg_list.txt" >/dev/null
echo "$PKGS" | $SUDO tee "$BK/held_by_us.txt" >/dev/null

if [ -n "$PKGS" ]; then
  say "== apt-mark hold $PKGS"
  # shellcheck disable=SC2086
  $SUDO apt-mark hold $PKGS >/dev/null
fi
command -v rpi-update >/dev/null || { say "== install rpi-update"; $SUDO apt-get install -y rpi-update; }

say "== rpi-update $COMMIT"
$SUDO env SKIP_WARNING=1 rpi-update "$COMMIT"
[ -d "/lib/modules/$WANT_KERNEL" ] || die "/lib/modules/$WANT_KERNEL missing after rpi-update; do not reboot, run --rollback"

say; say "DONE. Reboot:  sudo reboot     then:  $0 --verify"
say "Rollback if needed:  $0 --rollback  (restores /boot/firmware; the 6.12 modules are still installed)"
