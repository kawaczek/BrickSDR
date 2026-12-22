/*
 * BrickSDR generic LoRa decoder helper (LoRaWAN / Meshtastic /
 * MeshCore parameters), staging version.
 *
 * Generalized from native/bricksdr_meshcore.c (SF8/BW62.5/sync
 * 0x12, verified on air).  Reads uint8 I/Q on stdin at --rate
 * samples/s, which must be exactly 2x or 4x --bw (oversampling
 * OS), and decodes explicit-header LoRa frames of one configured
 * kind:
 *
 *   bricksdr_lora --sf 7 --bw 125000 --sync 0x34 --preamble 8
 *                 --rate 250000 [--ldro auto|0|1] [--invert-iq]
 *
 * Defaults are LoRaWAN EU868 uplink (SF7/BW125/sync 0x34/
 * preamble 8).  Meshtastic EU868 LongFast is --sf 11 --bw 250000
 * --sync 0x2b --preamble 16 --rate 500000.  LoRaWAN downlinks
 * (RX1/RX2) need --invert-iq and carry no PHY CRC.  Coding rate
 * and payload length/CRC presence come from the explicit header.
 * LDRO (low data rate optimize, payload symbols carry SF-2 bits
 * as 4k+1 chips) defaults to auto: on when the symbol duration
 * exceeds 16 ms (SF11/SF12 at BW125, SF12 at BW250), as LoRaWAN
 * EU868 requires; override with --ldro 0|1.
 *
 * Chain (unchanged from the MeshCore helper): preamble detection
 * (run of consistent dechirp bins, CFO-immune) -> fractional CFO
 * from preamble phase drift -> integer CFO/STO split from
 * up-chirp vs down-chirp (SFD) bins -> sync-word gate (symbols
 * hi_nibble*8 and lo_nibble*8) -> symbol demodulation referenced
 * to the preamble bin (residual CFO cancels) -> Gray / diagonal
 * deinterleave / Hamming / dewhiten / CRC-16.
 *
 * Output: one JSON object per line on stdout:
 *   {"event":"preamble","bin":N}
 *   {"event":"frame","crc_ok":1,"phy_crc":1,"len":N,"cr":1,
 *    "sf":7,"bw":125000,"sync":52,"ldro":0,"symbols":N,
 *    "snr_db":X,"level_dbfs":X,"cfo_hz":N,"hex":"..."}
 *   {"event":"crc_fail", ... same fields, crc_ok:0 ...}
 *   {"event":"sync_fail"}   preamble seen, no valid frame
 * crc_ok is 1 when the PHY CRC checks out OR the header says
 * there is no PHY CRC (phy_crc:0, LoRaWAN downlink); the MIC is
 * the integrity check there and needs keys we do not have.
 * The hex is the raw LoRa payload; bricksdr/lorawan.py parses
 * the LoRaWAN / Meshtastic metadata.
 *
 * Why C: the Brick has no numpy and CPython cannot dechirp
 * 250+ kS/s; this helper idles at a few percent of one core.
 * Memory: 32 MB IQ ring plus one segment buffer sized by SPS;
 * prefer OS=2 (--rate = 2*BW) at SF11/SF12.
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

#define MAX_SF 12
#define MAX_N_BINS 4096         /* 2^12 */
#define MAX_OS 4
#define MAX_SPS (MAX_OS * MAX_N_BINS)
#define MAX_SYMBOLS 640         /* SF7/CR4/255 B needs 600 */
#define MAX_PAYLOAD 255
#define RING_CAP (1 << 22)      /* 16.8 s at 250 kS/s, 2.1 s at 2 MS/s */

/* configured by argv in main() */
static int SF = 7;
static int N_BINS = 128;        /* 2^SF */
static int OS = 2;              /* oversampling: rate / BW */
static int SPS = 256;           /* samples per symbol: OS * 2^SF */
static double BW_HZ = 125000.0;
static long SAMPLE_RATE = 250000;
static int SYNC_WORD = 0x34;
static int PREAMBLE = 8;        /* preamble symbols */
static int LDRO = 0;            /* low data rate optimize */
static int INVERT_IQ = 0;       /* LoRaWAN downlink */

typedef struct { float i, q; } cplx;

static cplx g_up[MAX_SPS], g_down[MAX_SPS];
static cplx *g_ring = NULL;
static long long g_total = 0;   /* samples received (absolute index) */

