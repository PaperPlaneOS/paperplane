/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ppbt-audio: Bluetooth audio for PaperPlane's H700 images.
 *
 *   ppbt-audio relay PLUGIN   copies the loopback card's capture (what programs play to the loopback's playback side)
 *                             to the Bluetooth audio device connected last, through BlueALSA's ALSA PCM plugin (the
 *                             file PLUGIN). Runs until TERM or INT. One status line on stdout every STATS_MS and at
 *                             each change.
 *   ppbt-audio find           one line per device BlueZ knows that says it is audio (Class of Device major 0x04 or an
 *                             "audio-*" icon): "paired=0|1 connected=0|1 name_hex=<the name in hex>". Never an
 *                             address.
 *
 * The relay never blocks on Bluetooth: its PCM is opened non-blocking, a block that does not fit is dropped and
 * counted, and while no device is there the capture is read and dropped (the loopback keeps every player running),
 * with a new open tried every RETRY_MS. Both sides run at 44100 Hz, S16_LE, two channels: the loopback is paced by
 * the kernel's timer and BlueALSA's encoder by the system clock, so nothing resamples. As both sides run at one rate,
 * a backlog left by a stall on the Bluetooth side would stay for good as added latency: a block that arrives while
 * the Bluetooth PCM holds more than the target is dropped instead (trimmed), so its fill returns to the target.
 *
 * Status line: "<uptime ms> relay state=<open|closed> in=<frames> out=<frames> dropped=<frames> trimmed=<frames>
 * dropped_closed=<frames> overruns=<n> underruns=<n> opens=<n> drops=<n> fill_ms=<n> delay_ms=<n> cpu_ms=<n>
 * rss_kb=<n> why=<what changed>" (fill: what the Bluetooth PCM holds now; delay: alsa-lib's delay of that PCM, which
 * BlueALSA's plugin makes the whole way to the ear as far as it knows it). Environment: PPBT_AUDIO_CAPTURE (default
 * hw:CARD=Loopback,DEV=1), PPBT_AUDIO_BUFFER_MS (the Bluetooth PCM's buffer, default 100), PPBT_AUDIO_TARGET_MS (its
 * fill above which blocks are trimmed, default 40), DBUS_SYSTEM_BUS_ADDRESS. */
#define _GNU_SOURCE
#include <alsa/asoundlib.h>
#include <dbus/dbus.h>
#include <errno.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>

#define RATE 44100
#define CHANNELS 2
#define PERIOD_FRAMES 512
#define CAPTURE_BUFFER_FRAMES 4096
#define STATS_MS 10000
#define RETRY_MS 1000

static volatile sig_atomic_t stop_asked;

/* alsa-lib's messages (the plugin's included) on stderr, each only when it differs from the one before: a retry every
 * RETRY_MS while no device is there would repeat the same one. */
static void alsa_message(const char *file, int line, const char *function, int err, const char *fmt, ...) {
    static char last[512];
    char text[512];
    va_list ap;
    (void)file;
    (void)line;
    va_start(ap, fmt);
    vsnprintf(text, sizeof text, fmt, ap);
    va_end(ap);
    if (!strcmp(text, last)) return;
    snprintf(last, sizeof last, "%s", text);
    fprintf(stderr, "ppbt-audio: alsa-lib: %s: %s%s%s\n", function ? function : "?", text, err ? ": " : "",
            err ? snd_strerror(err) : "");
}

static void on_signal(int sig) {
    (void)sig;
    stop_asked = 1;
}

static uint64_t uptime_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_BOOTTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

static long rss_kb(void) {
    FILE *f = fopen("/proc/self/status", "r");
    char line[128];
    long kb = -1;
    if (!f) return -1;
    while (fgets(line, sizeof line, f))
        if (sscanf(line, "VmRSS: %ld", &kb) == 1) break;
    fclose(f);
    return kb;
}

static long cpu_ms(void) {
    struct rusage ru;
    if (getrusage(RUSAGE_SELF, &ru) < 0) return -1;
    return (long)(ru.ru_utime.tv_sec + ru.ru_stime.tv_sec) * 1000 + (ru.ru_utime.tv_usec + ru.ru_stime.tv_usec) / 1000;
}

static int env_int(const char *name, int def, int lo, int hi) {
    const char *s = getenv(name);
    char *end;
    long v;
    if (!s || !*s) return def;
    v = strtol(s, &end, 10);
    return *end || v < lo || v > hi ? def : (int)v;
}

