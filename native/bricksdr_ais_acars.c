/*
 * BrickSDR AIS + ACARS decoder helper (staging).
 *
 * One binary, two modes; reads uint8 I/Q on stdin, prints one
 * JSON object per decoded frame on stdout:
 *
 *   bricksdr_ais_acars ais
 *     rtl_sdr -f 162000000 -s 288000   (both AIS channels at once:
 *     161.975 / 162.025 MHz are -25 / +25 kHz from the centre)
 *     {"event":"frame","decoder":"ais","channel":"A",
 *      "freq_hz":161975000,"crc_ok":1,"fcs_variant":"msb",
 *      "nbits":168,"hex":"...","level_dbfs":-21.3,"snr_db":18.2}
 *     hex = AIS payload bits packed MSB first, FCS stripped;
 *     bricksdr/ais.py parses the message bit fields.
 *
 *   bricksdr_ais_acars acars
 *     rtl_sdr -f 131687500 -s 960000   (five VHF ACARS channels:
 *     131.525 / 131.550 / 131.725 / 131.825 / 131.850 MHz)
 *     {"event":"frame","decoder":"acars","freq_hz":131725000,
 *      "crc_ok":1,"hex":"...","level_dbfs":-24.0,"snr_db":15.1}
 *     hex = raw block bytes from the mode character through the
 *     DEL suffix, parity bits included; bricksdr/acars.py parses
 *     mode/address/label/block/flight/text and re-checks parity
 *     and the BCS itself.
 *
 * Why a home-grown helper instead of rtl-ais / AIS-catcher /
 * acarsdec: none of them is in Debian bookworm (checked the
 * bookworm main arm64 Packages index 2026-12-22).  rtl-ais only
 * entered Debian in trixie (0.3+git20240507+ds-1, arm64 .deb
 * ~18 kB, depends libc6 + librtlsdr0) and its trixie build needs
 * a newer glibc than the bookworm-based Knulli userland ships;
 * AIS-catcher (GPL-3.0, big C++ with web viewer/TLS deps) and
 * acarsdec (LGPL-2.1, librtlsdr/libusb, JSON output exists) are
 * not in Debian at all.  Vendoring/building any of them for the
 * Brick means a cross-build plus licence notices in the public
 * repo; this helper is ~700 lines, no deps beyond libm, and is
 * verifiable end to end with synthetic IQ (tests/).
 *
 * AIS chain per channel: mix to baseband -> FIR low-pass
 * (12 kHz) -> decimate 288k/6 = 48 kS/s (5 samples/bit) ->
 * FM discriminator -> ring buffer.  Every 512 new samples the
 * ring is re-scanned at all 5 bit-timing offsets: the DC term
 * (carrier offset, up to a few kHz from a clone dongle) is the
 * power-weighted mean discriminator output, bit levels are the
 * sign of the per-bit discriminator integral minus DC, and the
 * data bit is "level unchanged" (NRZI: 1 = no transition,
 * 0 = transition; polarity therefore does not matter).  HDLC
 * flag hunt, de-stuffing, FCS check.  Re-scanning a ring
 * instead of a timing PLL makes burst acquisition trivial --
 * the 24-bit training sequence is not even needed -- at a
 * trivial CPU cost; duplicates from overlapping scans are
 * suppressed by payload hash + 0.5 s window.
 *
 * AIS FCS bit order: ITU-R M.1371 data and FCS go out MSB
 * first, so the primary check ("msb") is a bit-serial
 * CRC-16/CCITT (poly 0x1021, init 0xFFFF, final XOR 0xFFFF)
 * over the transmitted bit sequence.  Two HDLC-octet variants
 * ("x25": MSB-packed bytes, reflected CRC, FCS low byte first;
 * "ax25": LSB-first bytes) are also accepted and tagged in the
 * JSON, so the first real over-the-air frame tells us which
 * convention the air actually uses instead of silently
 * decoding nothing.  Payload is always normalised to
 * MSB-first packing for the Python parser.
 *
 * ACARS chain per channel: common decimate 960k/2 = 480 kS/s,
 * mix to baseband, FIR low-pass (4.2 kHz) -> decimate /10 =
 * 48 kS/s, AM envelope, DC removal, then sliding Goertzel
 * correlators for the 1200 / 2400 Hz MSK tones (20 samples per
 * 2400-baud bit; the sliding update is O(1) because both tones
 * complete an integer/half number of cycles per bit window).
 * Tone 2400 Hz = data bit equals the previous bit, 1200 Hz =
 * bit changes, so bits come from a differential recurrence
 * (both polarities are tried; the + * SYN SYN SOH sync and the
 * BCS decide).  Characters are 7-bit ASCII, LSB first, odd
 * parity in bit 7; the BCS is CRC-16/KERMIT (reflected 0x1021,
 * init 0, no final XOR) over mode..suffix including parity
 * bits, transmitted low byte first, then DEL.
 */
