/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ppupdate: checks, downloads and installs a signed system update. Install writes the update from a
 * file on GAMES into the other system partition, then sets that partition's trial start in the boot
 * control record (through ppbootctl).
 * Written here; Monocypher (Ed25519 verify) and zstd
 * (decompression) are linked in unchanged (THIRD_PARTY.md).
 *
 * Commands (stdout: exactly the lines below; messages on stderr):
 *
 *   ppupdate check [GAMES_DIR]     one line: found VERSION PATH | none | current | invalid | device |
 *                                  reflash (GAMES_DIR default /mnt/games; files in its Update folder)
 *   ppupdate install PATH          progress N (0-100) lines, then ready, or one line
 *                                  error invalid|device|reflash|none|failed
 *   ppupdate done [GAMES_DIR]      after a trial start was marked good: removes the update files that
 *                                  verify, are for this device and hold the running version;
 *                                  one line: removed N
 *   ppupdate online --channel CHANNEL [GAMES_DIR]
 *                                  fetches and verifies the channel's signed index; one line:
 *                                  available VERSION BYTES | current | error connect|invalid|reflash
 *   ppupdate download --channel CHANNEL [GAMES_DIR]
 *                                  fetches the index again, then this device's update file into
 *                                  GAMES/Update (resuming a partial download): progress N (0-100)
 *                                  lines, then done PATH, or current, or
 *                                  error connect|nospace|invalid|reflash|failed
 *
 * CHANNEL is stable or beta (no other word): the index at UPDATE_STABLE or UPDATE_BETA.
 *
 * "device": the file is for another device or chip. "reflash": it is for this device, but the card
 * does not take it (card layout, loader capabilities, system partition size): a new card image is
 * needed.
 *
 * Exit codes: 0 found, none, current, available, ready, done or removed; 1 usage; 2 invalid, device,
 * reflash, connect, nospace, or install's none; 3 failed (I/O, written data that does not read back,
 * the boot control record refused). Stopped by SIGTERM, SIGINT or SIGHUP, online and download end
 * the download program first and keep the partial file; the signal then ends ppupdate.
 *
 * The update file: a text header of at most HEADER_MAX bytes, then the zstd payload:
 *   PPUPDATE 1
 *   format=1                       version=MAJOR.MINOR.PATCH  sequence=<derived from the version>
 *   devices=<name>[,<name>...]     chip=<name>              layout=<card layout>
 *   loader=<capability>[,...]      compression=zstd         payload_bytes=N
 *   payload_sha256=<hex>           system_bytes=N           system_sha256=<hex>
 *   build_id=<id>
 *   sig=<public key hex> <Ed25519 signature hex>
 *   (an empty line)
 * one key per line in this order. The signature covers every byte before the sig= line; the key
 * must be listed in /etc/paperplane-update-keys (one "HEX NAME" per line).
 *
 * Facts: the running system's /etc/paperplane-release (VERSION, SEQUENCE, DEVICE, CHIP), the
 * card's BOOT/card.txt (LAYOUT, LOADER_CAPS; read from BOOT's FAT32 through the card's device,
 * never mounted), the card and the running slot from root= on the kernel command line, the
 * partitions from the card's MBR, the record from ppbootctl show.
 *
 * Install: everything is checked again (the check is never trusted), then the payload is read
 * once from the open file, hashed, decompressed and written to the other slot's offset on the
 * whole-disk device, bypassing the page cache, with a data sync every SYNC_EVERY bytes (each
 * progress line follows a sync). The slot is read back bypassing the cache and hashed; then the
 * slot's ext4 label is written, then ppbootctl trial. Until that last write the record still names
 * the running system, so a power cut at any point before it starts the running system again.
 *
 * Online: /etc/paperplane-release names each channel's index (UPDATE_STABLE, UPDATE_BETA) and the
 * prefix of every update file's folder (UPDATE_FILES, ending in "/"). The index is a signed text
 * file, at most INDEX_MAX bytes, with the same trust and signature rules:
 *   PPINDEX 2
 *   format=2   version=MAJOR.MINOR.PATCH   sequence=<derived>   layout=<card layout>   loader=<caps>
 *   base=<URL of the folder that holds the update files>
 *   file=<device> paperplane-<device>-<version>.update <bytes> <sha256>   (one or more, sorted)
 *   sig=<public key hex> <Ed25519 signature hex>
 *   (an empty line)
 * The index holds no channel: both channels serve the same signed bytes. base is UPDATE_FILES
 * followed by one path segment (a release's own folder); the update file's URL is base/<name>.
 * Both are fetched with /usr/bin/curl, run without a shell and with a fixed environment: https only
 * (redirects included), the system's CA bundle; http only for a development version (0.0.N). A
 * version older than or the same as the running one is never offered: "current".
 *
 * PPUPDATE_ROOT (unset on the device) is a prefix for every path the program opens: tests point it at
 * a folder holding etc/, proc/, run/, usr/sbin/ppbootctl, usr/bin/curl and dev/<card> (a disk image
 * file).
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/prctl.h>
#endif

#include "monocypher-ed25519.h"
#include "sha256.h"
#include "zstd.h"

#define HEADER_MAX 4096
#define MAGIC_LINE "PPUPDATE 1\n"
#define VALUE_MAX 200
#define PATH_MAX_LEN 4096
#define DEV_MAX 256			/* the card's device path from root= */
#define GAMES_MAX 1024			/* the GAMES folder's path */
#define NAME_MAX_LEN 256
#define SMALL_FILE_MAX 4096
#define SECTOR 512u
#define ALIGN 4096u
#define CHUNK (1u << 20)		/* one write or read of the slot */
#define IN_CHUNK (128u << 10)		/* one read of the payload */
#define SYNC_EVERY (8u << 20)		/* bytes written between data syncs */
#define FIRST_PART_SECTOR 32768u	/* every partition of layout 1 starts after the loader range */
#define WINDOW_LOG_MAX 26		/* zstd window limit: 64 MiB; a frame asking for more is invalid */
#define TRIAL_TRIES "1"
#define VERSION_MAX 11			/* 999.999.999 */
#define RELEASE_SEQ_MIN 1000u		/* 0.1.0: every 0.0.N development version sorts below */
#define CARD_NAME "CARD    TXT"	/* BOOT/card.txt as an 8.3 directory entry */
#define FAT_ROOT_MAX_CLUSTERS 4096u	/* a root directory longer than this is not BOOT's */
#define INDEX_MAX 16384			/* the index file's size limit */
#define INDEX_MAGIC "PPINDEX 2\n"
#define INDEX_NAME "paperplane.index"	/* the fetched index's file name in its private folder */
#define URL_MAX 512
#define CURL "/usr/bin/curl"
#define CA_BUNDLE "/etc/ssl/certs/ca-certificates.crt"
#define SPACE_MARGIN (1u << 20)		/* free space kept on GAMES beyond the download */
#define TICK_NS 25000000L		/* how often a running download program is looked at */
#define PROGRESS_TICKS 10		/* the partial file's size is read every 10 ticks (250 ms) */
#define ATTEMPTS 3			/* downloads per run, while each one adds bytes */
#define CURL_WRITE_ERROR 23		/* curl's exit codes (curl's libcurl-errors) */
#define CURL_RANGE_ERROR 33
#define CURL_TOO_LARGE 63

/* ext4 superblock fields (at 1024 bytes into the slot) */
#define SB_OFFSET 1024u
#define SB_MAGIC_AT 0x38u
#define SB_RO_COMPAT_AT 0x64u
#define SB_LABEL_AT 0x78u
#define SB_LABEL_LEN 16u
#define EXT4_MAGIC 0xEF53u
#define RO_COMPAT_METADATA_CSUM 0x400u

enum result {
	RES_OK, RES_NONE, RES_INVALID, RES_DEVICE, RES_FAILED, RES_REFLASH, RES_CONNECT, RES_NOSPACE,
	RES_CURRENT,
};
static const char *const result_word[] = {
	"ok", "none", "invalid", "device", "failed", "reflash", "connect", "nospace", "current",
};

static const char *root_prefix = "";

struct manifest {
	char version[16];
	uint64_t seq;
	char devices[VALUE_MAX + 1];
	char chip[VALUE_MAX + 1];
	char layout[VALUE_MAX + 1];
	char loader[VALUE_MAX + 1];
	uint64_t payload_bytes;
	uint8_t payload_sha[32];
	uint64_t system_bytes;
	uint8_t system_sha[32];
	uint8_t pub[32];
	uint8_t sig[64];
	size_t header_len;
};

struct facts {
	int release_ok;
	char version[16];
	uint64_t seq;
	char device[VALUE_MAX + 1];
	char chip[VALUE_MAX + 1];
	char url_stable[URL_MAX];	/* UPDATE_STABLE, UPDATE_BETA, UPDATE_FILES: empty when not set */
	char url_beta[URL_MAX];
	char url_files[URL_MAX];
	int card_ok;
	char layout[VALUE_MAX + 1];
	char caps[VALUE_MAX + 1];
	int disk_ok;
	char disk[DEV_MAX];		/* as on the command line (/dev/mmcblk0) */
	unsigned int running;		/* 2 or 4 */
};

#ifdef PPUPDATE_TEST_HOOKS
/* Host tests only: PPUPDATE_TEST_CUT=N ends the program at the Nth write boundary, as a power
 * cut there would; the boundaries passed are counted on stderr at a normal end.
 * PPUPDATE_TEST_FREE=N replaces GAMES' free space in bytes. */
static long cut_at, boundaries;
static void boundary(void)
{
	if (cut_at && ++boundaries == cut_at)
		_exit(99);
	if (!cut_at)
		boundaries++;
}
#else
static inline void boundary(void)
{
}
#endif

static void msg(const char *fmt, const char *a, const char *b)
{
	fprintf(stderr, "ppupdate: ");
	fprintf(stderr, fmt, a, b);
	fputc('\n', stderr);
}

static void path_of(char *out, const char *abs)
{
	if (snprintf(out, PATH_MAX_LEN, "%s%s", root_prefix, abs) >= PATH_MAX_LEN)
		out[0] = 0;
}

/* ------------------------------------------------------------------------- small helpers --- */

static uint32_t le16(const uint8_t *p)
{
	return (uint32_t)p[0] | (uint32_t)p[1] << 8;
}

static uint32_t le32(const uint8_t *p)
{
	return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static int hex_decode(const char *s, size_t len, uint8_t *out)
{
	size_t i;

	for (i = 0; i < len * 2; i++) {
		int c = s[i], v;

		if (c >= '0' && c <= '9')
			v = c - '0';
		else if (c >= 'a' && c <= 'f')
			v = c - 'a' + 10;
		else
			return -1;
		if (i & 1)
			out[i / 2] = (uint8_t)(out[i / 2] | v);
		else
			out[i / 2] = (uint8_t)(v << 4);
	}
	return 0;
}

/* A decimal number without sign or leading zeros, at most 2^62. */
static int parse_u64(const char *s, uint64_t *out)
{
	uint64_t v = 0;

	if (!s[0] || (s[0] == '0' && s[1]) || strlen(s) > 19)
		return -1;
	for (; *s; s++) {
		if (*s < '0' || *s > '9')
			return -1;
		v = v * 10 + (uint64_t)(*s - '0');
	}
	if (v > ((uint64_t)1 << 62))
		return -1;
	*out = v;
	return 0;
}

/*
 * MAJOR.MINOR.PATCH, each 0-999 without leading zeros; the sequence is MAJOR*1000000 + MINOR*1000 + PATCH.
 * 0.0.N (N 1-999) is a development build, any other version a release (sequence RELEASE_SEQ_MIN and up);
 * 0.0.0 is no version.
 */
static int version_seq(const char *v, uint64_t *seq)
{
	uint64_t part[3] = {0, 0, 0};
	size_t i, digits = 0, n = 0;

	if (strlen(v) > VERSION_MAX)
		return -1;
	for (i = 0;; i++) {
		if (v[i] >= '0' && v[i] <= '9') {
			if (digits == 3 || (digits == 1 && part[n] == 0))
				return -1;	/* more than 3 digits, or a leading zero */
			part[n] = part[n] * 10 + (uint64_t)(v[i] - '0');
			digits++;
		} else if ((v[i] == '.' && n < 2) || (!v[i] && n == 2)) {
			if (!digits)
				return -1;
			if (!v[i])
				break;
			n++;
			digits = 0;
		} else {
			return -1;
		}
	}
	*seq = part[0] * 1000000u + part[1] * 1000u + part[2];
	return *seq ? 0 : -1;
}

/* name appears in the comma-separated list */
static int in_list(const char *list, const char *name)
{
	size_t n = strlen(name);
	const char *p = list;

	if (!n)
		return 0;
	while (*p) {
		const char *end = strchr(p, ',');
		size_t len = end ? (size_t)(end - p) : strlen(p);

		if (len == n && !memcmp(p, name, n))
			return 1;
		if (!end)
			break;
		p = end + 1;
	}
	return 0;
}

/* Every item of a non-empty comma list matches [a-z0-9_-]+. */
static int valid_list(const char *list)
{
	const char *p = list;
	int need = 1;

	for (; *p; p++) {
		if (*p == ',') {
			if (need)
				return -1;
			need = 1;
		} else if (islower((unsigned char)*p) || isdigit((unsigned char)*p) || *p == '-' || *p == '_') {
			need = 0;
		} else {
			return -1;
		}
	}
	return need ? -1 : 0;
}

static ssize_t read_small(const char *path, char *buf, size_t size)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	ssize_t n;

	if (fd < 0)
		return -1;
	n = read(fd, buf, size - 1);
	close(fd);
	if (n < 0)
		return -1;
	buf[n] = 0;
	return n;
}

/* KEY=VALUE from a small text file (CR, surrounding quotes and spaces dropped); 0 when found. */
static int kv_get(const char *text, const char *key, char *out, size_t size)
{
	size_t klen = strlen(key);
	const char *line = text;

	while (*line) {
		const char *end = strchr(line, '\n');
		size_t len = end ? (size_t)(end - line) : strlen(line);

		if (len > klen && !memcmp(line, key, klen) && line[klen] == '=') {
			const char *v = line + klen + 1;
			size_t vlen = len - klen - 1;

			while (vlen && (v[vlen - 1] == '\r' || v[vlen - 1] == ' '))
				vlen--;
			if (vlen >= 2 && (v[0] == '\'' || v[0] == '"') && v[vlen - 1] == v[0]) {
				v++;
				vlen -= 2;
			}
			if (!vlen || vlen >= size)
				return -1;
			memcpy(out, v, vlen);
			out[vlen] = 0;
			return 0;
		}
		if (!end)
			break;
		line = end + 1;
	}
	return -1;
}

/* ------------------------------------------------------------------------------- facts --- */

static void load_release(struct facts *f)
{
	char path[PATH_MAX_LEN], text[SMALL_FILE_MAX], seq[24];
	uint64_t derived;

	path_of(path, "/etc/paperplane-release");
	f->release_ok = 0;
	if (read_small(path, text, sizeof text) < 0) {
		msg("%s: %s", path, strerror(errno));
		return;
	}
	if (kv_get(text, "VERSION", f->version, sizeof f->version) || kv_get(text, "SEQUENCE", seq, sizeof seq) ||
	    kv_get(text, "DEVICE", f->device, sizeof f->device) || kv_get(text, "CHIP", f->chip, sizeof f->chip) ||
	    parse_u64(seq, &f->seq) || version_seq(f->version, &derived) || derived != f->seq) {
		msg("%s: %s", path, "VERSION, SEQUENCE, DEVICE or CHIP missing or not valid");
		return;
	}
	if (kv_get(text, "UPDATE_STABLE", f->url_stable, sizeof f->url_stable))
		f->url_stable[0] = 0;
	if (kv_get(text, "UPDATE_BETA", f->url_beta, sizeof f->url_beta))
		f->url_beta[0] = 0;
	if (kv_get(text, "UPDATE_FILES", f->url_files, sizeof f->url_files))
		f->url_files[0] = 0;
	f->release_ok = 1;
}

/* The card's whole-disk device and the running slot, from root=<disk>p<2|4> (an absolute path). */
static void load_cmdline(struct facts *f)
{
	char path[PATH_MAX_LEN], line[SMALL_FILE_MAX], *word, *save = NULL;

	path_of(path, "/proc/cmdline");
	f->disk_ok = 0;
	if (read_small(path, line, sizeof line) < 0)
		return;
	for (word = strtok_r(line, " \t\n", &save); word; word = strtok_r(NULL, " \t\n", &save)) {
		const char *p;
		size_t len;

		if (strncmp(word, "root=/", 6))
			continue;
		p = word + 5;
		len = strlen(p);
		f->disk_ok = 0;
		if (len < 4 || len >= sizeof f->disk || p[len - 2] != 'p' || (p[len - 1] != '2' && p[len - 1] != '4'))
			continue;
		memcpy(f->disk, p, len - 2);
		f->disk[len - 2] = 0;
		f->running = (unsigned int)(p[len - 1] - '0');
		f->disk_ok = 1;
	}
	if (!f->disk_ok)
		msg("%s: %s", path, "no root=<disk>p<2|4>");
}

/* The mount point (unescaped, without the prefix) of device dev in /proc/mounts; 0 when mounted. */
static int mount_point(const char *dev, char *out, size_t size)
{
	char path[PATH_MAX_LEN], line[PATH_MAX_LEN];
	FILE *fh;
	int found = -1;

	path_of(path, "/proc/mounts");
	fh = fopen(path, "re");
	if (!fh)
		return -1;
	while (found < 0 && fgets(line, sizeof line, fh)) {
		char *sp = strchr(line, ' '), *mp, *end;
		size_t o = 0;

		if (!sp)
			continue;
		*sp = 0;
		if (strcmp(line, dev))
			continue;
		mp = sp + 1;
		end = strchr(mp, ' ');
		if (!end)
			continue;
		*end = 0;
		/* /proc/mounts writes space, tab, newline and backslash as \ooo */
		while (*mp && o + 1 < size) {
			if (mp[0] == '\\' && mp[1] >= '0' && mp[1] <= '7' && mp[2] >= '0' && mp[2] <= '7' &&
			    mp[3] >= '0' && mp[3] <= '7') {
				out[o++] = (char)((mp[1] - '0') * 64 + (mp[2] - '0') * 8 + (mp[3] - '0'));
				mp += 4;
			} else {
				out[o++] = *mp++;
			}
		}
		out[o] = 0;
		found = 0;
	}
	fclose(fh);
	return found;
}

/*
 * BOOT's FAT32 (MBR entry 1), read through the whole-disk device; never mounted, so the logger's
 * read-write mount of BOOT is never refused and BOOT's mount state does not matter. Every field
 * is checked; anything unexpected means no card facts.
 */
struct fat {
	int fd;
	uint64_t part;		/* the partition's byte offset */
	uint64_t fat;		/* the first FAT's byte offset */
	uint64_t data;		/* cluster 2's byte offset */
	uint32_t cluster_bytes;
	uint32_t last;		/* the highest valid cluster number */
};

static int fat_read(const struct fat *v, uint64_t off, void *buf, size_t len)
{
	ssize_t n = pread(v->fd, buf, len, (off_t)off);

	return n == (ssize_t)len ? 0 : -1;
}

/* The cluster after c in its chain: 0 at the chain's end, -1 when the entry is not valid. */
static int64_t fat_next(const struct fat *v, uint32_t c)
{
	uint8_t e[4];
	uint32_t next;

	if (fat_read(v, v->fat + (uint64_t)c * 4, e, sizeof e))
		return -1;
	next = le32(e) & 0x0FFFFFFFu;
	if (next >= 0x0FFFFFF8u)
		return 0;
	if (next < 2 || next > v->last)
		return -1;
	return next;
}

static int fat_open(struct fat *v, int fd)
{
	uint8_t s[SECTOR];
	uint32_t start, sectors, spc, reserved, fats, fat_sectors, total, data;

	v->fd = fd;
	if (fat_read(v, 0, s, sizeof s) || s[510] != 0x55 || s[511] != 0xAA)
		return -1;
	if (s[446 + 4] != 0x0B && s[446 + 4] != 0x0C)
		return -1;
	start = le32(s + 446 + 8);
	sectors = le32(s + 446 + 12);
	if (!start || !sectors)
		return -1;
	v->part = (uint64_t)start * SECTOR;
	if (fat_read(v, v->part, s, sizeof s) || s[510] != 0x55 || s[511] != 0xAA)
		return -1;
	spc = s[13];
	reserved = le16(s + 14);
	fats = s[16];
	total = le16(s + 19) ? le16(s + 19) : le32(s + 32);	/* mformat uses the 16-bit field when it fits */
	fat_sectors = le32(s + 36);
	/* FAT32's form: 512-byte sectors, no fixed root directory, no 16-bit FAT size */
	if (le16(s + 11) != SECTOR || !spc || (spc & (spc - 1)) || !reserved || fats < 1 || fats > 2 ||
	    le16(s + 17) || le16(s + 22) || !fat_sectors || !total || total > sectors)
		return -1;
	data = reserved + fats * fat_sectors;
	if (data >= total || (total - data) / spc < 1)
		return -1;
	v->fat = v->part + (uint64_t)reserved * SECTOR;
	v->data = v->part + (uint64_t)data * SECTOR;
	v->cluster_bytes = spc * SECTOR;
	v->last = (total - data) / spc + 1;
	/* the FAT must hold an entry for every cluster */
	if ((uint64_t)fat_sectors * SECTOR / 4 < (uint64_t)v->last + 1)
		return -1;
	return le32(s + 44) >= 2 && le32(s + 44) <= v->last ? (int)0 : -1;
}

/* card.txt's text (at most size - 1 bytes) from BOOT; 0, or -1 when BOOT or the file is not readable. */
static int read_card_fat(const char *disk, char *text, size_t size)
{
	struct fat v;
	uint8_t boot[SECTOR], *buf = NULL;
	uint32_t c, file = 0, len = 0, got = 0, steps;
	int found = 0, done = 0, r = -1;
	int64_t next;
	int fd = open(disk, O_RDONLY | O_CLOEXEC);

	if (fd < 0)
		return -1;
	if (fat_open(&v, fd) || fat_read(&v, v.part, boot, sizeof boot))
		goto out;
	buf = malloc(v.cluster_bytes);
	if (!buf)
		goto out;
	/* the root directory: its chain, entry by entry, up to the end marker */
	for (c = le32(boot + 44), steps = 0; !done; steps++) {
		uint32_t i;

		if (steps >= FAT_ROOT_MAX_CLUSTERS || fat_read(&v, v.data + (uint64_t)(c - 2) * v.cluster_bytes, buf,
							       v.cluster_bytes))
			goto out;
		for (i = 0; i < v.cluster_bytes && !done; i += 32) {
			const uint8_t *e = buf + i;
			uint32_t k;

			if (!e[0]) {
				done = 1;
				break;
			}
			/* deleted, long-name part, volume label, folder */
			if (e[0] == 0xE5 || (e[11] & 0x3F) == 0x0F || (e[11] & 0x18))
				continue;
			for (k = 0; k < 11 && toupper(e[k]) == (unsigned char)CARD_NAME[k]; k++)
				;
			if (k == 11) {
				file = le16(e + 20) << 16 | le16(e + 26);
				len = le32(e + 28);
				found = done = 1;
			}
		}
		if (done)
			break;
		next = fat_next(&v, c);
		if (next <= 0)
			break;	/* the directory ends with its chain */
		c = (uint32_t)next;
	}
	if (!found || len >= size || (len && (file < 2 || file > v.last)))
		goto out;
	/* the file: its chain, as many clusters as its length needs */
	for (c = file; got < len;) {
		uint32_t take = len - got < v.cluster_bytes ? len - got : v.cluster_bytes;

		if (fat_read(&v, v.data + (uint64_t)(c - 2) * v.cluster_bytes, text + got, take))
			goto out;
		got += take;
		if (got < len) {
			next = fat_next(&v, c);
			if (next <= 0)
				goto out;
			c = (uint32_t)next;
		}
	}
	text[len] = 0;
	r = 0;
out:
	free(buf);
	close(fd);
	return r;
}

/* BOOT's card.txt: missing or unreadable leaves card_ok 0 (no file is for this device; nothing is written). */
static void load_card(struct facts *f)
{
	char disk[PATH_MAX_LEN], text[SMALL_FILE_MAX];

	f->card_ok = 0;
	if (!f->disk_ok)
		return;
	path_of(disk, f->disk);
	if (read_card_fat(disk, text, sizeof text)) {
		msg("%s: %s", disk, "BOOT/card.txt not readable");
		return;
	}
	if (kv_get(text, "LAYOUT", f->layout, sizeof f->layout) ||
	    kv_get(text, "LOADER_CAPS", f->caps, sizeof f->caps)) {
		msg("%s: %s", "card.txt", "LAYOUT or LOADER_CAPS missing");
		return;
	}
	f->card_ok = 1;
}

/* ---------------------------------------------------------------------------- the file --- */

static const char *const header_keys[] = {
	"format", "version", "sequence", "devices", "chip", "layout", "loader", "compression",
	"payload_bytes", "payload_sha256", "system_bytes", "system_sha256", "build_id",
};
#define HEADER_KEYS (sizeof header_keys / sizeof header_keys[0])

static int trusted(const uint8_t pub[32])
{
	char path[PATH_MAX_LEN], text[16384];
	const char *line;

	path_of(path, "/etc/paperplane-update-keys");
	if (read_small(path, text, sizeof text) < 0) {
		msg("%s: %s", path, strerror(errno));
		return 0;
	}
	for (line = text; *line;) {
		const char *end = strchr(line, '\n');
		size_t len = end ? (size_t)(end - line) : strlen(line);
		uint8_t key[32];

		if (len >= 64 && (len == 64 || line[64] == ' ' || line[64] == '\r') && !hex_decode(line, 32, key) &&
		    !memcmp(key, pub, 32))
			return 1;
		if (!end)
			break;
		line = end + 1;
	}
	return 0;
}

/* The header of the open file fd: RES_OK with m filled, or RES_INVALID. */
static enum result read_header(int fd, const char *name, struct manifest *m)
{
	char buf[HEADER_MAX + 1], values[HEADER_KEYS][VALUE_MAX + 1];
	const char *p = buf, *end;
	size_t signed_len, i;
	ssize_t n = pread(fd, buf, HEADER_MAX, 0);
	struct stat st;
	uint64_t check;

	memset(m, 0, sizeof *m);
	if (n < (ssize_t)strlen(MAGIC_LINE) || fstat(fd, &st) || !S_ISREG(st.st_mode)) {
		msg("%s: %s", name, "not an update file");
		return RES_INVALID;
	}
	buf[n] = 0;	/* text is parsed up to the first NUL: the payload's bytes may hold one */
	if (strncmp(buf, MAGIC_LINE, strlen(MAGIC_LINE))) {
		msg("%s: %s", name, "not an update file");
		return RES_INVALID;
	}
	p += strlen(MAGIC_LINE);
	for (i = 0; i < HEADER_KEYS; i++) {
		size_t klen = strlen(header_keys[i]), vlen;
		const char *v;

		end = strchr(p, '\n');
		if (!end || strncmp(p, header_keys[i], klen) || p[klen] != '=') {
			msg("%s: header line %s missing or out of order", name, header_keys[i]);
			return RES_INVALID;
		}
		v = p + klen + 1;
		vlen = (size_t)(end - v);
		if (!vlen || vlen > VALUE_MAX) {
			msg("%s: header value %s empty or too long", name, header_keys[i]);
			return RES_INVALID;
		}
		memcpy(values[i], v, vlen);
		values[i][vlen] = 0;
		for (v = values[i]; *v; v++)
			if (*v <= ' ' || *v > '~') {
				msg("%s: header value %s not printable", name, header_keys[i]);
				return RES_INVALID;
			}
		p = end + 1;
	}
	signed_len = (size_t)(p - buf);
	/* sig=<64 hex> <128 hex>\n\n */
	if (strncmp(p, "sig=", 4) || strlen(p) < 4 + 64 + 1 + 128 + 2 || p[4 + 64] != ' ' ||
	    p[4 + 64 + 1 + 128] != '\n' || p[4 + 64 + 1 + 128 + 1] != '\n' || hex_decode(p + 4, 32, m->pub) ||
	    hex_decode(p + 4 + 64 + 1, 64, m->sig)) {
		msg("%s: %s", name, "no signature");
		return RES_INVALID;
	}
	m->header_len = signed_len + 4 + 64 + 1 + 128 + 2;
	if (!trusted(m->pub)) {
		msg("%s: %s", name, "signed with a key this system does not trust");
		return RES_INVALID;
	}
	if (crypto_ed25519_check(m->sig, m->pub, (const uint8_t *)buf, signed_len)) {
		msg("%s: %s", name, "signature not valid");
		return RES_INVALID;
	}
	/* signed: now the values can be trusted to be what the signer wrote; still check every one */
	if (strcmp(values[0], "1") || strcmp(values[7], "zstd") || strlen(values[1]) >= sizeof m->version ||
	    version_seq(values[1], &check) || parse_u64(values[2], &m->seq) || check != m->seq ||
	    valid_list(values[3]) || valid_list(values[4]) || strchr(values[4], ',') || valid_list(values[5]) ||
	    strchr(values[5], ',') ||
	    valid_list(values[6]) || parse_u64(values[8], &m->payload_bytes) || strlen(values[9]) != 64 ||
	    hex_decode(values[9], 32, m->payload_sha) || parse_u64(values[10], &m->system_bytes) ||
	    strlen(values[11]) != 64 || hex_decode(values[11], 32, m->system_sha) || !m->system_bytes ||
	    m->system_bytes % ALIGN || !m->payload_bytes) {
		msg("%s: %s", name, "header values not valid");
		return RES_INVALID;
	}
	strcpy(m->version, values[1]);
	strcpy(m->devices, values[3]);
	strcpy(m->chip, values[4]);
	strcpy(m->layout, values[5]);
	strcpy(m->loader, values[6]);
	if ((uint64_t)st.st_size != m->header_len + m->payload_bytes) {
		msg("%s: %s", name, "file size does not match its header");
		return RES_INVALID;
	}
	return RES_OK;
}

/* Whether the card takes a system of this layout and loader capabilities: RES_OK or RES_REFLASH. */
static enum result card_takes(const struct facts *f, const char *layout, const char *loader, const char *name)
{
	const char *p = loader;

	if (!f->card_ok || strcmp(layout, f->layout)) {
		msg("%s: %s", name, "for another card layout");
		return RES_REFLASH;
	}
	while (*p) {
		char cap[VALUE_MAX + 1];
		const char *end = strchr(p, ',');
		size_t len = end ? (size_t)(end - p) : strlen(p);

		memcpy(cap, p, len);
		cap[len] = 0;
		if (!in_list(f->caps, cap)) {
			msg("%s: the card's loader lacks %s", name, cap);
			return RES_REFLASH;
		}
		if (!end)
			break;
		p = end + 1;
	}
	return RES_OK;
}

/* Whether the update is for this device (RES_DEVICE when not) and its card (RES_REFLASH when not). */
static enum result for_this_device(const struct manifest *m, const struct facts *f, const char *name,
				   int need_card)
{
	if (!f->release_ok || !in_list(m->devices, f->device) || strcmp(m->chip, f->chip)) {
		msg("%s: %s", name, "for another device");
		return RES_DEVICE;
	}
	if (!need_card)
		return RES_OK;
	return card_takes(f, m->layout, m->loader, name);
}

/* ------------------------------------------------------------------------------- the card --- */

struct part {
	uint8_t type;
	uint32_t start, sectors;
};

/* The target slot's MBR entry, checked: RES_OK, RES_REFLASH (too small for the system) or RES_FAILED. */
static enum result target_part(const struct facts *f, unsigned int target, uint64_t system_bytes,
			       struct part *t)
{
	char path[PATH_MAX_LEN];
	uint8_t mbr[SECTOR];
	struct part e[4];
	int fd, i;
	off_t disk_bytes;
	ssize_t n;

	path_of(path, f->disk);
	fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0) {
		msg("%s: %s", path, strerror(errno));
		return RES_FAILED;
	}
	n = pread(fd, mbr, sizeof mbr, 0);
	disk_bytes = lseek(fd, 0, SEEK_END);
	close(fd);
	if (n != (ssize_t)sizeof mbr || disk_bytes <= 0 || mbr[510] != 0x55 || mbr[511] != 0xAA) {
		msg("%s: %s", path, "no partition table");
		return RES_FAILED;
	}
	for (i = 0; i < 4; i++) {
		const uint8_t *p = mbr + 446 + 16 * i;

		e[i].type = p[4];
		e[i].start = le32(p + 8);
		e[i].sectors = le32(p + 12);
	}
	*t = e[target - 1];
	if (t->type != 0x83 || !t->sectors || t->start < FIRST_PART_SECTOR ||
	    ((uint64_t)t->start + t->sectors) * SECTOR > (uint64_t)disk_bytes) {
		msg("%s: %s", path, "the other system partition is missing");
		return RES_FAILED;
	}
	for (i = 0; i < 4; i++) {
		if (i == (int)target - 1 || !e[i].type || !e[i].sectors)
			continue;
		if ((uint64_t)e[i].start < (uint64_t)t->start + t->sectors &&
		    (uint64_t)t->start < (uint64_t)e[i].start + e[i].sectors) {
			msg("%s: %s", path, "the other system partition overlaps another one");
			return RES_FAILED;
		}
	}
	if (system_bytes > (uint64_t)t->sectors * SECTOR) {
		msg("%s: %s", path, "the other system partition is too small");
		return RES_REFLASH;
	}
	return RES_OK;
}

