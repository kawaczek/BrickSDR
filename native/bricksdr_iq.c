/*
 * BrickSDR IQ helper.
 *
 * One rtl_sdr IQ stream (uint8 I/Q on stdin) feeds both:
 *   - spectrum records for the waterfall (binary, --spec-fd), and
 *   - demodulated mono S16_LE 48 kHz audio on stdout (WFM/NFM/AM).
 *
 * The channel filter is a cascade of windowed-sinc FIR decimators.
 * Its final cutoff is bandwidth/2, so --bandwidth is the actual RF
 * channel width, not a UI label.  Keeping this in C avoids asking
 * CPython (no numpy on the Brick) to touch every IQ sample.
 *
 * Spectrum record: "BSP1", uint16le bins, uint16le reserved,
 * then bins * int16le magnitude in dB*10, fftshifted.
 */
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define FFT_N 512
#define MAX_STAGES 8
#define AUDIO_RATE 48000
#define SPEC_INTERVAL_US 60000

typedef struct {
    float i;
    float q;
} complexf;

typedef struct {
    int factor;
    int taps;
    int pos;
    int count;
    float *coef;
    float *hist_i;
    float *hist_q;
} decim_t;

typedef struct {
    int factor;
    int taps;
    int pos;
    int count;
    float *coef;
    float *hist;
} decim_real_t;

static const char *g_mode = "off";
static int g_input_rate = 1024000;
static int g_bandwidth = 200000;
static double g_squelch_db = -999.0;  /* channel-power gate, -999 = off */
static int g_spec_fd = -1;
static int g_channel_rate = 0;

static decim_t g_stages[MAX_STAGES];
static int g_stage_count = 0;
static decim_real_t g_audio_decim;
static bool g_audio_decim_enabled = false;

static complexf g_prev_channel = {0.0f, 0.0f};
static bool g_have_prev = false;
static float g_deemph = 0.0f;
static float g_am_dc = 0.0f;
static float g_am_rms = 0.05f;
static float g_audio_hp_x = 0.0f;
static float g_audio_hp_y = 0.0f;

/* Squelch: EMA of filtered channel power (dBFS, sine amplitude
 * preserved by the normalized FIR cascade), 3 dB hysteresis and
 * ~300 ms hang so syllables do not chop. The gate gain ramps
 * over ~10 ms to avoid clicks. State is reported to the UI in
 * BSQ1 records next to every spectrum record. */
static float g_chan_power = 0.0f;
static float g_sql_alpha = 0.001f;
static bool g_sql_open = true;
static long g_sql_hang = 0;
static float g_sql_gain = 1.0f;

/* Linear resampler state (intermediate audio rate -> 48 kHz). */
static int g_audio_in_rate = 0;
static double g_resample_pos = 0.0;
static float g_resample_prev = 0.0f;
static bool g_resample_have_prev = false;

static int16_t g_pcm[1024];
static int g_pcm_count = 0;
static bool g_pcm_broken = false;
static bool g_spec_broken = false;
static int g_pcm_peak_interval = 0;

static uint8_t g_iq_ring[FFT_N * 2];
static int g_iq_ring_pos = 0;
static long long g_samples_seen = 0;
static long long g_next_spec_sample = 0;

static void die(const char *msg)
{
    fprintf(stderr, "bricksdr_iq: %s\n", msg);
    exit(2);
}

static float sinc_norm(float x)
{
    if (fabsf(x) < 1e-8f)
        return 1.0f;
    x *= (float)M_PI;
    return sinf(x) / x;
}

static float *make_lowpass(int taps, double cutoff_hz, double sample_rate)
{
    float *coef = malloc((size_t)taps * sizeof(float));
    if (!coef)
        die("out of memory");
    double fc = cutoff_hz / sample_rate; /* cycles/sample */
    if (fc > 0.49)
        fc = 0.49;
    if (fc < 0.0005)
        fc = 0.0005;
    double sum = 0.0;
    int mid = taps / 2;
    for (int n = 0; n < taps; n++) {
        int m = n - mid;
        /* Blackman window: good stopband for adjacent channels. */
        double w = 0.42 - 0.5 * cos(2.0 * M_PI * n / (taps - 1)) +
                   0.08 * cos(4.0 * M_PI * n / (taps - 1));
        double v = 2.0 * fc * sinc_norm((float)(2.0 * fc * m)) * w;
        coef[n] = (float)v;
        sum += v;
    }
    if (fabs(sum) < 1e-12)
        die("bad filter");
    for (int n = 0; n < taps; n++)
        coef[n] = (float)(coef[n] / sum);
    return coef;
}

