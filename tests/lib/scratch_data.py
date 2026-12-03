"""Test helper: a scratch copy of one device's data, changed, for the builders' refusals.

scratch_device(test, device, chip_changes, device_changes) copies schema/, chips/<chip>/chip.json and
devices/<device>/device.json (and the device folder's other files the builders read: none are needed for the data)
into a temporary folder under work/, applies the changes, and returns the scratch devices/<device> folder: the
builders read the data of a folder through image/common.py device_folder (its repository: two folders up), so a
family function given that folder reads the changed data. A change is {dotted path: value}; the value DELETE removes
the key. chip_changes apply to device_defaults; device_changes to device.json itself.
"""

import json
import os
import shutil
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DELETE = object()


def _apply(obj: dict, changes: dict) -> None:
    for dotted, value in (changes or {}).items():
        node = obj
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        if value is DELETE:
            node.pop(parts[-1], None)
        else:
            node[parts[-1]] = value


def scratch_device(test, device: str, chip_changes: dict = None, device_changes: dict = None) -> str:
    """The scratch devices/<device> folder (removed when the test ends)."""
    tmp = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, tmp, True)
    shutil.copytree(os.path.join(ROOT, "schema"), os.path.join(tmp, "schema"))
    with open(os.path.join(ROOT, "devices", device, "device.json")) as fh:
        record = json.load(fh)
    chip_rel = os.path.join("chips", record["chip"], "chip.json")
    with open(os.path.join(ROOT, chip_rel)) as fh:
        chip = json.load(fh)
    _apply(chip["device_defaults"], chip_changes)
    _apply(record, device_changes)
    os.makedirs(os.path.join(tmp, os.path.dirname(chip_rel)))
    with open(os.path.join(tmp, chip_rel), "w") as fh:
        json.dump(chip, fh, indent=1)
    folder = os.path.join(tmp, "devices", device)
    os.makedirs(folder)
    with open(os.path.join(folder, "device.json"), "w") as fh:
        json.dump(record, fh, indent=1)
    return folder


def data(device: str) -> dict:
    """The device's merged data, as the builders read it (image/devicedata.py)."""
    import sys
    sys.path.insert(0, ROOT)
    from image import devicedata
    return devicedata.load(ROOT, device)["data"]
