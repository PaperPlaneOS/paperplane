// SPDX-License-Identifier: GPL-2.0-only
/*
 * ppslot: the system partition a start boots, from PaperPlane's boot control record (ppbc.h).
 *
 *   ppslot select <interface> <dev>
 *	Reads the record (both copies, from sector PPBC_SECTOR of the whole
 *	device) and sets
 *	  pp_slot  the partition to boot: 2 or 4
 *	  pp_good  the good slot
 *	  pp_bc    the kernel's words for this start: empty on a normal start,
 *		   "pp_bc=trial panic=5" on a trial start, "pp_bc=fallback" when
 *		   a trial used its tries and the good slot starts again.
 *	On a trial start the counted-down record is written to the copy that
 *	does not hold the current one, and read back, before the variables
 *	are set; if that fails, the good slot starts as a fallback. A device
 *	or record that cannot be read gives slot 2 with no trial. Never fails.
 *
 *   ppslot other
 *	After the chosen slot's boot returned. On a trial start: the good slot,
 *	as a fallback. Otherwise fails, and nothing changes: only a slot the
 *	record names as good is started.
 *
 * panic=5 on a trial start: a kernel that panics restarts, and the next start
 * finds the trial's tries used.
 */

#include <blk.h>
#include <bootstage.h>
#include <command.h>
#include <env.h>
#include <memalign.h>
#include <part.h>
#include <linux/string.h>
#include <linux/types.h>
#include <ppbc.h>

static const char *const ppslot_words[] = {
	[PPBC_NORMAL] = "",
	[PPBC_TRIAL] = "pp_bc=trial panic=5",
	[PPBC_FALLBACK] = "pp_bc=fallback",
};

static void ppslot_set(unsigned int slot, unsigned int good, int kind)
{
	env_set_ulong("pp_slot", slot);
	env_set_ulong("pp_good", good);
	env_set("pp_bc", ppslot_words[kind]);
}

static int do_ppslot_select(struct cmd_tbl *cmdtp, int flag, int argc, char *const argv[])
{
	ALLOC_CACHE_ALIGN_BUFFER(u8, two, PPBC_COPIES_BYTES);
	ALLOC_CACHE_ALIGN_BUFFER(u8, out, PPBC_SECTOR_BYTES);
	struct blk_desc *desc = NULL;
	const u8 *in = NULL;
	unsigned int slot, good, at = 0;
	int kind;

	if (argc != 3)
		return CMD_RET_USAGE;
	if (blk_get_device_by_str(argv[1], argv[2], &desc) >= 0 &&
	    desc->blksz == PPBC_SECTOR_BYTES &&
	    blk_dread(desc, PPBC_SECTOR, PPBC_COPIES, two) == PPBC_COPIES)
		in = two;
	kind = ppbc_select(in, out, &at, &slot, &good);
	if (kind == PPBC_TRIAL &&
	    (blk_dwrite(desc, PPBC_SECTOR + at, 1, out) != 1 ||
	     blk_dread(desc, PPBC_SECTOR + at, 1, two) != 1 ||
	     memcmp(two, out, PPBC_SECTOR_BYTES))) {
		slot = good;
		kind = PPBC_FALLBACK;
	}
	ppslot_set(slot, good, kind);
	bootstage_mark_name(BOOTSTAGE_ID_ALLOC, "pp_slot");
	return CMD_RET_SUCCESS;
}

static int do_ppslot_other(struct cmd_tbl *cmdtp, int flag, int argc, char *const argv[])
{
	const char *bc = env_get("pp_bc");
	unsigned long good = env_get_ulong("pp_good", 10, 0);

	if (argc != 1 || !bc || strcmp(bc, ppslot_words[PPBC_TRIAL]) || !ppbc_is_slot(good))
		return CMD_RET_FAILURE;
	ppslot_set(good, good, PPBC_FALLBACK);
	bootstage_mark_name(BOOTSTAGE_ID_ALLOC, "pp_slot_other");
	return CMD_RET_SUCCESS;
}

U_BOOT_LONGHELP(ppslot,
	"select <interface> <dev> - the slot to boot from the boot control record\n"
	"ppslot other - after a trial slot's boot returned: the good slot");

U_BOOT_CMD_WITH_SUBCMDS(ppslot, "PaperPlane's system slot", ppslot_help_text,
	U_BOOT_SUBCMD_MKENT(select, 3, 1, do_ppslot_select),
	U_BOOT_SUBCMD_MKENT(other, 1, 1, do_ppslot_other));
