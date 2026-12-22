/*
 * BrickSDR 137 MHz satellite helper (NOAA APT / Meteor LRPT).
 *
 * Reads uint8 I/Q on stdin at 240 kS/s.
 *
 * --mode apt: FM-discriminate (APT deviation ~17 kHz), low-pass
 *   to 48 kS/s audio, extract the 2400 Hz subcarrier envelope
 *   (quadrature mix + low-pass + magnitude), decimate the
 *   envelope to 24 kS/s and stream it as JSON base64 chunks:
 *     {"event":"envelope","rate":24000,"b64":"..."}  (0.25 s)
 *   plus every 0.5 s
 *     {"event":"level","level_dbfs":-32.0,
 *      "subcarrier_ratio":0.61,"audio_rms_hz":9000}
 *   subcarrier_ratio = 2400 Hz Goertzel power / audio power;
 *   a real APT signal puts most audio energy there.
 *   --wav PATH also records the 48 kS/s audio as s16le WAV
 *   (header patched on exit/SIGTERM).
 *   Line sync and image building live in noaa.py (AptDecoder).
 *
 * --mode meteor: detection only.  Every 0.5 s a 2048-point FFT
 *   of the IQ gives
 *     {"event":"level","level_dbfs":-30.0,
 *      "occupied_bw_hz":118000,"center_edge_db":14.2}
 *   LRPT (OQPSK 72/80 ksym/s) is a flat ~120 kHz hump; no
 *   image decoding is attempted here or in Python.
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
#define ENV_RATE 24000
#define ENV_CHUNK 6000              /* 0.25 s of envelope */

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

/* ---- WAV (s16le mono 48 kHz), header patched at close ---- */
static FILE *g_wav = NULL;
static long g_wav_samples = 0;
static void wav_open(const char *path)
{
    g_wav = fopen(path, "wb");
    if (!g_wav)
        return;
    uint8_t hdr[44] = {0};
    memcpy(hdr, "RIFF", 4);
    memcpy(hdr + 8, "WAVEfmt ", 8);
    uint32_t v32;
    uint16_t v16;
    v32 = 16; memcpy(hdr + 16, &v32, 4);
    v16 = 1;  memcpy(hdr + 20, &v16, 2);        /* PCM */
    v16 = 1;  memcpy(hdr + 22, &v16, 2);        /* mono */
    v32 = DRATE; memcpy(hdr + 24, &v32, 4);
    v32 = DRATE * 2; memcpy(hdr + 28, &v32, 4);
    v16 = 2;  memcpy(hdr + 32, &v16, 2);
    v16 = 16; memcpy(hdr + 34, &v16, 2);
    memcpy(hdr + 36, "data", 4);
    fwrite(hdr, 1, 44, g_wav);
}
static void wav_close(void)
{
    if (!g_wav)
        return;
    uint32_t data_bytes = (uint32_t)(g_wav_samples * 2);
    uint32_t riff = 36 + data_bytes;
    fseek(g_wav, 4, SEEK_SET);
    fwrite(&riff, 4, 1, g_wav);
    fseek(g_wav, 40, SEEK_SET);
    fwrite(&data_bytes, 4, 1, g_wav);
    fclose(g_wav);
    g_wav = NULL;
}

/* ---- small FFT for meteor mode ---- */
typedef struct { float i, q; } cplx;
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
                cplx v = {x[i + k + len / 2].i * w.i
                              - x[i + k + len / 2].q * w.q,
                          x[i + k + len / 2].i * w.q
                              + x[i + k + len / 2].q * w.i};
                x[i + k] = (cplx){u.i + v.i, u.q + v.q};
                x[i + k + len / 2] = (cplx){u.i - v.i, u.q - v.q};
                w = (cplx){w.i * wlen.i - w.q * wlen.q,
                           w.i * wlen.q + w.q * wlen.i};
            }
        }
    }
}

