/* A stand-in for BlueALSA's bluealsad on the D-Bus system bus, for the host tests only (never in an image): it owns
 * org.bluealsa and speaks the parts of BlueALSA 5.0's API that ppbt-audio uses: ObjectManager at /org/bluealsa
 * (GetManagedObjects, InterfacesAdded, InterfacesRemoved) and one org.bluealsa.PCM1 object, an A2DP source's sink, with
 * Device, Sequence, Transport, Mode, Channels, Volume and SoftVolume; Properties.Set of Volume and SoftVolume is logged
 * on stderr ("fake-bluealsa: set ...") and reported back with PropertiesChanged, as BlueALSA does.
 * SIGUSR1: the PCM comes (a device's stream); SIGUSR2: it goes (the transport first, then the PCM, as BlueZ and
 * BlueALSA do); SIGHUP: the device sets its own volume to 100 (native volume only, as BlueALSA reports a device's AVRCP
 * change); SIGURG: the device's late confirmation of the value set before the last one (reported again, as AVRCP's
 * answer can come after the next value was sent); SIGWINCH: the transport gets its Volume (AVRCP comes up after the
 * stream). A Set that comes while the PCM is not there is logged "set_gone".
 * FAKE_BLUEALSA_BLUEZ=1: it also owns org.bluez and has the device's MediaTransport1 there while the PCM is, with a
 * Volume property when FAKE_AVRCP_VOLUME=1 (the device has AVRCP absolute volume). FAKE_BLUEALSA_PCM=1: the PCM is
 * there from the start. FAKE_BLUEALSA_GATE=FILE: the name is taken only once FILE is gone (a service that starts
 * late). */
#define _GNU_SOURCE
#include <dbus/dbus.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define DEV "/org/bluez/hci0/dev_0A_1B_2C_3D_4E_0F"
#define PCM "/org/bluealsa/hci0/dev_0A_1B_2C_3D_4E_0F/a2dpsrc/sink"
#define TRANSPORT DEV "/sep1/fd0"

static DBusConnection *bus;
static volatile sig_atomic_t sig_add, sig_remove, sig_hup, sig_urg, sig_winch, quit_flag;
static int pcm_there, with_bluez, avrcp_volume, soft;
static uint32_t seq;
static uint8_t volume[2] = {96, 96}, before[2] = {96, 96};

static void entry(DBusMessageIter *dict, const char *k, int type, const char *sig, const void *v) {
    DBusMessageIter e, var;
    dbus_message_iter_open_container(dict, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &k);
    dbus_message_iter_open_container(&e, DBUS_TYPE_VARIANT, sig, &var);
    dbus_message_iter_append_basic(&var, type, v);
    dbus_message_iter_close_container(&e, &var);
    dbus_message_iter_close_container(dict, &e);
}

static void entry_volume(DBusMessageIter *dict) {
    DBusMessageIter e, var, arr;
    const char *k = "Volume";
    const uint8_t *v = volume;
    dbus_message_iter_open_container(dict, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &k);
    dbus_message_iter_open_container(&e, DBUS_TYPE_VARIANT, "ay", &var);
    dbus_message_iter_open_container(&var, DBUS_TYPE_ARRAY, "y", &arr);
    dbus_message_iter_append_fixed_array(&arr, DBUS_TYPE_BYTE, &v, 2);
    dbus_message_iter_close_container(&var, &arr);
    dbus_message_iter_close_container(&e, &var);
    dbus_message_iter_close_container(dict, &e);
}

static void pcm_props(DBusMessageIter *dict) {
    const char *dev = DEV, *tr = "A2DP-source", *mode = "sink";
    uint8_t ch = 2;
    dbus_bool_t sv = soft;
    entry(dict, "Device", DBUS_TYPE_OBJECT_PATH, "o", &dev);
    entry(dict, "Sequence", DBUS_TYPE_UINT32, "u", &seq);
    entry(dict, "Transport", DBUS_TYPE_STRING, "s", &tr);
    entry(dict, "Mode", DBUS_TYPE_STRING, "s", &mode);
    entry(dict, "Channels", DBUS_TYPE_BYTE, "y", &ch);
    entry(dict, "SoftVolume", DBUS_TYPE_BOOLEAN, "b", &sv);
    entry_volume(dict);
}

static void transport_props(DBusMessageIter *dict) {
    const char *dev = DEV;
    uint16_t v = 64;
    entry(dict, "Device", DBUS_TYPE_OBJECT_PATH, "o", &dev);
    if (avrcp_volume) entry(dict, "Volume", DBUS_TYPE_UINT16, "q", &v);
}

/* {iface: props} for one object (pcm 1: the PCM, 0: the transport). */
static void ifaces(DBusMessageIter *it, int pcm) {
    DBusMessageIter arr, e, dict;
    const char *name = pcm ? "org.bluealsa.PCM1" : "org.bluez.MediaTransport1";
    dbus_message_iter_open_container(it, DBUS_TYPE_ARRAY, "{sa{sv}}", &arr);
    dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &name);
    dbus_message_iter_open_container(&e, DBUS_TYPE_ARRAY, "{sv}", &dict);
    if (pcm) pcm_props(&dict);
    else transport_props(&dict);
    dbus_message_iter_close_container(&e, &dict);
    dbus_message_iter_close_container(&arr, &e);
    dbus_message_iter_close_container(it, &arr);
}

