#!/usr/bin/env python3
"""A bring-up image for the TrimUI Brick (A133P): PaperPlane's root with the text menu, no frontend, no games. Run with
python3 -I. Never writes a card.

  python3 -I tools/build_bringup_a133p.py --loader FILE --kernel DIR --programs DIR --busybox FILE --out FILE
                                          [--compressed] [--root DIR --modules DIR --frontend NAME [--firmware DIR]]

For the first boots of a new chip, before image/boot/ has a module for it: the card layout, the root's staging, the file
systems and the device facts are the image builder's own (image/common.py, image/devicedata.py), but the inputs are
taken as given, not checked against pins or locks. So it is a test image, never a release: its build id starts with
"tb-", its text menu says DIAGNOSTIC IMAGE, and it has a root shell on the USB port (chips/a133p/bringup/overlay).

  --loader      u-boot-sunxi-with-spl.bin (tools/build_loader_a133p.sh)
  --kernel      a folder with Image, Image.lz4 and trimui-brick.dtb (tools/build_kernel.sh a133p b1)
  --programs    a folder with the static programs ppgrow, ppbootctl and fsck.fat
  --busybox     a static BusyBox with the image builder's applets (common.REQUIRED_APPLETS)
  --compressed  boot Image.lz4 (the loader b1); without it the uncompressed Image (either loader)
  --root        a folder merged over the root: a frontend (frontend/<name>/), its libraries, the network tools
  --modules     a folder with lib/modules/<release>/ (make modules_install), with modules.dep
  --frontend    start this frontend of --root instead of the text menu, which stays in the image as its fallback
  --firmware    a folder merged into /lib/firmware. With xr829/ and the modules, Wi-Fi is on, and Bluetooth when
                --root has its programs. The XR829's files have no licence to pass them on: an image with them is for the owner of the handheld they came from
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.dont_write_bytecode = True
from image import bluetooth  # noqa: E402
from image import common  # noqa: E402
from image import devicedata  # noqa: E402
from image import wireless  # noqa: E402

DEVICE = os.path.join(ROOT, "chips", "a133p", "bringup", "device.json")
OVERLAY = os.path.join(ROOT, "chips", "a133p", "bringup", "overlay")
LOADER_FIRST_SECTOR = 16
PROGRAMS = {"ppgrow": common.GAMES_TOOL, "ppbootctl": common.BOOT_CONTROL_TOOL, "fsck.fat": common.FAT_REPAIR_TOOL}
USB_HOOK = (("lib/paperplane/boot.sh", "after", "    reboot_test_early\n", "    \"$LIB/bringup-usb.sh\" &\n"),)
BOOT_README = ("PaperPlane for the TrimUI Brick: a bring-up image. It is not a release.\r\n\r\n"
               "If the screen works you see a text menu. Boot records are in PaperPlane/logs on GAMES, or in logs here.\r\n"
               "If the screen stays dark, connect USB-C to a Linux computer and open /dev/ttyACM0 at 115200 baud.\r\n")
MODPROBE_CONF = "options powervr exp_hw_support=1\n"  # the GE8300 is not on the driver's list of tested cores
GAMES_README = "TrimUI Brick: PaperPlane bring-up image. Boot records are in PaperPlane/logs.\r\n"


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


def check_loader(data):
    """The eGON header the boot ROM checks, and the room before p1."""
    if data[4:12] != b"eGON.BT0":
        raise common.BuildError("loader: no eGON.BT0 header")
    checksum, length = struct.unpack_from("<II", data, 12)
    if not length or length % 512 or length > len(data):
        raise common.BuildError(f"loader: bad SPL length {length}")
    words = list(struct.unpack_from(f"<{length // 4}I", data, 0))
    words[3] = 0x5F0A6C39
    if sum(words) & 0xFFFFFFFF != checksum:
        raise common.BuildError("loader: the SPL's checksum is wrong, the boot ROM would not start it")
    if LOADER_FIRST_SECTOR * common.SECTOR + len(data) > common.LAYOUT.p1_start * common.SECTOR:
        raise common.BuildError("loader: does not fit before BOOT")


def static_program(path):
    data = read(path)
    info = common.elf_deps.parse_elf(data)
    if info["machine"] != "AArch64" or info.get("interp") or info.get("needed"):
        raise common.BuildError(f"{path}: not a static AArch64 program")
    return data


def make_fat(path, files, dirs):
    """BOOT's FAT32 with the image builder's geometry. common.build_fat edits the root directory as Homebrew's mformat
    writes it; Linux distributions' mformat writes the label without a long name already."""
    layout = common.LAYOUT
    with open(path, "wb") as fh:
        fh.truncate(layout.p1_sectors * common.SECTOR)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1", LC_ALL="C", TZ="UTC")
    run = lambda *words: subprocess.run(words, check=True, env=env, stdin=subprocess.DEVNULL)  # noqa: E731
    run(common.find_tool("mformat"), "-i", path, "-T", str(layout.p1_sectors), "-h", "255", "-s", "63", "-H",
        str(layout.p1_start), "-c", str(common.FAT_SECTORS_PER_CLUSTER), "-F", "-v", common.FAT_LABEL, "::")
    for name in dirs:
        run(common.find_tool("mmd"), "-i", path, f"::{name}")
    for source, name in files:
        run(common.find_tool("mcopy"), "-i", path, source, f"::{name}")