/* S16_LE, CHANNELS, RATE, interleaved; period and buffer as near as the PCM allows (*got: the buffer it gave). */
static int set_params(snd_pcm_t *pcm, snd_pcm_uframes_t period, snd_pcm_uframes_t buffer, snd_pcm_uframes_t start,
                      snd_pcm_uframes_t *got) {
    snd_pcm_hw_params_t *hw;
    snd_pcm_sw_params_t *sw;
    unsigned rate = RATE;
    int err;
    snd_pcm_hw_params_alloca(&hw);
    snd_pcm_sw_params_alloca(&sw);
    if ((err = snd_pcm_hw_params_any(pcm, hw)) < 0 ||
        (err = snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED)) < 0 ||
        (err = snd_pcm_hw_params_set_format(pcm, hw, SND_PCM_FORMAT_S16_LE)) < 0 ||
        (err = snd_pcm_hw_params_set_channels(pcm, hw, CHANNELS)) < 0 ||
        (err = snd_pcm_hw_params_set_rate_near(pcm, hw, &rate, NULL)) < 0)
        return err;
    if (rate != RATE) return -EINVAL;
    if ((err = snd_pcm_hw_params_set_period_size_near(pcm, hw, &period, NULL)) < 0 ||
        (err = snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &buffer)) < 0 ||
        (err = snd_pcm_hw_params(pcm, hw)) < 0)
        return err;
    *got = buffer;
    if ((err = snd_pcm_sw_params_current(pcm, sw)) < 0 ||
        (err = snd_pcm_sw_params_set_start_threshold(pcm, sw, start)) < 0 ||
        (err = snd_pcm_sw_params(pcm, sw)) < 0)
        return err;
    return 0;
}

struct relay {
    snd_pcm_t *cap, *bt;
    snd_config_t *conf;
    uint64_t in, out, dropped, trimmed, dropped_closed;
    snd_pcm_uframes_t bt_buffer, target;
    unsigned overruns, underruns, opens, drops;
    uint64_t next_try_ms, next_stats_ms;
    int last_open_err;
};

static void status(struct relay *r, const char *why) {
    snd_pcm_sframes_t delay = 0, avail = 0;
    long fill = 0;
    if (r->bt && snd_pcm_delay(r->bt, &delay) < 0) delay = 0;
    if (r->bt && (avail = snd_pcm_avail(r->bt)) >= 0 && (snd_pcm_uframes_t)avail <= r->bt_buffer)
        fill = (long)(r->bt_buffer - (snd_pcm_uframes_t)avail);
    printf("%llu relay state=%s in=%llu out=%llu dropped=%llu trimmed=%llu dropped_closed=%llu overruns=%u "
           "underruns=%u opens=%u drops=%u fill_ms=%ld delay_ms=%ld cpu_ms=%ld rss_kb=%ld why=%s\n",
           (unsigned long long)uptime_ms(), r->bt ? "open" : "closed", (unsigned long long)r->in,
           (unsigned long long)r->out, (unsigned long long)r->dropped, (unsigned long long)r->trimmed,
           (unsigned long long)r->dropped_closed, r->overruns, r->underruns, r->opens, r->drops, fill * 1000 / RATE,
           (long)delay * 1000 / RATE, cpu_ms(), rss_kb(), why);
    fflush(stdout);
}

/* The Bluetooth PCM: BlueALSA's plugin by its file, the device connected last, A2DP. */
static int load_conf(struct relay *r, const char *plugin) {
    char text[1024];
    snd_input_t *in;
    int err;
    if (strpbrk(plugin, "\"\\\n")) return -EINVAL;
    snprintf(text, sizeof text,
             "pcm_type.bluealsa { lib \"%s\" }\n"
             "pcm.ppbt { type bluealsa device \"00:00:00:00:00:00\" profile \"a2dp\" }\n",
             plugin);
    if ((err = snd_config_top(&r->conf)) < 0) return err;
    if ((err = snd_input_buffer_open(&in, text, -1)) < 0) return err;
    err = snd_config_load(r->conf, in);
    snd_input_close(in);
    return err;
}

static void bt_close(struct relay *r, const char *why) {
    if (!r->bt) return;
    snd_pcm_close(r->bt);
    r->bt = NULL;
    r->drops++;
    r->next_try_ms = uptime_ms() + RETRY_MS;
    status(r, why);
}

static void bt_try_open(struct relay *r, int buffer_ms) {
    snd_pcm_t *pcm;
    snd_pcm_uframes_t buffer = (snd_pcm_uframes_t)RATE * (unsigned)buffer_ms / 1000u;
    int err;
    r->next_try_ms = uptime_ms() + RETRY_MS;
    err = snd_pcm_open_lconf(&pcm, "ppbt", SND_PCM_STREAM_PLAYBACK, SND_PCM_NONBLOCK, r->conf);
    if (err == 0 && (err = set_params(pcm, PERIOD_FRAMES, buffer, PERIOD_FRAMES, &r->bt_buffer)) < 0) snd_pcm_close(pcm);
    if (err < 0) {
        if (err != r->last_open_err) {
            r->last_open_err = err;
            printf("%llu relay open_failed err=%d what=\"%s\"\n", (unsigned long long)uptime_ms(), err,
                   snd_strerror(err));
            fflush(stdout);
        }
        return;
    }
    r->last_open_err = 0;
    r->bt = pcm;
    r->opens++;
    status(r, "open");
}