static void add_stage(int factor, int taps, double cutoff_hz, int in_rate)
{
    if (g_stage_count >= MAX_STAGES)
        die("too many filter stages");
    decim_t *d = &g_stages[g_stage_count++];
    memset(d, 0, sizeof(*d));
    d->factor = factor;
    d->taps = taps;
    d->coef = make_lowpass(taps, cutoff_hz, in_rate);
    d->hist_i = calloc((size_t)taps, sizeof(float));
    d->hist_q = calloc((size_t)taps, sizeof(float));
    if (!d->hist_i || !d->hist_q)
        die("out of memory");
}

static bool decim_push(decim_t *d, complexf in, complexf *out)
{
    d->hist_i[d->pos] = in.i;
    d->hist_q[d->pos] = in.q;
    d->pos++;
    if (d->pos == d->taps)
        d->pos = 0;
    d->count++;
    if (d->count < d->factor)
        return false;
    d->count = 0;

    /* Coefficients are symmetric; pair samples to halve multiplies. */
    float sum_i = 0.0f;
    float sum_q = 0.0f;
    int newest = d->pos - 1;
    if (newest < 0)
        newest += d->taps;
    int half = d->taps / 2;
    for (int k = 0; k < half; k++) {
        int a = newest - k;
        if (a < 0)
            a += d->taps;
        int b = newest - (d->taps - 1 - k);
        while (b < 0)
            b += d->taps;
        float c = d->coef[k];
        sum_i += c * (d->hist_i[a] + d->hist_i[b]);
        sum_q += c * (d->hist_q[a] + d->hist_q[b]);
    }
    if (d->taps & 1) {
        int a = newest - half;
        if (a < 0)
            a += d->taps;
        float c = d->coef[half];
        sum_i += c * d->hist_i[a];
        sum_q += c * d->hist_q[a];
    }
    out->i = sum_i;
    out->q = sum_q;
    return true;
}

static void setup_audio_decim(int in_rate, int factor, double cutoff_hz)
{
    memset(&g_audio_decim, 0, sizeof(g_audio_decim));
    g_audio_decim.factor = factor;
    g_audio_decim.taps = factor >= 8 ? 127 : 63;
    g_audio_decim.coef = make_lowpass(g_audio_decim.taps, cutoff_hz, in_rate);
    g_audio_decim.hist = calloc((size_t)g_audio_decim.taps, sizeof(float));
    if (!g_audio_decim.hist)
        die("out of memory");
    g_audio_decim_enabled = factor > 1;
    g_audio_in_rate = in_rate / factor;
}

static bool decim_real_push(decim_real_t *d, float in, float *out)
{
    d->hist[d->pos] = in;
    d->pos++;
    if (d->pos == d->taps)
        d->pos = 0;
    d->count++;
    if (d->count < d->factor)
        return false;
    d->count = 0;
    float sum = 0.0f;
    int newest = d->pos - 1;
    if (newest < 0)
        newest += d->taps;
    int half = d->taps / 2;
    for (int k = 0; k < half; k++) {
        int a = newest - k;
        if (a < 0)
            a += d->taps;
        int b = newest - (d->taps - 1 - k);
        while (b < 0)
            b += d->taps;
        sum += d->coef[k] * (d->hist[a] + d->hist[b]);
    }
    if (d->taps & 1) {
        int a = newest - half;
        if (a < 0)
            a += d->taps;
        sum += d->coef[half] * d->hist[a];
    }
    *out = sum;
    return true;
}

static bool write_all(int fd, const void *buf, size_t len, bool *broken)
{
    const uint8_t *p = buf;
    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n > 0) {
            p += n;
            len -= (size_t)n;
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            /* Spectrum fd is nonblocking: drop this record rather
             * than stall audio. Records are < PIPE_BUF, so a pipe
             * write is all-or-nothing and cannot corrupt framing. */
            return false;
        } else {
            if (broken)
                *broken = true;
            return false;
        }
    }
    return true;
}

static void flush_pcm(void)
{
    if (g_pcm_count == 0 || g_pcm_broken) {
        g_pcm_count = 0;
        return;
    }
    write_all(STDOUT_FILENO, g_pcm, (size_t)g_pcm_count * sizeof(int16_t),
              &g_pcm_broken);
    g_pcm_count = 0;
}

static void push_pcm(float x)
{
    if (x > 1.0f)
        x = 1.0f;
    else if (x < -1.0f)
        x = -1.0f;
    int16_t sample = (int16_t)lrintf(x * 30000.0f);
    int mag = sample < 0 ? -sample : sample;
    if (mag > g_pcm_peak_interval)
        g_pcm_peak_interval = mag;
    g_pcm[g_pcm_count++] = sample;
    if (g_pcm_count == (int)(sizeof(g_pcm) / sizeof(g_pcm[0])))
        flush_pcm();
}