/* ppbootctl ARGS...: its exit code (-1 when it could not run), its first output line in out. */
static int bootctl(char *out, size_t size, const char *a1, const char *a2, const char *a3, const char *a4,
		   const char *a5)
{
	char path[PATH_MAX_LEN];
	char *argv[] = {"ppbootctl", (char *)a1, (char *)a2, (char *)a3, (char *)a4, (char *)a5, NULL};
	char *envp[] = {"PATH=/usr/sbin:/usr/bin:/sbin:/bin", NULL};
	int pipefd[2], status;
	size_t got = 0;
	pid_t pid;

	path_of(path, "/usr/sbin/ppbootctl");
	out[0] = 0;
	if (pipe(pipefd))
		return -1;
	fflush(stdout);
	pid = fork();
	if (pid < 0) {
		close(pipefd[0]);
		close(pipefd[1]);
		return -1;
	}
	if (!pid) {
		dup2(pipefd[1], 1);
		close(pipefd[0]);
		close(pipefd[1]);
		execve(path, argv, envp);
		_exit(127);
	}
	close(pipefd[1]);
	for (;;) {
		char spill[256];
		ssize_t n = got < size - 1 ? read(pipefd[0], out + got, size - 1 - got)
					   : read(pipefd[0], spill, sizeof spill);

		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			break;
		if (got < size - 1)
			got += (size_t)n;
	}
	out[got] = 0;
	close(pipefd[0]);
	while (waitpid(pid, &status, 0) < 0)
		if (errno != EINTR)
			return -1;
	if (strchr(out, '\n'))
		*strchr(out, '\n') = 0;
	return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

static long field(const char *line, const char *key)
{
	char pat[32];
	const char *p;

	snprintf(pat, sizeof pat, " %s=", key);
	p = strstr(line, pat);
	if (!p || !isdigit((unsigned char)p[strlen(pat)]))
		return -1;
	return strtol(p + strlen(pat), NULL, 10);
}

/* ------------------------------------------------------------------------- write, read --- */

static int progress_last = -1;

static void progress(int n)
{
	if (n > progress_last) {
		printf("progress %d\n", n);
		progress_last = n;
	}
}

static int open_uncached(const char *path, int flags)
{
#ifdef O_DIRECT
	return open(path, flags | O_DIRECT | O_CLOEXEC);
#else
	int fd = open(path, flags | O_CLOEXEC);

#ifdef F_NOCACHE
	if (fd >= 0)
		fcntl(fd, F_NOCACHE, 1);
#endif
	return fd;
#endif
}

static int write_all(int fd, const uint8_t *buf, size_t len, off_t off)
{
	while (len) {
		ssize_t n = pwrite(fd, buf, len, off);

		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0) {
			if (!n)
				errno = EIO;
			return -1;
		}
		buf += n;
		off += n;
		len -= (size_t)n;
	}
	return 0;
}

