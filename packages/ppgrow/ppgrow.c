/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ppgrow: makes the GAMES partition on the first boot (system/lib/paperplane/gamessetup.sh).
 * Written here; no code taken from elsewhere.
 *
 * The image has BOOT (p1), SYSTEM-A (p2) and SYSTEM-B (p4, an MBR entry whose sectors the image
 * does not write). The first boot adds p3 after SYSTEM-B, to the end of the card, and formats it
 * FAT32 "GAMES". The MBR entry is the setup's marker:
 *
 *   unfinished: type 0xDA (non-FS data), SETUP sectors (odd)
 *   finished:   type 0x0C (FAT32 LBA),   FINAL sectors (even)
 *
 * END = the card's size in sectors rounded down to 1 MiB (below 2^32), SETUP = END - P3START - 1,
 * FINAL = END - P3START - 2048. The FAT32 is FINAL sectors long in both states. The boot script
 * reads p3's size from sysfs on every boot: an odd size is the only case that needs this program.
 *
 * Commands. LAYOUT is DISK P1START P1SECTORS P2START P2SECTORS P4START P4SECTORS P3START (sectors
 * of 512 bytes):
 *
 *   ppgrow check  LAYOUT   prints disk= end= setup= final= p3=none|setup|final|other; exit 0
 *                          when p1, p2 and p4 are as given (p4: type 0x83, SYSTEM-B) and p3 starts
 *                          after p4, 2 when not (reason=)
 *   ppgrow create LAYOUT   p3 must be none (or ppgrow's setup entry): zeroes p3's first 8 sectors,
 *                          writes the setup entry, then BLKPG_ADD_PARTITION
 *   ppgrow finish LAYOUT   p3 must be ppgrow's setup entry (or already final): writes the final
 *                          entry, then BLKPG_RESIZE_PARTITION
 *   ppgrow probe  PART FINAL         prints zero (first sector all zero), ours (PaperPlane's FAT32 of FINAL
 *                                    sectors) or other
 *   ppgrow format PART FINAL HIDDEN  FAT32 of FINAL sectors on PART (opened O_EXCL: not if
 *                                    mounted). HIDDEN is p3's start, for alignment and the BPB.
 *
 * Every write is followed by fsync before the next step. format writes the boot sector and its
 * backup last, after the FATs and the root directory are on the card, so a valid boot sector
 * means a finished format. Exit codes: 0 done, 1 usage, 2 refused (the card is not as expected),
 * 3 I/O or kernel error. Messages go to stderr; results are one line of key=value on stdout.
 *
 * Built with -DPPGROW_TEST (host tests only, never in the image): PPGROW_STOP=NAME exits 99 at
 * that point, after its fsync, to stand in for a power cut. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* From the kernel's include/uapi/linux/fs.h and blkpg.h (unchanged since Linux 4.4): the build
 * container has musl but no kernel headers. */
#ifndef BLKSSZGET
#define BLKSSZGET _IO(0x12, 104)
#endif
#ifndef BLKGETSIZE64
#define BLKGETSIZE64 _IOR(0x12, 114, size_t)
#endif
#define BLKPG _IO(0x12, 105)
#define BLKPG_ADD_PARTITION 1
#define BLKPG_RESIZE_PARTITION 3
struct blkpg_ioctl_arg {
	int op;
	int flags;
	int datalen;
	void *data;
};
struct blkpg_partition {
	long long start;  /* bytes */
	long long length; /* bytes */
	int pno;
	char devname[64];
	char volname[64];
};

#define SECTOR 512u
#define MIB_SECTORS 2048u
/* Data area on a 4 MiB boundary of the card: the SD Association's allocation unit. */
#define ALIGN_SECTORS 8192u
/* p3 must be at least 1 GiB, or the card is "smaller than expected". */
#define MIN_FINAL 2097152u
#define TYPE_SETUP 0xDA
#define TYPE_FINAL 0x0C
#define FAT32_MIN_CLUSTERS 65525u
#define FAT32_MAX_CLUSTERS 0x0FFFFFF5u
#define MAX_SECTORS_PER_CLUSTER 64u /* 32 KiB */
#define OEM_NAME "PPLANE  "
#define LABEL "GAMES      "
#define CHUNK (1024u * 1024u)

#ifdef PPGROW_TEST
static void stop_point(const char *name)
{
	const char *s = getenv("PPGROW_STOP");
	if (s && !strcmp(s, name)) {
		fprintf(stderr, "ppgrow: test stop at %s\n", name);
		_exit(99);
	}
}
#else
#define stop_point(name) ((void)0)
#endif

static int die(int code, const char *what)
{
	fprintf(stderr, "ppgrow: %s: %s\n", what, errno ? strerror(errno) : "failed");
	return code;
}

static int parse_u32(const char *s, uint32_t *out)
{
	char *end;
	unsigned long long v;
	if (!s || !*s || *s < '0' || *s > '9')
		return -1;
	errno = 0;
	v = strtoull(s, &end, 10);
	if (errno || *end || v > 0xFFFFFFFFull)
		return -1;
	*out = (uint32_t)v;
	return 0;
}

static void put16(uint8_t *p, uint16_t v) { p[0] = v; p[1] = v >> 8; }
static void put32(uint8_t *p, uint32_t v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }
static uint16_t get16(const uint8_t *p) { return p[0] | p[1] << 8; }
static uint32_t get32(const uint8_t *p) { return p[0] | p[1] << 8 | p[2] << 16 | (uint32_t)p[3] << 24; }

static int write_all(int fd, const void *buf, size_t len, uint64_t off)
{
	const uint8_t *p = buf;
	while (len) {
		ssize_t n = pwrite(fd, p, len, (off_t)off);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return -1;
		p += n;
		len -= (size_t)n;
		off += (uint64_t)n;
	}
	return 0;
}

static int read_all(int fd, void *buf, size_t len, uint64_t off)
{
	uint8_t *p = buf;
	while (len) {
		ssize_t n = pread(fd, p, len, (off_t)off);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return -1;
		p += n;
		len -= (size_t)n;
		off += (uint64_t)n;
	}
	return 0;
}

static int sectors_of(int fd, uint64_t *out)
{
	uint64_t bytes;
	int ssz;
	if (ioctl(fd, BLKSSZGET, &ssz) < 0 || ssz != (int)SECTOR) {
		if (!errno)
			errno = EINVAL;
		return -1;
	}
	if (ioctl(fd, BLKGETSIZE64, &bytes) < 0)
		return -1;
	*out = bytes / SECTOR;
	return 0;
}

/* CHS for 255 heads and 63 sectors, as the image builder writes them. Linux and U-Boot read
 * only the LBA fields. */
static void chs(uint8_t *p, uint32_t lba)
{
	uint32_t cyl = lba / (255u * 63u);
	if (cyl > 1023) {
		p[0] = 0xFE; p[1] = 0xFF; p[2] = 0xFF;
		return;
	}
	p[0] = (lba / 63u) % 255u;
	p[1] = (lba % 63u + 1u) | ((cyl >> 2) & 0xC0);
	p[2] = cyl & 0xFF;
}

struct layout {
	const char *disk;
	uint32_t p1_start, p1_sectors, p2_start, p2_sectors, p4_start, p4_sectors, p3_start;
	uint64_t disk_sectors;
	uint32_t end, setup, final;
	uint8_t mbr[SECTOR];
	int fd;
	const char *p3; /* none, setup, final, other */
	const char *reason;
};

static int parse_layout(char **argv, struct layout *l)
{
	memset(l, 0, sizeof *l);
	l->fd = -1;
	l->disk = argv[0];
	if (parse_u32(argv[1], &l->p1_start) || parse_u32(argv[2], &l->p1_sectors) ||
	    parse_u32(argv[3], &l->p2_start) || parse_u32(argv[4], &l->p2_sectors) ||
	    parse_u32(argv[5], &l->p4_start) || parse_u32(argv[6], &l->p4_sectors) ||
	    parse_u32(argv[7], &l->p3_start))
		return -1;
	return 0;
}

static int entry_is(const uint8_t *e, uint8_t type, uint32_t start, uint32_t sectors)
{
	return e[4] == type && get32(e + 8) == start && get32(e + 12) == sectors;
}

static int all_zero(const uint8_t *p, size_t n)
{
	while (n--)
		if (*p++)
			return 0;
	return 1;
}

/* Opens the disk, reads the MBR and works out where p3 goes and what it is now. Returns 0 if
 * ppgrow may change the card (reason empty), 2 if not, 3 on an I/O error. */
static int load(struct layout *l, int flags)
{
	const uint8_t *e1 = l->mbr + 446, *e2 = e1 + 16, *e3 = e2 + 16, *e4 = e3 + 16;
	uint64_t end;
	l->fd = open(l->disk, flags | O_CLOEXEC);
	if (l->fd < 0)
		return die(3, l->disk);
	if (sectors_of(l->fd, &l->disk_sectors) < 0)
		return die(3, "disk size");
	if (read_all(l->fd, l->mbr, SECTOR, 0) < 0)
		return die(3, "read MBR");
	end = l->disk_sectors / MIB_SECTORS * MIB_SECTORS;
	if (end > 0xFFFFF800u)
		end = 0xFFFFF800u;
	l->end = (uint32_t)end;
	l->p3 = "other";
	if (l->mbr[510] != 0x55 || l->mbr[511] != 0xAA) {
		l->reason = "no_mbr_signature";
		return 2;
	}
	if (!entry_is(e1, 0x0B, l->p1_start, l->p1_sectors) || !entry_is(e2, 0x83, l->p2_start, l->p2_sectors)) {
		l->reason = "p1_p2_not_as_built";
		return 2;
	}
	/* SYSTEM-B, exactly as the image's MBR has it: any other entry 4 is not this card's. */
	if (!entry_is(e4, 0x83, l->p4_start, l->p4_sectors)) {
		l->reason = "p4_not_as_built";
		return 2;
	}
	if (l->p4_start < l->p2_start + l->p2_sectors || l->p3_start < l->p4_start + l->p4_sectors ||
	    l->p3_start % ALIGN_SECTORS) {
		l->reason = "bad_p3_start";
		return 2;
	}
	if (l->end < l->p3_start + MIN_FINAL + MIB_SECTORS) {
		l->reason = "card_too_small";
		return 2;
	}
	l->setup = l->end - l->p3_start - 1;
	l->final = l->end - l->p3_start - MIB_SECTORS;
	if (all_zero(e3, 16))
		l->p3 = "none";
	else if (e3[0] == 0 && entry_is(e3, TYPE_SETUP, l->p3_start, l->setup))
		l->p3 = "setup";
	else if (e3[0] == 0 && entry_is(e3, TYPE_FINAL, l->p3_start, l->final))
		l->p3 = "final";
	return 0;
}

static void print_layout(const struct layout *l)
{
	printf("disk=%llu end=%u setup=%u final=%u p3=%s%s%s\n", (unsigned long long)l->disk_sectors,
	       l->end, l->setup, l->final, l->p3, l->reason ? " reason=" : "", l->reason ? l->reason : "");
}

static int write_p3(struct layout *l, uint8_t type, uint32_t sectors)
{
	uint8_t *e3 = l->mbr + 446 + 32;
	e3[0] = 0;
	chs(e3 + 1, l->p3_start);
	e3[4] = type;
	chs(e3 + 5, l->p3_start + sectors - 1);
	put32(e3 + 8, l->p3_start);
	put32(e3 + 12, sectors);
	if (write_all(l->fd, l->mbr, SECTOR, 0) < 0 || fsync(l->fd) < 0)
		return -1;
	return 0;
}

static int blkpg(int fd, int op, uint32_t start, uint32_t sectors)
{
	struct blkpg_partition p;
	struct blkpg_ioctl_arg a;
	memset(&p, 0, sizeof p);
	memset(&a, 0, sizeof a);
	p.pno = 3;
	p.start = (long long)start * SECTOR;
	p.length = (long long)sectors * SECTOR;
	a.op = op;
	a.datalen = sizeof p;
	a.data = &p;
	return ioctl(fd, BLKPG, &a);
}

static int cmd_check(char **argv)
{
	struct layout l;
	int rc;
	if (parse_layout(argv, &l))
		return 1;
	rc = load(&l, O_RDONLY);
	if (rc == 3)
		return rc;
	print_layout(&l);
	return rc;
}

static int cmd_create(char **argv)
{
	struct layout l;
	static uint8_t zero[8 * SECTOR];
	int rc;
	if (parse_layout(argv, &l))
		return 1;
	rc = load(&l, O_RDWR);
	if (rc) {
		if (rc == 2)
			print_layout(&l);
		return rc;
	}
	if (!strcmp(l.p3, "none")) {
		/* The old first sectors at p3's start go first: from now on p3 is either all zero
		 * there or holds PaperPlane's finished FAT32 (probe). */
		if (write_all(l.fd, zero, sizeof zero, (uint64_t)l.p3_start * SECTOR) < 0 || fsync(l.fd) < 0)
			return die(3, "zero p3's first sectors");
		stop_point("create-zeroed");
		if (write_p3(&l, TYPE_SETUP, l.setup) < 0)
			return die(3, "write MBR");
		stop_point("create-mbr");
	} else if (strcmp(l.p3, "setup")) {
		l.reason = "p3_not_ours";
		print_layout(&l);
		return 2;
	}
	if (blkpg(l.fd, BLKPG_ADD_PARTITION, l.p3_start, l.setup) < 0) {
		/* Already there (an earlier run of this boot): the same start and size is fine. */
		if (errno != EBUSY || blkpg(l.fd, BLKPG_RESIZE_PARTITION, l.p3_start, l.setup) < 0)
			return die(3, "BLKPG add p3");
	}
	l.p3 = "setup";
	print_layout(&l);
	return 0;
}

static int cmd_finish(char **argv)
{
	struct layout l;
	int rc;
	if (parse_layout(argv, &l))
		return 1;
	rc = load(&l, O_RDWR);
	if (rc) {
		if (rc == 2)
			print_layout(&l);
		return rc;
	}
	if (!strcmp(l.p3, "setup")) {
		if (write_p3(&l, TYPE_FINAL, l.final) < 0)
			return die(3, "write MBR");
		stop_point("finish-mbr");
	} else if (strcmp(l.p3, "final")) {
		l.reason = "p3_not_ours";
		print_layout(&l);
		return 2;
	}
	if (blkpg(l.fd, BLKPG_RESIZE_PARTITION, l.p3_start, l.final) < 0)
		return die(3, "BLKPG resize p3");
	l.p3 = "final";
	print_layout(&l);
	return 0;
}

static int is_ours(const uint8_t *b, uint32_t final)
{
	return b[510] == 0x55 && b[511] == 0xAA && b[0] == 0xEB && b[2] == 0x90 &&
	       !memcmp(b + 3, OEM_NAME, 8) && get16(b + 11) == SECTOR && get16(b + 22) == 0 &&
	       get32(b + 32) == final && !memcmp(b + 71, LABEL, 11) && !memcmp(b + 82, "FAT32   ", 8);
}

static int cmd_probe(char **argv)
{
	uint8_t b[SECTOR];
	uint32_t final;
	int fd;
	if (parse_u32(argv[1], &final))
		return 1;
	fd = open(argv[0], O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return die(3, argv[0]);
	if (read_all(fd, b, SECTOR, 0) < 0)
		return die(3, "read p3");
	if (all_zero(b, SECTOR))
		printf("p3fs=zero\n");
	else if (is_ours(b, final))
		printf("p3fs=ours id=%08x\n", get32(b + 67));
	else
		printf("p3fs=other\n");
	return 0;
}

struct geometry {
	uint32_t spc, reserved, fat_sectors, clusters, data_start;
};

/* 32 KiB clusters, halved only while there would be too few for FAT32. Reserved sectors are
 * padded so the data area starts on a 4 MiB boundary of the card. */
static int geometry(uint32_t total, uint32_t hidden, struct geometry *g)
{
	for (g->spc = MAX_SECTORS_PER_CLUSTER; g->spc; g->spc /= 2) {
		uint64_t est = (total - 32u) / g->spc, data, abs, pad;
		g->fat_sectors = (uint32_t)(((est + 2) * 4 + SECTOR - 1) / SECTOR);
		data = 32u + 2ull * g->fat_sectors;
		abs = (uint64_t)hidden + data;
		pad = (ALIGN_SECTORS - abs % ALIGN_SECTORS) % ALIGN_SECTORS;
		g->reserved = 32u + (uint32_t)pad;
		g->data_start = g->reserved + 2u * g->fat_sectors;
		if (g->data_start >= total)
			return -1;
		g->clusters = (total - g->data_start) / g->spc;
		if (g->clusters >= FAT32_MIN_CLUSTERS)
			return g->clusters <= FAT32_MAX_CLUSTERS ? 0 : -1;
	}
	return -1;
}

static uint32_t volume_id(void)
{
	uint32_t id = 0;
	int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
	if (fd >= 0) {
		if (read(fd, &id, sizeof id) != sizeof id)
			id = 0;
		close(fd);
	}
	if (!id)
		id = (uint32_t)time(NULL) ^ (uint32_t)getpid();
	return id ? id : 1;
}

static int zero_range(int fd, uint8_t *buf, uint64_t first, uint64_t count)
{
	memset(buf, 0, CHUNK);
	while (count) {
		uint64_t n = count * SECTOR > CHUNK ? CHUNK / SECTOR : count;
		if (write_all(fd, buf, (size_t)(n * SECTOR), first * SECTOR) < 0)
			return -1;
		first += n;
		count -= n;
	}
	return 0;
}

static int cmd_format(char **argv)
{
	struct geometry g;
	uint32_t total, hidden;
	uint64_t dev_sectors;
	uint8_t boot[SECTOR], info[SECTOR], *buf;
	uint32_t id;
	int fd, i;
	if (parse_u32(argv[1], &total) || parse_u32(argv[2], &hidden))
		return 1;
	if (geometry(total, hidden, &g) < 0) {
		printf("result=refused reason=no_fat32_geometry total=%u\n", total);
		return 2;
	}
	/* O_EXCL on a block device: refused while it is mounted. */
	fd = open(argv[0], O_RDWR | O_EXCL | O_CLOEXEC);
	if (fd < 0)
		return die(3, argv[0]);
	if (sectors_of(fd, &dev_sectors) < 0)
		return die(3, "partition size");
	if (dev_sectors < total) {
		printf("result=refused reason=partition_smaller partition=%llu total=%u\n",
		       (unsigned long long)dev_sectors, total);
		return 2;
	}
	buf = malloc(CHUNK);
	if (!buf)
		return die(3, "memory");
	id = volume_id();

	memset(boot, 0, sizeof boot);
	boot[0] = 0xEB; boot[1] = 0x58; boot[2] = 0x90;
	memcpy(boot + 3, OEM_NAME, 8);
	put16(boot + 11, SECTOR);
	boot[13] = (uint8_t)g.spc;
	put16(boot + 14, (uint16_t)g.reserved);
	boot[16] = 2;                 /* FATs */
	boot[21] = 0xF8;              /* media: fixed disk */
	put16(boot + 24, 63);         /* sectors per track */
	put16(boot + 26, 255);        /* heads */
	put32(boot + 28, hidden);
	put32(boot + 32, total);
	put32(boot + 36, g.fat_sectors);
	put32(boot + 44, 2);          /* root directory cluster */
	put16(boot + 48, 1);          /* FSInfo sector */
	put16(boot + 50, 6);          /* backup boot sector */
	boot[64] = 0x80;              /* drive number */
	boot[66] = 0x29;              /* extended boot signature */
	put32(boot + 67, id);
	memcpy(boot + 71, LABEL, 11);
	memcpy(boot + 82, "FAT32   ", 8);
	boot[90] = 0xEB; boot[91] = 0xFE; /* not bootable: a loop */
	boot[510] = 0x55; boot[511] = 0xAA;

	memset(info, 0, sizeof info);
	put32(info + 0, 0x41615252);
	put32(info + 484, 0x61417272);
	put32(info + 488, g.clusters - 1); /* cluster 2 is the root directory */
	put32(info + 492, 2);
	put32(info + 508, 0xAA550000);

	/* 1. No valid boot sector from here until the format is complete. */
	if (zero_range(fd, buf, 0, 8) < 0 || fsync(fd) < 0)
		return die(3, "clear boot sectors");
	stop_point("format-cleared");

	/* 2. The rest of the reserved area, both FATs and the root directory. */
	if (zero_range(fd, buf, 8, g.data_start - 8 + g.spc) < 0)
		return die(3, "clear FATs");
	if (write_all(fd, info, SECTOR, 1 * SECTOR) < 0 || write_all(fd, info, SECTOR, 7 * SECTOR) < 0)
		return die(3, "write FSInfo");
	memset(buf, 0, SECTOR);
	put32(buf + 0, 0x0FFFFFF8);
	put32(buf + 4, 0x0FFFFFFF);
	put32(buf + 8, 0x0FFFFFFF);   /* root directory: one cluster, end of chain */
	for (i = 0; i < 2; i++)
		if (write_all(fd, buf, SECTOR, ((uint64_t)g.reserved + (uint64_t)i * g.fat_sectors) * SECTOR) < 0)
			return die(3, "write FAT");
	memset(buf, 0, 32);
	memcpy(buf, LABEL, 11);
	buf[11] = 0x08;               /* volume label */
	if (write_all(fd, buf, 32, (uint64_t)g.data_start * SECTOR) < 0 || fsync(fd) < 0)
		return die(3, "write root directory");
	stop_point("format-tables");

	/* 3. The backup boot sector, then the boot sector: now the volume is valid. */
	if (write_all(fd, boot, SECTOR, 6 * SECTOR) < 0 || fsync(fd) < 0 ||
	    write_all(fd, boot, SECTOR, 0) < 0 || fsync(fd) < 0)
		return die(3, "write boot sector");
	printf("result=ok total=%u sectors_per_cluster=%u reserved=%u fat_sectors=%u clusters=%u "
	       "data_start=%u id=%08x\n", total, g.spc, g.reserved, g.fat_sectors, g.clusters,
	       g.data_start, id);
	free(buf);
	close(fd);
	return 0;
}

int main(int argc, char **argv)
{
	setvbuf(stdout, NULL, _IOLBF, 0);
	if (argc == 10 && !strcmp(argv[1], "check"))
		return cmd_check(argv + 2);
	if (argc == 10 && !strcmp(argv[1], "create"))
		return cmd_create(argv + 2);
	if (argc == 10 && !strcmp(argv[1], "finish"))
		return cmd_finish(argv + 2);
	if (argc == 4 && !strcmp(argv[1], "probe"))
		return cmd_probe(argv + 2);
	if (argc == 5 && !strcmp(argv[1], "format"))
		return cmd_format(argv + 2);
	fprintf(stderr, "usage: ppgrow check|create|finish DISK P1START P1SECTORS P2START P2SECTORS P4START "
			"P4SECTORS P3START\n"
			"       ppgrow probe PART FINAL\n       ppgrow format PART FINAL HIDDEN\n");
	return 1;
}
