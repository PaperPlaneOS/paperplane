#!/usr/bin/env python3
"""Host tests of the start-up file system repair: common.sh fat_marked_dirty, boot.sh's games_fat_check,
fatrepair.sh, logger.sh's BOOT check, fsck.fat (packages/dosfstools) and, for a games card, fsck.exfat
(packages/exfatprogs) and e2fsck (packages/e2fsprogs), all from the build cache.

Run with: python3 -I tests/behaviour/test_fat_repair.py
PP_FAT_TIMING=1 adds the 128 GB card with 20,000 files (several minutes; SIZE_FILES=N for another count).

The cases (tests/behaviour/fat-repair/run_cases.sh) run in one privileged arm64 Docker container on loop devices made
from sparse card files, never on a real card, judged by Debian's fsck.fat -n and a read-only mount. Skipped without
Docker or its test image. Not covered: the device's kernel, an SD card's own behaviour, timing on the device.
"""

import json
import os
import random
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
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, ROOT)  # image/
from image import common  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "tests", "behaviour", "fat-repair"))
import fat_volume  # noqa: E402

LIB = os.path.join(ROOT, "system", "lib", "paperplane")
TEST_IMAGE = "a10cfw-gamestest:trixie-2"


def pinned(name: str) -> str:
    """A pinned checker, fsck_fat, fsck_exfat or e2fsck: its package's build in the build cache (built first when
    missing)."""
    with open(os.path.join(ROOT, "chips", "rk3326", "chip.json")) as fh:
        return common.pinned_file(ROOT, json.load(fh)["fat_repair"]["binaries"][name])


