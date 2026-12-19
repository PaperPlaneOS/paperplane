"""PaperPlane's image build: one sequence for every device.

build(fam, args) runs the steps of a boot module of image/boot/ (fam: BOOT and the loader range) and of image/root.py
(the root, the build id and the manifest's root part, the same for every device). A step takes the build's names as
keyword arguments (its own, the rest in **_) and returns its names (locals()) for the steps after it. The partition
layout is data (fam.LAYOUT), never changed at run time. Boot module names are looked up on fam when used, never bound
here, so tests can patch the module.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import struct
import sys

from image import btaudio
from image import common
from image import release
from image import root
from image import testkit
from image import testlibrary

BuildError = common.BuildError
# The partition a card makes on its first boot (system/lib/paperplane/gamessetup.sh).
P3_LABEL = "GAMES"
# The boot control record (packages/ppbootctl/ppbc.h): two copies, sectors 8 and 9, below every loader, zero in the
# image ("slot 2, no trial").
BOOT_CONTROL_SECTORS = (8, 9)

# The repository: two folders above image/ (this file's place, not a boot module's REPO_ROOT, which tests
# point at a copy of the inputs).
CODE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The repository's Python files that build every device's image, beside the device's boot module: the entry point,
# this package's shared files (root.py, the root of every image; devicedata.py and schema.py: the device data and its
# schema check; testkit.py, the test kits; release.py, the version, card.txt and the update keys; licences.py, the
# Debian copyright files), and tools/elf_deps.py, tools/fetch.py and tools/pkg.py with tools/sdk.py and
# tools/locks.py (imported by common.py: the download cache, the build cache and the locks). A boot module imports only these, never another boot module, plus
# the files its own CODE_EXTRA names (the H700's tools/make_panel_h700.py: it reads each panel table's size).
# tests/test_build_code.py fails if building a device's image imports a repository file that is not in code_paths.
CODE = ("tools/build_image.py", "tools/elf_deps.py", "tools/fetch.py", "tools/locks.py", "tools/pkg.py",
        "tools/sdk.py", "image/__init__.py", "image/bluetooth.py", "image/boot/__init__.py", "image/btaudio.py",
        "image/common.py",
        "image/devicedata.py", "image/games.py", "image/licences.py", "image/netapps.py", "image/pipeline.py",
        "image/ports.py", "image/release.py", "image/root.py", "image/schema.py", "image/testkit.py",
        "image/testlibrary.py", "image/wireless.py")


def code_paths(fam) -> dict:
    """{repository path: file} of the code that builds fam's images: CODE, the boot module's CODE_EXTRA and the boot
    module itself."""
    found = {rel: os.path.join(CODE_ROOT, *rel.split("/")) for rel in CODE + tuple(getattr(fam, "CODE_EXTRA", ()))}
    own = os.path.abspath(fam.__file__)
    found[os.path.relpath(own, CODE_ROOT).replace(os.sep, "/")] = own
    return dict(sorted(found.items()))


def code_files(fam) -> dict:
    """{repository path: SHA-256} of code_paths(fam): the identity's "code" in the build id, and the manifest's
    inputs.code_sha256."""
    return {rel: common.sha256_file(path) for rel, path in code_paths(fam).items()}


def run_step(s: dict, step) -> None:
    """Runs a step (the boot module's or the root's) with the build's names and keeps the names it returns."""
    found = step(**s)
    found.pop("_", None)
    s.update(found)


