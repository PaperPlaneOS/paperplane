/* A stand-in for BlueZ's bluetoothd on the D-Bus system bus, for tests/behaviour/test_ppbt.py only (never in an image).
 * It speaks the parts of BlueZ 5.82's API that ppbt-agent uses: ObjectManager, AgentManager1, Adapter1 (discovery,
 * RemoveDevice), Device1 (Pair, Connect, Disconnect) and Properties.Set(Trusted); Pair asks the agent's
 * RequestAuthorization, as BlueZ does for "just works". Pairings are stored as BlueZ stores them, under
 * $FAKE_BLUEZ_STORE. Discovery finds the devices of devs[] 0.3 s after StartDiscovery; "Busy Pad" fails every Pair.
 * SIGUSR1: the adapter goes away and comes back (a sleep's reprobe); SIGUSR2: every paired device connects.
 * As on the hardware, a Pair leaves the device connected with no HID input; Connect brings up HID,
 * and 0.3 s later its HID device appears under $FAKE_BLUEZ_SYSFS. FAKE_NO_HID=1: no HID ever.
 * FAKE_AUDIO=1: headphones ("Jabra Elite", audio class) are found too. An audio device has no HID: Connect (or SIGUSR2)
 * brings up its A2DP stream 0.3 s later, a MediaTransport1 object under its path, only while BlueALSA's A2DP endpoint
 * is registered: while org.bluealsa has an owner, as the adapter's UUIDs show (the Audio Source UUID, with a
 * PropertiesChanged when it comes or goes, as BlueZ 5.82's SDP record of a local A2DP source).
 * FAKE_AVRCP_VOLUME=1 gives the transport a Volume. SIGHUP: every audio device goes (its stream and link: headphones
 * put away). FAKE_AUDIO_AWAY=FILE: while FILE exists an audio device does not answer a Connect (in its case: a page
 * timeout). Each Pair and Connect is logged with the endpoint's state ("fake: connect N endpoint=0|1"). */
#define _GNU_SOURCE
#include <dbus/dbus.h>
#include <dirent.h>
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define AD "/org/bluez/hci0"
#define AD_ADDR "0A:00:00:00:00:01"

struct fdev {
    const char *addr;
    char name[64];
    uint32_t cls;          /* 0: none */
    uint16_t appearance;   /* 0: none */
    const char *icon;      /* NULL: none */
    int16_t rssi;
    int fail_pair;
    int present, paired, trusted, connected;
    int extra;             /* found only with FAKE_MORE=1 (the kinds scenario) */
    int hid;               /* its HID device is in sysfs */
    long long hid_at;      /* when it will be (0: not coming) */
    int audio;             /* headphones: found only with FAKE_AUDIO=1 */
    int stream;            /* its MediaTransport1 is there */
    long long stream_at;   /* when it will be (0: not coming) */
};

static struct fdev devs[] = {
    {"0A:1B:2C:3D:4E:01", "Pro Controller", 0x002508, 0, "input-gaming", -40, 0, 0, 0, 0, 0},
    {"0A:1B:2C:3D:4E:02", "IINE GAMEPAD", 0, 0, NULL, -34, 0, 0, 0, 0, 0},
    {"0A:1B:2C:3D:4E:03", "Neighbour Phone", 0x5a020c, 0, "phone", -60, 0, 0, 0, 0, 0},
    {"0A:1B:2C:3D:4E:04", "", 0, 0, NULL, -80, 0, 0, 0, 0, 0},
    {"0A:1B:2C:3D:4E:05", "Busy Pad", 0x002508, 0, "input-gaming", -50, 1, 0, 0, 0, 0},
    /* FAKE_MORE=1: one of each kind rule (Bluetooth Assigned Numbers; icons as BlueZ 5.82 makes them). */
    {"0A:1B:2C:3D:4E:06", "Neighbour Speaker", 0x240404, 0, "audio-headset", -55, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:07", "Neighbour Keyboard", 0x002540, 0, "input-keyboard", -56, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:08", "Neighbour Laptop", 0x02010c, 0, "computer", -57, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:09", "LE Mouse", 0, 0x03c2, "input-mouse", -58, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:0A", "LE Earbuds", 0, 0x0941, NULL, -59, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:0B", "LE Gamepad", 0, 0x03c4, "input-gaming", -60, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:0C", "LE Watch", 0, 0x00c1, NULL, -61, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:0D", "Toy Robot", 0x000804, 0, NULL, -62, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:0E", "Remote", 0x00250c, 0, NULL, -63, 0, 0, 0, 0, 0, 1},
    {"0A:1B:2C:3D:4E:0F", "Jabra Elite", 0x240404, 0, "audio-headset", -45, 0, 0, 0, 0, 0, 0, 0, 0, 1},
};
#define NDEV ((int)(sizeof devs / sizeof devs[0]))