/* ---------------- FFT (radix-2, numpy sign convention) ---------------- */
static void fft(cplx *x, int n)
{
    for (int i = 1, j = 0; i < n; i++) {
        int bit = n >> 1;
        for (; j & bit; bit >>= 1)
            j ^= bit;
        j ^= bit;
        if (i < j) {
            cplx t = x[i]; x[i] = x[j]; x[j] = t;
        }
    }
    for (int len = 2; len <= n; len <<= 1) {
        double ang = -2.0 * M_PI / len;
        cplx wlen = {(float)cos(ang), (float)sin(ang)};
        for (int i = 0; i < n; i += len) {
            cplx w = {1.0f, 0.0f};
            for (int k = 0; k < len / 2; k++) {
                cplx u = x[i + k];
                cplx v = {x[i + k + len / 2].i * w.i -
                              x[i + k + len / 2].q * w.q,
                          x[i + k + len / 2].i * w.q +
                              x[i + k + len / 2].q * w.i};
                x[i + k].i = u.i + v.i;
                x[i + k].q = u.q + v.q;
                x[i + k + len / 2].i = u.i - v.i;
                x[i + k + len / 2].q = u.q - v.q;
                cplx nw = {w.i * wlen.i - w.q * wlen.q,
                           w.i * wlen.q + w.q * wlen.i};
                w = nw;
            }
        }
    }
}

static void build_chirps(void)
{
    /* base up-chirp: phase = cumsum((chip/N - 0.5)/OS), chip = m/OS */
    double phase = 0.0;
    for (int m = 0; m < SPS; m++) {
        double chip = (double)m / OS;
        phase += (chip / N_BINS - 0.5) / OS;
        double a = 2.0 * M_PI * phase;
        g_up[m].i = (float)cos(a);
        g_up[m].q = (float)sin(a);
        g_down[m].i = g_up[m].i;
        g_down[m].q = -g_up[m].q;
    }
}

/* ---------------- ring buffer ---------------- */
static bool ring_get(long long idx, cplx *out)
{
    if (idx < 0 || idx >= g_total || g_total - idx > RING_CAP)
        return false;
    *out = g_ring[idx % RING_CAP];
    return true;
}

/* Dechirp one symbol window from an explicit sample array.
 * up_ref=true dechirps down-chirps (SFD), false up-chirps.
 * Fills folded[N_BINS] magnitudes and optionally the raw FFT. */
static int dechirp_arr(const cplx *sig, long long start, bool up_ref,
                       float *folded, cplx *fft_out)
{
    static cplx buf[MAX_SPS];
    float mi = 0, mq = 0;
    for (int m = 0; m < SPS; m++) {
        mi += sig[start + m].i;
        mq += sig[start + m].q;
    }
    mi /= SPS; mq /= SPS;       /* RTL-SDR DC offset */
    const cplx *ref = up_ref ? g_up : g_down;
    for (int m = 0; m < SPS; m++) {
        float xi = sig[start + m].i - mi;
        float xq = sig[start + m].q - mq;
        buf[m].i = xi * ref[m].i - xq * ref[m].q;
        buf[m].q = xi * ref[m].q + xq * ref[m].i;
    }
    fft(buf, SPS);
    if (fft_out)
        memcpy(fft_out, buf, (size_t)SPS * sizeof(cplx));
    int best = 0;
    for (int k = 0; k < N_BINS; k++) {
        /* The dechirped tone lives in exactly one of the OS
         * alias bins; the others are pure noise.  Taking the
         * max instead of the magnitude sum (as the MeshCore
         * helper does) keeps that noise out of the peak --
         * worth several dB at SF7/OS4 in synthetic tests. */
        float peak = 0;
        for (int j = 0; j < OS; j++) {
            cplx s = buf[j * N_BINS + k];
            float mag = sqrtf(s.i * s.i + s.q * s.q);
            if (mag > peak)
                peak = mag;
        }
        folded[k] = peak;
        if (peak > folded[best])
            best = k;
    }
    return best;
}

static int dechirp_ring(long long start, bool up_ref, float *folded)
{
    static cplx win[MAX_SPS];
    for (int m = 0; m < SPS; m++)
        if (!ring_get(start + m, &win[m]))
            return -1;
    return dechirp_arr(win, 0, up_ref, folded, NULL);
}

static double smod(double x, double n)
{
    x = fmod(x, n);
    if (x < 0)
        x += n;
    return x >= n / 2 ? x - n : x;
}

static int bdist(int a, int b)
{
    int d = (a - b) % N_BINS;
    if (d < 0)
        d += N_BINS;
    return d < N_BINS - d ? d : N_BINS - d;
}

static double interp_peak(const float *folded, int b)
{
    double fm = folded[(b + N_BINS - 1) % N_BINS];
    double f0 = folded[b];
    double fp = folded[(b + 1) % N_BINS];
    double den = 2 * f0 - fm - fp;
    if (den <= 0)
        return b;
    return b + 0.5 * (fp - fm) / den;
}

static float folded_mean(const float *folded)
{
    double sum = 0;
    for (int k = 0; k < N_BINS; k++)
        sum += folded[k];
    return (float)(sum / N_BINS);
}

/* ---------------- LoRa PHY (symbols -> bytes) ---------------- */
static uint8_t g_whiten[255];