static int read_all(int fd, uint8_t *buf, size_t len, off_t off)
{
	while (len) {
		ssize_t n = pread(fd, buf, len, off);

		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0) {
			if (!n)
				errno = EIO;
			return -1;
		}
		buf += n;
		off += n;
		len -= (size_t)n;
	}
	return 0;
}

/* The slot's first block must hold an ext4 superblock whose label can be written without a checksum. */
static int superblock_ok(const uint8_t *block)
{
	const uint8_t *sb = block + SB_OFFSET;

	return (sb[SB_MAGIC_AT] | sb[SB_MAGIC_AT + 1] << 8) == EXT4_MAGIC &&
	       !(le32(sb + SB_RO_COMPAT_AT) & RO_COMPAT_METADATA_CSUM);
}

struct stream {
	int in, out;
	off_t base;		/* the slot's byte offset on the disk */
	uint64_t written, synced;
	uint64_t total;		/* system_bytes */
	struct sha256 sys;
	uint8_t *buf;		/* CHUNK bytes, ALIGN-aligned */
};

/* Writes the first len bytes of s->buf at the stream's position. */
static enum result flush_chunk(struct stream *s, size_t len)
{
	if (!len)
		return RES_OK;
	if (len % ALIGN || s->written + len > s->total) {
		msg("%s: %s", "payload", "decompresses to more than system_bytes");
		return RES_INVALID;
	}
	if (!s->written && !superblock_ok(s->buf)) {
		msg("%s: %s", "payload", "not an ext4 file system this installer can label");
		return RES_INVALID;
	}
	sha256_update(&s->sys, s->buf, len);
	boundary();
	if (write_all(s->out, s->buf, len, s->base + (off_t)s->written)) {
		msg("%s: %s", "write", strerror(errno));
		return RES_FAILED;
	}
	s->written += len;
	if (s->written - s->synced >= SYNC_EVERY || s->written == s->total) {
		if (fdatasync(s->out)) {
			msg("%s: %s", "sync", strerror(errno));
			return RES_FAILED;
		}
		s->synced = s->written;
		progress((int)(s->synced * 80 / s->total));
	}
	return RES_OK;
}

