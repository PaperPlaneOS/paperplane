#!/usr/bin/env python3
"""ppupdate on a real vfat GAMES: what reaches the card when the power is cut right after a download, or during an
install.

The cases (tests/behaviour/update-fat/run_cases.sh) run in one privileged arm64 Docker container (the games-setup test
image: Debian's dosfstools and mtools) on a FAT32 volume attached to a loop device and mounted by the kernel. The
program under test is the root's ppupdate (packages/ppupdate, the build cache's), run with PPUPDATE_ROOT on a device
folder made by tests/unit/test_ppupdate.py (Card) and a stand-in curl that copies the files served from the
container's own folder. After each case, with the volume still mounted, the volume's file is copied: the state a
power cut leaves. Debian's fsck.fat -n and mtools read that copy.

On vfat a rename gives the new directory entry no cluster and size 0; only a write of the renamed file's own inode
fills them in (fs/fat/namei_vfat.c vfat_rename, fs/fat/inode.c __fat_write_inode). Checks:
- download (into GAMES/Update, and into an Update folder the download makes): done, and on the card the update file
  has its full size and bytes, no partial is left and fsck.fat finds nothing to reclaim;
- install: a file written on GAMES just before ppupdate install (never synced) is on the card, whole;
- the shell's form under the root's BusyBox: a file synced, renamed, then only the folder synced is empty on the
  card with its chain lost (the case that shows the check can see the fault); synced as file and then folder, it is
  whole.

PP_UPDATE_FAT_PPUPDATE=PATH runs another aarch64 build of ppupdate instead (an older one, to see a case fail).

Not covered: the device's kernel and card. Skipped without Docker or its test image. Writes only its scratch folders
(removed afterwards); no bytecode.
"""

import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests", "unit"))
import locks  # noqa: E402
import make_update as mu  # noqa: E402
import pkg  # noqa: E402
import test_ppupdate as tp  # noqa: E402

sys.path.insert(0, ROOT)  # image/
from image import common  # noqa: E402

TEST_IMAGE = "a10cfw-gamestest:trixie-1"
RUNNING = "0.0.1"  # http is accepted only on a development version
NEWER = "0.0.2"
NAME = f"paperplane-{tp.DEVICE}-{NEWER}.update"
SERVER = "http://updates.invalid:8080"

# The container's stand-in for curl: the URL's last part from /x/srv into -o's file, after what the file holds when
# -C - asks for a resume. The root's BusyBox runs it.
STAND_IN_CURL = r"""#!/x/bb/sh
out= url= resume=
while [ $# -gt 0 ]; do
    case $1 in
        -o) out=$2; shift ;;
        -C) resume=1; shift ;;
        -*) ;;
        *) url=$1 ;;
    esac
    shift
done
src=/x/srv/${url##*/}
[ -f "$src" ] || exit 22
have=0
[ -n "$resume" ] && [ -f "$out" ] && have=$(/x/bb/busybox stat -c %s "$out")
if [ "$have" -gt 0 ]; then
    /x/bb/busybox tail -c +$((have + 1)) "$src" >>"$out" || exit 23
else
    /x/bb/busybox cat "$src" >"$out" || exit 23
fi
"""


