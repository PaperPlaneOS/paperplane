/* A stand-in for BlueALSA's ALSA PCM plugin (libasound_module_pcm_bluealsa.so), for the host tests only (never in an
 * image): an ioplug PCM of type "bluealsa" that takes any S16_LE stereo 44100 Hz stream, plays it at the rate of the
 * system clock, and logs its prepares, starts, drops and the frames written to FAKE_PCM_LOG. Like BlueALSA 5.0's
 * plugin (src/asound/bluealsa-pcm.c io_thread) its start makes an IO thread that blocks every signal and waits in
 * sigwait() (the plugin's paused state), so a signal pending for the whole process can be taken there; the stop
 * cancels and joins it. The device and profile settings are read and ignored. */
#define _GNU_SOURCE
#include <alsa/asoundlib.h>
#include <alsa/pcm_external.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

struct fake {
    snd_pcm_ioplug_t io;
    pthread_t thread;
    int started;
    snd_pcm_uframes_t hw;          /* frames played, at the last pointer call */
    snd_pcm_uframes_t appl;        /* frames written since the prepare */
    struct timespec t0;
    FILE *log;
};

static void note(struct fake *f, const char *fmt, ...) {
    va_list ap;
    if (!f->log) return;
    va_start(ap, fmt);
    vfprintf(f->log, fmt, ap);
    va_end(ap);
    fputc('\n', f->log);
    fflush(f->log);
}

static void *io_thread(void *arg) {
    sigset_t all;
    int sig;
    (void)arg;
    sigfillset(&all);
    pthread_sigmask(SIG_SETMASK, &all, NULL);
    for (;;) sigwait(&all, &sig);
    return NULL;
}

static int fake_start(snd_pcm_ioplug_t *io) {
    struct fake *f = io->private_data;
    clock_gettime(CLOCK_MONOTONIC, &f->t0);
    f->hw = 0;
    if (!f->started && pthread_create(&f->thread, NULL, io_thread, f) == 0) f->started = 1;
    note(f, "start queued=%lu", (unsigned long)f->appl);
    return 0;
}

static int fake_stop(snd_pcm_ioplug_t *io) {
    struct fake *f = io->private_data;
    if (f->started) {
        pthread_cancel(f->thread);
        pthread_join(f->thread, NULL);
        f->started = 0;
    }
    note(f, "drop written=%lu", (unsigned long)f->appl);
    return 0;
}

static snd_pcm_sframes_t fake_pointer(snd_pcm_ioplug_t *io) {
    struct fake *f = io->private_data;
    struct timespec now;
    if (f->started) {
        clock_gettime(CLOCK_MONOTONIC, &now);
        double s = (double)(now.tv_sec - f->t0.tv_sec) + (double)(now.tv_nsec - f->t0.tv_nsec) / 1e9;
        snd_pcm_uframes_t played = (snd_pcm_uframes_t)(s * io->rate);
        f->hw = played < f->appl ? played : f->appl;
    }
    return (snd_pcm_sframes_t)(f->hw % io->buffer_size);
}

static snd_pcm_sframes_t fake_transfer(snd_pcm_ioplug_t *io, const snd_pcm_channel_area_t *areas,
                                       snd_pcm_uframes_t offset, snd_pcm_uframes_t size) {
    struct fake *f = io->private_data;
    (void)areas;
    (void)offset;
    f->appl += size;
    return (snd_pcm_sframes_t)size;
}

static int fake_prepare(snd_pcm_ioplug_t *io) {
    struct fake *f = io->private_data;
    f->appl = f->hw = 0;
    note(f, "prepare");
    return 0;
}

static int fake_close(snd_pcm_ioplug_t *io) {
    struct fake *f = io->private_data;
    if (f->started) fake_stop(io);
    note(f, "close");
    if (f->log) fclose(f->log);
    free(f);
    return 0;
}

static const snd_pcm_ioplug_callback_t callbacks = {
    .start = fake_start,
    .stop = fake_stop,
    .pointer = fake_pointer,
    .transfer = fake_transfer,
    .prepare = fake_prepare,
    .close = fake_close,
};

SND_PCM_PLUGIN_DEFINE_FUNC(bluealsa) {
    snd_config_iterator_t i, next;
    struct fake *f;
    int err;
    (void)root;
    snd_config_for_each(i, next, conf) {
        snd_config_t *n = snd_config_iterator_entry(i);
        const char *id;
        if (snd_config_get_id(n, &id) < 0) continue;
        if (!strcmp(id, "comment") || !strcmp(id, "type") || !strcmp(id, "hint") || !strcmp(id, "device") ||
            !strcmp(id, "profile"))
            continue;
        return -EINVAL;
    }
    if (stream != SND_PCM_STREAM_PLAYBACK) return -EINVAL;
    if (!(f = calloc(1, sizeof *f))) return -ENOMEM;
    if (getenv("FAKE_PCM_LOG")) f->log = fopen(getenv("FAKE_PCM_LOG"), "a");
    f->io.version = SND_PCM_IOPLUG_VERSION;
    f->io.name = "fake bluealsa";
    f->io.mmap_rw = 0;
    f->io.poll_fd = -1;
    f->io.poll_events = POLLOUT;
    f->io.callback = &callbacks;
    f->io.private_data = f;
    if ((err = snd_pcm_ioplug_create(&f->io, name, stream, mode)) < 0) {
        free(f);
        return err;
    }
    unsigned access[] = {SND_PCM_ACCESS_RW_INTERLEAVED};
    unsigned format[] = {SND_PCM_FORMAT_S16_LE};
    snd_pcm_ioplug_set_param_list(&f->io, SND_PCM_IOPLUG_HW_ACCESS, 1, access);
    snd_pcm_ioplug_set_param_list(&f->io, SND_PCM_IOPLUG_HW_FORMAT, 1, format);
    snd_pcm_ioplug_set_param_minmax(&f->io, SND_PCM_IOPLUG_HW_CHANNELS, 2, 2);
    snd_pcm_ioplug_set_param_minmax(&f->io, SND_PCM_IOPLUG_HW_RATE, 44100, 44100);
    snd_pcm_ioplug_set_param_minmax(&f->io, SND_PCM_IOPLUG_HW_PERIOD_BYTES, 512, 65536);
    snd_pcm_ioplug_set_param_minmax(&f->io, SND_PCM_IOPLUG_HW_PERIODS, 2, 1024);
    note(f, "open");
    *pcmp = f->io.pcm;
    return 0;
}

SND_PCM_PLUGIN_SYMBOL(bluealsa);
