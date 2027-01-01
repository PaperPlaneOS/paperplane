#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/prepare_tests.py: what it would build for a checkout, and that it covers every built input the tests read.

Run with: python3 -I tests/unit/test_prepare_tests.py

Host only, standard library only. Runs the tool only with --dry-run, in a scratch checkout made of links to this
one's data; builds nothing.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import prepare_tests  # noqa: E402


def covered(path, folders):
    """path is a built folder, lies in one, or holds one (as work/loader-build/h700 holds each H700 loader)."""
    return any(path == f or path.startswith(f + "/") or f.startswith(path + "/") for f in folders)


class Coverage(unittest.TestCase):
    def setUp(self):
        self.folders = [inp.folder for inp in prepare_tests.inputs(ROOT)]

    def test_every_input_the_suites_name_is_built_here(self):
        with open(os.path.join(ROOT, "tests", "suites.json")) as fh:
            spec = json.load(fh)
        for name, inp in spec["inputs"].items():
            for path in inp["paths"]:
                self.assertTrue(covered(path, self.folders), f"{name}: {path}")

    def test_the_menus_settings_default_to_inputs_built_here(self):
        for name, path in prepare_tests.MENU_ENV.items():
            self.assertTrue(covered(path, self.folders), name)

    def test_every_current_kernel_and_loader_is_checked_by_its_pins(self):
        pinned = {inp.name: inp for inp in prepare_tests.pinned_builds(ROOT)}
        for chip in ("rk3326", "h700"):
            with open(os.path.join(ROOT, "chips", chip, "kernel", "kernels.json")) as fh:
                for kernel in json.load(fh)["kernels"]:
                    self.assertTrue(pinned[f"kernel-{chip}-{kernel}"].pins, kernel)
        self.assertIn("loader-rk3326-t4", pinned)
        self.assertTrue(any(name.startswith("loader-h700-") for name in pinned))
        self.assertTrue(all(inp.pins for inp in pinned.values()))

    def test_every_input_is_checked_by_its_pins(self):
        for inp in prepare_tests.inputs(ROOT):
            self.assertTrue(inp.pins or (inp.tree and inp.tree[0]), inp.name)

    def test_the_clean_build_builds_every_input_built_here(self):
        steps = set()
        with open(os.path.join(ROOT, "tools", "clean_build.sh")) as fh:
            for line in fh:
                p = line.split()
                if p[:1] != ["step"] or len(p) < 3:
                    continue
                if p[2] == "debs":
                    steps.add(f"LIBS_MANIFEST=$PWD/{p[3]} OUT_ROOT=$PWD/{p[4]} tools/fetch_debian_set.sh")
                else:
                    steps.add(" ".join(p[2:]))
        for inp in prepare_tests.inputs(ROOT):
            # A builder run without arguments builds all its variants.
            self.assertTrue(inp.command in steps or inp.command.split()[0] in steps, inp.name)


class PinnedTree(unittest.TestCase):
    """An input pinned as a whole folder: a small set file and a small build manifest, each with its folder."""

    @staticmethod
    def record(rel):
        files = [{"path": p, "size": len(p), "sha256": hashlib.sha256(p.encode()).hexdigest()}
                 for p in ("usr/bin/a", "lib/b")]
        if rel == "set.json":
            return {"packages": [{"name": "a", "files": [files[0], {"path": "lib/l", "link": "a"}]},
                                 {"name": "b", "files": [files[1]]}],
                    "added_links": [{"path": "lib/m", "target": "b"}]}
        return {"install": {"files": files, "links": [{"path": "lib/l", "target": "a"},
                                                      {"path": "lib/m", "target": "b"}]}}

    def state_after(self, change):
        """The state of each record's input once change(its folder) has run on a folder that holds its files."""
        states = {}
        for rel in ("set.json", "build.json"):
            with tempfile.TemporaryDirectory() as pp:
                root = os.path.join(pp, "work", "x", "root")
                for path in ("usr/bin/a", "lib/b"):
                    os.makedirs(os.path.join(root, os.path.dirname(path)))
                    self.write(root, path, path)
                os.symlink("a", os.path.join(root, "lib", "l"))
                os.symlink("b", os.path.join(root, "lib", "m"))
                with open(os.path.join(pp, rel), "w") as fh:
                    json.dump(self.record(rel), fh)
                change(root)
                states[rel] = prepare_tests.Input("x", "work/x", "make x", paths=["work/x/root"],
                                                  tree=prepare_tests.pinned_tree(pp, rel)).state(pp)
        self.assertEqual(states["set.json"], states["build.json"])
        return states["set.json"]

    @staticmethod
    def write(root, path, text):
        with open(os.path.join(root, path), "w") as fh:
            fh.write(text)

    def test_the_pinned_files_are_current(self):
        self.assertEqual(self.state_after(lambda root: None), "current")

    def test_a_missing_file_or_link_is_not_pinned(self):
        for path in ("usr/bin/a", "lib/l", "lib/m"):
            self.assertEqual(self.state_after(lambda root: os.unlink(os.path.join(root, path))), "not pinned", path)

    def test_a_changed_file_or_link_is_not_pinned(self):
        def relink(root):
            os.unlink(os.path.join(root, "lib", "l"))
            os.symlink("b", os.path.join(root, "lib", "l"))

        self.assertEqual(self.state_after(lambda root: self.write(root, "lib/b", "LIB/B")), "not pinned")
        self.assertEqual(self.state_after(relink), "not pinned")

    def test_an_extra_file_is_not_pinned(self):
        self.assertEqual(self.state_after(lambda root: self.write(root, "lib/c", "c")), "not pinned")

    def test_no_folder_is_missing(self):
        self.assertEqual(self.state_after(shutil.rmtree), "missing")