static void resample_push(float x)
{
    if (!g_resample_have_prev) {
        g_resample_prev = x;
        g_resample_have_prev = true;
        g_resample_pos = 0.0;
        return;
    }
    double step = (double)g_audio_in_rate / AUDIO_RATE;
    while (g_resample_pos < 1.0) {
        float y = (float)(g_resample_prev +
                          (x - g_resample_prev) * g_resample_pos);
        push_pcm(y);
        g_resample_pos += step;
    }
    g_resample_pos -= 1.0;
    g_resample_prev = x;
}

static void audio_push(float x)
{
    float y;
    if (g_audio_decim_enabled) {
        if (decim_real_push(&g_audio_decim, x, &y))
            resample_push(y);
    } else {
        resample_push(x);
    }
}

/* ================= RDS (57 kHz) =================
 * RDS decoder from the MPX signal (before de-emphasis and the
 * audio filter): Costas loop on the 57 kHz subcarrier, I/Q
 * low-pass filter, biphase chip integration (2375 chips/s) with
 * early/late timing correction, differential decoding, block
 * synchronization (syndrome + A/B/C/C'/D offsets) and parsing of
 * groups 0A/0B (PS) and 2A/2B (RadioText). The result goes over
 * the spectrum pipe as a "BRD1" record + uint16le length + text
 * "PS=..;PI=..;RT=..;SYNC=..".
 * RDS amplitude is only ~2 kHz of deviation out of 75 kHz, so
 * with a channel bandwidth < 160 kHz the channel filter cuts
 * the subcarrier.
 */
#define RDS_CARRIER 57000.0
#define RDS_CHIP_RATE 2375.0
#define RDS_RING 16384

typedef struct {
    float b0, b1, b2, a1, a2;
    float x1, x2, y1, y2;
} biquad_t;

static void biquad_lowpass(biquad_t *b, double fc, double fs, double q)
{
    double w = 2.0 * M_PI * fc / fs;
    double alpha = sin(w) / (2.0 * q);
    double cw = cos(w);
    double a0 = 1.0 + alpha;
    b->b0 = (float)(((1.0 - cw) / 2.0) / a0);
    b->b1 = (float)((1.0 - cw) / a0);
    b->b2 = b->b0;
    b->a1 = (float)((-2.0 * cw) / a0);
    b->a2 = (float)((1.0 - alpha) / a0);
    b->x1 = b->x2 = b->y1 = b->y2 = 0.0f;
}

static float biquad_push(biquad_t *b, float x)
{
    float y = b->b0 * x + b->b1 * b->x1 + b->b2 * b->x2
              - b->a1 * b->y1 - b->a2 * b->y2;
    b->x2 = b->x1; b->x1 = x;
    b->y2 = b->y1; b->y1 = y;
    return y;
}

typedef struct {
    int skip;               /* chips to skip (pairing phase) */
    bool have_first;
    float first;
    int prev_enc;
    uint32_t shift;         /* last 26 bits */
    int bits_filled;
    bool synced;
    int expect;             /* 0=A 1=B 2=C 3=D */
    int bits_in_block;
    uint16_t blocks[4];
    bool block_ok[4];
    bool c_prime;
    int bad_streak;
    long groups;
    long bad_blocks;
} rds_dec_t;

static bool g_rds_enabled = false;
static biquad_t g_rds_lp_i, g_rds_lp_q;
static double g_rds_phase = 0.0;
static double g_rds_freq_off = 0.0;   /* rad/sample */
static float g_rds_power = 0.0f;
static float g_rds_ring[RDS_RING];
static long long g_rds_samples = 0;
static double g_rds_next_chip = 0.0;
static rds_dec_t g_rds_dec[2];
static char g_rds_ps[9] = "";
static char g_rds_rt[65] = "";
static int g_rds_rt_ab = -1;
static unsigned g_rds_pi = 0;
static int g_rds_pty = -1;
static long long g_rds_next_heartbeat = 0;
static bool g_rds_dirty = false;

static const uint16_t RDS_OFFSETS[4] = {0x0FC, 0x198, 0x168, 0x1B4};
#define RDS_OFFSET_CP 0x350

static uint16_t rds_syndrome(uint32_t block26)
{
    uint32_t reg = 0;
    for (int i = 25; i >= 0; i--) {
        reg = (reg << 1) | ((block26 >> i) & 1u);
        if (reg & 0x400u)
            reg ^= 0x5B9u;      /* x^10+x^8+x^7+x^5+x^4+x^3+1 */
    }
    return (uint16_t)(reg & 0x3FFu);
}

static char rds_char(uint16_t v)
{
    v &= 0xFF;
    return (v >= 0x20 && v < 0x7F && v != ';') ? (char)v : ' ';
}

