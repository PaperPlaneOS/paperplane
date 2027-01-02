#!/usr/bin/env python3
"""Host tests of GAMES on the first boot: boot.sh's check, gamessetup.sh and ppgrow.

Run with: python3 -I tests/behaviour/test_games_setup.py

The cases (tests/behaviour/games-setup/run_cases.sh) run in one privileged arm64 Docker container on loop devices made
from sparse card files, never on a real card, with ppgrow built with -DPPGROW_TEST (its power-cut stops). Skipped
without Docker or its test image. Not covered: the device's kernel, an SD card's behaviour at a power cut, timing on
the device.

The library cases run a test kit's gamessetup.sh (image/testlibrary.py: its hooks unpack the kit's library onto GAMES
after the skeleton) with a small library: on the first boot, after a cut once it was unpacked, and after a cut part way
(some of it on p3, one file cut short).

PP_NEW_IMAGE=<built image> PP_NEW_ROOTFS=<its staged root, work-dir/rootfs> adds the "image" case: the image on an
8 GB card, one boot with its own ppgrow and skeleton.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)  # image/
from image.boot import rockchip as builder  # noqa: E402
common = sys.modules["image.common"]
from image import testlibrary  # noqa: E402

TEST_IMAGE = "a10cfw-gamestest:trixie-2"
# The custom menu's folders and other names: spaces, brackets, dot folders.
DIRS = ["Roms", "Roms/gba", "Roms/Game Boy Color (GBC)", "Roms/pico8", "Bios", "Bios/dc", "Saves",
        "States", "PaperPlane", "PaperPlane/logs", ".hidden", ".hidden/menu", ".hidden/menu/logs"]
SIZES = ("full_8", "full_32", "full_128")
CUTS = ("cut_games_check", "cut_ppgrow_create-zeroed", "cut_ppgrow_create-mbr", "cut_games_create",
        "cut_games_node", "cut_ppgrow_format-cleared", "cut_ppgrow_format-tables", "cut_games_format",
        "cut_games_mount", "cut_games_skeleton", "cut_games_unmount", "cut_ppgrow_finish-mbr",
        "cut_games_finish")
REFUSALS = {
    "refuse_p2_changed": "p1_p2_not_as_built",
    "refuse_p4_missing": "p4_not_as_built",
    "refuse_p4_other": "p4_not_as_built",
    "refuse_p4_moved": "p4_not_as_built",
    "refuse_p3_in_p4": "bad_p3_start",
    "refuse_too_small": "card_too_small",
    "refuse_user_p3_even": None,  # even size: the check never runs the setup
    "refuse_user_p3_odd": "is not this setup's (p3=other)",
    "refuse_da_wrong_size": "is not this setup's (p3=other)",
    "refuse_da_other_fs": "holds something else (other)",
    "refuse_no_layout": "no layout file",
}
OTHERS = ("partial_skeleton", "foreign_files", "timing")
LIBRARY = ("library", "library_cut", "library_partial")
LIBRARY_SPEC = {"system": "GBA", "games": 60}


def read(path, default=None):
    try:
        with open(path) as fh:
            return fh.read()
    except FileNotFoundError:
        if default is None:
            raise
        return default


def table(text):
    """{partition: (start, size, type)} from sfdisk -d lines."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"cardp(\d) : start=\s*(\d+), size=\s*(\d+), type=(\w+)", line)
        if m:
            out[int(m.group(1))] = (int(m.group(2)), int(m.group(3)), m.group(4))
    return out


class GamesSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("docker") is None:
            raise unittest.SkipTest("no docker")
        if subprocess.run(["docker", "image", "inspect", TEST_IMAGE], capture_output=True).returncode:
            build = subprocess.run(["docker", "build", "--platform", "linux/arm64", "-t", TEST_IMAGE,
                                    os.path.join(ROOT, "tests", "behaviour", "games-setup")], capture_output=True)
            if build.returncode:
                raise unittest.SkipTest(f"cannot build {TEST_IMAGE}")
        cls.tmp = tempfile.mkdtemp(prefix="pp-games-")
        inp, cls.out = os.path.join(cls.tmp, "in"), os.path.join(cls.tmp, "out")
        os.makedirs(os.path.join(inp, "lib"))
        os.makedirs(cls.out)
        for name in os.listdir(os.path.join(ROOT, "system", "lib", "paperplane")):
            shutil.copy(os.path.join(ROOT, "system", "lib", "paperplane", name), os.path.join(inp, "lib"))
        bb = cls.input_pins()["busybox"]
        blob = common.extract_deb_member(common.busybox_deb(ROOT, bb), bb["deb_member"])
        with open(os.path.join(inp, "busybox"), "wb") as fh:
            fh.write(blob)
        # The test build of ppgrow, from the current source: the recipe's build with PPGROW_TEST=1, never cached.
        build = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "pkg.py"), "run", "ppgrow",
                                "--out", os.path.join(cls.tmp, "ppgrow"), "--env", "PPGROW_TEST=1"],
                               capture_output=True, text=True)
        if build.returncode:
            raise RuntimeError("ppgrow test build failed: " + build.stdout + build.stderr)
        shutil.copy(os.path.join(cls.tmp, "ppgrow", "ppgrow-test"), os.path.join(inp, "ppgrow"))
        with open(os.path.join(inp, "layout"), "w") as fh:
            fh.write(common.games_layout_text())
        # The skeleton as the builder stages it.
        stage = os.path.join(cls.tmp, "stage")
        os.makedirs(stage)
        dirs = common.check_game_dirs(DIRS)
        common.stage_games_setup(stage, cls.input_pins(), ROOT, b"Games go in Roms.\n", dirs)
        shutil.copytree(os.path.join(stage, common.GAMES_SKEL_DIR), os.path.join(inp, "skel"))
        # A test kit's gamessetup.sh with its hooks, and its library.
        lib_stage = os.path.join(cls.tmp, "lib-stage")
        os.makedirs(os.path.join(lib_stage, "lib", "paperplane"))
        shutil.copy(os.path.join(ROOT, "system", *testlibrary.SCRIPT.split("/")),
                    os.path.join(lib_stage, *testlibrary.SCRIPT.split("/")))
        testlibrary.stage(lib_stage, LIBRARY_SPEC, ["tar", "gunzip"])
        os.makedirs(os.path.join(inp, "liblib"))
        shutil.copy(os.path.join(lib_stage, *testlibrary.SCRIPT.split("/")), os.path.join(inp, "liblib"))
        shutil.copy(os.path.join(lib_stage, *testlibrary.ARCHIVE.split("/")), os.path.join(inp, "library.tar.gz"))
        cls.library = testlibrary.make(LIBRARY_SPEC)
        cases = list(SIZES) + list(CUTS) + list(REFUSALS) + list(OTHERS) + list(LIBRARY)
        # /x, with the cards, in memory: on the VM's disk each fsync waits for the other containers' writes.
        mounts = ["--tmpfs", "/x:exec,dev", "-v", f"{inp}:/in:ro", "-v", f"{cls.out}:/out",
                  "-v", f"{os.path.join(ROOT, 'tests', 'behaviour', 'games-setup', 'run_cases.sh')}:/run_cases.sh:ro"]
        if os.environ.get("PP_NEW_IMAGE"):
            mounts += ["-v", f"{os.path.abspath(os.environ['PP_NEW_IMAGE'])}:/img/new.img:ro",
                       "-v", f"{os.path.abspath(os.environ['PP_NEW_ROOTFS'])}:/img/root:ro"]
            cases.append("image")
        run = subprocess.run(["docker", "run", "--rm", "--pull=never", "--privileged", "--platform",
                              "linux/arm64", "--network", "none", *mounts, TEST_IMAGE, "bash",
                              "/run_cases.sh", *cases], capture_output=True, text=True, timeout=3600)
        cls.run_output = run.stdout + run.stderr
        cls.skel_listing = read(os.path.join(cls.out, "skel_listing"))
        cls.skel_files = read(os.path.join(cls.out, "skel_files"))

    @classmethod
    def input_pins(cls):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import locks
        return locks.read(ROOT, "chips/rk3326/chip.json")

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None) and not os.environ.get("PP_KEEP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.out, *parts)

    def final(self, case):
        return int(read(self.path(case, "final")))

    def assert_done_card(self, case, look):
        """A finished GAMES: p3 0x0C to FINAL, p1 and p2 as made, clean FAT32 GAMES with the
        skeleton and nothing else, 32 KiB clusters."""
        final = self.final(case)
        parts = table(read(self.path(case, look, "table")))
        self.assertEqual(parts[1], (32768, 524288, "b"), case)
        self.assertEqual(parts[2], (557056, 2097152, "83"), case)
        self.assertEqual(parts[3], (4751360, final, "c"), case)
        self.assertEqual(parts[4], (2654208, 2097152, "83"), "SYSTEM-B kept")
        self.assertEqual(final % 2, 0)
        self.assertEqual(read(self.path(case, look, "fsck_rc")).strip(), "0",
                         read(self.path(case, look, "fsck"), ""))
        self.assertEqual(read(self.path(case, look, "label")).strip(), "GAMES")
        self.assertEqual(read(self.path(case, look, "statfs")).split()[0], "32768")
        fsck = read(self.path(case, look, "fsck"))
        self.assertIn(f"{final} sectors total", fsck)
        self.assertIn("4751360 hidden sectors", fsck)
        m = re.search(r"Data area starts at byte (\d+)", fsck)
        self.assertEqual((4751360 * 512 + int(m.group(1))) % (4 * 1024 * 1024), 0, "data area on 4 MiB")

    def assert_skeleton(self, case, look):
        self.assertEqual(read(self.path(case, look, "listing")), self.skel_listing, case)
        self.assertEqual(read(self.path(case, look, "files")), self.skel_files, case)

    # ------------------------------------------------------------- sizes

    def test_first_boot_makes_games_to_the_end_of_8_32_128_gb_cards(self):
        for case in SIZES:
            with self.subTest(case=case):
                log = read(self.path(case, "boot1", "log"))
                self.assertIn("result=done", log, self.run_output[-3000:])
                self.assertIn("Preparing card...", read(self.path(case, "boot1", "tty")))
                self.assert_done_card(case, "after1")
                self.assert_skeleton(case, "after1")
                disk = int(read(self.path(case, "after1", "disk_sectors")))
                self.assertEqual(self.final(case), disk // 2048 * 2048 - 4751360 - 2048)
                self.assertIn("sectors_per_cluster=64", log)
                self.assertIn("pp_games: done in", read(self.path(case, "boot1", "kmsg")))

    def test_second_boot_does_nothing(self):
        for case in SIZES:
            with self.subTest(case=case):
                self.assertTrue(os.path.exists(self.path(case, "boot2", "nolog")))
                self.assertEqual(read(self.path(case, "boot2", "tty")), "")
                for name in ("mbr_sha", "p3head_sha", "listing", "files", "table"):
                    self.assertEqual(read(self.path(case, "after1", name)),
                                     read(self.path(case, "after2", name)), name)

    # -------------------------------------------------------------- cuts

    def test_a_power_cut_at_any_step_is_finished_by_the_next_boot(self):
        for case in CUTS:
            with self.subTest(case=case):
                log1 = read(self.path(case, "boot1", "log"))
                out1 = read(self.path(case, "boot1", "out"))
                self.assertTrue("test stop after" in log1 or "ppgrow: test stop at" in log1, log1 + out1)
                self.assertEqual(read(self.path(case, "boot1", "rc")).strip(), "0", "boot.sh goes on")
                parts = table(read(self.path(case, "after1", "table")))
                self.assertEqual(parts[1], (32768, 524288, "b"))
                self.assertEqual(parts[2], (557056, 2097152, "83"))
                self.assertEqual(parts[4], (2654208, 2097152, "83"))
                final = self.final(case)
                if case in ("cut_games_check", "cut_ppgrow_create-zeroed"):
                    self.assertNotIn(3, parts)
                elif case in ("cut_ppgrow_finish-mbr", "cut_games_finish"):
                    self.assertEqual(parts[3], (4751360, final, "c"))
                else:
                    self.assertEqual(parts[3], (4751360, final + 2047, "da"), "unfinished marker")
                if case in ("cut_ppgrow_finish-mbr", "cut_games_finish"):
                    self.assertTrue(os.path.exists(self.path(case, "boot2", "nolog")))
                else:
                    log2 = read(self.path(case, "boot2", "log"))
                    self.assertIn("result=done", log2)
                    self.assertIn("Preparing card...", read(self.path(case, "boot2", "tty")))
                self.assert_done_card(case, "after2")
                self.assert_skeleton(case, "after2")
                self.assertTrue(os.path.exists(self.path(case, "boot3", "nolog")))

    def test_resume_modes_follow_the_first_sector(self):
        zero = ("cut_ppgrow_create-mbr", "cut_games_create", "cut_games_node", "cut_ppgrow_format-cleared",
                "cut_ppgrow_format-tables")
        ours = ("cut_games_format", "cut_games_mount", "cut_games_skeleton", "cut_games_unmount")
        for case in zero + ours:
            with self.subTest(case=case):
                log2 = read(self.path(case, "boot2", "log"))
                self.assertIn("mode=resume", log2)
                self.assertIn("p3fs=zero" if case in zero else "p3fs=ours", log2)
                if case in ours:
                    self.assertIn("step=only_skeleton rc=0", log2)
                    self.assertIn("step=format rc=0", log2)

    def test_partly_copied_skeleton_is_formatted_again(self):
        case = "partial_skeleton"
        log2 = read(self.path(case, "boot2", "log"))
        self.assertIn("step=only_skeleton rc=0", log2)
        self.assertIn("step=format rc=0", log2)
        self.assertIn("result=done", log2)
        self.assert_done_card(case, "after2")
        self.assert_skeleton(case, "after2")

    def test_files_from_a_computer_on_an_unfinished_games_are_never_formatted(self):
        case = "foreign_files"
        log2 = read(self.path(case, "boot2", "log"))
        self.assertIn("p3fs=ours", log2)
        self.assertIn("step=only_skeleton rc=1", log2)
        self.assertNotIn("step=format", log2)
        self.assertIn("result=done", log2)
        self.assert_done_card(case, "after2")
        listing = read(self.path(case, "after2", "listing")).splitlines()
        for line in self.skel_listing.splitlines():
            self.assertIn(line, listing)
        self.assertIn("./My Games/game one.gba", listing)
        user = read(self.path(case, "user_sha")).strip()
        self.assertIn(f"{user}  ./My Games/game one.gba", read(self.path(case, "after2", "files")))
        self.assertIn("./README.txt", read(self.path(case, "after2", "files")))

    # ---------------------------------------------------------- refusals

    def test_cards_not_as_the_image_made_them_are_left_alone(self):
        for case, reason in REFUSALS.items():
            with self.subTest(case=case):
                for boot in ("boot1", "boot2"):
                    if reason is None:
                        self.assertTrue(os.path.exists(self.path(case, boot, "nolog")))
                    else:
                        log = read(self.path(case, boot, "log"))
                        self.assertIn("result=not_done", log)
                        self.assertIn(reason, log)
                        self.assertIn("games setup", read(self.path(case, boot, "notes")))
                    self.assertNotIn("Preparing", read(self.path(case, boot, "tty")))
                for name in ("mbr_sha", "p3head_sha", "table"):
                    self.assertEqual(read(self.path(case, "before", name)), read(self.path(case, "after", name)),
                                     f"{case}: {name} changed")

    # ----------------------------------------------------------- library

    def library_files(self):
        """{path: sha256} of GAMES with the skeleton and the library, as look() lists a card's files."""
        files = dict(line.split("  ", 1)[::-1] for line in self.skel_files.splitlines())
        for path, data in self.library["members"]:
            if data is not None:
                files["./" + path] = hashlib.sha256(data).hexdigest()
        return files

    def assert_library(self, case, look):
        """A finished GAMES with the skeleton and the whole library, nothing else."""
        self.assert_done_card(case, look)
        listing = set(self.skel_listing.splitlines()) | {"./" + p for p, _d in self.library["members"]}
        self.assertEqual(set(read(self.path(case, look, "listing")).splitlines()), listing, case)
        files = dict(line.split("  ", 1)[::-1] for line in read(self.path(case, look, "files")).splitlines())
        self.assertEqual(files, self.library_files(), case)

    def test_a_kit_s_library_is_unpacked_after_the_skeleton(self):
        case = "library"
        log = read(self.path(case, "boot1", "log"))
        self.assertIn("result=done", log, self.run_output[-3000:])
        self.assertLess(log.index("step=skeleton rc=0"), log.index("step=test_library rc=0"))
        self.assertLess(log.index("step=test_library rc=0"), log.index("step=unmount rc=0"))
        self.assert_library(case, "after1")
        self.assertTrue(os.path.exists(self.path(case, "boot2", "nolog")))
        for name in ("mbr_sha", "listing", "files", "table"):
            self.assertEqual(read(self.path(case, "after1", name)), read(self.path(case, "after2", name)), name)

    def test_a_cut_after_or_during_the_unpack_keeps_p3_and_unpacks_again(self):
        for case in ("library_cut", "library_partial"):
            with self.subTest(case=case):
                log1 = read(self.path(case, "boot1", "log"))
                self.assertIn("test stop after", log1)
                parts = table(read(self.path(case, "after1", "table")))
                self.assertEqual(parts[3], (4751360, self.final(case) + 2047, "da"), "unfinished marker")
                log2 = read(self.path(case, "boot2", "log"))
                self.assertIn("p3fs=ours", log2)
                self.assertIn("step=only_skeleton rc=1", log2)
                self.assertNotIn("step=format", log2)
                self.assertLess(log2.index("step=skeleton rc=0"), log2.index("step=test_library rc=0"))
                self.assertIn("result=done", log2)
                self.assert_library(case, "after2")
                self.assertTrue(os.path.exists(self.path(case, "boot3", "nolog")))

    # ------------------------------------------------------------ timing

    def test_the_check_on_a_finished_card_runs_nothing_and_is_cheap(self):
        text = read(self.path("timing", "timing"))
        values = dict(word.split("=") for word in text.split())
        self.assertFalse(os.path.exists(self.path("timing", "ran_setup")))
        cost = int(values["check_ns"]) - int(values["loop_ns"])
        # Printed only: a host figure decides nothing (the device's boot record has its own time).
        print(f"\ncheck on a finished card (host, pinned BusyBox ash): {cost / 1000:.1f} us per boot "
              f"({text.strip()})", file=sys.stderr)

    # ------------------------------------------------------------- image

    def test_built_image_sets_up_games_with_its_own_skeleton(self):
        if not os.environ.get("PP_NEW_IMAGE"):
            self.skipTest("PP_NEW_IMAGE not set")
        log = read(self.path("image", "boot1", "log"))
        self.assertIn("result=done", log)
        self.assertEqual(read(self.path("image", "after", "fsck_rc")).strip(), "0")
        self.assertEqual(read(self.path("image", "after", "listing")), read(self.path("image", "skel_listing")))
        self.assertEqual(read(self.path("image", "after", "files")), read(self.path("image", "skel_files")))


if __name__ == "__main__":
    unittest.main()
