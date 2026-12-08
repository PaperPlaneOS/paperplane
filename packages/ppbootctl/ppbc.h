/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * PaperPlane's boot control record: which system partition starts, and the trial of a new one.
 * PaperPlane, GPL-2.0-only (see LICENSE). Written here; no code taken from elsewhere.
 *
 * One header for both readers and writers: U-Boot's ppslot command (copied into the U-Boot source
 * by the loader builds) and the Linux tool ppbootctl. No library calls; the includer provides
 * uint8_t and uint32_t (<stdint.h> on Linux, <linux/types.h> in U-Boot).
 *
 * The record is the first 16 bytes of one raw card sector (PPBC_SECTOR), outside every partition
 * and below both chips' loaders. The rest of the sector is written as zero and not read.
 *
 *   0  u32 magic "PPBC"      4  u8 version (1)     5  u8 good slot (2 or 4)
 *   6  u8 trial slot (0: none; else 2 or 4, not the good one)    7  u8 tries left
 *   8  u8 last trial result (0 none, 1 passed, 2 failed)          9  3 bytes zero
 *  12  u32 CRC-32 (IEEE 802.3, as zlib and U-Boot's crc32) of bytes 0-11, little-endian
 *
 * A slot is the MBR partition number of a system: 2 (SYSTEM-A) or 4 (SYSTEM-B). A record that is
 * missing or invalid in any field reads as "slot 2, no trial": a freshly flashed card starts the
 * system it was flashed with, and nothing is written.
 *
 * Start (ppbc_select, U-Boot, before the kernel is loaded):
 *   no trial                        the good slot; nothing written
 *   trial with tries left           tries - 1 written, then the trial slot (PPBC_TRIAL)
 *   trial with no tries left        the good slot (PPBC_FALLBACK); nothing written
 * If the trial slot's boot returns to U-Boot, ppbc_other gives the good slot (PPBC_FALLBACK).
 *
 * Linux, after the menu's first frame (ppbootctl):
 *   on a trial start: good = trial slot, trial = 0, last = 1 (ppbc_mark_good)
 *   on a fallback start: trial = 0, last = 2 (ppbc_mark_failed)
 * The installer (ppbc_set_trial): trial = the other slot, tries as given (1).
 */
#ifndef PPBC_H
#define PPBC_H

#define PPBC_SECTOR		8u
#define PPBC_SECTOR_BYTES	512u
#define PPBC_RECORD_BYTES	16u
#define PPBC_MAGIC		0x43425050u	/* "PPBC" little-endian */
#define PPBC_VERSION		1u
#define PPBC_SLOT_A		2u
#define PPBC_SLOT_B		4u
#define PPBC_MAX_TRIES		3u

#define PPBC_LAST_NONE		0u
#define PPBC_LAST_PASSED	1u
#define PPBC_LAST_FAILED	2u

/* What a start does (ppbc_select, ppbc_other). */
#define PPBC_NORMAL		0	/* the good slot, no trial */
#define PPBC_TRIAL		1	/* the trial slot, its try counted down */
#define PPBC_FALLBACK		2	/* the good slot, after a trial that used its tries */

struct ppbc_record {
	uint8_t good;
	uint8_t trial;
	uint8_t tries;
	uint8_t last;
};

/* The record a missing or invalid sector reads as. */
static inline void ppbc_default(struct ppbc_record *r)
{
	r->good = PPBC_SLOT_A;
	r->trial = 0;
	r->tries = 0;
	r->last = PPBC_LAST_NONE;
}

static inline int ppbc_is_slot(unsigned int s)
{
	return s == PPBC_SLOT_A || s == PPBC_SLOT_B;
}

static inline unsigned int ppbc_other_slot(unsigned int s)
{
	return s == PPBC_SLOT_A ? PPBC_SLOT_B : PPBC_SLOT_A;
}

/* CRC-32 (reflected, polynomial 0xEDB88320, initial and final XOR 0xFFFFFFFF), bit by bit: the
 * record is 12 bytes, so no table. */
static inline uint32_t ppbc_crc32(const uint8_t *p, unsigned int n)
{
	uint32_t c = 0xFFFFFFFFu;
	unsigned int k;

	while (n--) {
		c ^= *p++;
		for (k = 0; k < 8; k++)
			c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
	}
	return c ^ 0xFFFFFFFFu;
}

static inline uint32_t ppbc_get32(const uint8_t *p)
{
	return p[0] | p[1] << 8 | p[2] << 16 | (uint32_t)p[3] << 24;
}

static inline void ppbc_put32(uint8_t *p, uint32_t v)
{
	p[0] = v;
	p[1] = v >> 8;
	p[2] = v >> 16;
	p[3] = v >> 24;
}

/* 0 and *r filled when sec holds a valid record; -1 and *r the default when not. */
static inline int ppbc_decode(const uint8_t *sec, struct ppbc_record *r)
{
	struct ppbc_record v;

	ppbc_default(r);
	if (ppbc_get32(sec) != PPBC_MAGIC || sec[4] != PPBC_VERSION)
		return -1;
	if (ppbc_get32(sec + 12) != ppbc_crc32(sec, 12))
		return -1;
	v.good = sec[5];
	v.trial = sec[6];
	v.tries = sec[7];
	v.last = sec[8];
	if (sec[9] || sec[10] || sec[11] || !ppbc_is_slot(v.good))
		return -1;
	if (v.trial && (!ppbc_is_slot(v.trial) || v.trial == v.good))
		return -1;
	if (v.tries > PPBC_MAX_TRIES || (!v.trial && v.tries) || v.last > PPBC_LAST_FAILED)
		return -1;
	*r = v;
	return 0;
}

/* The whole sector (PPBC_SECTOR_BYTES) for r. */
static inline void ppbc_encode(const struct ppbc_record *r, uint8_t *sec)
{
	unsigned int i;

	for (i = 0; i < PPBC_SECTOR_BYTES; i++)
		sec[i] = 0;
	ppbc_put32(sec, PPBC_MAGIC);
	sec[4] = PPBC_VERSION;
	sec[5] = r->good;
	sec[6] = r->trial;
	sec[7] = r->tries;
	sec[8] = r->last;
	ppbc_put32(sec + 12, ppbc_crc32(sec, 12));
}

/*
 * The start's choice from the sector as read (sec), or from no sector (sec NULL: the read
 * failed). *slot: the partition to start; returns PPBC_NORMAL, PPBC_TRIAL or PPBC_FALLBACK. On
 * PPBC_TRIAL, out holds the sector to write before the trial slot starts; if that write fails,
 * the caller starts *good instead, as PPBC_FALLBACK. *good is the good slot in every case.
 */
static inline int ppbc_select(const uint8_t *sec, uint8_t *out, unsigned int *slot,
			      unsigned int *good)
{
	struct ppbc_record r;

	if (!sec || ppbc_decode(sec, &r))
		ppbc_default(&r);
	*good = r.good;
	*slot = r.good;
	if (!r.trial)
		return PPBC_NORMAL;
	if (!r.tries)
		return PPBC_FALLBACK;
	r.tries--;
	ppbc_encode(&r, out);
	*slot = r.trial;
	return PPBC_TRIAL;
}

/*
 * Linux, after a trial start reached the menu's first frame in slot running: the trial slot
 * becomes the good one. 0 and out filled; -1 (nothing to write) when the record has no trial of
 * that slot.
 */
static inline int ppbc_mark_good(const uint8_t *sec, unsigned int running, uint8_t *out)
{
	struct ppbc_record r;

	if (ppbc_decode(sec, &r) || !r.trial || r.trial != running)
		return -1;
	r.good = r.trial;
	r.trial = 0;
	r.tries = 0;
	r.last = PPBC_LAST_PASSED;
	ppbc_encode(&r, out);
	return 0;
}

/*
 * Linux, after a fallback start reached the menu's first frame in slot running: the trial is
 * over and failed. 0 and out filled; -1 when the record has no trial whose tries are used, or
 * running is not its good slot.
 */
static inline int ppbc_mark_failed(const uint8_t *sec, unsigned int running, uint8_t *out)
{
	struct ppbc_record r;

	if (ppbc_decode(sec, &r) || !r.trial || r.tries || r.good != running)
		return -1;
	r.trial = 0;
	r.last = PPBC_LAST_FAILED;
	ppbc_encode(&r, out);
	return 0;
}

/*
 * The installer, running from slot running: start slot next on trial, with tries tries
 * (1 to PPBC_MAX_TRIES). The good slot stays the running one. 0 and out filled; -1 when next is
 * not the other slot, running is not the good slot, or tries is out of range. A sector that is
 * not a valid record counts as the default (good slot 2).
 */
static inline int ppbc_set_trial(const uint8_t *sec, unsigned int running, unsigned int next,
				 unsigned int tries, uint8_t *out)
{
	struct ppbc_record r;

	if (ppbc_decode(sec, &r))
		ppbc_default(&r);
	if (!ppbc_is_slot(running) || r.good != running || next != ppbc_other_slot(running) ||
	    tries < 1 || tries > PPBC_MAX_TRIES)
		return -1;
	r.trial = next;
	r.tries = tries;
	ppbc_encode(&r, out);
	return 0;
}

#endif /* PPBC_H */
