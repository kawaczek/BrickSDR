/*
 * BrickSDR AFSK/FSK decoder helper: APRS (AX.25, Bell 202) and
 * POCSAG (512/1200/2400 baud, BCH(31,21)).
 *
 * Reads uint8 I/Q on stdin (rtl_sdr, default 250 kS/s), channel
 * filters + decimates to 25 kS/s, runs an FM discriminator and
 * then, depending on the mode argument:
 *
 *   bricksdr_afsk aprs    1200/2200 Hz tone correlators -> NRZI
 *                         -> HDLC flag hunt / bit unstuffing ->
 *                         AX.25 FCS (CRC-16/X.25) check
 *   bricksdr_afsk pocsag  FSK slicer with CFO (DC) tracking ->
 *                         three bit-clock DPLLs (512/1200/2400)
 *                         -> sync hunt (both polarities) ->
 *                         batches of 16 codewords, BCH error
 *                         correction up to 2 bits per codeword
 *
 * Output: one JSON object per line on stdout:
 *   {"event":"frame","mode":"aprs","fcs_ok":1,"len":N,
 *    "level_dbfs":X,"cfo_hz":N,"hex":"..."}      (hex w/o FCS)
 *   {"event":"batch","mode":"pocsag","baud":1200,"inverted":0,
 *    "level_dbfs":X,"cfo_hz":N,"dev_hz":N,
 *    "codewords":[16 ints],"errors":[16 ints]}
 * bricksdr/aprs.py and bricksdr/pocsag.py parse the payloads.
 *
 * Why not multimon-ng / direwolf from Debian bookworm arm64?
 * Both exist (multimon-ng 1.2.0+dfsg-1, 46 kB; direwolf
 * 1.6+dfsg-3, 400 kB), but multimon-ng depends on libpulse0 +
 * libx11-6 and direwolf on libasound2/libgps/libhamlib, none of
 * which BrickSDR ships in lib/ today, and both are GPL while
 * this project is MIT.  A single libc/libm helper matches the
 * existing bricksdr_iq / bricksdr_meshcore architecture.
 *
 * Build (aarch64, on a Debian PC):
 *   aarch64-linux-gnu-gcc -O2 -o bin/bricksdr_afsk \
 *       native/bricksdr_afsk.c -lm
 */
#define _POSIX_C_SOURCE 200809L

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define FS_OUT 25000.0          /* discriminator sample rate */
#define FIR_TAPS 81
#define FIR_CUTOFF 9500.0       /* Hz, at the input rate */

static double g_rate_in = 250000.0;
static int g_decim = 10;
static double g_fs = FS_OUT;    /* g_rate_in / g_decim */

/* ---------------- channel filter + discriminator ---------------- */

static float g_fir[FIR_TAPS];
static float g_hist_i[FIR_TAPS], g_hist_q[FIR_TAPS];
static int g_hist_pos = 0;
static long g_in_count = 0;
static double g_prev_i = 0, g_prev_q = 0;
static bool g_have_prev = false;
static double g_level = 0;      /* EMA of |z| after the filter */

static void fir_init(void)
{
    double fc = FIR_CUTOFF / g_rate_in;         /* cycles/sample */
    double sum = 0;
    for (int n = 0; n < FIR_TAPS; n++) {
        double m = n - (FIR_TAPS - 1) / 2.0;
        double sinc = (m == 0) ? 2 * fc
                               : sin(2 * M_PI * fc * m) / (M_PI * m);
        double win = 0.54 - 0.46 * cos(2 * M_PI * n / (FIR_TAPS - 1));
        g_fir[n] = (float)(sinc * win);
        sum += g_fir[n];
    }
    for (int n = 0; n < FIR_TAPS; n++)
        g_fir[n] /= (float)sum;
}

/* Feed one input IQ sample; when a decimated output is ready,
 * store the discriminator frequency (Hz) in *freq_hz and return
 * true. */
static bool dsp_push(double i, double q, double *freq_hz)
{
    g_hist_i[g_hist_pos] = (float)i;
    g_hist_q[g_hist_pos] = (float)q;
    g_hist_pos = (g_hist_pos + 1) % FIR_TAPS;
    if (++g_in_count % g_decim != 0)
        return false;
    double oi = 0, oq = 0;
    for (int n = 0; n < FIR_TAPS; n++) {
        int idx = (g_hist_pos - 1 - n + 2 * FIR_TAPS) % FIR_TAPS;
        oi += g_fir[n] * g_hist_i[idx];
        oq += g_fir[n] * g_hist_q[idx];
    }
    double mag = sqrt(oi * oi + oq * oq);
    g_level += (mag - g_level) * 0.002;
    if (!g_have_prev) {
        g_prev_i = oi; g_prev_q = oq; g_have_prev = true;
        return false;
    }
    double cross = g_prev_i * oq - g_prev_q * oi;
    double dot = g_prev_i * oi + g_prev_q * oq;
    g_prev_i = oi; g_prev_q = oq;
    *freq_hz = atan2(cross, dot) * g_fs / (2 * M_PI);
    return true;
}