static void build_whiten(void)
{
    int s = 0xFF;
    for (int i = 0; i < 255; i++) {
        g_whiten[i] = (uint8_t)s;
        int fb = ((s >> 7) ^ (s >> 5) ^ (s >> 4) ^ (s >> 3)) & 1;
        s = ((s << 1) | fb) & 0xFF;
    }
}

static const int HDR_MATRIX[5][12] = {
    {1,1,1,1,0,0,0,0,0,0,0,0},
    {1,0,0,0,1,1,1,0,0,0,0,1},
    {0,1,0,0,1,0,0,1,1,0,1,0},
    {0,0,1,0,0,1,0,1,0,1,1,1},
    {0,0,0,1,0,0,1,0,1,1,1,1},
};

static bool check_header(const int *nib)
{
    int bits[12], chk[5];
    for (int i = 0; i < 3; i++)
        for (int j = 0; j < 4; j++)
            bits[i * 4 + j] = (nib[i] >> (3 - j)) & 1;
    for (int r = 0; r < 5; r++) {
        int acc = 0;
        for (int c = 0; c < 12; c++)
            acc += HDR_MATRIX[r][c] & bits[c];
        chk[r] = acc & 1;
    }
    int got[5] = {nib[3] & 1, (nib[4] >> 3) & 1, (nib[4] >> 2) & 1,
                  (nib[4] >> 1) & 1, nib[4] & 1};
    return memcmp(chk, got, sizeof(chk)) == 0;
}

static int hamming_dec(int cw, int rdd)
{
    if (rdd == 7 || rdd == 8) {
        /* 1-indexed bits: p2=b7^b4^b2^b1 etc. */
        #define B(i) ((cw >> ((i) - 1)) & 1)
        int p2 = B(7) ^ B(4) ^ B(2) ^ B(1);
        int p3 = B(5) ^ B(3) ^ B(2) ^ B(1);
        int p5 = B(6) ^ B(4) ^ B(3) ^ B(2);
        #undef B
        int parity = (p2 << 2) | (p3 << 1) | p5;
        int fix = parity == 3 ? 4 : parity == 5 ? 8 :
                  parity == 6 ? 1 : parity == 7 ? 2 : 0;
        cw ^= fix;
    }
    return cw & 0xF;
}

/* Diagonal deinterleave: rdd symbols -> ppm codewords. */
static void deinterleave(const int *syms, int rdd, int ppm, int *cws)
{
    int rows[8][MAX_SF];
    for (int x = 0; x < rdd; x++) {
        int row[MAX_SF];
        for (int i = 0; i < ppm; i++)
            row[i] = (syms[x] >> (ppm - 1 - i)) & 1;   /* MSB first */
        for (int i = 0; i < ppm; i++)
            rows[x][i] = row[(i + x) % ppm];           /* rotate left x */
    }
    for (int r = 0; r < ppm; r++) {
        int cw = 0;
        for (int j = 0; j < rdd; j++)
            cw |= rows[j][r] << j;
        cws[ppm - 1 - r] = cw;                         /* reversed */
    }
}

static uint16_t crc16_ccitt(const uint8_t *data, int len)
{
    uint16_t crc = 0;
    for (int i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; b++)
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021)
                                 : (uint16_t)(crc << 1);
    }
    return crc;
}

/* LoRa CRC quirk: over all but the last two payload bytes, then
 * XORed with those bytes. */
static void calc_crc(const uint8_t *data, int len, uint8_t out[2])
{
    if (len == 0) { out[0] = out[1] = 0; return; }
    if (len == 1) { out[0] = data[0]; out[1] = 0; return; }
    if (len == 2) { out[0] = data[1]; out[1] = data[0]; return; }
    uint16_t c = crc16_ccitt(data, len - 2);
    out[0] = (uint8_t)((c & 0xFF) ^ data[len - 1]);
    out[1] = (uint8_t)((c >> 8) ^ data[len - 2]);
}

static int calc_sym_num(int plen, int cr, int crc)
{
    /* payload nibbles left after the header block, in blocks of
     * ppm nibbles (ppm = SF, or SF-2 with LDRO) */
    int ppm = LDRO ? SF - 2 : SF;
    int num = 2 * plen - SF + 7 + 4 * crc;
    int blocks = num <= 0 ? 0 : (num + ppm - 1) / ppm;
    return 8 + (4 + cr) * blocks;
}

typedef struct {
    int plen, cr, crc;
    bool header_ok;
} phy_header;

