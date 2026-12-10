#!/usr/bin/env bash
# converge_boot_firmware.sh -- bring one Raspberry Pi 4 scope to the same kernel, GPU firmware and
# bootloader (EEPROM) as a reference scope. Written for M1 (older on all three); valid for M6 (old bootloader).
# Original by another agent; kernel made opt-in and holds made opt-in Dec 2026.
#
# Two steps, both run ON a scope:
#   1. On the reference scope (M2):   ./converge_boot_firmware.sh --snapshot > M2.target
#   2. Copy M2.target to the scope to fix, then
#        ./converge_boot_firmware.sh --target M2.target            # dry run: prints the plan, changes nothing
#        ./converge_boot_firmware.sh --target M2.target --apply    # does it, then asks you to reboot
#        (reboot; the EEPROM update is applied by the bootloader at that reboot)
#        ./converge_boot_firmware.sh --target M2.target --verify   # after the reboot
#
# Versions are copied from the reference scope's package database, never from "latest": today's apt
# would give kernel 6.12.115, not the fleet's 6.12.47 (relevant only with --with-kernel).  Does not use rpi-update (unstable firmware).
# Does not touch config.txt, cmdline.txt, the data drive, ~/.local or the network.
# Backups go to /var/backups/converge_boot_firmware/<timestamp> (root-owned, not the home folder).
#
# Default (Dec 2026): GPU firmware, rpi-eeprom and the bootloader only. The kernel is LEFT ALONE: the
# fleet's 6.12.47 still has the vchiq message-queue race (linux PR #7761), so the whole fleet moves to a
# fixed kernel together later rather than M1 being pinned to the buggy one now.
#   --with-kernel   also install the reference kernel (the original behaviour)
#   --hold          apt-mark hold what was installed (off by default: a hold would block that later update)
#
# Exit codes: 0 ok / in sync, 1 error or mismatch, 2 usage.

set -euo pipefail

MODE=plan; TARGET=""; REBOOT=0; FORCE_BUSY=0; WITH_KERNEL=0; HOLD=0
while [ $# -gt 0 ]; do
  case "$1" in
    --snapshot) MODE=snapshot ;;
    --target)   TARGET="${2:?--target needs a file}"; shift ;;
    --apply)    MODE=apply ;;
    --verify)   MODE=verify ;;
    --reboot)   REBOOT=1 ;;
    --force-busy) FORCE_BUSY=1 ;;
    --with-kernel) WITH_KERNEL=1 ;;
    --hold)     HOLD=1 ;;
    -h|--help)  sed -n 2,28p "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

