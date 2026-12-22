/*
 * BrickSDR radiosonde helper (Vaisala RS41, 400-406 MHz).
 *
 * Reads uint8 I/Q on stdin at 240 kS/s (rtl_sdr -f <sonde>
 * -s 240000), FM-discriminates, low-pass filters and decimates
 * to 48 kS/s (10 samples per 4800-baud symbol), then correlates
 * the buffered discriminator signal against the known whitened
 * RS41 header (64 bits, LSB first per byte).  On a confident
 * match it samples the whole frame, tracking bit timing on
 * transitions, and prints one JSON line:
 *   {"event":"frame","corr":0.93,"level_dbfs":-31.2,
 *    "len":320,"hex":"10b6ca11..."}      (whitened bytes)
 * Every 0.5 s it also prints
 *   {"event":"level","level_dbfs":-31.2,"carrier":1,
 *    "disc_rms_hz":2100}
 * so the Python side can tell "carrier but no RS41" (another
 * sonde type, or too weak) from plain noise.  De-whitening,
 * block CRCs and telemetry parsing live in sonde.py.
 * Frame length: 320 bytes, or 518 when the de-whitened frame
 * type byte says extended (xdata); decided after 57 bytes.
 * Both discriminator polarities are tried (header correlation
 * sign), so an inverted front end still decodes.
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

#define RATE 240000
#define DECIM 5
#define DRATE (RATE / DECIM)        /* 48000 */
#define SPS 10                      /* samples per symbol */
#define RING (DRATE * 4)            /* 4 s of discriminator */
#define MAX_FRAME 518

static const uint8_t WHITENED_HEADER[8] =
    {0x10, 0xB6, 0xCA, 0x11, 0x22, 0x96, 0x12, 0xF8};
static const uint8_t MASK[64] = {
    0x96,0x83,0x3E,0x51,0xB1,0x49,0x08,0x98,0x32,0x05,0x59,0x0E,
    0xF9,0x44,0xC6,0x26,0x21,0x60,0xC2,0xEA,0x79,0x5D,0x6D,0xA1,
    0x54,0x69,0x47,0x0C,0xDC,0xE8,0x5C,0xF1,0xF7,0x76,0x82,0x7F,
    0x07,0x99,0xA2,0x2C,0x93,0x7C,0x30,0x63,0xF5,0x10,0x2E,0x61,
    0xD0,0xBC,0xB4,0xB6,0x06,0xAA,0xF4,0x23,0x78,0x6E,0x3B,0xAE,
    0xBF,0x7B,0x4C,0xC1};

static float g_ring[RING];
static long long g_total = 0;        /* discriminator samples */
static long long g_last_frame = -1;  /* header start sample */
static volatile sig_atomic_t g_stop = 0;
static void on_signal(int s) { (void)s; g_stop = 1; }

static float ring_at(long long idx)
{
    if (idx < 0 || idx < g_total - RING || idx >= g_total)
        return 0.0f;
    return g_ring[idx % RING];
}

/* Search [from, to) header-start positions for the header
 * correlation; returns best start or -1, score in *score
 * (signed: negative means inverted polarity). */
static long long search_header(long long from, long long to,
                               double *score)
{
    long long best = -1;
    double best_abs = 0.0, best_signed = 0.0;
    for (long long start = from; start < to; start++) {
        /* mean-removed: the carrier may sit a few kHz off the
         * rtl_power bin centre, shifting both FSK levels */
        double mean = 0.0;
        for (int k = 0; k < 64; k++)
            mean += ring_at(start + (long long)k * SPS + SPS / 2);
        mean /= 64.0;
        double acc = 0.0, norm = 0.0;
        for (int k = 0; k < 64; k++) {
            int bit = (WHITENED_HEADER[k / 8] >> (k % 8)) & 1;
            double v = ring_at(start + (long long)k * SPS + SPS / 2)
                - mean;
            acc += (bit ? 1.0 : -1.0) * v;
            norm += fabs(v);
        }
        if (norm < 64.0 * 300.0)    /* mean |dev| < 300 Hz: noise */
            continue;
        double s = acc / norm;
        if (fabs(s) > best_abs) {
            best_abs = fabs(s);
            best_signed = s;
            best = start;
        }
    }
    *score = best_signed;
    return best_abs > 0.55 ? best : -1;
}

/* Sample frame bits starting at header start; returns length. */
static int sample_frame(long long start, int invert, uint8_t *out)
{
    /* slicer threshold from the header itself: midpoint between
     * the mean level of header 1-bits and 0-bits (carrier
     * offset included), instead of assuming 0 Hz */
    double sum1 = 0, sum0 = 0;
    int n1 = 0, n0 = 0;
    for (int k = 0; k < 64; k++) {
        int bit = (WHITENED_HEADER[k / 8] >> (k % 8)) & 1;
        float v = ring_at(start + (long long)k * SPS + SPS / 2);
        if (bit == (invert ? 0 : 1)) { sum1 += v; n1++; }
        else { sum0 += v; n0++; }
    }
    double thresh = (sum1 / n1 + sum0 / n0) / 2.0;
    double phase = (double)start + SPS / 2.0;   /* bit centre */
    int len = 320;
    for (int bit = 0; bit < MAX_FRAME * 8; bit++) {
        if (bit == 57 * 8) {
            uint8_t type = out[56] ^ MASK[56 % 64];
            len = (type == 0xF0) ? MAX_FRAME : 320;
        }
        if (bit >= len * 8)
            break;
        long long c = llround(phase);
        float v = ring_at(c);
        int b = (v > thresh) ^ invert;
        if (bit % 8 == 0)
            out[bit / 8] = 0;
        if (b)
            out[bit / 8] |= (uint8_t)(1u << (bit % 8));
        /* timing tracking: if the next bit differs, find the
         * zero crossing near the boundary and nudge the phase */
        float v_next = ring_at(c + SPS);
        int b_next = (v_next > thresh) ^ invert;
        if (b_next != b) {
            for (int off = -4; off <= 4; off++) {
                float a = ring_at(c + SPS / 2 + off);
                float d = ring_at(c + SPS / 2 + off + 1);
                if ((a > thresh) != (d > thresh) && a != d) {
                    double cross = c + SPS / 2 + off
                        + fabs(a - thresh)
                          / (fabs(a - thresh) + fabs(d - thresh));
                    double want = cross + SPS / 2.0;
                    phase += 0.35 * (want - (phase + SPS));
                    break;
                }
            }
        }
        phase += SPS;
    }
    return len;
}

