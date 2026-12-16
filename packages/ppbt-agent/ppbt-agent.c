/* ppbt-agent: PaperPlane's Bluetooth helper. One process while Bluetooth is on, started and stopped by
 * /lib/paperplane/ppbt. On the system bus (libdbus) it:
 *   - registers BlueZ's Agent1 (NoInputNoOutput) as the default agent: "just works" pairing is accepted only for the
 *     device ppbt asked to pair; PIN and passkey entry are refused;
 *   - writes BlueZ's devices for frontends as DIR/devices, with a per-run id (d1, d2, ...) and never an address;
 *   - takes commands, one per line, from DIR/agent.fifo (scan on [SECONDS] | scan off | pair ID | connect ID |
 *     disconnect ID | forget ID | quit) and reports them in DIR/scan_status, DIR/op_status and DIR/summary;
 *   - writes DIR/adapter (powered=0|1) for ppbt's start;
 *   - counts a pair or connect "ok" only once the device's HID input appears in sysfs, or for an audio device its
 *     A2DP stream (BlueZ's MediaTransport1), within INPUT_WAIT_MS;
 *   - runs "$PPBT_SELF __save" (the pairings on GAMES) after a pairing, a forget or a paired device's first
 *     connection of a run, and "$PPBT_SELF __audio" (BlueALSA's service, the loopback card and the relay) when an
 *     audio device is paired or forgotten, when a stream appears, and when BlueALSA's service ends while an audio
 *     device is paired (it is started again: at most SERVICE_RESTARTS times a run, and only after it ran
 *     SERVICE_MIN_UP_MS, so a service that fails at its start is not started again and again);
 *   - after a sleep or at a boot (PPBT_RECONNECT: resume or boot; PPBT_RECONNECT_HEX: the name of the audio device
 *     to bring back, else the only paired audio device), asks that device to connect once, as soon as the adapter
 *     is powered and BlueALSA's A2DP endpoint is registered; never while its link is up or another operation runs,
 *     and with no second try (headphones in their case do not answer the page).
 * Log lines go to LOG. No address is ever written; a name only for a paired device.
 *
 *   ppbt-agent DIR LOG        (environment: PPBT_SELF, DBUS_SYSTEM_BUS_ADDRESS, PPBT_RECONNECT, PPBT_RECONNECT_HEX) */
#define _GNU_SOURCE
#include <dbus/dbus.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define AGENT_PATH "/org/paperplane/ppbt/agent"
#define BLUEZ "org.bluez"
#define BLUEALSA "org.bluealsa"
#define MAX_DEV 64
#define MAX_LIST 32
#define NAME_MAX_BYTES 248
#define PATH_BYTES 128
#define PAIR_TIMEOUT_MS 60000
#define CONNECT_TIMEOUT_MS 30000
#define SHORT_TIMEOUT_MS 10000
/* After BlueZ's Connect: how long the controller's input may take to appear (hid-nintendo's comes some time after
 * the HID link). PPBT_INPUT_WAIT_MS overrides it (host tests). */
#define INPUT_WAIT_MS 10000
#define INPUT_POLL_MS 250
#define INPUT_RECHECK_MS 2000
#define OP_TOTAL_MS 100000
/* The longest an audio device's operation waits for BlueALSA's A2DP endpoint (a2dp_ready) before Pair or Connect: the
 * endpoint must be registered with BlueZ before the device sets up its stream ("Protocol not available" otherwise). */
#define SERVICE_WAIT_MS 5000
/* BlueALSA's service started again after it ended while an audio device is paired: at most this many times a run, and
 * only once it had run this long (PPBT_SERVICE_RESTARTS, PPBT_SERVICE_MIN_UP_MS override them: host tests). */
#define SERVICE_RESTARTS 3
#define SERVICE_MIN_UP_MS 10000
/* The adapter's UUIDs hold the A2DP source's (Audio Source) once a local A2DP source endpoint is registered: BlueZ
 * adds that SDP record with the first such endpoint and removes it with the last (BlueZ 5.82
 * profiles/audio/a2dp.c a2dp_add_sep, a2dp_remove_sep; src/adapter.c add_uuid_complete). */
#define A2DP_SOURCE_UUID "0000110a-0000-1000-8000-00805f9b34fb"
#define SCAN_DEFAULT_S 30
#define SCAN_MAX_S 120

struct dev {
    char path[PATH_BYTES];
    int id;
    int present;
    int have_name;
    char name[NAME_MAX_BYTES + 1];
    int have_class;
    uint32_t cls;
    int have_appearance;
    uint16_t appearance;
    char icon[40];
    int hid_le;              /* UUID 0x1812 (HID over GATT) among its UUIDs */
    int paired, trusted, connected, bonded;
    int have_rssi;
    int rssi;
    int saved_connect;       /* a save after its first connection this run */
    char addr[18];           /* BlueZ's Address: only compared with sysfs, never written anywhere */
    int input;               /* its input device is there (sysfs; input_of) */
    int audio;               /* its A2DP stream is there: BlueZ's MediaTransport1 object under its path */
    long long connected_ms;  /* when Connected last became 1 */
};

static struct dev devs[MAX_DEV];
static int ndev, next_id = 1;
static const char *dir, *logpath;
static DBusConnection *bus;
static char adapter[PATH_BYTES];
static int adapter_powered, adapter_discovering;
static int registered;
static volatile sig_atomic_t quit_flag;
static int fifo_fd = -1;
/* dirty_devices: rewrite within 0.3 s (RSSI and names during a scan); urgent: at once (paired, connected, gone). */
static int dirty_devices = 1, dirty_summary = 1, urgent_devices;
static long long last_devices_ms;

/* The scan: on until scan_end_ms. */
static int scan_on;
static long long scan_end_ms;
static char scan_word[16] = "idle";

/* One operation at a time: pair, connect, disconnect or forget. */
enum { OP_NONE, OP_PAIR, OP_CONNECT, OP_DISCONNECT, OP_FORGET };
static const char *op_names[] = {"none", "pair", "connect", "disconnect", "forget"};
static int op, last_op, op_step, op_tries, op_calls, op_dev = -1;
static long long op_deadline_ms, op_retry_ms;
static char op_state[16] = "idle", op_reason[32] = "", op_id[16] = "";
static DBusPendingCall *op_call;
static long long op_call_deadline_ms;
static int pairing_dev = -1;   /* the device the agent accepts "just works" for */
static long long op_input_deadline_ms;  /* step 4: the input must be there by then */
static long long op_step4_ms;           /* when step 4 began */
static int op_connects;                 /* Connect calls in this operation (one more if the link drops in step 4) */
static int input_wait_ms = INPUT_WAIT_MS;
static const char *sysfs = "/sys";
static long long next_input_ms;
static int service_up;                  /* org.bluealsa has an owner (BlueALSA's service runs) */
static long long service_up_ms;         /* when it last got one */
static int service_restarts, service_restarts_max = SERVICE_RESTARTS, service_min_up_ms = SERVICE_MIN_UP_MS;
static int a2dp_ready;                  /* BlueALSA's A2DP source endpoint is registered (the adapter's UUIDs) */
static long long op_service_until;      /* an audio device's operation waits for the endpoint until then */
static int op_once;                     /* this operation gets no second Connect (the reconnect) */
static char reconnect_src[8];           /* PPBT_RECONNECT: boot or resume; empty once done or with nothing to do */
static char reconnect_hex[NAME_MAX_BYTES * 2 + 1];  /* PPBT_RECONNECT_HEX: the audio device to bring back */

static long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_BOOTTIME, &ts);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void logf_(const char *fmt, ...) {
    char line[600];
    va_list ap;
    int n = snprintf(line, sizeof line, "%lld agent ", now_ms());
    va_start(ap, fmt);
    vsnprintf(line + n, sizeof line - (size_t)n - 1, fmt, ap);
    va_end(ap);
    strcat(line, "\n");
    int fd = open(logpath, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0644);
    if (fd >= 0) {
        ssize_t w = write(fd, line, strlen(line));
        (void)w;
        close(fd);
    }
}

/* A small file written whole: a reader sees the old or the new contents. */
static void put_file(const char *name, const char *text) {
    char path[512], tmp[540];
    snprintf(path, sizeof path, "%s/%s", dir, name);
    snprintf(tmp, sizeof tmp, "%s.tmp.%d", path, (int)getpid());
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    fputs(text, f);
    if (fclose(f) == 0) rename(tmp, path);
    else unlink(tmp);
}