#define _POSIX_C_SOURCE 200809L

#include <math.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

typedef struct { float i, q; } cplx;

/* ---------------- FIR decimator (real taps, complex in) ---------------- */

#define FIR_MAX_TAPS 512

typedef struct {
    float taps[FIR_MAX_TAPS];
    int ntaps;
    int decim;
    int phase;                 /* samples until next output */
    cplx hist[FIR_MAX_TAPS];
    int hidx;                  /* next write position in hist */
} FirDecim;

static void fir_init(FirDecim *f, double fs, double cutoff_hz,
                     int ntaps, int decim)
{
    if (ntaps > FIR_MAX_TAPS)
        ntaps = FIR_MAX_TAPS;
    if ((ntaps & 1) == 0)
        ntaps++;
    f->ntaps = ntaps;
    f->decim = decim;
    f->phase = 0;
    f->hidx = 0;
    memset(f->hist, 0, sizeof f->hist);
    double fc = cutoff_hz / fs;             /* cycles/sample */
    double sum = 0.0;
    int mid = ntaps / 2;
    for (int n = 0; n < ntaps; n++) {
        double x = n - mid;
        double sinc = (x == 0.0) ? 2.0 * fc
                                 : sin(2.0 * M_PI * fc * x) / (M_PI * x);
        double win = 0.54 - 0.46 * cos(2.0 * M_PI * n / (ntaps - 1));
        f->taps[n] = (float)(sinc * win);
        sum += f->taps[n];
    }
    for (int n = 0; n < ntaps; n++)
        f->taps[n] = (float)(f->taps[n] / sum);
}

/* Push one sample; returns true and fills *out on decimated outputs. */
static bool fir_push(FirDecim *f, cplx z, cplx *out)
{
    f->hist[f->hidx] = z;
    f->hidx = (f->hidx + 1) % f->ntaps;
    if (++f->phase < f->decim)
        return false;
    f->phase = 0;
    float ai = 0.0f, aq = 0.0f;
    /* hist[hidx-1] is newest; taps[mid] aligns with it delayed by
     * mid input samples (group delay, constant for all channels). */
    for (int k = 0; k < f->ntaps; k++) {
        int idx = f->hidx - 1 - k;
        idx %= f->ntaps;
        if (idx < 0)
            idx += f->ntaps;
        float t = f->taps[k];
        ai += t * f->hist[idx].i;
        aq += t * f->hist[idx].q;
    }
    out->i = ai;
    out->q = aq;
    return true;
}

/* ---------------- NCO mixer ---------------- */

typedef struct {
    cplx phasor;               /* exp(-j*phase), advanced per sample */
    cplx step;                 /* exp(-j*2*pi*offset/fs) */
    int renorm;
} Nco;

static void nco_init(Nco *n, double offset_hz, double fs)
{
    double a = -2.0 * M_PI * offset_hz / fs;
    n->phasor.i = 1.0f;
    n->phasor.q = 0.0f;
    n->step.i = (float)cos(a);
    n->step.q = (float)sin(a);
    n->renorm = 0;
}

static cplx nco_mix(Nco *n, cplx z)
{
    cplx out = {z.i * n->phasor.i - z.q * n->phasor.q,
                z.i * n->phasor.q + z.q * n->phasor.i};
    cplx p = {n->phasor.i * n->step.i - n->phasor.q * n->step.q,
              n->phasor.i * n->step.q + n->phasor.q * n->step.i};
    n->phasor = p;
    if (++n->renorm >= 4096) {
        n->renorm = 0;
        float m = sqrtf(p.i * p.i + p.q * p.q);
        if (m > 0.0f) {
            n->phasor.i /= m;
            n->phasor.q /= m;
        }
    }
    return out;
}