def exfat_volume(mib=32) -> bytes:
    """An empty exFAT volume: 4 KiB clusters, the allocation bitmap, the root and its ASCII up-case table."""
    sectors, fat_at, fat_len, heap, per = mib * 2048, 128, 128, 256, 8
    clusters = (sectors - heap) // per
    boot = bytearray(512 * 12)
    boot[:11] = b"\xEB\x76\x90EXFAT   "
    struct.pack_into("<QIIIIIIH", boot, 72, sectors, fat_at, fat_len, heap, clusters, 4, 0x1234ABCD, 0x100)
    boot[108:112] = bytes((9, 3, 1, 0x80))
    for s in range(9):
        boot[s * 512 + 510:s * 512 + 512] = b"\x55\xAA"
    total = 0
    for i in range(11 * 512):
        if i not in (106, 107, 112):
            total = ((total << 31 | total >> 1) + boot[i]) & 0xFFFFFFFF
    boot[11 * 512:] = struct.pack("<I", total) * 128
    upcase = b"".join(struct.pack("<H", c - 32 if 97 <= c <= 122 else c) for c in range(128)) + struct.pack("<HH", 0xFFFF, 0xFF80)
    check = 0
    for b in upcase:
        check = ((check << 31 | check >> 1) + b) & 0xFFFFFFFF
    out = bytearray(mib << 20)
    out[:len(boot)] = boot
    out[len(boot):2 * len(boot)] = boot
    struct.pack_into("<IIIII", out, fat_at * 512, 0xFFFFFFF8, *[0xFFFFFFFF] * 4)
    at = heap * 512
    out[at] = 0b111
    out[at + 4096:at + 4096 + len(upcase)] = upcase
    root = at + 2 * 4096
    out[root] = 0x81
    struct.pack_into("<IQ", out, root + 20, 2, (clusters + 7) // 8)
    out[root + 32] = 0x82
    struct.pack_into("<I", out, root + 36, check)
    struct.pack_into("<IQ", out, root + 52, 3, len(upcase))
    return bytes(out)


def files(*names):
    """(short name, long name) entries whose content is the name they are seen by."""
    return [(short, name, (name or short.decode()).encode()) for short, name in names]


# What macOS leaves: numbered short names that are not checked against the others in the folder.
PAIRS = [
    (b"ROMS       ", "Roms", [
        (b"GAMEBO~2   ", "Game Boy Advance (GBA)", files(
            (b"ADVANC~2GBA", "Advance Wars 2 - Black Hole Rising.gba"), (b"ADVANC~2GBA", "Advance Wars.gba"),
            (b"ADVANC~3GBA", "Advance Guardian Heroes.gba"))),
        (b"NES        ", "nes", [(b"VIDEO      ", None, files(
            (b"ADVENT~2MP4", "Adventures of Lolo.mp4"), (b"ADVENT~2MP4", "Adventure Island IV.mp4")))]),
        (b"SEGA32X    ", "sega32x", [(b"LABELS     ", None, files(
            (b"_IMAGE~2PNG", "._image4.png"), (b"_IMAGE~2PNG", "._image5.png"), (b"IMAGE4  PNG", "image4.png")))])]),
    (b"SPOTLI~2   ", ".Spotlight-V100", files(
        (b"LIVE0I~2IND", "live.0.indexHead"), (b"LIVE0I~2IND", "live.0.indexIds"),
        (b"LIVE0I~3IND", "live.0.indexPostings"), (b"LIVE0I~3IND", "live.0.indexPositions"))),
]
MANY = [(b"ROMS       ", "Roms", files(*[(b"GAMENU~2GBA", f"Game number {n} (USA).gba") for n in range(900)]))]
LONG = "A name of the greatest length, ".ljust(251, "é") + ".gba"
OTHERS = [
    (b"THREE      ", None, files(
        (b"SUPERM~1SFC", "Super Mario World.sfc"), (b"SUPERM~1SFC", "Super Mario Kart.sfc"), (b"SUPERM~2SFC", "Super Metroid.sfc"),
        (b"SUPERM~1SFC", "Super Mario All-Stars.sfc"), (b"SUPERM~3SFC", None))),
    (b"SCRIPTS    ", None, files(
        (b"______~1NES", "超级马里奥兄弟.nes"), (b"______~1NES", "魂斗罗.nes"), (b"______~1NES", "Pokémon Édition.nes"),
        (b"______~1NES", "POKÉMON édition.nes"), (b"______~1NES", "🎮 游戏.nes"), (b"______~1NES", "🎯 游戏.nes"),
        ("ÉTÉÉTÉ~1NES".encode("cp850"), "Été à la mer.nes"), ("ÉTÉÉTÉ~1NES".encode("cp850"), "Été à la montagne.nes"))),
    (b"LENGTHS    ", None, files(
        (b"THIRTE~1   ", "Thirteen name"), (b"THIRTE~1   ", "Thirteen more"),
        (b"TWENTY~1GBA", "Twenty-six letters 01.gbax"), (b"TWENTY~1GBA", "Twenty-six letters 02.gbax"),
        (b"ANAMEO~1GBA", "A name of 8.gba"), (b"ANAMEO~1GBA", LONG), (b"ANAMEO~1GBA", LONG.replace("é", "è")))),
    (b"ONELONG    ", None, files(
        (b"ZELDA~1 GB ", "Zelda - Link's Awakening.gb"), (b"ZELDA~1 GB ", None),
        (b"METROI~1GB ", None), (b"METROI~1GB ", "Metroid II.gb"),
        (b"TETRIS~2GB ", "Tetris DX.gb"), (b"TETRIS~2GB ", "Tetris Plus.gb"), (b"TETRIS1 GB ", "tetris~4.gb"))),
    (b"FOLDERS    ", None, [
        (b"GAMEBO~2   ", "Game Boy (GB)", files((b"TETRIS  GB ", None))),
        (b"GAMEBO~2   ", "Game Boy Color (GBC)", files((b"WARIO   GBC", None)))]),
]
# The same name twice, whatever the case of its letters.
DUPLICATES = [
    (b"A          ", None, files((b"SAVE    SRM", None), (b"SAVE    SRM", None))),
    (b"B          ", None, files((b"MYSAVE~1SRM", "My save file.srm"), (b"MYSAVE~1SRM", "My Save File.srm"))),
    (b"C          ", None, files((b"SAVE    SRM", None), (b"SAVE    SRM", "Save.srm"))),
]
# So many that some of their long names begin in one cluster and end in another.
SAME = "The same name, long enough for several entries.sav"
SPREAD = [(b"SAVES      ", None, [e for n in range(40) for e in (
    (b"THESAM~1SAV", SAME, b"same %d" % n), (b"OTHER%03dSAV" % n, f"Other {n}.sav", b"other %d" % n))])]
# 0x20 in the byte after the attributes: Windows' mark of an encrypted file.
FLAGGED = [
    (b"SECRETS    ", None, files((b"INNER   TXT", None), (b"INNERM~1TXT", "Inner memo.txt")), 0x20),
    (b"SECRET  TXT", None, b"SECRET  TXT", 0x20),
]
GIB4 = 1 << 32
SIZES = {"One byte less than 4 GiB.iso": GIB4 - 1, "One byte into the last cluster.iso": GIB4 - 32768 + 1,
         "One cluster less than 4 GiB.iso": GIB4 - 32768}


def seen(tree, where=""):
    """{path: content} of a tree of fat_volume.volume."""
    out = {}
    for short, name, content, *_flags in tree:
        base, ext = short[:8].decode("cp850").strip(), short[8:].decode("cp850").strip()
        path = where + (name or base + ("." + ext if ext else ""))
        out.update({path: content.decode()} if isinstance(content, bytes) else seen(content, path + "/"))
    return out


def read(path, default=None):
    try:
        with open(path, errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        if default is None:
            raise
        return default


def source(name):
    return read(os.path.join(LIB, name))


def function(text, name):
    body = text[text.index(f"\n{name}() {{") + 1:]
    return body[:body.index("\n}\n") + 2]


def kernel_says_dirty(sector: bytes) -> bool:
    """fs/fat/inode.c: FAT32 when fat_length (bytes 22-23) is 0 and fat32.length (36-39) is not; the
    state byte is fat32.state (65) or fat16.state (37); FAT_STATE_DIRTY is bit 0."""
    if len(sector) < 66:
        return False
    fat32 = int.from_bytes(sector[22:24], "little") == 0 and int.from_bytes(sector[36:40], "little") != 0
    return bool((sector[65] if fat32 else sector[37]) & 1)


class Static(unittest.TestCase):
    def test_the_check_sits_after_the_games_setup_and_before_services_and_the_frontend(self):
        text = source("boot.sh")
        main = text[text.index("\nquiet_kernel_console\n"):]
        order = [main.index(w) for w in ("\ngames_setup_check\n", '\nfat_marked_dirty 3 && "$LIB/fatrepair.sh" GAMES\n',
                                         "\nstart_services\n", "\nfrontend_from_cmdline\n", "\nsupervise_menu\n")]
        self.assertEqual(order, sorted(order))

    def test_the_always_read_scripts_carry_only_the_check_and_the_call(self):
        """boot.sh, common.sh and logger.sh: one comment line and one line each, plus the check itself in
        common.sh; everything else is in fatrepair.sh, which runs only when the check says so."""
        for name, want in (("boot.sh", 2), ("logger.sh", 2)):
            lines = [l for l in source(name).splitlines()
                     if re.search(r"fat_marked_dirty|fatrepair|FAT_BOOT|is repaired before", l) and l != "FAT_BOOT="]
            self.assertEqual(len(lines), want, f"{name}: {lines}")
        body = function(source("common.sh"), "fat_marked_dirty")
        self.assertLessEqual(len(body), 640)
        self.assertNotIn("#", body)

    def test_a_clean_start_runs_builtins_only(self):
        """fat_marked_dirty: the shell's own commands and card_partition (builtins only); no fork."""
        allowed = {"local", "card_partition", "read", "case", "esac", "return", "e"}
        body = function(source("common.sh"), "fat_marked_dirty")
        for line in body.splitlines()[1:-1]:
            line = line.strip()
            for word in re.findall(r"(?:^|&&|\|\||;|\{|\)|then|do|else)\s*([A-Za-z_][A-Za-z_0-9]*)", line):
                self.assertIn(word, allowed, line)
        self.assertNotRegex(body, r"\$\(|`")

    def test_boot_is_checked_before_the_loggers_first_mount(self):
        body = function(source("logger.sh"), "boot_write")
        check = body.index('fat_marked_dirty 1 && "$LIB/fatrepair.sh" BOOT; }')
        self.assertLess(body.index("boot_partition"), check)
        self.assertLess(check, body.index('mount -t vfat -o "$BOOT_MODE,noatime"'))
        self.assertIn('[ -n "$FAT_BOOT" ] || { FAT_BOOT=1;', body, "once per logger process")

    def test_fsck_runs_in_automatic_mode_without_immediate_writes(self):
        text = source("fatrepair.sh")
        self.assertEqual(re.findall(r'(?m)^\s+"\$FSCK"[^\n]*', text), ['        "$FSCK" "$FSCK_OPT" "$DEVICE" </dev/null >"$RUN_DIR/fat_repair_$NAME.log" 2>&1 &'])
        self.assertEqual(re.findall(r"FSCK_OPT=(\S+)", text), ["-a", "-p", "-p", "-fp"])
        self.assertIn("LIMIT_S=${PAPERPLANE_FAT_REPAIR_LIMIT_S:-60}", text)

    def test_the_screen_text_is_the_approved_one(self):
        self.assertIn("REPAIR_TEXT='Checking card...'", source("fatrepair.sh"))
        self.assertNotIn("fat_repair", source("boot-record.sh"), "the record carries a repair in its notes")

    def test_the_builder_puts_all_checkers_on_every_root(self):
        """common.stage_games_setup, which every device's builder calls: the pinned static programs, 0755."""
        for manifest in ("chips/rk3326/chip.json", "chips/h700/chip.json"):
            with self.subTest(manifest=manifest):
                pins = locks.read(ROOT, manifest)
                stage = tempfile.mkdtemp(prefix="pp-fat-stage-")
                self.addCleanup(shutil.rmtree, stage, True)
                report = common.stage_games_setup(stage, pins, ROOT, b"x\n", [])
                for tool, pin, key, at in ((common.FAT_REPAIR_TOOL, "fsck_fat", "fat_repair_tool", "/usr/sbin/fsck.fat"),
                                           (common.EXFAT_REPAIR_TOOL, "fsck_exfat", "exfat_repair_tool", "/usr/sbin/fsck.exfat"),
                                           (common.EXT4_REPAIR_TOOL, "e2fsck", "ext4_repair_tool", "/usr/sbin/e2fsck")):
                    path = os.path.join(stage, tool)
                    self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o755")
                    with open(path, "rb") as fh:
                        self.assertEqual(common.sha256_bytes(fh.read()), pins["fat_repair"]["binaries"][pin]["sha256"])
                    self.assertEqual(report[key], at)

    def test_the_pins_agree(self):
        """Both chips pin the same builds, and the build cache's files are they."""
        for name, package, output in (("fsck_fat", "dosfstools", "fsck.fat"), ("fsck_exfat", "exfatprogs", "fsck.exfat"),
                                      ("e2fsck", "e2fsprogs", "e2fsck")):
            pins = [locks.read(ROOT, manifest)["fat_repair"]["binaries"][name]
                    for manifest in ("chips/rk3326/chip.json", "chips/h700/chip.json")]
            self.assertEqual(pins[0], pins[1])
            self.assertEqual((pins[0]["package"], pins[0]["output"]), (package, output))
            with open(pinned(name), "rb") as fh:
                data = fh.read()
            self.assertEqual((common.sha256_bytes(data), len(data)), (pins[0]["sha256"], pins[0]["bytes"]))
            self.assertIn(package, read(os.path.join(ROOT, "THIRD_PARTY.md")))


def oracle_sectors(seed=20261121, count=400):
    """Boot sectors that try the check: FAT32 and FAT16 layouts, the state bit on and off, other bits,
    and the bytes the fast path cares about ('~', '|', NUL, newline, ash's 0x81-0x88) in random places."""
    rng = random.Random(seed)
    special = [0, 0, 0, 0x7E, 0x7C, 0x0A, 0x20, 0x5C, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0xFF, 0x01]
    out = {}
    for n in range(count):
        b = bytearray(rng.choice(special) if rng.random() < 0.5 else rng.randrange(256) for _ in range(512))
        kind = n % 4
        if kind == 0:      # FAT32 as mkfs.fat makes it
            b[22:24] = b"\0\0"
            b[36:40] = rng.randrange(1, 1 << 24).to_bytes(4, "little")
        elif kind == 1:    # FAT16
            b[22:24] = rng.randrange(1, 256).to_bytes(2, "little")
        elif kind == 2:    # neither length set: the kernel reads the FAT16 byte
            b[22:24] = b"\0\0"
            b[36:40] = b"\0\0\0\0"
        b[65] = rng.choice([0, 1, 2, 3, 0x7E, 0x7C, 0x81, 0xFF, rng.randrange(256)])
        b[37] = rng.choice([0, 1, 2, 3, 0x7E, 0x0A, 0x83, rng.randrange(256)])
        out[f"s{n:04d}.bin"] = bytes(b)
    out["short.bin"] = bytes(40)
    out["exactly66.bin"] = bytes(65) + b"\x01"     # FAT16 by the rule (no lengths): byte 37 is 0
    out["fat32_66.bin"] = bytes(36) + b"\x01\0\0\0" + bytes(25) + b"\x01"
    return out


@unittest.skipIf(shutil.which("docker") is None, "no docker")
class OnLoopDevices(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if subprocess.run(["docker", "image", "inspect", TEST_IMAGE], capture_output=True).returncode:
            build = subprocess.run(["docker", "build", "--platform", "linux/arm64", "-t", TEST_IMAGE,
                                    os.path.join(ROOT, "tests", "behaviour", "games-setup")], capture_output=True)
            if build.returncode:
                raise unittest.SkipTest(f"cannot build {TEST_IMAGE}")
        cls.tmp = tempfile.mkdtemp(prefix="pp-fat-")
        inp, cls.out = os.path.join(cls.tmp, "in"), os.path.join(cls.tmp, "out")
        os.makedirs(os.path.join(inp, "lib"))
        os.makedirs(os.path.join(inp, "oracle"))
        os.makedirs(cls.out)
        for name in os.listdir(LIB):
            shutil.copy(os.path.join(LIB, name), os.path.join(inp, "lib"))
        bb = locks.read(ROOT, "chips/rk3326/chip.json")["busybox"]
        with open(os.path.join(inp, "busybox"), "wb") as fh:
            fh.write(common.extract_deb_member(common.busybox_deb(ROOT, bb), bb["deb_member"]))
        shutil.copy(pinned("fsck_fat"), os.path.join(inp, "fsck.fat"))
        shutil.copy(pinned("fsck_exfat"), os.path.join(inp, "fsck.exfat"))
        shutil.copy(pinned("e2fsck"), os.path.join(inp, "e2fsck"))
        with open(os.path.join(inp, "exfat.img"), "wb") as fh:
            fh.write(exfat_volume())
        os.makedirs(os.path.join(inp, "names"))
        for name, tree in (("pairs", PAIRS), ("many", MANY), ("others", OTHERS), ("duplicates", DUPLICATES),
                           ("flagged", FLAGGED), ("spread", SPREAD)):
            fat_volume.volume(os.path.join(inp, "names", name + ".img"), tree)
        cls.before = {name: fat_volume.read(os.path.join(inp, "names", name + ".img")) for name in ("pairs", "many", "others", "flagged")}
        fat_volume.volume(os.path.join(inp, "sizes.img"), [(b"SIZE%d   ISO" % n, name, size) for n, (name, size) in enumerate(SIZES.items())], 64, 400000)
        os.truncate(os.path.join(inp, "sizes.img"), fat_volume.data_start(400000) + 32768)
        cls.sectors = oracle_sectors()
        for name, data in cls.sectors.items():
            with open(os.path.join(inp, "oracle", name), "wb") as fh:
                fh.write(data)
        cases = ["all"]
        env = []
        if os.environ.get("PP_FAT_TIMING"):
            cases = ["oracle clean dirty_kernel dirty_bit other_bits fat16 damaged timeout no_tool not_fat boot sd2 exfat ext4 names names_stopped sizes timing"]
            env = ["-e", f"SIZE_FILES={os.environ.get('SIZE_FILES', '20000')}"]
        run = subprocess.run(["docker", "run", "--rm", "--pull=never", "--privileged", "--platform", "linux/arm64",
                              "--network", "none", *env, "-v", f"{inp}:/in:ro", "-v", f"{cls.out}:/out",
                              "-v", f"{os.path.join(ROOT, 'tests', 'behaviour', 'fat-repair', 'run_cases.sh')}:/run_cases.sh:ro",
                              TEST_IMAGE, "bash", "/run_cases.sh", *cases],
                             capture_output=True, text=True, timeout=7200)
        cls.run_output = run.stdout + run.stderr
        if os.environ.get("PP_FAT_KEEP"):
            print(f"\nkept: {cls.out}", file=sys.stderr)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None) and not os.environ.get("PP_FAT_KEEP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.out, *parts)

    def text(self, *parts, default=None):
        return read(self.path(*parts), default)

    def assert_repaired(self, case, name="GAMES", judge="judge"):
        """judge: Debian's fsck.fat -n, or "again", our own, for volumes on which 4.2 finds faults that are none."""
        rec = self.text(case, "fat_repair")
        self.assertRegex(rec, rf"^name={name} device=\S+ result=repaired rc=1 ms=\d+ limit_s=60 last=\S+: \d+ files, "
                              r"\d+/\d+ clusters\n$", self.text(case, f"fat_repair_{name}.log", default=""))
        self.assertEqual(self.text(case, judge + "_rc").strip(), "0", self.text(case, judge + ".txt", default=""))
        self.assertIn(f"fat-repair-{name}-repaired", self.text(case, "failure"))
        self.assertRegex(self.text(case, "kmsg"), rf"^pp_fat: {name} repaired in \d+ ms rc=1\n$")
        self.assertRegex(self.text(case, "notes"), rf"^fat repair \({name}\): repaired in \d+ ms \(fsck.fat rc=1, limit 60 s\)\n"
                                                   r"(  fsck.fat: .*\n)+$")

    def test_finished(self):
        self.assertTrue(os.path.exists(self.path("finished")), self.run_output[-3000:])

    def test_the_check_reads_the_flag_as_the_kernel_does(self):
        rows = [line.split() for line in self.text("oracle.txt").splitlines()]
        self.assertEqual(rows[-1], ["missing", "1", "alive"], "a missing partition: clean, and the shell goes on")
        lines = {r[0]: (r[1], r[2]) for r in rows[:-1]}
        self.assertEqual(len(lines), len(self.sectors), self.text("oracle.err", default=""))
        missed = [n for n, d in self.sectors.items() if kernel_says_dirty(d) and lines[n][0] != "0"]
        self.assertEqual(missed, [], "the start's check never misses a set flag")
        wrong = [n for n, d in self.sectors.items() if (lines[n][1] == "0") != kernel_says_dirty(d)]
        self.assertEqual(wrong, [], "fatrepair.sh's own check is the kernel's rule")
        self.assertGreater(sum(kernel_says_dirty(d) for d in self.sectors.values()), 50)
        extra = [n for n, d in self.sectors.items() if not kernel_says_dirty(d) and lines[n][0] == "0"]
        print(f"\nstart check: {len(extra)} of {len(self.sectors)} random sectors sent to fatrepair.sh needlessly",
              file=sys.stderr)

    def test_a_clean_card_runs_nothing_and_is_not_touched(self):
        self.assertEqual(self.text("clean", "out"), "rc=0\n")
        self.assertEqual(self.text("clean", "unchanged"), "same\n")
        for name in ("fat_repair", "fsck-calls", "stage", "failure", "games_done"):
            self.assertFalse(os.path.exists(self.path("clean", name)), name)
        self.assertEqual(self.text("clean", "tty1"), "", "nothing on the screen")
        a, b = self.text("clean", "cost_fast").split()
        print(f"\nclean check: {(float(b) - float(a)) / 2000 * 1e6:.0f} us per call (host)", file=sys.stderr)

    def test_a_power_cut_card_is_repaired_before_the_mount(self):
        case = "dirty_kernel"
        self.assertEqual(self.text(case, "byte65_before").strip(), "1", "the kernel set the flag at mount")
        self.assertEqual(self.text(case, "out"), "rc=0\n")
        self.assertEqual(self.text(case, "fsck-calls"), "fsck.fat -a /x/root/dev/mmcblk0p3\n")
        self.assert_repaired(case)
        self.assertEqual(self.text(case, "byte65").strip(), "0")
        self.assertEqual(self.text(case, "stage"), "fat-repair\n")
        self.assertIn("./Saves/GBA/Game 1 (E).srm\n", self.text(case, "listing"), "the save written before the cut")
        self.assertEqual(self.text(case, "tty1"), "\033[0m\033[r\033[2J\033[H\n Checking card...\n\033[0m\033[r\033[2J\033[H")
        self.assertFalse(os.path.exists(self.path(case, "second", "fsck-calls")), "the next start is clean")

    def test_the_bit_set_as_the_kernel_sets_it(self):
        self.assert_repaired("dirty_bit")
        self.assertEqual(self.text("dirty_bit", "byte65").strip(), "0")

    def test_bit_0_alone_is_the_flag(self):
        self.assertFalse(os.path.exists(self.path("other_bits", "two", "fsck-calls")), "0x02 is clean")
        self.assertEqual(self.text("other_bits", "three", "fsck-calls"), "fsck.fat -a /x/root/dev/mmcblk0p3\n")
        self.assertEqual(self.text("other_bits", "three", "judge_rc").strip(), "0")

    def test_fat16_uses_byte_37(self):
        self.assertEqual(self.text("fat16", "byte37_before").strip(), "1")
        self.assert_repaired("fat16")
        self.assertEqual(self.text("fat16", "byte37").strip(), "0")

    def test_a_damaged_card_is_repaired_and_the_lost_chain_kept(self):
        case = "damaged"
        before = self.text(case, "judge_before.txt")
        self.assertIn("share clusters", before, "a cross-link")
        self.assertRegex(before, r"Reclaimed \d+ unused clusters", "a lost chain")
        self.assert_repaired(case)
        log = self.text(case, "fat_repair_GAMES.log")
        self.assertIn("share clusters", log)
        self.assertRegex(log, r"Reclaimed \d+ unused clusters \(\d+ bytes\) in 2 chains")
        self.assertIn("./FSCK0000.REC\n", self.text(case, "listing"))
        self.assertIn("./KEEP.TXT\n", self.text(case, "listing"))

    def test_a_repair_that_does_not_end_is_stopped(self):
        case = "timeout"
        rec = self.text(case, "fat_repair")
        self.assertRegex(rec, r"^name=GAMES device=\S+ result=stopped rc=137 ms=\d+ limit_s=1 ")
        # Stopped by the script's own 1 s limit (rc=137 above), long before the stand-in's 1000 s; a hang guard only.
        self.assertLess(int(self.text(case, "ms")), 120000)  # hang guard: the script's own 1 s limit kills it (rc=137)
        self.assertEqual(self.text(case, "left"), "", "nothing left running")
        self.assertEqual(self.text(case, "out"), "rc=0\n", "the start goes on")
        self.assertIn("fat-repair-GAMES-stopped", self.text(case, "failure"))

    def test_no_tool_goes_on(self):
        self.assertRegex(self.text("no_tool", "fat_repair"), r"^name=GAMES device=\S+ result=no_tool rc=none ")
        self.assertEqual(self.text("no_tool", "out"), "rc=0\n")

    def test_not_a_fat_runs_nothing(self):
        for sub in ("zeros", "short"):
            self.assertEqual(self.text("not_fat", sub, "out"), "rc=0\n", sub)
            self.assertFalse(os.path.exists(self.path("not_fat", sub, "fsck-calls")), sub)

    def test_boot_is_repaired_quietly(self):
        case = "boot"
        self.assertEqual(self.text(case, "byte65_before").strip(), "1")
        # Once per logger process; the repair counts as a failure, so a record follows.
        self.assertEqual(self.text(case, "out"), "fat_boot=1\n")
        self.assertIn("fat-repair-BOOT-", self.text(case, "failure"))
        self.assert_repaired(case, "BOOT")
        self.assertEqual(self.text(case, "tty1"), "", "no screen after the first frame")
        self.assertIn("./logs/boot_count.txt\n", self.text(case, "listing"))

    def test_the_second_slots_card_is_repaired_with_the_screen_left_to_the_menu(self):
        self.assertEqual(self.text("sd2", "out"), "rc=0\n")
        self.assertEqual(self.text("sd2", "fsck-calls"), "fsck.fat -a /x/root/dev/mmcblk1p1\n")
        self.assert_repaired("sd2", "SD2")
        self.assertEqual(self.text("sd2", "tty1"), "")
        self.assertEqual(self.text("sd2", "refused"), "fatrepair.sh: not in the second slot: /dev/mmcblk0p3\nrc=2\n")

    def test_a_clean_exfat_card_runs_nothing_and_is_not_touched(self):
        self.assertEqual(self.text("exfat", "clean", "rc").strip(), "0")
        self.assertEqual(self.text("exfat", "clean", "unchanged"), "same\n")
        self.assertFalse(os.path.exists(self.path("exfat", "clean", "fsck-calls")))

    def test_an_exfat_card_pulled_while_written_to_is_repaired(self):
        case = os.path.join("exfat", "cut")
        self.assertEqual(int(self.text(case, "flags_before")) & 2, 2, "the kernel marked it at the first write")
        self.assertEqual(self.text(case, "rc").strip(), "0", self.text(case, "fat_repair_SD2.log", default=""))
        self.assertEqual(self.text(case, "fsck-calls"), "fsck.exfat -p /x/root/dev/mmcblk1p1\n")
        self.assertRegex(self.text(case, "fat_repair"), r"^name=SD2 device=\S+ result=repaired rc=[01] ms=\d+ limit_s=60 ")
        self.assertEqual((int(self.text(case, "flags")) & 2, self.text(case, "judge_rc").strip()), (0, "0"))
        self.assertEqual(self.text(case, "kept"), "save\n")
        self.assertRegex(self.text(case, "notes"), r"(?m)^fat repair \(SD2\): repaired in \d+ ms \(fsck\.exfat rc=")
        self.assertEqual(self.text(case, "tty1"), "", "the menu has the screen")

    def test_another_card_in_the_same_boot_is_looked_at_again(self):
        self.assertFalse(os.path.exists(self.path("exfat", "again", "fsck-calls")), "clean now")
        self.assertEqual(self.text("exfat", "force", "fsck-calls"), "fsck.exfat -p /x/root/dev/mmcblk1p1\n")
        self.assertEqual(self.text("exfat", "force", "rc").strip(), "0")
        self.assertEqual(self.text("exfat", "damaged", "fsck-calls"), "fsck.exfat -p /x/root/dev/mmcblk1p1\n")

    def test_a_damaged_exfat_card_is_put_right(self):
        case = os.path.join("exfat", "damaged")
        self.assertEqual(self.text(case, "rc").strip(), "0", self.text(case, "fat_repair_SD2.log", default=""))
        self.assertEqual((int(self.text(case, "flags")) & 2, self.text(case, "judge_rc").strip()), (0, "0"), self.text(case, "judge.txt"))
        self.assertIn("./Roms/GBA/new.gba\n", self.text(case, "listing"))
        self.assertEqual(self.text(case, "kept"), "save\n")

    def test_an_exfat_repair_that_never_ends_is_stopped_and_stays_due(self):
        case = os.path.join("exfat", "stopped")
        self.assertRegex(self.text(case, "fat_repair").splitlines()[-1], r"^name=SD2 device=\S+ result=stopped ")
        self.assertEqual(int(self.text(case, "flags")) & 2, 2)
        self.assertEqual(self.text(case, "left"), "")

    def test_a_clean_ext4_card_runs_nothing_and_is_not_touched(self):
        self.assertEqual(self.text("ext4", "clean", "rc").strip(), "0")
        self.assertEqual(self.text("ext4", "clean", "unchanged"), "same\n")
        self.assertFalse(os.path.exists(self.path("ext4", "clean", "fsck-calls")))

    def test_an_ext4_card_pulled_while_written_to_is_repaired(self):
        case = os.path.join("ext4", "cut")
        state, incompat = int(self.text(case, "state_before")), int(self.text(case, "incompat_before"))
        self.assertTrue(state & 1 == 0 or incompat & 4 != 0, (state, incompat))
        self.assertEqual(self.text(case, "rc").strip(), "0", self.text(case, "fat_repair_SD2.log", default=""))
        self.assertEqual(self.text(case, "fsck-calls"), "e2fsck -p /x/root/dev/mmcblk1p1\n")
        self.assertRegex(self.text(case, "fat_repair"), r"^name=SD2 device=\S+ result=repaired rc=[012] ms=\d+ limit_s=60 ")
        self.assertEqual((int(self.text(case, "state")) & 1, int(self.text(case, "incompat")) & 4,
                          self.text(case, "judge_clean").strip(), self.text(case, "judge_rc").strip()), (1, 0, "0", "0"),
                         self.text(case, "judge.txt", default=""))
        self.assertEqual(self.text(case, "kept"), "save2\n")
        self.assertIn("./Roms/GBA/new.gba\n", self.text(case, "listing"))
        self.assertRegex(self.text(case, "notes"), r"(?m)^fat repair \(SD2\): repaired in \d+ ms \(e2fsck rc=")

    def test_an_ext4_card_again_and_forced_is_looked_at(self):
        self.assertFalse(os.path.exists(self.path("ext4", "again", "fsck-calls")), "clean now")
        self.assertEqual(self.text("ext4", "force", "fsck-calls"), "e2fsck -fp /x/root/dev/mmcblk1p1\n")
        self.assertEqual(self.text("ext4", "force", "rc").strip(), "0")

    def test_a_damaged_ext4_card_is_put_right(self):
        case = os.path.join("ext4", "damaged")
        self.assertEqual(self.text(case, "rc").strip(), "0", self.text(case, "fat_repair_SD2.log", default=""))
        self.assertEqual(self.text(case, "fsck-calls"), "e2fsck -fp /x/root/dev/mmcblk1p1\n")
        self.assertEqual((self.text(case, "judge_clean").strip(), self.text(case, "judge_rc").strip()), ("0", "0"),
                         self.text(case, "judge.txt", default=""))
        self.assertIn("./Roms/GBA/card.gba\n", self.text(case, "listing"))
        self.assertEqual(self.text(case, "kept"), "save2\n")

    def test_an_ext4_repair_that_never_ends_is_stopped(self):
        case = os.path.join("ext4", "stopped")
        self.assertRegex(self.text(case, "fat_repair").splitlines()[-1], r"^name=SD2 device=\S+ result=stopped ")
        self.assertIn("slow", self.text(case, "fsck-calls", default=""))
        self.assertEqual(self.text(case, "left"), "")

    def assert_names_kept(self, name, tree, judges=("judge", "again")):
        case = os.path.join("names", name)
        for judge in judges:
            self.assert_repaired(case, judge=judge)
        got = dict(line.split("\t") for line in self.text(case, "contents").splitlines())
        self.assertEqual(got, seen(tree))
        after = fat_volume.read(self.path(case, "card.img"))
        for folder, entries in self.before[name].items():
            now = after[folder]
            self.assertEqual([long for _short, long in now], [long for _short, long in entries], folder)
            shorts = [short for short, _long in now]
            self.assertEqual(len(set(shorts)), len(shorts), folder)
            for (was, long), (short, _long) in zip(entries, now):
                if short != was:
                    self.assertIsNotNone(long, "a file without a long name is seen by its short one")
                    self.assertRegex(short, rb"^(?=.{8}" + re.escape(was[8:]) + rb"$)[!-}]{0,6}~[1-9][0-9]* *.{3}$")
        return after

    def test_files_with_one_short_name_keep_their_long_names(self):
        after = self.assert_names_kept("pairs", PAIRS)
        self.assertEqual(after["/Roms/Game Boy Advance (GBA)"], [
            (b"ADVANC~2GBA", "Advance Wars 2 - Black Hole Rising.gba"), (b"ADVANC~1GBA", "Advance Wars.gba"),
            (b"ADVANC~3GBA", "Advance Guardian Heroes.gba")])

    def test_a_folder_full_of_one_short_name(self):
        self.assert_names_kept("many", MANY)

    def test_other_scripts_lengths_and_neighbours(self):
        self.assertEqual([len(name) for _short, name in self.before["others"]["/LENGTHS"]], [13, 13, 26, 26, 15, 255, 255])
        after = self.assert_names_kept("others", OTHERS)
        self.assertEqual(after["/ONELONG"][0][0], b"ZELDA~2 GB ", "the one with a long name changes, first or second")
        self.assertEqual(after["/ONELONG"][5][0], b"TETRIS~5GB ", "not a short name that another file has as its long one")

    def test_the_same_name_twice_is_repaired_as_upstream_does(self):
        case = os.path.join("names", "duplicates")
        self.assert_repaired(case)
        self.assertEqual(self.text(case, "as_debian", default=""), "same\n")
        self.assertEqual(self.text(case, "listing").count("FSCK0000.000"), 3)

    def test_a_long_name_removed_from_two_clusters_leaves_the_other_files_whole(self):
        case = os.path.join("names", "spread")
        self.assert_repaired(case)
        got = dict(line.split("\t") for line in self.text(case, "contents").splitlines())
        self.assertEqual(got, {f"SAVES/{SAME}": "same 0",
                               **{f"SAVES/Other {n}.sav": f"other {n}" for n in range(40)},
                               **{f"SAVES/FSCK0000.{n - 1:03d}": f"same {n}" for n in range(1, 40)}})

    def test_a_folder_marked_as_encrypted_keeps_its_name_and_files(self):
        self.assert_names_kept("flagged", FLAGGED, judges=("again",))

    def test_files_up_to_4_gib_keep_their_size(self):
        for n in "12":
            with self.subTest(repair=n):
                self.assert_repaired(os.path.join("sizes", n), judge="again")
                got = [line.split("\t") for line in self.text("sizes", n, "files").splitlines()]
                self.assertEqual({name: (int(size), end) for name, size, end in got}, {name: (size, "the end") for name, size in SIZES.items()})
                with open(self.path("sizes", "before" + n), "rb") as a, open(self.path("sizes", "after" + n), "rb") as b:
                    before, after = bytearray(a.read()), b.read()
                before[65] = 0
                self.assertTrue(before == after, "only the mark is changed: no size, no cluster chain")

    def test_a_check_stopped_part_way_has_written_nothing(self):
        self.assertEqual(self.text("names_stopped", "rc"), "141\n", "ended by SIGPIPE")
        self.assertIn("New short name", self.text("names_stopped", "log"))
        self.assertEqual(self.text("names_stopped", "unchanged", default=""), "same\n")

    @unittest.skipUnless(os.environ.get("PP_FAT_TIMING"), "PP_FAT_TIMING=1 for the 128 GB card")
    def test_timing_128_gb(self):
        info = self.text("timing", "info")
        print(f"\n128 GB timing: {info.strip()} / {self.text('timing', 'fat_repair').strip()}", file=sys.stderr)
        self.assert_repaired("timing")


if __name__ == "__main__":
    unittest.main()
