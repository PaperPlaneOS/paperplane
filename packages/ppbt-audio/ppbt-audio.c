/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ppbt-audio: the Bluetooth audio relay of PaperPlane's H700 images.
 *
 *   ppbt-audio relay PLUGIN   copies what programs play to the loopback sound card (snd-aloop: its playback side,
 *                             device 0; read here from its capture side, device 1) to the Bluetooth audio device
 *                             connected last, through BlueALSA's ALSA PCM plugin (the file PLUGIN), and sets that
 *                             device's volume from the frontend's level. Started by ppbt when an audio device's stream
 *                             first appears; runs until TERM or INT.
 *
 * It waits for events only: the system bus (BlueALSA's PCMs coming and going and their volume, BlueZ's A2DP transports
 * and whether they carry a volume), the loopback card's controls ("PCM Slave Active": a program plays to it), the
 * volume file (inotify) and its signals. It streams only while a BlueALSA A2DP PCM is there and something plays; then
 * the capture is read period by period. Otherwise the capture is stopped and nothing wakes it: no timer, no retry. The
 * Bluetooth PCM is opened non-blocking when both are true and closed when its PCM goes, on a write error (it opens
 * again with the next PCM or the next start of playback) or after IDLE_CLOSE_MS with nothing playing (so BlueALSA can
 * suspend the stream while the screen is off; short gaps, such as a game's start, keep it open). When playback stops
 * the Bluetooth PCM is dropped (BlueALSA's plugin ends its IO thread) and prepared again at the next start.
 *
 * Both sides run at 44100 Hz, S16_LE, two channels: the loopback is paced by the kernel's timer and BlueALSA's encoder
 * by the system clock, so nothing resamples. Each start of the Bluetooth PCM (a stream's start, a new PCM while one
 * plays, after an underrun) is preceded by PREFILL_PERIODS periods of silence: the plugin's IO thread takes a period
 * as soon as it is written, so with one period queued each period's write races the next take. A block that does not
 * fit the Bluetooth PCM is dropped, and while that PCM holds more than the target a block is dropped too (trimmed): a
 * backlog left by a stall on the Bluetooth side would otherwise stay for good as added latency.
 *
 * Volume: the level 0-20 is the first line of DIR/volume (DIR: PPBT_AUDIO_RUN), which the frontend writes. It goes to
 * BlueALSA's PCM as Volume 0-127 (level 0 also mutes) on both channels: native (AVRCP absolute volume, the device's
 * own amplifier) when BlueZ's transport for the device has a Volume property, else BlueALSA's software volume. The
 * transport gets its Volume once AVRCP is up, a little after the PCM appears, so the first level waits for that
 * Volume or for the first sound, whichever comes first (software only if the sound comes first). Nothing is sent for a
 * device whose transport has gone (its PCM is being removed). A change the device makes itself (its buttons, native
 * volume) is written back to DIR/volume as a level, so the frontend's next step starts from it; a report equal to a
 * value the relay sent within ECHO_MS is the device confirming that value, not a change of its own.
 *
 * TERM and INT end it. They are taken by a handler on the main thread (never blocked there): BlueALSA's plugin runs
 * an IO thread that blocks every signal and waits in sigwait() while its stream is paused, which takes a signal that
 * is pending for the whole process.
 *
 * Lines on stdout, one per event: "<uptime ms> relay <event> key=value...", never a name or an address. Environment:
 * PPBT_AUDIO_RUN (DIR), PPBT_AUDIO_CAPTURE (default hw:CARD=Loopback,DEV=1,SUBDEV=0), PPBT_AUDIO_CTL (the loopback's
 * control device, default hw:CARD=Loopback; empty: something always plays; "-": nothing plays), PPBT_AUDIO_PCM (an
 * ALSA PCM name used instead of the plugin's), PPBT_AUDIO_BUFFER_MS (the Bluetooth PCM's buffer, default 100),
 * PPBT_AUDIO_TARGET_MS (its fill above which blocks are trimmed, default 40), PPBT_AUDIO_STATS_MS (a counters line
 * that often while streaming; default 0: none), PPBT_AUDIO_ECHO_MS (ECHO_MS), DBUS_SYSTEM_BUS_ADDRESS. */
#define _GNU_SOURCE
#include <alsa/asoundlib.h>
#include <dbus/dbus.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>

#define RATE 44100
#define CHANNELS 2
#define PERIOD_FRAMES 512
#define CAPTURE_BUFFER_FRAMES 4096
#define IDLE_CLOSE_MS 5000
#define PREFILL_PERIODS 2
#define ECHO_MS 1000
#define ECHO_KEEP 4
#define LEVEL_MAX 20
#define A2DP_VOLUME_MAX 127
#define MAX_PCMS 8
#define MAX_TRANSPORTS 8
#define PATH_BYTES 192
#define BLUEALSA "org.bluealsa"
#define PCM_IFACE "org.bluealsa.PCM1"
#define TRANSPORT_IFACE "org.bluez.MediaTransport1"
#define MAX_FDS 16

/* alsa-lib's messages (the plugin's included) on stderr, each only when it differs from the one before. */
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

static uint64_t uptime_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_BOOTTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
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

static void say(const char *fmt, ...) {
    va_list ap;
    printf("%llu relay ", (unsigned long long)uptime_ms());
    va_start(ap, fmt);
    vprintf(fmt, ap);
    va_end(ap);
    putchar('\n');
    fflush(stdout);
}

/* A BlueALSA PCM the relay can play to: an A2DP source's sink side. */
struct pcm {
    char path[PATH_BYTES], device[PATH_BYTES];
    uint32_t seq;
    int channels;
    int volume;       /* its Volume's first byte as BlueALSA reports it (bit 7: muted), -1 not known */
    int soft;         /* its SoftVolume, -1 not known */
};

/* A BlueZ A2DP transport: which device, and whether it carries a volume (AVRCP absolute volume). Gone, its device's
 * PCM is on its way out: no volume is sent to it. */
struct transport {
    char path[PATH_BYTES], device[PATH_BYTES];
    int has_volume;
};

static struct {
    snd_pcm_t *cap, *bt;
    snd_config_t *conf;
    snd_ctl_t *ctl;
    snd_ctl_elem_value_t *active_val;
    DBusConnection *bus;
    const char *dir, *pcm_name;
    int ino, sig_pipe[2];
    struct pcm pcms[MAX_PCMS];
    int npcm;
    struct transport tps[MAX_TRANSPORTS];
    int ntp;
    int active;              /* something plays to the loopback */
    int streaming;           /* the capture runs */
    int bt_failed;           /* the last open or write failed: wait for a new PCM or a new start of playback */
    int level;               /* the frontend's level, -1 before any */
    int sent_byte, sent_soft;
    int echo_wait;           /* a volume was sent; BlueALSA has not reported it back yet */
    struct { int byte; uint64_t at; } sent[ECHO_KEEP];  /* the last values sent, for ECHO_MS */
    int nsent;
    char sent_path[PATH_BYTES];
    uint64_t idle_since, next_stats;
    int stats_ms, buffer_ms, echo_ms;
    snd_pcm_uframes_t bt_buffer, target;
    uint64_t in, out, dropped, trimmed, prefilled;
    unsigned underruns, overruns, opens;
} r;

/* ------------------------------------------------------------------ ALSA */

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
        (err = snd_pcm_sw_params_set_avail_min(pcm, sw, period)) < 0 ||
        (err = snd_pcm_sw_params(pcm, sw)) < 0)
        return err;
    return 0;
}