static void emit(int pcm, int up) {
    const char *path = pcm ? PCM : TRANSPORT, *root = pcm ? "/org/bluealsa" : "/";
    const char *name = pcm ? "org.bluealsa.PCM1" : "org.bluez.MediaTransport1";
    DBusMessageIter it, arr;
    DBusMessage *s = dbus_message_new_signal(root, "org.freedesktop.DBus.ObjectManager",
                                             up ? "InterfacesAdded" : "InterfacesRemoved");
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_OBJECT_PATH, &path);
    if (up) {
        ifaces(&it, pcm);
    } else {
        dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
        dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &name);
        dbus_message_iter_close_container(&it, &arr);
    }
    /* The transport's signals come from the org.bluez name: sent on the same connection, which owns both. */
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

static void changed(const char *key) {
    DBusMessageIter it, dict, arr;
    const char *iface = "org.bluealsa.PCM1";
    DBusMessage *s = dbus_message_new_signal(PCM, "org.freedesktop.DBus.Properties", "PropertiesChanged");
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &dict);
    if (!strcmp(key, "Volume")) {
        entry_volume(&dict);
    } else {
        dbus_bool_t sv = soft;
        entry(&dict, "SoftVolume", DBUS_TYPE_BOOLEAN, "b", &sv);
    }
    dbus_message_iter_close_container(&it, &dict);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
    dbus_message_iter_close_container(&it, &arr);
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

/* The transport's Volume appears (PropertiesChanged from org.bluez). */
static void transport_volume_changed(void) {
    DBusMessageIter it, dict, arr;
    const char *iface = "org.bluez.MediaTransport1";
    uint16_t v = 64;
    DBusMessage *s = dbus_message_new_signal(TRANSPORT, "org.freedesktop.DBus.Properties", "PropertiesChanged");
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &dict);
    entry(&dict, "Volume", DBUS_TYPE_UINT16, "q", &v);
    dbus_message_iter_close_container(&it, &dict);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
    dbus_message_iter_close_container(&it, &arr);
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

static void managed(DBusMessage *m, int pcm) {
    DBusMessage *r = dbus_message_new_method_return(m);
    DBusMessageIter it, arr, e;
    const char *path = pcm ? PCM : TRANSPORT;
    dbus_message_iter_init_append(r, &it);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{oa{sa{sv}}}", &arr);
    if (pcm_there) {
        dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
        dbus_message_iter_append_basic(&e, DBUS_TYPE_OBJECT_PATH, &path);
        ifaces(&e, pcm);
        dbus_message_iter_close_container(&arr, &e);
    }
    dbus_message_iter_close_container(&it, &arr);
    dbus_connection_send(bus, r, NULL);
    dbus_message_unref(r);
}