/* Payload -> SHA-256 -> zstd -> the slot. */
static enum result write_slot(struct stream *s, const struct manifest *m)
{
	ZSTD_DCtx *z = ZSTD_createDCtx();
	uint8_t *in = malloc(IN_CHUNK), digest[32];
	uint64_t left = m->payload_bytes;
	off_t at = (off_t)m->header_len;
	struct sha256 pay;
	enum result r = RES_OK;
	size_t ret = 1;
	ZSTD_outBuffer ob = {s->buf, CHUNK, 0};

	if (!z || !in || ZSTD_isError(ZSTD_DCtx_setParameter(z, ZSTD_d_windowLogMax, WINDOW_LOG_MAX))) {
		msg("%s: %s", "zstd", "out of memory");
		r = RES_FAILED;
		goto out;
	}
	sha256_init(&pay);
	sha256_init(&s->sys);
	while (left) {
		size_t want = left < IN_CHUNK ? (size_t)left : IN_CHUNK;
		ZSTD_inBuffer ib = {in, want, 0};

		if (read_all(s->in, in, want, at)) {
			msg("%s: %s", "read", strerror(errno));
			r = RES_FAILED;
			goto out;
		}
		at += (off_t)want;
		left -= want;
		sha256_update(&pay, in, want);
		while (ib.pos < ib.size) {
			ret = ZSTD_decompressStream(z, &ob, &ib);
			if (ZSTD_isError(ret)) {
				msg("%s: %s", "payload", ZSTD_getErrorName(ret));
				r = RES_INVALID;
				goto out;
			}
			if (ob.pos == ob.size) {
				r = flush_chunk(s, ob.pos);
				if (r != RES_OK)
					goto out;
				ob.pos = 0;
			}
		}
	}
	/* all input given: drain what the decoder still holds */
	while (ret) {
		ZSTD_inBuffer ib = {in, 0, 0};
		size_t before = ob.pos;

		ret = ZSTD_decompressStream(z, &ob, &ib);
		if (ZSTD_isError(ret)) {
			msg("%s: %s", "payload", ZSTD_getErrorName(ret));
			r = RES_INVALID;
			goto out;
		}
		if (ob.pos == ob.size) {
			r = flush_chunk(s, ob.pos);
			if (r != RES_OK)
				goto out;
			ob.pos = 0;
		} else if (ret && ob.pos == before) {
			msg("%s: %s", "payload", "ends inside a frame");
			r = RES_INVALID;
			goto out;
		}
	}
	r = flush_chunk(s, ob.pos);
	if (r != RES_OK)
		goto out;
	sha256_final(&pay, digest);
	if (memcmp(digest, m->payload_sha, 32)) {
		msg("%s: %s", "payload", "SHA-256 does not match the header");
		r = RES_INVALID;
		goto out;
	}
	sha256_final(&s->sys, digest);
	if (s->written != s->total || memcmp(digest, m->system_sha, 32)) {
		msg("%s: %s", "system", "size or SHA-256 does not match the header");
		r = RES_INVALID;
	}
out:
	ZSTD_freeDCtx(z);
	free(in);
	return r;
}