def merge(source, target):
    """A folder's files and links over the stage; a file that is there already is refused."""
    for base, dirs, names in sorted(os.walk(source)):
        for name in sorted(names) + [d for d in dirs if os.path.islink(os.path.join(base, d))]:
            path = os.path.join(base, name)
            to = os.path.join(target, os.path.relpath(path, source))
            if os.path.lexists(to):
                raise common.BuildError(f"{os.path.relpath(to, target)} is on the root twice")
            os.makedirs(os.path.dirname(to), exist_ok=True)
            if os.path.islink(path):
                os.symlink(os.readlink(path), to)
            else:
                shutil.copyfile(path, to)
                os.chmod(to, 0o755 if os.access(path, os.X_OK) else 0o644)


def release_of(modules):
    names = os.listdir(os.path.join(modules, "lib", "modules"))
    if len(names) != 1:
        raise common.BuildError(f"{modules}: one kernel release under lib/modules, not {names}")
    return names[0]


def wifi_conf(record, modules):
    """/etc/ppwifi/device.conf for the modules' release, each module checked to be there."""
    release = release_of(modules)
    for m in record["modules"]:
        if not os.path.isfile(os.path.join(modules, "lib/modules", release, m["path"])):
            raise common.BuildError(f"no {m['path']} for Wi-Fi in {modules}")
    trees = {release: {"sets": {"wifi": {"order": [m["path"] for m in record["modules"]]}}}}
    return wireless.device_conf(record, trees, True, os.path.relpath(DEVICE, ROOT) + " wireless")


def bt_conf(record, wifi, modules):
    """/etc/ppbt/device.conf (image/bluetooth.py device_conf) for a chip without lines for ppbt and with a program that
    loads its firmware."""
    release = release_of(modules)
    folder = os.path.join("lib/modules", release)
    for m in record["modules"]:
        if not os.path.isfile(os.path.join(modules, folder, m["path"])):
            raise common.BuildError(f"no {m['path']} for Bluetooth in {modules}")
    names = [m["name"] for m in record["modules"]]
    lines = [f"# Written by tools/build_bringup_a133p.py from {os.path.relpath(DEVICE, ROOT)} bt_chip. ppbt sources it.",
             f"PPBT_CHIP={record['chip']}",
             f"PPBT_UART={record['uart']}",
             "# The Wi-Fi host powers the chip, Bluetooth too. ppbt binds it while Bluetooth is on.",
             f"PPBT_HOST={wifi['host']}",
             "PPBT_HOST_MATCH=v{}d{}".format(*wifi["sdio_id"].upper().split(":")),
             "# The program that loads the chip's firmware and makes hci0 (packages/ppxrbt).",
             f"PPBT_ATTACH={record['attach']}",
             f"PPBT_RADIO_MODULE={record['radio_module']}",
             "PPBT_RELEASE=",
             'read -r PPBT_RELEASE _ 2>/dev/null <"${PROC:-/proc}/sys/kernel/osrelease" || :',
             "case $PPBT_RELEASE in",
             f"    {release})",
             f"        PPBT_MODULES=\"{' '.join(names)}\"",
             "        PPBT_MODULE_FILES=\"" + " ".join(f"/{folder}/{m['path']}" for m in record["modules"]) + "\"",
             "        ;;",
             "    *)", "        PPBT_RELEASE=", "        PPBT_MODULES=", "        PPBT_MODULE_FILES=", "        ;;", "esac"]
    return "\n".join(lines + [f'PPBT_PARAMS_{n}=""' for n in names]) + "\n"