static double level_dbfs(void)
{
    return 20 * log10(g_level > 1e-9 ? g_level : 1e-9);
}

/* ---------------- bit clock recovery (DPLL) ---------------- */

typedef struct {
    double period;              /* samples per bit */
    double countdown;           /* samples to next sample instant */
    int prev_level;
    bool started;
} Dpll;

static void dpll_init(Dpll *d, double baud)
{
    d->period = g_fs / baud;
    d->countdown = d->period / 2;
    d->prev_level = -1;
    d->started = false;
}

/* Feed one sliced level sample; returns true (and the bit in
 * *bit) at each recovered bit instant.  Transitions should land
 * half a period away from the sample instant; nudge the phase
 * 30% of the error towards that. */
static bool dpll_push(Dpll *d, int level, int *bit)
{
    if (d->prev_level >= 0 && level != d->prev_level && d->started) {
        double err = d->countdown - d->period / 2;
        /* wrap err to [-period/2, period/2] */
        while (err > d->period / 2) err -= d->period;
        while (err < -d->period / 2) err += d->period;
        d->countdown -= err * 0.3;
    }
    d->prev_level = level;
    d->started = true;
    if (--d->countdown <= 0) {
        d->countdown += d->period;
        *bit = level;
        return true;
    }
    return false;
}

/* ---------------- APRS: Bell 202 + HDLC/AX.25 ---------------- */

#define APRS_MAX_BITS 8192

typedef struct {
    /* tone correlators */
    double osc_re[2], osc_im[2];        /* 1200, 2200 Hz */
    double rot_re[2], rot_im[2];
    double lp_re[2], lp_im[2];
    double dc;                          /* audio DC (CFO) tracker */
    int level;                          /* 1 = mark (1200 Hz) */
    Dpll dpll;
    int prev_bit_level;
    /* HDLC */
    uint8_t bits[APRS_MAX_BITS];
    int nbits;
    uint8_t shift;
    long frames_ok, frames_bad;
} Aprs;

static void aprs_init(Aprs *a)
{
    memset(a, 0, sizeof(*a));
    const double tones[2] = {1200.0, 2200.0};
    for (int t = 0; t < 2; t++) {
        double w = 2 * M_PI * tones[t] / g_fs;
        a->osc_re[t] = 1; a->osc_im[t] = 0;
        a->rot_re[t] = cos(w); a->rot_im[t] = -sin(w);
    }
    a->level = 1;
    a->prev_bit_level = -1;
    dpll_init(&a->dpll, 1200.0);
}

static uint16_t crc_x25(const uint8_t *data, int len)
{
    uint16_t crc = 0xFFFF;
    for (int i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++)
            crc = (crc & 1) ? (crc >> 1) ^ 0x8408 : crc >> 1;
    }
    return crc;
}

static void aprs_emit(Aprs *a, const uint8_t *frame, int len)
{
    printf("{\"event\":\"frame\",\"mode\":\"aprs\",\"fcs_ok\":1,"
           "\"len\":%d,\"level_dbfs\":%.1f,\"cfo_hz\":%d,\"hex\":\"",
           len, level_dbfs(), (int)lrint(a->dc));
    for (int i = 0; i < len; i++)
        printf("%02x", frame[i]);
    printf("\"}\n");
    fflush(stdout);
    a->frames_ok++;
}

/* Bits between two flags (flag bits already excluded): unstuff,
 * assemble LSB-first, verify FCS. */
static void aprs_frame_bits(Aprs *a, int nbits)
{
    static uint8_t bytes[APRS_MAX_BITS / 8];
    int nbytes = 0, bitpos = 0, ones = 0;
    uint8_t cur = 0;
    for (int i = 0; i < nbits; i++) {
        int b = a->bits[i];
        if (b) {
            ones++;
            if (ones >= 7)
                return;                 /* abort sequence */
        } else {
            if (ones == 5) {            /* stuffed zero: drop */
                ones = 0;
                continue;
            }
            ones = 0;
        }
        if (b)
            cur |= 1 << bitpos;
        if (++bitpos == 8) {
            if (nbytes >= (int)sizeof(bytes))
                return;
            bytes[nbytes++] = cur;
            cur = 0; bitpos = 0;
        }
    }
    if (bitpos != 0 || nbytes < 18)     /* addr+ctrl+pid+fcs min */
        return;
    if (crc_x25(bytes, nbytes) != 0xF0B8  /* HDLC good-FCS residue */) {
        a->frames_bad++;
        return;
    }
    aprs_emit(a, bytes, nbytes - 2);    /* strip FCS */
}

