#!/bin/sh
# RTL-SDR na cegle (Trimui Brick / Knulli) - proste menu odbioru do porownywania anten
# Zaklada narzedzia rtl_* w ./bin i biblioteki w ./lib obok tego skryptu.
DIR="$(cd "$(dirname "$0")" && pwd)"
export LD_LIBRARY_PATH="$DIR/lib:$LD_LIBRARY_PATH"
BIN="$DIR/bin"
OUT="$DIR/wyniki"
mkdir -p "$OUT"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "=== RTL-SDR cegla ==="
echo "USB:"
ls /dev/bus/usb/*/* 2>/dev/null || echo "  brak /dev/bus/usb - dongle niepodpiety albo brak USB host"
for d in /sys/bus/usb/devices/*/idVendor; do
  v=$(cat "$d" 2>/dev/null); p=$(cat "$(dirname "$d")/idProduct" 2>/dev/null)
  [ -n "$v" ] && echo "  USB $v:$p"
done
echo
echo "1) rtl_test -t        (czy dongle zyje)"
echo "2) MeshCore 869.618   (rtl_power 869.3-869.9 MHz, 60 s)"
echo "3) Skan 860-880 MHz   (rtl_power, 60 s)"
echo "4) Skan 430-440 MHz   (rtl_power, 60 s)"
echo "5) FM 88-108 MHz      (rtl_power, 30 s)"
printf "Wybor [1-5]: "
read CH
case "$CH" in
  1) "$BIN/rtl_test" -t ;;
  2) F="$OUT/meshcore-$STAMP.csv"; echo "Zapis: $F"; "$BIN/rtl_power" -f 869.3M:869.9M:1k -g 40 -i 5 -e 60 "$F"; echo "Gotowe: $F" ;;
  3) F="$OUT/skan868-$STAMP.csv"; echo "Zapis: $F"; "$BIN/rtl_power" -f 860M:880M:10k -g 40 -i 5 -e 60 "$F"; echo "Gotowe: $F" ;;
  4) F="$OUT/skan433-$STAMP.csv"; echo "Zapis: $F"; "$BIN/rtl_power" -f 430M:440M:5k -g 40 -i 5 -e 60 "$F"; echo "Gotowe: $F" ;;
  5) F="$OUT/fm-$STAMP.csv"; echo "Zapis: $F"; "$BIN/rtl_power" -f 88M:108M:100k -g 40 -i 3 -e 30 "$F"; echo "Gotowe: $F" ;;
  *) echo "Nieznany wybor" ;;
esac
echo "Enter = koniec"; read _
