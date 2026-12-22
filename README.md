# BrickSDR

Prawdziwy odbiornik SDR na **Trimui Brick** (Knulli / PortMaster) z donglem
**RTL-SDR** (RTL2832U + tuner R820T, zakres ok. 24–1766 MHz). Interfejs
w stylu SDR# (SDRSharp), obsługa wyłącznie D-padem i przyciskami konsoli,
ekran 1024×768. Aplikacja jest modularna — pakiet Pythona `bricksdr/`
plus mały helper w C do demodulacji.

![Ekran wodospadu](docs/ekran-wodospad.png)
![RDS na stacji FM](docs/ekran-rds.png)

## Funkcje

- **Wodospad na żywo + dźwięk jednocześnie** — jeden strumień IQ:
  `rtl_sdr -> bricksdr_iq (helper C) -> aplay`, a rekordy FFT-512 wracają
  osobnym pipe'em do Pythona. Demodulacja **WFM / NFM / AM**, ok. 7–9 linii
  wodospadu na sekundę.
- **Interfejs jak SDR#** — duże cyfry częstotliwości w okienkach, przyciski
  trybów WIDMO/WFM/NFM/AM, widmo z siatką i wypełnieniem, prostokąt pasma
  kanału, wodospad w klasycznej palecie.
- **Podkreślona cyfra** — lewo/prawo przesuwa podkreślenie po cyfrach
  wyświetlacza, góra/dół zmienia wartość podkreślonej cyfry (krok od 1 Hz
  do 100 MHz, z przeniesieniem). Przytrzymanie D-pada stroi płynnie.
- **Marker** — B włącza pomarańczową kreskę na wodospadzie, D-pad przesuwa
  ją na stację, ponowne B daje ją na środek.
- **Bandwidth (pasmo kanału)** na L2/R2: WFM 80–320 kHz, NFM 5–25 kHz,
  AM 3–15 kHz. Filtr kanałowy FIR faktycznie używa tej szerokości.