static void read_first(const char *name, char *out, size_t len) {
    char path[512];
    out[0] = 0;
    snprintf(path, sizeof path, "%s/%s", dir, name);
    FILE *f = fopen(path, "r");
    if (!f) return;
    if (fgets(out, (int)len, f)) out[strcspn(out, "\n")] = 0;
    fclose(f);
}

/* Name bytes for a log line: printable ASCII only, everything else '?'. Only for paired devices. */
static void log_name(const struct dev *d, char *out, size_t len) {
    size_t i, j = 0;
    for (i = 0; d->name[i] && j + 1 < len; i++) {
        unsigned char c = (unsigned char)d->name[i];
        out[j++] = (c >= 0x20 && c < 0x7f && c != '"') ? (char)c : '?';
    }
    out[j] = 0;
}

/* ---------------------------------------------------------------- device kinds ---
 * By what the device says it is, never by its name. Numbers: Bluetooth Assigned Numbers (Bluetooth SIG,
 * assigned_numbers/core/class_of_device.yaml and appearance_values.yaml). Class of Device: the major device class
 * is bits 8-12 (1 computer, 2 phone, 4 audio/video, 5 peripheral); for a peripheral, bits 6-7 say keyboard (1),
 * pointing device (2) or both (3), bits 2-5 the rest (1 joystick, 2 gamepad). LE Appearance: category = bits 6-15
 * (0x001 phone, 0x002 computer, 0x005 display, 0x00A media player, 0x00F human interface device, 0x021 audio sink,
 * 0x022 audio source, 0x025 wearable audio device, 0x027 AV equipment, 0x028 display equipment, 0x029 hearing aid),
 * subcategory = bits 0-5 (HID: 0x01 keyboard, 0x02 mouse, 0x03 joystick, 0x04 gamepad, 0x09 touchpad). BlueZ's Icon
 * is made from those (BlueZ 5.82 src/dbus-common.c class_to_icon, gap_appearance_to_icon).
 *   "pad": a controller: peripheral with joystick or gamepad, icon input-gaming, appearance 0x03C3 or 0x03C4.
 *   "audio": headphones or a speaker over classic Bluetooth: major class audio/video (0x04), or an "audio-*" icon.
 *   "other": it clearly says it is something else: a computer, a phone, a keyboard, a pointing device or an LE audio
 *            device (with the nameless, the only devices a frontend hides).
 *   "unknown": anything else, or nothing said (most LE advertisers). */
static int other_appearance(uint16_t a) {
    unsigned cat = a >> 6, sub = a & 0x3f;
    if (cat == 0x00f) return sub == 0x01 || sub == 0x02 || sub == 0x09;
    return cat == 0x001 || cat == 0x002 || cat == 0x005 || cat == 0x00a || cat == 0x021 || cat == 0x022 ||
           cat == 0x025 || cat == 0x027 || cat == 0x028 || cat == 0x029;
}

static const char *kind_of(const struct dev *d) {
    uint32_t major = (d->cls >> 8) & 0x1f, minor = (d->cls >> 2) & 0x0f, kp = (d->cls >> 6) & 0x03;
    if (d->have_class && major == 0x05 && (minor == 1 || minor == 2)) return "pad";
    if (strcmp(d->icon, "input-gaming") == 0) return "pad";
    if (d->have_appearance && (d->appearance == 0x03c3 || d->appearance == 0x03c4)) return "pad";
    if (d->have_class && major == 0x04) return "audio";
    if (d->have_class && !strncmp(d->icon, "audio-", 6)) return "audio";
    if (d->have_class && (major == 0x01 || major == 0x02 || (major == 0x05 && kp != 0))) return "other";
    if (!strncmp(d->icon, "audio-", 6) || !strcmp(d->icon, "phone") || !strcmp(d->icon, "computer") ||
        !strcmp(d->icon, "input-keyboard") || !strcmp(d->icon, "input-mouse"))
        return "other";
    if (d->have_appearance && other_appearance(d->appearance)) return "other";
    return "unknown";
}

static const char *bearer_of(const struct dev *d) {
    return d->have_class ? "classic" : "le";
}

static int id_for_path(const char *path) {
    int i;
    for (i = 0; i < ndev; i++)
        if (strcmp(devs[i].path, path) == 0) return i;
    return -1;
}

static int dev_for(const char *path, int create) {
    int i = id_for_path(path);
    if (i >= 0 || !create) return i;
    if (ndev >= MAX_DEV) {
        /* Reuse the slot of a device gone and never paired. */
        for (i = 0; i < ndev; i++)
            if (!devs[i].present && !devs[i].paired && i != op_dev && i != pairing_dev) break;
        if (i == ndev) return -1;
    } else {
        i = ndev++;
    }
    memset(&devs[i], 0, sizeof devs[i]);
    snprintf(devs[i].path, sizeof devs[i].path, "%s", path);
    devs[i].id = next_id++;
    return i;
}

static int dev_by_id(const char *id) {
    int i;
    if (id[0] != 'd') return -1;
    char *end;
    long n = strtol(id + 1, &end, 10);
    if (*end || n <= 0) return -1;
    for (i = 0; i < ndev; i++)
        if (devs[i].id == n && devs[i].present) return i;
    return -1;
}

static int is_device_path(const char *path) {
    return adapter[0] && strncmp(path, adapter, strlen(adapter)) == 0 && strncmp(path + strlen(adapter), "/dev_", 5) == 0;
}

/* -------------------------------------------------------------- files for frontends --- */
static int listed(const struct dev *d) { return d->present && (d->paired || d->have_name); }

static int is_audio(const struct dev *d) { return strcmp(kind_of(d), "audio") == 0; }

static int rank(const struct dev *d) {
    if (d->paired) return 0;
    return strcmp(kind_of(d), "pad") == 0 ? 1 : is_audio(d) ? 2 : 3;
}

static int cmp_dev(const void *a, const void *b) {
    const struct dev *x = &devs[*(const int *)a], *y = &devs[*(const int *)b];
    if (rank(x) != rank(y)) return rank(x) - rank(y);
    if (rank(x) == 0) return x->id - y->id;
    int rx = x->have_rssi ? x->rssi : -200, ry = y->have_rssi ? y->rssi : -200;
    if (rx != ry) return ry - rx;
    return x->id - y->id;
}

static void hex(const char *s, char *out) {
    static const char digits[] = "0123456789abcdef";
    for (; *s; s++) {
        *out++ = digits[((unsigned char)*s) >> 4];
        *out++ = digits[((unsigned char)*s) & 15];
    }
    *out = 0;
}

static void write_devices(void) {
    int order[MAX_DEV], n = 0, i;
    static char buf[MAX_LIST * (NAME_MAX_BYTES * 2 + 120)];
    char line[NAME_MAX_BYTES * 2 + 120], rssi[16], hx[NAME_MAX_BYTES * 2 + 1];
    for (i = 0; i < ndev; i++)
        if (listed(&devs[i])) order[n++] = i;
    qsort(order, (size_t)n, sizeof order[0], cmp_dev);
    if (n > MAX_LIST) n = MAX_LIST;
    buf[0] = 0;
    for (i = 0; i < n; i++) {
        const struct dev *d = &devs[order[i]];
        rssi[0] = 0;
        if (d->have_rssi) snprintf(rssi, sizeof rssi, "%d", d->rssi);
        hex(d->have_name ? d->name : "", hx);
        snprintf(line, sizeof line, "id=d%d kind=%s paired=%d connected=%d input=%d audio=%d bearer=%s rssi=%s name_hex=%s\n",
                 d->id, kind_of(d), d->paired, d->connected, d->input, d->audio, bearer_of(d), rssi, hx);
        strcat(buf, line);
    }
    put_file("devices", buf);
    last_devices_ms = now_ms();
    dirty_devices = urgent_devices = 0;
    dirty_summary = 1;
}

/* Devices a frontend can offer for pairing: listed, not paired. */
static int count_found(void) {
    int i, n = 0;
    for (i = 0; i < ndev; i++)
        if (listed(&devs[i]) && !devs[i].paired) n++;
    return n;
}

static void write_status_files(void) {
    char line[160];
    snprintf(line, sizeof line, "scan=%s found=%d\n", scan_word, count_found());
    put_file("scan_status", line);
    snprintf(line, sizeof line, "op=%s id=%s state=%s reason=%s\n", op_names[op == OP_NONE ? last_op : op], op_id,
             op_state, op_reason);
    put_file("op_status", line);
}

/* The frontends' summary (run/ppbt/summary): the same keys and rule as ppbt's write_summary, under the same
 * mkdir lock (summary.lock, broken after about 0.2 s). audio_card: DIR/audio_card, which ppbt writes once the
 * loopback card and the relay are there. */
