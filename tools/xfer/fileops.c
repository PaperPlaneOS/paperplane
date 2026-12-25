/* SPDX-License-Identifier: GPL-3.0-or-later */
/* PaperPlane: file operations on GAMES (fileops.h). Written for PaperPlane. */
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#include "fileops.h"

#define CHUNK (1u << 20)       /* bytes read and written at a time */
#define SYNC_EVERY (4u << 20)  /* fdatasync after this many: a cancel never waits for more */
#define PATH_CAP 4096
#define COMPONENT_MAX 1020     /* an existing name: FAT allows 255 UTF-16 units, so longer in UTF-8 */
#define JOURNAL "PaperPlane/files-temp.txt"
#define JOURNAL_MAX 65536    /* bytes: a line per operation under way, a few at most */

#ifdef PP_FO_TEST_HOOKS
struct pp_fo_hooks pp_fo_hooks = { UINT64_MAX, -1, ENOSPC, 0 };

void pp_fo_hooks_from_env(void)
{
	const char *v;
	if ((v = getenv("PP_FAKE_FREE_BYTES"))) pp_fo_hooks.free_bytes = strtoull(v, NULL, 10);
	if ((v = getenv("PP_FAKE_WRITE_FAIL_AFTER"))) pp_fo_hooks.fail_after = atoll(v);
	if ((v = getenv("PP_FAKE_COPY_DELAY_US"))) pp_fo_hooks.chunk_delay_us = (unsigned)atoi(v);
}
#endif

static const char *const no_system_folders[] = { NULL };
const char *const *pp_fo_system_folders = no_system_folders;
const char *pp_fo_games_card = "/run/paperplane-gamescard";

/* ---- names and paths ---- */

/* Names in order without case, and numbers by value: "Game 2" before "Game 10". The menu's
 * game lists sort the same way (its listing.c pp_name_cmp). */
static int name_cmp(const char *a, const char *b)
{
	const unsigned char *x = (const unsigned char *)a, *y = (const unsigned char *)b;
	for (;;) {
		if (isdigit(*x) && isdigit(*y)) {
			const unsigned char *xs = x, *ys = y;
			while (*xs == '0') xs++;
			while (*ys == '0') ys++;
			const unsigned char *xe = xs, *ye = ys;
			while (isdigit(*xe)) xe++;
			while (isdigit(*ye)) ye++;
			if (xe - xs != ye - ys) return (xe - xs) < (ye - ys) ? -1 : 1;
			for (; xs < xe; xs++, ys++) {
				if (*xs != *ys) return *xs < *ys ? -1 : 1;
			}
			x = xe;
			y = ye;
			continue;
		}
		int cx = tolower(*x), cy = tolower(*y);
		if (cx != cy) return cx < cy ? -1 : 1;
		if (!*x) return 0;
		x++;
		y++;
	}
}

static int lower(int c) { return c >= 'A' && c <= 'Z' ? c + 32 : c; }

/* ASCII case only: what FAT folds for the names the keyboard can type. */
static int ci_ncmp(const char *a, const char *b, size_t n)
{
	for (size_t i = 0; i < n; i++) {
		int x = lower((unsigned char)a[i]), y = lower((unsigned char)b[i]);
		if (x != y) return x - y;
		if (!x) return 0;
	}
	return 0;
}

static int ci_eq(const char *a, const char *b)
{
	size_t la = strlen(a);
	return la == strlen(b) && !ci_ncmp(a, b, la);
}

static int bad_char(unsigned char ch)
{
	return ch < 0x20 || ch == 0x7F || (ch && strchr("\"*/:<>?\\|", ch));
}

static enum pp_fo_name component_check(const char *s, size_t n, size_t max)
{
	size_t dots = 0;
	if (!n) return NAME_EMPTY;
	if (n > max) return NAME_LONG;
	for (size_t i = 0; i < n; i++) {
		unsigned char ch = (unsigned char)s[i];
		if (bad_char(ch)) return NAME_BAD_CHAR;
		if (ch == '.') dots++;
	}
	if (dots == n) return NAME_DOTS;
	if (s[n - 1] == '.' || s[n - 1] == ' ') return NAME_END;
	return NAME_OK;
}

enum pp_fo_name pp_fo_name_check(const char *name)
{
	return component_check(name, strlen(name), PP_FO_NAME_MAX);
}

const char *pp_fo_name_problem(enum pp_fo_name why)
{
	switch (why) {
	case NAME_OK: return "";
	case NAME_EMPTY: return N_("Enter a name");
	case NAME_DOTS: return N_("Invalid name");
	case NAME_BAD_CHAR: return N_("Can't contain \" * / : < > ? \\ |");
	case NAME_END: return N_("Can't end with a dot or space");
	case NAME_LONG: return N_("Name too long");
	}
	return "";
}

const char *pp_fo_strerror(int err)
{
	static const char *const text[FO_ERR_COUNT] = {
		[FO_OK] = N_("Done"),
		[FO_CANCELLED] = N_("Cancelled"),
		[FO_BAD_NAME] = N_("Invalid name"),
		[FO_BAD_PATH] = N_("Invalid location"),
		[FO_PROTECTED] = N_("Protected item"),
		[FO_EXISTS] = N_("Name already in use"),
		[FO_NOT_FOUND] = N_("Item not found"),
		[FO_NOT_DIR] = N_("Not a folder"),
		[FO_NO_SPACE] = N_("Not enough space"),
		[FO_TOO_BIG] = N_("File too large (max 4 GB)"),
		[FO_INTO_ITSELF] = N_("Can't move a folder into itself"),
		[FO_SAME_PLACE] = N_("Already in this folder"),
		[FO_OTHER_CARD] = N_("Can't move between cards"),
		[FO_NOT_SUPPORTED] = N_("Unsupported file type"),
		[FO_TOO_DEEP] = N_("Path too long"),
		[FO_IO] = N_("Card error"),
	};
	return err >= 0 && err < FO_ERR_COUNT && text[err] ? text[err] : N_("Something went wrong");
}

const char *pp_fo_strerror_copy(int err)
{
	return err == FO_INTO_ITSELF ? N_("Can't copy a folder into itself") : pp_fo_strerror(err);
}

int pp_fo_rel_ok(const char *rel)
{
	size_t len = strlen(rel);
	if (len >= PP_FO_REL_MAX) return 0;
	if (!len) return 1;
	for (const char *p = rel;;) {
		const char *e = strchr(p, '/');
		size_t n = e ? (size_t)(e - p) : strlen(p);
		if (component_check(p, n, COMPONENT_MAX) != NAME_OK) return 0;
		if (!e) return 1;
		p = e + 1;
	}
}

int pp_fo_clean(const char *in, char *out, size_t len)
{
	size_t o = 0;
	if (!len) return FO_BAD_PATH;
	out[0] = 0;
	for (const char *p = in; *p;) {
		while (*p == '/') p++;
		if (!*p) break;
		const char *e = strchr(p, '/');
		size_t n = e ? (size_t)(e - p) : strlen(p);
		if (component_check(p, n, COMPONENT_MAX) != NAME_OK) { out[0] = 0; return FO_BAD_PATH; }
		size_t need = o + (o ? 1 : 0) + n;
		if (need + 1 > len || need + 1 > PP_FO_REL_MAX) { out[0] = 0; return FO_BAD_PATH; }
		if (o) out[o++] = '/';
		memcpy(out + o, p, n);
		o += n;
		out[o] = 0;
		p += n;
	}
	return FO_OK;
}

void pp_fo_parent(const char *rel, char *out, size_t len)
{
	const char *s = strrchr(rel, '/');
	size_t n = s ? (size_t)(s - rel) : 0;
	if (n >= len) n = len - 1;
	memcpy(out, rel, n);
	out[n] = 0;
}

const char *pp_fo_base(const char *rel)
{
	const char *s = strrchr(rel, '/');
	return s ? s + 1 : rel;
}

int pp_fo_within(const char *rel, const char *a)
{
	size_t la = strlen(a);
	if (!la) return 1;
	return strlen(rel) >= la && !ci_ncmp(rel, a, la) && (rel[la] == 0 || rel[la] == '/');
}

/* The games' folders: a games card has its own, mounted over GAMES's. */
static const char *const g_top[] = { "Roms", "Bios", "Saves", "States", "Screenshots" };

/* The one rel is or is in, or NULL. */
static const char *top_of(const char *rel)
{
	for (size_t i = 0; i < sizeof g_top / sizeof g_top[0]; i++) {
		if (pp_fo_within(rel, g_top[i])) return g_top[i];
	}
	return NULL;
}

enum pp_fo_prot pp_fo_protection(const char *rel)
{
	if (!*rel) return FO_KEEP;
	if (pp_fo_within(rel, "PaperPlane")) return FO_READONLY;
	if (top_of(rel) && !strchr(rel, '/')) return FO_KEEP;
	if (pp_fo_within(rel, "Roms") && rel[4] == '/' && !strchr(rel + 5, '/')) {
		for (int i = 0; pp_fo_system_folders && pp_fo_system_folders[i]; i++) {
			if (ci_eq(rel + 5, pp_fo_system_folders[i])) return FO_KEEP;
		}
	}
	return FO_FREE;
}

int pp_fo_can_write_in(const char *dir) { return pp_fo_protection(dir) != FO_READONLY; }
int pp_fo_can_change(const char *rel) { return *rel && pp_fo_protection(rel) == FO_FREE; }

int pp_fo_is_temp_name(const char *name)
{
	if (strlen(name) != 16 || (strncmp(name, ".pp-tmp-", 8) && strncmp(name, ".pp-ren-", 8))) return 0;
	for (int i = 8; i < 16; i++) {
		char c = name[i];
		if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return 0;
	}
	return 1;
}

/* ---- on the card ---- */

static int cancelled(const struct pp_fo_ctx *c) { return c && c->cancel && atomic_load(c->cancel); }

