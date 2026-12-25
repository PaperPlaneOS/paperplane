/* SPDX-License-Identifier: GPL-3.0-or-later */
/* PaperPlane: file operations on GAMES, and the rules for its paths.
 *
 * Shared by the menu's Files screen and PaperPlane's file transfer server (ppxferd). PaperPlane owns this file; the
 * menu keeps a byte-identical copy (its src/features/fileops.pin), and a test on each side fails if they drift.
 *
 * Paths are relative to GAMES, the root passed in ("" is GAMES itself). pp_fo_clean() turns a path from outside into
 * one; ".." is never resolved, only refused. Every operation checks its paths again and refuses a symbolic link or
 * another filesystem on the way. Roms, Bios, Saves, States and Screenshots may each be another filesystem's: a games
 * card's folders, mounted over GAMES's. A component with a "~" must be a name its folder lists, so vfat's 8.3 aliases
 * cannot get round the rules.
 *
 * Names follow vfat: none of " * / : < > ? \ | or characters below 0x20, no trailing space or dot, not only dots, at
 * most 255 bytes, compared without case. A rename that only changes case goes through a temporary name, since on
 * vfat rename("a", "A") does nothing.
 *
 * Protection (pp_fo_protection), by name without case:
 *   FO_READONLY  PaperPlane, at the top, and everything in it. Browse and copy from only.
 *   FO_KEEP      Roms, Bios, Saves, States and Screenshots at the top, and Roms/<each system's folder>: never
 *                deleted, moved or renamed; what is in them is free. The same for one of the first five that a games
 *                card has in its Roms.
 *   FO_FREE      everything else.
 *
 * Safe writes: after a free-space check, a copy goes to a hidden temporary name in the destination folder, is
 * flushed, then renamed. The temporary path is first recorded in GAMES/PaperPlane/files-temp.txt, so pp_fo_cleanup()
 * removes one left by a power cut (or finishes a case-only rename) the next time Files opens or the server starts.
 * A move is a rename, so never from one card to the other (FO_OTHER_CARD).
 *
 * Every call is synchronous. One process at a time: the server runs only while the menu's File transfer screen is
 * open, never with Files. */
#ifndef PP_FILEOPS_H
#define PP_FILEOPS_H

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/stat.h>

/* N_ marks a text for the menu's translations (paperplane-menu src/core/lang.h, which defines it the same way): the
 * texts stay English here, and the menu translates them where it draws them. */
#ifndef N_
#define N_(s) s
#endif

/* The program that links this file provides these: a monotonic clock in ms, and its log (one
 * line each; never a password). The menu's are in its log.c, ppxferd has its own. */
uint64_t pp_now_ms(void);
void pp_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void pp_log_event(const char *event, const char *fmt, ...) __attribute__((format(printf, 2, 3)));

/* The system folders, Roms/<each>: kept (FO_KEEP). NULL ends the list. The program sets it before
 * its first operation, from the systems of its device's chip: the menu from its chip's list (its
 * src/systems.c, pp_system_folders; a menu unit test checks it), ppxferd from the image's GAMES
 * skeleton (its --systems: the folders in Roms/ there, which the image builder made from the
 * frontend's list). Until it is set, the list is empty: no Roms/<folder> is kept. */
extern const char *const *pp_fo_system_folders;
/* Where the games card itself is mounted. */
extern const char *pp_fo_games_card;

#define PP_FO_REL_MAX 2048   /* a relative path, with its NUL */
#define PP_FO_NAME_MAX 255   /* bytes in a new name */
#define PP_FO_FAT_MAX 0xFFFFFFFFull /* the largest file FAT32 can hold: 4 GiB less a byte */

