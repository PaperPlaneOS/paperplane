#!/usr/bin/env python3
"""Host tests of the RG SP boot sequence: system/lib/paperplane/sequence.sh and its hook in logger.sh, and the
loader's boot stages in the record (logger.sh read_bootstage).

Run with: python3 -I tests/behaviour/test_h700_sequence.py

A temporary folder stands in for BOOT, written as tools/build_image.py --test writes it for a six-entry kit (ENTRIES
below). Each "boot" reads the LABEL of extlinux.conf, then runs the script's step as logger.sh does. The scripts run
under macOS dash and bash; class RealBusyBox runs them under the pinned aarch64 BusyBox (skipped without Docker).
Not covered: vfat renames and power cuts on the card.
"""

import atexit
import hashlib
import importlib.util
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# The RG SP's root takes sequence.sh, startup-record.sh and sleep-record.sh from
# system/, the files its overlay replaces from the overlay, and /etc/paperplane-device from the builder. STAGED
# holds that /lib/paperplane and the facts file, staged with the builder's own functions (below, after h700).
STAGED = tempfile.mkdtemp(prefix="pp-rgsp-staged-")
atexit.register(shutil.rmtree, STAGED, True)
LIB = os.path.join(STAGED, "lib", "paperplane")
SCRIPT = os.path.join(LIB, "sequence.sh")
FACTS = os.path.join(STAGED, "etc", "paperplane-device")
SHELLS = ("/bin/dash", "/bin/bash")
# A test kit's six entries on the stand-in kernels (tests/integration/test_h700_image.py KERNEL_ENTRIES): what the
# builder lays out on BOOT for them is what sequence.sh steps through here.
ENTRIES = [{"name": "trim", "kernel": "Image-trim", "dtb": "rg-sp.dtb", "args": [], "boots": 2},
           {"name": "trim2", "kernel": "Image-trim2", "dtb": "rg-sp.dtb", "args": [], "boots": 2},
           {"name": "trim2-initcall", "kernel": "Image-trim2", "dtb": "rg-sp.dtb",
            "args": ["initcall_debug", "log_buf_len=4M"], "boots": 1},
           {"name": "trim-hdmi", "kernel": "Image-trimhdmi", "dtb": "rg-sp-hdmi.dtb", "args": [], "boots": 2},
           {"name": "trim-gz", "kernel": "Image-trim.gz", "dtb": "rg-sp.dtb", "args": [], "boots": 2},
           {"name": "trim-lz4", "kernel": "Image-trim.lz4", "dtb": "rg-sp.dtb", "args": [], "boots": 2}]
DOCKER_IMAGE = "debian:trixie-slim"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
common = sys.modules["image.common"]
testkit = sys.modules["image.testkit"]  # the test kits, imported by the family module


def stage_lib() -> None:
    pins = h700.load_pins()
    for overlay in (os.path.join(ROOT, pins["system"]), os.path.join(ROOT, pins["device"]["path"], pins["device"]["overlay"])):
        common.copy_overlay(STAGED, overlay)
    common.stage_device_facts(STAGED, common.load_device_facts(os.path.join(ROOT, pins["device"]["path"]), pins))


stage_lib()


# A sync that does nothing, first on the scripts' PATH: the host's sync(8) flushes every disk of this computer, which
# under the suites' load took seconds a boot; the syncs' place between the writes is test_syncs_come_between_the_writes'.
NOSYNC = os.path.join(STAGED, "nosync")
os.makedirs(NOSYNC)
with open(os.path.join(NOSYNC, "sync"), "w") as fh:
    fh.write("#!/bin/sh\nexit 0\n")
os.chmod(os.path.join(NOSYNC, "sync"), 0o755)
HOST_PATH = NOSYNC + ":/bin:/usr/bin"