/* Decode the header block (first 8 symbols). */
static phy_header phy_parse_header(const int *syms)
{
    phy_header h = {0, 0, 0, false};
    int g[8], cws[MAX_SF], nib[MAX_SF];
    for (int i = 0; i < 8; i++) {
        int v = syms[i] / 4;                    /* header: SF-2 bits */
        g[i] = v ^ (v >> 1);
    }
    deinterleave(g, 8, SF - 2, cws);
    for (int i = 0; i < SF - 2; i++)
        nib[i] = hamming_dec(cws[i], 8);
    if (!check_header(nib))
        return h;
    h.plen = nib[0] * 16 + nib[1];
    h.crc = nib[2] & 1;
    h.cr = nib[2] >> 1;
    h.header_ok = h.plen >= 1 && h.cr >= 1 && h.cr <= 4;
    return h;
}

/* Full PHY decode; returns payload length or -1. */
static int phy_decode(const int *syms, int nsyms, uint8_t *out,
                      bool *crc_ok, phy_header *hdr)
{
    *crc_ok = false;
    *hdr = phy_parse_header(syms);
    if (!hdr->header_ok)
        return -1;
    int g[MAX_SYMBOLS];
    for (int i = 0; i < nsyms; i++) {
        /* header symbols, and payload symbols under LDRO, are
         * reduced-rate: chip = 4k+1, value k = chip/4.  Normal
         * payload symbols are value+1. */
        int v = (i < 8 || LDRO) ? syms[i] / 4
                                : (syms[i] - 1) % N_BINS;
        if (v < 0)
            v += N_BINS;
        g[i] = v ^ (v >> 1);
    }
    int nibbles[700], nnib = 0;
    int cws[MAX_SF];
    deinterleave(g, 8, SF - 2, cws);
    for (int i = 5; i < SF - 2; i++)            /* skip 5 header nibbles */
        nibbles[nnib++] = hamming_dec(cws[i], 8);
    int rdd = hdr->cr + 4;
    int ppm = LDRO ? SF - 2 : SF;
    for (int i = 8; i + rdd <= nsyms; i += rdd) {
        deinterleave(g + i, rdd, ppm, cws);
        for (int r = 0; r < ppm; r++)
            nibbles[nnib++] = hamming_dec(cws[r], rdd);
    }
    uint8_t byts[MAX_PAYLOAD + 2];
    int nbytes = nnib / 2;
    if (nbytes > MAX_PAYLOAD + 2)
        nbytes = MAX_PAYLOAD + 2;
    for (int k = 0; k < nbytes; k++)
        byts[k] = (uint8_t)((nibbles[2 * k] & 0xF) |
                            ((nibbles[2 * k + 1] & 0xF) << 4));
    int plen = hdr->plen;
    if (plen > nbytes)
        return -1;
    for (int i = 0; i < plen; i++)
        out[i] = byts[i] ^ g_whiten[i];
    if (hdr->crc && nbytes >= plen + 2) {
        uint8_t want[2];
        calc_crc(out, plen, want);
        *crc_ok = want[0] == byts[plen] && want[1] == byts[plen + 1];
    } else if (!hdr->crc) {
        *crc_ok = true;
    }
    return plen;
}

/* ---------------- frame demodulation on a segment ---------------- */
typedef enum { TRY_FAIL, TRY_SHORT, TRY_OK } try_status;

typedef struct {
    try_status status;
    long long need_end;         /* absolute sample index needed */
    uint8_t payload[MAX_PAYLOAD];
    int plen, cr, symbols, phy_crc;
    bool crc_ok;
    double quality, snr_db, level_dbfs, cfo_hz;
    long long frame_end;        /* absolute, just past the frame */
} frame_result;

static int cmp_float(const void *a, const void *b)
{
    float x = *(const float *)a, y = *(const float *)b;
    return x < y ? -1 : x > y ? 1 : 0;
}