def build(fam, args: dict) -> dict:
    """One image of the boot module fam, from args (its build()'s arguments by name). Returns the manifest."""
    s = dict(args)
    layout = s["layout"] = fam.LAYOUT
    layout.check(fam.LOADER_END_SECTOR)
    if fam.LOADER_FIRST_SECTOR <= BOOT_CONTROL_SECTORS[-1]:
        raise BuildError(f"the loader starts at sector {fam.LOADER_FIRST_SECTOR}, over the boot control record "
                         f"(sectors {BOOT_CONTROL_SECTORS})")

    # Inputs, all checked before anything is written to the output folder.
    s["repo_root"], s["pins_file"] = fam.REPO_ROOT, fam.MANIFEST
    s["pins"] = fam.load_pins()
    run_step(s, root.load_device)
    facts = s["device_facts"]
    if facts["family"] != fam.FAMILY:
        raise BuildError(f"{facts['source']}: family {facts['family']}, but this is the {fam.FAMILY} builder")
    # The build read the pins the device names (tools/build_image.py chooses them).
    if facts["pins"] != fam.MANIFEST:
        raise BuildError(f"{facts['source']}: pins {facts['pins']}, but this build read {fam.MANIFEST}")
    kit_dir = s.get("kit_dir")
    s["kit"] = testkit.load_kit(kit_dir, os.path.basename(s["pins"]["device"]["path"])) if kit_dir is not None else None
    run_step(s, root.load_frontend)
    s["warnings"] = []
    run_step(s, fam.load_boot)
    # The version, the release and keys files and BOOT's card.txt (the boot module named its loader: loader_name).
    run_step(s, release.load)
    run_step(s, root.load_inputs)
    frontend = s["frontend"]
    # The text menu and the reboot test only where the image or its test kit asks for them.
    s["root_extras"] = common.root_extras(frontend, s["kit"], facts["facts"], facts["source"])
    # A test kit's game library for GAMES (image/testlibrary.py), named only when asked for.
    library = testlibrary.wanted(s["kit"])
    if library:
        s["root_extras"][testlibrary.KIT_KEY] = library
    s["word"] = frontend["name"] if frontend else common.BASE_FRONTEND_WORD
    run_step(s, fam.kernel_words)

    # The build id, and the files it names.
    s["name"] = frontend["name"] if frontend else common.BASE_NAME
    s["prefix"] = frontend["build_prefix"] if frontend else common.BASE_BUILD_PREFIX
    s["code"] = code_files(fam)
    run_step(s, fam.identify)
    run_step(s, root.identify)
    out_dir, work_dir, build_id = s["out_dir"], s["work_dir"], s["build_id"]
    image_path = common.check_output_file(os.path.join(out_dir, s["image_name"]))
    sha_path = common.check_output_file(image_path + ".sha256")
    manifest_path = common.check_output_file(os.path.join(out_dir, s["manifest_name"]))
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(work_dir, exist_ok=True)

    # The root: BusyBox and system/, the overlays and the frontend, the boot module's own files, the rest of the root
    # and its checks, the boot module's checks of the root, then the fixed times.
    stage = s["stage"] = os.path.join(work_dir, "rootfs")
    common.stage_rootfs(stage, s["system"], s["busybox"], build_id, common.root_skip(s["root_extras"]))
    if s["root_extras"].get("soak_test"):
        s["root_extras"]["soak_hooks"] = common.add_soak_hooks(stage)
    if s["root_extras"].get("slot_test"):
        s["root_extras"]["slot_test_hooks"] = common.add_slot_test_hooks(stage)
    if s["root_extras"].get("sleep_test"):
        s["root_extras"]["sleep_test_hooks"] = common.add_sleep_test_hooks(stage)
    if s["root_extras"].get("bt_audio_test"):
        s["root_extras"]["bt_audio_test_hooks"] = btaudio.add_hooks(stage)
    if s["root_extras"].get(testlibrary.KIT_KEY):
        s["root_extras"]["test_library_report"] = testlibrary.stage(stage, s["root_extras"][testlibrary.KIT_KEY],
                                                                    s["applets"])
    run_step(s, root.stage_base)
    run_step(s, fam.root_files)
    run_step(s, root.stage_root)
    run_step(s, fam.check_root)
    common.finish_stage(stage)

    # Keeps mke2fs away from any host-wide defaults. Features come from -O alone.
    config_file = os.path.join(work_dir, "mke2fs.conf")
    with open(config_file, "w") as fh:
        fh.write("[fs_types]\n\text4 = {\n\t\tinode_size = 256\n\t}\n"
                 "\tsmall = {\n\t\tblocksize = 4096\n\t}\n")
    p2_path = os.path.join(work_dir, "p2-rootfs.ext4")
    mke2fs, mformat, mcopy = common.find_tool("mke2fs"), common.find_tool("mformat"), common.find_tool("mcopy")
    s.update(config_file=config_file, p2_path=p2_path, mke2fs=mke2fs, mformat=mformat, mcopy=mcopy)
    run_step(s, root.make_ext4)

    # BOOT.
    boot_stage = s["boot_stage"] = os.path.join(work_dir, "boot")
    if os.path.exists(boot_stage):
        shutil.rmtree(boot_stage)
    run_step(s, fam.boot_files)
    p1_path = os.path.join(work_dir, "p1-boot.fat")
    common.build_fat(p1_path, s["fat_files"], mformat, mcopy, sectors=layout.p1_sectors, start=layout.p1_start,
                     dirs=s["fat_dirs"])

    signature = struct.unpack("<I", bytes.fromhex(build_id[3:]))[0]
    mbr = common.build_mbr(signature, layout)

    partial = common.check_output_file(image_path + ".partial")
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BuildError("output is not a regular file")
        with os.fdopen(fd, "wb") as img:
            img.truncate(layout.image_sectors * common.SECTOR)
            img.seek(0)
            img.write(mbr)
            img.seek(fam.LOADER_FIRST_SECTOR * common.SECTOR)
            img.write(fam.loader_bytes(**s))
            for start, source in ((layout.p1_start, p1_path), (layout.p2_start, p2_path)):
                common.copy_sparse(source, img, start * common.SECTOR)
            img.flush()
            os.fsync(img.fileno())
        image_sha = common.sha256_file(partial)
        fam.check_written(image_sha=image_sha, **s)
    except BaseException:
        if os.path.exists(partial):
            os.unlink(partial)
        raise
    os.replace(partial, image_path)
    with open(sha_path, "w") as fh:
        fh.write(f"{image_sha}  {s['image_name']}\n")

    manifest = {
        "build_id": build_id,
        "image": s["image_name"],
        "image_sha256": image_sha,
        "image_bytes": os.path.getsize(image_path),
    }
    manifest.update(fam.manifest_part(**s))
    manifest["layout"] = layout_report(fam, layout)
    root_part = root.manifest_part(**s)
    both = sorted(set(manifest) & set(root_part))
    if both:
        raise BuildError(f"the boot module's manifest has the root's keys {both}")
    manifest.update(root_part)
    with open(manifest_path, "w") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")
    return manifest


