#!/usr/bin/env python3
"""A device's facts, as its image's /etc/paperplane-device gives them.

Run with: python3 -I tools/device_facts.py DEVICE [DEVICE ...]

Prints one JSON object, {"format": 1, "devices": {DEVICE: {"chip", "name", "facts": {PP_KEY: value}}}}, checked as
the image builder checks them. The custom menu's scripts/gen_device_facts.py reads it, so the menu's built-in facts
cannot drift from the data. Exit 2 with the reason when a device's data or facts are refused.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repository: image/
sys.dont_write_bytecode = True
from image import common, devicedata  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main(argv=None) -> int:
    names = sys.argv[1:] if argv is None else argv
    if not names or any(n.startswith("-") for n in names):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    out = {}
    for name in names:
        try:
            data = common.device_data(ROOT, name)
            common.check_device_facts(data["facts"], data["where"])
        except common.BuildError as exc:
            print(f"device facts refused: {exc}", file=sys.stderr)
            return 2
        out[name] = {"chip": data["chip"], "name": data["data"]["name"], "facts": data["facts"]}
    json.dump({"format": 1, "devices": out}, sys.stdout, indent=1, sort_keys=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