static void write_summary(void) {
    char lock[512], state[32], card[16], text[1100], hx[NAME_MAX_BYTES * 2 + 1];
    int i, n = 0, paired = 0, connected = 0, inputs = 0, audios = 0, first = -1, first_audio = -1, tries = 0;
    snprintf(lock, sizeof lock, "%s/summary.lock", dir);
    while (mkdir(lock, 0755) != 0) {
        if (++tries >= 10) {
            rmdir(lock);
            mkdir(lock, 0755);
            break;
        }
        usleep(20000);
    }
    read_first("state", state, sizeof state);
    if (!state[0]) snprintf(state, sizeof state, "off");
    read_first("audio_card", card, sizeof card);
    for (i = 0; i < ndev; i++) {
        const struct dev *d = &devs[i];
        if (!d->present) continue;
        if (d->paired) paired++;
        if (d->paired && d->connected) connected++;
        /* The name a frontend shows as connected: a controller whose input is there (a kind=pad one first). */
        if (d->paired && d->connected && d->input) {
            inputs++;
            if (first < 0 || (strcmp(kind_of(d), "pad") == 0 && strcmp(kind_of(&devs[first]), "pad") != 0)) first = i;
        }
        /* An audio device whose stream is there: connected too; named when no input device is. */
        if (d->paired && d->audio) {
            audios++;
            if (first_audio < 0) first_audio = i;
        }
    }
    if (first < 0) first = first_audio;
    n = count_found();
    hex(first >= 0 && devs[first].have_name ? devs[first].name : "", hx);
    snprintf(text, sizeof text,
             "gen=%lld\nbt=%s\nscan=%s\nfound=%d\nop=%s\nop_id=%s\nop_state=%s\nop_reason=%s\npaired=%d\nconnected=%d\n"
             "input=%d\nconnected_name_hex=%s\naudio=%d\naudio_card=%s\n",
             now_ms(), state, scan_word, n, op_names[op == OP_NONE ? last_op : op], op_id, op_state, op_reason, paired,
             connected, inputs, hx, audios, card);
    put_file("summary", text);
    rmdir(lock);
    dirty_summary = 0;
}

/* ------------------------------------------------------------------ helpers to ppbt --- */
static void run_self_arg(const char *word, const char *arg) {
    const char *self = getenv("PPBT_SELF");
    if (!self || !*self) return;
    pid_t pid = fork();
    if (pid == 0) {
        setsid();
        int fd = open("/dev/null", O_RDWR);
        if (fd >= 0) {
            dup2(fd, 0);
            dup2(fd, 1);
            dup2(fd, 2);
        }
        execl(self, self, word, arg, (char *)NULL);
        _exit(127);
    }
    if (pid > 0) logf_("run %s%s%s pid=%d", word, arg ? " " : "", arg ? arg : "", (int)pid);
}

static void run_self(const char *word) { run_self_arg(word, NULL); }

/* ---------------------------------------------------------------- property parsing --- */
static void parse_uuids(DBusMessageIter *arr, struct dev *d) {
    DBusMessageIter it;
    d->hid_le = 0;
    if (dbus_message_iter_get_arg_type(arr) != DBUS_TYPE_ARRAY) return;
    dbus_message_iter_recurse(arr, &it);
    while (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_STRING) {
        const char *u;
        dbus_message_iter_get_basic(&it, &u);
        if (strncasecmp(u, "00001812-", 9) == 0) d->hid_le = 1;
        dbus_message_iter_next(&it);
    }
}

static void audio_started(const struct dev *d);

static void device_prop(struct dev *d, const char *key, DBusMessageIter *var) {
    int t = dbus_message_iter_get_arg_type(var);
    const char *s;
    dbus_bool_t b;
    if (strcmp(key, "Address") == 0 && t == DBUS_TYPE_STRING) {
        dbus_message_iter_get_basic(var, &s);
        snprintf(d->addr, sizeof d->addr, "%s", s);
    } else if (strcmp(key, "Name") == 0 && t == DBUS_TYPE_STRING) {
        dbus_message_iter_get_basic(var, &s);
        snprintf(d->name, sizeof d->name, "%s", s);
        d->have_name = d->name[0] != 0;
        dirty_devices = 1;
    } else if (strcmp(key, "Class") == 0 && t == DBUS_TYPE_UINT32) {
        dbus_message_iter_get_basic(var, &d->cls);
        d->have_class = 1;
        dirty_devices = 1;
    } else if (strcmp(key, "Appearance") == 0 && t == DBUS_TYPE_UINT16) {
        dbus_message_iter_get_basic(var, &d->appearance);
        d->have_appearance = 1;
        dirty_devices = 1;
    } else if (strcmp(key, "Icon") == 0 && t == DBUS_TYPE_STRING) {
        dbus_message_iter_get_basic(var, &s);
        snprintf(d->icon, sizeof d->icon, "%s", s);
        dirty_devices = 1;
    } else if (strcmp(key, "RSSI") == 0 && t == DBUS_TYPE_INT16) {
        int16_t v;
        dbus_message_iter_get_basic(var, &v);
        d->rssi = v;
        d->have_rssi = 1;
        dirty_devices = 1;
    } else if (strcmp(key, "UUIDs") == 0) {
        parse_uuids(var, d);
    } else if (t == DBUS_TYPE_BOOLEAN &&
               (!strcmp(key, "Paired") || !strcmp(key, "Trusted") || !strcmp(key, "Connected") || !strcmp(key, "Bonded"))) {
        dbus_message_iter_get_basic(var, &b);
        int *field = !strcmp(key, "Paired") ? &d->paired : !strcmp(key, "Trusted") ? &d->trusted
                     : !strcmp(key, "Connected") ? &d->connected : &d->bonded;
        int old = *field;
        *field = b ? 1 : 0;
        if (old != *field) {
            dirty_devices = urgent_devices = 1;
            if (field == &d->connected) {
                d->input = 0;               /* looked for again (input_tick) while connected */
                d->connected_ms = now_ms();
                next_input_ms = 0;
            }
            if (field == &d->paired && d->paired && d->audio) audio_started(d);
            if (field == &d->connected && d->paired) {
                char nm[80];
                log_name(d, nm, sizeof nm);
                logf_("%s id=d%d kind=%s bearer=%s name=\"%s\"", *field ? "connected" : "disconnected", d->id, kind_of(d),
                      bearer_of(d), nm);
                if (*field && !d->saved_connect) {
                    /* BlueZ writes what it learnt at the first connection (services, the LE cache) to its files. */
                    d->saved_connect = 1;
                    run_self("__save");
                }
            }
        }
    }
}

/* The adapter's UUIDs (as): whether BlueALSA's A2DP source endpoint is registered. */
static void adapter_uuids(DBusMessageIter *var) {
    DBusMessageIter it;
    int ready = 0;
    if (dbus_message_iter_get_arg_type(var) != DBUS_TYPE_ARRAY) return;
    dbus_message_iter_recurse(var, &it);
    while (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_STRING) {
        const char *u;
        dbus_message_iter_get_basic(&it, &u);
        if (!strcasecmp(u, A2DP_SOURCE_UUID)) ready = 1;
        dbus_message_iter_next(&it);
    }
    if (ready != a2dp_ready) logf_("endpoint %s", ready ? "ready" : "gone");
    a2dp_ready = ready;
}

/* a{sv} */
static void parse_props(DBusMessageIter *arr, struct dev *d, int is_adapter) {
    DBusMessageIter it, entry, var;
    if (dbus_message_iter_get_arg_type(arr) != DBUS_TYPE_ARRAY) return;
    dbus_message_iter_recurse(arr, &it);
    while (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_DICT_ENTRY) {
        const char *key;
        dbus_message_iter_recurse(&it, &entry);
        dbus_message_iter_get_basic(&entry, &key);
        dbus_message_iter_next(&entry);
        dbus_message_iter_recurse(&entry, &var);
        if (is_adapter) {
            dbus_bool_t b;
            if (!strcmp(key, "UUIDs")) {
                adapter_uuids(&var);
            } else if (dbus_message_iter_get_arg_type(&var) == DBUS_TYPE_BOOLEAN) {
                dbus_message_iter_get_basic(&var, &b);
                if (!strcmp(key, "Powered")) {
                    if (adapter_powered != (int)b) {
                        logf_("adapter powered=%d", b ? 1 : 0);
                        put_file("adapter", b ? "powered=1\n" : "powered=0\n");
                    }
                    adapter_powered = b;
                } else if (!strcmp(key, "Discovering")) {
                    adapter_discovering = b;
                }
            }
        } else if (d) {
            device_prop(d, key, &var);
        }
        dbus_message_iter_next(&it);
    }
}