/* ---------------- CRC helpers ---------------- */

/* Bit-serial CRC-16/CCITT over a bit array, MSB first. */
static uint16_t crc_ccitt_bits(const uint8_t *bits, int nbits)
{
    uint16_t crc = 0xFFFF;
    for (int i = 0; i < nbits; i++) {
        int top = (crc >> 15) & 1;
        crc = (uint16_t)((crc << 1) | bits[i]);
        if (top)
            crc ^= 0x1021;
    }
    /* flush 16 zero bits */
    for (int i = 0; i < 16; i++) {
        int top = (crc >> 15) & 1;
        crc = (uint16_t)(crc << 1);
        if (top)
            crc ^= 0x1021;
    }
    return crc;
}

/* Reflected CRC-16 (poly 0x8408) over bytes; init is a parameter
 * because ACARS BCS uses 0 and HDLC FCS uses 0xFFFF. */
static uint16_t crc_reflected(const uint8_t *data, int len, uint16_t init)
{
    uint16_t crc = init;
    for (int i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++)
            crc = (crc & 1) ? (uint16_t)((crc >> 1) ^ 0x8408)
                            : (uint16_t)(crc >> 1);
    }
    return crc;
}

static uint64_t fnv1a(const uint8_t *data, int len)
{
    uint64_t h = 1469598103934665603ULL;
    for (int i = 0; i < len; i++) {
        h ^= data[i];
        h *= 1099511628211ULL;
    }
    return h;
}

/* Duplicate suppression for ring re-scans: same payload hash
 * within `window` output samples is the same frame seen again. */
#define DEDUP_N 64
typedef struct {
    uint64_t hash[DEDUP_N];
    long long when[DEDUP_N];
    int next;
} Dedup;

static bool dedup_seen(Dedup *d, uint64_t hash, long long now,
                       long long window)
{
    for (int i = 0; i < DEDUP_N; i++)
        if (d->hash[i] == hash && now - d->when[i] < window &&
            d->when[i] != 0)
            return true;
    d->hash[d->next] = hash;
    d->when[d->next] = now;
    d->next = (d->next + 1) % DEDUP_N;
    return false;
}

static void print_hex(FILE *out, const uint8_t *data, int len)
{
    static const char hexd[] = "0123456789abcdef";
    for (int i = 0; i < len; i++) {
        fputc(hexd[data[i] >> 4], out);
        fputc(hexd[data[i] & 15], out);
    }
}

/* ================================================================== */
/* AIS                                                                */
/* ================================================================== */

#define AIS_FS_IN 288000
#define AIS_DECIM 6
#define AIS_FS 48000           /* 5 samples per 9600-baud bit */
#define AIS_SPB 5
#define AIS_RING 6144          /* 128 ms: up to ~4 TDMA slots */
#define AIS_MAX_BITS 1400      /* 5-slot message is 1280 bits */

typedef struct {
    char name;                 /* 'A' / 'B' */
    int freq_hz;
    Nco nco;
    FirDecim fir;
    cplx prev;
    float disc[AIS_RING];      /* discriminator output, Hz */
    float power[AIS_RING];
    long long total;           /* output samples so far */
    int since_scan;
    float noise;               /* noise power EMA */
    Dedup dedup;
} AisChan;

static AisChan g_ais[2];

/* Check the FCS of a de-stuffed HDLC frame (payload bits + 16 FCS
 * bits).  On success fills payload[] with MSB-packed payload bytes
 * and returns the variant name, else NULL. */
