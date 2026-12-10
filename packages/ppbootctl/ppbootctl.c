/* SPDX-License-Identifier: GPL-2.0-only */
/* ppbootctl: reads and writes the boot control record (ppbc.h) on the card.
 * GPL-2.0-only, as ppbc.h, which it shares with U-Boot's ppslot command. Written here; no code taken from elsewhere.
 *
 * Commands (DEV: the card's whole-disk device, default /dev/mmcblk0; SLOT: 2 or 4):
 *
 *   ppbootctl show [DEV]                   valid=0|1 copy=8|9|none good= trial= tries=
 *                                          last=none|passed|failed seq= (the current record)
 *   ppbootctl boot [CMDLINE]               after the menu's first frame: on a trial start (pp_bc=trial)
 *                                          marks the running slot good, on a fallback start
 *                                          (pp_bc=fallback) records the failed trial; the slot and the
 *                                          card come from root=<disk>p<N>, an absolute path (CMDLINE: a
 *                                          file holding the kernel command line, default /proc/cmdline)
 *   ppbootctl good SLOT [DEV]              the trial of SLOT passed: SLOT becomes the good slot
 *   ppbootctl failed SLOT [DEV]            the trial failed; SLOT is the good slot, running
 *   ppbootctl trial RUNNING NEXT TRIES [DEV]   start NEXT on trial with TRIES tries (1-3)
 *   ppbootctl reset [DEV]                  zeroes both copies: the card starts as freshly flashed
 *
 * A change is one 512-byte write of the copy that does not hold the current record (ppbc.h), fsync,
 * then a read back that must match. Exit codes:
 * 0 done (boot: also when the command line asks for nothing), 1 usage, 2 refused (the record does
 * not allow it), 3 I/O error. Results are one line of key=value on stdout; messages on stderr.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "ppbc.h"

#define DEFAULT_DEV "/dev/mmcblk0"
#define DEFAULT_CMDLINE "/proc/cmdline"
#define CMDLINE_MAX 4096
#define DEV_MAX 256

static int die(int code, const char *what)
{
	fprintf(stderr, "ppbootctl: %s: %s\n", what, errno ? strerror(errno) : "failed");
	return code;
}

/* Both copies of the record (PPBC_COPIES_BYTES from sector PPBC_SECTOR). */
static int read_copies(const char *dev, uint8_t *two)
{
	int fd = open(dev, O_RDONLY | O_CLOEXEC);
	ssize_t n;

	if (fd < 0)
		return -1;
	n = pread(fd, two, PPBC_COPIES_BYTES, (off_t)PPBC_SECTOR * PPBC_SECTOR_BYTES);
	close(fd);
	if (n != (ssize_t)PPBC_COPIES_BYTES) {
		if (n >= 0)
			errno = EIO;
		return -1;
	}
	return 0;
}

/* count sectors from buf to sector PPBC_SECTOR + at, fsync, then read back and compared. */
static int write_sectors(const char *dev, const uint8_t *buf, unsigned int at, unsigned int count)
{
	uint8_t back[PPBC_COPIES_BYTES];
	size_t len = (size_t)count * PPBC_SECTOR_BYTES;
	off_t off = (off_t)(PPBC_SECTOR + at) * PPBC_SECTOR_BYTES;
	int fd = open(dev, O_RDWR | O_CLOEXEC);

	if (fd < 0)
		return -1;
	errno = 0;
	if (pwrite(fd, buf, len, off) != (ssize_t)len || fsync(fd) < 0 ||
	    pread(fd, back, len, off) != (ssize_t)len) {
		if (!errno)
			errno = EIO;
		close(fd);
		return -1;
	}
	if (close(fd) < 0)
		return -1;
	if (memcmp(back, buf, len)) {
		errno = EIO;
		return -1;
	}
	return 0;
}

static const char *last_name(unsigned int last)
{
	return last == PPBC_LAST_PASSED ? "passed" : last == PPBC_LAST_FAILED ? "failed" : "none";
}

/* The current record: copy= the sector it is in (none: neither copy valid, the default). */
static void print_record(const uint8_t *two)
{
	struct ppbc_record r;
	int cur = ppbc_read(two, &r);

	if (cur < 0)
		printf("valid=0 copy=none ");
	else
		printf("valid=1 copy=%u ", PPBC_SECTOR + (unsigned int)cur);
	printf("good=%u trial=%u tries=%u last=%s seq=%lu\n", r.good, r.trial, r.tries,
	       last_name(r.last), (unsigned long)r.seq);
}

static int parse_slot(const char *s, unsigned int *slot)
{
	if (!s || !s[0] || s[1] || (s[0] != '2' && s[0] != '4'))
		return -1;
	*slot = (unsigned int)(s[0] - '0');
	return 0;
}

static int parse_tries(const char *s, unsigned int *tries)
{
	if (!s || s[0] < '1' || s[0] > '0' + (int)PPBC_MAX_TRIES || s[1])
		return -1;
	*tries = (unsigned int)(s[0] - '0');
	return 0;
}

/* Reads both copies, lets change() make the new sector and its copy, writes that one sector.
 * change returns -1 to refuse. */
static int update(const char *dev, const char *what,
		  int (*change)(const uint8_t *two, unsigned int a, unsigned int b, unsigned int c,
				uint8_t *out, unsigned int *at),
		  unsigned int a, unsigned int b, unsigned int c)
{
	uint8_t two[PPBC_COPIES_BYTES], out[PPBC_SECTOR_BYTES];
	unsigned int at;

	if (read_copies(dev, two) < 0)
		return die(3, dev);
	if (change(two, a, b, c, out, &at) < 0) {
		printf("result=refused action=%s ", what);
		print_record(two);
		return 2;
	}
	if (write_sectors(dev, out, at, 1) < 0)
		return die(3, "write");
	memcpy(two + at * PPBC_SECTOR_BYTES, out, PPBC_SECTOR_BYTES);
	printf("result=ok action=%s ", what);
	print_record(two);
	return 0;
}