static void aprs_bit(Aprs *a, int level)
{
    if (a->prev_bit_level < 0) {
        a->prev_bit_level = level;
        return;
    }
    int bit = (level == a->prev_bit_level) ? 1 : 0;   /* NRZI */
    a->prev_bit_level = level;
    if (a->nbits < APRS_MAX_BITS)
        a->bits[a->nbits++] = (uint8_t)bit;
    else
        a->nbits = 0;                   /* runaway: resync */
    a->shift = (uint8_t)((a->shift >> 1) | (bit << 7));
    if (a->shift == 0x7E) {             /* HDLC flag */
        if (a->nbits > 8)
            aprs_frame_bits(a, a->nbits - 8);
        a->nbits = 0;
    }
}

static void aprs_push(Aprs *a, double freq_hz)
{
    /* discriminator output = CFO + deviation * audio tone */
    a->dc += (freq_hz - a->dc) * (1.0 / (g_fs * 0.02));
    double audio = freq_hz - a->dc;
    double alpha = 1.0 - exp(-2 * M_PI * 800.0 / g_fs);
    double power[2];
    for (int t = 0; t < 2; t++) {
        double re = a->osc_re[t] * a->rot_re[t]
                  - a->osc_im[t] * a->rot_im[t];
        double im = a->osc_re[t] * a->rot_im[t]
                  + a->osc_im[t] * a->rot_re[t];
        a->osc_re[t] = re; a->osc_im[t] = im;
        a->lp_re[t] += (audio * re - a->lp_re[t]) * alpha;
        a->lp_im[t] += (audio * im - a->lp_im[t]) * alpha;
        power[t] = a->lp_re[t] * a->lp_re[t]
                 + a->lp_im[t] * a->lp_im[t];
    }
    /* hysteresis so noise between tones does not chatter */
    if (power[0] > power[1] * 1.2)
        a->level = 1;
    else if (power[1] > power[0] * 1.2)
        a->level = 0;
    int bit;
    if (dpll_push(&a->dpll, a->level, &bit))
        aprs_bit(a, bit);
}

/* ---------------- POCSAG ---------------- */

#define POCSAG_SYNC 0x7CD215D8u
#define POCSAG_IDLE 0x7A89C197u
#define BCH_POLY 0x769u         /* x^10+x^9+x^8+x^6+x^5+x^3+1 */

typedef struct {
    int baud;
    Dpll dpll;
    uint32_t shift;
    int in_batch;               /* codewords collected, -1 = hunt */
    uint32_t mask;              /* 0 or 0xFFFFFFFF (inverted) */
    uint32_t codewords[16];
    int errors[16];
    int bitpos;                 /* bits in current codeword */
} PocsagChan;

typedef struct {
    PocsagChan chan[3];
    double dc;                  /* CFO tracker */
    double dev;                 /* EMA of |freq - dc| */
    int level;
    long batches;
} Pocsag;

/* BCH(31,21) syndrome of the top 31 bits + even parity check.
 * Returns error count after correcting up to 2 bit flips, or
 * -1 when uncorrectable; corrected word in *out. */
static int bch_check(uint32_t cw)
{
    uint32_t v = cw >> 1;
    for (int i = 30; i >= 10; i--)
        if (v & (1u << i))
            v ^= BCH_POLY << (i - 10);
    int parity = __builtin_parity(cw);
    return (v == 0 && parity == 0) ? 0 : -1;
}

static int bch_correct(uint32_t cw, uint32_t *out)
{
    if (bch_check(cw) == 0) { *out = cw; return 0; }
    for (int i = 0; i < 32; i++) {
        uint32_t t = cw ^ (1u << i);
        if (bch_check(t) == 0) { *out = t; return 1; }
    }
    for (int i = 0; i < 32; i++)
        for (int j = i + 1; j < 32; j++) {
            uint32_t t = cw ^ (1u << i) ^ (1u << j);
            if (bch_check(t) == 0) { *out = t; return 2; }
        }
    *out = cw;
    return -1;
}

static void pocsag_emit(Pocsag *p, PocsagChan *c)
{
    int valid = 0, near = 0;
    for (int i = 0; i < 16; i++) {
        if (c->errors[i] >= 0) valid++;
        if (c->errors[i] >= 0 && c->errors[i] <= 1) near++;
    }
    /* A false sync (wrong baud/polarity on noise or on another
     * baud's preamble) rarely yields a mostly-valid batch. */
    if (valid < 12 || near < 8)
        return;
    printf("{\"event\":\"batch\",\"mode\":\"pocsag\",\"baud\":%d,"
           "\"inverted\":%d,\"level_dbfs\":%.1f,\"cfo_hz\":%d,"
           "\"dev_hz\":%d,\"codewords\":[",
           c->baud, c->mask ? 1 : 0, level_dbfs(),
           (int)lrint(p->dc), (int)lrint(p->dev));
    for (int i = 0; i < 16; i++)
        printf("%s%u", i ? "," : "", c->codewords[i]);
    printf("],\"errors\":[");
    for (int i = 0; i < 16; i++)
        printf("%s%d", i ? "," : "", c->errors[i]);
    printf("]}\n");
    fflush(stdout);
    p->batches++;
}