- **Ulubione częstotliwości** (jak Frequency Manager w SDR#) — trwały zapis
  `ulubione.json` (nazwa, częstotliwość, tryb, pasmo, gain), sekcja
  ★ ULUBIONE w menu, START na wodospadzie dodaje bieżącą, X w menu usuwa.
- **RDS** — dekoder w helperze C (pętla Costasa na podnośnej 57 kHz,
  synchronizacja bloków, grupy 0A/0B i 2A/2B): nazwa stacji (PS), PI, PTY
  i RadioText pod cyframi częstotliwości. Wymaga pasma kanału ≥ 160 kHz.
- **Skaner ulubionych** — przeskakuje po ulubionych: cisza 1,5 s, sygnał
  6 s na wpis, D-pad lewo/prawo ręcznie, B zatrzymuje na bieżącej.
- **Dekoder ADS-B 1090 MHz** — ramki Mode S z `rtl_adsb`, CRC-24, lista
  samolotów: callsign, wysokość, prędkość/kurs, pozycja CPR. Antena 868 MHz
  przy 1090 MHz jest słaba — do ADS-B przyda się antena na 1090.
- **Dekoder 433 MHz** — `rtl_433` na żywo: czujniki pogody, piloty,
  gniazdka, TPMS (191 protokołów), ramki jako czytelna lista.
- **Presety pasm** w menu: CB kanał 20 AM 27,205 (krawędź zakresu R820T —
  ciekawostka, potrzebna długa antena CB), Radio FM, lotnictwo 121,500
  i 124,000 AM, NOAA 137,620, 2 m wywoławcza 145,500, kolej ok. 150 MHz,
  70 cm wywoławcza 433,500, 433,92 piloty, PMR446 kanał 1 i środek pasma,
  pasmo 868, MeshCore 869,618, ADS-B 1090.
- Skany `rtl_power` (860–880, 430–440, FM 88–108) z wykresem widma,
  test dongla, wykrywanie prędkości USB (przy 12 Mb/s zamiast 480
  komunikat o przepięciu dongla i automatycznie niższy sample rate).
  Nic nie znika samo z ekranu — każdy ekran czeka na przycisk.

## Obsługa przycisków

| Przycisk | Działanie |
|---|---|
| D-pad lewo/prawo | wybór podkreślonej cyfry częstotliwości |
| D-pad góra/dół | zmiana wartości podkreślonej cyfry (w menu: nawigacja listy) |
| X | krok strojenia cyklicznie (w menu: usuń ulubioną) |
| L1 / R1 | gain − / + |
| L2 / R2 | bandwidth (pasmo kanału) − / + |
| Y | tryb: widmo → WFM → NFM → AM |
| B | marker na wodospadzie / powrót z ekranów (nigdy nie zamyka aplikacji) |
| A | menu: ulubione, presety pasm, funkcje |
| START | dodaj bieżącą częstotliwość do ulubionych |
| SELECT | pauza wodospadu i dźwięku (ponowny SELECT wznawia) |
| SELECT + START | wyjście z aplikacji |

Klawiatura też działa (strzałki, Enter/Z, Esc/X, F = ulubiona).

## Instalacja na Trimui Brick / Knulli

Repo zawiera gotowe binarki aarch64, więc instalacja to skopiowanie plików:

1. Skopiuj zawartość repo do `/userdata/system/apps/rtlsdr/` na konsoli
   (pakiet `bricksdr/`, `bricksdr.py`, `bin/`, `lib/`).
2. Utwórz launcher w Ports: plik `/userdata/roms/ports/BrickSDR.sh`:

   ```sh
   #!/bin/bash
   export LD_LIBRARY_PATH=/userdata/system/apps/rtlsdr/lib:$LD_LIBRARY_PATH
   exec python3 /userdata/system/apps/rtlsdr/bricksdr.py >> /userdata/system/apps/rtlsdr/bricksdr.log 2>&1
   ```

   i nadaj mu prawo wykonywania (`chmod +x`).
3. Podepnij dongle RTL-SDR przez USB-C (OTG/hub; Brick ma jeden port —
   zasilanie + dongle = hub z PD albo krótka sesja na baterii)
   i uruchom **Ports → BrickSDR**.

Wymagania: Knulli z Pythonem 3 i pygame (są w systemie), `aplay`
(ALSA/PipeWire) do dźwięku. Karta `/userdata` jest na exFAT bez symlinków,
dlatego biblioteki w `lib/` leżą jako kopie plików pod obiema nazwami
(np. `librtlsdr.so.0` i `librtlsdr.so.0.6.0`).

Selftest (bez przejmowania ekranu):
`BRICKSDR_SELFTEST=1 python3 bricksdr.py` w katalogu aplikacji —
rysuje ekrany na powierzchni pygame i zapisuje screenshoty do `/tmp`.

`sdr-menu.sh` to stare, tekstowe menu skanów `rtl_power` do porównywania
anten (wyniki CSV w `wyniki/`); główna aplikacja to GUI.

## Struktura

```
bricksdr.py          cienki launcher
bricksdr/            pakiet aplikacji (modularnie, bez monolitu)
  config.py          stałe, ścieżki, kolory, zakres tunera
  presets.py         presety pasm + menu funkcji
  sdr.py             strumień rtl_sdr, FFT, wodospad, CSV rtl_power
  demod.py           audio WFM/NFM/AM (helper C / rtl_fm)
  decoder433.py      rtl_433 — czyste ramki bez logu technicznego
  favorites.py       ulubione częstotliwości (ulubione.json)
  scanner.py         skaner ulubionych
  rds.py             wyświetlanie RDS z helpera C
  adsb.py            dekoder ADS-B / Mode S
  procs.py           bezpieczne uruchamianie i ubijanie procesów rtl_*
  ui.py              rysowanie ekranów pygame (styl SDR#)
  app.py             pętla, stany, przyciski
  selftest.py        selftest na urządzeniu
native/bricksdr_iq.c helper C: demodulacja + FFT + RDS z jednego strumienia IQ
bin/                 binarki aarch64 (patrz niżej)
lib/                 biblioteki aarch64
licenses/            pliki copyright binarek firm trzecich
docs/                screenshoty
```

## Binarki i licencje

W `bin/` i `lib/` leżą gotowe binarki **aarch64** z pakietów
**Debian bookworm arm64**, żeby instalacja była kompletna bez budowania:

- `rtl_test`, `rtl_power`, `rtl_fm`, `rtl_sdr`, `rtl_tcp`, `rtl_adsb`
  z pakietu `rtl-sdr 0.6.0-4`, biblioteka `librtlsdr` z `librtlsdr0 0.6.0-4`
  (projekt rtl-sdr osmocom, GPL),
- `libusb-1.0` z pakietu `libusb-1.0-0 1.0.26-1` (LGPL),
- `rtl_433` z pakietu `rtl-433 22.11-1` (GPL),
- `libSoapySDR` z pakietu `libsoapysdr0.8 0.8.1-3` (zależność rtl_433).

Pliki copyright tych pakietów są w katalogu `licenses/`. Kod źródłowy
projektów: rtl-sdr — https://github.com/osmocom/rtl-sdr,
rtl_433 — https://github.com/merbanan/rtl_433,
libusb — https://github.com/libusb/libusb,
SoapySDR — https://github.com/pothosware/SoapySDR.

`bin/bricksdr_iq` to helper tego projektu (statyczny aarch64). Budowanie
ze źródła `native/bricksdr_iq.c` (cross-kompilacja, np. na PC z Debianem):

```sh
aarch64-linux-gnu-gcc -O3 -march=armv8-a+simd -mtune=cortex-a53 \
  -static -o bin/bricksdr_iq native/bricksdr_iq.c -lm
aarch64-linux-gnu-strip bin/bricksdr_iq
```

Kod BrickSDR (Python + helper C) jest na licencji MIT — patrz `LICENSE`.
Binarki firm trzecich zachowują własne licencje (GPL/LGPL/BSL) z katalogu
`licenses/`.