/* The Bluetooth PCM: BlueALSA's plugin by its file, the device connected last, A2DP. */
static int load_conf(const char *plugin) {
    char text[1024];
    snd_input_t *in;
    int err;
    if (strpbrk(plugin, "\"\\\n")) return -EINVAL;
    snprintf(text, sizeof text,
             "pcm_type.bluealsa { lib \"%s\" }\n"
             "pcm.ppbt { type bluealsa device \"00:00:00:00:00:00\" profile \"a2dp\" }\n",
             plugin);
    if ((err = snd_config_top(&r.conf)) < 0) return err;
    if ((err = snd_input_buffer_open(&in, text, -1)) < 0) return err;
    err = snd_config_load(r.conf, in);
    snd_input_close(in);
    return err;
}

static void stats(const char *why) {
    say("stats in=%llu out=%llu dropped=%llu trimmed=%llu prefilled=%llu underruns=%u overruns=%u opens=%u cpu_ms=%ld "
        "why=%s", (unsigned long long)r.in, (unsigned long long)r.out, (unsigned long long)r.dropped,
        (unsigned long long)r.trimmed, (unsigned long long)r.prefilled, r.underruns, r.overruns, r.opens, cpu_ms(), why);
}

static void bt_close(const char *why) {
    if (!r.bt) return;
    snd_pcm_close(r.bt);
    r.bt = NULL;
    say("bt_close why=%s out=%llu dropped=%llu underruns=%u", why, (unsigned long long)r.out,
        (unsigned long long)r.dropped, r.underruns);
}

/* The Bluetooth PCM prepared (after a drop or an underrun) and PREFILL_PERIODS periods of silence written ahead of
 * the stream: the first of them starts it (its start threshold is one period). False when it can't be prepared. */
static int bt_prefill(void) {
    static const int16_t zeros[PERIOD_FRAMES * CHANNELS];
    snd_pcm_state_t st = snd_pcm_state(r.bt);
    if (st != SND_PCM_STATE_PREPARED && st != SND_PCM_STATE_RUNNING && snd_pcm_prepare(r.bt) < 0) return 0;
    if (snd_pcm_state(r.bt) == SND_PCM_STATE_RUNNING) return 1;
    for (int i = 0; i < PREFILL_PERIODS; i++) {
        snd_pcm_sframes_t w = snd_pcm_writei(r.bt, zeros, PERIOD_FRAMES);
        if (w < 0) break;
        r.prefilled += (uint64_t)w;
    }
    return 1;
}

static void bt_open(void) {
    snd_pcm_t *pcm;
    snd_pcm_uframes_t buffer = (snd_pcm_uframes_t)RATE * (unsigned)r.buffer_ms / 1000u;
    snd_pcm_sframes_t delay = 0;
    int err = r.pcm_name ? snd_pcm_open(&pcm, r.pcm_name, SND_PCM_STREAM_PLAYBACK, SND_PCM_NONBLOCK)
                         : snd_pcm_open_lconf(&pcm, "ppbt", SND_PCM_STREAM_PLAYBACK, SND_PCM_NONBLOCK, r.conf);
    if (err == 0 && (err = set_params(pcm, PERIOD_FRAMES, buffer, PERIOD_FRAMES, &r.bt_buffer)) < 0) snd_pcm_close(pcm);
    if (err < 0) {
        r.bt_failed = 1;
        say("bt_open failed err=%d what=\"%s\"", err, snd_strerror(err));
        return;
    }
    r.bt = pcm;
    r.bt_failed = 0;
    r.opens++;
    if (snd_pcm_delay(pcm, &delay) < 0) delay = 0;
    say("bt_open buffer_ms=%lu delay_ms=%ld", (unsigned long)(r.bt_buffer * 1000 / RATE), (long)delay * 1000 / RATE);
    if (r.streaming) bt_prefill();  /* a new PCM while something plays */
}