static int from_errno(int e)
{
	switch (e) {
	case ENOENT: return FO_NOT_FOUND;
	case EEXIST: case ENOTEMPTY: return FO_EXISTS;
	case ENOSPC: return FO_NO_SPACE;
	case EFBIG: return FO_TOO_BIG;
	case ENAMETOOLONG: return FO_TOO_DEEP;
	case ENOTDIR: return FO_NOT_DIR;
	case EINVAL: return FO_BAD_NAME;
	default: return FO_IO;
	}
}

static int fail(const char *what, const char *path)
{
	int e = errno;
	pp_log("files: %s %s: %s", what, path, strerror(e));
	errno = e;
	return from_errno(e);
}

/* A path built in place: push a name, pop back. One buffer for a whole tree, so that deep
 * folders cost no stack. */
struct pbuf {
	char p[PATH_CAP];
	size_t len;
};

static int pb_set(struct pbuf *b, const char *root, const char *rel)
{
	int n = *rel ? snprintf(b->p, sizeof b->p, "%s/%s", root, rel) : snprintf(b->p, sizeof b->p, "%s", root);
	if (n < 0 || (size_t)n >= sizeof b->p) return -1;
	b->len = (size_t)n;
	return 0;
}

static long pb_push(struct pbuf *b, const char *name)
{
	size_t n = strlen(name), old = b->len;
	if (old + 1 + n >= sizeof b->p) return -1;
	b->p[old] = '/';
	memcpy(b->p + old + 1, name, n + 1);
	b->len = old + 1 + n;
	return (long)old;
}

static void pb_pop(struct pbuf *b, long old)
{
	b->len = (size_t)old;
	b->p[old] = 0;
}

/* The filesystem rel has to be on: GAMES's, or the games card's in a folder that card has. */
static int rel_dev(const char *root, const char *rel, dev_t *dev)
{
	struct stat st;
	char p[PATH_CAP];
	const char *top = top_of(rel);
	if (stat(root, &st) < 0 || !S_ISDIR(st.st_mode)) return -1;
	*dev = st.st_dev;
	if (top && (size_t)snprintf(p, sizeof p, "%s/%s", root, top) < sizeof p && lstat(p, &st) == 0 && S_ISDIR(st.st_mode))
		*dev = st.st_dev;
	return 0;
}

/* The name at p + at, in the folder p (p[at - 1] is its '/'), is one the folder lists, without
 * case: not a vfat 8.3 alias of another name. 1 yes, 0 no. */
static int listed(char *p, size_t at)
{
	p[at - 1] = 0;
	DIR *d = opendir(p);
	p[at - 1] = '/';
	if (!d) return 0;
	struct dirent *e;
	int found = 0;
	while (!found && (e = readdir(d))) found = ci_eq(e->d_name, p + at);
	closedir(d);
	return found;
}

/* rel, checked, in b. Each component from GAMES down: there, not a link, on rel's one
 * filesystem (rel_dev), a folder until the last, and if it has a "~", listed (not an 8.3 alias). *st: the
 * last one's lstat (GAMES's for ""). */
static int walk(const char *root, const char *rel, struct pbuf *b, struct stat *st)
{
	struct stat s;
	dev_t dev;
	if (!pp_fo_rel_ok(rel)) return FO_BAD_PATH;
	if (rel_dev(root, rel, &dev) < 0) return FO_BAD_PATH;
	if (pb_set(b, root, rel) < 0) return FO_TOO_DEEP;
	if (stat(root, &s) < 0) return FO_BAD_PATH;
	size_t start = strlen(root) + 1;
	for (size_t i = start; *rel && i <= b->len; i++) {
		if (b->p[i] != '/' && b->p[i] != 0) continue;
		char c = b->p[i];
		b->p[i] = 0;
		int r = lstat(b->p, &s);
		int alias = r == 0 && memchr(b->p + start, '~', i - start) && !listed(b->p, start);
		b->p[i] = c;
		start = i + 1;
		if (alias) return FO_NOT_FOUND;
		if (r < 0) return errno == ENOENT || errno == ENOTDIR ? FO_NOT_FOUND : FO_IO;
		if (S_ISLNK(s.st_mode)) return c ? FO_BAD_PATH : FO_NOT_SUPPORTED;
		if (s.st_dev != dev) return FO_BAD_PATH;
		if (c && !S_ISDIR(s.st_mode)) return FO_NOT_FOUND;
	}
	if (st) *st = s;
	return FO_OK;
}

/* A folder on GAMES: walk, and a folder at the end. */
static int walk_dir(const char *root, const char *rel, struct pbuf *b, struct stat *st)
{
	struct stat own;
	if (!st) st = &own;
	int r = walk(root, rel, b, st);
	if (r == FO_OK && !S_ISDIR(st->st_mode)) return FO_NOT_DIR;
	return r;
}

/* Is there something in the folder dir that clashes with name: what the filesystem finds for
 * it (FAT folds case its own way), or any entry the same without ASCII case. self: the item
 * being renamed, not a clash with itself; skip: its exact name, left out of the scan.
 * 1 yes, 0 no, -1 error. */
static int clash(const char *dir, const char *name, const char *skip, const struct stat *self)
{
	char p[PATH_CAP];
	struct stat st;
	int n = snprintf(p, sizeof p, "%s/%s", dir, name);
	if (n < 0 || (size_t)n >= sizeof p) { errno = ENAMETOOLONG; return -1; }
	if (lstat(p, &st) == 0) {
		if (!self || st.st_ino != self->st_ino || st.st_dev != self->st_dev) return 1;
	} else if (errno != ENOENT) {
		return -1;
	}
	DIR *d = opendir(dir);
	if (!d) return -1;
	struct dirent *e;
	int found = 0;
	while (!found && (e = readdir(d))) {
		if (skip && !strcmp(e->d_name, skip)) continue;
		found = ci_eq(e->d_name, name);
	}
	closedir(d);
	return found;
}

/* A temporary name not yet in dir. */
static int temp_name(const char *dir, const char *kind, char out[17])
{
	static unsigned seq;
	for (int tries = 0; tries < 64; tries++) {
		unsigned v = (unsigned)getpid() * 2654435761u ^ (unsigned)pp_now_ms() * 40503u ^ (++seq * 2246822519u);
		snprintf(out, 17, ".pp-%s-%08x", kind, v);
		if (clash(dir, out, NULL, NULL) == 0) return 0;
	}
	return -1;
}

/* ---- the journal: what to clean up after a power cut ---- */

static int journal_path(const char *root, char *out, size_t len, const char *suffix)
{
	int n = snprintf(out, len, "%s/%s%s", root, JOURNAL, suffix);
	return n > 0 && (size_t)n < len ? 0 : -1;
}

/* The journal's text, whole (at most JOURNAL_MAX bytes), NUL-ended, in a new buffer; *n its
 * length (0: none). NULL when out of memory. */
static char *journal_read(const char *root, size_t *n)
{
	char p[PATH_CAP];
	char *buf = malloc(JOURNAL_MAX + 1);
	*n = 0;
	if (!buf) return NULL;
	buf[0] = 0;
	if (journal_path(root, p, sizeof p, "") < 0) return buf;
	int fd = open(p, O_RDONLY | O_CLOEXEC);
	if (fd < 0) return buf;
	while (*n < JOURNAL_MAX) {
		ssize_t r = read(fd, buf + *n, JOURNAL_MAX - *n);
		if (r < 0 && errno == EINTR) continue;
		if (r <= 0) break;
		*n += (size_t)r;
	}
	close(fd);
	buf[*n] = 0;
	return buf;
}

/* Flushes a folder's entries, where the filesystem allows it. */
static void sync_dir(const char *dir)
{
	int fd = open(dir, O_RDONLY | O_CLOEXEC);
	if (fd < 0) return;
	fsync(fd);
	close(fd);
}

/* rename(), then the renamed file or folder written through, where the filesystem allows it. On vfat the new
 * directory entry has no cluster and size 0 until the renamed inode is written back (up to about 30 s later), and a
 * sync of the folder does not write it: a power cut meanwhile leaves an empty entry, with the contents' chain lost.
 * The callers sync the folders after it. */
static int rename_synced(const char *from, const char *to)
{
	if (rename(from, to) < 0) return -1;
	sync_dir(to);
	return 0;
}

/* path (below root) by the games card's own mount, in out. Its Roms may be another system's top folder, and its Bios
 * ROCKNIX's roms/bios. 0, or -1: not on that card. */
static int on_card(const char *root, const char *path, char out[PATH_CAP])
{
	const char *rel = path[strlen(root)] == '/' ? path + strlen(root) + 1 : "", *top = top_of(rel);
	char p[PATH_CAP], at[3][24];
	struct stat x, y;
	if (!top || (size_t)snprintf(p, sizeof p, "%s/%s", root, top) >= sizeof p || stat(p, &x) < 0) return -1;
	snprintf(at[0], sizeof at[0], "/%s", top);
	snprintf(at[1], sizeof at[1], "%s", !strcmp(top, "Bios") ? "/Roms/bios" : at[0]);
	snprintf(at[2], sizeof at[2], "%s", !strcmp(top, "Roms") ? "" : at[0]);
	for (int i = 0; i < 3; i++) {
		if ((size_t)snprintf(p, sizeof p, "%s%s", pp_fo_games_card, at[i]) >= sizeof p || stat(p, &y) < 0) continue;
		if (x.st_dev == y.st_dev && x.st_ino == y.st_ino)
			return (size_t)snprintf(out, PATH_CAP, "%s%s%s", pp_fo_games_card, at[i], rel + strlen(top)) < PATH_CAP ? 0 : -1;
	}
	return -1;
}

/* from to to, both of one filesystem. Two folders of a games card are two mounts, and rename() refuses to go from one
 * to the other: then the same names on the card's own mount. */