/* The device a MediaTransport1 belongs to: BlueZ makes its path under the device's (.../dev_XX/sepN/fdM). */
static int dev_of_transport(const char *path) {
    int i;
    for (i = 0; i < ndev; i++) {
        size_t n = strlen(devs[i].path);
        if (devs[i].present && n && !strncmp(path, devs[i].path, n) && path[n] == '/') return i;
    }
    return -1;
}

static void audio_started(const struct dev *d) {
    char hx[NAME_MAX_BYTES * 2 + 2];
    hex(d->have_name ? d->name : "", hx);
    strcat(hx, "\n");
    put_file("last_audio", hx);
    run_self("__audio");
}

/* A device's A2DP stream came (up 1) or went. Its first stream of a run starts the loopback card and the relay
 * (ppbt __audio); a paired device's name is kept in DIR/last_audio, for the reconnect after a sleep. */
static void audio_changed(int i, int up) {
    struct dev *d = &devs[i];
    if (d->audio == up) return;
    d->audio = up;
    dirty_devices = urgent_devices = 1;
    logf_("audio %s id=d%d ms=%lld", d->audio ? "there" : "gone", d->id, now_ms() - d->connected_ms);
    if (d->audio && d->paired) audio_started(d);
}

/* o, a{sa{sv}} */
static void object_added(const char *path, DBusMessageIter *ifaces) {
    DBusMessageIter it, entry;
    if (dbus_message_iter_get_arg_type(ifaces) != DBUS_TYPE_ARRAY) return;
    dbus_message_iter_recurse(ifaces, &it);
    while (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_DICT_ENTRY) {
        const char *iface;
        dbus_message_iter_recurse(&it, &entry);
        dbus_message_iter_get_basic(&entry, &iface);
        dbus_message_iter_next(&entry);
        if (!strcmp(iface, "org.bluez.Adapter1")) {
            if (!adapter[0] || strcmp(adapter, path) != 0) {
                snprintf(adapter, sizeof adapter, "%s", path);
                logf_("adapter found");
            }
            parse_props(&entry, NULL, 1);
        } else if (!strcmp(iface, "org.bluez.Device1") && is_device_path(path)) {
            int i = dev_for(path, 1);
            if (i >= 0) {
                devs[i].present = 1;
                parse_props(&entry, &devs[i], 0);
                dirty_devices = 1;
            }
        } else if (!strcmp(iface, "org.bluez.MediaTransport1")) {
            int i = dev_of_transport(path);
            if (i >= 0) audio_changed(i, 1);
        }
        dbus_message_iter_next(&it);
    }
}

static void object_removed(const char *path, DBusMessageIter *list) {
    DBusMessageIter it;
    if (dbus_message_iter_get_arg_type(list) != DBUS_TYPE_ARRAY) return;
    dbus_message_iter_recurse(list, &it);
    while (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_STRING) {
        const char *iface;
        dbus_message_iter_get_basic(&it, &iface);
        if (!strcmp(iface, "org.bluez.Device1")) {
            int i = id_for_path(path);
            if (i >= 0) {
                devs[i].present = 0;
                devs[i].connected = devs[i].input = devs[i].audio = 0;
                dirty_devices = urgent_devices = 1;
            }
        } else if (!strcmp(iface, "org.bluez.MediaTransport1")) {
            int i = dev_of_transport(path);
            if (i >= 0) audio_changed(i, 0);
        } else if (!strcmp(iface, "org.bluez.Adapter1") && !strcmp(path, adapter)) {
            int i;
            logf_("adapter gone");
            put_file("adapter", "powered=0\n");
            adapter_powered = adapter_discovering = a2dp_ready = 0;
            for (i = 0; i < ndev; i++) devs[i].present = devs[i].connected = devs[i].input = devs[i].audio = 0;
            dirty_devices = 1;
        }
        dbus_message_iter_next(&it);
    }
}

/* ------------------------------------------------------------------ calls to BlueZ --- */
static DBusMessage *bluez_call(const char *path, const char *iface, const char *method) {
    return dbus_message_new_method_call(BLUEZ, path, iface, method);
}

static void send_noreply(DBusMessage *m) {
    if (!m) return;
    dbus_message_set_no_reply(m, TRUE);
    dbus_connection_send(bus, m, NULL);
    dbus_message_unref(m);
}

static void get_objects_reply(DBusPendingCall *pc, void *data) {
    (void)data;
    DBusMessage *r = dbus_pending_call_steal_reply(pc);
    DBusMessageIter it, arr, entry;
    if (r && dbus_message_get_type(r) == DBUS_MESSAGE_TYPE_METHOD_RETURN && dbus_message_iter_init(r, &it) &&
        dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_ARRAY) {
        int pass;
        /* The adapter first (devices are known by their adapter's path), then the devices, then their streams. */
        for (pass = 0; pass < 3; pass++) {
            dbus_message_iter_init(r, &it);
            dbus_message_iter_recurse(&it, &arr);
            while (dbus_message_iter_get_arg_type(&arr) == DBUS_TYPE_DICT_ENTRY) {
                const char *path;
                dbus_message_iter_recurse(&arr, &entry);
                dbus_message_iter_get_basic(&entry, &path);
                dbus_message_iter_next(&entry);
                int is_adapter = strncmp(path, "/org/bluez/hci", 14) == 0 && !strstr(path + 14, "/");
                int is_transport = !is_adapter && strstr(path, "/sep") != NULL;
                if (pass == (is_adapter ? 0 : is_transport ? 2 : 1)) object_added(path, &entry);
                dbus_message_iter_next(&arr);
            }
        }
        dirty_devices = 1;
    }
    if (r) dbus_message_unref(r);
    dbus_pending_call_unref(pc);
}

static void register_reply(DBusPendingCall *pc, void *data) {
    const char *step = data;
    DBusMessage *r = dbus_pending_call_steal_reply(pc);
    if (r && dbus_message_get_type(r) == DBUS_MESSAGE_TYPE_ERROR) {
        logf_("%s error=%s", step, dbus_message_get_error_name(r));
        if (!strcmp(step, "register")) registered = 0;
    } else if (r) {
        logf_("%s ok", step);
    }
    if (r) dbus_message_unref(r);
    dbus_pending_call_unref(pc);
}

static void call_async(DBusMessage *m, DBusPendingCallNotifyFunction fn, void *data, int timeout) {
    DBusPendingCall *pc = NULL;
    if (!m) return;
    if (dbus_connection_send_with_reply(bus, m, &pc, timeout) && pc) dbus_pending_call_set_notify(pc, fn, data, NULL);
    dbus_message_unref(m);
}

static void bluez_appeared(void) {
    const char *p = AGENT_PATH, *cap = "NoInputNoOutput";
    DBusMessage *m = bluez_call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent");
    dbus_message_append_args(m, DBUS_TYPE_OBJECT_PATH, &p, DBUS_TYPE_STRING, &cap, DBUS_TYPE_INVALID);
    call_async(m, register_reply, "register", SHORT_TIMEOUT_MS);
    m = bluez_call("/org/bluez", "org.bluez.AgentManager1", "RequestDefaultAgent");
    dbus_message_append_args(m, DBUS_TYPE_OBJECT_PATH, &p, DBUS_TYPE_INVALID);
    call_async(m, register_reply, "default_agent", SHORT_TIMEOUT_MS);
    registered = 1;
    call_async(dbus_message_new_method_call(BLUEZ, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"),
               get_objects_reply, NULL, SHORT_TIMEOUT_MS);
}

static void set_discovery(int on) {
    if (!adapter[0]) return;
    if (on) {
        DBusMessageIter it, dict, entry, var;
        const char *k = "Transport", *v = "auto", *k2 = "DuplicateData";
        dbus_bool_t f = FALSE;
        DBusMessage *m = bluez_call(adapter, "org.bluez.Adapter1", "SetDiscoveryFilter");
        dbus_message_iter_init_append(m, &it);
        dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &dict);
        dbus_message_iter_open_container(&dict, DBUS_TYPE_DICT_ENTRY, NULL, &entry);
        dbus_message_iter_append_basic(&entry, DBUS_TYPE_STRING, &k);
        dbus_message_iter_open_container(&entry, DBUS_TYPE_VARIANT, "s", &var);
        dbus_message_iter_append_basic(&var, DBUS_TYPE_STRING, &v);
        dbus_message_iter_close_container(&entry, &var);
        dbus_message_iter_close_container(&dict, &entry);
        dbus_message_iter_open_container(&dict, DBUS_TYPE_DICT_ENTRY, NULL, &entry);
        dbus_message_iter_append_basic(&entry, DBUS_TYPE_STRING, &k2);
        dbus_message_iter_open_container(&entry, DBUS_TYPE_VARIANT, "b", &var);
        dbus_message_iter_append_basic(&var, DBUS_TYPE_BOOLEAN, &f);
        dbus_message_iter_close_container(&entry, &var);
        dbus_message_iter_close_container(&dict, &entry);
        dbus_message_iter_close_container(&it, &dict);
        call_async(m, register_reply, "discovery_filter", SHORT_TIMEOUT_MS);
        call_async(bluez_call(adapter, "org.bluez.Adapter1", "StartDiscovery"), register_reply, "discovery_start",
                   SHORT_TIMEOUT_MS);
    } else {
        call_async(bluez_call(adapter, "org.bluez.Adapter1", "StopDiscovery"), register_reply, "discovery_stop",
                   SHORT_TIMEOUT_MS);
    }
}

