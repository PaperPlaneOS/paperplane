#!/usr/bin/env python3
"""The build SDKs (sdk/, tools/sdk.py): every package file pinned, every stage from a base image by digest, the
image names made from the inputs, and the builders making their images only through tools/sdk.py. No Docker."""
import glob
import hashlib
import importlib.util
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
spec = importlib.util.spec_from_file_location("sdk", os.path.join(ROOT, "tools", "sdk.py"))
sdk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sdk)
SDKS = ("glibc", "musl", "uboot-legacy")
HEX64 = re.compile(r"[0-9a-f]{64}")


def load(path):
    with open(os.path.join(ROOT, path)) as fh:
        return json.load(fh)


class Sdks(unittest.TestCase):
    def test_every_set_is_pinned_and_listed(self):
        for name in SDKS:
            spec = load(f"sdk/{name}/sdk.json")
            files = sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(ROOT, "sdk", name, "sets", "*.json")))
            self.assertEqual(files, sorted(spec["sets"]), name)
            for path in [f"sdk/{name}/base.json"] + [f"sdk/{name}/sets/{s}.json" for s in spec["sets"]]:
                doc = load(path)
                rows = doc.get("debs") or doc.get("apks")
                self.assertTrue(rows, path)
                self.assertEqual(doc["base_image"], spec["base_image"], path)
                for r in rows:
                    self.assertRegex(r["sha256"], HEX64, f"{path}: {r['file']}")
                    self.assertGreater(r["size"], 0, f"{path}: {r['file']}")
                self.assertEqual(len({r["file"] for r in rows}), len(rows), f"{path}: a file twice")

    def test_a_set_never_repeats_its_base(self):
        for name in SDKS:
            base = {r["file"] for r in (load(f"sdk/{name}/base.json").get("debs") or load(f"sdk/{name}/base.json")["apks"])}
            for s in load(f"sdk/{name}/sdk.json")["sets"]:
                doc = load(f"sdk/{name}/sets/{s}.json")
                self.assertFalse(base & {r["file"] for r in (doc.get("debs") or doc["apks"])}, f"{name} {s}")

    def test_each_stage_starts_from_the_pinned_base(self):
        for name in SDKS:
            spec = load(f"sdk/{name}/sdk.json")
            with open(os.path.join(ROOT, "sdk", name, "Dockerfile")) as fh:
                froms = [l.split()[1:] for l in fh if l.startswith("FROM ")]
            self.assertEqual(froms, [[spec["base_image"], "AS", "sdk"], ["sdk", "AS", "set"]], name)
            self.assertRegex(spec["base_image"], r"@sha256:[0-9a-f]{64}$", name)

    def test_the_name_is_the_hash_of_the_inputs(self):
        self.assertRegex(sdk.tag("glibc"), r"^pp-sdk-glibc:[0-9a-f]{12}$")
        self.assertRegex(sdk.tag("glibc", "kernel"), r"^pp-sdk-glibc-kernel:[0-9a-f]{12}$")
        self.assertNotEqual(sdk.tag("glibc", "kernel"), sdk.tag("glibc", "loader"))
        with self.assertRaises(sdk.SdkError):
            sdk.tag("glibc", "no-such-set")

    def test_the_toolchain_is_the_chips_pin(self):
        tc = load("sdk/uboot-legacy/sdk.json")["files"]["toolchain"]
        chip = load("chips/rk3326/chip.json")["u_boot"]["toolchain"]
        self.assertEqual((tc["commit"], tc["tree"]), (chip["commit"], chip["tree"]))
        self.assertRegex(tc["sha256"], HEX64)


class Builders(unittest.TestCase):
    def test_images_come_from_tools_sdk_py_only(self):
        for script in sorted(glob.glob(os.path.join(ROOT, "tools", "*.sh"))):
            with open(script) as fh:
                text = fh.read()
            self.assertNotIn("docker build", text, os.path.basename(script))
            self.assertNotIn("docker pull", text, os.path.basename(script))
            for image in re.findall(r"docker run [^\n]*", text):
                self.assertNotRegex(image, r"pp-h700-(kbuild|lbuild|bbuild|games|portlibs)|a10cfw-(sntp|k)build|pp-sshbuild",
                                    os.path.basename(script))

    def test_the_old_ports_debs_manifest_is_the_sdks_sets(self):
        files = {r["file"] for r in load("sdk/glibc/base.json")["debs"]} | {r["file"] for r in load("sdk/glibc/sets/ports.json")["debs"]}
        rec = load("manifest/ports-build.json")["container_debs"]
        self.assertEqual(rec["sets"], ["sdk/glibc/base.json", "sdk/glibc/sets/ports.json"])
        for path, want in zip(rec["sets"], rec["sha256"]):
            with open(os.path.join(ROOT, path), "rb") as fh:
                self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), want, path)
        self.assertEqual(len(files), 106)


if __name__ == "__main__":
    unittest.main()