/* Try one timing grid (tau samples offset within the segment). */
static frame_result try_grid(const cplx *W, long long seg_len,
                             long long seg_start, int tau,
                             double b_up, double delta)
{
    frame_result r;
    memset(&r, 0, sizeof(r));
    r.status = TRY_FAIL;
    int base = ((tau % SPS) + SPS) % SPS;
    float folded[N_BINS];
    /* find SFD window on this grid */
    int md = -1;
    for (int m = 0; m < PREAMBLE + 16 &&
         base + (long long)(m + 1) * SPS <= seg_len; m++) {
        float fu[N_BINS], fd[N_BINS];
        int bu = dechirp_arr(W, base + (long long)m * SPS, true, fu, NULL);
        int bd = dechirp_arr(W, base + (long long)m * SPS, false, fd, NULL);
        if (fu[bu] > 1.5f * fd[bd]) {
            md = m;
            break;
        }
    }
    if (md < 3)
        return r;
    /* data starts 2.25 symbols past the SFD window */
    long long data0 = base + (long long)md * SPS + 9 * SPS / 4;
    if (data0 + 8LL * SPS > seg_len) {
        r.status = TRY_SHORT;
        r.need_end = seg_start + data0 + 8LL * SPS;
        return r;
    }
    int bins[3];
    float peaks[3];
    for (int i = 0; i < 3; i++) {
        bins[i] = dechirp_arr(W, base + (long long)(md - 3 + i) * SPS,
                              false, folded, NULL);
        peaks[i] = folded[bins[i]];
    }
    int ref = bins[0];
    /* sync symbols sit at hi_nibble*8 and lo_nibble*8 chips,
     * whatever the SF (0x12 -> 8/16, 0x34 -> 24/32, 0x2B -> 16/88) */
    double e1 = smod(bins[1] - (ref + ((SYNC_WORD >> 4) & 0xF) * 8),
                     N_BINS);
    double e2 = smod(bins[2] - (ref + (SYNC_WORD & 0xF) * 8), N_BINS);
    if (fabs(e1) > 1 || fabs(e2) > 1 || fabs(e1 - e2) > 1)
        return r;                       /* not our sync word */
    int cal = (int)lround((e1 + e2) / 2.0);
    r.quality = peaks[1] + peaks[2];

    int syms[MAX_SYMBOLS], nsyms = 0, total = -1;
    double snr_sum = 0;
    int snr_count = 0;
    static cplx fftbuf[MAX_SPS];
    for (long long a = data0; a + SPS <= seg_len && nsyms < MAX_SYMBOLS;
         a += SPS) {
        int b = dechirp_arr(W, a, false, folded, fftbuf);
        syms[nsyms++] = ((b - ref - cal) % N_BINS + N_BINS) % N_BINS;
        if (snr_count < 24) {
            static float power[MAX_SPS];
            float pmax = 0;
            for (int k = 0; k < SPS; k++) {
                power[k] = fftbuf[k].i * fftbuf[k].i +
                           fftbuf[k].q * fftbuf[k].q;
                if (power[k] > pmax)
                    pmax = power[k];
            }
            static float sorted[MAX_SPS];
            memcpy(sorted, power, (size_t)SPS * sizeof(float));
            qsort(sorted, SPS, sizeof(float), cmp_float);
            float median = sorted[SPS / 2];
            if (median > 0) {
                /* peak/median = N_BINS * in-band SNR (approx);
                 * +1.8 dB is the calibration measured on
                 * synthetic frames (SF7..12, OS2/OS4, known
                 * in-band SNR) in staging test_lorawan.py.
                 * The MeshCore helper uses -1.7 dB, so its
                 * readings sit ~3.5 dB below these. */
                snr_sum += 10.0 * log10((pmax / median) / N_BINS) + 1.8;
                snr_count++;
            }
        }
        if (nsyms == 8) {
            phy_header h = phy_parse_header(syms);
            if (!h.header_ok)
                return r;
            total = calc_sym_num(h.plen, h.cr, h.crc);
            if (total > MAX_SYMBOLS)
                return r;
        }
        if (total > 0 && nsyms >= total)
            break;
    }
    if (total < 0 || nsyms < total) {
        r.status = TRY_SHORT;
        r.need_end = seg_start + data0 +
                     (long long)(total > 0 ? total : 8) * SPS;
        return r;
    }
    bool crc_ok;
    phy_header hdr;
    int plen = phy_decode(syms, total, r.payload, &crc_ok, &hdr);
    if (plen < 0)
        return r;
    r.status = TRY_OK;
    r.plen = plen;
    r.cr = hdr.cr;
    r.phy_crc = hdr.crc;
    r.symbols = total;
    r.crc_ok = crc_ok;
    r.snr_db = snr_count ? snr_sum / snr_count : 0;
    /* level: RMS of the data region, dBFS (constant envelope) */
    double acc = 0;
    long long n = 0;
    for (long long a = data0; a < data0 + (long long)total * SPS &&
         a < seg_len; a += 4) {
        acc += (double)W[a].i * W[a].i + (double)W[a].q * W[a].q;
        n++;
    }
    r.level_dbfs = n ? 10.0 * log10(acc / n) : -99;
    if (r.level_dbfs > 0)
        r.level_dbfs = 0;       /* ADC clipping on a strong local node */
    /* CFO: c = b_up + s (chosen grid), plus fractional delta */
    double s_chosen = tau / (double)OS;
    double c_bins = smod(b_up + s_chosen, N_BINS);
    r.cfo_hz = (c_bins + delta) * (BW_HZ / N_BINS);
    r.frame_end = seg_start + data0 + (long long)total * SPS;
    return r;
}

/* Attempt to decode the candidate starting at g0 (absolute).
 * Returns TRY_SHORT with need_end when more samples are required. */