static DBusConnection *bus;
static int powered = 1, discovering, adapter_present = 1;
static long long discover_at;
static char agent_owner[128], agent_path[128];
static const char *store;
static volatile sig_atomic_t sig1, sig2, quit_flag;
static const char *sysfs;          /* FAKE_BLUEZ_SYSFS: where the HID devices appear */
static int no_hid, more, with_audio, avrcp_volume;
static int endpoint;               /* BlueALSA's A2DP endpoint is registered (org.bluealsa has an owner) */
static const char *audio_away;     /* FAKE_AUDIO_AWAY */
static volatile sig_atomic_t sighup;
static DBusMessage *pending_pair;   /* the Pair call waiting for the agent */
static int pending_dev = -1;

static long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void dev_path(int i, char *out, size_t len) {
    char a[32];
    size_t k;
    snprintf(a, sizeof a, "%s", devs[i].addr);
    for (k = 0; a[k]; k++)
        if (a[k] == ':') a[k] = '_';
    snprintf(out, len, AD "/dev_%s", a);
}

static int dev_of_path(const char *path) {
    char p[128];
    int i;
    for (i = 0; i < NDEV; i++) {
        dev_path(i, p, sizeof p);
        if (!strcmp(p, path)) return i;
    }
    return -1;
}

static void add_entry_b(DBusMessageIter *dict, const char *k, dbus_bool_t v) {
    DBusMessageIter e, var;
    dbus_message_iter_open_container(dict, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &k);
    dbus_message_iter_open_container(&e, DBUS_TYPE_VARIANT, "b", &var);
    dbus_message_iter_append_basic(&var, DBUS_TYPE_BOOLEAN, &v);
    dbus_message_iter_close_container(&e, &var);
    dbus_message_iter_close_container(dict, &e);
}

static void add_entry(DBusMessageIter *dict, const char *k, int type, const char *sig, const void *v) {
    DBusMessageIter e, var;
    dbus_message_iter_open_container(dict, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &k);
    dbus_message_iter_open_container(&e, DBUS_TYPE_VARIANT, sig, &var);
    dbus_message_iter_append_basic(&var, type, v);
    dbus_message_iter_close_container(&e, &var);
    dbus_message_iter_close_container(dict, &e);
}

/* The adapter's UUIDs: the services BlueZ registers, and the Audio Source's while BlueALSA's endpoint is there. */
static void add_uuids(DBusMessageIter *dict) {
    static const char *const base[] = {"00001800-0000-1000-8000-00805f9b34fb", "00001801-0000-1000-8000-00805f9b34fb",
                                       "0000110e-0000-1000-8000-00805f9b34fb"};
    const char *a2dp = "0000110a-0000-1000-8000-00805f9b34fb", *k = "UUIDs";
    DBusMessageIter e, var, arr;
    dbus_message_iter_open_container(dict, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &k);
    dbus_message_iter_open_container(&e, DBUS_TYPE_VARIANT, "as", &var);
    dbus_message_iter_open_container(&var, DBUS_TYPE_ARRAY, "s", &arr);
    for (size_t i = 0; i < sizeof base / sizeof base[0]; i++) dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &base[i]);
    if (endpoint) dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &a2dp);
    dbus_message_iter_close_container(&var, &arr);
    dbus_message_iter_close_container(&e, &var);
    dbus_message_iter_close_container(dict, &e);
}

static void adapter_props(DBusMessageIter *dict) {
    const char *addr = AD_ADDR;
    add_entry(dict, "Address", DBUS_TYPE_STRING, "s", &addr);
    add_entry_b(dict, "Powered", powered);
    add_entry_b(dict, "Discovering", discovering);
    add_uuids(dict);
}