int main(void)
{
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    setvbuf(stdout, NULL, _IOLBF, 0);

    /* FIR low-pass (windowed sinc, fc 7 kHz at 240 kS/s),
     * applied to the discriminator before decimation. */
    enum { TAPS = 41 };
    float fir[TAPS];
    double sum = 0;
    for (int i = 0; i < TAPS; i++) {
        double t = i - (TAPS - 1) / 2.0;
        double sinc = t == 0 ? 1.0
            : sin(2 * M_PI * 7000.0 / RATE * t)
              / (2 * M_PI * 7000.0 / RATE * t);
        double win = 0.54 - 0.46 * cos(2 * M_PI * i / (TAPS - 1));
        fir[i] = (float)(sinc * win);
        sum += fir[i];
    }
    for (int i = 0; i < TAPS; i++)
        fir[i] /= (float)sum;

    static uint8_t iq[65536];
    float hist[TAPS] = {0};
    int hist_pos = 0;
    float prev_i = 0, prev_q = 0;
    double dc_i = 0, dc_q = 0;
    long long in_count = 0;
    double power_acc = 0;
    long long power_n = 0;
    long long next_level = DRATE / 2;
    long long next_search = DRATE / 2;

    while (!g_stop) {
        size_t got = fread(iq, 1, sizeof iq, stdin);
        if (got == 0)
            break;
        for (size_t n = 0; n + 1 < got; n += 2) {
            double ri = (iq[n] - 127.5) / 127.5;
            double rq = (iq[n + 1] - 127.5) / 127.5;
            dc_i += 0.0005 * (ri - dc_i);
            dc_q += 0.0005 * (rq - dc_q);
            float i = (float)(ri - dc_i), q = (float)(rq - dc_q);
            power_acc += i * i + q * q;
            power_n++;
            /* discriminator: normalised cross product ~ phase
             * step (small at 240 kS/s), scaled to Hz */
            double denom = (double)i * i + (double)q * q + 1e-6;
            double dphase = (prev_i * q - prev_q * i) / denom;
            prev_i = i;
            prev_q = q;
            float dev_hz = (float)(dphase * RATE / (2 * M_PI));
            hist[hist_pos] = dev_hz;
            hist_pos = (hist_pos + 1) % TAPS;
            in_count++;
            if (in_count % DECIM != 0)
                continue;
            double acc = 0;
            for (int k = 0; k < TAPS; k++)
                acc += fir[k] * hist[(hist_pos + k) % TAPS];
            g_ring[g_total % RING] = (float)acc;
            g_total++;

            if (g_total >= next_level) {
                next_level += DRATE / 2;
                double p = power_n ? power_acc / power_n : 0;
                double level = p > 0 ? 10 * log10(p) : -120;
                double rms = 0;
                for (int k = 0; k < DRATE / 2; k++) {
                    float v = ring_at(g_total - 1 - k);
                    rms += (double)v * v;
                }
                rms = sqrt(rms / (DRATE / 2));
                int carrier = level > -50.0 && rms > 500.0
                              && rms < 6000.0;
                printf("{\"event\":\"level\",\"level_dbfs\":%.1f,"
                       "\"carrier\":%d,\"disc_rms_hz\":%.0f}\n",
                       level, carrier, rms);
                power_acc = 0;
                power_n = 0;
            }
            if (g_total >= next_search) {
                next_search += DRATE / 10;    /* search 10x/s */
                /* header must end + frame fit in the ring */
                long long latest = g_total - 320LL * 8 * SPS;
                long long earliest = g_total - RING + DRATE / 2;
                if (g_last_frame >= 0)
                    earliest = g_last_frame + DRATE / 2;
                if (latest > earliest) {
                    double score = 0;
                    long long start = search_header(
                        earliest, latest, &score);
                    if (start >= 0 && start != g_last_frame) {
                        uint8_t frame[MAX_FRAME];
                        int len = sample_frame(
                            start, score < 0, frame);
                        if (len == MAX_FRAME && start
                                + (long long)MAX_FRAME * 8 * SPS
                                > g_total)
                            continue;   /* wait for xdata tail */
                        g_last_frame = start;
                        double p = power_n
                            ? power_acc / power_n : 0;
                        printf("{\"event\":\"frame\",\"corr\":%.3f,"
                               "\"level_dbfs\":%.1f,\"len\":%d,"
                               "\"hex\":\"",
                               fabs(score),
                               p > 0 ? 10 * log10(p) : -120, len);
                        for (int k = 0; k < len; k++)
                            printf("%02x", frame[k]);
                        printf("\"}\n");
                    }
                }
            }
        }
    }
    return 0;
}
