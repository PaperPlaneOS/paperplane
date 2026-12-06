#!/usr/bin/env python3
"""The build id covers the code that builds the image.

Run with: python3 -I tests/unit/test_build_code.py

Each device's image is built in a fresh python3 -I through tools/build_image.py; the test fails if the build imported
a repository Python file that image/pipeline.py code_paths leaves out, if code_paths names one it did not import, or
if the build did not finish. Also: those files import only the standard library at run time, no family module
imports another's, and tools/build_image.py accepts a device only with its own pins.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, TOOLS)
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
# image/common.py FAMILIES: each family's boot module (image/boot/).
FAMILIES = {"rk3326-extlinux": "image/boot/rockchip.py", "h700-extlinux": "image/boot/extlinux.py"}

# In the build's own process: build, then name the repository's Python files it imported and what the id covers.
PROBE = """
import json, os, sys
sys.dont_write_bytecode = True
root, device = sys.argv[1], sys.argv[2]
sys.path.insert(0, os.path.join(root, "tools"))
import build_image
rc = build_image.main(["--device", device] + sys.argv[3:])
from image import pipeline
fam = build_image.family(device)
files = {os.path.abspath(m.__file__) for m in list(sys.modules.values()) if getattr(m, "__file__", None)}
imported = sorted(os.path.relpath(f, root).replace(os.sep, "/") for f in files if f.startswith(root + os.sep))
print("PROBE " + json.dumps({"rc": rc, "imported": imported, "covered": list(pipeline.code_paths(fam))}))
"""


def builds(tmp: str) -> dict:
    """Each device's build arguments: its plain image, as tools/make_image.sh or the docs build it."""
    return {
        "a10mini-v4": ["--out", os.path.join(tmp, "v4", "out"), "--work-dir", os.path.join(tmp, "v4", "work")],
        "r36s": ["--out", os.path.join(tmp, "r36s", "out"), "--work-dir", os.path.join(tmp, "r36s", "work")],
        "rg-sp": ["--out", os.path.join(tmp, "rg-sp", "out"), "--work-dir", os.path.join(tmp, "rg-sp", "work")],
    }


