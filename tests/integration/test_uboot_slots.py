#!/usr/bin/env python3
"""The loaders' boot commands with ppslot, run in a U-Boot sandbox against a disk made here.

Run with: python3 -I tests/integration/test_uboot_slots.py

U-Boot proper from the loaders' pinned source (packages/u-boot-sunxi/package.json), sandbox_defconfig with the ppslot
patch (chips/h700/loader/patches/2015, the same as the RK3326's 1111) and the commands the boot commands use, built
in a throwaway container (the glibc SDK's loader image, --network none). The disk: an MBR with BOOT (p1, FAT32),
SYSTEM-A (p2, ext4) and SYSTEM-B (entry 4, ext4) in PaperPlane's order (p4 between p2 and p3), each system with its
/boot/extlinux files, and the boot control record's two copies (sectors 8 and 9) set per case. Each case runs the H700's
CONFIG_BOOTCOMMAND and the RK3326's pp_boot (paperplane.env) with "mmc 0" as "host 0",
then reads the record back. The sandbox cannot start an arm64 kernel, so every label returns after its files are
read: each case shows which files every step read, the words APPEND got, and what was written.

Also checks the two patches are the same, and that their new files are packages/ppbootctl's.

Host and Docker; standard library only. Writes its scratch folder (removed afterwards) and the sandbox build, kept by
content in work/test-cache/uboot-slots/ (built only when that is missing: about 15 s); no bytecode.
"""

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
H700_PATCH = "chips/h700/loader/patches/2015-ppslot-boot-control-command.patch"
RK_PATCH = "chips/rk3326/loader-mainline/patches/1111-ppslot-boot-control-command.patch"
SECTOR = 512
MIB = 2048
# A small card in PaperPlane's order: BOOT, SYSTEM-A, SYSTEM-B (entry 4), then GAMES (entry 3, not made here).
P1 = (2048, 16 * MIB)
P2 = (P1[0] + P1[1], 16 * MIB)
P4 = (P2[0] + P2[1], 16 * MIB)
DISK_SECTORS = P4[0] + P4[1] + MIB
APPEND = "root=/dev/mmcblk0p${pp_slot} ${pp_bc} pp_sys=%s"


def record(good=2, trial=0, tries=0, last=0, seq=1) -> bytes:
    """One copy's sector (packages/ppbootctl/ppbc.h)."""
    head = struct.pack("<IBBBBB", 0x43425050, 1, good, trial, tries, last) + b"\0\0\0" + struct.pack("<I", seq)
    return (head + struct.pack("<I", zlib.crc32(head))).ljust(SECTOR, b"\0")


ZERO = b"\0" * SECTOR


def new_files(patch: str) -> dict:
    """{path: text} of the files a patch creates (--- /dev/null)."""
    out, current, is_new = {}, None, False
    with open(os.path.join(ROOT, patch)) as fh:
        text = fh.read()
    for line in text.splitlines():
        if line.startswith("diff ") or line.startswith("--- "):
            current = None
            if line.startswith("--- "):
                is_new = line == "--- /dev/null"
        elif line.startswith("+++ b/"):
            current = line[6:] if is_new else None
            if current:
                out[current] = ""
        elif current and line.startswith("+"):
            out[current] += line[1:] + "\n"
    return out


def h700_bootcmd() -> str:
    with open(os.path.join(ROOT, "chips/h700/loader/u-boot.fragment")) as fh:
        text = fh.read()
    return re.search(r'^CONFIG_BOOTCOMMAND="(.*)"$', text, re.M).group(1)


def rk3326_pp_boot() -> str:
    """pp_boot as U-Boot's environment has it: paperplane.env without its comments (the file has no preprocessor
    lines), each tab-indented line joined to the variable above."""
    with open(os.path.join(ROOT, "chips/rk3326/loader-mainline/paperplane.env")) as fh:
        text = re.sub(r"/\*.*?\*/", "", fh.read(), flags=re.S)
    lines = text.splitlines()
    i = lines.index("pp_boot=")
    body = []
    for line in lines[i + 1:]:
        if not line.startswith("\t"):
            break
        body.append(line.strip())
    return " ".join(body)


