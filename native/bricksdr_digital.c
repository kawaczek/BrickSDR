/*
 * BrickSDR digital-voice helper (DMR / D-STAR / YSF metadata).
 *
 * Reads uint8 I/Q on stdin at 240 kS/s, FM-discriminates,
 * low-pass filters (fc 6.5 kHz) and decimates to 48 kS/s.
 * A Gardner timing loop recovers the 4800-baud symbol clock
 * (10 samples/symbol) shared by DMR/YSF 4FSK and D-STAR GMSK.
 * Every 480 symbols (0.1 s) one JSON line:
 *   {"event":"symbols","count":480,"level_dbfs":-30.1,
 *    "unit_hz":650,"dibits_b64":"...","bits_b64":"..."}
 * dibits: 2 bits/symbol packed MSB first, Gray map of the
 * 4-level slicer (+3 -> 01, +1 -> 00, -1 -> 10, -3 -> 11,
 * the DMR/YSF convention; slicer thresholds at 0, +-2 units,
 * unit tracked from the discriminator RMS).  bits: sign of
 * the symbol sample (D-STAR GMSK; polarity resolved in
 * Python).  Protocol parsing lives in dmr.py.
 *
 * --audio-fd N additionally writes the 48 kS/s discriminator
 * audio as s16le to fd N (for dsdccx, which wants exactly
 * that); the fd is non-blocking, audio is dropped rather
 * than stalling the symbol stream if the reader lags.
 * No AMBE decoding anywhere.
 */
#define _POSIX_C_SOURCE 200809L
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

#define RATE 240000
#define DECIM 5
#define DRATE (RATE / DECIM)        /* 48000 */
#define SPS 10.0
#define CHUNK 480                   /* symbols per JSON line */

static volatile sig_atomic_t g_stop = 0;
static void on_signal(int s) { (void)s; g_stop = 1; }