static int do_good(const uint8_t *two, unsigned int slot, unsigned int b, unsigned int c, uint8_t *out,
		   unsigned int *at)
{
	(void)b;
	(void)c;
	return ppbc_mark_good(two, slot, out, at);
}

static int do_failed(const uint8_t *two, unsigned int slot, unsigned int b, unsigned int c, uint8_t *out,
		     unsigned int *at)
{
	(void)b;
	(void)c;
	return ppbc_mark_failed(two, slot, out, at);
}

static int do_trial(const uint8_t *two, unsigned int running, unsigned int next, unsigned int tries,
		    uint8_t *out, unsigned int *at)
{
	return ppbc_set_trial(two, running, next, tries, out, at);
}

/*
 * From the kernel command line: the pp_bc= word (empty without one) and, from root=<disk>p<N> (an
 * absolute path, /dev/mmcblk0p2 on the card), the card's device and the running slot. 0, or -1 when
 * root= is missing or not such a path.
 */
static int parse_cmdline(char *line, char *bc, size_t bc_len, char *dev, unsigned int *slot)
{
	char *word, *save = NULL;
	int have_root = 0;

	bc[0] = 0;
	for (word = strtok_r(line, " \t\n", &save); word; word = strtok_r(NULL, " \t\n", &save)) {
		if (!strncmp(word, "pp_bc=", 6)) {
			snprintf(bc, bc_len, "%s", word + 6);
		} else if (!strncmp(word, "root=/", 6)) {
			const char *path = word + 5;
			size_t len = strlen(path);

			have_root = 0;
			if (len < 3 || len >= DEV_MAX || path[len - 2] != 'p' ||
			    parse_slot(path + len - 1, slot) < 0)
				continue;
			memcpy(dev, path, len - 2);
			dev[len - 2] = 0;
			have_root = 1;
		}
	}
	return have_root ? 0 : -1;
}

static int cmd_boot(const char *path)
{
	char line[CMDLINE_MAX], bc[32], dev[DEV_MAX];
	unsigned int slot;
	ssize_t n;
	int fd = open(path, O_RDONLY | O_CLOEXEC);

	if (fd < 0)
		return die(3, path);
	n = read(fd, line, sizeof line - 1);
	close(fd);
	if (n < 0)
		return die(3, path);
	line[n] = 0;
	if (parse_cmdline(line, bc, sizeof bc, dev, &slot) < 0) {
		if (!bc[0]) {
			printf("result=none\n");
			return 0;
		}
		fprintf(stderr, "ppbootctl: pp_bc=%s without root=<disk>p<2|4>\n", bc);
		return 2;
	}
	if (!strcmp(bc, "trial"))
		return update(dev, "good", do_good, slot, 0, 0);
	if (!strcmp(bc, "fallback"))
		return update(dev, "failed", do_failed, slot, 0, 0);
	if (bc[0]) {
		fprintf(stderr, "ppbootctl: pp_bc=%s not known\n", bc);
		return 2;
	}
	printf("result=none\n");
	return 0;
}

static int usage(void)
{
	fprintf(stderr, "usage: ppbootctl show [DEV]\n"
			"       ppbootctl boot [CMDLINE]\n"
			"       ppbootctl good|failed SLOT [DEV]\n"
			"       ppbootctl trial RUNNING NEXT TRIES [DEV]\n"
			"       ppbootctl reset [DEV]\n");
	return 1;
}

int main(int argc, char **argv)
{
	uint8_t two[PPBC_COPIES_BYTES];
	unsigned int a, b, c;
	const char *cmd = argc > 1 ? argv[1] : "";

	setvbuf(stdout, NULL, _IOLBF, 0);
	if (!strcmp(cmd, "show") && argc <= 3) {
		const char *dev = argc == 3 ? argv[2] : DEFAULT_DEV;

		if (read_copies(dev, two) < 0)
			return die(3, dev);
		print_record(two);
		return 0;
	}
	if (!strcmp(cmd, "boot") && argc <= 3)
		return cmd_boot(argc == 3 ? argv[2] : DEFAULT_CMDLINE);
	if ((!strcmp(cmd, "good") || !strcmp(cmd, "failed")) && (argc == 3 || argc == 4)) {
		if (parse_slot(argv[2], &a) < 0)
			return usage();
		return update(argc == 4 ? argv[3] : DEFAULT_DEV, cmd, cmd[0] == 'g' ? do_good : do_failed,
			      a, 0, 0);
	}
	if (!strcmp(cmd, "trial") && (argc == 5 || argc == 6)) {
		if (parse_slot(argv[2], &a) < 0 || parse_slot(argv[3], &b) < 0 || parse_tries(argv[4], &c) < 0)
			return usage();
		return update(argc == 6 ? argv[5] : DEFAULT_DEV, "trial", do_trial, a, b, c);
	}
	if (!strcmp(cmd, "reset") && argc <= 3) {
		const char *dev = argc == 3 ? argv[2] : DEFAULT_DEV;

		memset(two, 0, sizeof two);
		if (write_sectors(dev, two, 0, PPBC_COPIES) < 0)
			return die(3, "write");
		printf("result=ok action=reset ");
		print_record(two);
		return 0;
	}
	return usage();
}