static int rename_moved(const char *root, const char *from, const char *to)
{
	char a[PATH_CAP], b[PATH_CAP];
	if (rename_synced(from, to) == 0) return 0;
	if (errno != EXDEV) return -1;
	if (on_card(root, from, a) < 0 || on_card(root, to, b) < 0) {
		errno = EXDEV;
		return -1;
	}
	return rename_synced(a, b);
}

/* The folder st is dir (below root) or holds it, by where dir is on the games card: Roms holds Saves when it is the
 * card's top folder. */
static int holds(const char *root, const struct stat *st, const char *dir)
{
	char p[PATH_CAP];
	struct stat up;
	const size_t card = strlen(pp_fo_games_card);
	if (!S_ISDIR(st->st_mode) || on_card(root, dir, p) < 0) return 0;
	for (char *end = p + strlen(p); end && (size_t)(end - p) >= card; end = strrchr(p, '/')) {
		*end = 0;
		if (stat(p, &up) == 0 && up.st_dev == st->st_dev && up.st_ino == st->st_ino) return 1;
	}
	return 0;
}

/* pp_fo_can_change, and rel is not one of the games' folders by another name (Roms/Saves, Roms/bios on such a card). */
static int may_change(const char *root, const char *rel, const struct stat *st)
{
	char p[PATH_CAP];
	struct stat top;
	if (!pp_fo_can_change(rel)) return 0;
	for (size_t i = 0; S_ISDIR(st->st_mode) && i < sizeof g_top / sizeof g_top[0]; i++)
		if ((size_t)snprintf(p, sizeof p, "%s/%s", root, g_top[i]) < sizeof p && stat(p, &top) == 0 &&
		    top.st_dev == st->st_dev && top.st_ino == st->st_ino)
			return 0;
	return 1;
}

/* The journal becomes text (n bytes): written to a temporary file, flushed, renamed over it.
 * Nothing left: removed. */