/* Writes n frames to the Bluetooth PCM; what does not fit now is dropped, and the block is trimmed while the PCM
 * holds more than the target. */
static void bt_write(struct relay *r, const int16_t *buf, snd_pcm_uframes_t n) {
    snd_pcm_sframes_t avail = snd_pcm_avail_update(r->bt);
    if (avail >= 0 && (snd_pcm_uframes_t)avail <= r->bt_buffer && r->bt_buffer - (snd_pcm_uframes_t)avail > r->target) {
        r->trimmed += n;
        return;
    }
    snd_pcm_sframes_t w = snd_pcm_writei(r->bt, buf, n);
    if (w == -EPIPE) {
        r->underruns++;
        if (snd_pcm_prepare(r->bt) < 0) {
            bt_close(r, "prepare_failed");
            r->dropped += n;
            return;
        }
        w = snd_pcm_writei(r->bt, buf, n);
    }
    if (w == -EAGAIN) {
        r->dropped += n;
    } else if (w < 0) {
        r->dropped += n;
        char why[48];
        snprintf(why, sizeof why, "write_err_%d", (int)-w);
        bt_close(r, why);
    } else {
        r->out += (uint64_t)w;
        r->dropped += n - (snd_pcm_uframes_t)w;
    }
}

static int relay(const char *plugin) {
    struct relay r;
    const char *capture = getenv("PPBT_AUDIO_CAPTURE");
    int buffer_ms = env_int("PPBT_AUDIO_BUFFER_MS", 100, 20, 1000);
    int target_ms = env_int("PPBT_AUDIO_TARGET_MS", 40, 10, 1000);
    snd_pcm_uframes_t cap_buffer;
    int16_t buf[PERIOD_FRAMES * CHANNELS];
    int err;
    memset(&r, 0, sizeof r);
    snd_lib_error_set_handler(alsa_message);
    if (!capture || !*capture) capture = "hw:CARD=Loopback,DEV=1";
    if ((err = load_conf(&r, plugin)) < 0) {
        fprintf(stderr, "ppbt-audio: the plugin's configuration: %s\n", snd_strerror(err));
        return 1;
    }
    if ((err = snd_pcm_open(&r.cap, capture, SND_PCM_STREAM_CAPTURE, 0)) < 0 ||
        (err = set_params(r.cap, PERIOD_FRAMES, CAPTURE_BUFFER_FRAMES, 1, &cap_buffer)) < 0) {
        fprintf(stderr, "ppbt-audio: capture %s: %s\n", capture, snd_strerror(err));
        return 1;
    }
    r.target = (snd_pcm_uframes_t)RATE * (unsigned)target_ms / 1000u;
    printf("%llu relay start capture=%s buffer_ms=%d target_ms=%d\n", (unsigned long long)uptime_ms(), capture,
           buffer_ms, target_ms);
    fflush(stdout);
    r.next_stats_ms = uptime_ms() + STATS_MS;
    if ((err = snd_pcm_start(r.cap)) < 0) {
        fprintf(stderr, "ppbt-audio: capture start: %s\n", snd_strerror(err));
        return 1;
    }
    while (!stop_asked) {
        snd_pcm_sframes_t n = snd_pcm_readi(r.cap, buf, PERIOD_FRAMES);
        if (n == -EPIPE || n == -ESTRPIPE) {
            r.overruns++;
            if ((err = snd_pcm_recover(r.cap, (int)n, 1)) < 0 || (err = snd_pcm_start(r.cap)) < 0) break;
            continue;
        }
        if (n == -EINTR) continue;
        if (n < 0) {
            err = (int)n;
            break;
        }
        r.in += (uint64_t)n;
        uint64_t now = uptime_ms();
        if (!r.bt && now >= r.next_try_ms) bt_try_open(&r, buffer_ms);
        if (r.bt)
            bt_write(&r, buf, (snd_pcm_uframes_t)n);
        else
            r.dropped_closed += (uint64_t)n;
        if (now >= r.next_stats_ms) {
            r.next_stats_ms = now + STATS_MS;
            status(&r, "tick");
        }
    }
    if (!stop_asked) fprintf(stderr, "ppbt-audio: capture: %s\n", snd_strerror(err));
    status(&r, stop_asked ? "stop" : "capture_failed");
    if (r.bt) snd_pcm_close(r.bt);
    snd_pcm_close(r.cap);
    snd_config_delete(r.conf);
    return stop_asked ? 0 : 1;
}