static const char *ais_check_fcs(const uint8_t *bits, int nbits,
                                 uint8_t *payload, int *payload_bits)
{
    int pbits = nbits - 16;
    if (pbits < 48 || pbits > AIS_MAX_BITS)
        return NULL;
    *payload_bits = pbits;
    int pbytes = (pbits + 7) / 8;
    memset(payload, 0, pbytes);
    for (int i = 0; i < pbits; i++)
        if (bits[i])
            payload[i / 8] |= (uint8_t)(0x80 >> (i % 8));
    uint16_t fcs_msb = 0;
    for (int i = 0; i < 16; i++)
        fcs_msb = (uint16_t)((fcs_msb << 1) | bits[pbits + i]);

    /* Primary: bit-serial CCITT, FCS MSB first, complemented. */
    if ((uint16_t)(crc_ccitt_bits(bits, pbits) ^ 0xFFFF) == fcs_msb)
        return "msb";
    if (pbits % 8 != 0)
        return NULL;
    /* HDLC-octet variant on MSB-packed bytes, FCS low byte first. */
    uint16_t crc = (uint16_t)(crc_reflected(payload, pbytes, 0xFFFF)
                              ^ 0xFFFF);
    if (fcs_msb == (uint16_t)(((crc & 0xFF) << 8) | (crc >> 8)))
        return "x25";
    /* AX.25-style LSB-first bytes; normalise by bit-reversing. */
    uint8_t rev[AIS_MAX_BITS / 8];
    for (int i = 0; i < pbytes; i++) {
        uint8_t b = payload[i], r = 0;
        for (int k = 0; k < 8; k++)
            r = (uint8_t)((r << 1) | ((b >> k) & 1));
        rev[i] = r;
    }
    crc = (uint16_t)(crc_reflected(rev, pbytes, 0xFFFF) ^ 0xFFFF);
    uint16_t fcs_lsb = 0;
    for (int i = 0; i < 16; i++)
        if (bits[pbits + i])
            fcs_lsb |= (uint16_t)(1u << (i % 8)) << (i < 8 ? 0 : 8);
    if (fcs_lsb == crc) {
        memcpy(payload, rev, pbytes);
        return "ax25";
    }
    return NULL;
}

/* HDLC scan of one data-bit stream; emit FCS-valid frames. */
static void ais_scan_bits(AisChan *ch, const uint8_t *bits, int nbits,
                          float level_dbfs, float snr_db)
{
    static const uint8_t flag[8] = {0, 1, 1, 1, 1, 1, 1, 0};
    int i = 0;
    while (i + 8 <= nbits) {
        if (memcmp(bits + i, flag, 8) != 0) {
            i++;
            continue;
        }
        /* collect de-stuffed bits until the closing flag */
        uint8_t frame[AIS_MAX_BITS + 16];
        int flen = 0, ones = 0, j = i + 8;
        bool closed = false;
        while (j < nbits) {
            if (j + 8 <= nbits && memcmp(bits + j, flag, 8) == 0) {
                closed = true;
                break;
            }
            int b = bits[j++];
            if (ones == 5) {
                ones = 0;
                if (b == 0)
                    continue;          /* stuffed zero */
                break;                 /* 6+ ones: abort/idle */
            }
            ones = b ? ones + 1 : 0;
            if (flen < (int)sizeof frame)
                frame[flen++] = (uint8_t)b;
            else
                break;
        }
        if (closed && flen >= 64) {
            uint8_t payload[AIS_MAX_BITS / 8];
            int pbits = 0;
            const char *variant = ais_check_fcs(frame, flen, payload,
                                                &pbits);
            if (variant) {
                int pbytes = (pbits + 7) / 8;
                uint64_t h = fnv1a(payload, pbytes) ^ (uint64_t)pbits;
                if (!dedup_seen(&ch->dedup, h, ch->total, AIS_FS / 2)) {
                    printf("{\"event\":\"frame\",\"decoder\":\"ais\","
                           "\"channel\":\"%c\",\"freq_hz\":%d,"
                           "\"crc_ok\":1,\"fcs_variant\":\"%s\","
                           "\"nbits\":%d,\"hex\":\"",
                           ch->name, ch->freq_hz, variant, pbits);
                    print_hex(stdout, payload, pbytes);
                    printf("\",\"level_dbfs\":%.1f,\"snr_db\":%.1f}\n",
                           level_dbfs, snr_db);
                    fflush(stdout);
                }
            }
            i = j;                     /* closing flag may open next */
        } else {
            i++;
        }
    }
}