enum pp_fo_err {
	FO_OK = 0,
	FO_CANCELLED,     /* stopped by the cancel flag: nothing left behind (a delete: what was
	                     removed so far stays removed) */
	FO_BAD_NAME,      /* pp_fo_name_check refused the new name */
	FO_BAD_PATH,      /* not a path inside GAMES, or a link or another filesystem on the way */
	FO_PROTECTED,     /* pp_fo_protection forbids it */
	FO_EXISTS,        /* a name that clashes is there already */
	FO_NOT_FOUND,
	FO_NOT_DIR,       /* a destination that is not a folder */
	FO_NO_SPACE,      /* checked before a copy, or the card filled up during one */
	FO_TOO_BIG,       /* a file over 4 GiB: FAT32 can't hold it */
	FO_INTO_ITSELF,   /* a folder copied or moved into itself */
	FO_SAME_PLACE,    /* moved to the folder it is in */
	FO_OTHER_CARD,    /* a move between GAMES and the games card */
	FO_NOT_SUPPORTED, /* a link, a device or a pipe: never on FAT */
	FO_TOO_DEEP,      /* folders more than PP_FO_DEPTH deep, or a path too long */
	FO_IO,            /* anything else from the filesystem: errno is logged */
	FO_ERR_COUNT
};
#define PP_FO_DEPTH 32

/* One line for the screen, "Not enough space" and the like. */
const char *pp_fo_strerror(int err);
/* The same for a copy: a folder copied into itself is "Can't copy a folder into itself" (a move's
 * is "Can't move a folder into itself"); every other error as pp_fo_strerror. */
const char *pp_fo_strerror_copy(int err);

enum pp_fo_name { NAME_OK = 0, NAME_EMPTY, NAME_DOTS, NAME_BAD_CHAR, NAME_END, NAME_LONG };
/* A name to be made: a new folder, a rename. */
enum pp_fo_name pp_fo_name_check(const char *name);
const char *pp_fo_name_problem(enum pp_fo_name why);

/* A path relative to GAMES, as the calls take it: 1 if usable. "" (GAMES) is usable here; each
 * call says whether it accepts it. Components: not empty, not only dots, no character vfat
 * refuses, no trailing space or dot, at most 1020 bytes; the whole under PP_FO_REL_MAX. */
int pp_fo_rel_ok(const char *rel);
/* Any path from outside, to a relative one in out. FO_OK or FO_BAD_PATH. */
int pp_fo_clean(const char *in, char *out, size_t len);
/* The parent of rel in out ("" for a top-level name), and the last component. */
void pp_fo_parent(const char *rel, char *out, size_t len);
const char *pp_fo_base(const char *rel);
/* rel is a or is inside a, by name without case. */
int pp_fo_within(const char *rel, const char *a);

enum pp_fo_prot { FO_FREE = 0, FO_KEEP, FO_READONLY };
enum pp_fo_prot pp_fo_protection(const char *rel);
/* A new item may go into this folder (not FO_READONLY). */
int pp_fo_can_write_in(const char *dir);
/* rel may be deleted, moved or renamed: FO_FREE and not GAMES itself. */
int pp_fo_can_change(const char *rel);
/* The temporary names: .pp-tmp- or .pp-ren- and 8 hex digits. */
int pp_fo_is_temp_name(const char *name);

struct pp_fo_progress {
	atomic_ullong bytes_done, bytes_total; /* copy */
	atomic_uint items_done, items_total;   /* files and folders: copy and delete */
	atomic_uint batch_at, batch_count;     /* a batch: the item it is on (from 1), and how many */
};

struct pp_fo_ctx {
	const char *root;             /* GAMES */
	atomic_int *cancel;           /* nonzero stops the call between chunks and entries; may be NULL */
	struct pp_fo_progress *prog;  /* may be NULL */
};

enum pp_fo_kind { FO_KIND_FILE = 0, FO_KIND_DIR, FO_KIND_OTHER };
struct pp_fo_entry {
	uint32_t off;      /* name, in pool */
	uint8_t kind;      /* enum pp_fo_kind */
	uint64_t size;     /* files */
	int64_t mtime;     /* seconds since 1970 */
};
struct pp_fo_list {
	struct pp_fo_entry *e;
	size_t count;
	char *pool;
};

/* Everything in a folder but "." and "..", folders first, then by name without case and with
 * numbers in order, as the menu's game lists. Sizes from lstat. */
int pp_fo_list(const struct pp_fo_ctx *c, const char *dir, struct pp_fo_list *out);
void pp_fo_list_free(struct pp_fo_list *l);
/* Free and total bytes where rel is: GAMES's filesystem, or the games card's. 0, or -1. */
int pp_fo_space(const char *root, const char *rel, uint64_t *avail, uint64_t *total);