static void rds_send_record(void)
{
    if (g_spec_fd < 0 || g_spec_broken)
        return;
    long groups = g_rds_dec[0].groups + g_rds_dec[1].groups;
    long bad = g_rds_dec[0].bad_blocks + g_rds_dec[1].bad_blocks;
    int synced = (g_rds_dec[0].synced || g_rds_dec[1].synced) ? 1 : 0;
    char payload[192];
    int n = snprintf(payload, sizeof(payload),
                     "PS=%s;PI=%04X;PTY=%d;RT=%s;SYNC=%d;GRP=%ld;ERR=%ld",
                     g_rds_ps, g_rds_pi, g_rds_pty, g_rds_rt,
                     synced, groups, bad);
    if (n < 0)
        return;
    if (n > (int)sizeof(payload) - 1)
        n = (int)sizeof(payload) - 1;
    uint8_t packet[6 + 192];
    memcpy(packet, "BRD1", 4);
    packet[4] = (uint8_t)(n & 0xff);
    packet[5] = (uint8_t)((n >> 8) & 0xff);
    memcpy(packet + 6, payload, (size_t)n);
    write_all(g_spec_fd, packet, (size_t)(6 + n), &g_spec_broken);
    g_rds_dirty = false;
}

static void rds_parse_group(const uint16_t *b, bool c_prime)
{
    unsigned type = (b[1] >> 12) & 0xF;
    unsigned version_b = (b[1] >> 11) & 1;
    g_rds_pi = b[0];
    g_rds_pty = (b[1] >> 5) & 0x1F;
    if (type == 0) {                    /* PS: station name, 8 chars */
        int seg = b[1] & 3;
        char c0 = rds_char(b[3] >> 8);
        char c1 = rds_char(b[3]);
        if (g_rds_ps[seg * 2] != c0 || g_rds_ps[seg * 2 + 1] != c1) {
            if (!g_rds_ps[0])
                memset(g_rds_ps, ' ', 8), g_rds_ps[8] = 0;
            g_rds_ps[seg * 2] = c0;
            g_rds_ps[seg * 2 + 1] = c1;
            g_rds_dirty = true;
        }
    } else if (type == 2) {             /* RadioText */
        int ab = (b[1] >> 4) & 1;
        int seg = b[1] & 0xF;
        if (ab != g_rds_rt_ab) {
            g_rds_rt_ab = ab;
            memset(g_rds_rt, ' ', 64);
            g_rds_rt[64] = 0;
            g_rds_dirty = true;
        }
        if (!version_b && !c_prime) {   /* 2A: 4 chars from blocks 3+4 */
            char cs[4] = {rds_char(b[2] >> 8), rds_char(b[2]),
                          rds_char(b[3] >> 8), rds_char(b[3])};
            for (int i = 0; i < 4; i++) {
                int pos = seg * 4 + i;
                if (pos < 64 && g_rds_rt[pos] != cs[i]) {
                    g_rds_rt[pos] = cs[i];
                    g_rds_dirty = true;
                }
            }
        } else if (version_b && seg < 16) {  /* 2B: 2 chars from block 4 */
            char cs[2] = {rds_char(b[3] >> 8), rds_char(b[3])};
            for (int i = 0; i < 2; i++) {
                int pos = seg * 2 + i;
                if (pos < 32 && g_rds_rt[pos] != cs[i]) {
                    g_rds_rt[pos] = cs[i];
                    g_rds_dirty = true;
                }
            }
        }
        /* 0x0D = end of text: trim when sending in Python */
    }
}

static void rds_feed_bit(rds_dec_t *d, int enc_bit)
{
    int bit = enc_bit ^ d->prev_enc;    /* differential decoding */
    d->prev_enc = enc_bit;
    d->shift = ((d->shift << 1) | (uint32_t)bit) & 0x3FFFFFFu;
    if (d->bits_filled < 26)
        d->bits_filled++;
    if (d->bits_filled < 26)
        return;
    if (!d->synced) {
        uint16_t syn = rds_syndrome(d->shift);
        for (int k = 0; k < 4; k++) {
            if (syn == RDS_OFFSETS[k] ||
                (k == 2 && syn == RDS_OFFSET_CP)) {
                d->synced = true;
                d->bad_streak = 0;
                d->blocks[k] = (uint16_t)(d->shift >> 10);
                d->block_ok[k] = true;
                if (k == 2)
                    d->c_prime = syn == RDS_OFFSET_CP;
                for (int j = 0; j < 4; j++)
                    if (j != k)
                        d->block_ok[j] = false;
                d->expect = (k + 1) % 4;
                d->bits_in_block = 0;
                return;
            }
        }
        return;
    }
    d->bits_in_block++;
    if (d->bits_in_block < 26)
        return;
    d->bits_in_block = 0;
    uint16_t syn = rds_syndrome(d->shift);
    bool ok = syn == RDS_OFFSETS[d->expect] ||
              (d->expect == 2 && syn == RDS_OFFSET_CP);
    if (ok) {
        d->bad_streak = 0;
        d->blocks[d->expect] = (uint16_t)(d->shift >> 10);
        d->block_ok[d->expect] = true;
        if (d->expect == 2)
            d->c_prime = syn == RDS_OFFSET_CP;
        if (d->expect == 3) {
            d->groups++;
            if (d->block_ok[0] && d->block_ok[1] &&
                d->block_ok[2] && d->block_ok[3])
                rds_parse_group(d->blocks, d->c_prime);
            for (int j = 0; j < 4; j++)
                d->block_ok[j] = false;
        }
        d->expect = (d->expect + 1) % 4;
    } else {
        d->bad_blocks++;
        d->block_ok[d->expect] = false;
        d->expect = (d->expect + 1) % 4;
        if (++d->bad_streak > 6) {
            d->synced = false;
            d->bits_filled = 0;
        }
    }
}

