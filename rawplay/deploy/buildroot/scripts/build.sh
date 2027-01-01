#!/bin/sh
# Build the appliance image with one command per board. Fetches and pins
# Buildroot, adds this br2-external tree, loads the defconfig and builds.
#
# usage: scripts/build.sh BOARD [VARIANT]
#   BOARD   qemu | orangepi_zero2w
#   VARIANT release (default), debug, pcm5102a, pcm5102a-debug
#
# results:
#   qemu                       -> build/qemu/images/{Image,disk.img}
#   orangepi_zero2w            -> build/orangepi_zero2w/images/sdcard.img
#   orangepi_zero2w debug      -> build/orangepi_zero2w-debug/images/sdcard.img
#   orangepi_zero2w pcm5102a   -> build/orangepi_zero2w-pcm5102a/images/sdcard.img
#   orangepi_zero2w pcm5102a-debug
#                              -> build/orangepi_zero2w-pcm5102a-debug/images/sdcard.img
set -eu

# Pinned release. 2026.08.1 is the current stable bugfix release of 2026.08
# (2026.11 is still -rc). Not the 2026.02 LTS because its weston 15 is the
# first in this range with the headless backend's --fake-seat; weston 14 has
# no seat at all and breaks weston-touch/Electron. See br2-external
# configs and README.md.
BR_VERSION=2026.08.1
BR_URL="https://buildroot.org/downloads/buildroot-${BR_VERSION}.tar.gz"
BR_SHA256=38a6c152490096018720a9ade379ee1e571c9bf5f93a3657a166566945a98b0d

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/.." && pwd)
EXTERNAL="$ROOT/br2-external"
BUILD="$ROOT/build"
DL="$BUILD/downloads"
SRC="$BUILD/buildroot-$BR_VERSION"

[ $# -ge 1 ] || { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
BOARD=$1
VARIANT=${2:-release}

case "$BOARD" in
    qemu)
        DEFCONFIG=qemu_aarch64_virt_defconfig
        OUT="$BUILD/qemu"
        ;;
    orangepi_zero2w)
        case "$VARIANT" in
            release)
                DEFCONFIG=orangepi_zero2w_defconfig
                OUT="$BUILD/orangepi_zero2w"
                ;;
            debug)
                DEFCONFIG=orangepi_zero2w_debug_defconfig
                OUT="$BUILD/orangepi_zero2w-debug"
                ;;
            pcm5102a)
                DEFCONFIG=orangepi_zero2w_pcm5102a_defconfig
                OUT="$BUILD/orangepi_zero2w-pcm5102a"
                ;;
            pcm5102a-debug|debug-pcm5102a)
                DEFCONFIG=orangepi_zero2w_pcm5102a_debug_defconfig
                OUT="$BUILD/orangepi_zero2w-pcm5102a-debug"
                ;;
            *)
                echo "unknown variant: $VARIANT (release | debug | pcm5102a | pcm5102a-debug)" >&2
                exit 2
                ;;
        esac
        ;;
    *)
        echo "unknown board: $BOARD (qemu | orangepi_zero2w)" >&2
        exit 2
        ;;
esac

mkdir -p "$BUILD" "$DL"
if [ ! -d "$SRC" ]; then
    if [ ! -f "$DL/buildroot-$BR_VERSION.tar.gz" ]; then
        echo "build: fetching Buildroot $BR_VERSION"
        curl -fL -o "$DL/buildroot-$BR_VERSION.tar.gz" "$BR_URL"
    fi
    echo "$BR_SHA256  $DL/buildroot-$BR_VERSION.tar.gz" | sha256sum -c - >/dev/null
    tar -xzf "$DL/buildroot-$BR_VERSION.tar.gz" -C "$BUILD"
fi

# Local patches against the pinned Buildroot tree. They live here and not in
# the br2-external tree because they change Buildroot's own Kconfig (see
# buildroot-patches/). Idempotent: a patch that is already applied is skipped
# via its reverse dry-run, so an existing build tree is brought up to date as
# well.
for p in "$ROOT"/buildroot-patches/*.patch; do
    [ -e "$p" ] || continue
    if patch -d "$SRC" -p1 -N -r - --dry-run -R <"$p" >/dev/null 2>&1; then
        echo "build: patch already applied: $(basename "$p")"
    elif patch -d "$SRC" -p1 -N -r - <"$p"; then
        echo "build: applied $(basename "$p")"
    else
        echo "build: failed to apply $(basename "$p")" >&2
        exit 1
    fi
done

echo "build: $BOARD ($VARIANT) -> $OUT"
make -C "$SRC" O="$OUT" BR2_EXTERNAL="$EXTERNAL" "$DEFCONFIG"
make -C "$SRC" O="$OUT" BR2_EXTERNAL="$EXTERNAL" -j"$(nproc)"

echo
echo "build: done. images in $OUT/images:"
ls -la "$OUT/images" | sed 's/^/  /'
if [ "$BOARD" = orangepi_zero2w ]; then
    echo "build: flash with scripts/flash.sh $OUT/images/sdcard.img /dev/sdX"
else
    echo "build: run with scripts/run-qemu.sh, measure with scripts/boottime.sh qemu"
fi