/* Reads the slot back, bypassing the page cache, and compares its SHA-256. */
static enum result read_back(const char *disk, off_t base, const struct manifest *m, uint8_t *buf)
{
	struct sha256 h;
	uint8_t digest[32];
	uint64_t done = 0;
	int fd = open_uncached(disk, O_RDONLY);

	if (fd < 0) {
		msg("%s: %s", disk, strerror(errno));
		return RES_FAILED;
	}
	sha256_init(&h);
	while (done < m->system_bytes) {
		size_t len = m->system_bytes - done < CHUNK ? (size_t)(m->system_bytes - done) : CHUNK;

		if (read_all(fd, buf, len, base + (off_t)done)) {
			msg("%s: %s", "read back", strerror(errno));
			close(fd);
			return RES_FAILED;
		}
		sha256_update(&h, buf, len);
		done += len;
		progress(80 + (int)(done * 19 / m->system_bytes));
	}
	close(fd);
	sha256_final(&h, digest);
	if (memcmp(digest, m->system_sha, 32)) {
		msg("%s: %s", "read back", "the written system does not match");
		return RES_FAILED;
	}
	return RES_OK;
}

/* The slot's ext4 label (s_volume_name): SYSTEM-A for slot 2, SYSTEM-B for slot 4. */
static enum result write_label(const char *disk, off_t base, unsigned int target, uint8_t *buf)
{
	uint8_t *back = buf + ALIGN;
	uint8_t *label = buf + SB_OFFSET + SB_LABEL_AT;
	int fd = open_uncached(disk, O_RDWR);

	if (fd < 0) {
		msg("%s: %s", disk, strerror(errno));
		return RES_FAILED;
	}
	if (read_all(fd, buf, ALIGN, base) || !superblock_ok(buf)) {
		msg("%s: %s", "label", "superblock not readable");
		close(fd);
		return RES_FAILED;
	}
	memset(label, 0, SB_LABEL_LEN);
	memcpy(label, target == 2 ? "SYSTEM-A" : "SYSTEM-B", 8);
	boundary();
	errno = 0;
	if (write_all(fd, buf, ALIGN, base) || fdatasync(fd) || read_all(fd, back, ALIGN, base) ||
	    memcmp(buf, back, ALIGN)) {
		msg("%s: %s", "label", errno ? strerror(errno) : "does not read back");
		close(fd);
		return RES_FAILED;
	}
	close(fd);
	return RES_OK;
}

/* ---------------------------------------------------------------------------- commands --- */

static int finish(enum result r)
{
	if (r == RES_OK) {
		printf("ready\n");
		return 0;
	}
	printf("error %s\n", result_word[r]);
	return r == RES_FAILED ? 3 : 2;
}

/* Writes every change waiting on the file system that holds fd (Linux syncfs; elsewhere, as on a host test, every
 * file system). */
static int sync_fs_of(int fd)
{
#ifdef __linux__
	return syncfs(fd);
#else
	(void)fd;
	sync();
	return 0;
#endif
}

static int cmd_install(const char *file)
{
	struct facts f;
	struct manifest m;
	struct part t;
	struct stream s;
	char disk[PATH_MAX_LEN], line[512], dev[DEV_MAX + 8], mnt[PATH_MAX_LEN], run[2], tgt[2];
	unsigned int target;
	enum result r;
	int fd;

	memset(&f, 0, sizeof f);
	fd = open(file, O_RDONLY | O_CLOEXEC);
	if (fd < 0) {
		msg("%s: %s", file, strerror(errno));
		return finish(RES_NONE);
	}
	/* Everything still waiting for write-back on GAMES reaches the card before the long write starts, so that a
	 * power cut during the install leaves the update file and the rest of GAMES as they are now. */
	if (sync_fs_of(fd)) {
		msg("%s: %s", file, strerror(errno));
		r = RES_FAILED;
		goto out;
	}
	r = read_header(fd, file, &m);
	if (r != RES_OK)
		goto out;
	load_release(&f);
	load_cmdline(&f);
	load_card(&f);
	r = for_this_device(&m, &f, file, 1);
	if (r != RES_OK)
		goto out;
	if (!f.disk_ok) {
		r = RES_FAILED;
		goto out;
	}
	if (m.seq <= f.seq) {
		msg("%s: %s", file, "not newer than the running system");
		r = RES_NONE;
		goto out;
	}
	target = f.running == 2 ? 4 : 2;
	r = target_part(&f, target, m.system_bytes, &t);
	if (r != RES_OK)
		goto out;
	snprintf(dev, sizeof dev, "%sp%u", f.disk, target);
	if (!mount_point(dev, mnt, sizeof mnt)) {
		msg("%s: %s", dev, "mounted");
		r = RES_FAILED;
		goto out;
	}
	path_of(disk, f.disk);
	if (bootctl(line, sizeof line, "show", disk, NULL, NULL, NULL) != 0 ||
	    field(line, "good") != (long)f.running || field(line, "trial") != 0) {
		msg("%s: %s", "boot control record", line[0] ? line : "not readable");
		r = RES_FAILED;
		goto out;
	}

	memset(&s, 0, sizeof s);
	s.in = fd;
	s.total = m.system_bytes;
	s.base = (off_t)t.start * SECTOR;
	if (posix_memalign((void **)&s.buf, ALIGN, CHUNK)) {
		r = RES_FAILED;
		goto out;
	}
	s.out = open_uncached(disk, O_WRONLY);
	if (s.out < 0) {
		msg("%s: %s", disk, strerror(errno));
		free(s.buf);
		r = RES_FAILED;
		goto out;
	}
	progress(0);
	r = write_slot(&s, &m);
	if (close(s.out) && r == RES_OK) {
		msg("%s: %s", disk, strerror(errno));
		r = RES_FAILED;
	}
	if (r == RES_OK)
		r = read_back(disk, s.base, &m, s.buf);
	if (r == RES_OK)
		r = write_label(disk, s.base, target, s.buf);
	free(s.buf);
	if (r != RES_OK)
		goto out;
	run[0] = (char)('0' + f.running);
	tgt[0] = (char)('0' + target);
	run[1] = tgt[1] = 0;
	boundary();
	if (bootctl(line, sizeof line, "trial", run, tgt, TRIAL_TRIES, disk) != 0 ||
	    field(line, "trial") != (long)target) {
		msg("%s: %s", "boot control record", line[0] ? line : "refused");
		r = RES_FAILED;
		goto out;
	}
	progress(100);
out:
	close(fd);
#ifdef PPUPDATE_TEST_HOOKS
	if (!cut_at)
		fprintf(stderr, "ppupdate: boundaries=%ld\n", boundaries);
#endif
	return finish(r);
}

/* The candidate files in GAMES_DIR/Update: regular, *.update, not starting with a dot. */
#define CANDIDATES_MAX 64
struct candidate {
	char path[GAMES_MAX + 8 + NAME_MAX_LEN];
	char name[NAME_MAX_LEN];
};

static int list_candidates(const char *games, struct candidate **out, size_t *count)
{
	char dir[GAMES_MAX + 8];
	struct dirent *d;
	DIR *dh;
	size_t n = 0, cap = 0;
	struct candidate *list = NULL;

	snprintf(dir, sizeof dir, "%s/Update", games);
	*out = NULL;
	*count = 0;
	dh = opendir(dir);
	if (!dh)
		return 0;
	while ((d = readdir(dh))) {
		size_t len = strlen(d->d_name);
		struct stat st;

		if (d->d_name[0] == '.' || len < 8 || len >= sizeof list->name ||
		    strcasecmp(d->d_name + len - 7, ".update") || fstatat(dirfd(dh), d->d_name, &st,
									   AT_SYMLINK_NOFOLLOW) ||
		    !S_ISREG(st.st_mode))
			continue;
		if (n == CANDIDATES_MAX)
			break;
		if (n == cap) {
			struct candidate *more = realloc(list, (cap = cap ? cap * 2 : 8) * sizeof *list);

			if (!more)
				break;
			list = more;
		}
		snprintf(list[n].path, sizeof list[n].path, "%s/%s", dir, d->d_name);
		strcpy(list[n].name, d->d_name);
		n++;
	}
	closedir(dh);
	*out = list;
	*count = n;
	return 0;
}