static void rds_feed_chip(float chip)
{
    for (int i = 0; i < 2; i++) {
        rds_dec_t *d = &g_rds_dec[i];
        if (d->skip > 0) {
            d->skip--;
            continue;
        }
        if (!d->have_first) {
            d->first = chip;
            d->have_first = true;
        } else {
            float v = d->first - chip;  /* biphase: chip1 - chip2 */
            d->have_first = false;
            rds_feed_bit(d, v > 0.0f ? 1 : 0);
        }
    }
}

static float rds_integrate(double start, double end)
{
    long long a = llrint(start);
    long long b = llrint(end);
    if (a < 0)
        a = 0;
    float sum = 0.0f;
    for (long long i = a; i < b; i++)
        sum += g_rds_ring[i % RDS_RING];
    return sum;
}

static void rds_init(int channel_rate)
{
    g_rds_enabled = channel_rate >= 128000;
    if (!g_rds_enabled)
        return;
    biquad_lowpass(&g_rds_lp_i, 2400.0, channel_rate, 0.7071);
    biquad_lowpass(&g_rds_lp_q, 2400.0, channel_rate, 0.7071);
    memset(g_rds_dec, 0, sizeof(g_rds_dec));
    g_rds_dec[1].skip = 1;      /* second chip pairing phase */
    g_rds_ps[0] = 0;
    g_rds_rt[0] = 0;
    g_rds_rt_ab = -1;
    g_rds_pi = 0;
    g_rds_pty = -1;
    g_rds_phase = 0.0;
    g_rds_freq_off = 0.0;
    g_rds_power = 0.0f;
    g_rds_samples = 0;
    g_rds_next_chip = channel_rate / RDS_CHIP_RATE;
    g_rds_next_heartbeat = channel_rate * 2LL;
    g_rds_dirty = false;
}

static void rds_push(float mpx)
{
    if (!g_rds_enabled)
        return;
    double step = 2.0 * M_PI * RDS_CARRIER / g_channel_rate;
    g_rds_phase += step + g_rds_freq_off;
    if (g_rds_phase > 2.0 * M_PI)
        g_rds_phase -= 2.0 * M_PI;
    float c = (float)cos(g_rds_phase);
    float s = (float)sin(g_rds_phase);
    float li = biquad_push(&g_rds_lp_i, mpx * c);
    float lq = biquad_push(&g_rds_lp_q, -mpx * s);
    /* Costas loop: error ~0.5*sin(2*dphi), gated by power
     * so noise without RDS does not detune the NCO. */
    float power = li * li + lq * lq;
    g_rds_power += 0.0005f * (power - g_rds_power);
    if (g_rds_power > 2e-6f) {
        float e = li * lq / (power + 1e-9f);
        g_rds_freq_off += 2.0e-7 * e;
        double max_off = 2.0 * M_PI * 300.0 / g_channel_rate;
        if (g_rds_freq_off > max_off)
            g_rds_freq_off = max_off;
        else if (g_rds_freq_off < -max_off)
            g_rds_freq_off = -max_off;
        g_rds_phase += 0.01 * e;
    }
    g_rds_ring[g_rds_samples % RDS_RING] = li;
    g_rds_samples++;

    double spc = g_channel_rate / RDS_CHIP_RATE;
    while (g_rds_samples >= (long long)llrint(g_rds_next_chip)) {
        double end = g_rds_next_chip;
        float chip = rds_integrate(end - spc, end);
        /* early/late on the chip pair: move the boundary toward
         * the larger biphase difference energy */
        float prev = rds_integrate(end - 2.0 * spc, end - spc);
        double off = spc / 4.0;
        float v_e = rds_integrate(end - 2.0 * spc - off, end - spc - off) -
                    rds_integrate(end - spc - off, end - off);
        float v_l = rds_integrate(end - 2.0 * spc + off, end - spc + off) -
                    rds_integrate(end - spc + off, end + off);
        float ae = fabsf(v_e), al = fabsf(v_l);
        if (ae + al > 1e-6f) {
            double adj = (al - ae) / (al + ae) * spc * 0.12;
            if (adj > spc * 0.1)
                adj = spc * 0.1;
            else if (adj < -spc * 0.1)
                adj = -spc * 0.1;
            g_rds_next_chip += adj;
        }
        (void)prev;
        rds_feed_chip(chip);
        g_rds_next_chip += spc;
    }
    if (g_rds_dirty) {
        rds_send_record();
        g_rds_next_heartbeat = g_rds_samples + g_channel_rate * 2LL;
    } else if (g_rds_samples >= g_rds_next_heartbeat) {
        rds_send_record();
        g_rds_next_heartbeat = g_rds_samples + g_channel_rate * 2LL;
    }
}