static frame_result attempt(long long g0, int pbin)
{
    frame_result r;
    memset(&r, 0, sizeof(r));
    r.status = TRY_FAIL;
    long long avail = g_total - g0;
    if (avail < 12LL * SPS) {
        r.status = TRY_SHORT;
        r.need_end = g0 + 12LL * SPS;
        return r;
    }
    long long seg_max = (long long)(PREAMBLE + 16 + MAX_SYMBOLS) * SPS;
    long long seg_len = avail < seg_max ? avail : seg_max;
    static cplx *W = NULL;
    if (!W)
        W = malloc((size_t)seg_max * sizeof(cplx));
    if (!W)
        return r;
    for (long long i = 0; i < seg_len; i++)
        if (!ring_get(g0 + i, &W[i]))
            return r;
    /* fractional CFO from preamble phase drift (windows 1..kmax;
     * stay clear of the sync symbols on short preambles) */
    int kmax = PREAMBLE - 4;
    if (kmax > 5)
        kmax = 5;
    if (kmax < 2)
        kmax = 2;
    cplx zs[5];
    int nz = 0;
    float folded[MAX_N_BINS];
    static cplx fftbuf[MAX_SPS];
    for (int k = 1; k <= kmax && (long long)(k + 1) * SPS <= seg_len; k++) {
        dechirp_arr(W, (long long)k * SPS, false, folded, fftbuf);
        int qbest = pbin;
        float best = -1;
        for (int j = 0; j < OS; j++) {
            int q = pbin + j * N_BINS;
            float mag = fftbuf[q].i * fftbuf[q].i +
                        fftbuf[q].q * fftbuf[q].q;
            if (mag > best) {
                best = mag;
                qbest = q;
            }
        }
        zs[nz++] = fftbuf[qbest];
    }
    double delta = 0;
    if (nz >= 2) {
        double ai = 0, aq = 0;
        for (int k = 0; k + 1 < nz; k++) {
            ai += zs[k].i * zs[k + 1].i + zs[k].q * zs[k + 1].q;
            aq += zs[k].i * zs[k + 1].q - zs[k].q * zs[k + 1].i;
        }
        delta = atan2(aq, ai) / (2.0 * M_PI);
    }
    /* derotate the segment by the fractional CFO */
    for (long long m = 0; m < seg_len; m++) {
        double a = -2.0 * M_PI * delta * (double)m / SPS;
        float ca = (float)cos(a), sa = (float)sin(a);
        float xi = W[m].i, xq = W[m].q;
        W[m].i = xi * ca - xq * sa;
        W[m].q = xi * sa + xq * ca;
    }
    /* b_up: preamble bin, averaged over windows 1..kmax */
    double b_up = 0;
    int nb = 0;
    double anchor = 0;
    for (int k = 1; k <= kmax && (long long)(k + 1) * SPS <= seg_len; k++) {
        int b = dechirp_arr(W, (long long)k * SPS, false, folded, NULL);
        double v = interp_peak(folded, b);
        if (nb == 0)
            anchor = v;
        b_up += anchor + smod(v - anchor, N_BINS);
        nb++;
    }
    if (!nb)
        return r;
    b_up /= nb;
    /* b_dn: first SFD window (up-reference peak wins) */
    double b_dn = 0;
    bool have_sfd = false;
    for (int m = 0; m < PREAMBLE + 16 &&
         (long long)(m + 1) * SPS <= seg_len; m++) {
        float fu[MAX_N_BINS], fd[MAX_N_BINS];
        int bu = dechirp_arr(W, (long long)m * SPS, true, fu, NULL);
        int bd = dechirp_arr(W, (long long)m * SPS, false, fd, NULL);
        if (fu[bu] > 1.3f * fd[bd]) {
            double best_peak = fu[bu];
            b_dn = interp_peak(fu, bu);
            if ((long long)(m + 2) * SPS <= seg_len) {
                int bu2 = dechirp_arr(W, (long long)(m + 1) * SPS,
                                      true, fu, NULL);
                if (fu[bu2] > best_peak)
                    b_dn = interp_peak(fu, bu2);
            }
            have_sfd = true;
            break;
        }
    }
    if (!have_sfd) {
        if (seg_len < (long long)(PREAMBLE + 16) * SPS) {
            r.status = TRY_SHORT;
            r.need_end = g0 + (long long)(PREAMBLE + 16) * SPS;
        }
        return r;
    }
    double s0 = smod(b_dn - b_up, N_BINS) / 2.0;
    frame_result best;
    memset(&best, 0, sizeof(best));
    best.status = TRY_FAIL;
    long long short_need = 0;
    double grids[2] = {s0, smod(s0 + N_BINS / 2.0, N_BINS)};
    /* Symbol timing is unforgiving at OS2 (one sample is half a
     * chip; a 1-sample grid error smears every dechirp peak),
     * and the SFD/preamble grid estimate gets noisy at low SNR,
     * especially at SF7 with an 8-symbol preamble.  If the two
     * estimated grids do not yield a CRC-ok frame, retry with
     * the grid shifted by +-1..3 samples and keep the best
     * (CRC-ok first, then sync quality).  This only runs on
     * preamble candidates, so the cost is bounded. */
    static const int tau_offsets[] = {0, 1, -1, 2, -2, 3, -3};
    for (int oi = 0; oi < 7; oi++) {
        if (oi > 0 && ((best.status == TRY_OK && best.crc_ok) ||
                       (best.status != TRY_OK &&
                        short_need > g_total)))
            break;              /* done, or wait for more samples */
        for (int gi = 0; gi < 2; gi++) {
            int tau = (int)lround(grids[gi] * OS) + tau_offsets[oi];
            frame_result cand = try_grid(W, seg_len, g0, tau,
                                         b_up, delta);
            if (cand.status == TRY_OK &&
                (best.status != TRY_OK ||
                 (cand.crc_ok && !best.crc_ok) ||
                 (cand.crc_ok == best.crc_ok &&
                  cand.quality > best.quality)))
                best = cand;
            else if (cand.status == TRY_SHORT &&
                     cand.need_end > short_need)
                short_need = cand.need_end;
        }
    }
    if (best.status == TRY_OK)
        return best;
    if (short_need > g_total) {
        r.status = TRY_SHORT;
        r.need_end = short_need;
        return r;
    }
    return r;
}