static int journal_store(const char *root, const char *text, size_t n)
{
	char p[PATH_CAP], t[PATH_CAP];
	if (journal_path(root, p, sizeof p, "") < 0 || journal_path(root, t, sizeof t, ".tmp") < 0) return -1;
	if (!n) return unlink(p) == 0 || errno == ENOENT ? 0 : -1;
	{
		char d[PATH_CAP];
		snprintf(d, sizeof d, "%s/PaperPlane", root);
		if (mkdir(d, 0755) < 0 && errno != EEXIST) return -1;
	}
	int fd = open(t, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
	if (fd < 0) return -1;
	int ok = write(fd, text, n) == (ssize_t)n && fsync(fd) == 0;
	int e = errno;
	close(fd);
	if (!ok || rename_synced(t, p) < 0) {
		if (ok) e = errno;
		unlink(t);
		errno = e;
		return -1;
	}
	return 0;
}

/* One more line (ending in a newline) for the cleanup, written through before anything it names. */
static int journal_add(const char *root, const char *line)
{
	size_t n, l = strlen(line);
	char *text = journal_read(root, &n);
	if (!text) { errno = ENOMEM; return -1; }
	if (n + l > JOURNAL_MAX) { free(text); errno = ENOSPC; return -1; }
	memcpy(text + n, line, l + 1);
	int r = journal_store(root, text, n + l);
	free(text);
	return r;
}

/* That line done: out of the journal, which goes when it is empty. */
static void journal_drop(const char *root, const char *line)
{
	size_t n, l = strlen(line);
	char *text = journal_read(root, &n);
	if (!text) return;
	for (char *at = text; at && *at;) {
		if (!strncmp(at, line, l)) {
			memmove(at, at + l, n - (size_t)(at - text) - l + 1);
			journal_store(root, text, n - l);
			break;
		}
		at = strchr(at, '\n');
		if (at) at++;
	}
	free(text);
}

/* ---- trees ---- */

/* b's path and everything in it. c may be NULL: a cleanup, which nothing cancels. */
static int rm_tree(struct pbuf *b, int depth, const struct pp_fo_ctx *c, dev_t dev)
{
	struct stat st;
	if (lstat(b->p, &st) < 0) return errno == ENOENT ? FO_OK : fail("lstat", b->p);
	if (st.st_dev != dev) return FO_BAD_PATH;
	if (!S_ISDIR(st.st_mode)) {
		if (unlink(b->p) < 0) return fail("unlink", b->p);
		if (c && c->prog) atomic_fetch_add(&c->prog->items_done, 1);
		return FO_OK;
	}
	if (depth >= PP_FO_DEPTH) return FO_TOO_DEEP;
	/* Removing while reading a folder may make readdir miss an entry: read it again until it is
	 * empty, a few times at most. */
	for (int pass = 0; pass < 4; pass++) {
		DIR *d = opendir(b->p);
		if (!d) return fail("opendir", b->p);
		struct dirent *e;
		int rc = FO_OK, any = 0;
		while ((e = readdir(d))) {
			if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
			if (cancelled(c)) { rc = FO_CANCELLED; break; }
			long old = pb_push(b, e->d_name);
			if (old < 0) { rc = FO_TOO_DEEP; break; }
			rc = rm_tree(b, depth + 1, c, dev);
			pb_pop(b, old);
			any = 1;
			if (rc != FO_OK) break;
		}
		closedir(d);
		if (rc != FO_OK) return rc;
		if (rmdir(b->p) == 0) {
			if (c && c->prog) atomic_fetch_add(&c->prog->items_done, 1);
			return FO_OK;
		}
		if ((errno != ENOTEMPTY && errno != EEXIST) || !any) return fail("rmdir", b->p);
	}
	return fail("rmdir", b->p);
}

struct plan {
	uint64_t bytes, on_card;
	unsigned files, dirs;
	uint64_t cluster;
};

static uint64_t round_up(uint64_t n, uint64_t to) { return to ? (n + to - 1) / to * to : n; }

/* What a copy of b's path will need: refuses links, special files and files FAT32 can't hold. */
static int plan_tree(struct pbuf *b, int depth, struct plan *p, const struct pp_fo_ctx *c, dev_t dev)
{
	struct stat st;
	if (cancelled(c)) return FO_CANCELLED;
	if (lstat(b->p, &st) < 0) return fail("lstat", b->p);
	if (st.st_dev != dev) return FO_BAD_PATH;
	if (S_ISREG(st.st_mode)) {
		if ((uint64_t)st.st_size > PP_FO_FAT_MAX) return FO_TOO_BIG;
		p->files++;
		p->bytes += (uint64_t)st.st_size;
		p->on_card += round_up((uint64_t)st.st_size, p->cluster);
		return FO_OK;
	}
	if (!S_ISDIR(st.st_mode)) return FO_NOT_SUPPORTED;
	if (depth >= PP_FO_DEPTH) return FO_TOO_DEEP;
	p->dirs++;
	p->on_card += p->cluster;
	DIR *d = opendir(b->p);
	if (!d) return fail("opendir", b->p);
	struct dirent *e;
	int rc = FO_OK;
	while (rc == FO_OK && (e = readdir(d))) {
		if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
		long old = pb_push(b, e->d_name);
		if (old < 0) { rc = FO_TOO_DEEP; break; }
		rc = plan_tree(b, depth + 1, p, c, dev);
		pb_pop(b, old);
	}
	closedir(d);
	return rc;
}

static int copy_file(const char *src, const char *dst, const struct pp_fo_ctx *c, char *buf)
{
	struct stat st;
	int in = open(src, O_RDONLY | O_CLOEXEC);
	if (in < 0) return fail("open", src);
	if (fstat(in, &st) < 0) { int r = fail("fstat", src); close(in); return r; }
	int out = open(dst, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
	if (out < 0) { int r = fail("create", dst); close(in); return r; }
	int rc = FO_OK;
	uint64_t unsynced = 0;
	for (;;) {
		if (cancelled(c)) { rc = FO_CANCELLED; break; }
		ssize_t n = read(in, buf, CHUNK);
		if (n < 0) {
			if (errno == EINTR) continue;
			rc = fail("read", src);
			break;
		}
		if (n == 0) break;
		for (ssize_t done = 0; done < n;) {
			ssize_t w;
#ifdef PP_FO_TEST_HOOKS
			if (pp_fo_hooks.fail_after >= 0 && c && c->prog &&
			    (long long)(atomic_load(&c->prog->bytes_done) + (uint64_t)(n - done)) > pp_fo_hooks.fail_after) {
				errno = pp_fo_hooks.fail_errno;
				w = -1;
			} else
#endif
			w = write(out, buf + done, (size_t)(n - done));
			if (w < 0) {
				if (errno == EINTR) continue;
				rc = fail("write", dst);
				break;
			}
			done += w;
			if (c && c->prog) atomic_fetch_add(&c->prog->bytes_done, (unsigned long long)w);
		}
		if (rc != FO_OK) break;
		unsynced += (uint64_t)n;
		if (unsynced >= SYNC_EVERY) {
			if (fdatasync(out) < 0) { rc = fail("fdatasync", dst); break; }
			unsynced = 0;
		}
#ifdef PP_FO_TEST_HOOKS
		if (pp_fo_hooks.chunk_delay_us) usleep(pp_fo_hooks.chunk_delay_us);
#endif
	}
	if (rc == FO_OK && fsync(out) < 0) rc = fail("fsync", dst);
	if (rc == FO_OK) {
		/* The date it had, as a copy on a computer keeps it. */
		struct timespec ts[2];
		ts[0].tv_sec = st.st_atime; ts[0].tv_nsec = 0;
		ts[1].tv_sec = st.st_mtime; ts[1].tv_nsec = 0;
		futimens(out, ts);
	}
	if (close(out) < 0 && rc == FO_OK) rc = fail("close", dst);
	close(in);
	if (rc == FO_OK && c && c->prog) atomic_fetch_add(&c->prog->items_done, 1);
	return rc;
}

/* s's path to d's path, which does not exist yet. */
static int copy_tree(struct pbuf *s, struct pbuf *d, int depth, const struct pp_fo_ctx *c, char *buf, dev_t dev)
{
	struct stat st;
	if (cancelled(c)) return FO_CANCELLED;
	if (lstat(s->p, &st) < 0) return fail("lstat", s->p);
	if (st.st_dev != dev) return FO_BAD_PATH;
	if (S_ISREG(st.st_mode)) return copy_file(s->p, d->p, c, buf);
	if (!S_ISDIR(st.st_mode)) return FO_NOT_SUPPORTED;
	if (depth >= PP_FO_DEPTH) return FO_TOO_DEEP;
	if (mkdir(d->p, 0755) < 0) return fail("mkdir", d->p);
	DIR *dir = opendir(s->p);
	if (!dir) return fail("opendir", s->p);
	struct dirent *e;
	int rc = FO_OK;
	while (rc == FO_OK && (e = readdir(dir))) {
		if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
		long so = pb_push(s, e->d_name), dold = pb_push(d, e->d_name);
		if (so < 0 || dold < 0) {
			if (so >= 0) pb_pop(s, so);
			if (dold >= 0) pb_pop(d, dold);
			rc = FO_TOO_DEEP;
			break;
		}
		rc = copy_tree(s, d, depth + 1, c, buf, dev);
		pb_pop(s, so);
		pb_pop(d, dold);
	}
	closedir(dir);
	if (rc == FO_OK && c && c->prog) atomic_fetch_add(&c->prog->items_done, 1);
	return rc;
}

static unsigned count_tree(struct pbuf *b, int depth, const struct pp_fo_ctx *c)
{
	struct stat st;
	if (lstat(b->p, &st) < 0) return 0;
	if (!S_ISDIR(st.st_mode) || depth >= PP_FO_DEPTH || cancelled(c)) return 1;
	unsigned n = 1;
	DIR *d = opendir(b->p);
	if (!d) return n;
	struct dirent *e;
	while ((e = readdir(d))) {
		if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
		long old = pb_push(b, e->d_name);
		if (old < 0) continue;
		n += count_tree(b, depth + 1, c);
		pb_pop(b, old);
	}
	closedir(d);
	return n;
}


/* ---- the operations ---- */

static _Thread_local const char *t_pool;

static int entry_cmp(const void *pa, const void *pb)
{
	const struct pp_fo_entry *a = pa, *b = pb;
	int da = a->kind == FO_KIND_DIR, db = b->kind == FO_KIND_DIR;
	if (da != db) return da ? -1 : 1;
	return name_cmp(t_pool + a->off, t_pool + b->off);
}

int pp_fo_list(const struct pp_fo_ctx *c, const char *dir, struct pp_fo_list *out)
{
	struct pbuf b;
	struct pp_fo_list l = { NULL, 0, NULL };
	size_t cap = 64, pool_cap = 4096, used = 0;
	int r = walk_dir(c->root, dir, &b, NULL);
	memset(out, 0, sizeof *out);
	if (r != FO_OK) return r;
	DIR *d = opendir(b.p);
	if (!d) return fail("opendir", b.p);
	l.e = malloc(cap * sizeof *l.e);
	l.pool = malloc(pool_cap);
	if (!l.e || !l.pool) goto oom;
	struct dirent *e;
	while ((e = readdir(d))) {
		if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
		if ((l.count & 0xFF) == 0xFF && cancelled(c)) { r = FO_CANCELLED; break; }
		struct stat st;
		uint8_t kind = FO_KIND_OTHER;
		uint64_t size = 0;
		int64_t mtime = 0;
		if (fstatat(dirfd(d), e->d_name, &st, AT_SYMLINK_NOFOLLOW) == 0) {
			if (S_ISDIR(st.st_mode)) kind = FO_KIND_DIR;
			else if (S_ISREG(st.st_mode)) { kind = FO_KIND_FILE; size = (uint64_t)st.st_size; }
			mtime = (int64_t)st.st_mtime;
		}
		size_t n = strlen(e->d_name);
		if (l.count == cap) {
			void *g = realloc(l.e, (cap *= 2) * sizeof *l.e);
			if (!g) goto oom;
			l.e = g;
		}
		if (used + n + 1 > pool_cap) {
			while (used + n + 1 > pool_cap) pool_cap *= 2;
			void *g = realloc(l.pool, pool_cap);
			if (!g) goto oom;
			l.pool = g;
		}
		memcpy(l.pool + used, e->d_name, n + 1);
		l.e[l.count].off = (uint32_t)used;
		l.e[l.count].kind = kind;
		l.e[l.count].size = size;
		l.e[l.count].mtime = mtime;
		l.count++;
		used += n + 1;
	}
	closedir(d);
	if (r != FO_OK) { pp_fo_list_free(&l); return r; }
	t_pool = l.pool;
	qsort(l.e, l.count, sizeof *l.e, entry_cmp);
	*out = l;
	return FO_OK;
oom:
	closedir(d);
	pp_fo_list_free(&l);
	return FO_IO;
}

void pp_fo_list_free(struct pp_fo_list *l)
{
	free(l->e);
	free(l->pool);
	memset(l, 0, sizeof *l);
}

static int space_at(const char *path, uint64_t *avail, uint64_t *total, uint64_t *cluster)
{
	struct statvfs v;
	if (statvfs(path, &v) < 0) return -1;
	if (cluster) *cluster = v.f_frsize ? v.f_frsize : 4096;
	uint64_t fr = v.f_frsize ? v.f_frsize : v.f_bsize;
	*avail = (uint64_t)v.f_bavail * fr;
	*total = (uint64_t)v.f_blocks * fr;
#ifdef PP_FO_TEST_HOOKS
	if (pp_fo_hooks.free_bytes != UINT64_MAX) *avail = pp_fo_hooks.free_bytes;
#endif
	return 0;
}

int pp_fo_space(const char *root, const char *rel, uint64_t *avail, uint64_t *total)
{
	struct pbuf b;
	const char *top = top_of(rel);
	return pb_set(&b, root, top ? top : "") < 0 ? -1 : space_at(b.p, avail, total, NULL);
}

int pp_fo_mkdir(const struct pp_fo_ctx *c, const char *dir, const char *name)
{
	struct pbuf b;
	if (pp_fo_name_check(name) != NAME_OK) return FO_BAD_NAME;
	int r = walk_dir(c->root, dir, &b, NULL);
	if (r != FO_OK) return r;
	if (!pp_fo_can_write_in(dir)) return FO_PROTECTED;
	int k = clash(b.p, name, NULL, NULL);
	if (k < 0) return fail("look in", b.p);
	if (k) return FO_EXISTS;
	long old = pb_push(&b, name);
	if (old < 0) return FO_TOO_DEEP;
	if (mkdir(b.p, 0755) < 0) return fail("mkdir", b.p);
	pb_pop(&b, old);
	sync_dir(b.p);
	pp_log_event("files_mkdir", "path=%s%s%s", dir, *dir ? "/" : "", name);
	return FO_OK;
}

int pp_fo_rename(const struct pp_fo_ctx *c, const char *rel, const char *name)
{
	struct pbuf b, to, tmp;
	struct stat self;
	char dir[PP_FO_REL_MAX], t[17], line[PP_FO_REL_MAX + 300];
	if (pp_fo_name_check(name) != NAME_OK) return FO_BAD_NAME;
	int r = walk(c->root, rel, &b, &self);
	if (r != FO_OK) return r;
	if (!may_change(c->root, rel, &self)) return FO_PROTECTED;
	const char *old = pp_fo_base(rel);
	if (!strcmp(old, name)) return FO_OK; /* nothing to do */
	pp_fo_parent(rel, dir, sizeof dir);
	struct pbuf d;
	if ((r = walk_dir(c->root, dir, &d, NULL)) != FO_OK) return r;
	int k = clash(d.p, name, old, &self);
	if (k < 0) return fail("look in", d.p);
	if (k) return FO_EXISTS;
	to = d;
	if (pb_push(&to, name) < 0) return FO_TOO_DEEP;
	if (!ci_eq(old, name)) {
		/* Is the new name the same file to the filesystem? Then it folds case its own way, and
		 * the change is of case only: in two steps too. */
		struct stat st;
		if (!(lstat(to.p, &st) == 0 && st.st_ino == self.st_ino && st.st_dev == self.st_dev)) {
			if (rename_synced(b.p, to.p) < 0) return fail("rename", b.p);
			sync_dir(d.p);
			pp_log_event("files_rename", "path=%s to=%s", rel, name);
			return FO_OK;
		}
	}
	/* Case only: the same file to vfat, so rename() alone would do nothing. Through a temporary
	 * name, recorded first, so that a power cut between the steps is finished next time. */
	if (temp_name(d.p, "ren", t) < 0) return FO_IO;
	tmp = d;
	if (pb_push(&tmp, t) < 0) return FO_TOO_DEEP;
	snprintf(line, sizeof line, "rename\t%s%s%s\t%s\n", dir, *dir ? "/" : "", t, name);
	if (journal_add(c->root, line) < 0) return fail("journal", JOURNAL);
	if (rename_synced(b.p, tmp.p) < 0) { r = fail("rename", b.p); journal_drop(c->root, line); return r; }
	if (rename_synced(tmp.p, to.p) < 0) {
		r = fail("rename", tmp.p);
		if (rename_synced(tmp.p, b.p) == 0) journal_drop(c->root, line); /* else the cleanup finishes it */
		return r;
	}
	sync_dir(d.p);
	journal_drop(c->root, line);
	pp_log_event("files_rename", "path=%s to=%s case_only=1", rel, name);
	return FO_OK;
}

int pp_fo_move(const struct pp_fo_ctx *c, const char *rel, const char *dir)
{
	struct pbuf b, d;
	struct stat self, ds;
	char from[PP_FO_REL_MAX];
	int r = walk(c->root, rel, &b, &self);
	if (r != FO_OK) return r;
	if (!may_change(c->root, rel, &self)) return FO_PROTECTED;
	if ((r = walk_dir(c->root, dir, &d, &ds)) != FO_OK) return r;
	if (!pp_fo_can_write_in(dir)) return FO_PROTECTED;
	if (pp_fo_within(dir, rel) || holds(c->root, &self, d.p)) return FO_INTO_ITSELF;
	if (ds.st_dev != self.st_dev) return FO_OTHER_CARD;
	pp_fo_parent(rel, from, sizeof from);
	if (ci_eq(from, dir)) return FO_SAME_PLACE;
	const char *name = pp_fo_base(rel);
	int k = clash(d.p, name, NULL, NULL);
	if (k < 0) return fail("look in", d.p);
	if (k) return FO_EXISTS;
	long old = pb_push(&d, name);
	if (old < 0) return FO_TOO_DEEP;
	if (rename_moved(c->root, b.p, d.p) < 0) return fail("rename", b.p);
	pb_pop(&d, old);
	sync_dir(d.p);
	pp_log_event("files_move", "path=%s to=%s", rel, dir);
	return FO_OK;
}

/* name, or name (2), (3)... before the extension, the first that is free in dir. */
static int free_name(const char *dir, const char *name, int is_dir, char *out, size_t len)
{
	int k = clash(dir, name, NULL, NULL);
	if (k < 0) return -1;
	if (!k) { snprintf(out, len, "%s", name); return 0; }
	const char *ext = is_dir ? NULL : strrchr(name, '.');
	if (ext == name) ext = NULL;
	int stem = ext ? (int)(ext - name) : (int)strlen(name);
	for (int i = 2; i < 1000; i++) {
		char try[PP_FO_NAME_MAX + 32];
		snprintf(try, sizeof try, "%.*s (%d)%s", stem, name, i, ext ? ext : "");
		if (pp_fo_name_check(try) != NAME_OK) return -2;
		if ((k = clash(dir, try, NULL, NULL)) < 0) return -1;
		if (!k) { snprintf(out, len, "%s", try); return 0; }
	}
	return -2;
}

/* The entry of the folder dir that name means: exactly, else without ASCII case, else what the
 * filesystem finds for it (lstat: its own folding), in out. 1 found, 0 not there, -1 error. */
static int entry_named(const char *dir, const char *name, char *out, size_t len)
{
	char p[PATH_CAP];
	struct stat st;
	DIR *d = opendir(dir);
	if (!d) return -1;
	struct dirent *e;
	int found = 0;
	while ((e = readdir(d))) {
		if (!strcmp(e->d_name, name)) { found = 2; snprintf(out, len, "%s", name); break; }
		if (!found && ci_eq(e->d_name, name)) { found = 1; snprintf(out, len, "%s", e->d_name); }
	}
	closedir(d);
	if (found) return 1;
	int n = snprintf(p, sizeof p, "%s/%s", dir, name);
	if (n < 0 || (size_t)n >= sizeof p) { errno = ENAMETOOLONG; return -1; }
	if (lstat(p, &st) == 0) { snprintf(out, len, "%s", name); return 1; }
	return errno == ENOENT ? 0 : -1;
}

/* dir/name as a path relative to GAMES. */
static int join_rel(const char *dir, const char *name, char *out, size_t len)
{
	int n = *dir ? snprintf(out, len, "%s/%s", dir, name) : snprintf(out, len, "%s", name);
	return n > 0 && (size_t)n < len ? 0 : -1;
}

/* totals: set the progress's totals for this one item (not in a batch, which sets its own).
 * as: the name to copy to (pp_fo_copy_to), or NULL for rel's own, "name (2)" if taken. replace:
 * an item named as is replaced (*replaced set). */
static int copy_one(const struct pp_fo_ctx *c, const char *rel, const char *dir, const char *as, int replace,
                    int *replaced, char *made, size_t made_len, int totals)
{
	struct pbuf s, d, tmp;
	struct stat st, ds, ex;
	struct plan p = { 0, 0, 0, 0, 0 };
	char name[1024 + 32], t[17], line[PP_FO_REL_MAX + 300], exrel[PP_FO_REL_MAX];
	uint64_t avail, total;
	int have = 0, pre_delete = 0;
	if (made_len) made[0] = 0;
	if (replaced) *replaced = 0;
	if (as && pp_fo_name_check_long(as) != NAME_OK) return FO_BAD_NAME;
	int r = walk(c->root, rel, &s, &st);
	if (r != FO_OK) return r;
	if (!*rel) return FO_PROTECTED; /* all of GAMES */
	if ((r = walk_dir(c->root, dir, &d, &ds)) != FO_OK) return r;
	if (!pp_fo_can_write_in(dir)) return FO_PROTECTED;
	if ((S_ISDIR(st.st_mode) && pp_fo_within(dir, rel)) || holds(c->root, &st, d.p)) return FO_INTO_ITSELF;
	if (as) {
		int k = entry_named(d.p, as, name, sizeof name);
		if (k < 0) return fail("look in", d.p);
		if (k) {
			if (!replace) return FO_EXISTS;
			struct pbuf e = d;
			if (join_rel(dir, name, exrel, sizeof exrel) < 0 || pb_push(&e, name) < 0) return FO_TOO_DEEP;
			if (lstat(e.p, &ex) < 0) return fail("lstat", e.p);
			if (ex.st_ino == st.st_ino && ex.st_dev == st.st_dev) return FO_SAME_PLACE;
			if (pp_fo_within(rel, exrel)) return FO_INTO_ITSELF; /* the source is inside what goes */
			if (!may_change(c->root, exrel, &ex)) return FO_PROTECTED;
			have = 1;
			pre_delete = S_ISDIR(ex.st_mode) || !S_ISREG(st.st_mode);
		} else {
			snprintf(name, sizeof name, "%s", as);
		}
	}
	if (space_at(d.p, &avail, &total, &p.cluster) < 0) return fail("statvfs", d.p);
	if ((r = plan_tree(&s, 0, &p, c, st.st_dev)) != FO_OK) return r;
	/* The copy's clusters, its folders' and two more for the temporary name and the journal. */
	uint64_t need = p.on_card + 2 * p.cluster;
	if (c->prog && totals) {
		atomic_store(&c->prog->bytes_total, p.bytes);
		atomic_store(&c->prog->items_total, p.files + p.dirs);
	}
	if (need > avail) {
		pp_log_event("files_copy", "path=%s need=%llu free=%llu result=no_space", rel, (unsigned long long)need,
		             (unsigned long long)avail);
		return FO_NO_SPACE;
	}
	if (!as) {
		int fr = free_name(d.p, pp_fo_base(rel), S_ISDIR(st.st_mode), name, sizeof name);
		if (fr == -1) return fail("look in", d.p);
		if (fr < 0) return FO_EXISTS;
	}
	if (pre_delete) {
		/* A folder replaced, or a file by a folder: what is there goes first (WebDAV's COPY). */
		struct pbuf e = d;
		if (pb_push(&e, name) < 0) return FO_TOO_DEEP;
		if ((r = rm_tree(&e, 0, NULL, ds.st_dev)) != FO_OK) return r;
		sync_dir(d.p);
	}
	if (temp_name(d.p, "tmp", t) < 0) return FO_IO;
	tmp = d;
	if (pb_push(&tmp, t) < 0) return FO_TOO_DEEP;
	snprintf(line, sizeof line, "copy\t%s%s%s\n", dir, *dir ? "/" : "", t);
	if (journal_add(c->root, line) < 0) return fail("journal", JOURNAL);
	char *buf = malloc(CHUNK);
	if (!buf) { journal_drop(c->root, line); return FO_IO; }
	uint64_t t0 = pp_now_ms(), base = c->prog ? atomic_load(&c->prog->bytes_done) : 0;
	r = copy_tree(&s, &tmp, 0, c, buf, st.st_dev);
	free(buf);
	if (r == FO_OK && (!have || pre_delete)) {
		/* The name may have been taken meanwhile; rename() would replace it. */
		int k = clash(d.p, name, NULL, NULL);
		if (k != 0) r = k < 0 ? fail("look in", d.p) : FO_EXISTS;
	}
	if (r == FO_OK) {
		struct pbuf fin = d;
		if (pb_push(&fin, name) < 0) r = FO_TOO_DEEP;
		else if (rename_synced(tmp.p, fin.p) < 0) r = fail("rename", tmp.p);
	}
	if (r != FO_OK) {
		int rm = rm_tree(&tmp, 0, NULL, ds.st_dev);
		if (rm != FO_OK) pp_log("files: temporary %s not removed: %s", tmp.p, pp_fo_strerror(rm));
	}
	sync_dir(d.p);
	journal_drop(c->root, line);
	pp_log_event("files_copy", "path=%s to=%s name=%s bytes=%llu files=%u ms=%llu result=%s%s", rel, dir, name,
	             (unsigned long long)(c->prog ? atomic_load(&c->prog->bytes_done) - base : p.bytes), p.files,
	             (unsigned long long)(pp_now_ms() - t0), r == FO_OK ? "ok" : r == FO_CANCELLED ? "cancelled" : "failed",
	             have ? " replaced=1" : "");
	if (r == FO_OK && made_len) snprintf(made, made_len, "%s", name);
	if (r == FO_OK && replaced) *replaced = have;
	return r;
}

int pp_fo_copy(const struct pp_fo_ctx *c, const char *rel, const char *dir, char *made, size_t made_len)
{
	return copy_one(c, rel, dir, NULL, 0, NULL, made, made_len, 1);
}

int pp_fo_copy_to(const struct pp_fo_ctx *c, const char *rel, const char *dir, const char *name, int replace,
                  int *replaced)
{
	return copy_one(c, rel, dir, name, replace, replaced, NULL, 0, 1);
}

static int delete_one(const struct pp_fo_ctx *c, const char *rel, int totals)
{
	struct pbuf b;
	struct stat st;
	int r = walk(c->root, rel, &b, &st);
	if (r != FO_OK) return r;
	if (!may_change(c->root, rel, &st)) return FO_PROTECTED;
	if (c->prog && totals) atomic_store(&c->prog->items_total, S_ISDIR(st.st_mode) ? count_tree(&b, 0, c) : 1);
	uint64_t t0 = pp_now_ms();
	unsigned base = c->prog ? atomic_load(&c->prog->items_done) : 0;
	r = rm_tree(&b, 0, c, st.st_dev);
	char dir[PP_FO_REL_MAX];
	struct pbuf d;
	pp_fo_parent(rel, dir, sizeof dir);
	if (walk_dir(c->root, dir, &d, NULL) == FO_OK) sync_dir(d.p);
	pp_log_event("files_delete", "path=%s items=%u ms=%llu result=%s", rel,
	             c->prog ? atomic_load(&c->prog->items_done) - base : 0, (unsigned long long)(pp_now_ms() - t0),
	             r == FO_OK ? "ok" : r == FO_CANCELLED ? "cancelled" : "failed");
	return r;
}

int pp_fo_delete(const struct pp_fo_ctx *c, const char *rel)
{
	return delete_one(c, rel, 1);
}

/* One journal line: a copy's temporary file or folder removed, or a case-only rename
 * finished. 1 if something was done. */
static int cleanup_line(const char *root, char *line)
{
	char *rel = strchr(line, '\t'), *name = NULL;
	if (rel) {
		*rel++ = 0;
		name = strchr(rel, '\t');
		if (name) *name++ = 0;
	}
	struct pbuf b;
	struct stat st;
	int done = 0;
	/* Only ever one of the temporary names, outside PaperPlane, on GAMES. */
	int ok = rel && pp_fo_rel_ok(rel) && *rel && pp_fo_is_temp_name(pp_fo_base(rel)) &&
	         pp_fo_protection(rel) != FO_READONLY;
	int r = ok ? walk(root, rel, &b, &st) : FO_BAD_PATH;
	if (!strcmp(line, "copy") && !strncmp(pp_fo_base(rel ? rel : ""), ".pp-tmp-", 8) && r == FO_OK) {
		r = rm_tree(&b, 0, NULL, st.st_dev);
		done = r == FO_OK;
		pp_log_event("files_cleanup", "removed=%s result=%s", rel, r == FO_OK ? "ok" : pp_fo_strerror(r));
	} else if (!strcmp(line, "rename") && name && pp_fo_name_check_long(name) == NAME_OK && r == FO_OK &&
	           !strncmp(pp_fo_base(rel), ".pp-ren-", 8)) {
		char dir[PP_FO_REL_MAX];
		struct pbuf d;
		pp_fo_parent(rel, dir, sizeof dir);
		if (walk_dir(root, dir, &d, NULL) == FO_OK && clash(d.p, name, NULL, NULL) == 0 && pb_push(&d, name) >= 0 &&
		    rename_synced(b.p, d.p) == 0) {
			done = 1;
			pp_log_event("files_cleanup", "renamed=%s to=%s", rel, name);
		} else {
			pp_log_event("files_cleanup", "left=%s to=%s why=name_taken_or_error", rel, name);
		}
	} else {
		pp_log_event("files_cleanup", "nothing_to_do=%s", rel ? rel : "?");
	}
	return done;
}

int pp_fo_cleanup(const char *root)
{
	char p[PATH_CAP];
	size_t n;
	int done = 0;
	if (journal_path(root, p, sizeof p, "") < 0) return 0;
	char *text = journal_read(root, &n);
	if (!text) return 0;
	for (char *at = text; n && *at;) {
		char *end = strchr(at, '\n');
		if (end) *end = 0;
		if (*at) done += cleanup_line(root, at);
		if (!end) break;
		at = end + 1;
	}
	free(text);
	unlink(p);
	return done;
}

/* ---- several items: the Files screen's selection ---- */

const char *pp_fo_errname(int err)
{
	static const char *const name[FO_ERR_COUNT] = {
		[FO_OK] = "ok", [FO_CANCELLED] = "cancelled", [FO_BAD_NAME] = "bad_name", [FO_BAD_PATH] = "bad_path",
		[FO_PROTECTED] = "protected", [FO_EXISTS] = "name_taken", [FO_NOT_FOUND] = "not_found",
		[FO_NOT_DIR] = "not_a_folder", [FO_NO_SPACE] = "no_space", [FO_TOO_BIG] = "over_4gb",
		[FO_INTO_ITSELF] = "into_itself", [FO_SAME_PLACE] = "same_folder", [FO_OTHER_CARD] = "other_card",
		[FO_NOT_SUPPORTED] = "link_or_special",
		[FO_TOO_DEEP] = "too_deep", [FO_IO] = "io",
	};
	return err >= 0 && err < FO_ERR_COUNT && name[err] ? name[err] : "error";
}

const char *pp_fo_errshort(int err)
{
	static const char *const text[FO_ERR_COUNT] = {
		[FO_OK] = N_("Done"), [FO_CANCELLED] = N_("Cancelled"), [FO_BAD_NAME] = N_("Invalid name"), [FO_BAD_PATH] = N_("Invalid location"),
		[FO_PROTECTED] = N_("Protected"), [FO_EXISTS] = N_("Name taken"), [FO_NOT_FOUND] = N_("Not found"),
		[FO_NOT_DIR] = N_("Not a folder"), [FO_NO_SPACE] = N_("No space"), [FO_TOO_BIG] = N_("Too large"),
		[FO_INTO_ITSELF] = N_("Into itself"), [FO_SAME_PLACE] = N_("Same folder"), [FO_OTHER_CARD] = N_("Other card"),
		[FO_NOT_SUPPORTED] = N_("Unsupported"),
		[FO_TOO_DEEP] = N_("Path too long"), [FO_IO] = N_("Card error"),
	};
	return err >= 0 && err < FO_ERR_COUNT && text[err] ? text[err] : N_("Error");
}

static const char *const g_op_name[] = { "copy", "move", "delete" };

/* The batch's item at name, as a path. */
static int batch_rel(const struct pp_fo_batch *b, const char *name, char *out, size_t len)
{
	int n = *b->dir ? snprintf(out, len, "%s/%s", b->dir, name) : snprintf(out, len, "%s", name);
	return n > 0 && (size_t)n < len && *name && pp_fo_rel_ok(out) ? 0 : -1;
}

/* The space a batch of copies needs, and its totals for the progress. Items the copy will
 * refuse anyway are left out of it. */
static int batch_plan(const struct pp_fo_ctx *c, const struct pp_fo_batch *b, struct plan *p)
{
	char rel[PP_FO_REL_MAX];
	const char *name = b->names;
	for (size_t i = 0; i < b->count; i++, name += strlen(name) + 1) {
		struct pbuf s;
		struct stat st;
		if (batch_rel(b, name, rel, sizeof rel) < 0 || walk(c->root, rel, &s, &st) != FO_OK) continue;
		if (S_ISDIR(st.st_mode) && pp_fo_within(b->to, rel)) continue;
		struct plan one = { 0, 0, 0, 0, p->cluster };
		int r = plan_tree(&s, 0, &one, c, st.st_dev);
		if (r == FO_CANCELLED) return r;
		if (r != FO_OK) continue;
		p->bytes += one.bytes;
		p->on_card += one.on_card;
		p->files += one.files;
		p->dirs += one.dirs;
	}
	return FO_OK;
}

int pp_fo_batch_run(const struct pp_fo_ctx *c, const struct pp_fo_batch *b, struct pp_fo_report *r)
{
	struct pp_fo_progress *pg = c->prog;
	char rel[PP_FO_REL_MAX], made[1024 + 32];
	uint64_t t0 = pp_now_ms();
	struct pbuf to;
	memset(r, 0, sizeof *r);
	r->stop = FO_OK;
	if (pg) {
		atomic_store(&pg->batch_count, (unsigned)b->count);
		atomic_store(&pg->batch_at, 0);
	}
	if (b->op < FO_OP_COPY || b->op > FO_OP_DELETE) return r->stop = FO_BAD_PATH;
	if (b->op != FO_OP_DELETE) {
		/* The destination first: if it can't take anything, nothing is tried. */
		int k = walk_dir(c->root, b->to ? b->to : "", &to, NULL);
		if (k == FO_OK && !pp_fo_can_write_in(b->to)) k = FO_PROTECTED;
		if (k != FO_OK) {
			r->untouched = (unsigned)b->count;
			pp_log_event("files_batch", "op=%s items=%zu to=%s result=%s", g_op_name[b->op], b->count, b->to,
			             pp_fo_errname(k));
			return r->stop = k;
		}
	}
	if (b->op == FO_OP_COPY) {
		/* All of the space before anything is written, as for one item. */
		struct plan p = { 0, 0, 0, 0, 0 };
		uint64_t avail, total;
		if (space_at(to.p, &avail, &total, &p.cluster) < 0) { r->untouched = (unsigned)b->count; return r->stop = fail("statvfs", to.p); }
		int k = batch_plan(c, b, &p);
		if (k != FO_OK) { r->untouched = (unsigned)b->count; return r->stop = k; }
		r->need = p.on_card + 2 * p.cluster;
		r->free = avail;
		if (pg) {
			atomic_store(&pg->bytes_total, p.bytes);
			atomic_store(&pg->items_total, p.files + p.dirs);
		}
		if (r->need > avail) {
			r->untouched = (unsigned)b->count;
			pp_log_event("files_batch", "op=copy items=%zu need=%llu free=%llu result=no_space", b->count, r->need, r->free);
			return r->stop = FO_NO_SPACE;
		}
	} else if (pg && b->op == FO_OP_DELETE) {
		unsigned n = 0;
		const char *name = b->names;
		for (size_t i = 0; i < b->count; i++, name += strlen(name) + 1) {
			struct pbuf s;
			struct stat st;
			if (batch_rel(b, name, rel, sizeof rel) == 0 && pp_fo_can_change(rel) && walk(c->root, rel, &s, &st) == FO_OK)
				n += S_ISDIR(st.st_mode) ? count_tree(&s, 0, c) : 1;
		}
		atomic_store(&pg->items_total, n);
	} else if (pg) {
		atomic_store(&pg->items_total, (unsigned)b->count);
	}
	const char *name = b->names;
	for (size_t i = 0; i < b->count; i++, name += strlen(name) + 1) {
		if (cancelled(c)) { r->stop = FO_CANCELLED; r->untouched = (unsigned)(b->count - i); break; }
		if (pg) atomic_store(&pg->batch_at, (unsigned)i + 1);
		int k = FO_BAD_PATH;
		made[0] = 0;
		if (batch_rel(b, name, rel, sizeof rel) == 0) {
			switch (b->op) {
			case FO_OP_COPY: k = copy_one(c, rel, b->to, NULL, 0, NULL, made, sizeof made, 0); break;
			case FO_OP_MOVE:
				k = pp_fo_move(c, rel, b->to);
				if (pg) atomic_fetch_add(&pg->items_done, 1);
				break;
			default: k = delete_one(c, rel, 0); break;
			}
		}
		if (k == FO_OK) {
			r->done++;
			if (b->op == FO_OP_COPY && strcmp(made, name)) r->renamed++;
		} else if (k == FO_CANCELLED || k == FO_NO_SPACE || k == FO_IO) {
			/* The card is full or failing, or B: the rest would go the same way. */
			r->stop = k;
			r->untouched = (unsigned)(b->count - i);
			break;
		} else {
			if (!r->refused++) {
				r->first_refusal = k;
				snprintf(r->first_name, sizeof r->first_name, "%s", name);
			} else if (k != r->first_refusal) {
				r->mixed = 1;
			}
			pp_log_event("files_batch_skip", "path=%s%s%s why=%s", b->dir, *b->dir ? "/" : "", name, pp_fo_errname(k));
		}
	}
	r->bytes = pg && b->op == FO_OP_COPY ? atomic_load(&pg->bytes_done) : 0;
	pp_log_event("files_batch", "op=%s items=%zu done=%u renamed=%u refused=%u untouched=%u bytes=%llu ms=%llu result=%s",
	             g_op_name[b->op], b->count, r->done, r->renamed, r->refused, r->untouched, r->bytes,
	             (unsigned long long)(pp_now_ms() - t0), pp_fo_errname(r->stop));
	return r->stop;
}

/* ---- Info ---- */

int pp_fo_info(const struct pp_fo_ctx *c, const char *rel, struct pp_fo_info *out)
{
	struct pbuf b;
	struct stat st;
	memset(out, 0, sizeof *out);
	int r = walk(c->root, rel, &b, &st);
	if (r != FO_OK) return r;
	out->kind = S_ISDIR(st.st_mode) ? FO_KIND_DIR : S_ISREG(st.st_mode) ? FO_KIND_FILE : FO_KIND_OTHER;
	out->size = S_ISREG(st.st_mode) ? (unsigned long long)st.st_size : 0;
	out->mtime = (long long)st.st_mtime;
	out->read_only = !(st.st_mode & S_IWUSR);
	return FO_OK;
}

static int tally_tree(struct pbuf *b, int depth, const struct pp_fo_ctx *c, struct pp_fo_tally *t, dev_t dev, int games)
{
	DIR *d = opendir(b->p);
	if (!d) return fail("opendir", b->p);
	struct dirent *e;
	int rc = FO_OK;
	while (rc == FO_OK && (e = readdir(d))) {
		if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
		if (cancelled(c)) { rc = FO_CANCELLED; break; }
#ifdef PP_FO_TEST_HOOKS
		if (pp_fo_hooks.chunk_delay_us) usleep(pp_fo_hooks.chunk_delay_us / 10);
#endif
		struct stat st;
		long old = pb_push(b, e->d_name);
		if (old < 0) { rc = FO_TOO_DEEP; break; }
		if (lstat(b->p, &st) < 0) {
			atomic_fetch_add(&t->other, 1);
		} else if (S_ISREG(st.st_mode)) {
			atomic_fetch_add(&t->files, 1);
			atomic_fetch_add(&t->bytes, (unsigned long long)st.st_size);
		} else if (S_ISDIR(st.st_mode) && (st.st_dev == dev || (games && top_of(e->d_name)))) {
			atomic_fetch_add(&t->dirs, 1);
			if (depth + 1 < PP_FO_DEPTH) rc = tally_tree(b, depth + 1, c, t, st.st_dev, 0);
		} else {
			atomic_fetch_add(&t->other, 1);
		}
		pb_pop(b, old);
	}
	closedir(d);
	return rc;
}

int pp_fo_tally(const struct pp_fo_ctx *c, const char *rel, struct pp_fo_tally *t)
{
	struct pbuf b;
	struct stat st;
	int r = walk_dir(c->root, rel, &b, &st);
	if (r != FO_OK) return r;
	return tally_tree(&b, 0, c, t, st.st_dev, !*rel);
}

/* ---- for the file transfer server ---- */

int pp_fo_private(const char *rel)
{
	if (pp_fo_within(rel, "PaperPlane/wifi") || pp_fo_within(rel, "PaperPlane/accounts")) return 1;
	/* The network services' keys and settings (PaperPlane's ppts and ppsync): Tailscale's sign-in, Syncthing's keys,
	 * configuration and database. */
	if (pp_fo_within(rel, "PaperPlane/tailscale") || pp_fo_within(rel, "PaperPlane/sync")) return 1;
	/* The Wi-Fi self-test's files at the top of PaperPlane (PaperPlane's ppwifi): wifi-test.txt and
	 * wifi-test-done.txt hold a network's name and password. */
	if (!pp_fo_within(rel, "PaperPlane") || strlen(rel) <= 11) return 0;
	return !strchr(rel + 11, '/') && !ci_ncmp(rel + 11, "wifi-test", 9);
}

/* CON, PRN, AUX, NUL, COM1-9, LPT1-9, alone or with an extension: vfat makes them, but Windows
 * can't open them when the card is in a PC. */
static int windows_reserved(const char *name)
{
	static const char *const dev[] = { "CON", "PRN", "AUX", "NUL" };
	size_t stem = strcspn(name, ".");
	for (size_t i = 0; i < sizeof dev / sizeof dev[0]; i++)
		if (stem == 3 && !ci_ncmp(name, dev[i], 3)) return 1;
	return stem == 4 && (!ci_ncmp(name, "COM", 3) || !ci_ncmp(name, "LPT", 3)) && name[3] >= '1' && name[3] <= '9';
}

enum pp_fo_name pp_fo_name_check_long(const char *name)
{
	size_t n = strlen(name), units = 0;
	enum pp_fo_name r = component_check(name, n, COMPONENT_MAX);
	if (r != NAME_OK) return r;
	if (pp_fo_is_temp_name(name) || windows_reserved(name)) return NAME_DOTS;
	/* UTF-16 units, as FAT counts: one per character, two for one past U+FFFF (4 bytes in UTF-8). */
	for (size_t i = 0; i < n; i++) {
		unsigned char ch = (unsigned char)name[i];
		if ((ch & 0xC0) != 0x80) units++;
		if (ch >= 0xF0) units++;
	}
	return units > 255 ? NAME_LONG : NAME_OK;
}

int pp_fo_stat(const struct pp_fo_ctx *c, const char *rel, struct stat *st)
{
	struct pbuf b;
	return walk(c->root, rel, &b, st);
}

int pp_fo_open(const struct pp_fo_ctx *c, const char *rel, int *fd, struct stat *st)
{
	struct pbuf b;
	struct stat s;
	*fd = -1;
	int r = walk(c->root, rel, &b, &s);
	if (r != FO_OK) return r;
	if (S_ISDIR(s.st_mode)) { *st = s; return FO_OK; }
	if (!S_ISREG(s.st_mode)) return FO_NOT_SUPPORTED;
	int f = open(b.p, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
	if (f < 0) return fail("open", b.p);
	if (fstat(f, st) < 0 || st->st_ino != s.st_ino || st->st_dev != s.st_dev || !S_ISREG(st->st_mode)) {
		close(f);
		return FO_NOT_FOUND;
	}
	*fd = f;
	return FO_OK;
}

static void put_journal_line(const struct pp_fo_put *p, char *line, size_t len)
{
	snprintf(line, len, "copy\t%s%s%s\n", p->dir, *p->dir ? "/" : "", p->tmp);
}

static int put_tmp_path(const struct pp_fo_ctx *c, const struct pp_fo_put *p, struct pbuf *b, const char *name)
{
	if (pb_set(b, c->root, p->dir) < 0 || pb_push(b, name) < 0) return FO_TOO_DEEP;
	return FO_OK;
}

int pp_fo_put_begin(const struct pp_fo_ctx *c, const char *rel, uint64_t size, int replace, uint64_t reserved,
                    struct pp_fo_put *p)
{
	struct pbuf d, t;
	char line[PP_FO_REL_MAX + 300], exrel[PP_FO_REL_MAX];
	uint64_t avail, total;
	memset(p, 0, sizeof *p);
	p->fd = -1;
	p->size = size;
	if (!*rel || !pp_fo_rel_ok(rel)) return FO_BAD_PATH;
	const char *name = pp_fo_base(rel);
	if (pp_fo_name_check_long(name) != NAME_OK) return FO_BAD_NAME;
	pp_fo_parent(rel, p->dir, sizeof p->dir);
	int r = walk_dir(c->root, p->dir, &d, NULL);
	if (r != FO_OK) return r;
	if (!pp_fo_can_write_in(p->dir)) return FO_PROTECTED;
	int k = entry_named(d.p, name, p->name, sizeof p->name);
	if (k < 0) return fail("look in", d.p);
	if (k) {
		struct stat ex;
		struct pbuf e = d;
		if (!replace) return FO_EXISTS;
		if (pb_push(&e, p->name) < 0 || join_rel(p->dir, p->name, exrel, sizeof exrel) < 0) return FO_TOO_DEEP;
		if (lstat(e.p, &ex) < 0) return fail("lstat", e.p);
		if (S_ISDIR(ex.st_mode)) return FO_EXISTS;
		if (!S_ISREG(ex.st_mode)) return FO_NOT_SUPPORTED;
		if (!pp_fo_can_change(exrel)) return FO_PROTECTED;
		p->replace = 1;
	} else {
		snprintf(p->name, sizeof p->name, "%s", name);
	}
	if (size != PP_FO_SIZE_UNKNOWN && size > PP_FO_FAT_MAX) return FO_TOO_BIG;
	{
		uint64_t cl;
		if (space_at(d.p, &avail, &total, &cl) < 0) return fail("statvfs", d.p);
		uint64_t need = round_up(size == PP_FO_SIZE_UNKNOWN ? 0 : size, cl) + 2 * cl + reserved;
		if (need > avail) {
			pp_log_event("files_put", "path=%s need=%llu free=%llu result=no_space", rel, (unsigned long long)need,
			             (unsigned long long)avail);
			return FO_NO_SPACE;
		}
	}
	if (temp_name(d.p, "tmp", p->tmp) < 0) return FO_IO;
	put_journal_line(p, line, sizeof line);
	if (journal_add(c->root, line) < 0) return fail("journal", JOURNAL);
	if ((r = put_tmp_path(c, p, &t, p->tmp)) != FO_OK) { journal_drop(c->root, line); return r; }
	p->fd = open(t.p, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
	if (p->fd < 0) {
		r = fail("create", t.p);
		journal_drop(c->root, line);
		return r;
	}
	p->t0 = pp_now_ms();
	return FO_OK;
}

int pp_fo_put_write(struct pp_fo_put *p, const struct pp_fo_ctx *c, const void *buf, size_t n)
{
	const char *s = buf;
	if (p->fd < 0) return FO_IO;
	if (p->done + n > PP_FO_FAT_MAX) return FO_TOO_BIG;
	if (p->size != PP_FO_SIZE_UNKNOWN && p->done + n > p->size) return FO_IO;
	for (size_t at = 0; at < n;) {
		ssize_t w;
#ifdef PP_FO_TEST_HOOKS
		if (pp_fo_hooks.fail_after >= 0 && (long long)(p->done + (n - at)) > pp_fo_hooks.fail_after) {
			errno = pp_fo_hooks.fail_errno;
			w = -1;
		} else
#endif
		w = write(p->fd, s + at, n - at);
		if (w < 0) {
			if (errno == EINTR) continue;
			char q[PATH_CAP];
			snprintf(q, sizeof q, "%s/%s%s%s", c->root, p->dir, *p->dir ? "/" : "", p->tmp);
			return fail("write", q);
		}
		at += (size_t)w;
		p->done += (uint64_t)w;
		p->unsynced += (uint64_t)w;
	}
	if (p->unsynced >= SYNC_EVERY) {
		if (fdatasync(p->fd) < 0) return fail("fdatasync", p->tmp);
		p->unsynced = 0;
	}
	return FO_OK;
}

void pp_fo_put_abort(struct pp_fo_put *p, const struct pp_fo_ctx *c)
{
	struct pbuf t;
	char line[PP_FO_REL_MAX + 300];
	if (!p->tmp[0]) return;
	if (p->fd >= 0) close(p->fd);
	p->fd = -1;
	if (put_tmp_path(c, p, &t, p->tmp) == FO_OK && unlink(t.p) < 0 && errno != ENOENT)
		pp_log("files: temporary %s not removed: %s", t.p, strerror(errno));
	put_journal_line(p, line, sizeof line);
	journal_drop(c->root, line);
	pp_log_event("files_put", "path=%s%s%s bytes=%llu ms=%llu result=aborted", p->dir, *p->dir ? "/" : "", p->name,
	             (unsigned long long)p->done, (unsigned long long)(pp_now_ms() - p->t0));
	p->tmp[0] = 0;
}

int pp_fo_put_commit(struct pp_fo_put *p, const struct pp_fo_ctx *c, long long mtime)
{
	struct pbuf t, f, d;
	struct stat st;
	char line[PP_FO_REL_MAX + 300];
	int r = FO_OK;
	if (p->fd < 0) return FO_IO;
	if (p->size != PP_FO_SIZE_UNKNOWN && p->done != p->size) r = FO_IO;
	if (r == FO_OK && fsync(p->fd) < 0) r = fail("fsync", p->tmp);
	if (r == FO_OK && mtime >= 0) {
		struct timespec ts[2];
		ts[0].tv_sec = (time_t)mtime; ts[0].tv_nsec = 0;
		ts[1].tv_sec = (time_t)mtime; ts[1].tv_nsec = 0;
		futimens(p->fd, ts);
	}
	if (close(p->fd) < 0 && r == FO_OK) r = fail("close", p->tmp);
	p->fd = -1;
	if (r == FO_OK && ((r = put_tmp_path(c, p, &t, p->tmp)) == FO_OK) && (r = put_tmp_path(c, p, &f, p->name)) == FO_OK &&
	    (r = walk_dir(c->root, p->dir, &d, NULL)) == FO_OK) {
		/* What is there now: a new name taken meanwhile is not replaced; a replaced file must
		 * still be a file. */
		if (!p->replace) {
			int k = clash(d.p, p->name, NULL, NULL);
			if (k != 0) r = k < 0 ? fail("look in", d.p) : FO_EXISTS;
		} else if (lstat(f.p, &st) == 0 && !S_ISREG(st.st_mode)) {
			r = FO_EXISTS;
		}
		if (r == FO_OK && rename_synced(t.p, f.p) < 0) r = fail("rename", t.p);
	}
	if (r != FO_OK) {
		pp_fo_put_abort(p, c);
		return r;
	}
	sync_dir(d.p);
	put_journal_line(p, line, sizeof line);
	journal_drop(c->root, line);
	pp_log_event("files_put", "path=%s%s%s bytes=%llu ms=%llu result=ok%s", p->dir, *p->dir ? "/" : "", p->name,
	             (unsigned long long)p->done, (unsigned long long)(pp_now_ms() - p->t0), p->replace ? " replaced=1" : "");
	p->tmp[0] = 0;
	return FO_OK;
}

int pp_fo_move_to(const struct pp_fo_ctx *c, const char *rel, const char *dir, const char *name, int replace,
                  int *replaced)
{
	struct pbuf b, d;
	struct stat self, ds, ex;
	char from[PP_FO_REL_MAX], target[1024], exrel[PP_FO_REL_MAX];
	if (replaced) *replaced = 0;
	if (pp_fo_name_check_long(name) != NAME_OK) return FO_BAD_NAME;
	int r = walk(c->root, rel, &b, &self);
	if (r != FO_OK) return r;
	if (!may_change(c->root, rel, &self)) return FO_PROTECTED;
	if ((r = walk_dir(c->root, dir, &d, &ds)) != FO_OK) return r;
	if (!pp_fo_can_write_in(dir)) return FO_PROTECTED;
	if ((S_ISDIR(self.st_mode) && pp_fo_within(dir, rel)) || holds(c->root, &self, d.p)) return FO_INTO_ITSELF;
	if (ds.st_dev != self.st_dev) return FO_OTHER_CARD; /* before anything there is replaced */
	pp_fo_parent(rel, from, sizeof from);
	const char *old = pp_fo_base(rel);
	struct pbuf fb;
	struct stat fs;
	int same_dir = walk(c->root, from, &fb, &fs) == FO_OK && fs.st_ino == ds.st_ino && fs.st_dev == ds.st_dev;
	if (same_dir && !strcmp(old, name)) return FO_SAME_PLACE;
	if (same_dir && ci_eq(old, name)) return pp_fo_rename(c, rel, name); /* case only */
	int k = entry_named(d.p, name, target, sizeof target);
	if (k < 0) return fail("look in", d.p);
	if (k) {
		struct pbuf e = d;
		if (!replace) return FO_EXISTS;
		if (pb_push(&e, target) < 0 || join_rel(dir, target, exrel, sizeof exrel) < 0) return FO_TOO_DEEP;
		if (lstat(e.p, &ex) < 0) return fail("lstat", e.p);
		if (ex.st_ino == self.st_ino && ex.st_dev == self.st_dev) return FO_SAME_PLACE;
		if (pp_fo_within(rel, exrel)) return FO_INTO_ITSELF;
		if (!may_change(c->root, exrel, &ex)) return FO_PROTECTED;
		if (S_ISDIR(ex.st_mode) || !S_ISREG(self.st_mode)) {
			/* A folder replaced, or a file by a folder: what is there goes first. A file by a file
			 * is one rename(), which replaces it. */
			if ((r = rm_tree(&e, 0, NULL, ds.st_dev)) != FO_OK) return r;
		}
		if (replaced) *replaced = 1;
	} else {
		snprintf(target, sizeof target, "%s", name);
	}
	long o = pb_push(&d, target);
	if (o < 0) return FO_TOO_DEEP;
	if (rename_moved(c->root, b.p, d.p) < 0) return fail("rename", b.p);
	pb_pop(&d, o);
	sync_dir(d.p);
	if (!same_dir) sync_dir(fb.p);
	pp_log_event("files_move", "path=%s to=%s%s%s%s", rel, dir, *dir ? "/" : "", target, k ? " replaced=1" : "");
	return FO_OK;
}