static const char B64[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
static void print_b64(const uint8_t *data, int len)
{
    for (int i = 0; i < len; i += 3) {
        int rem = len - i;
        uint32_t v = data[i] << 16
            | (rem > 1 ? data[i + 1] << 8 : 0)
            | (rem > 2 ? data[i + 2] : 0);
        putchar(B64[(v >> 18) & 63]);
        putchar(B64[(v >> 12) & 63]);
        putchar(rem > 1 ? B64[(v >> 6) & 63] : '=');
        putchar(rem > 2 ? B64[v & 63] : '=');
    }
}

int main(int argc, char **argv)
{
    int audio_fd = -1;
    for (int i = 1; i + 1 < argc; i++)
        if (!strcmp(argv[i], "--audio-fd"))
            audio_fd = atoi(argv[i + 1]);
    if (audio_fd >= 0) {
        int flags = fcntl(audio_fd, F_GETFL, 0);
        fcntl(audio_fd, F_SETFL, flags | O_NONBLOCK);
    }
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    setvbuf(stdout, NULL, _IOLBF, 0);

    enum { TAPS = 41 };
    float fir[TAPS];
    double sum = 0;
    for (int i = 0; i < TAPS; i++) {
        double t = i - (TAPS - 1) / 2.0;
        double sinc = t == 0 ? 1.0
            : sin(2 * M_PI * 6500.0 / RATE * t)
              / (2 * M_PI * 6500.0 / RATE * t);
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

    /* discriminator sample ring for the timing loop */
    enum { RING = 8192 };
    static float ring[RING];
    long long total = 0;             /* discriminator samples */
    double next_sym = 20.0;          /* absolute sample position */
    double prev_sym_val = 0;
    double unit_hz = 650.0;          /* 1 level step estimate */
    double disc_dc = 0.0;            /* carrier offset estimate */
    double rms_acc = 0;
    long long rms_n = 0;

    uint8_t dibits_packed[CHUNK / 4];
    uint8_t bits_packed[CHUNK / 8];
    int chunk_n = 0;
    memset(dibits_packed, 0, sizeof dibits_packed);
    memset(bits_packed, 0, sizeof bits_packed);

    int16_t audio_buf[4096];
    int audio_n = 0;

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
            double denom = (double)i * i + (double)q * q + 1e-6;
            double dphase = (prev_i * q - prev_q * i) / denom;
            prev_i = i;
            prev_q = q;
            hist[hist_pos] = (float)(dphase * RATE / (2 * M_PI));
            hist_pos = (hist_pos + 1) % TAPS;
            in_count++;
            if (in_count % DECIM != 0)
                continue;
            double acc = 0;
            for (int k = 0; k < TAPS; k++)
                acc += fir[k] * hist[(hist_pos + k) % TAPS];
            /* centre the discriminator: a few kHz of carrier
             * offset (dongle ppm, tuning) would otherwise shift
             * all four 4FSK levels past the slicer thresholds.
             * Symbols are balanced, so the slow mean is the
             * offset; tau ~0.17 s. */
            disc_dc += (acc - disc_dc) / 8000.0;
            float dev = (float)(acc - disc_dc);
            ring[total % RING] = dev;
            total++;
            rms_acc += (double)dev * dev;
            rms_n++;

            if (audio_fd >= 0) {
                double s = dev * 6.0;   /* ~1944 Hz -> ~11664 */
                if (s > 32767) s = 32767;
                if (s < -32768) s = -32768;
                audio_buf[audio_n++] = (int16_t)s;
                if (audio_n == 4096) {
                    ssize_t w = write(audio_fd, audio_buf,
                                      sizeof audio_buf);
                    (void)w;            /* drop on EAGAIN */
                    audio_n = 0;
                }
            }

            while (next_sym + 2 < (double)total) {
                /* linear interpolation at next_sym and mid */
                long long j = (long long)next_sym;
                double frac = next_sym - j;
                double v = ring[j % RING] * (1 - frac)
                    + ring[(j + 1) % RING] * frac;
                long long jm = (long long)(next_sym - SPS / 2);
                double fm = (next_sym - SPS / 2) - jm;
                double mid = ring[jm % RING] * (1 - fm)
                    + ring[(jm + 1) % RING] * fm;
                /* Gardner error, normalised by unit^2 */
                double err = mid * (prev_sym_val - v)
                    / (unit_hz * unit_hz + 1.0);
                if (err > 1.0) err = 1.0;
                if (err < -1.0) err = -1.0;
                next_sym += SPS + 0.6 * err;
                prev_sym_val = v;

                int level;           /* -3,-1,+1,+3 in units */
                double u = v / unit_hz;
                if (u > 2.0) level = 3;
                else if (u > 0.0) level = 1;
                else if (u > -2.0) level = -1;
                else level = -3;
                int dibit = level == 3 ? 1 : level == 1 ? 0
                    : level == -1 ? 2 : 3;
                dibits_packed[chunk_n / 4] |=
                    (uint8_t)(dibit << (6 - 2 * (chunk_n % 4)));
                if (v > 0)
                    bits_packed[chunk_n / 8] |=
                        (uint8_t)(1u << (7 - chunk_n % 8));
                chunk_n++;
                if (chunk_n == CHUNK) {
                    /* unit from RMS: E[level^2]=5 for 4FSK;
                     * clamp to plausible DMR/YSF deviations */
                    if (rms_n > 0) {
                        double rms = sqrt(rms_acc / rms_n);
                        double est = rms / sqrt(5.0);
                        if (est > 250.0 && est < 1400.0)
                            unit_hz += 0.3 * (est - unit_hz);
                        rms_acc = 0;
                        rms_n = 0;
                    }
                    double p = power_n ? power_acc / power_n : 0;
                    printf("{\"event\":\"symbols\",\"count\":%d,"
                           "\"level_dbfs\":%.1f,\"unit_hz\":%.0f,"
                           "\"dibits_b64\":\"",
                           CHUNK, p > 0 ? 10 * log10(p) : -120,
                           unit_hz);
                    print_b64(dibits_packed, sizeof dibits_packed);
                    printf("\",\"bits_b64\":\"");
                    print_b64(bits_packed, sizeof bits_packed);
                    printf("\"}\n");
                    power_acc = 0;
                    power_n = 0;
                    chunk_n = 0;
                    memset(dibits_packed, 0, sizeof dibits_packed);
                    memset(bits_packed, 0, sizeof bits_packed);
                }
            }
        }
    }
    return 0;
}