static void ais_scan(AisChan *ch)
{
    int n = ch->total < AIS_RING ? (int)ch->total : AIS_RING;
    if (n < 512)
        return;
    /* linearise the ring (oldest first) */
    static float disc[AIS_RING], power[AIS_RING];
    long long start = ch->total - n;
    for (int i = 0; i < n; i++) {
        int idx = (int)((start + i) % AIS_RING);
        disc[i] = ch->disc[idx];
        power[i] = ch->power[idx];
    }
    float pmax = 0.0f;
    double wsum = 0.0, dsum = 0.0;
    for (int i = 0; i < n; i++) {
        if (power[i] > pmax)
            pmax = power[i];
        double w = power[i] > 0.25f ? 0.25 : power[i];
        wsum += w;
        dsum += w * disc[i];
    }
    if (pmax < 1e-6f || wsum <= 0.0)
        return;                        /* silence: nothing to scan */
    double dc = dsum / wsum;           /* carrier offset estimate */
    float level_dbfs = 10.0f * log10f(pmax);
    float snr_db = ch->noise > 0.0f
                       ? 10.0f * log10f(pmax / ch->noise)
                       : 0.0f;
    uint8_t bits[AIS_RING / AIS_SPB + 2];
    for (int off = 0; off < AIS_SPB; off++) {
        int nb = 0, prev_level = -1;
        for (int s = off; s + AIS_SPB <= n; s += AIS_SPB) {
            double integ = 0.0;
            for (int k = 0; k < AIS_SPB; k++)
                integ += disc[s + k];
            int level = (integ / AIS_SPB > dc) ? 1 : 0;
            if (prev_level >= 0)
                bits[nb++] = (uint8_t)(level == prev_level);
            prev_level = level;
        }
        ais_scan_bits(ch, bits, nb, level_dbfs, snr_db);
    }
}

static void ais_push(AisChan *ch, cplx z_in)
{
    cplx mixed = nco_mix(&ch->nco, z_in);
    cplx z;
    if (!fir_push(&ch->fir, mixed, &z))
        return;
    /* FM discriminator: phase step -> Hz */
    cplx d = {z.i * ch->prev.i + z.q * ch->prev.q,
              z.q * ch->prev.i - z.i * ch->prev.q};
    ch->prev = z;
    float hz = atan2f(d.q, d.i) * (AIS_FS / (2.0f * (float)M_PI));
    float p = z.i * z.i + z.q * z.q;
    int idx = (int)(ch->total % AIS_RING);
    ch->disc[idx] = hz;
    ch->power[idx] = p;
    ch->total++;
    if (ch->noise == 0.0f || p < ch->noise)
        ch->noise += (p - ch->noise) * 0.001f;
    else
        ch->noise += (p - ch->noise) * 0.00001f;
    if (++ch->since_scan >= 512) {
        ch->since_scan = 0;
        /* only scan when something was loud recently */
        float recent = 0.0f;
        for (int i = 1; i <= 512; i++) {
            float rp = ch->power[(ch->total - i) % AIS_RING];
            if (rp > recent)
                recent = rp;
        }
        if (recent > 1e-5f)
            ais_scan(ch);
    }
}

static int run_ais(void)
{
    const struct { char name; int freq; } chans[2] = {
        {'A', 161975000}, {'B', 162025000}};
    for (int c = 0; c < 2; c++) {
        AisChan *ch = &g_ais[c];
        memset(ch, 0, sizeof *ch);
        ch->name = chans[c].name;
        ch->freq_hz = chans[c].freq;
        nco_init(&ch->nco, chans[c].freq - 162000000, AIS_FS_IN);
        fir_init(&ch->fir, AIS_FS_IN, 12000.0, 121, AIS_DECIM);
    }
    uint8_t buf[65536];
    size_t got;
    while ((got = fread(buf, 1, sizeof buf, stdin)) > 0) {
        for (size_t i = 0; i + 1 < got; i += 2) {
            cplx z = {(buf[i] - 127.5f) / 127.5f,
                      (buf[i + 1] - 127.5f) / 127.5f};
            ais_push(&g_ais[0], z);
            ais_push(&g_ais[1], z);
        }
    }
    /* final scan so a burst ending at EOF is not lost */
    ais_scan(&g_ais[0]);
    ais_scan(&g_ais[1]);
    return 0;
}

/* ================================================================== */
/* ACARS                                                              */
/* ================================================================== */