/* Writes n frames to the Bluetooth PCM; what does not fit now is dropped, and the block is trimmed while the PCM
 * holds more than the target. */
static void bt_write(const int16_t *buf, snd_pcm_uframes_t n) {
    snd_pcm_sframes_t avail = snd_pcm_avail_update(r.bt);
    if (avail >= 0 && (snd_pcm_uframes_t)avail <= r.bt_buffer && r.bt_buffer - (snd_pcm_uframes_t)avail > r.target) {
        r.trimmed += n;
        return;
    }
    snd_pcm_sframes_t w = snd_pcm_writei(r.bt, buf, n);
    if (w == -EPIPE) {
        r.underruns++;
        if (!bt_prefill()) {
            r.dropped += n;
            r.bt_failed = 1;
            bt_close("prepare_failed");
            return;
        }
        w = snd_pcm_writei(r.bt, buf, n);
    }
    if (w == -EAGAIN) {
        r.dropped += n;
    } else if (w < 0) {
        char why[48];
        r.dropped += n;
        r.bt_failed = 1;
        snprintf(why, sizeof why, "write_err_%d", (int)-w);
        bt_close(why);
    } else {
        r.out += (uint64_t)w;
        r.dropped += n - (snd_pcm_uframes_t)w;
    }
}

static void capture_start(void) {
    int err;
    if (r.streaming) return;
    if ((err = snd_pcm_prepare(r.cap)) < 0 || (err = snd_pcm_start(r.cap)) < 0) {
        say("capture_start failed err=%d", err);
        return;
    }
    r.streaming = 1;
    if (r.bt && !bt_prefill()) {
        r.bt_failed = 1;
        bt_close("prepare_failed");
    }
    say("stream start");
}

static void capture_stop(const char *why) {
    if (!r.streaming) return;
    snd_pcm_drop(r.cap);
    /* The plugin's IO thread ends with the drop; the next start prepares the PCM again (bt_prefill). */
    if (r.bt) snd_pcm_drop(r.bt);
    r.streaming = 0;
    say("stream stop why=%s", why);
    if (r.stats_ms) stats(why);
}

/* The periods the capture has now (at most a buffer's worth, so the loop goes back to its other events): read, and on
 * to the Bluetooth PCM. */
static void capture_read(void) {
    int16_t buf[PERIOD_FRAMES * CHANNELS];
    for (int k = 0; k < CAPTURE_BUFFER_FRAMES / PERIOD_FRAMES; k++) {
        snd_pcm_sframes_t n = snd_pcm_readi(r.cap, buf, PERIOD_FRAMES);
        if (n == -EAGAIN) return;
        if (n == -EPIPE || n == -ESTRPIPE) {
            r.overruns++;
            if (snd_pcm_recover(r.cap, (int)n, 1) < 0 || snd_pcm_start(r.cap) < 0) {
                r.streaming = 0;
                say("stream stop why=capture_failed");
            }
            return;
        }
        if (n < 0) {
            if (n == -EINTR) continue;
            r.streaming = 0;
            snd_pcm_drop(r.cap);
            say("stream stop why=capture_err_%d", (int)-n);
            return;
        }
        r.in += (uint64_t)n;
        if (r.bt) bt_write(buf, (snd_pcm_uframes_t)n);
        if (n < PERIOD_FRAMES) return;
    }
}

/* The loopback's "PCM Slave Active" for its capture side (device 1, subdevice 0): its playback side runs. */
static void read_active(void) {
    int was = r.active;
    if (!r.ctl) return;
    if (snd_ctl_elem_read(r.ctl, r.active_val) < 0) return;
    r.active = snd_ctl_elem_value_get_boolean(r.active_val, 0) != 0;
    if (r.active != was) say("playback active=%d", r.active);
}

/* ------------------------------------------------------------------ volume */

static int level_to_byte(int level) { return (level * A2DP_VOLUME_MAX + LEVEL_MAX / 2) / LEVEL_MAX; }
static int byte_to_level(int b) { return ((b & 0x7f) * LEVEL_MAX + A2DP_VOLUME_MAX / 2) / A2DP_VOLUME_MAX; }

static int read_level(void) {
    char path[512], buf[16];
    int fd, n;
    snprintf(path, sizeof path, "%s/volume", r.dir);
    if ((fd = open(path, O_RDONLY | O_CLOEXEC)) < 0) return -1;
    n = (int)read(fd, buf, sizeof buf - 1);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = 0;
    char *end;
    long v = strtol(buf, &end, 10);
    if (end == buf || (*end && *end != '\n') || v < 0 || v > LEVEL_MAX) return -1;
    return (int)v;
}

