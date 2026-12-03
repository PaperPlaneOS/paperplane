#!/usr/bin/env python3
"""SD tuning cache (Linux 7.2's kernel patch 1010), checked on the host.

The patch's own functions compiled on the host (the word, the record, the known phase's checks, the short data
timeout, which path a tuning takes), and boot.ini's SD tuning cache lines (tools/sim_uboot_sdtune_cases.py's model of
setexpr.l, which tools/sim_uboot_sdtune.sh checks against the real U-Boot sandbox). Nothing here runs on or reads from
a device. Linux 7.2 shortens the data timeout in the driver's own set_data_timeout (test_register_value), and scans
again with the normal timeout when no phase passed (test_no_phase_with_the_short_timeout_scans_again_with_the_normal_one).
"""

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)  # image/
from image.boot import bootini as builder  # noqa: E402
import sim_uboot_sdtune_cases as cases  # noqa: E402

# Linux 7.2's SD tuning cache: the RK3326 kernel's patch 1010 (chips/rk3326/kernel/kernels.json lists it).
PATCH = os.path.join(ROOT, "chips", "rk3326", "kernel", "patches",
                     "1010-mmc-dw_mmc-rockchip-4.4-sd-tuning-cache.patch")


# The 7.2 harness: the patch's own functions compiled on the host, with stand-ins for the kernel's few names they use.
# pp_sdtune_setup (the pp_sdtune= word), pp_sdtune_set_record (the record and the wake's phase), pp_sdtune_try (the
# known phase's 7 checks), dw_mci_rk3288_set_data_timeout (the short data timeout) and dw_mci_rk3288_execute_tuning
# (which path a tuning takes) run as the patch has them; the full scan (dw_mci_rk3288_scan, 7.2's own with the patch's
# counters) is a stand-in that returns what a case asks for.
SHIM = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#include <errno.h>
typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef unsigned long long u64; typedef long long s64; /* the kernel's (int-ll64.h): %lld on every host */
typedef s64 ktime_t;
typedef int spinlock_t;
#define __init
#define __setup(s, f)
#define NSEC_PER_MSEC 1000000LL
#define NSEC_PER_SEC 1000000000LL
#define min(a, b) ((a) < (b) ? (a) : (b))
#define pr_info(...) printf(__VA_ARGS__)
#define dev_info(d, ...) printf(__VA_ARGS__)
#define dev_err(d, ...) printf(__VA_ARGS__)
#define dev_name(d) "ff370000.mmc"
#define spin_lock_irqsave(l, f) ((void)(l), (f) = 0)
#define spin_unlock_irqrestore(l, f) ((void)(l), (void)(f))
#define IS_ERR(p) ((p) == NULL)
#define DIV_ROUND_UP_ULL(a, b) (((a) + (b) - 1) / (b))
#define CLKDIV 0
#define TMOUT 1
struct mmc_host { struct { unsigned int clock; } ios; const u32 *tuning_cid; int retune; };
struct dw_mci_rockchip_priv_data {
    void *sample_clk; bool pp_tuned_once; bool pp_short; bool pp_last_valid; int pp_last_phase;
    unsigned int pp_last_mhz; u32 pp_last_cid[4]; spinlock_t pp_lock; unsigned int pp_record_len; u8 pp_record[24];
};
struct dw_mci { void *dev; struct dw_mci_rockchip_priv_data *priv; struct mmc_host *mmc; u64 bus_hz; u32 reg[2]; };
#define mci_readl(h, r) ((h)->reg[r])
#define mci_writel(h, r, v) ((h)->reg[r] = (v))
static int mmc_doing_retune(struct mmc_host *m) { return m->retune; }
static ktime_t now_ns;
static ktime_t ktime_get(void) { return now_ns; }
static s64 ktime_ms_delta(ktime_t a, ktime_t b) { return (a - b) / 1000000; }
static void put_unaligned_le16(u16 v, u8 *p) { p[0] = v; p[1] = v >> 8; }
static void put_unaligned_le32(u32 v, u8 *p) { put_unaligned_le16(v, p); put_unaligned_le16(v >> 16, p + 2); }
static void put_unaligned_le64(u64 v, u8 *p) { put_unaligned_le32(v, p); put_unaligned_le32(v >> 32, p + 4); }
static u16 get_unaligned_le16(const u8 *p) { return p[0] | p[1] << 8; }
static u32 get_unaligned_le32(const u8 *p) { return get_unaligned_le16(p) | (u32)get_unaligned_le16(p + 2) << 16; }
/* lib/kstrtox.c for base 16: optional 0x, hex digits, optional one trailing newline. */
static int kstrtou64(const char *s, unsigned int base, u64 *res)
{
    u64 v = 0; int n = 0;
    if (base != 16) return -EINVAL;
    if (s[0] == '0' && (s[1] == 'x' || s[1] == 'X')) s += 2;
    for (; *s && *s != '\n'; s++, n++) {
        int d = (*s >= '0' && *s <= '9') ? *s - '0' : (*s >= 'a' && *s <= 'f') ? *s - 'a' + 10 :
                (*s >= 'A' && *s <= 'F') ? *s - 'A' + 10 : -1;
        if (d < 0) return -EINVAL;
        if (v >> 60) return -ERANGE;
        v = v * 16 + d;
    }
    if (*s == '\n') s++;
    if (*s || n == 0) return -EINVAL;
    *res = v; return 0;
}
/* The card: phases that fail one tuning command; each command logged with the data timeout in force. */
static int bad[360];
static struct dw_mci *the_host;
static int cur_phase = -1;
static void rockchip_mmc_set_phase(struct dw_mci *host, bool sample, int phase) { (void)host; (void)sample; cur_phase = phase; }
static int mmc_send_tuning(struct mmc_host *mmc, u32 opcode, int *err)
{
    (void)mmc; (void)opcode; (void)err;
    printf("send phase=%d short=%d\n", cur_phase, the_host->priv->pp_short);
    now_ns += NSEC_PER_MSEC;
    return bad[cur_phase] ? -EIO : 0;
}
static int scan_rets[8], scan_n, scan_phase = 120;
static void pp_sdtune_set_record(struct dw_mci_rockchip_priv_data *priv, struct mmc_host *mmc, int phase);
"""

MAIN = r"""
/* The full scan's stand-in: 7.2's scan sets the phase it found and the record (pp_sdtune_set_record), or fails. */
static int dw_mci_rk3288_scan(struct dw_mci *host, u32 opcode)
{
    int ret = scan_rets[scan_n++];
    (void)opcode;
    printf("scan short=%d ret=%d\n", host->priv->pp_short, ret);
    if (!ret) {
        rockchip_mmc_set_phase(host, true, scan_phase);
        pp_sdtune_set_record(host->priv, host->mmc, scan_phase);
    }
    return ret;
}

