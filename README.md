# BrickSDR

A real SDR receiver for the **Trimui Brick** (Knulli / PortMaster) with an
**RTL-SDR** dongle (RTL2832U + R820T tuner, roughly 24–1766 MHz). The
interface is styled after SDR# (SDRSharp), controlled entirely with the
console's D-pad and buttons on a 1024×768 screen. The app is modular — a
Python package `bricksdr/` plus a small C helper for demodulation.

![Waterfall screen](docs/screen-waterfall.png)
![RDS on an FM station](docs/screen-rds.png)

## Features

- **Live waterfall + audio at the same time** — one IQ stream:
  `rtl_sdr -> bricksdr_iq (C helper) -> aplay`, with FFT-512 records coming
  back to Python over a separate pipe. **WFM / NFM / AM** demodulation,
  about 7–9 waterfall lines per second.
- **SDR#-style interface** — large frequency digits in boxes, mode buttons
  SPECTRUM/WFM/NFM/AM, spectrum with grid and fill, channel bandwidth
  rectangle, waterfall in the classic palette.
- **Grouped tile menu** — the app starts in the tile menu, silent,
  with six category tiles (Favorites, Bands, MeshCore, Decoders,
  Tools, Settings) with icons and item counts. The D-pad moves over
  the 3×2 grid, A opens a group's list, and B returns to the tiles
  and then to the waterfall (which starts the stream), so MeshCore,
  the many decoders, scans/tools and settings each stay in their
  own place. A on the waterfall reopens the tiles. Every menu item
  carries a plain-language line under its title — POCSAG is
  "pagers", AIS is "ships and barges", ACARS is "airplanes texting
  the ground" — with the technical details in a smaller line
  below, so no decoder needs a glossary to pick.
- **Highlighted digit** — left/right moves the highlight across the display
  digits, up/down changes the highlighted digit's value (step from 1 Hz to
  100 MHz, with carry). Holding the D-pad tunes smoothly.
- **Marker** — B turns on an orange line on the waterfall, the D-pad moves
  it onto a station, pressing B again centers it.
- **Spectrum zoom** — hold B and use D-pad left/right to zoom the window
  out/in (1024/512/256/100/50 kHz). The sample rate follows the window
  down to 256 kS/s, so FFT bins really narrow (2 kHz → 500 Hz); WFM keeps
  the sample rate its channel needs (512 kS/s above 200 kHz bandwidth)
  and zoom crops the display, so audio and RDS keep working. Steps that
  keep the physical sample rate (256→100→50 kHz crops) are display-only
  and instant — no stream restart, history rescaled in place.
- **Waterfall floor** — D-pad up/down in zoom mode sets the floor/contrast
  in dB above the spectrum noise median (default +5 dB, range −6…+24).
  Bins below the floor draw as background, so the noise carpet disappears
  and stations stand out.
- **Waterfall speed** — hold X (or Settings → Waterfall speed) and use
  D-pad up/down to set the row height: 1/2/4/8 px per spectrum line.
  Taller rows stretch short packets (e.g. MeshCore/LoRa) vertically so
  their shape in time is readable, at the cost of fewer seconds of
  history on screen. Existing history is rescaled in place, not cleared,
  and the setting is saved in `state.json`.
- **Bandwidth (channel width)** on L2/R2: WFM 80–320 kHz, NFM 5–25 kHz,
  AM 3–15 kHz. The FIR channel filter actually uses this width.