#define ACARS_FS_IN 960000
#define ACARS_CENTER 131687500
#define ACARS_FS 48000         /* 20 samples per 2400-baud bit */
#define ACARS_SPB 20
#define ACARS_RING 65536       /* 1.37 s; longest block ~0.91 s */
#define ACARS_NCH 5
#define ACARS_MAX_BLOCK 320

typedef struct {
    int freq_hz;
    Nco nco;
    FirDecim fir;              /* 480k -> 48k, /10 */
    float env_dc;              /* envelope DC tracker */
    float audio_hist[ACARS_SPB];
    int ahidx;
    cplx corr1200, corr2400;
    cplx ph1200, ph2400;       /* exp(-j*w*n) recurrences */
    cplx step1200, step2400;
    int renorm;
    float metric[ACARS_RING];  /* |c2400|^2 - |c1200|^2 */
    float power[ACARS_RING];   /* envelope^2 */
    long long total;
    int since_scan;
    float noise;
    Dedup dedup;
} AcarsChan;

static AcarsChan g_acars[ACARS_NCH];
static FirDecim g_acars_stage1;    /* 960k -> 480k, /2 */

static int parity_ok(uint8_t b)
{
    b ^= (uint8_t)(b >> 4);
    b ^= (uint8_t)(b >> 2);
    b ^= (uint8_t)(b >> 1);
    return (b & 1) == 1;           /* odd parity */
}

/* Try to parse one block starting at byte offset `pos` in the
 * byte array (bytes[0] is the mode character).  Emits JSON when
 * the structure is right; crc_ok reflects the BCS. */
static void acars_try_block(AcarsChan *ch, const uint8_t *bytes,
                            int nbytes, float level_dbfs, float snr_db)
{
    /* mode + address(7) + ack + label(2) + block id = 12, then
     * STX/text or straight to ETX; suffix + BCS(2) + DEL. */
    if (nbytes < 16)
        return;
    int suffix = -1;
    for (int i = 12; i < nbytes && i < ACARS_MAX_BLOCK; i++) {
        uint8_t c = bytes[i] & 0x7F;
        if (c == 0x03 || c == 0x17) {          /* ETX / ETB */
            suffix = i;
            break;
        }
        if (c < 0x20 && c != 0x02 && c != '\r' && c != '\n')
            return;                            /* not ACARS text */
    }
    if (suffix < 0 || suffix + 3 >= nbytes)
        return;
    int parity_errors = 0;
    for (int i = 0; i <= suffix; i++)
        if (!parity_ok(bytes[i]))
            parity_errors++;
    if (parity_errors > 3)
        return;
    uint16_t bcs = crc_reflected(bytes, suffix + 1, 0);
    int crc_ok = (bytes[suffix + 1] == (bcs & 0xFF) &&
                  bytes[suffix + 2] == (bcs >> 8));
    /* The DEL suffix rides the transmitter ramp-down and often
     * decodes with bit errors; the BCS is the real gate.  Only
     * a bad-BCS block needs a clean DEL + parity to be reported
     * as a crc_fail instead of noise. */
    if (!crc_ok && (parity_errors > 0 ||
                    (bytes[suffix + 3] & 0x7F) != 0x7F))
        return;
    int len = suffix + 4;                      /* mode .. DEL */
    /* dedup hash excludes the unreliable DEL byte */
    uint64_t h = fnv1a(bytes, len - 1);
    if (dedup_seen(&ch->dedup, h, ch->total, ACARS_FS))
        return;
    printf("{\"event\":\"frame\",\"decoder\":\"acars\","
           "\"freq_hz\":%d,\"crc_ok\":%d,\"parity_errors\":%d,"
           "\"hex\":\"",
           ch->freq_hz, crc_ok, parity_errors);
    print_hex(stdout, bytes, len);
    printf("\",\"level_dbfs\":%.1f,\"snr_db\":%.1f}\n",
           level_dbfs, snr_db);
    fflush(stdout);
}