def layout_report(fam, layout) -> dict:
    """The manifest's layout: the MBR, the loader range, the partitions (GAMES made on the first boot)."""
    return {
        "sector_size": common.SECTOR,
        "mbr": "fresh table, no boot code (common.MBR_MARKER at the start), disk signature from the build id; "
               "p1 not marked active",
        "partition_constants": {k: (hex(v) if k.endswith("TYPE") else v) for k, v in layout.fields().items()},
        "loader_sectors": [fam.LOADER_FIRST_SECTOR, fam.LOADER_END_SECTOR - 1],
        "p1": {"type": hex(layout.p1_type), "start": layout.p1_start, "sectors": layout.p1_sectors, "fs": "FAT32",
               "label": common.FAT_LABEL, "sectors_per_cluster": common.FAT_SECTORS_PER_CLUSTER},
        "p2": {"type": hex(layout.p2_type), "start": layout.p2_start, "sectors": layout.p2_sectors, "fs": "ext4",
               "fs_sectors": layout.p2_fs_sectors, "label": common.ROOT_LABEL,
               "features": common.EXT4_FEATURES, "block_size": common.EXT4_BLOCK_SIZE, "inodes": common.ROOT_INODES},
        "p4": {"in_image": False, "type": hex(layout.p4_type), "start": layout.p4_start, "sectors": layout.p4_sectors,
               "name": "SYSTEM-B", "made_by": "the image's MBR entry 4 only: no bytes in the image; never booted "
                                              "until an install writes it and the boot control record names it"},
        "p3": {"in_image": False, "start": layout.p3_start, "fs": "FAT32", "label": P3_LABEL,
               "made_by": "the first boot: system/lib/paperplane/gamessetup.sh with ppgrow, to the end of the card"},
        "image_sectors": layout.image_sectors,
        "boot_control_sectors": list(BOOT_CONTROL_SECTORS),
    }


def summary(fam, manifest: dict, out_dir: str, print=print) -> None:
    """The build's summary lines (tools/build_image.py prints them; tools/make_image.sh reads "Image:"): the image's,
    the boot module's (fam.summary_lines), the root's, then the warnings."""
    print(f"Build id: {manifest['build_id']}")
    print(f"Image:    {os.path.join(out_dir, manifest['image'])}")
    print(f"SHA-256:  {manifest['image_sha256']}")
    print(f"Bytes:    {manifest['image_bytes']}")
    for line in fam.summary_lines(manifest) + root.summary_lines(manifest):
        print(line)
    for line in manifest["warnings"]:
        print(f"WARNING:  {line}", file=sys.stderr)