static void scan_stop(const char *why) {
    if (!scan_on) return;
    scan_on = 0;
    set_discovery(0);
    snprintf(scan_word, sizeof scan_word, "done");
    logf_("scan done found=%d why=%s", count_found(), why);
    write_status_files();
    dirty_summary = 1;
}

static void scan_start(int seconds) {
    if (!adapter[0] || !adapter_powered) {
        snprintf(scan_word, sizeof scan_word, "failed");
        logf_("scan failed why=%s", adapter[0] ? "not_powered" : "no_adapter");
        write_status_files();
        dirty_summary = 1;
        return;
    }
    if (seconds <= 0) seconds = SCAN_DEFAULT_S;
    if (seconds > SCAN_MAX_S) seconds = SCAN_MAX_S;
    if (!scan_on) set_discovery(1);
    scan_on = 1;
    scan_end_ms = now_ms() + seconds * 1000LL;
    snprintf(scan_word, sizeof scan_word, "running");
    logf_("scan start s=%d", seconds);
    write_status_files();
    dirty_summary = 1;
}

/* ---------------------------------------------------------------- the input in sysfs ---
 * A controller's input is there when a HID device of it has an input device with an event node. The HID device is
 * known by its HID_UNIQ (its uevent file), which is the remote device's address: the kernel's HIDP sets it so
 * (Linux 7.2 net/bluetooth/hidp/core.c hidp_setup_hid: uniq = "%pMR" of the L2CAP link's dst; drivers/hid/hid-core.c
 * hid_uevent: HID_UNIQ=) and so does BlueZ for its uhid devices (BlueZ 5.82 src/shared/uhid.c bt_uhid_create: uniq =
 * dst, lowercase; profiles/input/hog-lib.c passes the link's dst for LE). hid-nintendo's own input devices are
 * children of that HID device (Linux 7.2 drivers/hid/hid-nintendo.c: devm_input_allocate_device(&hdev->dev)); their
 * own uniq is the MAC the controller reports, which need not be its Bluetooth address, so it is not used. Example:
 * ".../hci0:2/0005:057E:2009.0001/input/input5" for the Pro Controller. */
static int read_small(const char *path, char *buf, size_t len) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    ssize_t n = read(fd, buf, len - 1);
    close(fd);
    if (n < 0) return -1;
    buf[n] = 0;
    return (int)n;
}

static int has_event_node(const char *hid) {
    char path[700];
    DIR *ins, *in;
    struct dirent *e, *f;
    int found = 0;
    if (snprintf(path, sizeof path, "%s/input", hid) >= (int)sizeof path || !(ins = opendir(path))) return 0;
    while (!found && (e = readdir(ins))) {
        if (strncmp(e->d_name, "input", 5) != 0) continue;
        if (snprintf(path, sizeof path, "%s/input/%s", hid, e->d_name) >= (int)sizeof path || !(in = opendir(path))) continue;
        while ((f = readdir(in)))
            if (!strncmp(f->d_name, "event", 5) && f->d_name[5] >= '0' && f->d_name[5] <= '9') { found = 1; break; }
        closedir(in);
    }
    closedir(ins);
    return found;
}

static int input_of(const struct dev *d) {
    char base[300], path[700], buf[2048];
    DIR *dh;
    struct dirent *e;
    int found = 0;
    if (!d->addr[0]) return 0;
    if (snprintf(base, sizeof base, "%s/bus/hid/devices", sysfs) >= (int)sizeof base || !(dh = opendir(base))) return 0;
    while (!found && (e = readdir(dh))) {
        if (e->d_name[0] == '.') continue;
        if (snprintf(path, sizeof path, "%s/%s/uevent", base, e->d_name) >= (int)sizeof path ||
            read_small(path, buf, sizeof buf) <= 0)
            continue;
        char *u = strstr(buf, "HID_UNIQ=");
        if (!u || (u != buf && u[-1] != '\n')) continue;
        u += 9;
        u[strcspn(u, "\n")] = 0;
        if (strcasecmp(u, d->addr) != 0) continue;
        if (snprintf(path, sizeof path, "%s/%s", base, e->d_name) < (int)sizeof path) found = has_event_node(path);
    }
    closedir(dh);
    return found;
}

static void op_input_ready(void);

/* Every INPUT_POLL_MS while a connected paired device has no input yet (and while a pair or connect waits), every
 * INPUT_RECHECK_MS otherwise while one is connected; nothing while none is. */
static void input_tick(long long t) {
    int i, waiting = 0, any = 0;
    if (t < next_input_ms) return;
    for (i = 0; i < ndev; i++) {
        struct dev *d = &devs[i];
        if (!d->present || !d->connected || (!d->paired && i != op_dev)) continue;
        if (is_audio(d) && i != op_dev) continue;  /* headphones have no input device to wait for */
        any = 1;
        int now = input_of(d);
        if (now != d->input) {
            d->input = now;
            dirty_devices = urgent_devices = 1;
            logf_("input %s id=d%d ms=%lld", now ? "there" : "gone", d->id, t - d->connected_ms);
        }
        if (!now) waiting = 1;
    }
    next_input_ms = t + (waiting ? INPUT_POLL_MS : any ? INPUT_RECHECK_MS : INPUT_POLL_MS);
    op_input_ready();
}

/* ---------------------------------------------------------------------- operations --- */
static void op_finish(const char *state, const char *reason) {
    char nm[80] = "";
    struct dev *d = op_dev >= 0 ? &devs[op_dev] : NULL;
    snprintf(op_state, sizeof op_state, "%s", state);
    snprintf(op_reason, sizeof op_reason, "%s", reason ? reason : "");
    if (d && d->paired) log_name(d, nm, sizeof nm);
    logf_("%s %s id=%s calls=%d%s%s%s%s%s", op_names[op], state, op_id, op_calls, reason && *reason ? " reason=" : "",
          reason ? reason : "", d && d->paired ? " name=\"" : "", nm, d && d->paired ? "\"" : "");
    if (op == OP_PAIR && d && !d->paired && d->present) {
        /* A failed pairing leaves no trust behind (the trust was only to keep BlueZ from dropping the device). */
        DBusMessageIter it, var;
        const char *iface = "org.bluez.Device1", *key = "Trusted";
        dbus_bool_t f = FALSE;
        DBusMessage *m = dbus_message_new_method_call(BLUEZ, d->path, "org.freedesktop.DBus.Properties", "Set");
        dbus_message_iter_init_append(m, &it);
        dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
        dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &key);
        dbus_message_iter_open_container(&it, DBUS_TYPE_VARIANT, "b", &var);
        dbus_message_iter_append_basic(&var, DBUS_TYPE_BOOLEAN, &f);
        dbus_message_iter_close_container(&it, &var);
        send_noreply(m);
    }
    if ((op == OP_PAIR && d && d->paired) || (op == OP_FORGET && !strcmp(state, "ok"))) run_self("__save");
    /* A forgotten audio device, or a failed pairing of one: BlueALSA's service stops when no audio device is paired. */
    if (d && is_audio(d) && ((op == OP_FORGET && !strcmp(state, "ok")) || (op == OP_PAIR && !d->paired))) run_self("__audio");
    last_op = op;
    op = OP_NONE;
    op_dev = -1;
    pairing_dev = -1;
    op_retry_ms = 0;
    op_input_deadline_ms = 0;
    op_service_until = 0;
    op_once = 0;
    if (op_call) {
        dbus_pending_call_cancel(op_call);
        dbus_pending_call_unref(op_call);
        op_call = NULL;
    }
    write_status_files();
    dirty_summary = 1;
}