static void hexrec(const u8 *rec, unsigned int len)
{
    for (unsigned int i = 0; i < len; i++) printf("%02x", rec[i]);
    printf("\n");
}

/* parse WORD | record PHASE MHZ CID0..3 | timeout SHORT BUS_HZ CLKDIV TIMEOUT_NS
 * | tune WORD|- MHZ CID0..3 BAD|- SCANRETS|- RETUNES  (RETUNES: one 0/1 per tuning, the first the boot's) */
int main(int argc, char **argv)
{
    static struct dw_mci_rockchip_priv_data priv;
    static struct mmc_host mmc;
    static struct dw_mci host = { .priv = &priv, .mmc = &mmc };
    static u32 cid[4];
    int i;
    the_host = &host;
    priv.sample_clk = &priv;
    if (argc == 3 && !strcmp(argv[1], "parse")) {
        pp_sdtune_setup(argv[2]);
        printf("valid=%d phase=%d mhz=%u cid=%08x%08x%08x%08x\n", pp_sdtune_cache.valid,
               pp_sdtune_cache.phase, pp_sdtune_cache.mhz, pp_sdtune_cache.cid[0],
               pp_sdtune_cache.cid[1], pp_sdtune_cache.cid[2], pp_sdtune_cache.cid[3]);
        return 0;
    }
    if (argc == 8 && !strcmp(argv[1], "record")) {
        mmc.ios.clock = (unsigned int)strtoul(argv[3], NULL, 10) * 1000000u;
        for (i = 0; i < 4; i++) cid[i] = strtoul(argv[4 + i], NULL, 16);
        mmc.tuning_cid = cid;
        pp_sdtune_set_record(&priv, &mmc, atoi(argv[2]));
        hexrec(priv.pp_record, priv.pp_record_len);
        return 0;
    }
    if (argc == 6 && !strcmp(argv[1], "timeout")) {
        priv.pp_short = atoi(argv[2]);
        host.bus_hz = strtoull(argv[3], NULL, 10);
        host.reg[CLKDIV] = strtoul(argv[4], NULL, 10);
        dw_mci_rk3288_set_data_timeout(&host, (unsigned int)strtoul(argv[5], NULL, 10));
        printf("tmout=%08x\n", host.reg[TMOUT]);
        return 0;
    }
    if (argc == 11 && !strcmp(argv[1], "tune")) {
        char *p;
        if (strcmp(argv[2], "-")) pp_sdtune_setup(argv[2]);
        mmc.ios.clock = (unsigned int)strtoul(argv[3], NULL, 10) * 1000000u;
        for (i = 0; i < 4; i++) cid[i] = strtoul(argv[4 + i], NULL, 16);
        for (p = argv[8]; strcmp(argv[8], "-") && *p; p++) { bad[strtol(p, &p, 10)] = 1; if (!*p) break; }
        for (i = 0, p = argv[9]; strcmp(argv[9], "-") && *p && i < 8; i++, p++) { scan_rets[i] = strtol(p, &p, 10); if (!*p) break; }
        for (const char *r = argv[10]; *r; r++) {
            mmc.retune = *r == '1';
            mmc.tuning_cid = cid[0] | cid[1] | cid[2] | cid[3] ? cid : NULL;
            printf("tuning retune=%d\n", mmc.retune);
            int ret = dw_mci_rk3288_execute_tuning(&host, 0x13);
            mmc.tuning_cid = NULL;
            printf("ret=%d phase=%d short=%d record=", ret, cur_phase, priv.pp_short);
            hexrec(priv.pp_record, priv.pp_record_len);
        }
        return 0;
    }
    return 2;
}
"""


def patch_source():
    """The new lines of dw_mmc-rockchip.c from the patch."""
    with open(PATCH) as fh:
        text = fh.read()
    part = text.split("+++ b/drivers/mmc/host/dw_mmc-rockchip.c\n", 1)[1].split("\n--- a/", 1)[0]
    return "\n".join(line[1:] for line in part.splitlines()
                     if line.startswith("+") or line.startswith(" "))


def between(src, start, end):
    """src from the line that starts with start up to (not including) the one that starts with end."""
    a = src.index(start)
    return src[a:src.index(end, a)]


class Harness(unittest.TestCase):
    """Compiles the patch's functions once for the class."""

    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc") or shutil.which("gcc")
        if cc is None:
            raise unittest.SkipTest("no C compiler")
        src = patch_source()
        defines = "\n".join(re.findall(r"^#define PP_SDTUNE_\w+.*$", src, re.M))
        parts = [between(src, "static struct {", "static ssize_t pp_sdtune_read"),
                 between(src, "static void dw_mci_rk3288_set_data_timeout", "static int dw_mci_rk3288_scan(")]
        execute = between(src, "static int dw_mci_rk3288_execute_tuning", "static int dw_mci_rk3288_scan(struct dw_mci *host, u32 opcode)\n{")
        cls.tmp = tempfile.mkdtemp(prefix="sdtune-")
        c = os.path.join(cls.tmp, "harness.c")
        with open(c, "w") as fh:
            fh.write(SHIM + defines + "\n" + "\n".join(parts)
                     + "\nstatic int dw_mci_rk3288_scan(struct dw_mci *host, u32 opcode);\n" + execute + MAIN)
        cls.exe = os.path.join(cls.tmp, "harness")
        subprocess.run([cc, "-Wall", "-Werror", "-Wno-unused-function", "-o", cls.exe, c], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def run_harness(self, *args):
        return subprocess.run([self.exe] + list(args), capture_output=True, text=True, check=True).stdout

    def parse(self, value):
        out = self.run_harness("parse", value)
        return dict(item.split("=") for item in out.split("\n")[-2].split())

    CARD = [f"{w:08x}" for w in cases.CID]

    def tune(self, word, mhz=150, card=None, bad="-", scans="-", retunes="0"):
        """The harness's log of one tuning per letter of retunes (the first the boot's)."""
        return self.run_harness("tune", word, str(mhz), *(card or self.CARD), bad, scans, retunes)


# The record as 7.2 writes it: 4.4's layout, the clock with PP_SDTUNE_ML set (bit 15).
RECORD_72 = cases.RECORD[:6] + struct.pack("<H", 150 | 0x8000) + cases.RECORD[8:]


class Parser(Harness):
    """The pp_sdtune= word and the record (4.4's Parser tests on 7.2's code)."""

    def test_the_record_and_the_word(self):
        src = patch_source()
        self.assertIn("#define PP_SDTUNE_MAGIC\t\t0x54535050\t/* \"PPST\" */", src)
        self.assertIn(f"#define PP_SDTUNE_BYTES\t\t{builder.SDTUNE_BYTES}", src)
        self.assertIn('__setup("pp_sdtune=", pp_sdtune_setup);', src)
        self.assertIn("#define PP_SDTUNE_ML\t\t0x8000", src)
        self.assertEqual(cases.RECORD[:4], b"PPST")
        self.assertEqual(len(cases.RECORD), builder.SDTUNE_BYTES)

    def test_the_record_is_4_4_s_layout_with_the_7_2_mark(self):
        got = self.run_harness("record", "240", "150", *self.CARD)
        self.assertEqual(bytes.fromhex(got.strip()), RECORD_72)

    def test_what_u_boot_passes_is_read_back(self):
        for record, mhz in ((RECORD_72, str(150 | 0x8000)), (cases.RECORD, "150")):
            got = self.parse(cases.words(record))
            self.assertEqual(got, {"valid": "1", "phase": "240", "mhz": mhz, "cid": "".join(self.CARD)})
        value = cases.words(cases.RECORD)
        for name, content, expected in cases.CASES:
            if content is not None and content[:24] == cases.RECORD:
                self.assertTrue(expected.endswith(f"pp_sdtune={value}"), name)

    def test_everything_else_is_refused(self):
        good = cases.words(RECORD_72).split(",")
        refused = [
            "", ",,", good[0], ",".join(good[:2]), ",".join(good + ["0"]), ",".join(good) + ",",
            ",".join(good) + " x", "g" + ",".join(good), ",".join(["1" + good[0] + "0"] + good[1:]),
            ",".join([good[0], "", good[2]]),
            # Phase 360, then a wrong magic.
            cases.words(b"PPST" + struct.pack("<HH", 360, 150) + RECORD_72[8:]),
            cases.words(b"PPSU" + RECORD_72[4:]),
            # A CID of zeros (SDIO cards have none).
            cases.words(RECORD_72[:8] + bytes(16)),
        ]
        for value in refused:
            self.assertEqual(self.parse(value)["valid"], "0", value)
        card = "".join(self.CARD)
        for name, content, _expected in cases.CASES:
            if content is not None and content[:24] != cases.RECORD:
                got = self.parse(cases.words(content))
                self.assertTrue(got["valid"] == "0" or got["cid"] != card, name)

    def test_check_order_is_nearest_first_and_symmetric(self):
        src = patch_source()
        self.assertIn("#define PP_SDTUNE_SPAN\t\t30", src)
        self.assertIn("#define PP_SDTUNE_STEP\t\t10", src)
        sends = re.findall(r"send phase=(\d+)", self.tune(cases.words(RECORD_72)))
        self.assertEqual([int(p) for p in sends], [240, 250, 230, 260, 220, 270, 210])


class Tuning(Harness):
    """Which path a tuning takes on 7.2 (4.4's ShortTimeout tests, those that 7.2's code keeps: see the module
    docstring for the ones that went with 4.4's mmc core)."""

    def test_register_value(self):
        # 10 ms at the 150 MHz card clock's host rate, divider 0 (dw_mci's own formula, shortened only when short).
        bus = 150000000
        want = 0xFF | ((-(-10 * 1000000 * bus // 1000000000)) & 0xFFFFFF) << 8
        self.assertEqual(self.run_harness("timeout", "1", str(bus), "0", str(150 * 1000000)).strip(), f"tmout={want:08x}")
        normal = 0xFF | (0xFFFFFF << 8)  # 150 ms at 150 MHz does not fit 24 bits: the largest
        self.assertEqual(self.run_harness("timeout", "0", str(bus), "0", str(150 * 1000000)).strip(), f"tmout={normal:08x}")
        # A shorter timeout than 10 ms is left as it is.
        small = 0xFF | ((-(-1 * 1000000 * bus // 1000000000)) & 0xFFFFFF) << 8
        self.assertEqual(self.run_harness("timeout", "1", str(bus), "0", "1000000").strip(), f"tmout={small:08x}")

    def test_cache_hit_is_seven_commands(self):
        out = self.tune(cases.words(RECORD_72))
        self.assertEqual(out.count("send "), 7)
        self.assertEqual(out.count("short=1\n"), 7, "every check with the short timeout")
        self.assertNotIn("scan ", out)
        self.assertIn("pp_boot: mmc tuning ms=7 good=7 bad=0 cached=240 host=ff370000.mmc", out)
        self.assertIn(f"ret=0 phase=240 short=0 record={RECORD_72.hex()}", out)

    def test_cache_miss_falls_back_to_the_scan(self):
        out = self.tune(cases.words(RECORD_72), bad="230", scans="0")
        self.assertIn("pp_sdtune: cached phase 240 failed at 230 after 3 checks", out)
        self.assertIn("scan short=1 ret=0", out)
        self.assertEqual(out.count("scan "), 1)
        self.assertIn("ret=0 phase=120 short=0 record=" + (RECORD_72[:4] + struct.pack("<H", 120) + RECORD_72[6:]).hex(), out)

    def test_no_phase_with_the_short_timeout_scans_again_with_the_normal_one(self):
        out = self.tune(cases.words(RECORD_72), bad="240", scans="-5,0")
        self.assertIn("scan short=1 ret=-5", out)
        self.assertIn("pp_sdtune: no phase passed with the short timeout, scan again", out)
        self.assertIn("scan short=0 ret=0", out)
        self.assertLess(out.index("scan short=1"), out.index("scan short=0"))

    def test_no_cache_another_card_another_clock_or_4_4_s_record_scan(self):
        for word, mhz, card, why in (
                ("-", 150, None, "pp_sdtune: no cached phase, full scan"),
                (cases.words(RECORD_72), 150, ["1b534d30", "30303030", "10a0b1c2", "d3e4f501"],
                 "pp_sdtune: card differs from the cached one, full scan"),
                (cases.words(RECORD_72), 100, None, "pp_sdtune: clock 0x8064, cached for 0x8096, full scan"),
                # 4.4's record (no PP_SDTUNE_ML): its phase numbers are not 7.2's (patch comment).
                (cases.words(cases.RECORD), 150, None, "pp_sdtune: clock 0x8096, cached for 0x96, full scan"),
                (cases.words(RECORD_72), 150, ["0"] * 4, "pp_sdtune: card differs from the cached one, full scan")):
            with self.subTest(why=why, mhz=mhz):
                out = self.tune(word, mhz, card, scans="0")
                self.assertIn(why, out)
                self.assertNotIn("send ", out)
                self.assertIn("scan short=1 ret=0", out)

    def test_a_wake_checks_the_phase_in_use_with_the_short_timeout(self):
        out = self.tune(cases.words(RECORD_72), retunes="00")
        boot, wake = out.split("tuning retune=0\n")[1:]
        self.assertEqual(wake.count("send "), 7)
        self.assertIn("pp_boot: mmc tuning ms=7 good=7 bad=0 wake=240 host=ff370000.mmc", wake)
        self.assertNotIn("scan ", out)
        # The scan's phase is the one a wake checks.
        out = self.tune("-", scans="0", retunes="00")
        wake = out.split("tuning retune=0\n")[2]
        self.assertIn("wake=120", wake)
        self.assertNotIn("scan ", wake)

    def test_a_wake_miss_scans_with_the_short_timeout(self):
        # No cache: the boot's scan finds 120; on the wake 130 fails, the second check.
        out = self.tune("-", bad="130", scans="0,0", retunes="00")
        wake = out.split("tuning retune=0\n")[2]
        self.assertIn("pp_sdtune: wake phase 120 failed at 130 after 2 checks", wake)
        self.assertIn("scan short=1 ret=0", wake)

    def test_a_retune_keeps_7_2_s_scan(self):
        out = self.tune(cases.words(RECORD_72), scans="0", retunes="1")
        self.assertNotIn("send ", out)
        self.assertIn("scan short=0 ret=0", out)
        self.assertNotIn("pp_sdtune:", out)
        # A retune between boot and wake leaves the wake's phase the retune's.
        out = self.tune(cases.words(RECORD_72), scans="0", retunes="010")
        self.assertIn("wake=120", out.split("tuning retune=")[3])


class BootIniLines(unittest.TestCase):
    def test_lines_and_record_size_agree(self):
        lines = builder.SDTUNE_BOOT_INI_LINES
        self.assertEqual(builder.SDTUNE_BYTES, 24)
        self.assertIn(f"mw.l 0x{builder.SDTUNE_ADDR:08x} 0 6", lines)
        self.assertIn(f"{builder.SDTUNE_NAME} 0x18; then", lines[2])
        for off in (0, 8, 16):
            self.assertIn(f"*0x{builder.SDTUNE_ADDR + off:08x}", lines[2])
        # board.c load_dtb_from_boot_ini takes the first line starting "load" with ".dtb".
        for line in lines:
            self.assertFalse(line.startswith("load"), line)
            self.assertNotIn(".dtb", line)
            self.assertLessEqual(len(line), builder.BOOT_INI_LINE_MAX)

    def test_boot_ini_with_and_without(self):
        args = builder.compose_bootargs("diag", [], False)
        plain = builder.boot_ini_text(args, "u.dtb", "k.dtb")
        cached = builder.boot_ini_text(args, "u.dtb", "k.dtb", sdtune=True)
        self.assertEqual(len(plain), builder.BOOT_INI_SIZE)
        self.assertIn(len(cached), (builder.BOOT_INI_SIZE, builder.BOOT_INI_SIZE_MAX))
        lines = cached.decode().split("\n")
        at = next(i for i, line in enumerate(lines) if line.startswith("setenv bootargs "))
        self.assertEqual(tuple(lines[at + 1:at + 4]), builder.SDTUNE_BOOT_INI_LINES)
        without = "\n".join(lines[:at + 1] + lines[at + 4:]).rstrip("\n")
        self.assertEqual(without, plain.decode().rstrip("\n"))
        # The SD lines come before anything is loaded at their address or above it, and pp_sdtune= is added only when
        # sdtune.bin loads (inside its if), never in the bootargs line.
        self.assertLess(cached.index(b"sdtune.bin"), cached.index(b"load mmc 1:1 ${loadaddr} Image"))
        self.assertNotIn("pp_sdtune", lines[at])


if __name__ == "__main__":
    unittest.main()