say()  { printf '%s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"

# ---- what this host runs ---------------------------------------------------------------------------------
kernel_pkg()   { dpkg -S "/lib/modules/$(uname -r)/kernel" 2>/dev/null | head -1 | cut -d: -f1 || true; }
fw_pkg()       { dpkg -S /boot/firmware/start4.elf 2>/dev/null | head -1 | cut -d: -f1 || true; }
pkg_ver()      { dpkg-query -W -f='${Version}' "$1" 2>/dev/null || true; }
gpu_fw()       { vcgencmd version 2>/dev/null | sed -n '1p;3p' | tr '\n' ' ' | sed 's/ *$//' || true; }
boot_ver()     { vcgencmd bootloader_version 2>/dev/null | sed -n '1,2p' | tr '\n' ' ' | sed 's/ *$//' || true; }
# date of the running bootloader, "2025-05-08" (vcgencmd prints e.g. "2025/05/08 11:08:56")
boot_date()    { vcgencmd bootloader_version 2>/dev/null | head -1 | awk '{print $1}' | tr / - || true; }
fw_date_hash() { vcgencmd version 2>/dev/null | sed -n '1p;2p' | tr '\n' ' ' || true; }

snapshot() {
  local kp fp
  kp="$(kernel_pkg)"; fp="$(fw_pkg)"
  # the meta-package that pulls the kernel in (linux-image-rpi-v8) keeps later upgrades coherent
  echo "# converge_boot_firmware snapshot of $(hostname) at $(date -Is)"
  echo "REF_HOST=$(hostname)"
  echo "REF_KERNEL_RELEASE=$(uname -r)"
  echo "REF_KERNEL_PKG=$kp"
  echo "REF_KERNEL_PKG_VER=$(pkg_ver "$kp")"
  for m in linux-image-rpi-v8 linux-headers-rpi-v8 raspi-firmware raspberrypi-kernel raspberrypi-bootloader; do
    v="$(pkg_ver "$m")"; [ -n "$v" ] && echo "REF_PKG_${m//-/_}=$v"
  done
  echo "REF_FW_PKG=$fp"
  echo "REF_FW_PKG_VER=$(pkg_ver "$fp")"
  echo "REF_RPI_EEPROM_VER=$(pkg_ver rpi-eeprom)"
  echo "REF_BOOT_DATE=$(boot_date)"
  echo "REF_BOOT_VERSION=$(vcgencmd bootloader_version 2>/dev/null | sed -n '2p' | awk '{print $2}')"
  echo "REF_GPU_FW=$(vcgencmd version 2>/dev/null | sed -n '1,2p' | tr '\n' ' ' | sed 's/ *$//')"
  echo "REF_MODEL=$(tr -d '\0' < /proc/device-tree/model)"
  echo "REF_OS=$(. /etc/os-release; echo "$VERSION_CODENAME")"
}

[ "$MODE" = snapshot ] && { snapshot; exit 0; }
[ -n "$TARGET" ] && [ -f "$TARGET" ] || die "give --target <file> made by --snapshot on the reference scope"
# shellcheck disable=SC1090
. "$TARGET"
: "${REF_KERNEL_PKG:?target file lacks REF_KERNEL_PKG}" "${REF_KERNEL_PKG_VER:?}" "${REF_FW_PKG:?}" "${REF_FW_PKG_VER:?}" \
  "${REF_RPI_EEPROM_VER:?}" "${REF_BOOT_DATE:?}" "${REF_KERNEL_RELEASE:?}"

# ---- verify ------------------------------------------------------------------------------------------------
if [ "$MODE" = verify ]; then
  bad=0
  chk() { # name have want
    if [ "$2" = "$3" ]; then printf '  ok       %-14s %s\n' "$1" "$2"
    else printf '  MISMATCH %-14s have %s, want %s\n' "$1" "$2" "$3"; bad=1; fi; }
  say "verify $(hostname) against $REF_HOST"
  if [ "$WITH_KERNEL" -eq 1 ]; then
    chk kernel      "$(uname -r)"          "$REF_KERNEL_RELEASE"
    chk kernel-pkg  "$(pkg_ver "$(kernel_pkg)")" "$REF_KERNEL_PKG_VER"
  else say "  skipped  kernel         $(uname -r) (left alone; --with-kernel to compare)"; fi
  chk fw-pkg      "$(pkg_ver "$(fw_pkg)")"     "$REF_FW_PKG_VER"
  chk gpu-fw      "$(vcgencmd version 2>/dev/null | sed -n '1,2p' | tr '\n' ' ' | sed 's/ *$//')" "$REF_GPU_FW"
  chk bootloader  "$(boot_date)"         "$REF_BOOT_DATE"
  chk boot-hash   "$(vcgencmd bootloader_version 2>/dev/null | sed -n '2p' | awk '{print $2}')" "$REF_BOOT_VERSION"
  [ "$bad" -eq 0 ] && say "in sync" || say "NOT in sync"
  exit "$bad"
fi

# ---- preflight (plan and apply) ----------------------------------------------------------------------------
say "== preflight on $(hostname)"
grep -q "Raspberry Pi 4" /proc/device-tree/model || die "not a Pi 4: $(tr -d '\0' < /proc/device-tree/model)"
[ "$(. /etc/os-release; echo "$VERSION_CODENAME")" = "$REF_OS" ] || die "OS is not $REF_OS"
command -v vcgencmd >/dev/null || die "vcgencmd missing"
command -v rpi-eeprom-update >/dev/null || die "rpi-eeprom-update missing (apt install rpi-eeprom)"
if [ "$FORCE_BUSY" -eq 0 ] && pgrep -af "trappyscope|startup\.py|capture|rpicam|libcamera" >/dev/null 2>&1; then
  pgrep -af "trappyscope|startup\.py|capture|rpicam|libcamera" | head -5 >&2
  die "something that looks like a recording/camera process is running (use --force-busy only if you are sure)"
fi
root_free_mb=$(df -Pm / | awk 'NR==2{print $4}'); boot_free_mb=$(df -Pm /boot/firmware | awk 'NR==2{print $4}')
[ "$root_free_mb" -ge 1500 ] || die "only ${root_free_mb} MB free on /; need 1500 (the scopes with a full root also hold the unmounted-share problem)"
[ "$boot_free_mb" -ge 150 ]  || die "only ${boot_free_mb} MB free on /boot/firmware; need 150"

HAVE_K="$(pkg_ver "$(kernel_pkg)")"; HAVE_F="$(pkg_ver "$(fw_pkg)")"; HAVE_E="$(pkg_ver rpi-eeprom)"
say "   host          have                                   want ($REF_HOST)"
say "   kernel        $(uname -r) / ${HAVE_K}      $REF_KERNEL_RELEASE / ${REF_KERNEL_PKG_VER}"
say "   firmware pkg  ${HAVE_F}                       ${REF_FW_PKG_VER}"
say "   gpu firmware  $(fw_date_hash)           $REF_GPU_FW"
say "   bootloader    $(boot_date)                $REF_BOOT_DATE"
say "   rpi-eeprom    ${HAVE_E}                      ${REF_RPI_EEPROM_VER}"

PKGS=("${REF_FW_PKG}=${REF_FW_PKG_VER}" "rpi-eeprom=${REF_RPI_EEPROM_VER}")
[ "$WITH_KERNEL" -eq 1 ] && PKGS=("${REF_KERNEL_PKG}=${REF_KERNEL_PKG_VER}" "${PKGS[@]}")
PKG_NAMES=(); for spec in "${PKGS[@]}"; do PKG_NAMES+=("${spec%%=*}"); done
[ "$WITH_KERNEL" -eq 1 ] || say "   kernel        NOT changed (default; --with-kernel to include it)"

$SUDO apt-get update -qq
for spec in "${PKGS[@]}"; do
  p="${spec%%=*}"; v="${spec#*=}"
  if apt-cache madison "$p" | awk '{print $3}' | grep -qxF "$v"; then say "   available     $spec"
  else die "$spec is no longer offered by apt; stop here, do not fall back to a newer kernel"; fi
done
# meta packages (linux-image-rpi-v8 etc.) must not drag the kernel forward when we install the pinned one
HOLD_META=""; if [ "$WITH_KERNEL" -eq 1 ]; then for m in linux-image-rpi-v8 linux-headers-rpi-v8; do
  v="$(pkg_ver "$m")"; [ -n "$v" ] && HOLD_META="$HOLD_META $m"; done; fi

if [ "$MODE" = plan ]; then
  say; say "== dry run: nothing changed. With --apply this would:"
  say "   1. back up bootloader config, config.txt, cmdline.txt, package list to /var/backups/converge_boot_firmware/<time>"
  say "   2. apt-get install --allow-downgrades ${PKGS[*]}"
  if [ "$HOLD" -eq 1 ]; then say "   3. apt-mark hold ${PKG_NAMES[*]}$HOLD_META"
  else say "   3. no apt-mark hold (default; --hold to add one)"; fi
  say "   4. stage the ${REF_BOOT_DATE} bootloader image with rpi-eeprom-update -d -f (applied at reboot; keeps the EEPROM config)"
  exit 0
fi

# ---- apply -------------------------------------------------------------------------------------------------
BK="/var/backups/converge_boot_firmware/$(date +%Y%m%dT%H%M%S)"
$SUDO mkdir -p "$BK"
say "== backup -> $BK"
{ vcgencmd version; vcgencmd bootloader_version; uname -a; } 2>&1 | $SUDO tee "$BK/versions.txt" >/dev/null
$SUDO sh -c "rpi-eeprom-config > '$BK/eeprom_config.txt' 2>&1" || true
vcgencmd bootloader_config 2>&1 | $SUDO tee "$BK/bootloader_config.txt" >/dev/null || true
$SUDO cp -a /boot/firmware/config.txt /boot/firmware/cmdline.txt "$BK/"
dpkg -l | $SUDO tee "$BK/dpkg_list.txt" >/dev/null
EEPROM_CFG_BEFORE="$(rpi-eeprom-config 2>/dev/null | grep -v '^#' | grep -v '^$' | sort || true)"

say "== install pinned: ${PKGS[*]}"
$SUDO apt-mark unhold "${PKG_NAMES[@]}" >/dev/null 2>&1 || true
$SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "${PKGS[@]}"
if [ "$HOLD" -eq 1 ]; then
  # shellcheck disable=SC2086
  $SUDO apt-mark hold "${PKG_NAMES[@]}" $HOLD_META >/dev/null
  say "   held: ${PKG_NAMES[*]}$HOLD_META"
fi

say "== stage bootloader $REF_BOOT_DATE"
IMG=""
for d in default stable latest; do
  f="/lib/firmware/raspberrypi/bootloader-2711/$d/pieeprom-${REF_BOOT_DATE}.bin"
  [ -f "$f" ] && { IMG="$f"; break; }
done
[ -n "$IMG" ] || die "no pieeprom-${REF_BOOT_DATE}.bin under /lib/firmware/raspberrypi/bootloader-2711 after installing rpi-eeprom=${REF_RPI_EEPROM_VER}; kernel/firmware are installed, bootloader NOT staged"
say "   image: $IMG"
if [ "$(boot_date)" = "$REF_BOOT_DATE" ]; then say "   bootloader already $REF_BOOT_DATE; nothing to stage"
else
  # -d: use the EEPROM config already on the board (BOOT_ORDER etc.) rather than the image's defaults
  $SUDO rpi-eeprom-update -d -f "$IMG"
  say "   staged; the bootloader writes itself on the next reboot"
fi
EEPROM_CFG_AFTER="$(rpi-eeprom-config 2>/dev/null | grep -v '^#' | grep -v '^$' | sort || true)"
[ "$EEPROM_CFG_BEFORE" = "$EEPROM_CFG_AFTER" ] || say "   NOTE: EEPROM config text differs from before (compare $BK/eeprom_config.txt)"

say
say "DONE. Reboot required:  sudo reboot"
say "Then run:  $0 --target $TARGET --verify$([ "$WITH_KERNEL" -eq 1 ] && echo " --with-kernel")"
if [ "$REBOOT" -eq 1 ]; then say "rebooting in 10 s (Ctrl-C to cancel)"; sleep 10; $SUDO reboot; fi