def script_env(path=HOST_PATH, **extra) -> dict:
    """sequence.sh sources common.sh (its PATH from PAPERPLANE_PATH) and reads the RG SP's facts."""
    env = {"PATH": path, "PAPERPLANE_PATH": path, "PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS}
    env.update(extra)
    return env

ORDER = [(e["name"], e["boots"]) for e in ENTRIES]
NAMES = [n for n, _b in ORDER]


def make_boot(path: str) -> None:
    """BOOT as the builder lays it out for ENTRIES, plus files that must stay untouched."""
    with open(os.path.join(ROOT, "chips", "h700", "extlinux.conf.template")) as fh:
        template = fh.read()
    os.makedirs(os.path.join(path, "extlinux"))
    os.makedirs(os.path.join(path, "logs"))
    entries = {"entries": ENTRIES, "options": {"sequence": True}}
    files = {}
    for e in ENTRIES:
        append = f"root=/dev/mmcblk0p2 ro frontend=paperplane pp_entry={e['name']}"
        files[f"extlinux/extlinux.conf.{e['name']}"] = h700.extlinux_text(template, e["name"], e["kernel"],
                                                                         append, e["dtb"])
    files["extlinux/extlinux.conf"] = files[f"extlinux/extlinux.conf.{NAMES[0]}"]
    files.update(testkit.sequence_files(entries))
    files["README.txt"] = b"readme\n"
    files["Image-trim"] = b"kernel"
    files["logs/boot-00001.txt"] = b"record\n"
    for rel, data in files.items():
        with open(os.path.join(path, rel), "wb") as fh:
            fh.write(data)


def snapshot(path: str) -> dict:
    out = {}
    for base, _dirs, names in os.walk(path):
        for name in names:
            full = os.path.join(base, name)
            with open(full, "rb") as fh:
                out[os.path.relpath(full, path)] = hashlib.sha256(fh.read()).hexdigest()
    return out


def read(path: str) -> str:
    with open(path) as fh:
        return fh.read()


class Card:
    """One BOOT folder and the shell that runs the script."""

    def __init__(self, tmp: str, shell: str) -> None:
        self.boot = os.path.join(tmp, "BOOT")
        self.dir = os.path.join(self.boot, "extlinux")
        self.shell = shell
        make_boot(self.boot)
        self.ran = []

    def entry(self) -> str:
        """What U-Boot would start: the LABEL of extlinux.conf (pp_entry has the same name)."""
        first = read(os.path.join(self.dir, "extlinux.conf")).splitlines()[0]
        assert first.startswith("LABEL "), first
        return first[len("LABEL "):]

    def step(self, drawn=1, setup=0, entry=None, stop=None, env=None):
        entry = self.entry() if entry is None else entry
        self.ran.append(entry)
        environ = script_env((env or {}).get("PATH", HOST_PATH))
        if stop:
            environ["PAPERPLANE_SEQ_STOP"] = stop
        environ.update(env or {})
        result = subprocess.run([self.shell, SCRIPT, "step", self.dir, entry, str(drawn), str(setup)],
                                capture_output=True, text=True, env=environ, stdin=subprocess.DEVNULL, timeout=30)
        return result

    def show(self, entry=None):
        return subprocess.run([self.shell, SCRIPT, "show", self.dir, entry or self.entry()], capture_output=True,
                              text=True, env=script_env(), stdin=subprocess.DEVNULL, timeout=30)

    def state(self) -> list:
        return [line.split() for line in read(os.path.join(self.dir, "sequence.state")).splitlines()]

    def conf(self) -> bytes:
        with open(os.path.join(self.dir, "extlinux.conf"), "rb") as fh:
            return fh.read()

    def entry_file(self, name) -> bytes:
        with open(os.path.join(self.dir, f"extlinux.conf.{name}"), "rb") as fh:
            return fh.read()


def expected_run() -> list:
    """The first boot (card setup, not counted) and then each entry's boots."""
    return [NAMES[0]] + [n for n, b in ORDER for _ in range(b)]


class Sequence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def cards(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                yield Card(tempfile.mkdtemp(dir=self.tmp.name), shell)

    def run_to_end(self, card, limit=40):
        outs = []
        while len(card.ran) < limit:
            r = card.step(setup=1 if not card.ran else 0)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            outs.append(r.stdout)
            if "sequence finished" in r.stdout:
                return outs
        self.fail("never finished: " + " ".join(card.ran))

    def assert_bootable(self, card):
        conf = card.conf()
        self.assertIn(conf, [card.entry_file(n) for n in NAMES], "extlinux.conf is one whole entry file")

    def test_whole_sequence(self):
        for card in self.cards():
            before = snapshot(card.boot)
            outs = self.run_to_end(card)
            self.assertEqual(card.ran, expected_run())
            self.assertEqual(len(card.ran), 12, "README.txt says 12 boots")
            self.assertIn("counted=no (card setup boot)", outs[0])
            self.assertIn("position=1/6 entry=trim boots=0/2", outs[0])
            self.assertTrue(outs[2].rstrip().endswith("next=trim2 switched=yes"), outs[2])
            self.assertIn("position=6/6 entry=trim-lz4 boots=2/2 counted=yes next=trim-lz4 sequence finished",
                          outs[-1])
            self.assertEqual(card.state(), [[n, str(b), "0", "done"] for n, b in ORDER])
            self.assertEqual(card.conf(), card.entry_file("trim-lz4"))
            # After the end: stays on the last entry, says so, changes nothing.
            done = snapshot(card.boot)
            for _ in range(2):
                r = card.step()
                self.assertEqual(r.returncode, 0)
                self.assertIn("counted=no (entry done) next=trim-lz4 sequence finished", r.stdout)
            self.assertEqual(snapshot(card.boot), done)
            # Only extlinux.conf and sequence.state changed; nothing left behind.
            after = snapshot(card.boot)
            self.assertEqual(set(after), set(before))
            self.assertEqual({k for k in after if after[k] != before[k]},
                             {"extlinux/extlinux.conf", "extlinux/sequence.state"})

    def test_power_cut_at_every_point_of_a_switch(self):
        for cut in ("state-tmp", "state", "conf-tmp", "conf"):
            for card in self.cards():
                with self.subTest(cut=cut):
                    card.step(setup=1)
                    card.step()
                    r = card.step(stop=cut)              # trim's second counted boot: the switch
                    self.assertEqual(r.returncode, 99, r.stdout + r.stderr)
                    self.assertIn(f"test stop after {cut}", r.stdout)
                    self.assert_bootable(card)
                    expect_conf = "trim2" if cut == "conf" else "trim"
                    self.assertEqual(card.entry(), expect_conf)
                    self.assertEqual(card.conf(), card.entry_file(expect_conf))
                    self.assertEqual(len(card.state()), 6, "sequence.state is whole")
                    left = set(os.listdir(card.dir))
                    # The next boot finishes the job; the whole sequence still runs in order.
                    outs = self.run_to_end(card)
                    self.assertFalse({"sequence.state.tmp", "extlinux.conf.tmp"} & set(os.listdir(card.dir)))
                    self.assertTrue(left <= set(os.listdir(card.dir)) | {"sequence.state.tmp", "extlinux.conf.tmp"})
                    self.assertEqual(card.state(), [[n, str(b), "0", "done"] for n, b in ORDER])
                    collapsed = [n for i, n in enumerate(card.ran) if i == 0 or card.ran[i - 1] != n]
                    self.assertEqual(collapsed, NAMES, "entries in order, none skipped")
                    extra = len(card.ran) - len(expected_run())
                    # Before the state was renamed, the cut boot is not counted (one boot again);
                    # after it, the conf may lag and one boot of the old entry is extra.
                    self.assertEqual(extra, {"state-tmp": 1, "state": 1, "conf-tmp": 1, "conf": 0}[cut], card.ran)
                    self.assertIn("sequence finished", outs[-1])

    def test_syncs_come_between_the_writes(self):
        for card in self.cards():
            stubs = os.path.join(self.tmp.name, "stubs-" + os.path.basename(card.shell))
            os.makedirs(stubs, exist_ok=True)
            log = os.path.join(stubs, "log")
            with open(os.path.join(stubs, "sync"), "w") as fh:
                fh.write(f'#!/bin/sh\ncd "{card.dir}" || exit 1\n'
                         f'{{ ls | tr "\\n" " "; head -n 1 extlinux.conf; }} >>"{log}"\n')
            os.chmod(os.path.join(stubs, "sync"), 0o755)
            card.step(setup=1)
            card.step()
            if os.path.exists(log):
                os.unlink(log)
            r = card.step(env={"PATH": f"{stubs}:/bin:/usr/bin"})
            self.assertIn("switched=yes", r.stdout)
            lines = read(log).splitlines()
            self.assertEqual(len(lines), 4, lines)
            self.assertIn("sequence.state.tmp", lines[0])
            self.assertTrue(lines[0].endswith("LABEL trim"))
            self.assertNotIn("sequence.state.tmp", lines[1])
            self.assertTrue(lines[1].endswith("LABEL trim"), "state renamed before extlinux.conf is touched")
            self.assertIn("extlinux.conf.tmp", lines[2])
            self.assertTrue(lines[2].endswith("LABEL trim"))
            self.assertNotIn(".tmp", lines[3])
            self.assertTrue(lines[3].endswith("LABEL trim2"))

    def test_no_first_frame_is_tried_again_then_failed(self):
        for card in self.cards():
            card.step(setup=1)
            card.step()
            card.step()                                   # now on trim2
            self.assertEqual(card.entry(), "trim2")
            r = card.step(drawn=0)
            self.assertIn("counted=no (no first frame, try 1 of 3) next=trim2", r.stdout)
            r = card.step(drawn=1)
            self.assertIn("boots=1/2 counted=yes next=trim2", r.stdout)
            r = card.step(drawn=0)
            self.assertIn("try 2 of 3", r.stdout)
            r = card.step(drawn=0)
            self.assertIn("counted=no (no first frame, try 3 of 3) failed next=trim2-initcall switched=yes",
                          r.stdout)
            self.assertEqual(card.state()[1], ["trim2", "1", "3", "failed"])
            self.assertEqual(card.entry(), "trim2-initcall")
            self.run_to_end(card)
            self.assertEqual(card.state()[1], ["trim2", "1", "3", "failed"])
            self.assertEqual([s[3] for s in card.state()], ["done", "failed", "done", "done", "done", "done"])

    def test_last_entry_failing_ends_the_sequence_on_it(self):
        for card in self.cards():
            card.step(setup=1)
            while card.entry() != "trim-lz4":
                card.step()
            for _ in range(2):
                self.assertNotIn("finished", card.step(drawn=0).stdout)
            r = card.step(drawn=0)
            self.assertIn("failed next=trim-lz4 sequence finished", r.stdout)
            self.assertEqual(card.entry(), "trim-lz4")

    def test_setup_boot_never_counts(self):
        for card in self.cards():
            r = card.step(drawn=1, setup=1)
            self.assertIn("counted=no (card setup boot)", r.stdout)
            r = card.step(drawn=0, setup=1)
            self.assertIn("counted=no (card setup boot)", r.stdout)
            self.assertEqual(card.state()[0], ["trim", "0", "0", "pending"])

    def test_moved_on_by_hand(self):
        """README.txt: delete extlinux.conf, rename the next test's file to extlinux.conf."""
        for card in self.cards():
            card.step(setup=1)
            while card.entry() != "trim-hdmi":
                card.step()
            # trim-hdmi stays black: forced off, nothing runs. Moved on by hand.
            os.unlink(os.path.join(card.dir, "extlinux.conf"))
            os.rename(os.path.join(card.dir, "extlinux.conf.trim-gz"), os.path.join(card.dir, "extlinux.conf"))
            r = card.step()
            self.assertIn("position=5/6 entry=trim-gz boots=1/2 counted=yes skipped=trim-hdmi next=trim-gz", r.stdout)
            r = card.step()
            self.assertIn("next=trim-lz4 switched=yes", r.stdout)
            outs = self.run_to_end(card)
            self.assertIn("sequence finished", outs[-1])
            self.assertEqual([s[3] for s in card.state()], ["done", "done", "done", "skipped", "done", "done"])
            # "After the last test, use extlinux.conf.trim": the card stays on it.
            os.unlink(os.path.join(card.dir, "extlinux.conf"))
            os.rename(os.path.join(card.dir, "extlinux.conf.trim"), os.path.join(card.dir, "extlinux.conf"))
            before = snapshot(card.boot)
            r = card.step()
            self.assertEqual(r.returncode, 0)
            self.assertIn("entry=trim boots=2/2 counted=no (entry done) next=trim sequence finished", r.stdout)
            self.assertEqual(snapshot(card.boot), before)

    def test_missing_state_leaves_everything_alone(self):
        for card in self.cards():
            card.step(setup=1)
            os.unlink(os.path.join(card.dir, "sequence.state"))
            before = snapshot(card.boot)
            r = card.step()
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout, "left alone: no sequence.state; extlinux.conf not changed\n")
            self.assertEqual(snapshot(card.boot), before, "nothing written, nothing made")

    def test_unreadable_state_or_list(self):
        bad_states = ["trim 0 0 pending\n", "trim 0 0 maybe\n" + "x 0 0 pending\n" * 5,
                      "".join(f"{n} 0 0 pending\n" for n in reversed(NAMES)),
                      "".join(f"{n} 01 0 pending\n" for n in NAMES), "\0\0\0\n",
                      "".join(f"{n} 0 0 pending extra\n" for n in NAMES)]
        for card in self.cards():
            for text in bad_states:
                with open(os.path.join(card.dir, "sequence.state"), "w") as fh:
                    fh.write(text)
                before = snapshot(card.boot)
                r = card.step()
                self.assertEqual(r.returncode, 1, text)
                self.assertIn("left alone: sequence.state unreadable", r.stdout)
                self.assertEqual(snapshot(card.boot), before)
            with open(os.path.join(card.dir, "sequence.txt"), "w") as fh:
                fh.write("trim 0\n")
            r = card.step()
            self.assertIn("left alone: sequence.txt unreadable", r.stdout)

    def test_state_that_cannot_be_written(self):
        for card in self.cards():
            card.step(setup=1)
            before = snapshot(card.boot)
            os.chmod(card.dir, stat.S_IRUSR | stat.S_IXUSR)
            try:
                r = card.step()
            finally:
                os.chmod(card.dir, 0o755)
            self.assertEqual(r.returncode, 1)
            self.assertIn("cannot write sequence.state; extlinux.conf not changed", r.stdout)
            self.assertEqual(snapshot(card.boot), before)

    def test_entry_file_that_is_missing_or_wrong(self):
        for card in self.cards():
            card.step(setup=1)
            card.step()
            os.unlink(os.path.join(card.dir, "extlinux.conf.trim2"))
            r = card.step()
            self.assertEqual(r.returncode, 1)
            self.assertIn("next=trim2: no extlinux.conf.trim2; extlinux.conf not changed", r.stdout)
            self.assertEqual(card.entry(), "trim")
            with open(os.path.join(card.dir, "extlinux.conf.trim2"), "w") as fh:
                fh.write("LABEL trim\n  LINUX /Image-trim\n")
            r = card.step()
            self.assertIn("extlinux.conf.trim2 is not an entry file", r.stdout)
            self.assertEqual(card.entry(), "trim")

    def test_unknown_or_no_entry(self):
        for card in self.cards():
            before = snapshot(card.boot)
            for entry, why in (("control", "pp_entry=control is not in sequence.txt"),
                               ("", "no pp_entry on the kernel command line")):
                r = card.step(entry=entry)
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"left alone: {why}", r.stdout)
            self.assertEqual(snapshot(card.boot), before)

    def test_card_without_a_sequence(self):
        for card in self.cards():
            for name in ("sequence.txt", "sequence.state"):
                os.unlink(os.path.join(card.dir, name))
            before = snapshot(card.boot)
            r = card.step()
            self.assertEqual((r.returncode, r.stdout), (1, "none on this card\n"))
            self.assertEqual(snapshot(card.boot), before)

    def test_show_reads_only(self):
        for card in self.cards():
            card.step(setup=1)
            card.step()
            for name in ("sequence.state.tmp", "extlinux.conf.tmp"):
                with open(os.path.join(card.dir, name), "w") as fh:
                    fh.write("left by a cut\n")
            before = snapshot(card.boot)
            r = card.show()
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "position=1/6 entry=trim boots=1/2 status=pending (counted at power-off)\n")
            self.assertEqual(snapshot(card.boot), before)
            r = card.step()
            self.assertFalse({"sequence.state.tmp", "extlinux.conf.tmp"} & set(os.listdir(card.dir)))