- **Favorite frequencies** (like the Frequency Manager in SDR#) — persistent
  `favorites.json` storage (name, frequency, mode, bandwidth, gain),
  the Favorites tile in the menu, START on the waterfall adds the current
  frequency, X in Favorites deletes.
- **RDS** — decoder in the C helper (Costas loop on the 57 kHz subcarrier,
  block synchronization, groups 0A/0B and 2A/2B): station name (PS), PI,
  PTY and RadioText under the frequency digits. Needs channel bandwidth
  ≥ 160 kHz.
- **Squelch** — channel-power gate in the C helper (3 dB hysteresis,
  ~300 ms hang, click-free ramp): hold Y (or Settings → Squelch) adjusts the
  threshold for the current mode (off for WFM by default, -40 dBFS for NFM/AM so band
  noise stays silent). The SQUELCH box turns green while the gate is open.
- **Audio recording** — MENU button (or Tools → Record audio) records what plays
  to a WAV file in `recordings/` (48 kHz mono, date + frequency + mode in
  the file name), with a red ● REC indicator and elapsed time on screen.
  Recording continues across retunes.
- **Last-settings memory** — frequency, bandwidth, gain, step digit,
  squelch, zoom, waterfall floor and waterfall speed are saved to
  `state.json` and restored at startup. The app always starts
  silent in the tile menu, and the waterfall starts in SPECTRUM
  mode: the saved sound mode (WFM/NFM/AM) only returns when you
  press Y, so the radio never plays by itself.
- **S-meter** — SNR in the channel as S0–S9+ (4 dB per S unit) with a
  segmented bar and the channel level in dBFS, overlaid on the spectrum.
- **Activity scanner** (Tools) — hops through favorites or the
  voice bands (railway 150.575, PMR446, ham calling, aviation):
  1.5 s on silence, holds while someone is actually transmitting,
  resumes after 2.5 s of silence (45 s cap so FM cannot block it).
  The scanner screen lists every channel with stops and last
  heard; A listens on the current one, B stops.
- **Signal identifier** (Tools) — "what is transmitting here?":
  captures 5 s of IQ at the tuned frequency (tuned 120 kHz high to
  dodge the RTL DC spike) and measures occupied bandwidth, centre
  offset, duty cycle/bursts, envelope and FM-discriminator
  statistics (AM vs ASK/OOK vs FM vs FSK), LoRa chirp ramps and a
  symbol-rate estimate. The measurements are scored against the
  signatures of the protocols BrickSDR decodes plus WFM/NFM/AM
  voice; the verdict shows a confidence, the reasons, runner-up
  candidates and a suggested decoder that A opens directly. Quiet
  frequencies say so honestly and name what usually lives there.
- **Band scans** (Tools) — `rtl_power` spectrum charts: MeshCore
  869.3–869.9, 860–880, 430–440 and FM 88–108 MHz, plus the dongle
  test.
- **ADS-B 1090 MHz decoder** — Mode S frames from `rtl_adsb`, CRC-24, a list
  of aircraft: callsign, altitude, speed/heading, CPR position.
  Y puts the airplanes, with trails and heading ticks, on the
  offline map while the decoder keeps running. An 868 MHz
  antenna is weak at 1090 MHz — a 1090 antenna helps for ADS-B.
- **433 MHz decoder** — live `rtl_433`: EV1527/SC226x remotes,
  Nexus and Fine Offset weather sensors, doorbells, switches,
  plugs and TPMS, classified in plain words with a device list
  (last values per device), frame details on A and a daily
  `logs/433-*.jsonl`. Frames under the SNR floor are dropped and
  codeless EV1527 remotes must repeat their code 3x before they
  count — noise does not get logged as a remote.
- **TPMS tire sensors** (Decoders) — `rtl_433` restricted to the
  TPMS protocol families (Schrader, Toyota, Ford, Renault,
  Citroen, Hyundai, Porsche, Jansite...): sensor id, pressure
  and temperature per wheel, daily `logs/tpms-*.jsonl`.
- **Record IQ** (Tools) — raw samples at the tuned frequency
  straight to `recordings/iq-*.cu8` (uint8 I/Q, opens in SDR#,
  GQRX, Inspectrum) with a JSON sidecar; max 180 s / 384 MB and
  512 MB of card headroom always kept.
- **FM RDS station scan + log** (Tools) — sweeps 88–108 MHz,
  visits every carrier and collects station names (PS/PI/PTY)
  into the RDS station log (`logs/rds-*.jsonl`); stations heard
  while listening normally are collected too, and A in the log
  tunes straight to one.
- **MeshCore decoder** — live LoRa frame list on 869.618 MHz
  (SF8 / BW 62.5 kHz / CR 4/8, private sync word 0x12): packet type,
  route, hop count and path, length, SNR, level and CFO.
  Adverts show the node name and type; direct-message payloads
  stay encrypted metadata, but GRP_TXT channel frames decrypt
  live when the channel is known (see channels below). The DSP
  (preamble detection, CFO/STO synchronization, dechirp/FFT,
  deinterleave, Hamming, dewhitening, CRC-16) runs in the C helper
  `bin/bricksdr_meshcore` fed by `rtl_sdr` at 250 kS/s; L1/R1 adjusts
  gain, D-pad up/down selects a frame, A opens its details (all
  sender/destination candidates from contacts, path with node
  names, metrics, estimated airtime, raw/payload hex; D-pad
  scrolls, B back), Y opens the frame's route on the offline map
  (sender > relays > destination > home, with segment distances
  and total length; positions from the advert GPS and contacts,
  ambiguous/unknown nodes noted instead of guessed, past advert
  positions from the frame log drawn as a trail), hold A opens
  contacts, B returns to the menu. Every decoded frame is
  appended to `logs/meshcore-YYYY-MM-DD.jsonl` in the app folder
  (time, type, route, hops, path hashes and names,
  sender/destination candidates, length, SNR, level, CFO, CRC,
  packet/payload hex, advert position; flushed and fsynced per
  frame, rotated daily) — the decoder screen shows the log file
  and frame count, and **MeshCore → MeshCore frame log** lists
  the last logged frames. Logs are your own network data and
  gitignored.
- **MeshCore channels** — GRP_TXT frames are tried against a
  channel database (AES-128-ECB + HMAC, MAC decides): the
  built-in Public channel plus ~180 known public hashtag
  channels (topics and Polish cities; hashtag keys derive from
  the name, SHA256("#name")[:16]) decrypt out of the box, and
  your own channels go into local `meshcore-channels.json`
  (gitignored) via `tools/add_meshcore_channel.py '#gorzow'`
  (private channels take `--name x --key <hex|base64>`). A
  decrypted frame shows channel, sender and text on the frame
  list, in details and in the frame log; unknown channels stay
  encrypted metadata. **MeshCore → MeshCore channels** lists
  the database.
- **MeshCore contacts** — with a local `meshcore-contacts.json` in
  the app folder, sender/destination/path hashes on the decoder
  screen resolve to node names with type and distance/position
  where known (ambiguous 1-byte hashes are labelled as such, never
  guessed). The contacts screen (MeshCore tile, or hold A in the decoder)
  lists the nodes with a companion/repeater/room/sensor filter,
  name or recent-first sort, and details for the selected node;
  A there opens the map centered on the selected node. The contact
  file is your own network data: it is gitignored and never ships
  in this repo — see `meshcore-contacts.example.json` for the
  format and `tools/export_meshcore_contacts.py` to generate it
  from a MeshCore service `contacts.json`.
- **MeshCore map (offline)** — local map tiles in `maps/` (OpenFreeMap vector
  tiles rendered to PNG)
  with the known nodes from `meshcore-contacts.json` plotted by
  type (repeaters green by default; Y cycles
  repeater/all/companion/room/sensor, companions blue, rooms
  orange, sensors violet), the home/origin node (FG-ZAW01-RPT)
  marked HOME, a scale bar and the OSM attribution. D-pad pans,
  L1/R1 or X zooms (8–17, street level with buildings, street
  names and house numbers over Gorzów; node names from zoom 14),
  A shows the nearest point's details, B goes back. No network
  is used on the device: download the tiles once with
  `tools/download_map_tiles.py --zip` (zoom 8–10 for western
  Poland, 11–15 around contacts, 13–17 over Gorzów; OpenFreeMap
  planet tiles stop at z14, so z15–17 are rendered locally by
  subdividing z14 vector tiles; missing tiles fall back to a
  scaled parent)
  and copy `maps/tiles.zip` to the app folder (a single file —
  loose tiles would waste ~150 MB of exFAT clusters). Tiles and contacts are
  gitignored and never ship in this repo. OpenFreeMap © OpenMapTiles, data ©
  OpenStreetMap contributors (ODbL).
- **Band presets** under the Bands tile: CB channel 20 AM 27.205 (edge of the R820T
  range — a curiosity, needs a long CB antenna), FM radio, aviation 121.500
  and 124.000 AM, NOAA 137.620, 2 m calling 145.500, railway 150.575 NFM (dispatchers and drivers),
  70 cm calling 433.500, 433.92 remotes, PMR446 channel 1 and band center,
  868 band, MeshCore 869.618, ADS-B 1090.
- USB speed detection (at 12 Mb/s instead of 480 you get a
  replug-the-dongle message and an automatically lower sample rate).
  Nothing disappears from the screen on its own — every screen waits for a
  button press.

## Controls

| Button | Action |
|---|---|
| D-pad left/right | select the highlighted frequency digit |
| D-pad | waterfall: digit/tune; tiles: move; group list: up/down |
| X (short) | cycle tuning step (in Favorites: delete favorite) |
| X (hold >600 ms) | waterfall speed: D-pad up/down row height 1/2/4/8 px, B/X done |
| L1 / R1 | gain − / + |
| L2 / R2 | bandwidth (channel width) − / + |
| Y (short) | mode: spectrum → WFM → NFM → AM |
| Y (hold >600 ms) | squelch adjustment: D-pad up/down or L2/R2 threshold, B/Y done |
| B (short) | marker on the waterfall / back from screens (never closes the app) |
| B (hold >600 ms) | spectrum zoom: D-pad left/right out/in, up/down waterfall floor, B done |
| A | tile menu: Favorites, Bands, MeshCore, Decoders, Tools, Settings |
| A (MeshCore decoder) | frame details (D-pad up/down selects the frame); hold A = contacts |
| Y (MeshCore decoder/details) | route map for the selected frame |
| A (contacts) | map centered on the selected node |
| Map | D-pad pan, L1/R1 or X zoom, Y type filter, A nearest point, B back |
| START | add current frequency to favorites |
| MENU | record audio to WAV (press again to stop) |
| SELECT | pause waterfall and audio (SELECT again resumes) |
| SELECT + START | exit the app |

The **Settings** tile has **Squelch** and **Waterfall speed** (same
adjustments) and **Help / button map** with this table on screen.

A keyboard works too (arrows, Enter/Z=A, Esc/X/B=B incl. hold, W=Y incl. hold,
Q=step incl. hold for waterfall speed, A/S=gain, ,/.=bandwidth, F=favorite,
R=record, [/]=squelch).

## Installing on Trimui Brick / Knulli

The repo ships ready-made aarch64 binaries, so installation is just copying
files:

1. Copy the repo contents to `/userdata/system/apps/rtlsdr/` on the console
   (the `bricksdr/` package, `bricksdr.py`, `bin/`, `lib/`).
2. Create a Ports launcher: file `/userdata/roms/ports/BrickSDR.sh`:

   ```sh
   #!/bin/bash
   export LD_LIBRARY_PATH=/userdata/system/apps/rtlsdr/lib:$LD_LIBRARY_PATH
   exec python3 /userdata/system/apps/rtlsdr/bricksdr.py >> /userdata/system/apps/rtlsdr/bricksdr.log 2>&1
   ```

   and make it executable (`chmod +x`).
3. Plug the RTL-SDR dongle in over USB-C (OTG/hub; the Brick has one port —
   power + dongle means a PD hub or a short session on battery)
   and launch **Ports → BrickSDR**.

Requirements: Knulli with Python 3 and pygame (included in the system),
`aplay` (ALSA/PipeWire) for audio. The `/userdata` card is exFAT without
symlinks, so the libraries in `lib/` are stored as file copies under both
names (e.g. `librtlsdr.so.0` and `librtlsdr.so.0.6.0`).

Self-test (without taking over the screen):
`BRICKSDR_SELFTEST=1 python3 bricksdr.py` in the app directory — draws the
screens on a pygame surface and saves screenshots to `/tmp`.

`sdr-menu.sh` is the old text menu of `rtl_power` scans for comparing
antennas (CSV results in `results/`); the main app is the GUI.

## Layout

```
bricksdr.py          thin launcher
bricksdr/            app package (modular, no monolith)
  config.py          constants, paths, colors, tuner range
  presets.py         band presets + function entries
  menu.py            grouped tile-menu model (categories/counts)
  sdr.py             rtl_sdr stream, FFT, waterfall, rtl_power CSV
  demod.py           WFM/NFM/AM audio (C helper / rtl_fm)
  decoder433.py      rtl_433 devices: remotes/weather/doorbells + log
  tpms.py            TPMS tire sensors (rtl_433 TPMS protocols)
  favorites.py       favorite frequencies (favorites.json)
  scanner.py         activity scanner (hold on signal, resume on silence)
  iqrecord.py        raw IQ recording to .cu8 with size/space limits
  rdslog.py          FM station log from RDS + FM peak picker
  identify.py        signal identifier (capture + protocol guess)
  rds.py             RDS display from the C helper
  adsb.py            ADS-B / Mode S decoder
  meshcore.py        MeshCore packet metadata + decoder pipeline
  contacts.py        MeshCore contact book (local JSON, name lookup)
  mapview.py         offline OSM tiles z8-17 + node points (map)
  route.py           frame route: sender/relays/dest + distances
  framelog.py        daily JSONL frame log (logs/, gitignored)
  channels.py        channel database + GRP_TXT decryption (AES)
  procs.py           safe starting/killing of rtl_* processes
  ui.py              pygame screen drawing (SDR# style)
  app.py             main loop, states, buttons
  selftest.py        on-device self-test
native/bricksdr_iq.c C helper: demodulation + FFT + RDS from one IQ stream
native/bricksdr_meshcore.c C helper: MeshCore LoRa decoder
bin/                 aarch64 binaries (see below)
lib/                 aarch64 libraries
licenses/            copyright files of third-party binaries
tools/               contact export + offline tile download scripts
docs/                screenshots
```

## Binaries and licenses

`bin/` and `lib/` contain ready-made **aarch64** binaries from
**Debian bookworm arm64** packages, so the install is complete without
building anything:

- `rtl_test`, `rtl_power`, `rtl_fm`, `rtl_sdr`, `rtl_tcp`, `rtl_adsb`
  from the `rtl-sdr 0.6.0-4` package, the `librtlsdr` library from
  `librtlsdr0 0.6.0-4` (osmocom rtl-sdr project, GPL),
- `libusb-1.0` from the `libusb-1.0-0 1.0.26-1` package (LGPL),
- `rtl_433` from the `rtl-433 22.11-1` package (GPL),
- `libSoapySDR` from the `libsoapysdr0.8 0.8.1-3` package (rtl_433
  dependency).

The copyright files of these packages are in the `licenses/` directory.
Upstream sources: rtl-sdr — https://github.com/osmocom/rtl-sdr,
rtl_433 — https://github.com/merbanan/rtl_433,
libusb — https://github.com/libusb/libusb,
SoapySDR — https://github.com/pothosware/SoapySDR.

`bin/bricksdr_iq` and `bin/bricksdr_meshcore` are this project's helpers
(aarch64). Building them from the `native/` sources (cross-compilation,
e.g. on a Debian PC):

```sh
aarch64-linux-gnu-gcc -O3 -march=armv8-a+simd -mtune=cortex-a53 \
  -static -o bin/bricksdr_iq native/bricksdr_iq.c -lm
aarch64-linux-gnu-gcc -O2 -o bin/bricksdr_meshcore \
  native/bricksdr_meshcore.c -lm
aarch64-linux-gnu-strip bin/bricksdr_iq bin/bricksdr_meshcore
```

The BrickSDR code (Python + C helper) is MIT-licensed — see `LICENSE`.
Third-party binaries keep their own licenses (GPL/LGPL/BSL) from the
`licenses/` directory.