/* A new folder named name in dir. */
int pp_fo_mkdir(const struct pp_fo_ctx *c, const char *dir, const char *name);
/* rel gets a new name in the same folder. A change of case only is done in two steps. */
int pp_fo_rename(const struct pp_fo_ctx *c, const char *rel, const char *name);
/* rel into the folder dir, keeping its name. A name already there is refused. */
int pp_fo_move(const struct pp_fo_ctx *c, const char *rel, const char *dir);
/* rel (a file or a folder) into the folder dir. If its name is taken there, the copy is
 * "name (2).ext", "(3)" and so on. The name used goes in made. */
int pp_fo_copy(const struct pp_fo_ctx *c, const char *rel, const char *dir, char *made, size_t made_len);
/* rel, and if it is a folder everything in it. */
int pp_fo_delete(const struct pp_fo_ctx *c, const char *rel);
/* What the journal says was left by an interrupted copy or rename: removed, or the rename
 * finished. Returns the number of items dealt with, 0 if there was nothing. */
int pp_fo_cleanup(const char *root);

/* A short reason for a log or a summary: "name_taken", "protected"... */
const char *pp_fo_errname(int err);
/* The same in words for a summary, "Skipped: 2 (Name taken)": "Name taken", "Protected"... */
const char *pp_fo_errshort(int err);

/* Several items of one folder at once: the marked items of the Files screen.
 *
 * Each item goes through pp_fo_copy, pp_fo_move or pp_fo_delete, with all their rules, one after
 * another. Before a copy, the free space is checked for all of them together (in whole
 * clusters, as for one): if it is short, nothing is written. The progress covers the whole
 * batch: bytes (copy) or files and folders (delete) of all the items, and batch_at of
 * batch_count. An item refused by the rules (protected, a name taken for a move, over 4 GB,
 * a link...) is skipped and counted; a copy whose name is taken gets "name (2)" as alone. A
 * cancel stops the whole batch: the items done stay done, the one under way goes as a single
 * one would (a copy's partial file removed), the rest are not touched. A full card or an
 * error from the card stops it too. */
enum pp_fo_op { FO_OP_COPY = 0, FO_OP_MOVE, FO_OP_DELETE };
struct pp_fo_batch {
	int op;              /* enum pp_fo_op */
	const char *dir;     /* the folder the items are in */
	const char *names;   /* count names, each ending in a NUL, one after another */
	size_t count;
	const char *to;      /* copy and move: the folder they go into */
};
struct pp_fo_report {
	unsigned done;       /* items copied, moved or deleted */
	unsigned renamed;    /* of those, copies made under another name: "name (2)" */
	unsigned refused;    /* items skipped by the rules */
	unsigned untouched;  /* items not reached: the batch stopped first */
	int first_refusal;   /* the first skipped item's reason, and its name */
	char first_name[PP_FO_NAME_MAX + 1];
	int mixed;           /* the skipped items had different reasons */
	int stop;            /* FO_OK, or why the batch stopped early: FO_CANCELLED, FO_NO_SPACE, FO_IO... */
	unsigned long long bytes, need, free; /* bytes copied; a copy's need and the free space */
};
/* Returns report->stop: FO_OK when every item was dealt with, done or skipped. */
int pp_fo_batch_run(const struct pp_fo_ctx *c, const struct pp_fo_batch *b, struct pp_fo_report *r);

/* One item, for Info: what it is, its size (a file), its date, whether the filesystem marks it
 * read only (the FAT read-only attribute). */
struct pp_fo_info {
	int kind;            /* enum pp_fo_kind */
	unsigned long long size;
	long long mtime;     /* seconds since 1970, UTC */
	int read_only;
};
int pp_fo_info(const struct pp_fo_ctx *c, const char *rel, struct pp_fo_info *out);
/* A folder's contents, counted for Info as it goes: the bytes of its files, and how many
 * files and folders are below it (the folder itself not counted), at any depth. Links and
 * special files are counted as other and never followed. Stops on the cancel flag. */
struct pp_fo_tally {
	atomic_ullong bytes;
	atomic_uint files, dirs, other;
};
int pp_fo_tally(const struct pp_fo_ctx *c, const char *rel, struct pp_fo_tally *t);

/* ---- for the file transfer server (ppxferd) ---- */