static DBusHandlerResult handler(DBusConnection *c, DBusMessage *m, void *data) {
    const char *path = dbus_message_get_path(m), *member = dbus_message_get_member(m);
    (void)c;
    (void)data;
    if (dbus_message_get_type(m) != DBUS_MESSAGE_TYPE_METHOD_CALL || !path || !member)
        return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    if (!strcmp(member, "GetManagedObjects")) {
        managed(m, !strcmp(path, "/org/bluealsa"));
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    if (!strcmp(member, "Set") && !strcmp(path, PCM) && !pcm_there) {
        fprintf(stderr, "fake-bluealsa: set_gone\n");
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    if (!strcmp(member, "Set") && !strcmp(path, PCM) && pcm_there) {
        DBusMessageIter it, var;
        const char *iface, *key;
        dbus_message_iter_init(m, &it);
        dbus_message_iter_get_basic(&it, &iface);
        dbus_message_iter_next(&it);
        dbus_message_iter_get_basic(&it, &key);
        dbus_message_iter_next(&it);
        dbus_message_iter_recurse(&it, &var);
        if (!strcmp(key, "SoftVolume")) {
            dbus_bool_t b;
            dbus_message_iter_get_basic(&var, &b);
            soft = b ? 1 : 0;
            /* As BlueALSA: the volume goes to its top with software volume on. */
            if (soft) volume[0] = volume[1] = 127;
            fprintf(stderr, "fake-bluealsa: set SoftVolume=%d\n", soft);
            changed("SoftVolume");
            changed("Volume");
        } else if (!strcmp(key, "Volume")) {
            DBusMessageIter arr;
            const uint8_t *v = NULL;
            int n = 0;
            dbus_message_iter_recurse(&var, &arr);
            dbus_message_iter_get_fixed_array(&arr, &v, &n);
            if (n == 2) {
                before[0] = volume[0];
                before[1] = volume[1];
                volume[0] = v[0];
                volume[1] = v[1];
            }
            fprintf(stderr, "fake-bluealsa: set Volume=%d,%d n=%d\n", n > 0 ? v[0] : -1, n > 1 ? v[1] : -1, n);
            changed("Volume");
        }
        if (!dbus_message_get_no_reply(m)) {
            DBusMessage *r = dbus_message_new_method_return(m);
            dbus_connection_send(bus, r, NULL);
            dbus_message_unref(r);
        }
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
}

static void on_sig(int s) {
    if (s == SIGUSR1) sig_add = 1;
    else if (s == SIGUSR2) sig_remove = 1;
    else if (s == SIGHUP) sig_hup = 1;
    else if (s == SIGURG) sig_urg = 1;
    else if (s == SIGWINCH) sig_winch = 1;
    else quit_flag = 1;
}

static long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* The PCM's removal after its transport's (set_pcm 0): BlueALSA removes it once BlueZ has cleared the transport. */
static long long pcm_down_at;

static void set_pcm(int up) {
    if (up && pcm_down_at) return;
    if (pcm_there == up) return;
    if (!up) {
        if (with_bluez) emit(0, 0);
        fprintf(stderr, "fake-bluealsa: transport down\n");
        pcm_down_at = now_ms() + 100;
        return;
    }
    pcm_there = 1;
    seq++;
    if (with_bluez) emit(0, 1);
    emit(1, 1);
    fprintf(stderr, "fake-bluealsa: pcm up\n");
}

int main(void) {
    DBusError err;
    with_bluez = getenv("FAKE_BLUEALSA_BLUEZ") && !strcmp(getenv("FAKE_BLUEALSA_BLUEZ"), "1");
    avrcp_volume = getenv("FAKE_AVRCP_VOLUME") && !strcmp(getenv("FAKE_AVRCP_VOLUME"), "1");
    signal(SIGUSR1, on_sig);
    signal(SIGUSR2, on_sig);
    signal(SIGHUP, on_sig);
    signal(SIGURG, on_sig);
    signal(SIGWINCH, on_sig);
    signal(SIGTERM, on_sig);
    dbus_error_init(&err);
    bus = dbus_bus_get_private(DBUS_BUS_SYSTEM, &err);
    if (!bus) {
        fprintf(stderr, "fake-bluealsa: no bus: %s\n", err.message);
        return 1;
    }
    dbus_connection_add_filter(bus, handler, NULL, NULL);
    if (with_bluez && dbus_bus_request_name(bus, "org.bluez", DBUS_NAME_FLAG_DO_NOT_QUEUE, &err) !=
                          DBUS_REQUEST_NAME_REPLY_PRIMARY_OWNER) {
        fprintf(stderr, "fake-bluealsa: org.bluez: %s\n", err.message);
        return 1;
    }
    if (getenv("FAKE_BLUEALSA_PCM") && !strcmp(getenv("FAKE_BLUEALSA_PCM"), "1")) pcm_there = 1, seq = 1;
    while (getenv("FAKE_BLUEALSA_GATE") && access(getenv("FAKE_BLUEALSA_GATE"), F_OK) == 0 && !quit_flag) usleep(50000);
    if (dbus_bus_request_name(bus, "org.bluealsa", DBUS_NAME_FLAG_DO_NOT_QUEUE, &err) !=
        DBUS_REQUEST_NAME_REPLY_PRIMARY_OWNER) {
        fprintf(stderr, "fake-bluealsa: name: %s\n", err.message);
        return 1;
    }
    fprintf(stderr, "fake-bluealsa: up\n");
    while (!quit_flag) {
        struct pollfd p;
        int fd;
        dbus_connection_get_unix_fd(bus, &fd);
        p.fd = fd;
        p.events = POLLIN;
        poll(&p, 1, 50);
        dbus_connection_read_write(bus, 0);
        while (dbus_connection_dispatch(bus) == DBUS_DISPATCH_DATA_REMAINS) {}
        if (sig_add) sig_add = 0, set_pcm(1);
        if (sig_remove) sig_remove = 0, set_pcm(0);
        if (pcm_down_at && now_ms() >= pcm_down_at) {
            pcm_down_at = 0;
            pcm_there = 0;
            emit(1, 0);
            fprintf(stderr, "fake-bluealsa: pcm down\n");
        }
        if (sig_hup) {
            sig_hup = 0;
            if (pcm_there && !soft) {
                volume[0] = volume[1] = 100;
                changed("Volume");
                fprintf(stderr, "fake-bluealsa: device volume 100\n");
            }
        }
        if (sig_urg) {
            sig_urg = 0;
            if (pcm_there) {
                volume[0] = before[0];
                volume[1] = before[1];
                changed("Volume");
                fprintf(stderr, "fake-bluealsa: device confirms %d\n", volume[0]);
            }
        }
        if (sig_winch) {
            sig_winch = 0;
            if (pcm_there && with_bluez && !avrcp_volume) {
                avrcp_volume = 1;
                transport_volume_changed();
                fprintf(stderr, "fake-bluealsa: transport volume\n");
            }
        }
        dbus_connection_flush(bus);
    }
    return 0;
}
