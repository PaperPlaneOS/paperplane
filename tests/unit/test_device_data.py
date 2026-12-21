#!/usr/bin/env python3
"""The chip and device data model: schema/, chips/<chip>/chip.json device_defaults, devices/<name>/device.json and
image/devicedata.py.

Run with: python3 -I tests/unit/test_device_data.py

Every file passes its schema; a device's file holds only what differs from its chip; the merged facts are
image/common.py's list, with the derived ones right; the validator's keywords; tools/device_facts.py prints the same
facts. Host only, standard library only.
"""

import copy
import json
import os
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from image import common, devicedata, schema  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import scratch_data  # noqa: E402

DEVICES = {"a10mini-v4": "rk3326", "r36s": "rk3326", "r36s-universal": "rk3326", "r36h-promax": "rk3326",
           "rg-sp": "h700", "rg34xx": "h700", "rg40xxh": "h700", "rg35xx-plus": "h700", "rg35xx-sp": "h700",
           "rg40xxv": "h700", "rgcubexx": "h700", "rg35xx-h": "h700", "rg35xx-pro": "h700", "rg34xx-sp": "h700",
           "rg28xx": "h700"}
SCHEMAS = schema.Schemas(os.path.join(ROOT, "schema"))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return json.load(fh)


def leaves(obj, path=""):
    """{dotted path: value} of every non-object value."""
    if isinstance(obj, dict) and obj:
        out = {}
        for k, v in obj.items():
            out.update(leaves(v, f"{path}.{k}" if path else k))
        return out
    return {path: obj}


class Files(unittest.TestCase):
    def test_every_device_folder_names_a_known_chip(self):
        found = sorted(n for n in os.listdir(os.path.join(ROOT, "devices"))
                       if os.path.isfile(os.path.join(ROOT, "devices", n, "device.json")))
        self.assertEqual(found, sorted(DEVICES))
        for device, chip in DEVICES.items():
            self.assertEqual(read("devices", device, "device.json")["chip"], chip)

    def test_chip_files_pass_their_schema(self):
        for chip in sorted(set(DEVICES.values())):
            with self.subTest(chip=chip):
                self.assertEqual(schema.check(read("chips", chip, "chip.json"), SCHEMAS, "chip.schema.json"), [])

    def test_merged_views_pass_and_are_complete(self):
        for device in DEVICES:
            with self.subTest(device=device):
                data = devicedata.load(ROOT, device)
                self.assertEqual(data["family"], read("chips", DEVICES[device], "chip.json")["family"])
                self.assertIn(data["family"], common.FAMILIES)
                self.assertEqual(data["data"]["name"], read("devices", device, "device.json")["name"])