static void squelch_update(complexf z)
{
    float power = z.i * z.i + z.q * z.q;
    g_chan_power += g_sql_alpha * (power - g_chan_power);
    if (g_squelch_db <= -900.0) {
        g_sql_open = true;
        return;
    }
    double db = 10.0 * log10((double)g_chan_power + 1e-12);
    if (!g_sql_open) {
        if (db >= g_squelch_db) {
            g_sql_open = true;
            g_sql_hang = g_channel_rate * 3 / 10;
        }
    } else if (db >= g_squelch_db - 3.0) {
        g_sql_hang = g_channel_rate * 3 / 10;
    } else if (g_sql_hang > 0) {
        g_sql_hang--;
    } else {
        g_sql_open = false;
    }
}

static void demod_channel_sample(complexf z)
{
    squelch_update(z);
    float audio = 0.0f;
    if (strcmp(g_mode, "AM") == 0) {
        float mag = sqrtf(z.i * z.i + z.q * z.q);
        /* Slow DC estimate + gentle AGC. */
        g_am_dc += 0.0004f * (mag - g_am_dc);
        float x = mag - g_am_dc;
        g_am_rms += 0.0008f * (fabsf(x) - g_am_rms);
        float gain = 0.22f / fmaxf(g_am_rms, 0.015f);
        if (gain > 18.0f)
            gain = 18.0f;
        else if (gain < 0.4f)
            gain = 0.4f;
        audio = x * gain;
    } else {
        if (!g_have_prev) {
            g_prev_channel = z;
            g_have_prev = true;
            return;
        }
        float cross = g_prev_channel.i * z.q - g_prev_channel.q * z.i;
        float dot = g_prev_channel.i * z.i + g_prev_channel.q * z.q;
        g_prev_channel = z;
        float phase = atan2f(cross, dot);
        float deviation = strcmp(g_mode, "WFM") == 0 ? 75000.0f : 5000.0f;
        audio = phase * (float)g_channel_rate /
                (2.0f * (float)M_PI * deviation);
        if (strcmp(g_mode, "WFM") == 0)
            rds_push(audio);    /* MPX: pilot 19k + RDS 57k */
        /* 50 us de-emphasis (Europe). */
        float alpha = 1.0f - expf(-1.0f / ((float)g_channel_rate * 50e-6f));
        g_deemph += alpha * (audio - g_deemph);
        audio = g_deemph;
        if (strcmp(g_mode, "WFM") == 0)
            audio *= 0.78f;       /* headroom for pilot/RDS + overshoot */
        else if (strcmp(g_mode, "NFM") == 0)
            audio *= 0.8f;
    }

    /* Remove DC / very low rumble without touching voice much. */
    float hp = 0.995f * (g_audio_hp_y + audio - g_audio_hp_x);
    g_audio_hp_x = audio;
    g_audio_hp_y = hp;
    /* Squelch gate with a short ramp (no clicks on open/close). */
    float target = g_sql_open ? 1.0f : 0.0f;
    float step = 1.0f / fmaxf(1.0f, g_channel_rate * 0.01f);
    if (g_sql_gain < target) {
        g_sql_gain += step;
        if (g_sql_gain > target)
            g_sql_gain = target;
    } else if (g_sql_gain > target) {
        g_sql_gain -= step;
        if (g_sql_gain < target)
            g_sql_gain = target;
    }
    audio_push(hp * g_sql_gain);
}