class LoggerHook(unittest.TestCase):
    """sequence_record and compose_csv from boot-record.sh (the record's own code, which logger.sh sources), run with
    common.sh and the RG SP's facts."""

    def run_hook(self, root, why):
        code = ('. "$PAPERPLANE_LIB/common.sh"; device_facts; . "$PAPERPLANE_LIB/boot-record.sh"; '
                f'BOOT_MNT=$PAPERPLANE_ROOT/boot; RECORD_WHY={why}; LIB=$PAPERPLANE_LIB; sequence_record; '
                'compose_csv x | tail -n 1')
        env = script_env(PAPERPLANE_ROOT=root)
        return subprocess.run(["/bin/dash", "-c", code], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)

    def test_power_off_steps_once_and_other_records_only_read(self):
        with tempfile.TemporaryDirectory() as root:
            for d in ("proc", "run/paperplane"):
                os.makedirs(os.path.join(root, d))
            make_boot(os.path.join(root, "boot"))
            with open(os.path.join(root, "proc", "cmdline"), "w") as fh:
                fh.write("root=/dev/mmcblk0p2 ro frontend=paperplane pp_entry=trim\n")
            run = os.path.join(root, "run", "paperplane")
            with open(os.path.join(run, "menu_first_draw"), "w") as fh:
                fh.write("0.84\n")
            state = os.path.join(root, "boot", "extlinux", "sequence.state")
            before = read(state)
            r = self.run_hook(root, "initial")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(read(os.path.join(run, "pp_entry")), "trim\n")
            self.assertIn("status=pending (counted at power-off)", read(os.path.join(run, "sequence")))
            self.assertEqual(read(state), before, "a record before power-off writes nothing on BOOT")
            r = self.run_hook(root, "shutdown-poweroff")
            self.assertIn("position=1/6 entry=trim boots=1/2 counted=yes next=trim", read(os.path.join(run, "sequence")))
            self.assertIn(";pp_entry=trim;sequence=position=1/6 entry=trim boots=1/2 counted=yes next=trim;", r.stdout)
            self.assertEqual(len(r.stdout.strip().split(",")), 22, "the notes field adds no comma")
            self.assertEqual(read(state).splitlines()[0], "trim 1 0 pending")
            r = self.run_hook(root, "shutdown-reboot")
            self.assertEqual(read(state).splitlines()[0], "trim 1 0 pending", "once per boot")
            # The first boot of a card (GAMES set up) does not count.
            os.unlink(os.path.join(run, "sequence.done"))
            with open(os.path.join(run, "games_setup"), "w") as fh:
                fh.write("mode=setup\n")
            self.run_hook(root, "shutdown-poweroff")
            self.assertIn("card setup boot", read(os.path.join(run, "sequence")))

    def test_record_lines(self):
        with open(os.path.join(LIB, "logger.sh")) as fh:
            logger = fh.read()
        with open(os.path.join(LIB, "boot-record.sh")) as fh:
            text = fh.read()
        # The RG SP's record has the entry's lines in every record (PP_RECORD_ALWAYS entry).
        self.assertIn("    record_has entry && show_marker pp_entry pp_entry\n", text)
        self.assertIn("printf 'sequence=%s\\n' \"${LINE:-not read}\"", text)
        self.assertIn('"$LIB/sequence.sh" step "$BOOT_MNT/$PP_SEQ_DIR" "$ENTRY" "$drawn" "$setup"', text)
        # The record's own entry lines on GAMES (games_record) need no BOOT; the sequence's on a test image: at a
        # power-off or restart its step, with or without pp_testlog=1, and with a record due where the card is, once a
        # boot, read-only (tests/behaviour/test_h700_startup.py TestBootOnly runs both); the panel swap file after a
        # boot that swapped the panel (tests/behaviour/test_diag_shell.py Logger). BOOT's record (when GAMES cannot be
        # written) has them too.
        self.assertIn("    record_has entry && entry_record\n    if games_target; then\n", logger)
        self.assertIn("        save_sdtune\n        { [ \"${PP_CAP_SEQUENCE:-0}\" = 1 ] || record_has entry; } && sequence_record\n"
                      "        write_files", logger)
        self.assertIn("    elif [ \"$SEQUENCE_STEP\" != 0 ]; then\n        sequence_record\n", logger)
        self.assertIn("        if [ \"${PP_CAP_SEQUENCE:-0}\" = 1 ] && sequence_card; then\n            case $1 in\n"
                      "                shutdown-*) SEQUENCE_STEP=1 ;;\n"
                      "                *) record_on && [ ! -e \"$RUN_DIR/sequence\" ] && SEQUENCE_STEP=show ;;\n"
                      "            esac\n        fi\n"
                      "        [ \"$SEQUENCE_STEP\" != 0 ] || sdtune_cache || panel_swap_due || return 0\n", logger)