def read(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def listed_bytes(mdir_text: str, name: str):
    """The size mtools' long listing gives NAME (its long name at the line's end), or None when not listed."""
    for line in mdir_text.splitlines():
        if line.rstrip().endswith(name):
            m = re.search(r"\s(\d[\d ]*)\s+\d{4}-\d{2}-\d{2}\s", line)
            return int(m.group(1).replace(" ", "")) if m else None
    return None


@unittest.skipIf(shutil.which("docker") is None, "no docker")
class OnALoopDevice(tp.Card):
    @classmethod
    def setUpClass(cls):
        if subprocess.run(["docker", "image", "inspect", TEST_IMAGE], capture_output=True).returncode:
            build = subprocess.run(["docker", "build", "--platform", "linux/arm64", "-t", TEST_IMAGE,
                                    os.path.join(ROOT, "tests", "behaviour", "games-setup")], capture_output=True)
            if build.returncode:
                raise unittest.SkipTest(f"cannot build {TEST_IMAGE}")
        super().setUpClass()  # the device folder's tools and update files (tests/unit/test_ppupdate.py)
        system = bytearray(random.Random(5).randbytes(tp.SYSTEM_BYTES))  # does not compress: a long chain
        system[1024:2048] = cls.system[1024:2048]
        cls.update = tp.update_file(cls.seed, bytes(system), version=NEWER)
        cls.ppupdate = os.environ.get("PP_UPDATE_FAT_PPUPDATE") or pkg.path("ppupdate", "ppupdate", ROOT)
        cls.ran = False

    def setUp(self):
        if OnALoopDevice.ran:
            return
        super().setUp()  # self.root: the device folder
        OnALoopDevice.ran = True
        r = self.root
        self.release(RUNNING, urls=tp.server_urls(SERVER))
        os.makedirs(os.path.join(r, "usr/bin"))
        os.makedirs(os.path.join(r, "run"))
        self.write("usr/bin/curl", STAND_IN_CURL)
        os.chmod(os.path.join(r, "usr/bin/curl"), 0o755)
        inp = os.path.join(self.tmp, "in")
        srv = os.path.join(inp, "srv")
        os.makedirs(srv)
        with open(os.path.join(srv, NAME), "wb") as fh:
            fh.write(self.update)
        keys_json = os.path.join(self.tmp, "update-keys.json")
        with open(keys_json, "w") as fh:
            fh.write('{"keys": [{"name": "test", "role": "development", "public": "%s"}]}' % self.pub.hex())
        key = os.path.join(self.tmp, "test.key")
        with open(key, "w") as fh:
            fh.write(self.seed.hex() + "\n")
        mu.index(key, srv, [os.path.join(srv, NAME)], f"{SERVER}/v{NEWER}", keys_json)
        shutil.copytree(r, os.path.join(inp, "root"), symlinks=True)
        with open(os.path.join(inp, "name"), "w") as fh:
            fh.write(NAME)
        bb = locks.read(ROOT, "chips/rk3326/chip.json")["busybox"]
        with open(os.path.join(inp, "busybox"), "wb") as fh:
            fh.write(common.extract_deb_member(common.busybox_deb(ROOT, bb), bb["deb_member"]))
        shutil.copy(self.ppupdate, os.path.join(inp, "ppupdate"))
        out = OnALoopDevice.out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        run = subprocess.run(["docker", "run", "--rm", "--pull=never", "--privileged", "--platform", "linux/arm64",
                              "--network", "none", "-v", f"{inp}:/in:ro", "-v", f"{out}:/out",
                              "-v", f"{os.path.join(ROOT, 'tests', 'behaviour', 'update-fat', 'run_cases.sh')}"
                                    ":/run_cases.sh:ro",
                              TEST_IMAGE, "bash", "/run_cases.sh", "all"],
                             capture_output=True, text=True, timeout=600)
        OnALoopDevice.run_output = run.stdout + run.stderr

    def path(self, *parts):
        return os.path.join(self.out, *parts)

    def assert_clean_fsck(self, case):
        """Nothing but what any mounted volume shows (the dirty bit, the free count not yet written): no lost chain, no
        file whose size and chain differ, no cross-link."""
        report = read(self.path(case, "fsck.txt"))
        self.assertIn("fsck.fat 4.2", report)
        for word in ("Reclaimed", "unused clusters", "chain", "ross-linked", "File size", "truncat", "Unable"):
            self.assertNotIn(word, report, report)

    def assert_downloaded(self, case):
        stdout = read(self.path(case, "stdout"))
        self.assertIn(f"done /x/root/mnt/games/Update/{NAME}\nrc=0", stdout,
                      stdout + read(self.path(case, "stderr")) + self.run_output)
        listing = read(self.path(case, "mdir-long.txt"))
        self.assertEqual(listed_bytes(listing, NAME), len(self.update), listing)
        self.assertTrue(os.path.exists(self.path(case, "got")), listing)
        self.assertEqual(hashlib.sha256(read(self.path(case, "got"), "rb")).hexdigest(),
                         hashlib.sha256(self.update).hexdigest())
        self.assertNotIn(".partial-", listing)
        self.assert_clean_fsck(case)

    def test_download_reaches_the_card_whole(self):
        self.assert_downloaded("download")

    def test_download_into_a_new_update_folder_reaches_the_card_whole(self):
        self.assert_downloaded("download_new_folder")

    def test_install_writes_games_through_first(self):
        self.assertIn("rc=", read(self.path("install", "stdout")), self.run_output)
        self.assertTrue(os.path.exists(self.path("install", "got")), read(self.path("install", "mdir-long.txt")))
        self.assertEqual(read(self.path("install", "got"), "rb"), read(self.path("install", "want"), "rb"))
        self.assert_clean_fsck("install")

    def test_folder_sync_alone_leaves_an_empty_entry(self):
        """The fault itself, so that the check above is known to see it: size 0 and a lost chain."""
        listing = read(self.path("shell_folder_only", "mdir-long.txt"))
        self.assertEqual(listed_bytes(listing, "new.bin"), 0, listing + self.run_output)
        self.assertIn("Reclaimed", read(self.path("shell_folder_only", "fsck.txt")))

    def test_file_then_folder_sync_reaches_the_card_whole(self):
        listing = read(self.path("shell_file_then_folder", "mdir-long.txt"))
        self.assertEqual(listed_bytes(listing, "new.bin"), 300000, listing + self.run_output)
        self.assertEqual(read(self.path("shell_file_then_folder", "got"), "rb"),
                         read(self.path("shell_file_then_folder", "want"), "rb"))
        self.assert_clean_fsck("shell_file_then_folder")


if __name__ == "__main__":
    unittest.main()