static void pocsag_bit(Pocsag *p, PocsagChan *c, int bit)
{
    c->shift = (c->shift << 1) | (uint32_t)bit;
    if (c->in_batch < 0) {              /* hunting for sync */
        if (c->shift == POCSAG_SYNC || c->shift == ~POCSAG_SYNC) {
            c->mask = (c->shift == POCSAG_SYNC) ? 0 : 0xFFFFFFFFu;
            c->in_batch = 0;
            c->bitpos = 0;
        }
        return;
    }
    if (++c->bitpos < 32)       /* collecting one codeword */
        return;
    c->bitpos = 0;
    uint32_t raw = c->shift ^ c->mask;
    uint32_t fixed;
    int err = bch_correct(raw, &fixed);
    c->codewords[c->in_batch] = fixed;
    c->errors[c->in_batch] = err;
    if (++c->in_batch == 16) {
        pocsag_emit(p, c);
        c->in_batch = -1;               /* next sync re-hunted */
    }
}

static void pocsag_init(Pocsag *p)
{
    memset(p, 0, sizeof(*p));
    const int bauds[3] = {512, 1200, 2400};
    for (int i = 0; i < 3; i++) {
        p->chan[i].baud = bauds[i];
        p->chan[i].in_batch = -1;
        dpll_init(&p->chan[i].dpll, bauds[i]);
    }
    p->level = 1;
}

static void pocsag_push(Pocsag *p, double freq_hz)
{
    /* Track CFO only while a carrier is present; discriminator
     * noise between bursts would drag the slicer threshold. */
    if (g_level > 0.01)
        p->dc += (freq_hz - p->dc) * (1.0 / (g_fs * 0.25));
    double f = freq_hz - p->dc;
    if (g_level > 0.01)
        p->dev += (fabs(f) - p->dev) * 0.001;
    /* positive deviation = binary 1; hysteresis +-400 Hz */
    if (f > 400)
        p->level = 1;
    else if (f < -400)
        p->level = 0;
    for (int i = 0; i < 3; i++) {
        int bit;
        if (dpll_push(&p->chan[i].dpll, p->level, &bit))
            pocsag_bit(p, &p->chan[i], bit);
    }
}

/* ---------------- main ---------------- */

int main(int argc, char **argv)
{
    const char *mode = argc > 1 ? argv[1] : "";
    for (int i = 2; i + 1 < argc; i++)
        if (strcmp(argv[i], "--rate") == 0)
            g_rate_in = atof(argv[i + 1]);
    if (strcmp(mode, "aprs") != 0 && strcmp(mode, "pocsag") != 0) {
        fprintf(stderr, "usage: bricksdr_afsk aprs|pocsag "
                        "[--rate HZ]\n");
        return 2;
    }
    g_decim = (int)lrint(g_rate_in / FS_OUT);
    if (g_decim < 1)
        g_decim = 1;
    g_fs = g_rate_in / g_decim;
    fir_init();

    Aprs aprs;
    Pocsag pocsag;
    if (strcmp(mode, "aprs") == 0)
        aprs_init(&aprs);
    else
        pocsag_init(&pocsag);

    static uint8_t buf[65536];
    size_t n;
    int carry = -1;                     /* odd byte across reads */
    while ((n = fread(buf, 1, sizeof(buf), stdin)) > 0) {
        size_t i = 0;
        if (carry >= 0 && n > 0) {
            double freq;
            if (dsp_push((carry - 127.5) / 127.5,
                         (buf[0] - 127.5) / 127.5, &freq)) {
                if (mode[0] == 'a') aprs_push(&aprs, freq);
                else pocsag_push(&pocsag, freq);
            }
            carry = -1;
            i = 1;
        }
        for (; i + 1 < n; i += 2) {
            double freq;
            if (dsp_push((buf[i] - 127.5) / 127.5,
                         (buf[i + 1] - 127.5) / 127.5, &freq)) {
                if (mode[0] == 'a') aprs_push(&aprs, freq);
                else pocsag_push(&pocsag, freq);
            }
        }
        if (i < n)
            carry = buf[i];
    }
    if (mode[0] == 'a')
        fprintf(stderr, "aprs: %ld frames ok, %ld FCS fail\n",
                aprs.frames_ok, aprs.frames_bad);
    else
        fprintf(stderr, "pocsag: %ld batches\n", pocsag.batches);
    return 0;
}