static void device_props(DBusMessageIter *dict, int i) {
    struct fdev *d = &devs[i];
    const char *ad = AD, *addr = d->addr;
    char alias[32];
    const char *al = alias;
    snprintf(alias, sizeof alias, "%s", d->addr);
    for (char *c = alias; *c; c++)
        if (*c == ':') *c = '-';
    add_entry(dict, "Address", DBUS_TYPE_STRING, "s", &addr);
    add_entry(dict, "Adapter", DBUS_TYPE_OBJECT_PATH, "o", &ad);
    /* BlueZ's Alias falls back to the address when there is no name: ppbt-agent must never show it. */
    if (d->name[0]) {
        const char *n = d->name;
        add_entry(dict, "Name", DBUS_TYPE_STRING, "s", &n);
        add_entry(dict, "Alias", DBUS_TYPE_STRING, "s", &n);
    } else {
        add_entry(dict, "Alias", DBUS_TYPE_STRING, "s", &al);
    }
    if (d->cls) add_entry(dict, "Class", DBUS_TYPE_UINT32, "u", &d->cls);
    if (d->appearance) add_entry(dict, "Appearance", DBUS_TYPE_UINT16, "q", &d->appearance);
    if (d->icon) add_entry(dict, "Icon", DBUS_TYPE_STRING, "s", &d->icon);
    if (!d->paired) add_entry(dict, "RSSI", DBUS_TYPE_INT16, "n", &d->rssi);
    add_entry_b(dict, "Paired", d->paired);
    add_entry_b(dict, "Bonded", d->paired);
    add_entry_b(dict, "Trusted", d->trusted);
    add_entry_b(dict, "Connected", d->connected);
}

static void ifaces(DBusMessageIter *it, int dev) {
    DBusMessageIter arr, e, dict;
    const char *name = dev < 0 ? "org.bluez.Adapter1" : "org.bluez.Device1";
    dbus_message_iter_open_container(it, DBUS_TYPE_ARRAY, "{sa{sv}}", &arr);
    dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &name);
    dbus_message_iter_open_container(&e, DBUS_TYPE_ARRAY, "{sv}", &dict);
    if (dev < 0) adapter_props(&dict);
    else device_props(&dict, dev);
    dbus_message_iter_close_container(&e, &dict);
    dbus_message_iter_close_container(&arr, &e);
    dbus_message_iter_close_container(it, &arr);
}

static void emit_added(int dev) {
    char p[128];
    const char *pp = p;
    DBusMessageIter it;
    DBusMessage *s = dbus_message_new_signal("/", "org.freedesktop.DBus.ObjectManager", "InterfacesAdded");
    if (dev < 0) snprintf(p, sizeof p, AD);
    else dev_path(dev, p, sizeof p);
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_OBJECT_PATH, &pp);
    ifaces(&it, dev);
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

static void emit_removed(int dev) {
    char p[128];
    const char *pp = p, *name = dev < 0 ? "org.bluez.Adapter1" : "org.bluez.Device1";
    DBusMessageIter it, arr;
    DBusMessage *s = dbus_message_new_signal("/", "org.freedesktop.DBus.ObjectManager", "InterfacesRemoved");
    if (dev < 0) snprintf(p, sizeof p, AD);
    else dev_path(dev, p, sizeof p);
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_OBJECT_PATH, &pp);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
    dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &name);
    dbus_message_iter_close_container(&it, &arr);
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

static void transport_path(int i, char *out, size_t len) {
    char d[128];
    dev_path(i, d, sizeof d);
    snprintf(out, len, "%s/sep1/fd0", d);
}

static void transport_ifaces(DBusMessageIter *it, int i) {
    DBusMessageIter arr, e, dict, v;
    const char *name = "org.bluez.MediaTransport1", *k = "Device";
    char d[128];
    const char *dp = d;
    uint16_t vol = 64;
    dev_path(i, d, sizeof d);
    dbus_message_iter_open_container(it, DBUS_TYPE_ARRAY, "{sa{sv}}", &arr);
    dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
    dbus_message_iter_append_basic(&e, DBUS_TYPE_STRING, &name);
    dbus_message_iter_open_container(&e, DBUS_TYPE_ARRAY, "{sv}", &dict);
    dbus_message_iter_open_container(&dict, DBUS_TYPE_DICT_ENTRY, NULL, &v);
    dbus_message_iter_append_basic(&v, DBUS_TYPE_STRING, &k);
    {
        DBusMessageIter var;
        dbus_message_iter_open_container(&v, DBUS_TYPE_VARIANT, "o", &var);
        dbus_message_iter_append_basic(&var, DBUS_TYPE_OBJECT_PATH, &dp);
        dbus_message_iter_close_container(&v, &var);
    }
    dbus_message_iter_close_container(&dict, &v);
    if (avrcp_volume) add_entry(&dict, "Volume", DBUS_TYPE_UINT16, "q", &vol);
    dbus_message_iter_close_container(&e, &dict);
    dbus_message_iter_close_container(&arr, &e);
    dbus_message_iter_close_container(it, &arr);
}