static void write_level(int level) {
    char path[512], tmp[540], text[16];
    int fd, n = snprintf(text, sizeof text, "%d\n", level);
    snprintf(path, sizeof path, "%s/volume", r.dir);
    snprintf(tmp, sizeof tmp, "%s.relay", path);
    if ((fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644)) < 0) return;
    int ok = write(fd, text, (size_t)n) == n;
    if (close(fd) == 0 && ok) rename(tmp, path);
    else unlink(tmp);
}

static struct pcm *current_pcm(void) {
    struct pcm *best = NULL;
    for (int i = 0; i < r.npcm; i++)
        if (!best || r.pcms[i].seq > best->seq) best = &r.pcms[i];
    return best;
}

/* The device's transport: 1 with a Volume (native volume), 0 without, -1 none (not there yet, or gone). */
static int transport_volume(const char *device) {
    for (int i = 0; i < r.ntp; i++)
        if (!strcmp(r.tps[i].device, device)) return r.tps[i].has_volume;
    return -1;
}

static void sent_keep(int b) {
    if (r.nsent == ECHO_KEEP) memmove(r.sent, r.sent + 1, sizeof r.sent[0] * (ECHO_KEEP - 1)), r.nsent--;
    r.sent[r.nsent].byte = b & 0x7f;
    r.sent[r.nsent++].at = uptime_ms();
}

/* A value the relay sent within ECHO_MS: the device's confirmation of it can come that late (AVRCP), after a later
 * value was sent. */
static int sent_lately(int b) {
    uint64_t now = uptime_ms();
    for (int i = 0; i < r.nsent; i++)
        if (r.sent[i].byte == (b & 0x7f) && now - r.sent[i].at <= (uint64_t)r.echo_ms) return 1;
    return 0;
}

static void set_property(const char *path, const char *key, int type, const void *value, int nbytes) {
    DBusMessage *m = dbus_message_new_method_call(BLUEALSA, path, "org.freedesktop.DBus.Properties", "Set");
    DBusMessageIter it, var, arr;
    const char *iface = PCM_IFACE;
    if (!m) return;
    dbus_message_iter_init_append(m, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &key);
    if (type == DBUS_TYPE_ARRAY) {
        dbus_message_iter_open_container(&it, DBUS_TYPE_VARIANT, "ay", &var);
        dbus_message_iter_open_container(&var, DBUS_TYPE_ARRAY, "y", &arr);
        dbus_message_iter_append_fixed_array(&arr, DBUS_TYPE_BYTE, &value, nbytes);
        dbus_message_iter_close_container(&var, &arr);
    } else {
        dbus_message_iter_open_container(&it, DBUS_TYPE_VARIANT, "b", &var);
        dbus_message_iter_append_basic(&var, DBUS_TYPE_BOOLEAN, value);
    }
    dbus_message_iter_close_container(&it, &var);
    dbus_message_set_no_reply(m, TRUE);
    dbus_connection_send(r.bus, m, NULL);
    dbus_message_unref(m);
}

/* The level to the current PCM, when it, its volume mode or the level changed since the last send. The mode: native
 * once the transport has a Volume; software when the sound starts (the Bluetooth PCM is open) without one, or once
 * software was sent to this PCM; until then nothing is sent. Nothing either while the transport is not there. */
static void apply_volume(void) {
    struct pcm *p = current_pcm();
    if (!p || r.level < 0) return;
    int tv = transport_volume(p->device);
    if (tv < 0) return;
    int same = !strcmp(r.sent_path, p->path);
    if (!tv && !r.bt && !(same && r.sent_soft == 1)) return;
    int soft = !tv;
    int b = level_to_byte(r.level) | (r.level == 0 ? 0x80 : 0);
    if (same && r.sent_byte == b && r.sent_soft == soft) return;
    if (p->soft != soft) {
        /* BlueALSA sets the volume to its top or the device's when the mode changes: the level follows at once. */
        dbus_bool_t v = soft ? TRUE : FALSE;
        set_property(p->path, "SoftVolume", DBUS_TYPE_BOOLEAN, &v, 0);
    }
    uint8_t bytes[8];
    int n = p->channels > 0 && p->channels <= 8 ? p->channels : CHANNELS;
    for (int i = 0; i < n; i++) bytes[i] = (uint8_t)b;
    set_property(p->path, "Volume", DBUS_TYPE_ARRAY, bytes, n);
    snprintf(r.sent_path, sizeof r.sent_path, "%s", p->path);
    r.sent_byte = b;
    r.sent_soft = soft;
    r.echo_wait = 1;
    sent_keep(b);
    p->soft = soft;
    say("volume_set level=%d byte=%d mode=%s", r.level, b & 0x7f, soft ? "software" : "native");
}

/* The PCM's Volume as BlueALSA reports it: a change the relay did not send is the device's own (native volume). */
static void volume_reported(struct pcm *p, int b) {
    int was = p->volume;
    p->volume = b;
    say("volume_reported byte=%d level=%d mode=%s", b & 0x7f, byte_to_level(b),
        p->soft == 1 ? "software" : p->soft == 0 ? "native" : "unknown");
    if (p != current_pcm()) return;
    /* Until BlueALSA reports the volume just sent, a report is a step of its own on the way there (a mode change). */
    if (r.echo_wait) {
        if ((b & 0x7f) == (r.sent_byte & 0x7f)) r.echo_wait = 0;
        return;
    }
    if (p->soft != 0 || b == was || (b & 0x7f) == (r.sent_byte & 0x7f) || sent_lately(b)) return;
    int level = byte_to_level(b);
    r.sent_byte = level_to_byte(level) | (level == 0 ? 0x80 : 0);
    if (level != r.level) {
        r.level = level;
        write_level(level);
        say("volume_from_device level=%d", level);
    }
}