/* BlueZ's error names to the contract's reasons. */
static const char *reason_of(const char *err) {
    if (!err) return "failed";
    if (strstr(err, "NoReply") || strstr(err, "Timeout") || strstr(err, "TimedOut")) return "timeout";
    if (strstr(err, "AuthenticationRejected") || strstr(err, "AuthenticationFailed") || strstr(err, "AuthenticationCanceled"))
        return "auth_failed";
    if (strstr(err, "ConnectionAttemptFailed") || strstr(err, "PageTimeout")) return "no_answer";
    if (strstr(err, "DoesNotExist") || strstr(err, "UnknownObject")) return "not_found";
    if (strstr(err, "NotReady")) return "bt_off";
    if (strstr(err, "InProgress")) return "busy";
    if (strstr(err, "Rejected")) return "refused";
    return "failed";
}

static int retryable(const char *reason) {
    return !strcmp(reason, "timeout") || !strcmp(reason, "no_answer") || !strcmp(reason, "failed") || !strcmp(reason, "busy");
}

static void op_next(void);

static void op_reply(DBusPendingCall *pc, void *data) {
    (void)data;
    DBusMessage *r = dbus_pending_call_steal_reply(pc);
    const char *err = NULL;
    if (pc == op_call) {
        dbus_pending_call_unref(op_call);
        op_call = NULL;
    }
    if (op == OP_NONE) {
        if (r) dbus_message_unref(r);
        return;
    }
    if (r && dbus_message_get_type(r) == DBUS_MESSAGE_TYPE_ERROR) err = dbus_message_get_error_name(r);
    if (!r) err = "NoReply";
    if (err) logf_("%s step=%d error=%s", op_names[op], op_step, err);
    if (err && !(op == OP_PAIR && op_step == 2 && strstr(err, "AlreadyExists")) &&
        !(op_step == 3 && strstr(err, "AlreadyConnected")) && !(op == OP_DISCONNECT && strstr(err, "NotConnected"))) {
        const char *why = reason_of(err);
        if (op == OP_PAIR && op_step == 1) {
            op_step = 2;     /* Trust failed: pair anyway */
        } else if ((op == OP_PAIR || op == OP_CONNECT) && retryable(why) && op_tries < 2 && !op_once &&
                   now_ms() + 5000 < op_deadline_ms) {
            op_retry_ms = now_ms() + 1000;      /* the same step again in 1 s */
            if (r) dbus_message_unref(r);
            return;
        } else {
            if (op == OP_PAIR && op_step == 3) why = "no_connect";
            op_finish("failed", why);
            if (r) dbus_message_unref(r);
            return;
        }
    } else {
        op_step++;
        op_tries = 0;
    }
    if (r) dbus_message_unref(r);
    op_next();
}

static void op_send(DBusMessage *m, int timeout) {
    DBusPendingCall *pc = NULL;
    op_tries++;
    op_calls++;
    if (m && dbus_connection_send_with_reply(bus, m, &pc, timeout) && pc) {
        op_call = pc;
        op_call_deadline_ms = now_ms() + timeout + 2000;
        dbus_pending_call_set_notify(pc, op_reply, NULL, NULL);
    } else {
        op_finish("failed", "failed");
    }
    if (m) dbus_message_unref(m);
}

/* Pair: 0 stop the scan, 1 trust (keeps BlueZ from dropping a found device), 2 Pair, 3 Connect, 4 wait for the input.
 * Connect: 3, 4. Disconnect: Disconnect. Forget: RemoveDevice.
 * An audio device's Pair or Connect first waits, at most SERVICE_WAIT_MS, for BlueALSA's A2DP endpoint (its service
 * started by ppbt __audio pair), which the device's stream needs.
 * Step 3 calls Connect unless the device's input or stream is there already: BlueZ's Connected says only that a link
 * is up, and a fresh Pair leaves one ("pair ok" with Connected from the pairing, no HID input, the link gone soon
 * after), while Connect brings up its profiles (HID, A2DP). Step 4 ends ok when the input or the
 * stream is there (input_tick, the stream's signal), failed no_input (no_audio for an audio device) after
 * input_wait_ms; a link that drops in step 4 gets one more Connect. */
static void op_next(void) {
    struct dev *d = &devs[op_dev];
    if (!d->present && op != OP_FORGET) {
        op_finish("failed", "not_found");
        return;
    }
    if (op == OP_PAIR) {
        if (op_step == 0) {
            if (scan_on) scan_stop("pair");
            op_step = 1;
        }
        if (op_step == 1) {
            DBusMessageIter it, var;
            const char *iface = "org.bluez.Device1", *key = "Trusted";
            dbus_bool_t t = TRUE;
            DBusMessage *m = dbus_message_new_method_call(BLUEZ, d->path, "org.freedesktop.DBus.Properties", "Set");
            dbus_message_iter_init_append(m, &it);
            dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
            dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &key);
            dbus_message_iter_open_container(&it, DBUS_TYPE_VARIANT, "b", &var);
            dbus_message_iter_append_basic(&var, DBUS_TYPE_BOOLEAN, &t);
            dbus_message_iter_close_container(&it, &var);
            op_send(m, SHORT_TIMEOUT_MS);
            return;
        }
        if (op_step == 2) {
            if (op_service_until && !a2dp_ready && now_ms() < op_service_until) return;  /* the main loop goes on */
            op_service_until = 0;
            if (d->paired) {
                op_step = 3;
            } else {
                op_send(bluez_call(d->path, "org.bluez.Device1", "Pair"), PAIR_TIMEOUT_MS);
                return;
            }
        }
    }
    if (op == OP_PAIR || op == OP_CONNECT) {
        if (op_step < 3) op_step = 3;
        if (op_step == 3 && op_service_until) {
            if (!a2dp_ready && now_ms() < op_service_until) return;  /* the main loop goes on */
            op_service_until = 0;
        }
        if (op_step == 3) {
            if (d->input || d->audio) {
                op_step = 4;
            } else {
                op_connects++;
                op_send(bluez_call(d->path, "org.bluez.Device1", "Connect"), CONNECT_TIMEOUT_MS);
                return;
            }
        }
        if (op_step == 4) {
            if (d->input || d->audio) {
                op_finish("ok", "");
                return;
            }
            if (!op_input_deadline_ms) {
                op_step4_ms = now_ms();
                op_input_deadline_ms = op_step4_ms + input_wait_ms;
            }
            next_input_ms = 0;  /* look now and every INPUT_POLL_MS (input_tick) */
            return;
        }
        op_finish("ok", "");
        return;
    }
    if (op == OP_DISCONNECT) {
        if (op_step == 0) {
            op_send(bluez_call(d->path, "org.bluez.Device1", "Disconnect"), SHORT_TIMEOUT_MS);
            return;
        }
        op_finish("ok", "");
        return;
    }
    if (op == OP_FORGET) {
        if (op_step == 0) {
            const char *p = d->path;
            DBusMessage *m = bluez_call(adapter, "org.bluez.Adapter1", "RemoveDevice");
            dbus_message_append_args(m, DBUS_TYPE_OBJECT_PATH, &p, DBUS_TYPE_INVALID);
            op_send(m, SHORT_TIMEOUT_MS);
            return;
        }
        op_finish("ok", "");
    }
}

/* Step 4 of a pair or connect: the input came, the time is up, or the link dropped. */
static void op_input_ready(void) {
    if ((op != OP_PAIR && op != OP_CONNECT) || op_step != 4 || op_call || op_retry_ms || op_dev < 0) return;
    struct dev *d = &devs[op_dev];
    if (d->input || d->audio) {
        op_finish("ok", "");
    } else if (!d->connected && op_connects < 2 && !op_once && now_ms() - op_step4_ms >= 1000 &&
               now_ms() + 5000 < op_deadline_ms) {
        logf_("%s step=4 link_dropped", op_names[op]);
        op_step = 3;
        op_tries = 0;
        op_input_deadline_ms = 0;
        op_next();
    } else if (op_input_deadline_ms && now_ms() >= op_input_deadline_ms) {
        op_finish("failed", is_audio(d) ? "no_audio" : "no_input");
    }
}