static void acars_scan(AcarsChan *ch)
{
    int n = ch->total < ACARS_RING ? (int)ch->total : ACARS_RING;
    if (n < ACARS_SPB * 64)
        return;
    static float metric[ACARS_RING], power[ACARS_RING];
    long long start = ch->total - n;
    float pmax = 0.0f;
    for (int i = 0; i < n; i++) {
        int idx = (int)((start + i) % ACARS_RING);
        metric[i] = ch->metric[idx];
        power[i] = ch->power[idx];
        if (power[i] > pmax)
            pmax = power[i];
    }
    if (pmax < 1e-6f)
        return;
    float level_dbfs = 10.0f * log10f(pmax);
    float snr_db = ch->noise > 0.0f
                       ? 10.0f * log10f(pmax / ch->noise)
                       : 0.0f;
    /* Sync pattern as transmitted: '+' '*' SYN SYN SOH, each
     * LSB first with odd parity: 0xAB 0x2A 0x16 0x16 0x01. */
    static const uint8_t sync_bytes[5] = {0xAB, 0x2A, 0x16, 0x16, 0x01};
    uint64_t sync_reg = 0;
    for (int i = 0; i < 5; i++)
        for (int b = 0; b < 8; b++)
            sync_reg = (sync_reg >> 1) |
                       ((uint64_t)((sync_bytes[i] >> b) & 1) << 39);

    for (int off = 0; off < ACARS_SPB; off++) {
        int nbits = (n - off) / ACARS_SPB;
        if (nbits < 200)
            continue;
        /* tone bits: 1 = 2400 Hz = same as previous data bit */
        static uint8_t tone[ACARS_RING / ACARS_SPB + 2];
        for (int k = 0; k < nbits; k++)
            tone[k] = metric[off + k * ACARS_SPB] > 0.0f;
        for (int pol = 0; pol < 2; pol++) {
            /* data bits first (the block bytes after a sync hit
             * must already exist), then hunt the 40-bit sync */
            static uint8_t data[ACARS_RING / ACARS_SPB + 2];
            int prev = pol;
            for (int k = 0; k < nbits; k++) {
                int bit = prev ^ (tone[k] ? 0 : 1);
                prev = bit;
                data[k] = (uint8_t)bit;
            }
            uint64_t reg = 0;
            for (int k = 0; k < nbits; k++) {
                reg = (reg >> 1) | ((uint64_t)data[k] << 39);
                if (k >= 39 && reg == sync_reg) {
                    /* bytes after SOH, LSB first */
                    uint8_t bytes[ACARS_MAX_BLOCK + 8];
                    int nb = 0;
                    for (int p = k + 1; p + 8 <= nbits &&
                                        nb < (int)sizeof bytes;
                         p += 8) {
                        uint8_t byte = 0;
                        for (int b = 0; b < 8; b++)
                            if (data[p + b])
                                byte |= (uint8_t)(1u << b);
                        bytes[nb++] = byte;
                    }
                    acars_try_block(ch, bytes, nb, level_dbfs,
                                    snr_db);
                }
            }
        }
    }
}