class Differences(unittest.TestCase):
    """device.json holds only the differences."""

    def test_a_device_file_repeats_no_chip_value(self):
        for device, chip in DEVICES.items():
            defaults = leaves(read("chips", chip, "chip.json")["device_defaults"])
            own = leaves({k: v for k, v in read("devices", device, "device.json").items()
                          if k not in ("format", "chip", "name", "pins")})
            with self.subTest(device=device):
                self.assertEqual(sorted(k for k, v in own.items() if k in defaults and defaults[k] == v), [])

    def test_the_devices_of_a_chip_differ_only_in_these_values(self):
        """One chip's devices stay in sync; per device only what the hardware differs in."""
        want = {
            "rk3326": {"name", "title", "display.backlight_fallback", "display.rotation_degrees", "display.width_px",
                       "display.height_px", "capabilities.sticks", "boot.kernel_args", "wireless.chip",
                       "wireless.usb_id", "wireless.firmware_files", "boot_files"},
            # The H700 stick models' gamepad is another input device (the joypad driver: its name, its identity, L3, R3
            # and the four axes). The RG CubeXX's screen is square (720x720). The RG28XX has no Wi-Fi or Bluetooth:
            # no wireless section and no Wi-Fi host.
            "h700": {"name", "title", "display.panels", "display.width_px", "display.height_px",
                     "capabilities.lid", "wireless", "wifi.sdio_host_node",
                     "capabilities.sticks", "capabilities.rumble", "input.joypad", "input.gamepad.vendor",
                     "input.gamepad.product", "input.gamepad.buttons.leftstick", "input.gamepad.buttons.rightstick",
                     "input.gamepad.axes.leftx", "input.gamepad.axes.lefty", "input.gamepad.axes.rightx",
                     "input.gamepad.axes.righty"},
        }
        for chip in want:
            data = [devicedata.load(ROOT, d)["data"] for d in DEVICES if DEVICES[d] == chip]
            differ = set()
            for a in data:
                for b in data:
                    la, lb = leaves(a), leaves(b)
                    differ |= {k for k in set(la) | set(lb) if la.get(k) != lb.get(k)}
            # boot_files: a whole per-device section; on the H700 so is wireless (there or not at all).
            differ = {("boot_files" if k.startswith("boot_files.")
                       else "wireless" if chip == "h700" and k.startswith("wireless.")
                       else "display.panels" if k.startswith("display.panels") else k) for k in differ}
            with self.subTest(chip=chip):
                self.assertEqual(differ, want[chip])

    def test_the_rg34xx_record_regulators_are_chip_wide(self):
        """The RG34XX's three regulators for every H700 device (the RG SP's tree has the same names)."""
        self.assertEqual(read("chips", "h700", "chip.json")["device_defaults"]["record"]["regulators"],
                         ["vdd-dram", "vdd-gpu-sys", "vdd-cpu"])
        for device in [d for d, chip in DEVICES.items() if chip == "h700"]:
            self.assertNotIn("record", read("devices", device, "device.json"))