/* The A2DP stream of an audio device: its MediaTransport1 comes or goes. */
static void stream_set(int i, int up) {
    char p[160];
    const char *pp = p, *name = "org.bluez.MediaTransport1";
    DBusMessageIter it, arr;
    devs[i].stream_at = 0;
    if (devs[i].stream == up) return;
    devs[i].stream = up;
    transport_path(i, p, sizeof p);
    DBusMessage *s = dbus_message_new_signal("/", "org.freedesktop.DBus.ObjectManager", up ? "InterfacesAdded" : "InterfacesRemoved");
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_OBJECT_PATH, &pp);
    if (up) {
        transport_ifaces(&it, i);
    } else {
        dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
        dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &name);
        dbus_message_iter_close_container(&it, &arr);
    }
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
    fprintf(stderr, "fake: stream %s %d\n", up ? "up" : "down", i);
}

/* An audio device's link came up: its stream 0.3 s later, when BlueALSA's service is there then. */
static void stream_soon(int i) {
    if (devs[i].audio && !devs[i].stream && !devs[i].stream_at) devs[i].stream_at = now_ms() + 300;
}

static void emit_changed_b(const char *path, const char *iface, const char *key, dbus_bool_t v) {
    DBusMessageIter it, dict, arr;
    DBusMessage *s = dbus_message_new_signal(path, "org.freedesktop.DBus.Properties", "PropertiesChanged");
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &dict);
    add_entry_b(&dict, key, v);
    dbus_message_iter_close_container(&it, &dict);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
    dbus_message_iter_close_container(&it, &arr);
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

static void endpoint_changed(int up) {
    DBusMessageIter it, dict, arr;
    const char *iface = "org.bluez.Adapter1";
    if (endpoint == up) return;
    endpoint = up;
    fprintf(stderr, "fake: endpoint %s\n", up ? "registered" : "gone");
    if (!adapter_present) return;
    DBusMessage *s = dbus_message_new_signal(AD, "org.freedesktop.DBus.Properties", "PropertiesChanged");
    dbus_message_iter_init_append(s, &it);
    dbus_message_iter_append_basic(&it, DBUS_TYPE_STRING, &iface);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &dict);
    add_uuids(&dict);
    dbus_message_iter_close_container(&it, &dict);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
    dbus_message_iter_close_container(&it, &arr);
    dbus_connection_send(bus, s, NULL);
    dbus_message_unref(s);
}

static void dev_changed(int i, const char *key, int v) {
    char p[128];
    dev_path(i, p, sizeof p);
    emit_changed_b(p, "org.bluez.Device1", key, v);
}

static void mkdirs(const char *path) {
    char b[600];
    snprintf(b, sizeof b, "%s", path);
    for (char *c = b + 1; *c; c++)
        if (*c == '/') {
            *c = 0;
            mkdir(b, 0755);
            *c = '/';
        }
    mkdir(b, 0755);
}

static void hid_dir(int i, char *out, size_t len) {
    snprintf(out, len, "%s/bus/hid/devices/0005:057E:2009.%04X", sysfs, i + 1);
}

/* The kernel's HID device for a connected HID link, with one input device and its event node. */
static void hid_add(int i) {
    char d[400], p[600], low[32];
    FILE *f;
    if (!sysfs || devs[i].hid) return;
    hid_dir(i, d, sizeof d);
    snprintf(p, sizeof p, "%s/input/input%d/event%d", d, 10 + i, 10 + i);
    mkdirs(p);
    snprintf(low, sizeof low, "%s", devs[i].addr);
    for (char *c = low; *c; c++)
        if (*c >= 'A' && *c <= 'F') *c = (char)(*c - 'A' + 'a');
    snprintf(p, sizeof p, "%s/uevent", d);
    if ((f = fopen(p, "w"))) {
        fprintf(f, "DRIVER=nintendo\nHID_ID=0005:0000057E:00002009\nHID_NAME=%s\nHID_PHYS=0a:00:00:00:00:01\nHID_UNIQ=%s\n"
                   "MODALIAS=hid:b0005g0000v0000057Ep00002009\n", devs[i].name, low);
        fclose(f);
    }
    devs[i].hid = 1;
    devs[i].hid_at = 0;
    fprintf(stderr, "fake: hid up %d\n", i);
}