int main(int argc, char **argv)
{
    const char *mode = "apt";
    const char *wav_path = NULL;
    for (int i = 1; i + 1 < argc; i++) {
        if (!strcmp(argv[i], "--mode"))
            mode = argv[i + 1];
        else if (!strcmp(argv[i], "--wav"))
            wav_path = argv[i + 1];
    }
    int meteor = !strcmp(mode, "meteor");
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (wav_path && !meteor)
        wav_open(wav_path);

    /* discriminator low-pass FIR, fc 5 kHz (APT audio) */
    enum { TAPS = 41 };
    float fir[TAPS];
    double sum = 0;
    for (int i = 0; i < TAPS; i++) {
        double t = i - (TAPS - 1) / 2.0;
        double sinc = t == 0 ? 1.0
            : sin(2 * M_PI * 5000.0 / RATE * t)
              / (2 * M_PI * 5000.0 / RATE * t);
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

    /* APT subcarrier envelope state */
    double osc_phase = 0;
    double env_i = 0, env_q = 0;         /* low-passed mix */
    double env_gain = 1.0;               /* slow AGC for 0..255 */
    double env_peak = 1.0;
    uint8_t env_chunk[ENV_CHUNK];
    int env_n = 0;
    int env_decim = 0;
    /* Goertzel 2400 Hz at 48 kS/s + audio power, 0.5 s windows */
    double gz_re = 0, gz_im = 0, audio_acc = 0;
    long long gz_n = 0;
    long long next_level = DRATE / 2;
    long long audio_total = 0;

    /* meteor FFT state */
    enum { FFT_N = 2048 };
    static cplx fft_buf[FFT_N];
    int fft_n = 0;
    long long next_fft = RATE / 2;
    long long iq_total = 0;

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
            iq_total++;

            if (meteor) {
                if (fft_n < FFT_N) {
                    double win = 0.5 - 0.5 * cos(
                        2 * M_PI * fft_n / (FFT_N - 1));
                    fft_buf[fft_n] = (cplx){(float)(i * win),
                                            (float)(q * win)};
                    fft_n++;
                }
                if (iq_total >= next_fft && fft_n == FFT_N) {
                    next_fft += RATE / 2;
                    fft(fft_buf, FFT_N);
                    /* bin power, fftshifted index = freq offset */
                    double bin_hz = (double)RATE / FFT_N;
                    double center = 0, edge = 0;
                    int cn = 0, en = 0;
                    static double sorted[FFT_N];
                    for (int k = 0; k < FFT_N; k++) {
                        int src = (k + FFT_N / 2) % FFT_N;
                        double p = (double)fft_buf[src].i
                                       * fft_buf[src].i
                            + (double)fft_buf[src].q
                                  * fft_buf[src].q;
                        sorted[k] = p;
                        double off = (k - FFT_N / 2) * bin_hz;
                        if (fabs(off) < 70000) {
                            center += p; cn++;
                        } else if (fabs(off) > 95000) {
                            edge += p; en++;
                        }
                    }
                    /* median bin power (simple partial sort) */
                    for (int a = 0; a < FFT_N; a++)
                        for (int b = a + 1; b < FFT_N; b++)
                            if (sorted[b] < sorted[a]) {
                                double t = sorted[a];
                                sorted[a] = sorted[b];
                                sorted[b] = t;
                            }
                    double median = sorted[FFT_N / 2] + 1e-12;
                    int occ_bins = 0;
                    for (int k = 0; k < FFT_N; k++) {
                        int src = (k + FFT_N / 2) % FFT_N;
                        double p = (double)fft_buf[src].i
                                       * fft_buf[src].i
                            + (double)fft_buf[src].q
                                  * fft_buf[src].q;
                        double off = fabs((k - FFT_N / 2) * bin_hz);
                        if (off < 90000 && p > median * 4.0)
                            occ_bins++;
                    }
                    double p = power_n ? power_acc / power_n : 0;
                    double ce = (center / cn) / (edge / en + 1e-12);
                    printf("{\"event\":\"level\","
                           "\"level_dbfs\":%.1f,"
                           "\"occupied_bw_hz\":%.0f,"
                           "\"center_edge_db\":%.1f}\n",
                           p > 0 ? 10 * log10(p) : -120,
                           occ_bins * bin_hz,
                           10 * log10(ce + 1e-12));
                    power_acc = 0;
                    power_n = 0;
                    fft_n = 0;
                }
                continue;
            }

            /* APT path */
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
            double audio = acc;          /* deviation in Hz */
            audio_total++;

            if (g_wav) {
                double s = audio * 1.2;  /* 17 kHz dev -> ~20k */
                if (s > 32767) s = 32767;
                if (s < -32768) s = -32768;
                int16_t sample = (int16_t)s;
                fwrite(&sample, 2, 1, g_wav);
                g_wav_samples++;
            }

            /* 2400 Hz quadrature envelope */
            osc_phase += 2 * M_PI * 2400.0 / DRATE;
            if (osc_phase > 2 * M_PI)
                osc_phase -= 2 * M_PI;
            double mix_i = audio * cos(osc_phase);
            double mix_q = audio * sin(osc_phase);
            double alpha = 0.18;         /* ~1.4 kHz low-pass */
            env_i += alpha * (mix_i - env_i);
            env_q += alpha * (mix_q - env_q);
            double env = 2.0 * sqrt(env_i * env_i + env_q * env_q);
            env_peak = fmax(env, env_peak * 0.99995);
            env_gain += 0.001 * ((env_peak > 1 ? 220.0 / env_peak
                                               : 1.0) - env_gain);
            if (++env_decim >= DRATE / ENV_RATE) {
                env_decim = 0;
                double v = env * env_gain;
                env_chunk[env_n++] = (uint8_t)(v > 255 ? 255 : v);
                if (env_n == ENV_CHUNK) {
                    printf("{\"event\":\"envelope\",\"rate\":%d,"
                           "\"b64\":\"", ENV_RATE);
                    print_b64(env_chunk, ENV_CHUNK);
                    printf("\"}\n");
                    env_n = 0;
                }
            }

            gz_re += audio * cos(osc_phase);
            gz_im += audio * sin(osc_phase);
            audio_acc += audio * audio;
            gz_n++;
            if (audio_total >= next_level) {
                next_level += DRATE / 2;
                double sub_power = (gz_re * gz_re + gz_im * gz_im)
                    / (double)(gz_n * gz_n) * 2.0;
                double audio_power = gz_n ? audio_acc / gz_n : 0;
                double ratio = audio_power > 0
                    ? sub_power / audio_power : 0;
                if (ratio > 1.0)
                    ratio = 1.0;
                double p = power_n ? power_acc / power_n : 0;
                printf("{\"event\":\"level\",\"level_dbfs\":%.1f,"
                       "\"subcarrier_ratio\":%.3f,"
                       "\"audio_rms_hz\":%.0f}\n",
                       p > 0 ? 10 * log10(p) : -120, ratio,
                       sqrt(audio_power));
                gz_re = gz_im = audio_acc = 0;
                gz_n = 0;
                power_acc = 0;
                power_n = 0;
            }
        }
    }
    wav_close();
    return 0;
}