# U-Boot's records as the stamps loader writes them (loader notes, "The marks"), newest first as in
# its device tree, with a skipped node number (common/bootstage.c:290-296 skips a zero time without
# reusing the number) and one value above 2^24 so every byte of the big-endian cell counts.
FAKE_STAGES = [("start_kernel", "mark", 2310500), ("boot_jump_linux", "mark", 2309000),
               ("pp_image_placed", "mark", 2290000), ("pp_unpack_done", "mark", 2150000),
               ("bootm_start", "mark", 1980000), ("pp_kernel_read", "mark", 1960000),
               ("pp_label_boot", "mark", 1550000), ("pp_bootcmd", "mark", 1300000),
               ("main_loop", "mark", 1250000), ("dm_r", "accum", 61000), ("board_init_r", "mark", 1100000),
               ("dm_f", "accum", 9000), ("board_init_f", "mark", 1000000), ("end phase", "mark", 520000),
               ("pp_dcdc3_reg=0x46", "mark", 519000), ("pp_spl_fit_loaded", "mark", 518000),
               ("pp_spl_mmc_ready", "mark", 470000), ("pp_dram_done", "mark", 450000),
               ("pp_dram_start", "mark", 300000), ("pp_spl_entry", "mark", 200000), ("SPL", "mark", 210000),
               ("reset", "mark", 0), ("big", "mark", 0x0123ABCD)]