static void op_start(int which, const char *id) {
    if (op != OP_NONE) {
        /* One at a time: the new one is refused, the running one keeps its status. */
        logf_("%s refused id=%.15s why=busy", op_names[which], id);
        return;
    }
    snprintf(op_id, sizeof op_id, "%.15s", id);
    op = which;
    op_step = 0;
    op_tries = 0;
    op_calls = 0;
    op_connects = 0;
    op_retry_ms = 0;
    op_input_deadline_ms = 0;
    op_dev = dev_by_id(op_id);
    snprintf(op_state, sizeof op_state, "running");
    op_reason[0] = 0;
    op_deadline_ms = now_ms() + OP_TOTAL_MS;
    if (!adapter[0] || !adapter_powered) {
        op_finish("failed", "bt_off");
        return;
    }
    if (op_dev < 0) {
        op_finish("failed", "not_found");
        return;
    }
    if (which == OP_PAIR) pairing_dev = op_dev;
    logf_("%s start id=%s kind=%s bearer=%s", op_names[which], op_id, kind_of(&devs[op_dev]), bearer_of(&devs[op_dev]));
    if ((which == OP_PAIR || which == OP_CONNECT) && is_audio(&devs[op_dev]) && !a2dp_ready) {
        if (!service_up) run_self_arg("__audio", "pair");
        op_service_until = now_ms() + SERVICE_WAIT_MS;
    }
    write_status_files();
    dirty_summary = 1;
    op_next();
}

/* ------------------------------------------------------------------------ the agent --- */
static DBusMessage *reply_rejected(DBusMessage *m) {
    return dbus_message_new_error(m, "org.bluez.Error.Rejected", "Refused by PaperPlane");
}

static int accepts(DBusMessage *m) {
    const char *path = NULL;
    /* Every agent request starts with the device's object path; the arguments after it are not read. */
    if (!dbus_message_get_args(m, NULL, DBUS_TYPE_OBJECT_PATH, &path, DBUS_TYPE_INVALID) || !path) return 0;
    int i = id_for_path(path);
    if (i < 0) return 0;
    /* Just works for the device being paired; a service of a device already paired and trusted. */
    return i == pairing_dev || (devs[i].paired && devs[i].trusted);
}

static DBusHandlerResult agent_handler(DBusConnection *c, DBusMessage *m, void *data) {
    (void)data;
    const char *member = dbus_message_get_member(m);
    DBusMessage *r = NULL;
    if (!dbus_message_has_interface(m, "org.bluez.Agent1")) return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    if (!strcmp(member, "Release") || !strcmp(member, "Cancel") || !strcmp(member, "DisplayPinCode") ||
        !strcmp(member, "DisplayPasskey")) {
        logf_("agent %s", member);
        r = dbus_message_new_method_return(m);
    } else if (!strcmp(member, "RequestConfirmation") || !strcmp(member, "RequestAuthorization") ||
               !strcmp(member, "AuthorizeService")) {
        int ok = accepts(m);
        logf_("agent %s %s", member, ok ? "accepted" : "refused");
        r = ok ? dbus_message_new_method_return(m) : reply_rejected(m);
    } else if (!strcmp(member, "RequestPinCode") || !strcmp(member, "RequestPasskey")) {
        logf_("agent %s refused why=no_input", member);
        r = reply_rejected(m);
        if (op == OP_PAIR) snprintf(op_reason, sizeof op_reason, "needs_code");
    } else {
        return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    }
    if (r) {
        dbus_connection_send(c, r, NULL);
        dbus_message_unref(r);
    }
    return DBUS_HANDLER_RESULT_HANDLED;
}

/* BlueALSA's service ended while Bluetooth is on. ppbt stops it in an off (its state is not "on" then: __audio does
 * nothing) and when no audio device is paired any more; otherwise it ended by itself, and is started again while an
 * audio device is paired, within SERVICE_RESTARTS and SERVICE_MIN_UP_MS. */
static void service_ended(void) {
    int i, paired_audio = 0;
    char state[32];
    for (i = 0; i < ndev; i++)
        if (devs[i].present && devs[i].paired && is_audio(&devs[i])) paired_audio = 1;
    read_first("state", state, sizeof state);
    if (quit_flag || !adapter_powered || !paired_audio || strcmp(state, "on")) return;
    if (service_restarts >= service_restarts_max) {
        logf_("service restart skipped why=limit");
    } else if (now_ms() - service_up_ms < service_min_up_ms) {
        logf_("service restart skipped why=early");
    } else {
        service_restarts++;
        logf_("service restart n=%d", service_restarts);
        run_self("__audio");
    }
}