/* Never shown or served: the saved Wi-Fi networks and their passwords (PaperPlane/wifi, the
 * Wi-Fi self-test's files PaperPlane/wifi-test*), and PaperPlane/accounts, where account logins
 * live. By name without case. 1 if rel is or is inside one. */
int pp_fo_private(const char *rel);
/* A name the server may make: as pp_fo_name_check, but up to FAT's own limit (255 UTF-16
 * units, so longer in UTF-8 bytes), never one of the temporary names, and never a Windows device
 * name (CON, NUL.txt, COM1...: NAME_DOTS, "Invalid name"). */
enum pp_fo_name pp_fo_name_check_long(const char *name);

/* rel's lstat, after the checks every operation makes. */
int pp_fo_stat(const struct pp_fo_ctx *c, const char *rel, struct stat *st);
/* rel opened for reading, in *fd, with its fstat in *st. A folder: FO_OK, *fd -1. */
int pp_fo_open(const struct pp_fo_ctx *c, const char *rel, int *fd, struct stat *st);

/* A file written from a stream (an upload). Begin checks everything first: the folder is there
 * and writable, the name, the size (known, or PP_FO_SIZE_UNKNOWN) against 4 GiB and the free
 * space less what other uploads still need (reserved), and what is there: a file of that name
 * (without case) is replaced only with replace set, and keeps its own spelling; a folder is
 * FO_EXISTS. The data goes to a temporary name in the folder, recorded in the journal; commit
 * flushes it and renames it to its name, abort removes it. Nothing is ever written under the
 * final name before commit. */
#define PP_FO_SIZE_UNKNOWN UINT64_MAX
struct pp_fo_put {
	int fd;
	int replace;          /* an existing file is replaced at commit */
	uint64_t size;        /* expected, or PP_FO_SIZE_UNKNOWN */
	uint64_t done, unsynced;
	uint64_t t0;
	char dir[PP_FO_REL_MAX];
	char name[1024];      /* the final name in dir */
	char tmp[17];
};
int pp_fo_put_begin(const struct pp_fo_ctx *c, const char *rel, uint64_t size, int replace, uint64_t reserved,
                    struct pp_fo_put *p);
int pp_fo_put_write(struct pp_fo_put *p, const struct pp_fo_ctx *c, const void *buf, size_t n);
/* mtime: seconds since 1970 to give the file, or -1 for now. A known size must have been
 * written in full. */
int pp_fo_put_commit(struct pp_fo_put *p, const struct pp_fo_ctx *c, long long mtime);
void pp_fo_put_abort(struct pp_fo_put *p, const struct pp_fo_ctx *c);

/* rel (a file or folder) to dir/name, as WebDAV's COPY and MOVE: an item there already is
 * FO_EXISTS, or with replace set is replaced (a file by a file at once, through a temporary
 * name; anything else deleted first), keeping its spelling. *replaced: 1 if it was. A copy
 * checks the free space first and writes through a temporary name, as pp_fo_copy; a move in the
 * same folder that changes only case goes through pp_fo_rename. */
int pp_fo_copy_to(const struct pp_fo_ctx *c, const char *rel, const char *dir, const char *name, int replace,
                  int *replaced);
int pp_fo_move_to(const struct pp_fo_ctx *c, const char *rel, const char *dir, const char *name, int replace,
                  int *replaced);

#ifdef PP_FO_TEST_HOOKS
/* Host tests only, never in the device build. free_bytes: what pp_fo_space reports
 * (UINT64_MAX: the real value). fail_after: a write fails with fail_errno once this many bytes
 * of a copy are written (-1: never). chunk_delay_us: a pause after each chunk, so that a test
 * can see the progress and cancel (and a tenth of it for each entry Info counts). Set from PP_FAKE_FREE_BYTES, PP_FAKE_WRITE_FAIL_AFTER and
 * PP_FAKE_COPY_DELAY_US by pp_fo_hooks_from_env(). */
struct pp_fo_hooks {
	uint64_t free_bytes;
	long long fail_after;
	int fail_errno;
	unsigned chunk_delay_us;
};
extern struct pp_fo_hooks pp_fo_hooks;
void pp_fo_hooks_from_env(void);
#endif

#endif