def build_disk(tmp: str) -> str:
    """The disk: MBR, BOOT, both systems with their extlinux files (APPEND names the system)."""
    disk = os.path.join(tmp, "disk.img")
    mbr = bytearray(SECTOR)
    for index, (ptype, (start, count)) in ((0, (0x0B, P1)), (1, (0x83, P2)), (3, (0x83, P4))):
        at = 446 + 16 * index
        mbr[at + 4] = ptype
        mbr[at + 8:at + 16] = struct.pack("<II", start, count)
    mbr[510:512] = b"\x55\xaa"
    with open(disk, "wb") as fh:
        fh.truncate(DISK_SECTORS * SECTOR)
        fh.write(mbr)
    for name, (start, count) in (("a", P2), ("b", P4)):
        stage = os.path.join(tmp, f"stage-{name}")
        os.makedirs(os.path.join(stage, "boot", "extlinux"))
        for kernel in ("Image-lz4.uimg", "Image", "Image-h1.lz4", "tree.dtb"):
            with open(os.path.join(stage, "boot", kernel), "wb") as fh:
                fh.write(f"{name} {kernel}\n".encode() * 64)
        for conf, kernel in (("extlinux.conf", "Image-lz4.uimg"), ("fallback.conf", "Image")):
            with open(os.path.join(stage, "boot", "extlinux", conf), "w") as fh:
                fh.write(f"LABEL paperplane\n  LINUX /boot/{kernel}\n  FDT /boot/tree.dtb\n"
                         f"  APPEND {APPEND % name}\n")
        part = os.path.join(tmp, f"p-{name}.ext4")
        with open(part, "wb") as fh:
            fh.truncate(count * SECTOR)
        subprocess.run([shutil.which("mke2fs") or "mke2fs", "-q", "-t", "ext4", "-b", "4096", "-O",
                        "none,filetype,extent,sparse_super,large_file", "-L", f"SYSTEM-{name.upper()}", "-d", stage,
                        "-F", part], check=True, env=dict(os.environ, E2FSPROGS_FAKE_TIME="1700000000"),
                       stdin=subprocess.DEVNULL, capture_output=True)
        with open(part, "rb") as src, open(disk, "r+b") as dst:
            dst.seek(start * SECTOR)
            dst.write(src.read())
    fat = os.path.join(tmp, "p1.fat")
    with open(fat, "wb") as fh:
        fh.truncate(P1[1] * SECTOR)
    subprocess.run([shutil.which("mformat") or "mformat", "-i", fat, "-F", "-v", "BOOT", "::"], check=True)
    with open(fat, "rb") as src, open(disk, "r+b") as dst:
        dst.seek(P1[0] * SECTOR)
        dst.write(src.read())
    return disk


# Each case: the record before; then, for both boot commands, the slot each step boots (by the files read), the
# pp_bc words, and the record after (None: unchanged).
CASES = {
    "fresh": (ZERO + ZERO, {"slots": ["a"], "bc": "", "after": None}),
    "erased": (b"\xff" * 2 * SECTOR, {"slots": ["a"], "bc": "", "after": None}),
    "bad_crc": (record(good=4)[:16] + b"\0\0\0\0" + b"\0" * 492 + ZERO, {"slots": ["a"], "bc": "", "after": None}),
    "good_b": (record(good=4, last=1) + ZERO, {"slots": ["b"], "bc": "", "after": None}),
    "good_b_second_copy": (record(good=2, seq=4) + record(good=4, last=1, seq=5),
                           {"slots": ["b"], "bc": "", "after": None}),
    "trial_b": (record(good=2, trial=4, tries=1) + ZERO,
                {"slots": ["b", "a"], "bc": "pp_bc=fallback", "trial_bc": "pp_bc=trial panic=5",
                 "after": record(good=2, trial=4, tries=1) + record(good=2, trial=4, tries=0, seq=2)}),
    "trial_a_from_b": (record(good=4, seq=6) + record(good=4, trial=2, tries=1, last=1, seq=7),
                       {"slots": ["a", "b"], "bc": "pp_bc=fallback", "trial_bc": "pp_bc=trial panic=5",
                        "after": record(good=4, trial=2, tries=0, last=1, seq=8) +
                        record(good=4, trial=2, tries=1, last=1, seq=7)}),
    "tries_used": (ZERO + record(good=2, trial=4, tries=0), {"slots": ["a"], "bc": "pp_bc=fallback", "after": None}),
}