static void hid_remove(int i) {
    char d[400], cmd[700];
    devs[i].hid_at = 0;
    if (!sysfs || !devs[i].hid) return;
    hid_dir(i, d, sizeof d);
    snprintf(cmd, sizeof cmd, "rm -rf '%s'", d);
    if (system(cmd) != 0) fprintf(stderr, "fake: rm failed\n");
    devs[i].hid = 0;
}

/* The HID profile comes up (Connect, a Home press): its input 0.3 s later, unless FAKE_NO_HID. */
static void hid_soon(int i) {
    if (devs[i].audio) {
        stream_soon(i);
        return;
    }
    if (!devs[i].hid && !devs[i].hid_at && !no_hid) devs[i].hid_at = now_ms() + 300;
}

static void store_paths(int i, char *dir, char *info, char *cache, size_t len) {
    snprintf(dir, len, "%s/%s/%s", store, AD_ADDR, devs[i].addr);
    snprintf(info, len, "%s/info", dir);
    snprintf(cache, len, "%s/%s/cache/%s", store, AD_ADDR, devs[i].addr);
}

static void store_write(int i) {
    char dir[512], info[600], cache[600], a[512];
    FILE *f;
    store_paths(i, dir, info, cache, sizeof dir);
    snprintf(a, sizeof a, "%s/%s", store, AD_ADDR);
    mkdir(store, 0700);
    mkdir(a, 0700);
    snprintf(a, sizeof a, "%s/%s/cache", store, AD_ADDR);
    mkdir(a, 0700);
    mkdir(dir, 0700);
    if ((f = fopen(info, "w"))) {
        fprintf(f, "[General]\nName=%s\nClass=0x%06x\nTrusted=%s\n\n[LinkKey]\nKey=00112233445566778899AABBCCDDEEFF\n"
                   "Type=4\nPINLength=0\n", devs[i].name, devs[i].cls, devs[i].trusted ? "true" : "false");
        fclose(f);
    }
    if ((f = fopen(cache, "w"))) {
        fprintf(f, "[General]\nName=%s\n", devs[i].name);
        fclose(f);
    }
    snprintf(a, sizeof a, "%s/%s/settings", store, AD_ADDR);
    if ((f = fopen(a, "w"))) {
        fprintf(f, "[General]\nDiscoverable=false\n");
        fclose(f);
    }
}

static void store_remove(int i) {
    char dir[512], info[600], cache[600];
    store_paths(i, dir, info, cache, sizeof dir);
    unlink(info);
    rmdir(dir);
    unlink(cache);
}

/* Paired devices from storage, as bluetoothd loads them at start. */
static void store_load(void) {
    char dir[512], info[600], cache[600], line[256];
    int i;
    for (i = 0; i < NDEV; i++) {
        store_paths(i, dir, info, cache, sizeof dir);
        FILE *f = fopen(info, "r");
        if (!f) continue;
        int key = 0;
        while (fgets(line, sizeof line, f)) {
            if (!strncmp(line, "[LinkKey]", 9)) key = 1;
            if (!strncmp(line, "Trusted=true", 12)) devs[i].trusted = 1;
        }
        fclose(f);
        if (key) devs[i].paired = devs[i].present = 1;
    }
}

static DBusMessage *managed_objects(DBusMessage *m) {
    DBusMessage *r = dbus_message_new_method_return(m);
    DBusMessageIter it, arr, e;
    int i;
    dbus_message_iter_init_append(r, &it);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{oa{sa{sv}}}", &arr);
    if (adapter_present) {
        const char *p = AD;
        dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
        dbus_message_iter_append_basic(&e, DBUS_TYPE_OBJECT_PATH, &p);
        ifaces(&e, -1);
        dbus_message_iter_close_container(&arr, &e);
        for (i = 0; i < NDEV; i++) {
            char path[128];
            const char *pp = path;
            if (!devs[i].present) continue;
            dev_path(i, path, sizeof path);
            dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
            dbus_message_iter_append_basic(&e, DBUS_TYPE_OBJECT_PATH, &pp);
            ifaces(&e, i);
            dbus_message_iter_close_container(&arr, &e);
            if (devs[i].stream) {
                char tp[160];
                const char *tpp = tp;
                transport_path(i, tp, sizeof tp);
                dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &e);
                dbus_message_iter_append_basic(&e, DBUS_TYPE_OBJECT_PATH, &tpp);
                transport_ifaces(&e, i);
                dbus_message_iter_close_container(&arr, &e);
            }
        }
    }
    dbus_message_iter_close_container(&it, &arr);
    return r;
}