/* GAMES_DIR from the argument, else the device's: 0, or -1 when the path is too long. */
static int games_dir(char *out, const char *arg)
{
	char path[PATH_MAX_LEN];

	if (arg)
		snprintf(path, sizeof path, "%s", arg);
	else
		path_of(path, "/mnt/games");
	if (!path[0] || strlen(path) >= GAMES_MAX)
		return -1;
	strcpy(out, path);
	return 0;
}

static int cmd_check(const char *arg)
{
	char games[GAMES_MAX];
	struct candidate *list;
	struct facts f;
	char best_version[16] = "";
	enum result r;
	size_t n, i, best = 0;
	uint64_t best_seq = 0;
	int seen_invalid = 0, seen_device = 0, seen_reflash = 0, seen_current = 0;

	if (games_dir(games, arg) || list_candidates(games, &list, &n) || !n) {
		printf("none\n");
		return 0;
	}
	memset(&f, 0, sizeof f);
	load_release(&f);
	load_cmdline(&f);
	load_card(&f);
	for (i = 0; i < n; i++) {
		struct manifest m;
		struct part t;
		int fd = open(list[i].path, O_RDONLY | O_CLOEXEC);

		if (fd < 0) {
			seen_invalid = 1;
			continue;
		}
		r = read_header(fd, list[i].path, &m);
		close(fd);
		if (r == RES_OK)
			r = for_this_device(&m, &f, list[i].path, 1);
		if (r == RES_OK && !f.disk_ok)
			r = RES_REFLASH;
		/* a card whose other slot is missing, overlapping or too small takes no update */
		if (r == RES_OK && target_part(&f, f.running == 2 ? 4 : 2, m.system_bytes, &t) != RES_OK)
			r = RES_REFLASH;
		if (r == RES_INVALID)
			seen_invalid = 1;
		else if (r == RES_DEVICE)
			seen_device = 1;
		else if (r == RES_REFLASH)
			seen_reflash = 1;
		else if (m.seq <= f.seq)
			seen_current = 1;
		else if (m.seq > best_seq || (m.seq == best_seq && strcmp(list[i].name, list[best].name) > 0)) {
			best = i;
			best_seq = m.seq;
			strcpy(best_version, m.version);
		}
	}
	if (best_seq) {
		printf("found %s %s\n", best_version, list[best].path);
		free(list);
		return 0;
	}
	free(list);
	/* found > invalid > reflash > device > current > none */
	r = seen_invalid ? RES_INVALID : seen_reflash ? RES_REFLASH : seen_device ? RES_DEVICE :
	    seen_current ? RES_CURRENT : RES_NONE;
	printf("%s\n", result_word[r]);
	return r == RES_CURRENT || r == RES_NONE ? 0 : 2;
}

static int cmd_done(const char *arg)
{
	char games[GAMES_MAX], dir[GAMES_MAX + 8];
	struct candidate *list;
	struct facts f;
	size_t n, i;
	int removed = 0, failed = 0;

	n = 0;
	list = NULL;
	if (!games_dir(games, arg))
		list_candidates(games, &list, &n);
	memset(&f, 0, sizeof f);
	if (n)
		load_release(&f);
	for (i = 0; i < n && f.release_ok; i++) {
		struct manifest m;
		enum result r;
		int fd = open(list[i].path, O_RDONLY | O_CLOEXEC);

		if (fd < 0)
			continue;
		r = read_header(fd, list[i].path, &m);
		close(fd);
		if (r != RES_OK || for_this_device(&m, &f, list[i].path, 0) != RES_OK || m.seq != f.seq)
			continue;
		if (unlink(list[i].path)) {
			msg("%s: %s", list[i].path, strerror(errno));
			failed = 1;
		} else {
			removed++;
		}
	}
	free(list);
	if (removed) {
		int dfd;

		snprintf(dir, sizeof dir, "%s/Update", games);
		dfd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
		if (dfd >= 0) {
			fsync(dfd);
			close(dfd);
		}
	}
	printf("removed %d\n", removed);
	return failed ? 3 : 0;
}

/* ------------------------------------------------------------------------------ online --- */

/* An ASCII letter or digit (the program never sets a locale, but URL rules are ASCII by definition). */
static int alnum(int c)
{
	return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9');
}

/*
 * The base URL's form: http(s)://host[:port][/segment]... with a host of letters, digits, dots and
 * hyphens (starting and ending with a letter or digit), a port 1-65535, path segments of letters,
 * digits and ._~- that are not empty, "." or "..", and no trailing slash.
 * Returns 1 for https, 2 for http, 0 when the URL does not have this form.
 */
static int url_scheme(const char *u)
{
	const char *p, *start;
	int scheme;

	if (!strncmp(u, "https://", 8)) {
		scheme = 1;
		p = u + 8;
	} else if (!strncmp(u, "http://", 7)) {
		scheme = 2;
		p = u + 7;
	} else {
		return 0;
	}
	for (start = p; alnum(*p) || *p == '.' || *p == '-'; p++)
		;
	if (p == start || !alnum(start[0]) || !alnum(p[-1]))
		return 0;
	if (*p == ':') {
		unsigned long port = 0;

		for (start = ++p; *p >= '0' && *p <= '9' && p - start < 5; p++)
			port = port * 10 + (unsigned long)(*p - '0');
		if (p == start || *start == '0' || port > 65535)
			return 0;
	}
	while (*p == '/') {
		size_t len;

		for (start = ++p; alnum(*p) || *p == '.' || *p == '_' || *p == '~' || *p == '-'; p++)
			;
		len = (size_t)(p - start);
		if (!len || (len == 1 && start[0] == '.') || (len == 2 && start[0] == '.' && start[1] == '.'))
			return 0;
	}
	return *p ? 0 : scheme;
}

/*
 * One of the release file's update URLs (key names it in messages): 1 https, 2 http, or 0 (and a
 * message) when it is missing, not of url_scheme's form or, with prefix, not such a URL followed by
 * one "/", or http on a release.
 */
static int update_url_ok(const struct facts *f, const char *key, const char *url, int prefix)
{
	char bare[URL_MAX];
	size_t len = strlen(url);
	int scheme;

	if (!url[0]) {
		msg("%s: no %s", "/etc/paperplane-release", key);
		return 0;
	}
	if (prefix && (url[len - 1] != '/' || len >= sizeof bare)) {
		msg("%s: %s not valid", key, url);
		return 0;
	}
	memcpy(bare, url, len + 1);
	if (prefix)
		bare[len - 1] = 0;
	scheme = url_scheme(bare);
	if (!scheme) {
		msg("%s: %s not valid", key, url);
		return 0;
	}
	/* plain http is accepted only on a development build */
	if (scheme == 2 && f->seq >= RELEASE_SEQ_MIN) {
		msg("%s: %s", url, "http is refused on a release");
		return 0;
	}
	return scheme;
}

/* The channel's index URL into *index and whether the files are fetched over https, or RES_CONNECT. */
static enum result channel_urls(const struct facts *f, const char *channel, const char **index, int *https)
{
	int beta = !strcmp(channel, "beta"), scheme;

	if (!f->release_ok)
		return RES_CONNECT;
	*index = beta ? f->url_beta : f->url_stable;
	if (!update_url_ok(f, beta ? "UPDATE_BETA" : "UPDATE_STABLE", *index, 0))
		return RES_CONNECT;
	scheme = update_url_ok(f, "UPDATE_FILES", f->url_files, 1);
	if (!scheme)
		return RES_CONNECT;
	*https = scheme == 1;
	return RES_OK;
}

static volatile sig_atomic_t stop_signal;

static void on_stop(int sig)
{
	stop_signal = sig;
}

/* SIGTERM, SIGINT and SIGHUP end the download program, then ppupdate (stop_now). */
static void catch_stop(void)
{
	struct sigaction sa;

	memset(&sa, 0, sizeof sa);
	sa.sa_handler = on_stop;
	sigemptyset(&sa.sa_mask);
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGHUP, &sa, NULL);
}

static void stop_now(void)
{
	int sig = stop_signal;

	fflush(stdout);
	signal(sig, SIG_DFL);
	raise(sig);
	_exit(128 + sig);
}

/* The size of a file in bytes, or -1 when it does not exist or is not a regular file. */
static int64_t file_size(const char *path)
{
	struct stat st;

	if (stat(path, &st) || !S_ISREG(st.st_mode))
		return -1;
	return (int64_t)st.st_size;
}

static int dl_last = -1;

/* Download progress, 0-99 from the partial file's size, printed when it changes. */
static void dl_progress(int64_t have, uint64_t total)
{
	int n = have <= 0 ? 0 : (int)((uint64_t)have * 100 / total);

	if (n > 99)
		n = 99;
	if (n != dl_last) {
		printf("progress %d\n", n);
		dl_last = n;
	}
}

/*
 * Runs curl with args (NULL-terminated, without the program name) and a fixed environment; stdin and
 * stdout are /dev/null, stderr is ppupdate's. With watch, the file's size is read every
 * PROGRESS_TICKS ticks for progress lines, and curl is stopped when the file grows past total.
 * Returns curl's exit code, -1 when it could not run or was ended by a signal, -2 when ppupdate was
 * asked to stop (curl ended).
 */