/* ---------------- streaming detector ---------------- */
static void emit_frame(const frame_result *r)
{
    printf("{\"event\":\"%s\",\"crc_ok\":%d,\"phy_crc\":%d,"
           "\"len\":%d,\"cr\":%d,\"sf\":%d,\"bw\":%d,\"sync\":%d,"
           "\"ldro\":%d,\"symbols\":%d,\"snr_db\":%.1f,"
           "\"level_dbfs\":%.1f,\"cfo_hz\":%d,\"hex\":\"",
           r->crc_ok ? "frame" : "crc_fail", r->crc_ok ? 1 : 0,
           r->phy_crc, r->plen, r->cr, SF, (int)BW_HZ, SYNC_WORD,
           LDRO, r->symbols, r->snr_db, r->level_dbfs,
           (int)lround(r->cfo_hz));
    for (int i = 0; i < r->plen; i++)
        printf("%02x", r->payload[i]);
    printf("\"}\n");
    fflush(stdout);
}

static void usage(FILE *out)
{
    fprintf(out,
        "usage: bricksdr_lora [--sf 7..12] [--bw HZ] [--sync 0xNN]\n"
        "                     [--preamble N] [--rate HZ]\n"
        "                     [--ldro auto|0|1] [--invert-iq]\n"
        "  uint8 IQ on stdin at --rate (= 2x or 4x --bw), JSON\n"
        "  lines on stdout.  Defaults: LoRaWAN EU868 uplink\n"
        "  SF7/BW125/sync 0x34/preamble 8/rate 250000.\n"
        "  Meshtastic LongFast: --sf 11 --bw 250000 --sync 0x2b\n"
        "  --preamble 16 --rate 500000.  LoRaWAN downlink:\n"
        "  add --invert-iq.\n");
}