# The records of an m3a boot (raw Image) in U-Boot's node order: the report numbers the records
# backwards, so node 0 is pp_jump, the last one; SPL's early marks (pp_spl_reset ... pp_dram_done)
# are recorded after "SPL" although they come before it in time. Values are made up; names and
# order follow the loader patches (chips/h700/loader/patches/).
M3A_STAGES = [("pp_jump", "mark", 2104000), ("start_kernel", "mark", 2100001),
              ("boot_jump_linux", "mark", 2100000), ("pp_image_placed", "mark", 2088400),
              ("bootm_start", "mark", 2088000), ("pp_kernel_read", "mark", 2085000),
              ("pp_label_boot", "mark", 1080000), ("pp_bootcmd", "mark", 1052500), ("main_loop", "mark", 1052000),
              ("eth_common_init", "mark", 1050000), ("dm_r", "accum", 9000), ("pp_i_initr_mmc", "accum", 28000),
              ("pp_i_initr_dm", "accum", 9500), ("pp_i_initr_malloc", "accum", 32000),
              ("pp_i_initr_caches", "accum", 3000), ("board_init_r", "mark", 980000), ("dm_f", "accum", 148000),
              ("pp_i_reloc_fdt", "accum", 40000), ("pp_i_initf_dm", "accum", 150000),
              ("board_init_f", "mark", 660000), ("end phase", "mark", 650300),
              ("pp_dcdc3_reg=0x46", "mark", 650010), ("pp_spl_fit_loaded", "mark", 650000),
              ("pp_spl_fit_read", "mark", 345000), ("pp_spl_mmc_ready", "mark", 275000),
              ("pp_dram_done", "mark", 230000), ("pp_dram_start", "mark", 130000),
              ("pp_spl_entry", "mark", 112000), ("pp_spl_reset", "mark", 110000), ("SPL", "mark", 245000),
              ("reset", "mark", 0)]


def m3a_fifty() -> list:
    """M3A_STAGES padded to 50 records with more initcall durations (pp_i_<name>): the most expected
    from m3a."""
    extra = [(f"pp_i_initr_extra_{i:02d}", "accum", 3000 + i) for i in range(50 - len(M3A_STAGES))]
    return M3A_STAGES[:10] + extra + M3A_STAGES[10:]


def fake_bootstage(root: str, stages=FAKE_STAGES, skip=(5,)) -> str:
    """/proc/device-tree/bootstage as Linux shows U-Boot's node: one folder per record, its name
    with a trailing NUL, its mark or accum as 4 bytes big-endian; and the node's own name file."""
    base = os.path.join(root, "proc", "device-tree", "bootstage")
    os.makedirs(base)
    with open(os.path.join(base, "name"), "wb") as fh:
        fh.write(b"bootstage\0")
    node = 0
    for name, kind, value in stages:
        while node in skip:
            node += 1
        folder = os.path.join(base, str(node))
        os.makedirs(folder)
        with open(os.path.join(folder, "name"), "wb") as fh:
            fh.write(name.encode() + b"\0")
        with open(os.path.join(folder, kind), "wb") as fh:
            fh.write(struct.pack(">I", value))
        node += 1
    return base