static void agent_reply(DBusPendingCall *pc, void *data) {
    (void)data;
    DBusMessage *r = dbus_pending_call_steal_reply(pc), *out;
    int i = pending_dev;
    if (!pending_pair) goto done;
    if (r && dbus_message_get_type(r) == DBUS_MESSAGE_TYPE_METHOD_RETURN) {
        devs[i].paired = 1;
        store_write(i);
        /* The pairing's link stays up: Connected, but no HID profile. */
        if (!devs[i].connected) {
            devs[i].connected = 1;
            dev_changed(i, "Connected", 1);
        }
        dev_changed(i, "Bonded", 1);
        dev_changed(i, "Paired", 1);
        out = dbus_message_new_method_return(pending_pair);
    } else {
        out = dbus_message_new_error(pending_pair, "org.bluez.Error.AuthenticationRejected", "agent refused");
    }
    dbus_connection_send(bus, out, NULL);
    dbus_message_unref(out);
    dbus_message_unref(pending_pair);
    pending_pair = NULL;
    pending_dev = -1;
done:
    if (r) dbus_message_unref(r);
    dbus_pending_call_unref(pc);
}

static DBusMessage *device_call(DBusMessage *m, int i) {
    const char *member = dbus_message_get_member(m);
    if (!strcmp(member, "Pair")) {
        fprintf(stderr, "fake: pair %d endpoint=%d\n", i, endpoint);
        if (devs[i].fail_pair) return dbus_message_new_error(m, "org.bluez.Error.ConnectionAttemptFailed", "Page Timeout");
        if (devs[i].paired) return dbus_message_new_error(m, "org.bluez.Error.AlreadyExists", "Already Exists");
        if (!agent_owner[0]) return dbus_message_new_error(m, "org.bluez.Error.AuthenticationFailed", "no agent");
        char p[128];
        const char *pp = p;
        DBusPendingCall *pc = NULL;
        dev_path(i, p, sizeof p);
        DBusMessage *q = dbus_message_new_method_call(agent_owner, agent_path, "org.bluez.Agent1", "RequestAuthorization");
        dbus_message_append_args(q, DBUS_TYPE_OBJECT_PATH, &pp, DBUS_TYPE_INVALID);
        dbus_connection_send_with_reply(bus, q, &pc, 5000);
        dbus_message_unref(q);
        if (!pc) return dbus_message_new_error(m, "org.bluez.Error.Failed", "send");
        pending_pair = dbus_message_ref(m);
        pending_dev = i;
        dbus_pending_call_set_notify(pc, agent_reply, NULL, NULL);
        return NULL;
    }
    if (!strcmp(member, "Connect")) {
        fprintf(stderr, "fake: connect %d endpoint=%d\n", i, endpoint);
        if (!devs[i].paired) return dbus_message_new_error(m, "org.bluez.Error.Failed", "not paired");
        if (devs[i].audio && audio_away && access(audio_away, F_OK) == 0)
            return dbus_message_new_error(m, "org.bluez.Error.Failed", "br-connection-page-timeout");
        if (!devs[i].connected) {
            devs[i].connected = 1;
            dev_changed(i, "Connected", 1);
        }
        hid_soon(i);
        return dbus_message_new_method_return(m);
    }
    if (!strcmp(member, "Disconnect")) {
        hid_remove(i);
        stream_set(i, 0);
        if (devs[i].connected) {
            devs[i].connected = 0;
            dev_changed(i, "Connected", 0);
        }
        return dbus_message_new_method_return(m);
    }
    return dbus_message_new_error(m, "org.freedesktop.DBus.Error.UnknownMethod", member);
}

