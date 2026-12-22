#!/bin/sh
# RTL-SDR on the Brick (Trimui Brick / Knulli) - simple receive menu for comparing antennas
# Assumes rtl_* tools in ./bin and libraries in ./lib next to this script.
DIR="$(cd "$(dirname "$0")" && pwd)"
export LD_LIBRARY_PATH="$DIR/lib:$LD_LIBRARY_PATH"
BIN="$DIR/bin"
OUT="$DIR/results"
mkdir -p "$OUT"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "=== RTL-SDR Brick ==="
echo "USB:"
ls /dev/bus/usb/*/* 2>/dev/null || echo "  no /dev/bus/usb - dongle not plugged in or no USB host"
for d in /sys/bus/usb/devices/*/idVendor; do
  v=$(cat "$d" 2>/dev/null); p=$(cat "$(dirname "$d")/idProduct" 2>/dev/null)
  [ -n "$v" ] && echo "  USB $v:$p"
done
echo
echo "1) rtl_test -t        (is the dongle alive)"
echo "2) MeshCore 869.618   (rtl_power 869.3-869.9 MHz, 60 s)"
echo "3) Scan 860-880 MHz   (rtl_power, 60 s)"
echo "4) Scan 430-440 MHz   (rtl_power, 60 s)"
echo "5) FM 88-108 MHz      (rtl_power, 30 s)"
printf "Choice [1-5]: "
read CH
case "$CH" in
  1) "$BIN/rtl_test" -t ;;
  2) F="$OUT/meshcore-$STAMP.csv"; echo "Saving: $F"; "$BIN/rtl_power" -f 869.3M:869.9M:1k -g 40 -i 5 -e 60 "$F"; echo "Done: $F" ;;
  3) F="$OUT/scan868-$STAMP.csv"; echo "Saving: $F"; "$BIN/rtl_power" -f 860M:880M:10k -g 40 -i 5 -e 60 "$F"; echo "Done: $F" ;;
  4) F="$OUT/scan433-$STAMP.csv"; echo "Saving: $F"; "$BIN/rtl_power" -f 430M:440M:5k -g 40 -i 5 -e 60 "$F"; echo "Done: $F" ;;
  5) F="$OUT/fm-$STAMP.csv"; echo "Saving: $F"; "$BIN/rtl_power" -f 88M:108M:100k -g 40 -i 3 -e 30 "$F"; echo "Done: $F" ;;
  *) echo "Unknown choice" ;;
esac
echo "Enter = exit"; read _