static int run_curl(const char *const *args, const char *watch, uint64_t total)
{
	char path[PATH_MAX_LEN];
	char *argv[32], *envp[] = {"PATH=/usr/bin:/bin", "LC_ALL=C", NULL};
	pid_t pid, parent = getpid();
	size_t i;
	unsigned int tick;
	int status;

	path_of(path, CURL);
	argv[0] = "curl";
	for (i = 0; args[i] && i + 2 < sizeof argv / sizeof argv[0]; i++)
		argv[i + 1] = (char *)args[i];
	argv[i + 1] = NULL;
	fflush(stdout);
	fflush(stderr);
	pid = fork();
	if (pid < 0)
		return -1;
	if (!pid) {
		int null = open("/dev/null", O_RDWR);

#ifdef __linux__
		/* curl ends with ppupdate, even when ppupdate is killed */
		prctl(PR_SET_PDEATHSIG, SIGTERM);
		if (getppid() != parent)
			_exit(127);
#else
		(void)parent;
#endif
		if (null < 0 || dup2(null, 0) < 0 || dup2(null, 1) < 0)
			_exit(127);
		execve(path, argv, envp);
		_exit(127);
	}
	for (tick = 0;; tick++) {
		struct timespec ts = {0, TICK_NS};
		pid_t w = waitpid(pid, &status, WNOHANG);
		int64_t have = -1;

		if (w == pid)
			break;
		if (w < 0 && errno != EINTR)
			return -1;
		if (watch && tick % PROGRESS_TICKS == 0) {
			have = file_size(watch);
			if (have <= (int64_t)total)
				dl_progress(have, total);
		}
		if (stop_signal || have > (int64_t)total) {
			kill(pid, SIGTERM);
			while (waitpid(pid, &status, 0) < 0 && errno == EINTR)
				;
			return stop_signal ? -2 : -1;
		}
		nanosleep(&ts, NULL);
	}
	if (stop_signal)
		return -2;
	return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

struct index {
	char version[16];
	uint64_t seq;
	char layout[VALUE_MAX + 1];
	char loader[VALUE_MAX + 1];
	char base[URL_MAX];
	int found;			/* a file line for this device */
	char name[NAME_MAX_LEN];
	uint64_t bytes;
	uint8_t sha[32];
};

/* The next line of the index (without its newline) into out; the line after it, or NULL. */
static const char *index_line(const char *p, char *out, size_t size)
{
	const char *end = strchr(p, '\n');
	size_t len;

	if (!end)
		return NULL;
	len = (size_t)(end - p);
	if (len >= size)
		return NULL;
	memcpy(out, p, len);
	out[len] = 0;
	return end + 1;
}

/* key=value on one line: the value, or NULL when the key differs or the value is empty or too long. */
static const char *line_value(const char *line, const char *key)
{
	size_t klen = strlen(key), vlen;

	if (strncmp(line, key, klen) || line[klen] != '=')
		return NULL;
	vlen = strlen(line + klen + 1);
	return vlen && vlen <= VALUE_MAX ? line + klen + 1 : NULL;
}

/*
 * The index text (len bytes, NUL-terminated): its form, then the key, then the signature, then the
 * values; the file line for device kept. base is only read here: online_state checks it against
 * UPDATE_FILES. what: the index's file name, for the messages (index_name). RES_OK or RES_INVALID.
 */
static enum result parse_index(const char *text, size_t len, const char *device, struct index *x,
			       const char *what)
{
	static const char *const keys[] = {"format", "version", "sequence", "layout", "loader"};
	char line[URL_MAX + 64], values[5][VALUE_MAX + 1], prev[VALUE_MAX + 1] = "";
	const char *p = text, *v, *c;
	uint8_t pub[32], sig[64];
	uint64_t check;
	size_t i, files = 0, signed_len;

	memset(x, 0, sizeof *x);
	if (strlen(text) != len || strncmp(text, INDEX_MAGIC, strlen(INDEX_MAGIC)))
		goto bad;
	p += strlen(INDEX_MAGIC);
	for (i = 0; i < 5; i++) {
		p = index_line(p, line, sizeof line);
		if (!p || !(v = line_value(line, keys[i])))
			goto bad;
		for (c = v; *c; c++)
			if (*c <= ' ' || *c > '~')
				goto bad;
		strcpy(values[i], v);
	}
	if (strcmp(values[0], "2") || strlen(values[1]) >= sizeof x->version || version_seq(values[1], &check) ||
	    parse_u64(values[2], &x->seq) || check != x->seq || valid_list(values[3]) || strchr(values[3], ',') ||
	    valid_list(values[4]))
		goto bad;
	strcpy(x->version, values[1]);
	strcpy(x->layout, values[3]);
	strcpy(x->loader, values[4]);
	/* base=<URL>, shorter than URL_MAX */
	p = index_line(p, line, sizeof line);
	if (!p || strncmp(line, "base=", 5) || strlen(line + 5) >= sizeof x->base || !url_scheme(line + 5))
		goto bad;
	strcpy(x->base, line + 5);
	/* file=<device> <name> <bytes> <sha256>, sorted by device, each device once */
	for (;;) {
		char dev[VALUE_MAX + 1], name[NAME_MAX_LEN], want[512], num[24], hex[65];
		const char *next = index_line(p, line, sizeof line);
		uint64_t bytes;
		uint8_t sha[32];

		if (!next || strncmp(line, "file=", 5))
			break;
		if (sscanf(line + 5, "%200[a-z0-9_-] %255[a-z0-9_.-] %23[0-9] %64[0-9a-f]", dev, name, num, hex) != 4 ||
		    strlen(hex) != 64 || hex_decode(hex, 32, sha) || parse_u64(num, &bytes) || !bytes)
			goto bad;
		/* exactly one space between the fields, and the name this device's file must have */
		if (snprintf(want, sizeof want, "%s %s %s %s", dev, name, num, hex) >= (int)sizeof want ||
		    strcmp(want, line + 5) || strcmp(prev, dev) >= 0)
			goto bad;
		if (snprintf(want, sizeof want, "paperplane-%s-%s.update", dev, x->version) >= (int)sizeof want ||
		    strcmp(name, want))
			goto bad;
		strcpy(prev, dev);
		files++;
		if (!strcmp(dev, device)) {
			x->found = 1;
			strcpy(x->name, name);
			x->bytes = bytes;
			memcpy(x->sha, sha, 32);
		}
		p = next;
	}
	if (!files)
		goto bad;
	signed_len = (size_t)(p - text);
	/* sig=<64 hex> <128 hex>\n\n and the end of the file */
	if (strncmp(p, "sig=", 4) || strlen(p) != 4 + 64 + 1 + 128 + 2 || p[4 + 64] != ' ' ||
	    p[4 + 64 + 1 + 128] != '\n' || p[4 + 64 + 1 + 128 + 1] != '\n' || hex_decode(p + 4, 32, pub) ||
	    hex_decode(p + 4 + 64 + 1, 64, sig))
		goto bad;
	if (!trusted(pub)) {
		msg("%s: %s", what, "signed with a key this system does not trust");
		return RES_INVALID;
	}
	if (crypto_ed25519_check(sig, pub, (const uint8_t *)text, signed_len)) {
		msg("%s: %s", what, "signature not valid");
		return RES_INVALID;
	}
	return RES_OK;
bad:
	msg("%s: %s", what, "not a valid index");
	return RES_INVALID;
}

/* The index's file name, the last part of its URL (paperplane.index on Stable, beta.index on Beta). */
static const char *index_name(const char *url)
{
	const char *slash = strrchr(url, '/');

	return slash && slash[1] ? slash + 1 : url;
}

/*
 * Fetches the index into a private folder under /run, reads it and removes it, then parses and
 * verifies it: RES_OK, RES_CONNECT or RES_INVALID. Ends ppupdate when asked to stop.
 */
static enum result fetch_index(const struct facts *f, const char *url, struct index *x)
{
	char dir[PATH_MAX_LEN], file[PATH_MAX_LEN], ca[PATH_MAX_LEN];
	char *text;
	const char *proto;
	enum result r = RES_CONNECT;
	int rc, fd;
	ssize_t n = -1;

	/* update_url_ok took url: http here only on a development build */
	proto = !strncmp(url, "https://", 8) ? "=https" : "=http";
	path_of(ca, CA_BUNDLE);
	path_of(dir, "/run/ppupdate-XXXXXX");
	if (!dir[0] || !ca[0] || !mkdtemp(dir)) {
		msg("%s: %s", "/run", strerror(errno));
		return RES_FAILED;
	}
	if (snprintf(file, sizeof file, "%s/%s", dir, INDEX_NAME) >= (int)sizeof file) {
		rmdir(dir);
		return RES_FAILED;
	}
	{
		const char *args[] = {
			"-q", "-sS", "-f", "-L", "--max-redirs", "5", "--proto", proto, "--proto-redir", proto,
			"--cacert", ca, "--connect-timeout", "15", "--max-time", "60", "--max-filesize", "16384",
			"-o", file, url, NULL,
		};

		rc = run_curl(args, NULL, 0);
	}
	text = malloc(INDEX_MAX + 2);
	fd = rc == 0 && text ? open(file, O_RDONLY | O_CLOEXEC) : -1;
	if (fd >= 0) {
		n = read(fd, text, INDEX_MAX + 1);
		close(fd);
	}
	unlink(file);
	rmdir(dir);
	if (rc == -2)
		stop_now();
	if (rc == CURL_TOO_LARGE || (n > INDEX_MAX)) {
		msg("%s: %s", url, "larger than an index");
		r = RES_INVALID;
	} else if (rc) {
		msg("%s: download ended with %s", url, rc < 0 ? "a signal" : "an error");
	} else if (n < 0 || !text) {
		msg("%s: %s", file, "not readable");
		r = RES_FAILED;
	} else {
		text[n] = 0;
		r = parse_index(text, (size_t)n, f->device, x, index_name(url));
	}
	free(text);
	return r;
}

/*
 * The facts online and download need; the channel's index fetched and checked against them: its base
 * is UPDATE_FILES followed by one path segment. *https: the files are fetched over https.
 */
static enum result online_state(struct facts *f, const char *channel, struct index *x, int *https)
{
	const char *index_url, *rest;
	enum result r;
	size_t plen;

	memset(f, 0, sizeof *f);
	load_release(f);
	r = channel_urls(f, channel, &index_url, https);
	if (r != RES_OK)
		return r;
	r = fetch_index(f, index_url, x);
	if (r != RES_OK)
		return r;
	plen = strlen(f->url_files);
	rest = x->base + plen;
	if (strncmp(x->base, f->url_files, plen) || !rest[0] || strchr(rest, '/')) {
		msg("%s: base %s is not a folder of UPDATE_FILES", index_name(index_url), x->base);
		return RES_INVALID;
	}
	if (!x->found || x->seq <= f->seq)
		return RES_CURRENT;
	load_cmdline(f);
	load_card(f);
	return card_takes(f, x->layout, x->loader, index_name(index_url));
}

static int cmd_online(const char *channel)
{
	struct facts f;
	struct index x;
	enum result r;
	int https;

	catch_stop();
	r = online_state(&f, channel, &x, &https);
	if (r == RES_OK) {
		printf("available %s %" PRIu64 "\n", x.version, x.bytes);
		return 0;
	}
	if (r == RES_CURRENT) {
		printf("current\n");
		return 0;
	}
	if (r == RES_FAILED)
		r = RES_CONNECT;	/* online writes nothing the user keeps: a local error is a failed check */
	printf("error %s\n", result_word[r]);
	return 2;
}

/* The file's SHA-256 equals sha (and the file holds bytes bytes): 0; -1 when not, -2 on a read error. */
static int file_matches(const char *path, uint64_t bytes, const uint8_t sha[32])
{
	struct sha256 h;
	uint8_t *buf = malloc(IN_CHUNK), digest[32];
	uint64_t done = 0;
	int fd = open(path, O_RDONLY | O_CLOEXEC), r = -2;

	if (fd < 0 || !buf)
		goto out;
	sha256_init(&h);
	for (;;) {
		ssize_t n = read(fd, buf, IN_CHUNK);

		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0)
			goto out;
		if (!n)
			break;
		sha256_update(&h, buf, (size_t)n);
		done += (uint64_t)n;
	}
	sha256_final(&h, digest);
	r = done == bytes && !memcmp(digest, sha, 32) ? 0 : -1;
out:
	if (fd >= 0)
		close(fd);
	free(buf);
	return r;
}