/* ------------------------------------------------------------------ find */

static void put_hex(const char *s) {
    for (; *s; s++) printf("%02x", (unsigned char)*s);
}

/* One Device1 property set (a{sv}): what "find" needs. */
struct props {
    const char *name, *icon;
    uint32_t cls;
    int have_class, paired, connected;
};

static void read_props(DBusMessageIter *dict, struct props *p) {
    while (dbus_message_iter_get_arg_type(dict) == DBUS_TYPE_DICT_ENTRY) {
        DBusMessageIter e, v;
        const char *key;
        dbus_message_iter_recurse(dict, &e);
        dbus_message_iter_get_basic(&e, &key);
        dbus_message_iter_next(&e);
        dbus_message_iter_recurse(&e, &v);
        int t = dbus_message_iter_get_arg_type(&v);
        if (!strcmp(key, "Name") && t == DBUS_TYPE_STRING) dbus_message_iter_get_basic(&v, &p->name);
        else if (!strcmp(key, "Icon") && t == DBUS_TYPE_STRING) dbus_message_iter_get_basic(&v, &p->icon);
        else if (!strcmp(key, "Class") && t == DBUS_TYPE_UINT32) {
            dbus_message_iter_get_basic(&v, &p->cls);
            p->have_class = 1;
        } else if ((!strcmp(key, "Paired") || !strcmp(key, "Connected")) && t == DBUS_TYPE_BOOLEAN) {
            dbus_bool_t b;
            dbus_message_iter_get_basic(&v, &b);
            *(!strcmp(key, "Paired") ? &p->paired : &p->connected) = b ? 1 : 0;
        }
        dbus_message_iter_next(dict);
    }
}

static int find(void) {
    DBusError e;
    DBusMessageIter top, objs;
    dbus_error_init(&e);
    DBusConnection *c = dbus_bus_get(DBUS_BUS_SYSTEM, &e);
    if (!c) {
        fprintf(stderr, "ppbt-audio: system bus: %s\n", e.message);
        return 1;
    }
    DBusMessage *m = dbus_message_new_method_call("org.bluez", "/", "org.freedesktop.DBus.ObjectManager",
                                                  "GetManagedObjects");
    DBusMessage *reply = dbus_connection_send_with_reply_and_block(c, m, 5000, &e);
    dbus_message_unref(m);
    if (!reply) {
        fprintf(stderr, "ppbt-audio: BlueZ: %s\n", e.message);
        return 1;
    }
    if (!dbus_message_iter_init(reply, &top) || dbus_message_iter_get_arg_type(&top) != DBUS_TYPE_ARRAY) {
        dbus_message_unref(reply);
        return 1;
    }
    dbus_message_iter_recurse(&top, &objs);
    while (dbus_message_iter_get_arg_type(&objs) == DBUS_TYPE_DICT_ENTRY) {
        DBusMessageIter obj, ifaces;
        dbus_message_iter_recurse(&objs, &obj);
        dbus_message_iter_next(&obj);
        dbus_message_iter_recurse(&obj, &ifaces);
        while (dbus_message_iter_get_arg_type(&ifaces) == DBUS_TYPE_DICT_ENTRY) {
            DBusMessageIter ie, pd;
            const char *iface;
            dbus_message_iter_recurse(&ifaces, &ie);
            dbus_message_iter_get_basic(&ie, &iface);
            dbus_message_iter_next(&ie);
            if (!strcmp(iface, "org.bluez.Device1")) {
                struct props p = {0};
                dbus_message_iter_recurse(&ie, &pd);
                read_props(&pd, &p);
                int audio = (p.have_class && ((p.cls >> 8) & 0x1f) == 0x04) || (p.icon && !strncmp(p.icon, "audio-", 6));
                if (audio && p.name && *p.name) {
                    printf("paired=%d connected=%d name_hex=", p.paired, p.connected);
                    put_hex(p.name);
                    printf("\n");
                }
            }
            dbus_message_iter_next(&ifaces);
        }
        dbus_message_iter_next(&objs);
    }
    dbus_message_unref(reply);
    return 0;
}

int main(int argc, char **argv) {
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    if (argc == 3 && !strcmp(argv[1], "relay")) return relay(argv[2]);
    if (argc == 2 && !strcmp(argv[1], "find")) return find();
    fprintf(stderr, "usage: ppbt-audio relay PLUGIN | ppbt-audio find\n");
    return 2;
}