/* ------------------------------------------------------------------ the system bus */

static struct pcm *pcm_by_path(const char *path) {
    for (int i = 0; i < r.npcm; i++)
        if (!strcmp(r.pcms[i].path, path)) return &r.pcms[i];
    return NULL;
}

static struct transport *tp_by_path(const char *path) {
    for (int i = 0; i < r.ntp; i++)
        if (!strcmp(r.tps[i].path, path)) return &r.tps[i];
    return NULL;
}

/* One PCM1 property set (a{sv}). *transport and *mode are copied out when present. */
static void pcm_props(DBusMessageIter *dict, struct pcm *p, char *transport, char *mode) {
    while (dbus_message_iter_get_arg_type(dict) == DBUS_TYPE_DICT_ENTRY) {
        DBusMessageIter e, v;
        const char *key, *s;
        dbus_message_iter_recurse(dict, &e);
        dbus_message_iter_get_basic(&e, &key);
        dbus_message_iter_next(&e);
        dbus_message_iter_recurse(&e, &v);
        int t = dbus_message_iter_get_arg_type(&v);
        if (!strcmp(key, "Device") && t == DBUS_TYPE_OBJECT_PATH) {
            dbus_message_iter_get_basic(&v, &s);
            snprintf(p->device, sizeof p->device, "%s", s);
        } else if (!strcmp(key, "Sequence") && t == DBUS_TYPE_UINT32) {
            dbus_message_iter_get_basic(&v, &p->seq);
        } else if (!strcmp(key, "Channels") && t == DBUS_TYPE_BYTE) {
            uint8_t c;
            dbus_message_iter_get_basic(&v, &c);
            p->channels = c;
        } else if (!strcmp(key, "SoftVolume") && t == DBUS_TYPE_BOOLEAN) {
            dbus_bool_t b;
            dbus_message_iter_get_basic(&v, &b);
            p->soft = b ? 1 : 0;
        } else if (!strcmp(key, "Volume") && t == DBUS_TYPE_ARRAY) {
            DBusMessageIter a;
            const uint8_t *bytes = NULL;
            int n = 0;
            dbus_message_iter_recurse(&v, &a);
            if (dbus_message_iter_get_arg_type(&a) == DBUS_TYPE_BYTE) dbus_message_iter_get_fixed_array(&a, &bytes, &n);
            if (n > 0 && p->path[0] && transport == NULL) volume_reported(p, bytes[0]);
            else if (n > 0) p->volume = bytes[0];
        } else if (transport && !strcmp(key, "Transport") && t == DBUS_TYPE_STRING) {
            dbus_message_iter_get_basic(&v, &s);
            snprintf(transport, 32, "%s", s);
        } else if (mode && !strcmp(key, "Mode") && t == DBUS_TYPE_STRING) {
            dbus_message_iter_get_basic(&v, &s);
            snprintf(mode, 16, "%s", s);
        }
        dbus_message_iter_next(dict);
    }
}

/* One transport property set (a{sv}). */
static void tp_props(DBusMessageIter *dict, struct transport *tp) {
    while (dbus_message_iter_get_arg_type(dict) == DBUS_TYPE_DICT_ENTRY) {
        DBusMessageIter e, v;
        const char *key, *s;
        dbus_message_iter_recurse(dict, &e);
        dbus_message_iter_get_basic(&e, &key);
        dbus_message_iter_next(&e);
        dbus_message_iter_recurse(&e, &v);
        if (!strcmp(key, "Device") && dbus_message_iter_get_arg_type(&v) == DBUS_TYPE_OBJECT_PATH) {
            dbus_message_iter_get_basic(&v, &s);
            snprintf(tp->device, sizeof tp->device, "%s", s);
        } else if (!strcmp(key, "Volume")) {
            if (!tp->has_volume) say("transport volume=1");
            tp->has_volume = 1;
        }
        dbus_message_iter_next(dict);
    }
}

/* An object's interfaces (a{sa{sv}}), from GetManagedObjects or InterfacesAdded. */
static void added(const char *path, DBusMessageIter *ifaces) {
    while (dbus_message_iter_get_arg_type(ifaces) == DBUS_TYPE_DICT_ENTRY) {
        DBusMessageIter e, dict;
        const char *iface;
        dbus_message_iter_recurse(ifaces, &e);
        dbus_message_iter_get_basic(&e, &iface);
        dbus_message_iter_next(&e);
        dbus_message_iter_recurse(&e, &dict);
        if (!strcmp(iface, PCM_IFACE) && !pcm_by_path(path) && r.npcm < MAX_PCMS) {
            struct pcm p = {.channels = CHANNELS, .volume = -1, .soft = -1};
            char transport[32] = "", mode[16] = "";
            pcm_props(&dict, &p, transport, mode);
            if (!strcmp(transport, "A2DP-source") && !strcmp(mode, "sink")) {
                snprintf(p.path, sizeof p.path, "%s", path);
                r.pcms[r.npcm++] = p;
                r.bt_failed = 0;
                say("pcm there pcms=%d native=%d", r.npcm, transport_volume(p.device) == 1);
            }
        } else if (!strcmp(iface, TRANSPORT_IFACE) && !tp_by_path(path) && r.ntp < MAX_TRANSPORTS) {
            struct transport tp = {.has_volume = 0};
            snprintf(tp.path, sizeof tp.path, "%s", path);
            tp_props(&dict, &tp);
            r.tps[r.ntp++] = tp;
        }
        dbus_message_iter_next(ifaces);
    }
}

