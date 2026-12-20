#!/usr/bin/env python3
"""Build a PaperPlane SD card image for one device.

Run with: python3 -I tools/build_image.py --device NAME [--frontend DIR] [--test KIT [--dev-version N] [--update-url URL]]
          [--candidate] [--out DIR] [--work-dir DIR]

NAME is a folder of devices/. Its device.json names the chip, whose chip.json names the boot module (image/boot/), and
the device's own pins (a file of manifest/; a device without them is refused). Every input comes from the device's
data, pins and default.json, never from the command line. A plain image takes manifest/release.json's version and
update URLs; a test image the development version 0.0.N (--dev-version N, default 1) and release.json's update URLs
or the ones under --update-url, a test server's address (image/release.py). A device with no default yet has a plain
image only with --candidate, on its candidate pair (H700). tools/make_image.sh runs it. Exit codes: 0 built, 2 refused
(and argument errors).

A --frontend folder inside a git checkout that has the frontend entry point (scripts/frontend.sh) is checked first with
that checkout's `frontend.sh verify FOLDER`: a folder that is not current is refused, with the check's lines, before any
image work. A folder outside any checkout is taken as it is (docs/frontends.md). The manifest's built_from names
the commits the build came from: this checkout's and the frontend checkout's (recorded beside the image, not in it).
"""

import argparse
import importlib
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repository: image/
sys.dont_write_bytecode = True
from image import common  # noqa: E402
from image import pipeline  # noqa: E402

DEVICES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "devices")


def devices() -> list:
    """The devices: the folders of devices/ that hold a device.json."""
    return sorted(name for name in os.listdir(DEVICES_DIR)
                  if os.path.isfile(os.path.join(DEVICES_DIR, name, common.DEVICE_FACTS_NAME)))


def device_record(device: str) -> tuple:
    """(devices/<device>/device.json as read, its repository path); refuses an unknown device and a file that is
    not JSON. The builder checks device.json in full (its pin, every key) when it builds."""
    known = devices()
    if device not in known:
        raise common.BuildError(f"unknown device {device!r}: known devices are {', '.join(known)}")
    where = f"devices/{device}/{common.DEVICE_FACTS_NAME}"
    with open(os.path.join(DEVICES_DIR, device, common.DEVICE_FACTS_NAME), "rb") as fh:
        try:
            record = json.load(fh)
        except ValueError as exc:
            raise common.BuildError(f"{where}: not JSON ({exc})")
    return record, where


def family(device: str):
    """The boot module that builds the device's image: the one of image/boot/ the chip its devices/<device>/device.json
    names names (chips/<chip>/chip.json family; common.FAMILIES)."""
    record, where = device_record(device)
    chip = record.get("chip") if isinstance(record, dict) else None
    if not isinstance(chip, str) or not common.devicedata.DEVICE_NAME.fullmatch(chip):
        raise common.BuildError(f"{where}: chip {chip!r} is not a folder of chips/")
    try:
        name = common.devicedata.load_chip(os.path.dirname(DEVICES_DIR), chip).get("family")
    except common.devicedata.DeviceDataError as exc:
        raise common.BuildError(str(exc))
    if name not in common.FAMILIES:
        raise common.BuildError(f"chips/{chip}/chip.json: family {name!r} is not a known family: "
                                f"{', '.join(common.FAMILIES)}")
    return importlib.import_module("image.boot." + common.FAMILIES[name])


def select(device: str):
    """The device's boot module, set to build the device: its MANIFEST is the pins file the device's device.json
    names, and those pins name the device's folder. A device that names no pins is
    refused, and so are pins of another device: a family never builds one device with another's pins."""
    module = family(device)
    record, where = device_record(device)
    module.MANIFEST = common.device_pins_file(record, where)
    if not os.path.isfile(os.path.join(module.REPO_ROOT, module.MANIFEST)):
        raise common.BuildError(f"{where}: pins {module.MANIFEST}: no such file")
    pinned = module.load_pins()["device"]["path"]
    if pinned != f"devices/{device}":
        raise common.BuildError(f"{module.MANIFEST} pins {pinned}, not devices/{device}: a device needs its own pins")
    return module


# The frontend's entry point in its checkout (docs/frontends.md, "The entry point").
FRONTEND_ENTRY = os.path.join("scripts", "frontend.sh")


def git(repo: str, *args) -> str:
    """A git command's output in repo, stripped; None when it fails (no git, not a checkout)."""
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except OSError:
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def frontend_folder(frontend_dir: str) -> str:
    """The folder that holds frontend.json: frontend_dir, or its frontend/ (common.load_frontend's rule)."""
    folder = os.path.abspath(frontend_dir)
    if not os.path.exists(os.path.join(folder, "frontend.json")) and \
            os.path.exists(os.path.join(folder, "frontend", "frontend.json")):
        folder = os.path.join(folder, "frontend")
    return folder