class DryRun(unittest.TestCase):
    """A scratch checkout: links to this one's data and tools, an empty work/, and a menu with only the files the
    tool reads."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pp = os.path.join(self.tmp.name, "paperplane")
        os.makedirs(os.path.join(self.pp, "work"))
        for name in ("chips", "packages", "locks", "tools", "tests", "devices", "manifest", "image"):
            os.symlink(os.path.join(ROOT, name), os.path.join(self.pp, name))
        self.menu = os.path.join(self.tmp.name, "menu")
        os.makedirs(os.path.join(self.menu, "tests"))
        os.makedirs(os.path.join(self.menu, "frontend", "chips"))
        with open(os.path.join(self.menu, "tests", "suites.json"), "w") as fh:
            json.dump({"jobs": []}, fh)
        with open(os.path.join(self.menu, "frontend", "chips", "h700.json"), "w") as fh:
            json.dump({"devices": ["rg34xx", "rg40xxh"]}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in prepare_tests.MENU_ENV and k != "PAPERPLANE_MENU"}
        return subprocess.run([sys.executable, "-I", os.path.join(self.pp, "tools", "prepare_tests.py"), "--menu",
                               self.menu, "--logs", os.path.join(self.tmp.name, "logs"), "--dry-run", *args],
                              capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)

    def lines(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return {line.split()[0]: line for line in result.stdout.splitlines() if line.startswith("  ")}

    def test_an_empty_work_folder_builds_every_input_and_every_menu_step(self):
        lines = self.lines(self.run_tool())
        for inp in prepare_tests.inputs(ROOT):
            self.assertIn(f"missing: would run {inp.command}", lines[inp.name])
        self.assertIn("would run PLATFORM=h700 DEVICE=rg40xxh sh scripts/frontend.sh build none",
                      lines["frontend-h700-rg40xxh"])
        self.assertIn("frontend-rk3326", lines)

    def test_a_kernel_that_is_not_the_pinned_build_is_built_again(self):
        kernel = next(inp for inp in prepare_tests.pinned_builds(ROOT) if inp.name.startswith("kernel-h700-"))
        folder = os.path.join(self.pp, kernel.folder)
        os.makedirs(folder)
        for name in kernel.pins:
            with open(os.path.join(folder, name), "w") as fh:
                fh.write("not the build\n")
        self.assertIn(f"not pinned: would run {kernel.command}", self.lines(self.run_tool())[kernel.name])

    def test_a_set_or_a_ports_build_that_is_not_the_pinned_one_is_built_again(self):
        trees = [inp for inp in prepare_tests.inputs(ROOT) if inp.tree]
        self.assertLessEqual({"debs-ports", "ports", "portlibs"}, {inp.name for inp in trees})
        for inp in trees:
            os.makedirs(os.path.join(self.pp, inp.paths[0]))
        lines = self.lines(self.run_tool())
        for inp in trees:
            self.assertIn(f"not pinned: would run {inp.command}", lines[inp.name])

    def test_a_folder_reached_through_a_link_is_never_built_into(self):
        os.makedirs(os.path.join(self.tmp.name, "elsewhere"))
        os.symlink(os.path.join(self.tmp.name, "elsewhere"), os.path.join(self.pp, "work", "mesa-build"))
        line = self.lines(self.run_tool())["mesa:"]
        self.assertIn("is reached through a link", line)
        self.assertIn("Build it with: tools/build_mesa.sh", line)
        self.assertNotIn("would run", line)

    def test_a_linked_set_that_is_not_the_pinned_one_is_only_reported(self):
        os.makedirs(os.path.join(self.tmp.name, "elsewhere", "root"))
        os.symlink(os.path.join(self.tmp.name, "elsewhere"), os.path.join(self.pp, "work", "h700-ports-libs"))
        line = self.lines(self.run_tool())["debs-ports:"]
        self.assertRegex(line, r"is reached through a link .*: not pinned\. Build it with: LIBS_MANIFEST=")
        self.assertNotIn("would run", line)

    def test_check_inputs_names_each_missing_input_and_builds_none(self):
        lines = self.lines(self.run_tool("--check-inputs"))
        for inp in prepare_tests.inputs(ROOT):
            self.assertIn(f"Build it with: {inp.command}", lines[inp.name + ":"])

    def test_a_missing_menu_checkout_stops_it(self):
        result = subprocess.run([sys.executable, "-I", os.path.join(self.pp, "tools", "prepare_tests.py"), "--menu",
                                 os.path.join(self.tmp.name, "none"), "--dry-run"],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no menu checkout", result.stderr)


if __name__ == "__main__":
    unittest.main()