def build(args):
    with open(DEVICE) as fh:
        spec = json.load(fh)
    with open(os.path.join(ROOT, "chips", "h700", "chip.json")) as fh:
        defaults = json.load(fh)["device_defaults"]
    facts = devicedata.facts(spec["device"], devicedata.merge(defaults, spec["data"]))
    wifi = bool(args.firmware and args.modules and os.path.isdir(os.path.join(args.firmware, "xr829")))
    if wifi:  # derived from data.wireless, which this device has not yet (wifi_chip); without it the menu hides Wi-Fi
        facts["PP_CAP_WIFI"] = "1"
    bt = wifi and os.path.isfile(os.path.join(args.firmware, spec["bt_chip"]["firmware"])) and bool(args.root) and all(
        os.path.isfile(os.path.join(args.root, p)) for p in bluetooth.BT_PROGRAMS
        + (bluetooth.BT_AGENT_PATH, "usr/sbin/" + spec["bt_chip"]["attach"]))
    if bt:
        facts["PP_CAP_BLUETOOTH"] = "1"
    common.check_device_facts(facts, os.path.relpath(DEVICE, ROOT))

    loader, tree = read(args.loader), read(os.path.join(args.kernel, "trimui-brick.dtb"))
    check_loader(loader)
    kernel_name = "Image.lz4" if args.compressed else "Image"
    raw = read(os.path.join(args.kernel, "Image"))
    if raw[56:60] != b"ARM\x64" or b"pp_boot:" not in raw:
        raise common.BuildError("kernel: not an arm64 Image with PaperPlane's stamps")
    kernel = read(os.path.join(args.kernel, kernel_name))
    if args.compressed and kernel[:4] != b"\x04\x22\x4d\x18":
        raise common.BuildError("kernel: Image.lz4 is not an LZ4 frame")
    words = common.system_root_words([f"frontend={args.frontend}" if args.frontend and w == "frontend=diag" else w
                                      for w in spec["kernel_args"]])
    conf = (f"LABEL bringup\n  LINUX /boot/{kernel_name}\n  FDT /boot/trimui-brick.dtb\n  APPEND {' '.join(words)}\n").encode()

    busybox = static_program(args.busybox)
    missing = [a for a in common.REQUIRED_APPLETS if a not in common.read_applets(busybox)]
    if missing:
        raise common.BuildError(f"BusyBox lacks {', '.join(missing)}")

    h = hashlib.sha256()
    for blob in (loader, tree, kernel, conf, busybox, read(DEVICE)):
        h.update(hashlib.sha256(blob).digest())
    for base in (os.path.join(ROOT, "system"), OVERLAY):
        for rel, _mode in common.overlay_files(base):
            h.update(rel.encode() + bytes.fromhex(common.sha256_file(os.path.join(base, rel))))
    for base in filter(None, (args.root, args.modules, args.firmware)):
        for folder, dirs, names in os.walk(base):
            dirs.sort()
            for name in sorted(names):
                path = os.path.join(folder, name)
                h.update(os.path.relpath(path, base).encode())
                h.update(os.readlink(path).encode() if os.path.islink(path)
                         else bytes.fromhex(common.sha256_file(path)))
    build_id = "tb-" + h.hexdigest()[:8]

    work = tempfile.mkdtemp(prefix="bringup-", dir=os.path.dirname(os.path.abspath(args.out)))
    try:
        stage = os.path.join(work, "stage")
        extras = {"text_menu": True, "reboot_test": False}
        common.stage_rootfs(stage, os.path.join(ROOT, "system"), busybox, build_id, common.root_skip(extras))
        common.copy_overlay(stage, OVERLAY)
        os.chmod(os.path.join(stage, "lib/paperplane/bringup-usb.sh"), 0o755)
        common.add_hooks(stage, USB_HOOK, "the bring-up console")
        shutil.copyfile(args.busybox, os.path.join(stage, "bin/busybox-boot"))
        os.chmod(os.path.join(stage, "bin/busybox-boot"), 0o755)
        for name, rel in PROGRAMS.items():
            target = os.path.join(stage, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(static_program(os.path.join(args.programs, name)))
            os.chmod(target, 0o755)
        texts = {"etc/paperplane-device": "# Written by tools/build_bringup_a133p.py.\n"
                                          + "".join(f"{k}='{v}'\n" for k, v in facts.items()),
                 common.GAMES_LAYOUT_FILE: common.games_layout_text(),
                 "etc/paperplane-modules": "",
                 common.GAMES_SKEL_DIR + "/README.txt": GAMES_README}
        for rel, text in texts.items():
            target = os.path.join(stage, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", newline="") as fh:
                fh.write(text)
            os.chmod(target, 0o644)
        for source, rel in ((args.root, ""), (args.modules, ""), (args.firmware, "lib/firmware")):
            if source:
                merge(source, os.path.join(stage, rel))
        if args.modules:
            os.makedirs(os.path.join(stage, "etc/modprobe.d"), exist_ok=True)
            with open(os.path.join(stage, "etc/modprobe.d/paperplane.conf"), "w") as fh:
                fh.write(MODPROBE_CONF)
        if wifi:
            os.makedirs(os.path.join(stage, "etc/ppwifi"), exist_ok=True)
            with open(os.path.join(stage, "etc/ppwifi/device.conf"), "w") as fh:
                fh.write(wifi_conf(spec["wifi_chip"], args.modules))
            os.symlink(common.RESOLV_CONF_TARGET, os.path.join(stage, "etc/resolv.conf"))
        if bt:
            os.makedirs(os.path.join(stage, "etc/ppbt"), exist_ok=True)
            with open(os.path.join(stage, bluetooth.BT_DEVICE_CONF), "w") as fh:
                fh.write(bt_conf(spec["bt_chip"], spec["wifi_chip"], args.modules))
            link = os.path.join(stage, bluetooth.BT_STORE_LINK)
            os.makedirs(os.path.dirname(link), exist_ok=True)
            os.symlink(bluetooth.BT_STORE_TARGET, link)
        common.stage_system_boot(stage, {kernel_name: kernel, "trimui-brick.dtb": tree,
                                         "extlinux/extlinux.conf": conf})
        common.finish_stage(stage)

        p2 = os.path.join(work, "p2")
        empty = os.path.join(work, "mke2fs.conf")
        with open(empty, "w") as fh:  # as image/pipeline.py: no host-wide defaults
            fh.write("[fs_types]\n\text4 = {\n\t\tinode_size = 256\n\t}\n\tsmall = {\n\t\tblocksize = 4096\n\t}\n")
        common.build_ext4(p2, stage, empty, common.find_tool("mke2fs"), sectors=common.LAYOUT.p2_fs_sectors)
        readme = os.path.join(work, "README.txt")
        with open(readme, "w", newline="") as fh:
            fh.write(BOOT_README)
        p1 = os.path.join(work, "p1")
        make_fat(p1, [(readme, "README.txt")], ("extlinux",))
        with open(args.out, "wb") as image:
            image.truncate(common.LAYOUT.image_sectors * common.SECTOR)
            image.write(common.build_mbr(int(build_id[3:], 16)))
            image.seek(LOADER_FIRST_SECTOR * common.SECTOR)
            image.write(loader)
            common.copy_sparse(p1, image, common.LAYOUT.p1_start * common.SECTOR)
            common.copy_sparse(p2, image, common.LAYOUT.p2_start * common.SECTOR)
    finally:
        shutil.rmtree(work)
    print(f"{args.out}\n  build {build_id}, loader {hashlib.sha256(loader).hexdigest()[:12]}, {kernel_name} "
          f"{hashlib.sha256(kernel).hexdigest()[:12]}\n  sha256 {common.sha256_file(args.out)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    for name in ("loader", "kernel", "programs", "busybox", "out"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--compressed", action="store_true")
    for name in ("root", "modules", "firmware", "frontend"):
        parser.add_argument("--" + name)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9._-]+\.img", os.path.basename(args.out)):
        parser.error("--out must be a plain name ending in .img")
    if args.frontend and not (re.fullmatch(r"[a-z0-9_-]+", args.frontend) and args.root and os.access(
            os.path.join(args.root, "frontend", args.frontend, "start.sh"), os.X_OK)):
        parser.error("--frontend: no frontend/<name>/start.sh in --root")
    try:
        build(args)
    except common.BuildError as exc:
        sys.exit(f"build_bringup_a133p: {exc}")


if __name__ == "__main__":
    main()