static void acars_push(AcarsChan *ch, cplx z480)
{
    cplx mixed = nco_mix(&ch->nco, z480);
    cplx z;
    if (!fir_push(&ch->fir, mixed, &z))
        return;
    float env = sqrtf(z.i * z.i + z.q * z.q);
    ch->env_dc += (env - ch->env_dc) * (1.0f / 240.0f);
    float audio = env - ch->env_dc;

    float old = ch->audio_hist[ch->ahidx];
    ch->audio_hist[ch->ahidx] = audio;
    ch->ahidx = (ch->ahidx + 1) % ACARS_SPB;
    /* Sliding Goertzel over the last 20 samples.  For 1200 Hz
     * the sample leaving the window is half a cycle old
     * (sign flip), for 2400 Hz a full cycle: hence (a+old)
     * vs (a-old). */
    float s1200 = audio + old, s2400 = audio - old;
    ch->corr1200.i += s1200 * ch->ph1200.i;
    ch->corr1200.q += s1200 * ch->ph1200.q;
    ch->corr2400.i += s2400 * ch->ph2400.i;
    ch->corr2400.q += s2400 * ch->ph2400.q;
    cplx p;
    p.i = ch->ph1200.i * ch->step1200.i - ch->ph1200.q * ch->step1200.q;
    p.q = ch->ph1200.i * ch->step1200.q + ch->ph1200.q * ch->step1200.i;
    ch->ph1200 = p;
    p.i = ch->ph2400.i * ch->step2400.i - ch->ph2400.q * ch->step2400.q;
    p.q = ch->ph2400.i * ch->step2400.q + ch->ph2400.q * ch->step2400.i;
    ch->ph2400 = p;
    if (++ch->renorm >= 8192) {
        ch->renorm = 0;
        float m = sqrtf(ch->ph1200.i * ch->ph1200.i +
                        ch->ph1200.q * ch->ph1200.q);
        if (m > 0.0f) { ch->ph1200.i /= m; ch->ph1200.q /= m; }
        m = sqrtf(ch->ph2400.i * ch->ph2400.i +
                  ch->ph2400.q * ch->ph2400.q);
        if (m > 0.0f) { ch->ph2400.i /= m; ch->ph2400.q /= m; }
        /* correlators are exact sliding sums; bleed off any
         * accumulated float error slowly (tau ~ 3 s of audio,
         * far longer than a block, negligible per bit). */
        ch->corr1200.i *= 0.999f; ch->corr1200.q *= 0.999f;
        ch->corr2400.i *= 0.999f; ch->corr2400.q *= 0.999f;
    }
    float e1200 = ch->corr1200.i * ch->corr1200.i +
                  ch->corr1200.q * ch->corr1200.q;
    float e2400 = ch->corr2400.i * ch->corr2400.i +
                  ch->corr2400.q * ch->corr2400.q;
    int idx = (int)(ch->total % ACARS_RING);
    ch->metric[idx] = e2400 - e1200;
    ch->power[idx] = env * env;
    ch->total++;
    float pw = env * env;
    if (ch->noise == 0.0f || pw < ch->noise)
        ch->noise += (pw - ch->noise) * 0.001f;
    else
        ch->noise += (pw - ch->noise) * 0.00001f;
    if (++ch->since_scan >= 4096) {
        ch->since_scan = 0;
        float recent = 0.0f;
        for (int i = 1; i <= 4096; i++) {
            float rp = ch->power[(ch->total - i) % ACARS_RING];
            if (rp > recent)
                recent = rp;
        }
        if (recent > 1e-5f)
            acars_scan(ch);
    }
}

static int run_acars(void)
{
    static const int freqs[ACARS_NCH] = {
        131525000, 131550000, 131725000, 131825000, 131850000};
    fir_init(&g_acars_stage1, ACARS_FS_IN, 210000.0, 21, 2);
    for (int c = 0; c < ACARS_NCH; c++) {
        AcarsChan *ch = &g_acars[c];
        memset(ch, 0, sizeof *ch);
        ch->freq_hz = freqs[c];
        nco_init(&ch->nco, freqs[c] - ACARS_CENTER, ACARS_FS_IN / 2);
        fir_init(&ch->fir, ACARS_FS_IN / 2, 4200.0, 161, 10);
        ch->ph1200.i = 1.0f;
        ch->ph2400.i = 1.0f;
        double w = -2.0 * M_PI * 1200.0 / ACARS_FS;
        ch->step1200.i = (float)cos(w);
        ch->step1200.q = (float)sin(w);
        w = -2.0 * M_PI * 2400.0 / ACARS_FS;
        ch->step2400.i = (float)cos(w);
        ch->step2400.q = (float)sin(w);
    }
    uint8_t buf[65536];
    size_t got;
    while ((got = fread(buf, 1, sizeof buf, stdin)) > 0) {
        for (size_t i = 0; i + 1 < got; i += 2) {
            cplx z = {(buf[i] - 127.5f) / 127.5f,
                      (buf[i + 1] - 127.5f) / 127.5f};
            cplx z480;
            if (fir_push(&g_acars_stage1, z, &z480))
                for (int c = 0; c < ACARS_NCH; c++)
                    acars_push(&g_acars[c], z480);
        }
    }
    /* final scan so a block ending at EOF is not lost */
    for (int c = 0; c < ACARS_NCH; c++)
        acars_scan(&g_acars[c]);
    return 0;
}

int main(int argc, char **argv)
{
    signal(SIGPIPE, SIG_IGN);
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc >= 2 && strcmp(argv[1], "ais") == 0)
        return run_ais();
    if (argc >= 2 && strcmp(argv[1], "acars") == 0)
        return run_acars();
    fprintf(stderr, "usage: %s ais|acars  (uint8 IQ on stdin)\n",
            argv[0]);
    return 2;
}