class Facts(unittest.TestCase):
    def test_the_fixed_list_in_order(self):
        self.assertEqual([k for k, _s in devicedata.FACT_SOURCES], list(common.DEVICE_FACT_KEYS))
        for device in DEVICES:
            facts = devicedata.load(ROOT, device)["facts"]
            self.assertEqual(list(facts), list(common.DEVICE_FACT_KEYS), device)

    def test_the_derived_facts(self):
        for device in DEVICES:
            data = devicedata.load(ROOT, device)
            d, f = data["data"], data["facts"]
            with self.subTest(device=device):
                self.assertEqual(f["PP_DEVICE"], device)
                self.assertEqual(f["PP_TITLE"], d["title"])
                self.assertEqual(f["PP_DEVICE_NAME"], d["name"])
                self.assertEqual(f["PP_CAP_SEQUENCE"], "1" if "sequence" in d else "0")
                self.assertEqual(f["PP_CAP_WIFI"], "1" if "wireless" in d else "0")
                self.assertEqual(f["PP_CAP_WIFI_HOST"], "1" if d["wifi"].get("sdio_host_node") else "0")
        # The analog sticks, for the menu (none given: the joypad's own report decides there).
        self.assertEqual({d: devicedata.load(ROOT, d)["facts"]["PP_CAP_STICKS"] for d in DEVICES},
                         {"a10mini-v4": "0", "r36s": "2", "r36s-universal": "2", "r36h-promax": "2", "rg-sp": "0",
                          "rg34xx": "", "rg40xxh": "2", "rg35xx-plus": "0", "rg35xx-sp": "0", "rg40xxv": "1",
                          "rgcubexx": "2", "rg35xx-h": "2", "rg35xx-pro": "2", "rg34xx-sp": "2", "rg28xx": "0"})
        one = copy.deepcopy(devicedata.load(ROOT, "rg40xxh")["data"])
        one["capabilities"]["sticks"] = 1
        self.assertEqual(devicedata.facts("rgone", one)["PP_CAP_STICKS"], "1")
        # The RG SP's record values are its own, not copies of the V4's. The text menu's titles: the device's name
        # without a brand.
        rg = devicedata.load(ROOT, "rg-sp")["facts"]
        self.assertEqual((rg["PP_TITLE"], rg["PP_RECORD_DEVFREQ"], rg["PP_RECORD_MIXER"], rg["PP_RECORD_LIBPATH"],
                          rg["PP_RECORD_NODES"], rg["PP_RECORD_MMC_GLOB"]),
                         ("RG SP", "1800000.gpu", "", "", "", ""))
        self.assertEqual({d: devicedata.load(ROOT, d)["facts"]["PP_TITLE"] for d in DEVICES},
                         {"a10mini-v4": "A10 MINI V4", "r36s": "R36S", "r36s-universal": "R36S",
                          "r36h-promax": "R36H PRO MAX", "rg-sp": "RG SP", "rg34xx": "RG34XX", "rg40xxh": "RG40XXH",
                          "rg35xx-plus": "RG35XX PLUS", "rg35xx-sp": "RG35XX SP", "rg40xxv": "RG40XXV",
                          "rgcubexx": "RG CUBEXX", "rg35xx-h": "RG35XX H", "rg35xx-pro": "RG35XX PRO",
                          "rg34xx-sp": "RG34XX SP", "rg28xx": "RG28XX"})

    def test_a_wifi_host_goes_with_sdio_wifi(self):
        """A device without Wi-Fi keeps no Wi-Fi host (PP_CAP_WIFI_HOST): refused unless it removes both."""
        folder = scratch_data.scratch_device(self, "rg-sp", device_changes={"wireless": None})
        root = os.path.dirname(os.path.dirname(folder))
        with self.assertRaisesRegex(devicedata.DeviceDataError,
                                    r"wifi\.sdio_host_node soc/mmc@4021000 but no wireless section"):
            devicedata.load(root, "rg-sp")
        folder = scratch_data.scratch_device(self, "rg-sp", device_changes={"wireless": None,
                                                                            "wifi": {"sdio_host_node": None}})
        f = devicedata.load(os.path.dirname(os.path.dirname(folder)), "rg-sp")["facts"]
        self.assertEqual((f["PP_CAP_WIFI"], f["PP_CAP_WIFI_HOST"], f["PP_WIFI_HOST_NODE"]), ("0", "0", ""))
        # USB Wi-Fi (the RK3326's) with a host node: refused too.
        folder = scratch_data.scratch_device(self, "a10mini-v4", chip_changes={"wifi.sdio_host_node": "soc/mmc@1"})
        with self.assertRaisesRegex(devicedata.DeviceDataError, r"but a usb wireless section"):
            devicedata.load(os.path.dirname(os.path.dirname(folder)), "a10mini-v4")

    def test_a_device_folder_is_the_device_its_pins_name(self):
        pins = {"device": {"path": "devices/a10mini-v4"}}
        self.assertEqual(common.device_folder(os.path.join(ROOT, "devices", "a10mini-v4"), pins),
                         (ROOT, "a10mini-v4"))
        for other in (os.path.join(ROOT, "devices", "r36s"), os.path.join(ROOT, "work", "a10mini-v4")):
            with self.subTest(folder=other), self.assertRaisesRegex(common.BuildError, "not devices/a10mini-v4"):
                common.device_folder(other, pins)

    def test_the_tool_prints_the_same_facts(self):
        r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "device_facts.py")] + list(DEVICES),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)["devices"]
        for device in DEVICES:
            self.assertEqual(out[device]["facts"], devicedata.load(ROOT, device)["facts"], device)
        r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "device_facts.py"), "nosuch"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("devices/nosuch/device.json: no such file", r.stderr)