int main(int argc, char **argv)
{
    int ldro_arg = -1;                  /* -1 = auto */
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(a, "--help") || !strcmp(a, "-h")) {
            usage(stdout);
            return 0;
        } else if (!strcmp(a, "--invert-iq")) {
            INVERT_IQ = 1;
        } else if (!strcmp(a, "--sf") && v) {
            SF = atoi(v); i++;
        } else if (!strcmp(a, "--bw") && v) {
            BW_HZ = atof(v); i++;
        } else if (!strcmp(a, "--sync") && v) {
            SYNC_WORD = (int)strtol(v, NULL, 0); i++;
        } else if (!strcmp(a, "--preamble") && v) {
            PREAMBLE = atoi(v); i++;
        } else if (!strcmp(a, "--rate") && v) {
            SAMPLE_RATE = atol(v); i++;
        } else if (!strcmp(a, "--ldro") && v) {
            ldro_arg = !strcmp(v, "auto") ? -1 : atoi(v); i++;
        } else {
            fprintf(stderr, "bricksdr_lora: bad argument %s\n", a);
            usage(stderr);
            return 2;
        }
    }
    if (SF < 7 || SF > 12 || PREAMBLE < 6 || PREAMBLE > 64 ||
        SYNC_WORD < 0 || SYNC_WORD > 255 || BW_HZ <= 0 ||
        SAMPLE_RATE <= 0) {
        fprintf(stderr, "bricksdr_lora: parameter out of range\n");
        usage(stderr);
        return 2;
    }
    double os_d = SAMPLE_RATE / BW_HZ;
    OS = (int)lround(os_d);
    if ((OS != 2 && OS != 4) || fabs(os_d - OS) > 0.01) {
        fprintf(stderr, "bricksdr_lora: --rate must be 2x or 4x --bw"
                        " (got rate %ld, bw %.0f)\n",
                SAMPLE_RATE, BW_HZ);
        return 2;
    }
    N_BINS = 1 << SF;
    SPS = OS * N_BINS;
    /* LDRO auto: symbol longer than 16 ms (Semtech rule) */
    LDRO = ldro_arg >= 0 ? ldro_arg
                         : ((double)N_BINS / BW_HZ > 0.016 ? 1 : 0);
    fprintf(stderr, "bricksdr_lora: SF%d BW%.0f sync 0x%02x "
                    "preamble %d rate %ld OS%d LDRO%d%s\n",
            SF, BW_HZ, SYNC_WORD, PREAMBLE, SAMPLE_RATE, OS, LDRO,
            INVERT_IQ ? " invert-iq" : "");
    signal(SIGPIPE, SIG_IGN);
    setvbuf(stdout, NULL, _IOLBF, 0);
    build_chirps();
    build_whiten();
    g_ring = malloc(RING_CAP * sizeof(cplx));
    if (!g_ring)
        return 2;

    /* consistent-bin windows needed to call it a preamble:
     * 5 for an 8-symbol LoRaWAN preamble, 6 for longer ones */
    int run_need = PREAMBLE - 3;
    if (run_need > 6)
        run_need = 6;
    if (run_need < 3)
        run_need = 3;
    long long max_wait = (long long)(PREAMBLE + 16 + MAX_SYMBOLS) * SPS;
    long long next_win = 0;             /* detection cursor */
    int run_len = 0, run_bin = -1;
    long long run_start = 0;
    bool candidate = false;
    long long cand_g0 = 0, cand_need = 0;
    int cand_bin = 0;

    static uint8_t chunk[65536];
    size_t got;
    int carry = -1;                     /* odd byte across chunks */
    while ((got = fread(chunk, 1, sizeof(chunk), stdin)) > 0) {
        size_t i = 0;
        if (carry >= 0 && got > 0) {
            cplx s = {(carry - 127.5f) / 127.5f,
                      (chunk[0] - 127.5f) / 127.5f};
            if (INVERT_IQ)
                s.q = -s.q;
            g_ring[g_total % RING_CAP] = s;
            g_total++;
            carry = -1;
            i = 1;
        }
        for (; i + 1 < got; i += 2) {
            cplx s = {(chunk[i] - 127.5f) / 127.5f,
                      (chunk[i + 1] - 127.5f) / 127.5f};
            if (INVERT_IQ)
                s.q = -s.q;
            g_ring[g_total % RING_CAP] = s;
            g_total++;
        }
        if (i < got)
            carry = chunk[i];

        /* process as far as the buffered samples allow */
        for (;;) {
            if (candidate) {
                if (g_total < cand_need && g_total < cand_g0 + max_wait)
                    break;              /* wait for more samples */
                frame_result r = attempt(cand_g0, cand_bin);
                if (r.status == TRY_SHORT &&
                    g_total < cand_g0 + max_wait) {
                    cand_need = r.need_end;
                    if (g_total < cand_need)
                        break;
                    continue;
                }
                candidate = false;
                run_len = 0;
                run_bin = -1;
                if (r.status == TRY_OK) {
                    emit_frame(&r);
                    next_win = r.frame_end;
                } else {
                    printf("{\"event\":\"sync_fail\"}\n");
                    fflush(stdout);
                    next_win = cand_g0 + (long long)PREAMBLE * SPS;
                }
                continue;
            }
            if (next_win + SPS > g_total)
                break;
            if (g_total - next_win > RING_CAP - 4 * SPS)
                next_win = g_total - 4 * SPS;   /* fell behind: resync */
            float folded[N_BINS];
            int b = dechirp_ring(next_win, false, folded);
            if (b < 0) {
                next_win += SPS;
                continue;
            }
            bool strong = folded[b] > 2.8f * folded_mean(folded);
            if (strong && run_len > 0 && bdist(b, run_bin) <= 1) {
                run_len++;
                if (run_len >= run_need) {
                    candidate = true;
                    cand_g0 = run_start;
                    cand_bin = run_bin;
                    cand_need = cand_g0 +
                        (long long)(PREAMBLE + 16) * SPS;
                    printf("{\"event\":\"preamble\",\"bin\":%d}\n",
                           cand_bin);
                    fflush(stdout);
                    next_win += SPS;
                    continue;
                }
            } else if (strong) {
                run_len = 1;
                run_bin = b;
                run_start = next_win;
            } else {
                run_len = 0;
                run_bin = -1;
            }
            next_win += SPS;
        }
    }
    /* EOF: one last attempt with whatever is buffered */
    if (candidate) {
        frame_result r = attempt(cand_g0, cand_bin);
        if (r.status == TRY_OK)
            emit_frame(&r);
    }
    return 0;
}