# The sandbox build: U-Boot proper from the pinned archive with the ppslot patch. Kept in work/ by the hash of what
# makes it (BUILD_KEY: the archive's pin, the patch, this script, the SDK image), so a later run only runs the cases.
BUILD = r"""
set -euo pipefail
cd /build
tar -xzf "/src/$UBOOT_FILE"
cd "$UBOOT_DIR"
patch -p1 --fuzz=0 --no-backup-if-mismatch < /patch/ppslot.patch >/dev/null
make sandbox_defconfig >/dev/null
scripts/config -d CONFIG_SDL -d CONFIG_CMD_UPL -d CONFIG_UNIT_TEST -d CONFIG_LTO -d CONFIG_EFI_LOADER \
  -d CONFIG_EFI_CAPSULE_AUTHENTICATE -e CONFIG_CMD_SYSBOOT -e CONFIG_CMD_SETEXPR -e CONFIG_LZ4 \
  -e CONFIG_LEGACY_IMAGE_FORMAT -e CONFIG_FS_EXT4 -e CONFIG_CMD_PPSLOT -e CONFIG_HUSH_PARSER
make olddefconfig >/dev/null
grep -qx CONFIG_CMD_PPSLOT=y .config
make NO_SDL=1 -j12 u-boot u-boot.dtb >/dev/null 2>/build/make.err || { tail -40 /build/make.err; exit 1; }
mkdir /cache/new.$$
cp u-boot u-boot.dtb /cache/new.$$/
mv /cache/new.$$ /cache/sandbox
"""

CASES_SCRIPT = r"""
set -euo pipefail
cd /cache/sandbox
for c in $CASES; do
  for b in h700 rk3326; do
    cp /work/disk.img /build/disk.img
    dd if=/work/rec-$c.bin of=/build/disk.img bs=512 seek=8 conv=notrunc status=none
    ./u-boot -d u-boot.dtb -c "host bind 0 /build/disk.img; load hostfs - 0x1000000 /work/env-$b.txt; \
      env import -t 0x1000000 \${filesize}; echo SIM_START; run pp_cmd; echo SIM_VARS pp_slot=\${pp_slot} \
      pp_bc=\${pp_bc}; echo SIM_END" > "/work/console-$c-$b.txt" 2>&1 || true
    dd if=/build/disk.img of="/work/after-$c-$b.bin" bs=512 skip=8 count=2 status=none
  done
done
"""


def docker_ok() -> bool:
    return shutil.which("docker") is not None and subprocess.run(
        ["docker", "info"], capture_output=True).returncode == 0


@unittest.skipUnless(docker_ok() and shutil.which("mke2fs") and shutil.which("mformat"),
                     "needs Docker, mke2fs and mformat")