class Validator(unittest.TestCase):
    def test_an_unknown_keyword_is_refused(self):
        with self.assertRaisesRegex(schema.SchemaError, r"keywords this validator does not know: \['format'\]"):
            schema.errors("x", {"type": "string", "format": "email"}, SCHEMAS, "t")

    def test_every_subschema_is_checked_when_a_file_is_loaded(self):
        """Also the branches no data reaches: a keyword or type this validator does not know, or a $ref that leads
        nowhere, refuses the file as it is loaded."""
        import shutil
        import tempfile
        # Both files walk clean.
        fresh = schema.Schemas(os.path.join(ROOT, "schema"))
        fresh.file("device.schema.json")
        fresh.file("chip.schema.json")
        bad = {"x1": {"$defs": {"unused": {"anyOf": [{"type": "string"}, {"type": "string", "formatt": "x"}]}}},
               "x2": {"properties": {"a": {"items": {"type": "number"}}}},
               "x3": {"$defs": {"b": {"additionalProperties": {"$ref": "#/$defs/nope"}}}}}
        want = {"x1": r"x1\.schema\.json/\$defs/unused/anyOf/1: keywords this validator does not know: \['formatt'\]",
                "x2": r"x2\.schema\.json/properties/a/items: types this validator does not know: \['number'\]",
                "x3": r"\$ref '#/\$defs/nope' in x3\.schema\.json: no 'nope'"}
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for name, body in bad.items():
            with open(os.path.join(tmp, f"{name}.schema.json"), "w") as fh:
                json.dump(body, fh)
            with self.subTest(schema=name), self.assertRaisesRegex(schema.SchemaError, want[name]):
                schema.Schemas(tmp).file(f"{name}.schema.json")
        with self.assertRaisesRegex(schema.SchemaError, r"types this validator does not know: \['number'\]"):
            schema.errors(1, {"type": "number"}, SCHEMAS, "t")

    def test_anchored_patterns_match_the_whole_value(self):
        s = {"type": "string", "pattern": "^[a-z]+$"}
        self.assertEqual(schema.errors("abc", s, SCHEMAS, "t"), [])
        self.assertTrue(schema.errors("abc\n", s, SCHEMAS, "t"))
        self.assertTrue(schema.errors("ab1", s, SCHEMAS, "t"))

    def test_types_and_partial(self):
        s = {"type": "object", "required": ["a"], "additionalProperties": False,
             "properties": {"a": {"type": "integer"}, "b": {"type": "boolean"}}}
        self.assertTrue(schema.errors({"a": True}, s, SCHEMAS, "t"), "true is not an integer")
        self.assertTrue(schema.errors({"a": 1, "b": 0}, s, SCHEMAS, "t"), "0 is not a boolean")
        self.assertEqual(schema.errors({"b": True}, s, SCHEMAS, "t", partial=True), [])
        self.assertEqual(schema.errors({"b": True}, s, SCHEMAS, "t"), ["(top): a is missing"])
        self.assertEqual(schema.errors({"a": 1, "c": 1}, s, SCHEMAS, "t"), ["(top): c is not a key of this object"])

    def test_merge(self):
        self.assertEqual(devicedata.merge({"a": {"x": 1, "y": 2}, "b": [1]}, {"a": {"y": None, "z": 3}, "b": [2]}),
                         {"a": {"x": 1, "z": 3}, "b": [2]})

    def test_a_chip_value_cannot_be_given_a_wrong_type_by_a_device(self):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copytree(os.path.join(ROOT, "schema"), os.path.join(tmp, "schema"))
        os.makedirs(os.path.join(tmp, "chips", "rk3326"))
        shutil.copy(os.path.join(ROOT, "chips", "rk3326", "chip.json"), os.path.join(tmp, "chips", "rk3326"))
        os.makedirs(os.path.join(tmp, "devices", "x1"))
        record = dict(read("devices", "r36s", "device.json"), capabilities={"lid": "no"})
        with open(os.path.join(tmp, "devices", "x1", "device.json"), "w") as fh:
            json.dump(record, fh)
        with self.assertRaisesRegex(devicedata.DeviceDataError, r"capabilities\.lid: \"no\" is not boolean"):
            devicedata.load(tmp, "x1")
        record["capabilities"] = {"text_menu": None}
        with open(os.path.join(tmp, "devices", "x1", "device.json"), "w") as fh:
            json.dump(record, fh)
        with self.assertRaisesRegex(devicedata.DeviceDataError, r"capabilities: text_menu is missing"):
            devicedata.load(tmp, "x1")


if __name__ == "__main__":
    unittest.main()