static DBusHandlerResult handler(DBusConnection *c, DBusMessage *m, void *data) {
    (void)data;
    const char *path = dbus_message_get_path(m), *iface = dbus_message_get_interface(m),
               *member = dbus_message_get_member(m);
    DBusMessage *r = NULL;
    if (dbus_message_is_signal(m, "org.freedesktop.DBus", "NameOwnerChanged")) {
        const char *name, *old, *new_;
        if (dbus_message_get_args(m, NULL, DBUS_TYPE_STRING, &name, DBUS_TYPE_STRING, &old, DBUS_TYPE_STRING, &new_,
                                  DBUS_TYPE_INVALID) && !strcmp(name, "org.bluealsa"))
            endpoint_changed(*new_ != 0);
        return DBUS_HANDLER_RESULT_HANDLED;
    }
    if (dbus_message_get_type(m) != DBUS_MESSAGE_TYPE_METHOD_CALL) return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    if (!iface) iface = "";
    if (!strcmp(path, "/") && !strcmp(member, "GetManagedObjects")) {
        r = managed_objects(m);
    } else if (!strcmp(path, "/org/bluez") && !strcmp(iface, "org.bluez.AgentManager1")) {
        const char *p = NULL, *cap = NULL;
        if (!strcmp(member, "RegisterAgent")) {
            dbus_message_get_args(m, NULL, DBUS_TYPE_OBJECT_PATH, &p, DBUS_TYPE_STRING, &cap, DBUS_TYPE_INVALID);
            snprintf(agent_owner, sizeof agent_owner, "%s", dbus_message_get_sender(m));
            snprintf(agent_path, sizeof agent_path, "%s", p ? p : "");
            fprintf(stderr, "fake: agent registered capability=%s\n", cap ? cap : "?");
        } else if (!strcmp(member, "UnregisterAgent")) {
            agent_owner[0] = 0;
            fprintf(stderr, "fake: agent unregistered\n");
        }
        r = dbus_message_new_method_return(m);
    } else if (!strcmp(path, AD) && !strcmp(iface, "org.bluez.Adapter1")) {
        if (!strcmp(member, "StartDiscovery")) {
            if (!discovering) {
                discovering = 1;
                discover_at = now_ms() + 300;
                emit_changed_b(AD, "org.bluez.Adapter1", "Discovering", 1);
            }
            fprintf(stderr, "fake: discovery on\n");
        } else if (!strcmp(member, "StopDiscovery")) {
            if (discovering) {
                discovering = 0;
                emit_changed_b(AD, "org.bluez.Adapter1", "Discovering", 0);
            }
            fprintf(stderr, "fake: discovery off\n");
        } else if (!strcmp(member, "RemoveDevice")) {
            const char *p = NULL;
            dbus_message_get_args(m, NULL, DBUS_TYPE_OBJECT_PATH, &p, DBUS_TYPE_INVALID);
            int i = p ? dev_of_path(p) : -1;
            if (i < 0 || !devs[i].present) {
                r = dbus_message_new_error(m, "org.bluez.Error.DoesNotExist", "Does Not Exist");
            } else {
                hid_remove(i);
                stream_set(i, 0);
                devs[i].present = devs[i].paired = devs[i].trusted = devs[i].connected = 0;
                store_remove(i);
                emit_removed(i);
            }
        }
        if (!r) r = dbus_message_new_method_return(m);
    } else if (!strcmp(iface, "org.freedesktop.DBus.Properties") && !strcmp(member, "Set")) {
        int i = dev_of_path(path);
        DBusMessageIter it, var;
        const char *ifc, *key;
        dbus_bool_t v = 0;
        if (i < 0 || !devs[i].present) {
            r = dbus_message_new_error(m, "org.freedesktop.DBus.Error.UnknownObject", "no");
        } else {
            dbus_message_iter_init(m, &it);
            dbus_message_iter_get_basic(&it, &ifc);
            dbus_message_iter_next(&it);
            dbus_message_iter_get_basic(&it, &key);
            dbus_message_iter_next(&it);
            dbus_message_iter_recurse(&it, &var);
            if (!strcmp(key, "Trusted") && dbus_message_iter_get_arg_type(&var) == DBUS_TYPE_BOOLEAN) {
                dbus_message_iter_get_basic(&var, &v);
                devs[i].trusted = v;
                dev_changed(i, "Trusted", v);
            }
            r = dbus_message_new_method_return(m);
        }
    } else if (!strcmp(iface, "org.bluez.Device1")) {
        int i = dev_of_path(path);
        if (i < 0 || !devs[i].present) r = dbus_message_new_error(m, "org.freedesktop.DBus.Error.UnknownObject", "no");
        else r = device_call(m, i);
        if (!r) return DBUS_HANDLER_RESULT_HANDLED;
    } else {
        return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    }
    dbus_connection_send(c, r, NULL);
    dbus_message_unref(r);
    return DBUS_HANDLER_RESULT_HANDLED;
}

static void on_sig(int s) {
    if (s == SIGUSR1) sig1 = 1;
    else if (s == SIGUSR2) sig2 = 1;
    else if (s == SIGHUP) sighup = 1;
    else quit_flag = 1;
}

