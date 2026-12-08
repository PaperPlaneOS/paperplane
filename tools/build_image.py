#!/usr/bin/env python3
"""Build a PaperPlane SD card image for one device.

Run with: python3 -I tools/build_image.py --device NAME [--frontend DIR] [--test KIT [--dev-version N] [--update-url URL]]
          [--out DIR] [--work-dir DIR]

NAME is a folder of devices/. Its device.json names the chip, whose chip.json names the boot module (image/boot/), and
the device's own pins (a file of manifest/; a device without them is refused). Every input comes from the device's
data, pins and default.json, never from the command line. A plain image takes manifest/release.json's version and
update URL; a test image the development version 0000.00.N (--dev-version N, default 1) and release.json's update URL
or --update-url's (image/release.py). tools/make_image.sh runs it. Exit codes: 0 built, 2 refused (and argument
errors).
"""

import argparse
import importlib
import json
import os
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


def run(device: str, out_dir: str = None, work_dir: str = None, frontend_dir: str = None, kit_dir: str = None,
        dev_version: int = None, update_url: str = None) -> int:
    """Builds the device's image (the boot module's cli_build with the device's own pins, select) and prints the
    build's summary (pipeline.summary); the exit code. A device without its own pins is refused here."""
    try:
        module = select(device)
        root = os.path.dirname(DEVICES_DIR)
        out_dir = out_dir or os.path.join(root, module.default_out(device))
        work_dir = work_dir or os.path.join(root, module.DEFAULT_WORK)
        manifest = module.cli_build(out_dir, work_dir, frontend_dir, kit_dir, dev_version, update_url)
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
                        help="a test image's development version 0000.00.N (1-999; default 1)")
    parser.add_argument("--update-url", default=None, metavar="URL",
                        help="a test image's update base URL, http(s)://host[:port][/path] (default: "
                             "manifest/release.json's)")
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
    return run(args.device, args.out, args.work_dir, args.frontend, args.test, args.dev_version, args.update_url)


if __name__ == "__main__":
    sys.exit(main())