class SlotBoot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-uboot-slots-")
        os.chmod(cls.tmp, 0o755)
        work = os.path.join(cls.tmp, "work")
        os.makedirs(work)
        os.chmod(work, 0o777)
        build_disk(work)
        for name, (sector, _want) in CASES.items():
            with open(os.path.join(work, f"rec-{name}.bin"), "wb") as fh:
                fh.write(sector)
        commands = {"h700": h700_bootcmd(), "rk3326": rk3326_pp_boot()}
        cls.commands = commands
        for name, cmd in commands.items():
            # The sandbox's disk is "host 0"; the distro boot (the H700's last step) is only named.
            sim = cmd.replace("mmc 0:", "host 0:").replace("ppslot select mmc 0", "ppslot select host 0")
            sim = sim.replace("run distro_bootcmd", "echo SIM_DISTRO")
            if "mmc" in sim:
                raise AssertionError(f"{name}: a device left in {sim!r}")
            with open(os.path.join(work, f"env-{name}.txt"), "w") as fh:
                fh.write("pp_cmd=" + sim + "\n")
        patch_dir = os.path.join(cls.tmp, "patch")
        os.makedirs(patch_dir)
        shutil.copy(os.path.join(ROOT, H700_PATCH), os.path.join(patch_dir, "ppslot.patch"))
        with open(os.path.join(ROOT, "packages/u-boot-sunxi/package.json")) as fh:
            recipe = json.load(fh)["source"]
        src_dir = os.environ.get("SRC_DIR", os.path.join(ROOT, "work", "src", "loader-h700"))
        subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "fetch.py"), "get", "--url", recipe["url"],
                        "--out", os.path.join(src_dir, recipe["saved_as"]), "--sha256", recipe["sha256"]],
                       check=True, capture_output=True)
        image = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "image", "glibc",
                                "loader"], check=True, capture_output=True, text=True).stdout.strip()
        with open(os.path.join(ROOT, H700_PATCH)) as fh:
            patch = fh.read()
        key = hashlib.sha256("\0".join([recipe["sha256"], patch, BUILD, image]).encode()).hexdigest()[:16]
        cache = os.path.join(ROOT, "work", "test-cache", "uboot-slots", key)
        os.makedirs(cache, exist_ok=True)
        steps = [] if os.path.exists(os.path.join(cache, "sandbox", "u-boot")) else [("build", BUILD)]
        for what, script in steps + [("cases", CASES_SCRIPT)]:
            name = f"pp-uboot-slots-{os.getpid()}-{what}"
            try:
                run = subprocess.run(
                    ["docker", "run", "--rm", "-i", "--name", name, "--pull=never", "--platform", "linux/arm64",
                     "--network", "none", "--tmpfs", "/build:rw,exec,size=3g", "-v", f"{src_dir}:/src:ro",
                     "-v", f"{patch_dir}:/patch:ro", "-v", f"{work}:/work", "-v", f"{cache}:/cache",
                     "-e", f"UBOOT_FILE={recipe['saved_as']}", "-e", f"UBOOT_DIR={recipe['unpacks_to']}",
                     "-e", "CASES=" + " ".join(CASES), "-e", "LC_ALL=C.UTF-8", "-e", "TZ=UTC", image, "bash", "-s"],
                    input=script, capture_output=True, text=True, timeout=900)
            finally:
                subprocess.run(["docker", "stop", "-t", "0", name], capture_output=True)
            if run.returncode:
                raise AssertionError(f"sandbox {what} failed: {run.stdout[-3000:]} {run.stderr[-3000:]}")
        cls.work = work

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def console(self, case: str, which: str) -> str:
        with open(os.path.join(self.work, f"console-{case}-{which}.txt"), errors="replace") as fh:
            text = re.sub(r"\x1b\[[0-9;]*m", "", fh.read())
        self.assertIn("SIM_START", text, text[-2000:])
        self.assertIn("SIM_END", text, text[-2000:])
        for bad in ("Unknown command", "syntax error", "Usage:"):
            self.assertNotIn(bad, text, f"{case} {which}: {text[-2000:]}")
        return text[text.index("SIM_START"):]

    def test_patches_are_one_and_the_packages(self):
        def read(rel):
            with open(os.path.join(ROOT, rel)) as fh:
                return fh.read()
        self.assertEqual(read(H700_PATCH), read(RK_PATCH))
        files = new_files(H700_PATCH)
        self.assertEqual(sorted(files), ["cmd/ppslot.c", "include/ppbc.h"])
        self.assertEqual(files["include/ppbc.h"], read("packages/ppbootctl/ppbc.h"))
        self.assertEqual(files["cmd/ppslot.c"], read("packages/ppbootctl/u-boot/ppslot.c"))

    def test_cases(self):
        for case, (_sector, want) in CASES.items():
            for which in ("h700", "rk3326"):
                with self.subTest(case=case, loader=which):
                    text = self.console(case, which)
                    files = re.findall(r"Retrieving file: (\S+)", text)
                    # Which system each step read its extlinux file and kernel from, in order; BOOT holds none.
                    slots = [line.split()[0] for line in re.findall(r"append: .*pp_sys=(\S+)", text)]
                    systems = []
                    for s in slots:
                        if not systems or systems[-1] != s:
                            systems.append(s)
                    self.assertEqual(systems, want["slots"], text)
                    self.assertTrue(files and files[0] == "/boot/extlinux/extlinux.conf", files)
                    # Last, BOOT's extlinux files (none on this disk), read after every system's.
                    self.assertEqual(files[-1], "/extlinux/" + ("fallback.conf" if which == "rk3326" else
                                                                 "extlinux.conf"), files)
                    appends = re.findall(r"append: (.*)", text)
                    if "trial_bc" in want:
                        self.assertIn(f"root=/dev/mmcblk0p{4 if want['slots'][0] == 'b' else 2} "
                                      f"{want['trial_bc']} pp_sys={want['slots'][0]}", appends)
                    final_slot = {"a": 2, "b": 4}[want["slots"][-1]]
                    words = f"root=/dev/mmcblk0p{final_slot} {want['bc']}".rstrip()
                    self.assertTrue(any(a.startswith(words + " pp_sys=") or a.startswith(words + "  pp_sys=")
                                        for a in appends), (words, appends))
                    m = re.search(r"SIM_VARS pp_slot=(\S*) pp_bc=(.*)", text)
                    self.assertEqual(m.group(1), str(final_slot))
                    self.assertEqual(m.group(2).strip(), want["bc"])
                    with open(os.path.join(self.work, f"after-{case}-{which}.bin"), "rb") as fh:
                        after = fh.read()
                    self.assertEqual(after, want["after"] if want["after"] else _sector, case)


if __name__ == "__main__":
    unittest.main()