static DBusHandlerResult signal_filter(DBusConnection *c, DBusMessage *m, void *data) {
    (void)c;
    (void)data;
    DBusMessageIter it;
    if (dbus_message_get_type(m) != DBUS_MESSAGE_TYPE_SIGNAL) return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    if (dbus_message_is_signal(m, "org.freedesktop.DBus", "NameOwnerChanged")) {
        const char *name, *old, *new_;
        if (dbus_message_get_args(m, NULL, DBUS_TYPE_STRING, &name, DBUS_TYPE_STRING, &old, DBUS_TYPE_STRING, &new_,
                                  DBUS_TYPE_INVALID) && !strcmp(name, BLUEALSA)) {
            int was = service_up;
            service_up = *new_ != 0;
            logf_("service %s", service_up ? "up" : "gone");
            if (service_up) service_up_ms = now_ms();
            else if (was) service_ended();
        } else if (dbus_message_get_args(m, NULL, DBUS_TYPE_STRING, &name, DBUS_TYPE_STRING, &old, DBUS_TYPE_STRING,
                                         &new_, DBUS_TYPE_INVALID) && !strcmp(name, BLUEZ)) {
            if (*new_) {
                logf_("bluetoothd up");
                bluez_appeared();
            } else {
                int i;
                logf_("bluetoothd gone");
                put_file("adapter", "powered=0\n");
                registered = 0;
                adapter[0] = 0;
                adapter_powered = adapter_discovering = a2dp_ready = 0;
                for (i = 0; i < ndev; i++) devs[i].present = devs[i].connected = devs[i].input = devs[i].audio = 0;
                dirty_devices = 1;
                if (op != OP_NONE) op_finish("failed", "bt_off");
                if (scan_on) {
                    scan_on = 0;
                    snprintf(scan_word, sizeof scan_word, "failed");
                    write_status_files();
                }
            }
        }
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    if (!dbus_message_iter_init(m, &it)) return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    if (dbus_message_is_signal(m, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded") ||
        dbus_message_is_signal(m, "org.freedesktop.DBus.ObjectManager", "InterfacesRemoved")) {
        const char *path;
        if (dbus_message_iter_get_arg_type(&it) != DBUS_TYPE_OBJECT_PATH) return DBUS_HANDLER_RESULT_HANDLED;
        dbus_message_iter_get_basic(&it, &path);
        dbus_message_iter_next(&it);
        if (!strcmp(dbus_message_get_member(m), "InterfacesAdded")) object_added(path, &it);
        else object_removed(path, &it);
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    if (dbus_message_is_signal(m, "org.freedesktop.DBus.Properties", "PropertiesChanged")) {
        const char *iface, *path = dbus_message_get_path(m);
        if (!path || dbus_message_iter_get_arg_type(&it) != DBUS_TYPE_STRING) return DBUS_HANDLER_RESULT_HANDLED;
        dbus_message_iter_get_basic(&it, &iface);
        dbus_message_iter_next(&it);
        if (!strcmp(iface, "org.bluez.Adapter1") && !strcmp(path, adapter)) {
            parse_props(&it, NULL, 1);
            dirty_summary = 1;
        } else if (!strcmp(iface, "org.bluez.Device1") && is_device_path(path)) {
            int i = dev_for(path, 1);
            if (i >= 0) {
                devs[i].present = 1;
                parse_props(&it, &devs[i], 0);
            }
        }
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
}

/* ------------------------------------------------------ the reconnect after a sleep or at a boot ---
 * Once, as soon as the adapter is powered and BlueALSA's A2DP endpoint is registered (the device's stream needs it)
 * and no other operation runs: the paired audio device named by PPBT_RECONNECT_HEX, else the only paired audio
 * device, is asked to Connect, unless its link is up (it came by itself, or is coming: a Connect then would set the
 * link up from both sides). One page, no second try: headphones that are off or in their case do not answer it. */
static void reconnect_tick(void) {
    int i, named = -1, only = -1, audio = 0, found;
    char hx[NAME_MAX_BYTES * 2 + 1];
    if (!reconnect_src[0] || op != OP_NONE || !adapter_powered || !a2dp_ready) return;
    for (i = 0; i < ndev; i++) {
        if (!devs[i].present || !devs[i].paired || !is_audio(&devs[i])) continue;
        audio++;
        only = i;
        hex(devs[i].have_name ? devs[i].name : "", hx);
        if (named < 0 && reconnect_hex[0] && !strcmp(hx, reconnect_hex)) named = i;
    }
    found = named >= 0 ? named : audio == 1 ? only : -1;
    if (found < 0) {
        logf_("reconnect skipped src=%s why=%s", reconnect_src, audio ? "not_found" : "none_paired");
    } else if (devs[found].audio) {
        logf_("reconnect skipped src=%s why=back id=d%d", reconnect_src, devs[found].id);
    } else if (devs[found].connected) {
        logf_("reconnect skipped src=%s why=link id=d%d", reconnect_src, devs[found].id);
    } else {
        char id[16];
        snprintf(id, sizeof id, "d%d", devs[found].id);
        logf_("reconnect start src=%s id=%s", reconnect_src, id);
        op_start(OP_CONNECT, id);
        if (op == OP_CONNECT) op_once = 1;
    }
    reconnect_src[0] = 0;
    reconnect_hex[0] = 0;
}

/* ----------------------------------------------------------------------- commands --- */
static void command(char *line) {
    char *word = strtok(line, " \t\r"), *arg = strtok(NULL, " \t\r");
    if (!word) return;
    if (!strcmp(word, "scan")) {
        if (arg && !strcmp(arg, "off")) {
            scan_stop("asked");
            if (!scan_on && strcmp(scan_word, "done")) {
                snprintf(scan_word, sizeof scan_word, "idle");
                write_status_files();
            }
        } else {
            char *n = strtok(NULL, " \t\r");
            scan_start(n ? atoi(n) : SCAN_DEFAULT_S);
        }
    } else if (!strcmp(word, "pair") && arg) {
        op_start(OP_PAIR, arg);
    } else if (!strcmp(word, "connect") && arg) {
        op_start(OP_CONNECT, arg);
    } else if (!strcmp(word, "disconnect") && arg) {
        op_start(OP_DISCONNECT, arg);
    } else if (!strcmp(word, "forget") && arg) {
        op_start(OP_FORGET, arg);
    } else if (!strcmp(word, "quit")) {
        quit_flag = 1;
    } else if (!strcmp(word, "dump")) {
        write_devices();
    } else {
        logf_("command unknown");
    }
}

static void read_fifo(void) {
    static char buf[1024];
    static size_t have;
    ssize_t n = read(fifo_fd, buf + have, sizeof buf - have - 1);
    if (n <= 0) return;
    have += (size_t)n;
    buf[have] = 0;
    char *start = buf, *nl;
    while ((nl = strchr(start, '\n'))) {
        *nl = 0;
        command(start);
        start = nl + 1;
    }
    have = strlen(start);
    memmove(buf, start, have);
    if (have >= sizeof buf - 1) have = 0;
}

static void on_signal(int sig) {
    (void)sig;
    quit_flag = 1;
}

int main(int argc, char **argv) {
    DBusError err;
    char path[512];
    static const DBusObjectPathVTable vtable = {.message_function = agent_handler};

    if (argc == 2 && !strcmp(argv[1], "--version")) {
        puts("ppbt-agent 1");
        return 0;
    }
    if (argc != 3) {
        fprintf(stderr, "usage: ppbt-agent DIR LOG\n");
        return 2;
    }
    dir = argv[1];
    logpath = argv[2];
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, SIG_IGN);
    if (getenv("PPBT_SYSFS") && *getenv("PPBT_SYSFS")) sysfs = getenv("PPBT_SYSFS");
    if (getenv("PPBT_INPUT_WAIT_MS")) {
        int v = atoi(getenv("PPBT_INPUT_WAIT_MS"));
        if (v >= 100 && v <= 60000) input_wait_ms = v;
    }
    if (getenv("PPBT_SERVICE_RESTARTS")) {
        int v = atoi(getenv("PPBT_SERVICE_RESTARTS"));
        if (v >= 0 && v <= 100) service_restarts_max = v;
    }
    if (getenv("PPBT_SERVICE_MIN_UP_MS")) {
        int v = atoi(getenv("PPBT_SERVICE_MIN_UP_MS"));
        if (v >= 0 && v <= 600000) service_min_up_ms = v;
    }
    if (getenv("PPBT_RECONNECT") && (!strcmp(getenv("PPBT_RECONNECT"), "boot") || !strcmp(getenv("PPBT_RECONNECT"), "resume")))
        snprintf(reconnect_src, sizeof reconnect_src, "%s", getenv("PPBT_RECONNECT"));
    if (getenv("PPBT_RECONNECT_HEX")) {
        const char *h = getenv("PPBT_RECONNECT_HEX");
        size_t k = strspn(h, "0123456789abcdef");
        if (k && !h[k] && k < sizeof reconnect_hex) snprintf(reconnect_hex, sizeof reconnect_hex, "%s", h);
    }

    snprintf(path, sizeof path, "%s/agent.fifo", dir);
    unlink(path);
    if (mkfifo(path, 0600) != 0 || (fifo_fd = open(path, O_RDWR | O_NONBLOCK | O_CLOEXEC)) < 0) {
        logf_("start failed why=fifo");
        return 1;
    }
    dbus_error_init(&err);
    bus = dbus_bus_get_private(DBUS_BUS_SYSTEM, &err);
    if (!bus) {
        logf_("start failed why=bus");
        return 1;
    }
    dbus_connection_set_exit_on_disconnect(bus, FALSE);
    if (!dbus_connection_register_object_path(bus, AGENT_PATH, &vtable, NULL)) {
        logf_("start failed why=object");
        return 1;
    }
    dbus_connection_add_filter(bus, signal_filter, NULL, NULL);
    dbus_bus_add_match(bus, "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager'", NULL);
    dbus_bus_add_match(bus, "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.Properties',"
                            "member='PropertiesChanged'", NULL);
    dbus_bus_add_match(bus, "type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluez'",
                       NULL);
    dbus_bus_add_match(bus, "type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluealsa'",
                       NULL);
    snprintf(path, sizeof path, "%d\n", (int)getpid());
    put_file("agent.pid", path);
    logf_("start pid=%d", (int)getpid());
    service_up = dbus_bus_name_has_owner(bus, BLUEALSA, NULL);
    if (service_up) service_up_ms = now_ms();
    if (dbus_bus_name_has_owner(bus, BLUEZ, NULL)) bluez_appeared();
    write_status_files();

    while (!quit_flag) {
        struct pollfd fds[2];
        int fd = -1, timeout = 200;
        long long t = now_ms();
        if (!dbus_connection_get_unix_fd(bus, &fd) || !dbus_connection_get_is_connected(bus)) {
            logf_("bus lost");
            break;
        }
        fds[0].fd = fd;
        fds[0].events = POLLIN;
        fds[1].fd = fifo_fd;
        fds[1].events = POLLIN;
        if (dbus_connection_get_dispatch_status(bus) == DBUS_DISPATCH_DATA_REMAINS) timeout = 0;
        if (poll(fds, 2, timeout) < 0 && errno != EINTR) break;
        if (fds[0].revents & (POLLIN | POLLHUP | POLLERR)) dbus_connection_read_write(bus, 0);
        while (dbus_connection_dispatch(bus) == DBUS_DISPATCH_DATA_REMAINS) {}
        if (fds[1].revents & POLLIN) read_fifo();
        t = now_ms();
        if (scan_on && t >= scan_end_ms) scan_stop("window");
        input_tick(t);
        op_input_ready();  /* a stream's signal can end step 4 too */
        if (op != OP_NONE && op_service_until && !op_call && !op_retry_ms && (a2dp_ready || t >= op_service_until)) {
            if (!a2dp_ready) logf_("%s endpoint_wait ended why=time", op_names[op]);
            op_next();
        }
        reconnect_tick();
        if (op != OP_NONE) {
            if (op_retry_ms && t >= op_retry_ms) {
                op_retry_ms = 0;
                op_next();
            } else if (op_call && t >= op_call_deadline_ms) {
                /* libdbus's own reply timeout runs only in a main loop with timeout watches: the agent's is here. */
                logf_("%s step=%d error=NoReply", op_names[op], op_step);
                op_finish("failed", "timeout");
            } else if (t >= op_deadline_ms) {
                op_finish("failed", "timeout");
            }
        }
        if (dirty_devices && (urgent_devices || t - last_devices_ms >= 300)) write_devices();
        if (dirty_summary) write_summary();
        dbus_connection_flush(bus);
    }
    if (scan_on) set_discovery(0);
    if (registered) {
        const char *p = AGENT_PATH;
        DBusMessage *m = bluez_call("/org/bluez", "org.bluez.AgentManager1", "UnregisterAgent");
        dbus_message_append_args(m, DBUS_TYPE_OBJECT_PATH, &p, DBUS_TYPE_INVALID);
        send_noreply(m);
    }
    dbus_connection_flush(bus);
    logf_("stop");
    snprintf(path, sizeof path, "%s/agent.fifo", dir);
    unlink(path);
    snprintf(path, sizeof path, "%s/agent.pid", dir);
    unlink(path);
    dbus_connection_close(bus);
    return 0;
}