READER = ('. "$PAPERPLANE_LIB/common.sh"; '
          'eval "$(sed -n \'/^BOOTSTAGE_DIR=/p;/^BOOTSTAGE_STATUS=/p;/^BOOTSTAGE_RECORDS=/p\' "$PAPERPLANE_LIB/boot-record.sh")"; '
          'eval "$(sed -n \'/^read_bootstage() {/,/^}/p\' "$PAPERPLANE_LIB/boot-record.sh")"; '
          'RECORD_WHY=$1; read_bootstage; '
          'for f in bootstage bootstage.time bootstage.txt; do [ -e "$RUN_DIR/$f" ] && cat "$RUN_DIR/$f"; done; :')


def stage_lines(stages=FAKE_STAGES, skip=(5,)) -> set:
    lines, node = set(), 0
    for name, kind, value in stages:
        while node in skip:
            node += 1
        lines.add(f"bootstage node={node} {kind}_us={value} name={name}")
        node += 1
    return lines


class LoaderStamps(unittest.TestCase):
    """read_bootstage from boot-record.sh against a fake device tree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.run_dir = os.path.join(self.root, "run", "paperplane")
        os.makedirs(self.run_dir)
        os.makedirs(os.path.join(self.root, "proc"), exist_ok=True)
        with open(os.path.join(self.root, "proc", "uptime"), "w") as fh:
            fh.write("12.34 40.00\n")

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, why, shell="/bin/dash"):
        env = script_env(PAPERPLANE_ROOT=self.root)
        r = subprocess.run([shell, "-c", READER, "reader", why], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def drawn(self):
        with open(os.path.join(self.run_dir, "menu_first_draw"), "w") as fh:
            fh.write("0.85\n")

    def test_every_record_in_both_shells(self):
        fake_bootstage(self.root)
        self.drawn()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                for name in ("bootstage", "bootstage.time", "bootstage.txt"):
                    path = os.path.join(self.run_dir, name)
                    if os.path.exists(path):
                        os.unlink(path)
                out = self.read("settled", shell).splitlines()
                self.assertEqual(out[0], f"bootstage={len(FAKE_STAGES)} records")
                self.assertEqual(out[1], "bootstage_read=12.34..12.34 record=settled")
                self.assertEqual(set(out[2:]), stage_lines())
                self.assertEqual(len(out[2:]), len(FAKE_STAGES))
                self.assertIn("bootstage node=15 mark_us=519000 name=pp_dcdc3_reg=0x46", out)
                self.assertIn("bootstage node=10 accum_us=61000 name=dm_r", out)
                self.assertIn(f"bootstage node=23 mark_us={0x0123ABCD} name=big", out)
                self.assertIn("bootstage node=14 mark_us=520000 name=end phase", out)
                self.assertNotIn("node=5 ", "\n".join(out), "the skipped number stays skipped")

    def test_fifty_records_from_m3a(self):
        """m3a gives more records (initcall durations, up to about 50): each one read, names with
        = and _ intact, node numbers past 9 and 39 read in glob order, read only after the frame."""
        stages = m3a_fifty()
        self.assertEqual(len(stages), 50)
        fake_bootstage(self.root, stages, skip=(7, 31))
        self.assertEqual(self.read("settled"), "", "nothing before the first frame")
        self.drawn()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                for name in ("bootstage", "bootstage.time", "bootstage.txt"):
                    path = os.path.join(self.run_dir, name)
                    if os.path.exists(path):
                        os.unlink(path)
                out = self.read("settled", shell).splitlines()
                self.assertEqual(out[0], "bootstage=50 records")
                self.assertEqual(set(out[2:]), stage_lines(stages, skip=(7, 31)))
                self.assertEqual(len(out[2:]), 50)
                self.assertIn("bootstage node=0 mark_us=2104000 name=pp_jump", out)
                self.assertIn("bootstage node=51 mark_us=0 name=reset", out)
                self.assertTrue(any(line.endswith(" accum_us=32000 name=pp_i_initr_malloc") for line in out))
                self.assertTrue(any(line.endswith(" mark_us=650010 name=pp_dcdc3_reg=0x46") for line in out))
                self.assertTrue(any(line.endswith(" accum_us=3018 name=pp_i_initr_extra_18") for line in out))

    def test_no_node_is_one_line_and_not_an_error(self):
        self.drawn()
        out = self.read("settled")
        self.assertEqual(out.splitlines()[0],
                         "bootstage=absent (no /proc/device-tree/bootstage: a loader without stamps)")
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "bootstage.txt")))

    def test_never_before_the_first_frame(self):
        fake_bootstage(self.root)
        for why in ("initial", "frontend-exit", "menu-exit", "settled"):
            self.assertEqual(self.read(why), "", why)
        self.assertEqual(os.listdir(self.run_dir), [], "nothing read, nothing written")
        # Powering off: read even without a frame (the boot is over).
        self.assertIn("records", self.read("shutdown-poweroff"))

    def test_a_boot_that_gave_up_is_read(self):
        fake_bootstage(self.root)
        with open(os.path.join(self.run_dir, "fatal"), "w") as fh:
            fh.write("x\n")
        self.assertIn(f"bootstage={len(FAKE_STAGES)} records", self.read("fatal"))

    def test_once_per_boot(self):
        base = fake_bootstage(self.root)
        self.drawn()
        first = self.read("settled")
        shutil.rmtree(os.path.join(base, "0"))
        self.assertEqual(self.read("shutdown-poweroff"), first)

    def test_odd_values(self):
        base = fake_bootstage(self.root, [("short", "mark", 1), ("neither", "mark", 2)], skip=())
        with open(os.path.join(base, "0", "mark"), "wb") as fh:
            fh.write(b"\x01\x02\x03")
        os.unlink(os.path.join(base, "1", "mark"))
        self.drawn()
        out = self.read("settled")
        self.assertIn("bootstage node=0 mark_us=bad(3 bytes) name=short", out)
        self.assertIn("bootstage node=1 accum_us=bad(0 bytes) name=neither", out)

    def test_the_record_carries_the_lines(self):
        with open(os.path.join(LIB, "logger.sh")) as fh:
            logger = fh.read()
        with open(os.path.join(LIB, "boot-record.sh")) as fh:
            text = fh.read()
        # After the first frame with pp_testlog=1; without it only in a failure's record at a power-off or restart
        # (boot-record.sh record_reads, by the RG SP's PP_LOADER_READ).
        self.assertIn('    if [ "$RECORD_NOW" = 1 ]; then\n        record_parts\n        record_reads\n        BOOT_MODE=rw\n',
                      logger)
        boot_write = logger[logger.index("\nboot_write() {"):]
        self.assertLess(boot_write.index("        record_reads\n"), boot_write.index("    if ! mount -t vfat"),
                        "read before BOOT is mounted, in the logger's own process")
        games_record = logger[logger.index("\ngames_record() {"):]
        self.assertLess(games_record.index("    record_reads\n"), games_record.index("    if games_target; then"),
                        "read before GAMES is mounted for the record")
        self.assertIn("                case $RECORD_WHY in shutdown-*) read_loader_kind; read_bootstage ;; esac\n", text)
        self.assertIn("    full_record && read_bootstage\n", text)
        self.assertIn("section 'loader boot stages (/proc/device-tree/bootstage)' cat \"$BOOTSTAGE_RECORDS\"", text)
        self.assertIn("bootstage=not read yet (read after the first frame)", text)
        self.assertIn("loader_stamps=${stages:-not read}", text)
        # The kernel's lines every record keeps: pp_boot and vdd-dram.
        self.assertIn('dmesg 2>/dev/null | grep -E "${pattern}pp_boot"', text)
        self.assertIn("\nPP_RECORD_REGULATORS='vdd-dram vdd-gpu-sys vdd-cpu'\n", read(FACTS))  # chip-wide
        self.assertIn("section 'dmesg' dmesg", text)


class RealBusyBox(unittest.TestCase):
    """The whole sequence and one cut under the pinned aarch64 BusyBox's ash (arm64 container)."""

    SCENARIO = r'''
set -u
BB=/x/bb
mkdir -p $BB
cp /in/busybox $BB/busybox
for a in sh cat cp mv rm sync cmp wc head ls tr; do ln -s busybox $BB/$a; done
export PATH=$BB PAPERPLANE_PATH=$BB PAPERPLANE_LIB=/in/lib PAPERPLANE_DEVICE_FACTS=/in/paperplane-device
cp -r /in/BOOT /x/BOOT
D=/x/BOOT/extlinux
boot() { e=$(head -n 1 $D/extlinux.conf); e=${e#LABEL }; echo "ran $e" >>/x/out; $BB/sh /in/lib/sequence.sh step $D "$e" 1 "$1" >>/x/out; echo "rc=$?" >>/x/out; }
boot 1
boot 0
e=trim; PAPERPLANE_SEQ_STOP=conf-tmp $BB/sh /in/lib/sequence.sh step $D trim 1 0 >>/x/out; echo "rc=$?" >>/x/out
echo "ran trim (cut)" >>/x/out
n=0
while [ $n -lt 20 ]; do boot 0; n=$((n+1)); done
cat $D/sequence.state >>/x/out
head -n 1 $D/extlinux.conf >>/x/out
ls $D >>/x/out
cat /x/out
'''

    def test_under_busybox(self):
        if shutil.which("docker") is None:
            raise unittest.SkipTest("no docker")
        if subprocess.run(["docker", "image", "inspect", DOCKER_IMAGE], capture_output=True).returncode:
            raise unittest.SkipTest(f"{DOCKER_IMAGE} not pulled")
        v4 = sys.modules["image.common"]
        bb = locks.read(ROOT, "chips/h700/chip.json")["busybox"]
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(inp)
            with open(os.path.join(inp, "busybox"), "wb") as fh:
                fh.write(v4.extract_deb_member(v4.busybox_deb(ROOT, bb), bb["deb_member"]))
            os.chmod(os.path.join(inp, "busybox"), 0o755)
            os.makedirs(os.path.join(inp, "lib"))
            for name in ("common.sh", "sequence.sh"):
                shutil.copy(os.path.join(LIB, name), os.path.join(inp, "lib"))
            shutil.copy(FACTS, inp)
            make_boot(os.path.join(inp, "BOOT"))
            run = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64",
                                  "--network", "none", "--name", f"pp-h700-builder-seqtest-{os.getpid()}",
                                  "-v", f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", self.SCENARIO],
                                 capture_output=True, text=True, timeout=300)
        out = run.stdout
        self.assertEqual(run.returncode, 0, out + run.stderr)
        self.assertIn("counted=no (card setup boot)", out)
        self.assertIn("test stop after conf-tmp\nrc=99", out)
        self.assertIn("next=trim-lz4 sequence finished", out)
        tail = out.split("rc=0\n")[-1].splitlines()
        self.assertEqual(tail[:6], [f"{n} {b} 0 done" for n, b in ORDER])
        self.assertEqual(tail[6], "LABEL trim-lz4")
        self.assertNotIn("extlinux.conf.tmp", tail)
        self.assertNotIn("sequence.state.tmp", tail)


    STAMPS = r'''
set -u
BB=/x/bb
mkdir -p $BB
cp /in/busybox $BB/busybox
for a in sh cat sed od tr mkdir cp rm; do ln -s busybox $BB/$a; done
export PATH=$BB
$BB/busybox | $BB/busybox head -n 1
for case in tree m3a absent; do
    rm -rf /x/root
    mkdir -p /x/root/run/paperplane /x/root/proc
    echo '1.50 2.00' >/x/root/proc/uptime
    echo 0.85 >/x/root/run/paperplane/menu_first_draw
    [ $case = tree ] && cp -r /in/root/proc/device-tree /x/root/proc/
    [ $case = m3a ] && cp -r /in/root-m3a/proc/device-tree /x/root/proc/
    echo "== $case"
    PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/in/lib PAPERPLANE_PATH=$BB $BB/sh -c "$1" reader settled
    echo "rc=$?"
done
'''

    def test_stamp_reader_under_busybox(self):
        if shutil.which("docker") is None:
            raise unittest.SkipTest("no docker")
        if subprocess.run(["docker", "image", "inspect", DOCKER_IMAGE], capture_output=True).returncode:
            raise unittest.SkipTest(f"{DOCKER_IMAGE} not pulled")
        v4 = sys.modules["image.common"]
        bb = locks.read(ROOT, "chips/h700/chip.json")["busybox"]
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            with open(os.path.join(inp, "busybox"), "wb") as fh:
                fh.write(v4.extract_deb_member(v4.busybox_deb(ROOT, bb), bb["deb_member"]))
            os.chmod(os.path.join(inp, "busybox"), 0o755)
            for name in ("common.sh", "boot-record.sh"):
                shutil.copy(os.path.join(LIB, name), os.path.join(inp, "lib"))
            fake_bootstage(os.path.join(inp, "root"))
            fake_bootstage(os.path.join(inp, "root-m3a"), m3a_fifty(), skip=(7, 31))
            run = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64",
                                  "--network", "none", "--name", f"pp-h700-builder-stamptest-{os.getpid()}",
                                  "-v", f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", self.STAMPS,
                                  "stamps", READER],
                                 capture_output=True, text=True, timeout=300)
        out = run.stdout
        self.assertEqual(run.returncode, 0, out + run.stderr)
        self.assertEqual(run.stderr, "")
        version, rest = out.split("\n", 1)
        self.assertTrue(version.startswith(f"{bb['version_string']} multi-call binary"), version)
        tree, absent = rest.split("== absent\n")
        tree, m3a = tree.split("== m3a\n")
        lines = tree.splitlines()
        self.assertEqual(lines[:3], ["== tree", f"bootstage={len(FAKE_STAGES)} records",
                                     "bootstage_read=1.50..1.50 record=settled"])
        self.assertEqual(set(lines[3:-1]), stage_lines())
        self.assertEqual(lines[-1], "rc=0")
        lines = m3a.splitlines()
        self.assertEqual(lines[:2], ["bootstage=50 records", "bootstage_read=1.50..1.50 record=settled"])
        self.assertEqual(set(lines[2:-1]), stage_lines(m3a_fifty(), skip=(7, 31)))
        self.assertEqual(lines[-1], "rc=0")
        self.assertEqual(absent.splitlines(), [
            "bootstage=absent (no /proc/device-tree/bootstage: a loader without stamps)",
            "bootstage_read=1.50 record=settled", "rc=0"])