/* GAMES' free space in bytes. */
static uint64_t free_bytes(const char *games)
{
	struct statvfs sv;

#ifdef PPUPDATE_TEST_HOOKS
	if (getenv("PPUPDATE_TEST_FREE"))
		return strtoull(getenv("PPUPDATE_TEST_FREE"), NULL, 10);
#endif
	if (statvfs(games, &sv))
		return 0;
	return (uint64_t)sv.f_bavail * sv.f_frsize;
}

/* Removes the partial downloads in dir other than keep (a name). */
static void remove_other_partials(const char *dir, const char *keep)
{
	struct dirent *d;
	DIR *dh = opendir(dir);
	size_t len;

	if (!dh)
		return;
	while ((d = readdir(dh))) {
		len = strlen(d->d_name);
		if (strncmp(d->d_name, ".partial-paperplane-", 20) || len < 28 || strcmp(d->d_name + len - 7, ".update") ||
		    !strcmp(d->d_name, keep))
			continue;
		if (unlinkat(dirfd(dh), d->d_name, 0))
			msg("%s: %s", d->d_name, strerror(errno));
	}
	closedir(dh);
}

static int fsync_path(const char *path, int flags)
{
	int fd = open(path, flags | O_CLOEXEC), r;

	if (fd < 0)
		return -1;
	r = fsync(fd);
	close(fd);
	return r;
}

static int download_end(enum result r, const char *path)
{
	if (r == RES_OK) {
		printf("done %s\n", path);
		return 0;
	}
	if (r == RES_CURRENT) {
		printf("current\n");
		return 0;
	}
	printf("error %s\n", result_word[r]);
	return r == RES_FAILED ? 3 : 2;
}

static int cmd_download(const char *channel, const char *arg)
{
	char games[GAMES_MAX], dir[GAMES_MAX + 8], final[PATH_MAX_LEN], partial[PATH_MAX_LEN],
	     pname[NAME_MAX_LEN + 16], ca[PATH_MAX_LEN], url[URL_MAX + NAME_MAX_LEN + 2];
	struct facts f;
	struct index x;
	enum result r;
	int64_t have;
	int https, attempt, rc = -1, restarted = 0;

	catch_stop();
	if (games_dir(games, arg))
		return download_end(RES_FAILED, NULL);
	r = online_state(&f, channel, &x, &https);
	if (r != RES_OK)
		return download_end(r, NULL);
	/* GAMES_DIR is shorter than GAMES_MAX and a name than NAME_MAX_LEN: every path fits */
	snprintf(dir, sizeof dir, "%s/Update", games);
	if (snprintf(final, sizeof final, "%s/%s", dir, x.name) >= (int)sizeof final ||
	    snprintf(pname, sizeof pname, ".partial-%s", x.name) >= (int)sizeof pname ||
	    snprintf(partial, sizeof partial, "%s/%s", dir, pname) >= (int)sizeof partial)
		return download_end(RES_FAILED, NULL);
	if (mkdir(dir, 0755)) {
		if (errno != EEXIST) {
			msg("%s: %s", dir, strerror(errno));
			return download_end(RES_FAILED, NULL);
		}
	} else if (fsync_path(games, O_RDONLY | O_DIRECTORY)) {
		/* a new folder's entry and its first block go with GAMES's own top folder on vfat */
		msg("%s: %s", games, strerror(errno));
		return download_end(RES_FAILED, NULL);
	}
	/* already downloaded: nothing to fetch */
	if (file_size(final) == (int64_t)x.bytes && !file_matches(final, x.bytes, x.sha))
		return download_end(RES_OK, final);
	remove_other_partials(dir, pname);
	have = file_size(partial);
	if (have > (int64_t)x.bytes) {
		unlink(partial);
		have = -1;
	}
	if (have < 0)
		have = 0;
	if (free_bytes(games) < x.bytes - (uint64_t)have + SPACE_MARGIN) {
		msg("%s: %s", games, "not enough free space");
		return download_end(RES_NOSPACE, NULL);
	}
	if (snprintf(url, sizeof url, "%s/%s", x.base, x.name) >= (int)sizeof url)
		return download_end(RES_FAILED, NULL);
	path_of(ca, CA_BUNDLE);
	dl_progress(have, x.bytes);
	for (attempt = 0; attempt < ATTEMPTS; attempt++) {
		const char *proto = https ? "=https" : "=http";
		const char *args[] = {
			"-q", "-sS", "-f", "-L", "--max-redirs", "5", "--proto", proto, "--proto-redir", proto,
			"--cacert", ca, "--connect-timeout", "15", "--speed-limit", "1024", "--speed-time", "20",
			"-C", "-", "-o", partial, url, NULL,
		};
		int64_t before = file_size(partial);

		if (before == (int64_t)x.bytes) {
			rc = 0;	/* complete: a resume from its end would be refused by the server */
			break;
		}
		rc = run_curl(args, partial, x.bytes);
		if (rc == -2)
			stop_now();
		if (file_size(partial) > (int64_t)x.bytes) {
			msg("%s: %s", url, "larger than the index says");
			unlink(partial);
			return download_end(RES_INVALID, NULL);
		}
		if (!rc || rc == CURL_WRITE_ERROR)
			break;
		if (rc == CURL_RANGE_ERROR && !restarted) {
			/* the server does not resume: start once more from the beginning */
			msg("%s: %s", url, "no resume; starting again");
			unlink(partial);
			restarted = 1;
			continue;
		}
		msg("%s: download ended with %s", url, rc < 0 ? "a signal" : "an error");
		if (file_size(partial) <= before)
			break;
	}
	if (rc == CURL_WRITE_ERROR) {
		msg("%s: %s", partial, "not writable");
		return download_end(RES_FAILED, NULL);
	}
	if (rc)
		return download_end(RES_CONNECT, NULL);	/* the partial stays: the next download resumes it */
	rc = file_matches(partial, x.bytes, x.sha);
	if (rc == -2) {
		msg("%s: %s", partial, strerror(errno));
		return download_end(RES_FAILED, NULL);
	}
	if (rc) {
		msg("%s: %s", partial, "size or SHA-256 is not the index's");
		unlink(partial);
		return download_end(RES_INVALID, NULL);
	}
	/*
	 * The partial's data and size first; then the rename. On vfat the new directory entry starts with no
	 * cluster and size 0, and only a write of the file's own inode fills them in: a sync of the folder alone
	 * leaves a 0-byte entry and an orphaned chain on the card until the inode's delayed write-back. So the
	 * file again under its new name, then the folder (the old entry's removal).
	 */
	if (fsync_path(partial, O_RDONLY) || rename(partial, final) || fsync_path(final, O_RDONLY) ||
	    fsync_path(dir, O_RDONLY | O_DIRECTORY)) {
		msg("%s: %s", final, strerror(errno));
		return download_end(RES_FAILED, NULL);
	}
	printf("progress 100\n");
	return download_end(RES_OK, final);
}

static int usage(void)
{
	fprintf(stderr, "usage: ppupdate check [GAMES_DIR]\n"
			"       ppupdate install PATH\n"
			"       ppupdate done [GAMES_DIR]\n"
			"       ppupdate online --channel stable|beta [GAMES_DIR]\n"
			"       ppupdate download --channel stable|beta [GAMES_DIR]\n");
	return 1;
}

int main(int argc, char **argv)
{
	const char *cmd = argc > 1 ? argv[1] : "";
	const char *prefix = getenv("PPUPDATE_ROOT");

	setvbuf(stdout, NULL, _IOLBF, 0);
	if (prefix)
		root_prefix = prefix;
#ifdef PPUPDATE_TEST_HOOKS
	if (getenv("PPUPDATE_TEST_CUT"))
		cut_at = strtol(getenv("PPUPDATE_TEST_CUT"), NULL, 10);
#endif
	if (!strcmp(cmd, "check") && argc <= 3)
		return cmd_check(argc == 3 ? argv[2] : NULL);
	if (!strcmp(cmd, "install") && argc == 3)
		return cmd_install(argv[2]);
	if (!strcmp(cmd, "done") && argc <= 3)
		return cmd_done(argc == 3 ? argv[2] : NULL);
	/* online and download: --channel and its word first, then GAMES_DIR */
	if ((!strcmp(cmd, "online") || !strcmp(cmd, "download")) && (argc == 4 || argc == 5) &&
	    !strcmp(argv[2], "--channel") && (!strcmp(argv[3], "stable") || !strcmp(argv[3], "beta"))) {
		if (!strcmp(cmd, "online"))
			return cmd_online(argv[3]);
		return cmd_download(argv[3], argc == 5 ? argv[4] : NULL);
	}
	return usage();
}