def function_imports(path: str) -> list:
    """(line, module) for every import inside a function of the file."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    found = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Import):
                    found += [(node.lineno, a.name) for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    found.append((node.lineno, "." * node.level + (node.module or "")))
    return found


class BuildCode(unittest.TestCase):
    def test_the_build_id_covers_every_repository_file_the_build_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            for device, args in builds(tmp).items():
                with self.subTest(device=device):
                    result = subprocess.run([sys.executable, "-I", "-c", PROBE, ROOT, device] + args,
                                            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=tmp)
                    probe = [line for line in result.stdout.splitlines() if line.startswith("PROBE ")]
                    self.assertEqual(len(probe), 1, result.stderr[-2000:])
                    probe = json.loads(probe[0][len("PROBE "):])
                    self.assertEqual(probe["rc"], 0, f"the build did not finish: {result.stderr[-2000:]}")
                    imported, covered = set(probe["imported"]), set(probe["covered"])
                    self.assertEqual(sorted(imported - covered), [],
                                     "the build imported these repository files, and its build id does not cover "
                                     "them: add them to image/pipeline.py CODE")
                    self.assertEqual(sorted(covered - imported), [], "the build id covers files the build "
                                     "did not import")
                    for rel in sorted(covered):
                        bad = [f"{rel}:{line} {name}" for line, name in function_imports(os.path.join(ROOT, rel))
                               if name.split(".")[0] not in sys.stdlib_module_names]
                        self.assertEqual(bad, [], "a function imports something outside the standard library")
                    families = sorted(r for r in imported if r in FAMILIES.values())
                    self.assertEqual(len(families), 1, f"a build of {device} imported the boot modules {families}")

    def test_no_family_module_imports_another(self):
        for name, rel in FAMILIES.items():
            with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=rel)
            named = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    named |= {a.name for a in node.names}
                elif isinstance(node, ast.ImportFrom):
                    named |= {f"{node.module}.{a.name}" for a in node.names} | {node.module or ""}
            others = sorted(n for n in named for other, other_rel in FAMILIES.items() if other != name
                            and os.path.basename(other_rel)[:-3] in n.split("."))
            with self.subTest(module=rel):
                self.assertEqual(others, [], f"{rel} imports another family's module")

    def test_a_family_builds_any_device_with_its_own_pins(self):
        # A scratch devices/ folder and a scratch repository root for the family's pins (a copy of the real device's
        # pins naming the scratch device), in a fresh python3 -I. Accepted: the pins load and --help runs (no build of
        # a fake device). Refused: no pins, another device's pins, a missing file, a name outside manifest/.
        probe = ("import os, sys\nsys.dont_write_bytecode = True\nsys.path.insert(0, os.path.join(sys.argv[1], 'tools'))\n"
                 "import build_image\nbuild_image.DEVICES_DIR = os.path.join(sys.argv[2], 'devices')\n"
                 "from image.boot import rockchip, extlinux\n"
                 "extlinux.REPO_ROOT = rockchip.REPO_ROOT = sys.argv[2]\n"
                 "try:\n    m = build_image.select(sys.argv[3])\nexcept build_image.common.BuildError:\n    pass\n"
                 "else:\n    print('PINS', m.FAMILY, m.MANIFEST, m.load_pins()['device']['path'])\n"
                 "sys.exit(build_image.main(['--device', sys.argv[3], '--help']))\n")
        # The H700 family's pins are a device part and the chip part it names.
        real = {"h700-extlinux": "rg-sp-image-inputs.json", "rk3326-extlinux": "a10mini-v4-image-inputs.json"}
        # device.json names the chip, whose chip.json names the family.
        chips = {"h700-extlinux": "h700", "rk3326-extlinux": "rk3326"}
        cases = {  # device: (device.json, refusal or None)
            "other-h700": ({"chip": "h700", "pins": "manifest/other-h700.json"}, None),
            "other-rk3326": ({"chip": "rk3326", "pins": "manifest/other-rk3326.json"}, None),
            "no-pins": ({"chip": "h700"},
                        'devices/no-pins/device.json: no pins: name the device\'s own pins file as "pins": '
                        '"manifest/<name>.json"'),
            "borrowed-pins": ({"chip": "rk3326", "pins": "manifest/a10mini-v4-image-inputs.json"},
                              "manifest/a10mini-v4-image-inputs.json pins devices/a10mini-v4, not devices/borrowed-pins: "
                              "a device needs its own pins"),
            "missing-pins": ({"chip": "h700", "pins": "manifest/missing-pins.json"},
                             "devices/missing-pins/device.json: pins manifest/missing-pins.json: no such file"),
            "outside-pins": ({"chip": "h700", "pins": "devices/outside-pins/pins.json"},
                             "devices/outside-pins/device.json: pins 'devices/outside-pins/pins.json' is not a file of "
                             "manifest/ named <letters, digits, ->.json"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            pins_files = [f"manifest/{n}" for n in real.values()] + ["chips/h700/chip.json", "chips/rk3326/chip.json"]
            for rel in pins_files + [locks.lock_path(r) for r in pins_files] + ["schema/chip.schema.json",
                                                                               "schema/device.schema.json"]:
                os.makedirs(os.path.dirname(os.path.join(tmp, rel)), exist_ok=True)
                with open(os.path.join(ROOT, rel)) as src, open(os.path.join(tmp, rel), "w") as dst:
                    dst.write(src.read())
            for device, (record, _) in cases.items():
                os.makedirs(os.path.join(tmp, "devices", device))
                with open(os.path.join(tmp, "devices", device, "device.json"), "w") as fh:
                    json.dump(record, fh)
                if device.startswith("other-"):
                    pins = locks.read(ROOT, "manifest/" + real[{v: k for k, v in chips.items()}[record["chip"]]])
                    pins["device"]["path"] = f"devices/{device}"
                    with open(os.path.join(tmp, record["pins"]), "w") as fh:
                        json.dump(pins, fh)
            for device, (record, refusal) in cases.items():
                with self.subTest(device=device):
                    result = subprocess.run([sys.executable, "-I", "-c", probe, ROOT, tmp, device],
                                            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=tmp)
                    if refusal is None:
                        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
                        lines = result.stdout.splitlines()
                        family = {v: k for k, v in chips.items()}[record["chip"]]
                        self.assertEqual(lines[0], f"PINS {family} {record['pins']} devices/{device}")
                        self.assertTrue(lines[1].startswith("usage: "), result.stdout[:500])
                        self.assertEqual(result.stderr, "")
                    else:
                        self.assertEqual(result.returncode, 2, result.stdout[-500:])
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(result.stderr, f"Build refused: {refusal}\n")

if __name__ == "__main__":
    unittest.main()