static void setup_demod(void)
{
    if (strcmp(g_mode, "off") == 0) {
        g_channel_rate = 0;
        return;
    }

    int rate = g_input_rate;
    if (strcmp(g_mode, "WFM") == 0) {
        int target = g_bandwidth > 200000 ? 512000 : 256000;
        if (target > rate)
            target = rate;
        int factor = rate / target;
        if (factor < 1)
            factor = 1;
        target = rate / factor;
        double cutoff = g_bandwidth / 2.0;
        double max_cutoff = target * 0.46;
        if (cutoff > max_cutoff)
            cutoff = max_cutoff;
        add_stage(factor, 63, cutoff, rate);
        rate = target;
        g_channel_rate = rate;
        g_sql_alpha = 1.0f - expf(-1.0f / (rate * 0.05f));
        rds_init(rate);
        setup_audio_decim(rate, rate / 64000, 15000.0);
        return;
    }

    /* NFM/AM: cascade by 2 so the final narrow FIR is affordable. */
    int target = (strcmp(g_mode, "NFM") == 0 && g_bandwidth > 12500)
                     ? 64000
                     : 32000;
    while (rate > target) {
        int next = rate / 2;
        double cutoff;
        int taps;
        if (next == target) {
            cutoff = g_bandwidth / 2.0;
            taps = 127;
        } else {
            cutoff = next * 0.40;
            taps = 31;
        }
        add_stage(2, taps, cutoff, rate);
        rate = next;
    }
    g_channel_rate = rate;
    g_sql_alpha = 1.0f - expf(-1.0f / (rate * 0.05f));
    if (rate == 64000)
        setup_audio_decim(rate, 2, 12000.0);
    else {
        g_audio_decim_enabled = false;
        g_audio_in_rate = rate;
    }
}

static void fft512(float *re, float *im)
{
    /* Bit reversal. */
    for (int i = 1, j = 0; i < FFT_N; i++) {
        int bit = FFT_N >> 1;
        for (; j & bit; bit >>= 1)
            j ^= bit;
        j ^= bit;
        if (i < j) {
            float tr = re[i]; re[i] = re[j]; re[j] = tr;
            float ti = im[i]; im[i] = im[j]; im[j] = ti;
        }
    }
    for (int len = 2; len <= FFT_N; len <<= 1) {
        double ang = -2.0 * M_PI / len;
        float wr = (float)cos(ang);
        float wi = (float)sin(ang);
        int half = len / 2;
        for (int base = 0; base < FFT_N; base += len) {
            float cwr = 1.0f;
            float cwi = 0.0f;
            for (int k = 0; k < half; k++) {
                int a = base + k;
                int b = a + half;
                float vr = re[b] * cwr - im[b] * cwi;
                float vi = re[b] * cwi + im[b] * cwr;
                re[b] = re[a] - vr;
                im[b] = im[a] - vi;
                re[a] += vr;
                im[a] += vi;
                float nwr = cwr * wr - cwi * wi;
                cwi = cwr * wi + cwi * wr;
                cwr = nwr;
            }
        }
    }
}

static void send_spectrum(void)
{
    if (g_spec_fd < 0 || g_spec_broken || g_samples_seen < FFT_N)
        return;
    float re[FFT_N];
    float im[FFT_N];
    for (int n = 0; n < FFT_N; n++) {
        int idx = (g_iq_ring_pos + n * 2) % (FFT_N * 2);
        float win = 0.5f - 0.5f * cosf(2.0f * (float)M_PI * n / (FFT_N - 1));
        re[n] = (g_iq_ring[idx] - 127.5f) * win;
        im[n] = (g_iq_ring[idx + 1] - 127.5f) * win;
    }
    fft512(re, im);

    /* BSQ1: channel level + squelch state for the UI (S-meter/SQL
     * indicator): int16le channel dBFS*10, uint8 open, uint8 pad. */
    {
        uint8_t sq[8];
        double db = g_channel_rate > 0
                        ? 10.0 * log10((double)g_chan_power + 1e-12)
                        : -120.0;
        long v = lrint(db * 10.0);
        if (v > 32767)
            v = 32767;
        else if (v < -32768)
            v = -32768;
        int16_t sv = (int16_t)v;
        memcpy(sq, "BSQ1", 4);
        sq[4] = (uint8_t)(sv & 0xff);
        sq[5] = (uint8_t)(((uint16_t)sv >> 8) & 0xff);
        sq[6] = g_sql_open ? 1 : 0;
        sq[7] = 0;
        write_all(g_spec_fd, sq, sizeof(sq), &g_spec_broken);
    }

    uint8_t packet[8 + FFT_N * 2];
    memcpy(packet, "BSP1", 4);
    packet[4] = FFT_N & 0xff;
    packet[5] = (FFT_N >> 8) & 0xff;
    /* reserved field carries PCM peak since previous spectrum record;
     * BrickSDR selftest/UI use it as proof audio is flowing. */
    packet[6] = g_pcm_peak_interval & 0xff;
    packet[7] = (g_pcm_peak_interval >> 8) & 0xff;
    g_pcm_peak_interval = 0;
    for (int n = 0; n < FFT_N; n++) {
        int src = (n + FFT_N / 2) % FFT_N;
        double power = (double)re[src] * re[src] + (double)im[src] * im[src];
        double db = 10.0 * log10(power + 1e-9);
        long v = lrint(db * 10.0);
        if (v > 32767)
            v = 32767;
        else if (v < -32768)
            v = -32768;
        int16_t s = (int16_t)v;
        packet[8 + n * 2] = (uint8_t)(s & 0xff);
        packet[8 + n * 2 + 1] = (uint8_t)(((uint16_t)s >> 8) & 0xff);
    }
    write_all(g_spec_fd, packet, sizeof(packet), &g_spec_broken);
}