static void removed(const char *path, DBusMessageIter *list) {
    while (dbus_message_iter_get_arg_type(list) == DBUS_TYPE_STRING) {
        const char *iface;
        dbus_message_iter_get_basic(list, &iface);
        if (!strcmp(iface, PCM_IFACE)) {
            struct pcm *p = pcm_by_path(path);
            if (p) {
                int was_current = p == current_pcm();
                *p = r.pcms[--r.npcm];
                say("pcm gone pcms=%d", r.npcm);
                if (was_current) {
                    bt_close("pcm_gone");
                    r.sent_path[0] = 0;
                    r.echo_wait = 0;
                }
            }
        } else if (!strcmp(iface, TRANSPORT_IFACE)) {
            struct transport *tp = tp_by_path(path);
            if (tp) {
                *tp = r.tps[--r.ntp];
                say("transport gone");
            }
        }
        dbus_message_iter_next(list);
    }
}

static void managed_objects(const char *service, const char *root) {
    DBusMessage *m = dbus_message_new_method_call(service, root, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects");
    DBusMessage *reply;
    DBusMessageIter top, objs;
    if (!m) return;
    reply = dbus_connection_send_with_reply_and_block(r.bus, m, 3000, NULL);
    dbus_message_unref(m);
    if (!reply) return;
    if (dbus_message_iter_init(reply, &top) && dbus_message_iter_get_arg_type(&top) == DBUS_TYPE_ARRAY) {
        dbus_message_iter_recurse(&top, &objs);
        while (dbus_message_iter_get_arg_type(&objs) == DBUS_TYPE_DICT_ENTRY) {
            DBusMessageIter obj, ifaces;
            const char *path;
            dbus_message_iter_recurse(&objs, &obj);
            dbus_message_iter_get_basic(&obj, &path);
            dbus_message_iter_next(&obj);
            dbus_message_iter_recurse(&obj, &ifaces);
            added(path, &ifaces);
            dbus_message_iter_next(&objs);
        }
    }
    dbus_message_unref(reply);
}

static DBusHandlerResult on_signal(DBusConnection *c, DBusMessage *m, void *data) {
    DBusMessageIter it;
    const char *path;
    (void)c;
    (void)data;
    if (dbus_message_get_type(m) != DBUS_MESSAGE_TYPE_SIGNAL) return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    if (dbus_message_is_signal(m, "org.freedesktop.DBus", "NameOwnerChanged")) {
        const char *name, *old, *new_;
        if (dbus_message_get_args(m, NULL, DBUS_TYPE_STRING, &name, DBUS_TYPE_STRING, &old, DBUS_TYPE_STRING, &new_,
                                  DBUS_TYPE_INVALID) && !strcmp(name, BLUEALSA)) {
            /* BlueALSA's service went or came again: its PCMs with it. */
            if (r.npcm) bt_close("service_gone");
            r.npcm = 0;
            r.sent_path[0] = 0;
            say("service %s", *new_ ? "up" : "gone");
            if (*new_) managed_objects(BLUEALSA, "/org/bluealsa");
        }
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    if (!dbus_message_iter_init(m, &it) || dbus_message_iter_get_arg_type(&it) != DBUS_TYPE_OBJECT_PATH) {
        if (dbus_message_is_signal(m, "org.freedesktop.DBus.Properties", "PropertiesChanged") &&
            dbus_message_iter_init(m, &it) && dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_STRING) {
            const char *iface;
            DBusMessageIter dict;
            path = dbus_message_get_path(m);
            dbus_message_iter_get_basic(&it, &iface);
            dbus_message_iter_next(&it);
            if (!path || dbus_message_iter_get_arg_type(&it) != DBUS_TYPE_ARRAY) return DBUS_HANDLER_RESULT_HANDLED;
            dbus_message_iter_recurse(&it, &dict);
            if (!strcmp(iface, PCM_IFACE)) {
                struct pcm *p = pcm_by_path(path);
                if (p) pcm_props(&dict, p, NULL, NULL);
            } else if (!strcmp(iface, TRANSPORT_IFACE)) {
                struct transport *tp = tp_by_path(path);
                if (tp) tp_props(&dict, tp);
            }
        }
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    dbus_message_iter_get_basic(&it, &path);
    dbus_message_iter_next(&it);
    if (dbus_message_get_type(m) == DBUS_MESSAGE_TYPE_SIGNAL &&
        dbus_message_is_signal(m, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded") &&
        dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_ARRAY) {
        DBusMessageIter ifaces;
        dbus_message_iter_recurse(&it, &ifaces);
        added(path, &ifaces);
    } else if (dbus_message_is_signal(m, "org.freedesktop.DBus.ObjectManager", "InterfacesRemoved") &&
               dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_ARRAY) {
        DBusMessageIter list;
        dbus_message_iter_recurse(&it, &list);
        removed(path, &list);
    }
    return DBUS_HANDLER_RESULT_HANDLED;
}

static int bus_open(void) {
    DBusError e;
    dbus_error_init(&e);
    r.bus = dbus_bus_get_private(DBUS_BUS_SYSTEM, &e);
    if (!r.bus) {
        fprintf(stderr, "ppbt-audio: system bus: %s\n", e.message);
        dbus_error_free(&e);
        return -1;
    }
    dbus_connection_set_exit_on_disconnect(r.bus, FALSE);
    dbus_connection_add_filter(r.bus, on_signal, NULL, NULL);
    dbus_bus_add_match(r.bus, "type='signal',sender='org.bluealsa',interface='org.freedesktop.DBus.ObjectManager'", NULL);
    dbus_bus_add_match(r.bus, "type='signal',sender='org.bluealsa',interface='org.freedesktop.DBus.Properties',"
                              "member='PropertiesChanged',arg0='org.bluealsa.PCM1'", NULL);
    dbus_bus_add_match(r.bus, "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager'", NULL);
    dbus_bus_add_match(r.bus, "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.Properties',"
                              "member='PropertiesChanged',arg0='org.bluez.MediaTransport1'", NULL);
    dbus_bus_add_match(r.bus, "type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluealsa'",
                       NULL);
    managed_objects("org.bluez", "/");
    managed_objects(BLUEALSA, "/org/bluealsa");
    return 0;
}

/* ------------------------------------------------------------------ the loop */

static int ctl_open(void) {
    const char *name = getenv("PPBT_AUDIO_CTL");
    snd_ctl_elem_id_t *id;
    int err;
    if (name && (!*name || !strcmp(name, "-"))) {
        r.active = !*name;
        return 0;
    }
    if ((err = snd_ctl_open(&r.ctl, name ? name : "hw:CARD=Loopback", SND_CTL_NONBLOCK)) < 0) return err;
    snd_ctl_elem_id_alloca(&id);
    snd_ctl_elem_id_set_interface(id, SND_CTL_ELEM_IFACE_PCM);
    snd_ctl_elem_id_set_name(id, "PCM Slave Active");
    snd_ctl_elem_id_set_device(id, 1);
    snd_ctl_elem_id_set_subdevice(id, 0);
    if ((err = snd_ctl_elem_value_malloc(&r.active_val)) < 0) return err;
    snd_ctl_elem_value_set_id(r.active_val, id);
    if ((err = snd_ctl_subscribe_events(r.ctl, 1)) < 0) return err;
    read_active();
    return 0;
}

static void on_term(int sig) {
    int e = errno;
    char c = (char)sig;
    ssize_t w = write(r.sig_pipe[1], &c, 1);
    (void)w;
    errno = e;
}

static int watch_open(void) {
    struct sigaction sa;
    sigset_t set;
    if (pipe2(r.sig_pipe, O_CLOEXEC | O_NONBLOCK) < 0) return -1;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_term;
    sa.sa_flags = SA_RESTART;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGTERM, &sa, NULL) < 0 || sigaction(SIGINT, &sa, NULL) < 0) return -1;
    sigemptyset(&set);
    sigaddset(&set, SIGTERM);
    sigaddset(&set, SIGINT);
    sigprocmask(SIG_UNBLOCK, &set, NULL);
    r.ino = inotify_init1(IN_CLOEXEC | IN_NONBLOCK);
    if (r.ino < 0 || inotify_add_watch(r.ino, r.dir, IN_MOVED_TO | IN_CLOSE_WRITE) < 0) return -1;
    return 0;
}

static void level_changed(void) {
    char buf[4096] __attribute__((aligned(__alignof__(struct inotify_event))));
    int seen = 0;
    ssize_t n;
    while ((n = read(r.ino, buf, sizeof buf)) > 0) {
        for (char *p = buf; p < buf + n;) {
            struct inotify_event *ev = (struct inotify_event *)p;
            if (ev->len && !strcmp(ev->name, "volume")) seen = 1;
            p += sizeof *ev + ev->len;
        }
    }
    if (!seen) return;
    int level = read_level();
    if (level < 0 || level == r.level) return;
    r.level = level;
    apply_volume();
}

/* Stream while a PCM is there and something plays; the Bluetooth PCM closes IDLE_CLOSE_MS after playback stops. */
static void settle(void) {
    uint64_t now = uptime_ms();
    int want = r.npcm > 0 && r.active;
    if (want && !r.bt && !r.bt_failed) bt_open();
    if (r.npcm) apply_volume();
    if (want && r.bt) capture_start();
    if (!want && r.streaming) capture_stop(r.npcm ? "idle" : "pcm_gone");
    if (r.bt && !r.active) {
        if (!r.idle_since) r.idle_since = now;
        if (now - r.idle_since >= IDLE_CLOSE_MS) bt_close("idle");
    } else {
        r.idle_since = 0;
    }
    if (r.streaming && r.stats_ms && now >= r.next_stats) {
        r.next_stats = now + (uint64_t)r.stats_ms;
        stats("tick");
    }
}

static int relay(const char *plugin) {
    const char *capture = getenv("PPBT_AUDIO_CAPTURE");
    snd_pcm_uframes_t cap_buffer;
    int err;
    snd_lib_error_set_handler(alsa_message);
    r.level = -1;
    r.sent_byte = r.sent_soft = -1;
    r.dir = getenv("PPBT_AUDIO_RUN");
    r.pcm_name = getenv("PPBT_AUDIO_PCM");
    if (r.pcm_name && !*r.pcm_name) r.pcm_name = NULL;
    if (!r.dir || !*r.dir) r.dir = "/run/ppbt-audio";
    r.buffer_ms = env_int("PPBT_AUDIO_BUFFER_MS", 100, 20, 1000);
    r.target = (snd_pcm_uframes_t)RATE * (unsigned)env_int("PPBT_AUDIO_TARGET_MS", 40, 10, 1000) / 1000u;
    r.stats_ms = env_int("PPBT_AUDIO_STATS_MS", 0, 1000, 600000);
    r.echo_ms = env_int("PPBT_AUDIO_ECHO_MS", ECHO_MS, 100, 600000);
    if (!capture || !*capture) capture = "hw:CARD=Loopback,DEV=1,SUBDEV=0";
    if (!r.pcm_name && (err = load_conf(plugin)) < 0) {
        fprintf(stderr, "ppbt-audio: the plugin's configuration: %s\n", snd_strerror(err));
        return 1;
    }
    if ((err = snd_pcm_open(&r.cap, capture, SND_PCM_STREAM_CAPTURE, SND_PCM_NONBLOCK)) < 0 ||
        (err = set_params(r.cap, PERIOD_FRAMES, CAPTURE_BUFFER_FRAMES, 1, &cap_buffer)) < 0) {
        fprintf(stderr, "ppbt-audio: capture %s: %s\n", capture, snd_strerror(err));
        return 1;
    }
    if (watch_open() < 0) {
        fprintf(stderr, "ppbt-audio: %s: %s\n", r.dir, strerror(errno));
        return 1;
    }
    if ((err = ctl_open()) < 0) {
        fprintf(stderr, "ppbt-audio: the loopback's controls: %s\n", snd_strerror(err));
        return 1;
    }
    r.level = read_level();
    say("start buffer_ms=%d level=%d active=%d", r.buffer_ms, r.level, r.active);
    if (bus_open() < 0) return 1;
    for (;;) {
        struct pollfd fds[MAX_FDS];
        int n = 0, bus_fd = -1, ctl_n = 0, cap_n = 0, timeout = -1;
        settle();
        dbus_connection_flush(r.bus);
        if (!dbus_connection_get_unix_fd(r.bus, &bus_fd) || !dbus_connection_get_is_connected(r.bus)) {
            say("stop why=bus_lost");
            break;
        }
        fds[n++] = (struct pollfd){.fd = r.sig_pipe[0], .events = POLLIN};
        fds[n++] = (struct pollfd){.fd = bus_fd, .events = POLLIN};
        fds[n++] = (struct pollfd){.fd = r.ino, .events = POLLIN};
        if (r.ctl) {
            ctl_n = snd_ctl_poll_descriptors(r.ctl, fds + n, (unsigned)(MAX_FDS - n));
            n += ctl_n;
        }
        if (r.streaming) {
            cap_n = snd_pcm_poll_descriptors(r.cap, fds + n, (unsigned)(MAX_FDS - n));
            n += cap_n;
        }
        if (r.bt && !r.active) {
            uint64_t now = uptime_ms(), at = r.idle_since + IDLE_CLOSE_MS;
            timeout = at > now ? (int)(at - now) : 0;
        }
        if (r.streaming && r.stats_ms) {
            uint64_t now = uptime_ms();
            int t = r.next_stats > now ? (int)(r.next_stats - now) : 0;
            if (timeout < 0 || t < timeout) timeout = t;
        }
        if (dbus_connection_get_dispatch_status(r.bus) == DBUS_DISPATCH_DATA_REMAINS) timeout = 0;
        if (poll(fds, (nfds_t)n, timeout) < 0 && errno != EINTR) {
            say("stop why=poll_err_%d", errno);
            break;
        }
        if (fds[0].revents & POLLIN) {
            char c;
            if (read(r.sig_pipe[0], &c, 1) > 0) {
                say("stop why=signal");
                break;
            }
        }
        if (fds[1].revents & (POLLIN | POLLHUP | POLLERR)) dbus_connection_read_write(r.bus, 0);
        while (dbus_connection_dispatch(r.bus) == DBUS_DISPATCH_DATA_REMAINS) {}
        if (fds[2].revents & POLLIN) level_changed();
        if (ctl_n) {
            unsigned short rev = 0;
            snd_ctl_poll_descriptors_revents(r.ctl, fds + 3, (unsigned)ctl_n, &rev);
            if (rev & POLLIN) {
                snd_ctl_event_t *ev;
                snd_ctl_event_alloca(&ev);
                while (snd_ctl_read(r.ctl, ev) > 0) {}
                read_active();
                if (r.active) r.bt_failed = 0;  /* a new start of playback tries the Bluetooth PCM again */
            }
        }
        if (cap_n && r.streaming) {
            unsigned short rev = 0;
            snd_pcm_poll_descriptors_revents(r.cap, fds + 3 + ctl_n, (unsigned)cap_n, &rev);
            if (rev & (POLLIN | POLLERR)) capture_read();
        }
    }
    if (r.streaming) capture_stop("stop");
    else if (r.stats_ms) stats("stop");
    bt_close("stop");
    snd_pcm_close(r.cap);
    if (r.ctl) snd_ctl_close(r.ctl);
    if (r.conf) snd_config_delete(r.conf);
    dbus_connection_close(r.bus);
    return 0;
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    if (argc == 3 && !strcmp(argv[1], "relay")) return relay(argv[2]);
    fprintf(stderr, "usage: ppbt-audio relay PLUGIN\n");
    return 2;
}