int main(void) {
    DBusError err;
    int i;
    sysfs = getenv("FAKE_BLUEZ_SYSFS");
    no_hid = getenv("FAKE_NO_HID") && !strcmp(getenv("FAKE_NO_HID"), "1");
    more = getenv("FAKE_MORE") && !strcmp(getenv("FAKE_MORE"), "1");
    with_audio = getenv("FAKE_AUDIO") && !strcmp(getenv("FAKE_AUDIO"), "1");
    avrcp_volume = getenv("FAKE_AVRCP_VOLUME") && !strcmp(getenv("FAKE_AVRCP_VOLUME"), "1");
    audio_away = getenv("FAKE_AUDIO_AWAY");
    signal(SIGHUP, on_sig);
    store = getenv("FAKE_BLUEZ_STORE");
    if (!store) store = "/var/lib/bluetooth";
    signal(SIGUSR1, on_sig);
    signal(SIGUSR2, on_sig);
    signal(SIGTERM, on_sig);
    dbus_error_init(&err);
    bus = dbus_bus_get_private(DBUS_BUS_SYSTEM, &err);
    if (!bus) {
        fprintf(stderr, "fake: no bus: %s\n", err.message);
        return 1;
    }
    store_load();
    dbus_connection_add_filter(bus, handler, NULL, NULL);
    if (dbus_bus_request_name(bus, "org.bluez", DBUS_NAME_FLAG_DO_NOT_QUEUE, &err) != DBUS_REQUEST_NAME_REPLY_PRIMARY_OWNER) {
        fprintf(stderr, "fake: name: %s\n", err.message);
        return 1;
    }
    dbus_bus_add_match(bus, "type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluealsa'",
                       NULL);
    endpoint = dbus_bus_name_has_owner(bus, "org.bluealsa", NULL);
    fprintf(stderr, "fake: up\n");
    while (!quit_flag) {
        struct pollfd p;
        int fd;
        dbus_connection_get_unix_fd(bus, &fd);
        p.fd = fd;
        p.events = POLLIN;
        poll(&p, 1, 50);
        dbus_connection_read_write(bus, 0);
        while (dbus_connection_dispatch(bus) == DBUS_DISPATCH_DATA_REMAINS) {}
        if (discovering && discover_at && now_ms() >= discover_at) {
            discover_at = 0;
            for (i = 0; i < NDEV; i++) {
                if (devs[i].present || (devs[i].extra && !more) || (devs[i].audio && !with_audio)) continue;
                devs[i].present = 1;
                emit_added(i);
            }
        }
        if (sig1) {
            sig1 = 0;
            fprintf(stderr, "fake: adapter away and back\n");
            for (i = 0; i < NDEV; i++)
                if (devs[i].present) {
                    hid_remove(i);
                    stream_set(i, 0);
                    emit_removed(i);
                    devs[i].present = devs[i].connected = 0;
                }
            emit_removed(-1);
            dbus_connection_flush(bus);
            usleep(200000);
            discovering = 0;
            store_load();
            emit_added(-1);
            for (i = 0; i < NDEV; i++)
                if (devs[i].present) emit_added(i);
        }
        if (sig2) {
            sig2 = 0;
            for (i = 0; i < NDEV; i++)
                if (devs[i].paired && devs[i].present && !devs[i].connected) {
                    devs[i].connected = 1;
                    dev_changed(i, "Connected", 1);
                    hid_soon(i);
                }
        }
        for (i = 0; i < NDEV; i++)
            if (devs[i].hid_at && now_ms() >= devs[i].hid_at) hid_add(i);
        for (i = 0; i < NDEV; i++)
            if (devs[i].stream_at && now_ms() >= devs[i].stream_at) {
                devs[i].stream_at = 0;
                /* No endpoint without BlueALSA's service: the device's A2DP set-up fails. */
                if (devs[i].connected && endpoint) stream_set(i, 1);
                else fprintf(stderr, "fake: stream refused %d\n", i);
            }
        if (sighup) {
            sighup = 0;
            for (i = 0; i < NDEV; i++)
                if (devs[i].audio && devs[i].connected) {
                    stream_set(i, 0);
                    devs[i].connected = 0;
                    dev_changed(i, "Connected", 0);
                }
        }
        dbus_connection_flush(bus);
    }
    for (i = 0; i < NDEV; i++) hid_remove(i);
    return 0;
}