static void process_iq(const uint8_t *buf, size_t len)
{
    size_t samples = len / 2;
    for (size_t n = 0; n < samples; n++) {
        uint8_t bi = buf[n * 2];
        uint8_t bq = buf[n * 2 + 1];
        g_iq_ring[g_iq_ring_pos] = bi;
        g_iq_ring[g_iq_ring_pos + 1] = bq;
        g_iq_ring_pos += 2;
        if (g_iq_ring_pos >= FFT_N * 2)
            g_iq_ring_pos = 0;
        g_samples_seen++;

        if (g_stage_count > 0) {
            complexf z = {(bi - 127.5f) / 127.5f,
                          (bq - 127.5f) / 127.5f};
            bool ok = true;
            for (int s = 0; s < g_stage_count; s++) {
                complexf out;
                if (!decim_push(&g_stages[s], z, &out)) {
                    ok = false;
                    break;
                }
                z = out;
            }
            if (ok)
                demod_channel_sample(z);
        }

        if (g_samples_seen >= g_next_spec_sample) {
            send_spectrum();
            long long interval =
                (long long)g_input_rate * SPEC_INTERVAL_US / 1000000LL;
            if (interval < FFT_N)
                interval = FFT_N;
            g_next_spec_sample = g_samples_seen + interval;
        }
    }
}

static void usage(void)
{
    fprintf(stderr,
            "usage: bricksdr_iq --mode off|WFM|NFM|AM --rate HZ "
            "--bandwidth HZ --spec-fd FD [--squelch-db DB]\n");
}

int main(int argc, char **argv)
{
    signal(SIGPIPE, SIG_IGN);
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc)
            g_mode = argv[++i];
        else if (strcmp(argv[i], "--rate") == 0 && i + 1 < argc)
            g_input_rate = atoi(argv[++i]);
        else if (strcmp(argv[i], "--bandwidth") == 0 && i + 1 < argc)
            g_bandwidth = atoi(argv[++i]);
        else if (strcmp(argv[i], "--spec-fd") == 0 && i + 1 < argc)
            g_spec_fd = atoi(argv[++i]);
        else if (strcmp(argv[i], "--squelch-db") == 0 && i + 1 < argc)
            g_squelch_db = atof(argv[++i]);
        else {
            usage();
            return 2;
        }
    }
    if (strcmp(g_mode, "off") != 0 && strcmp(g_mode, "WFM") != 0 &&
        strcmp(g_mode, "NFM") != 0 && strcmp(g_mode, "AM") != 0) {
        usage();
        return 2;
    }
    if (g_input_rate < 128000 || g_bandwidth < 1000)
        die("bad rate/bandwidth");

    if (g_spec_fd >= 0) {
        int flags = fcntl(g_spec_fd, F_GETFL, 0);
        if (flags >= 0)
            fcntl(g_spec_fd, F_SETFL, flags | O_NONBLOCK);
    }
    /* Start with the gate closed when squelch is set, so band
     * noise does not burst through while the power EMA settles. */
    g_sql_open = g_squelch_db <= -900.0;
    g_sql_gain = g_sql_open ? 1.0f : 0.0f;
    setup_demod();
    fprintf(stderr,
            "bricksdr_iq: mode=%s rate=%d bandwidth=%d channel_rate=%d "
            "squelch_db=%.0f\n",
            g_mode, g_input_rate, g_bandwidth, g_channel_rate,
            g_squelch_db);
    fflush(stderr);

    uint8_t buf[65536];
    uint8_t carry = 0;
    bool have_carry = false;
    for (;;) {
        ssize_t n = read(STDIN_FILENO, buf, sizeof(buf));
        if (n == 0)
            break;
        if (n < 0) {
            if (errno == EINTR)
                continue;
            fprintf(stderr, "bricksdr_iq: read: %s\n", strerror(errno));
            flush_pcm();
            return 1;
        }
        if (have_carry) {
            uint8_t pair[2] = {carry, buf[0]};
            process_iq(pair, 2);
            have_carry = false;
            if (n > 1)
                process_iq(buf + 1, (size_t)n - 1);
            if (((n - 1) & 1) && n > 1) {
                /* process_iq consumed floor((n-1)/2) pairs; the odd
                 * trailing byte was not consumed. */
                carry = buf[n - 1];
                have_carry = true;
            }
        } else {
            process_iq(buf, (size_t)n);
            if (n & 1) {
                carry = buf[n - 1];
                have_carry = true;
            }
        }
        /* Keep audio latency low even when input arrives in bursts. */
        if (g_pcm_count >= 480)
            flush_pcm();
    }
    flush_pcm();
    return 0;
}