def frontend_checkout(frontend_dir: str) -> str:
    """The checkout that packed the frontend folder: the git top-level above it when that has FRONTEND_ENTRY; None
    for a folder outside such a checkout."""
    top = git(frontend_folder(frontend_dir), "rev-parse", "--show-toplevel")
    return top if top and os.path.isfile(os.path.join(top, FRONTEND_ENTRY)) else None


def check_frontend(frontend_dir: str, root: str) -> None:
    """Refuses a frontend folder its checkout does not call current: `frontend.sh verify FOLDER` there (with
    PAPERPLANE_BASE this checkout, as tools/make_image.sh runs it), its lines in the refusal."""
    top = frontend_checkout(frontend_dir)
    if top is None:
        return
    folder = frontend_folder(frontend_dir)
    env = dict(os.environ, PAPERPLANE_BASE=root)
    r = subprocess.run(["sh", FRONTEND_ENTRY, "verify", folder], cwd=top, env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        lines = [line for line in (r.stderr + r.stdout).splitlines() if line.strip()]
        raise common.BuildError(f"the frontend in {folder} is not current ({top}: sh {FRONTEND_ENTRY} verify):\n  "
                                + "\n  ".join(lines or [f"exit {r.returncode}"]))


def commit_of(repo: str) -> dict:
    """{commit, branch, clean} of a checkout (clean: no change to a tracked file); None outside git."""
    commit = git(repo, "rev-parse", "HEAD")
    if commit is None:
        return None
    status = git(repo, "status", "--porcelain", "--untracked-files=no")
    return {"commit": commit, "branch": git(repo, "symbolic-ref", "--quiet", "--short", "HEAD"),
            "clean": status == ""}


def built_from(root: str, frontend_dir: str = None) -> dict:
    """The manifest's built_from: this checkout's commit and the frontend checkout's (None without one)."""
    top = frontend_checkout(frontend_dir) if frontend_dir else None
    return {"paperplane": commit_of(root), "frontend": commit_of(top) if top else None}


def run(device: str, out_dir: str = None, work_dir: str = None, frontend_dir: str = None, kit_dir: str = None,
        dev_version: int = None, update_url: str = None, candidate: bool = False) -> int:
    """Builds the device's image (the boot module's cli_build with the device's own pins, select) and prints the
    build's summary (pipeline.summary); the exit code. A device without its own pins is refused here, and a frontend
    folder its checkout does not call current (check_frontend) before any image work."""
    try:
        module = select(device)
        root = os.path.dirname(DEVICES_DIR)
        if frontend_dir:
            check_frontend(frontend_dir, root)
        out_dir = out_dir or os.path.join(root, module.default_out(device))
        work_dir = work_dir or os.path.join(root, module.DEFAULT_WORK)
        manifest = module.cli_build(out_dir, work_dir, frontend_dir, kit_dir, dev_version, update_url,
                                    built_from=built_from(root, frontend_dir), candidate=candidate)
    except common.BuildError as exc:
        print(f"Build refused: {exc}", file=sys.stderr)
        return 2
    pipeline.summary(module, manifest, out_dir)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    parser.add_argument("--device", required=True, help="a folder of devices/")
    parser.add_argument("--frontend", default=None, metavar="DIR",
                        help="a frontend folder; without one, the text menu")
    parser.add_argument("--test", default=None, metavar="KIT", help="a test kit folder (tests/kits/<name>)")
    parser.add_argument("--dev-version", default=None, type=int, metavar="N",
                        help="a test image's development version 0.0.N (1-999; default 1)")
    parser.add_argument("--update-url", default=None, metavar="URL",
                        help="a test image's update server, http(s)://host[:port][/path]: the Stable index "
                             "URL/paperplane.index, the Beta index URL/beta.index, the files under URL/ (default: "
                             "manifest/release.json's URLs)")
    parser.add_argument("--candidate", action="store_true",
                        help="the plain image of a device with no default yet, on its candidate pair")
    parser.add_argument("--out", default=None, metavar="DIR", help="where the image, its .sha256 and manifest go")
    parser.add_argument("--work-dir", default=None, metavar="DIR", help="intermediate files")
    argv = sys.argv[1:] if argv is None else argv
    # The device first: a device without its own pins is refused before anything else (even --help).
    first = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    first.add_argument("--device")
    device = first.parse_known_args(argv)[0].device
    if device is not None:
        try:
            select(device)
        except common.BuildError as exc:
            print(f"Build refused: {exc}", file=sys.stderr)
            return 2
    args = parser.parse_args(argv)
    return run(args.device, args.out, args.work_dir, args.frontend, args.test, args.dev_version, args.update_url,
               args.candidate)


if __name__ == "__main__":
    sys.exit(main())