# extlinux/extlinux.conf.default (image/boot/extlinux.py fallback_extlinux), the default pair with no
# pp_entry, on BOOT beside the sequence's files. sequence.sh never touches it, and a boot of it (a copy
# over extlinux.conf by hand) changes nothing.
FALLBACK_APPEND = "root=/dev/mmcblk0p2 ro frontend=paperplane"


class Fallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with open(os.path.join(ROOT, "chips", "h700", "extlinux.conf.template")) as fh:
            self.fallback = h700.extlinux_text(fh.read(), h700.FALLBACK_LABEL, "Image-trim", FALLBACK_APPEND, "rg-sp.dtb")

    def cards(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                card = Card(tempfile.mkdtemp(dir=self.tmp.name), shell)
                with open(os.path.join(card.dir, "extlinux.conf.default"), "wb") as fh:
                    fh.write(self.fallback)
                yield card

    def default_file(self, card):
        with open(os.path.join(card.dir, "extlinux.conf.default"), "rb") as fh:
            return fh.read()

    def test_the_name_and_no_sequence_word(self):
        self.assertEqual(h700.FALLBACK_NAME, "extlinux/extlinux.conf.default")
        self.assertNotIn(b"pp_entry", self.fallback)
        with open(SCRIPT) as fh:
            code = "\n".join(l for l in fh.read().splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("default", code, "sequence.sh names no fallback file")

    def test_never_touched_by_a_whole_sequence_or_a_cut(self):
        for card in self.cards():
            Sequence.run_to_end(self, card)
            self.assertEqual(self.default_file(card), self.fallback)
        for cut in ("state-tmp", "state", "conf-tmp", "conf"):
            for card in self.cards():
                with self.subTest(cut=cut):
                    card.step(setup=1)
                    card.step()
                    card.step(stop=cut)
                    card.step()
                    self.assertEqual(self.default_file(card), self.fallback)
                    self.assertEqual(sorted(os.listdir(card.dir)),
                                     sorted(["extlinux.conf", "extlinux.conf.default", "sequence.state", "sequence.txt"]
                                            + [f"extlinux.conf.{n}" for n in NAMES]))

    def test_a_boot_of_the_fallback_changes_nothing(self):
        """The README's recovery: extlinux.conf.default copied over extlinux.conf. That boot has no
        pp_entry, so sequence.sh leaves everything alone, at a power-off record too."""
        for card in self.cards():
            card.step(setup=1)
            card.step()
            with open(os.path.join(card.dir, "extlinux.conf"), "wb") as fh:
                fh.write(self.fallback)
            before = snapshot(card.boot)
            r = card.step(entry="")
            self.assertEqual(r.returncode, 1)
            self.assertIn("left alone: no pp_entry on the kernel command line", r.stdout)
            self.assertEqual(snapshot(card.boot), before)


if __name__ == "__main__":
    unittest.main()
