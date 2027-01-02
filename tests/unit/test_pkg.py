#!/usr/bin/env python3
"""Tests of the build cache (tools/pkg.py): recipes, keys, locks (the expected output hashes in chips/,
manifest/ and packages/) and the cache's entries. No build runs here: a build is a stand-in (run_build mocked), in a
cache of its own (PP_CACHE).

    python3 -I tests/unit/test_pkg.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
import pkg  # noqa: E402

# Every package the images take from the build cache, and its outputs.
BUILT = {"ppsntp": ["ppsntp"], "ppgrow": ["ppgrow"], "ppbootctl": ["ppbootctl"], "ppupdate": ["ppupdate"],
         "pphold": ["pphold"], "pploader": ["pploader"],
         "ppxferd": ["ppxferd"], "dropbear": ["dropbear", "dbclient-test"],
         "openssh-sftp": ["sftp-server"], "dosfstools": ["fsck.fat"], "exfatprogs": ["fsck.exfat"],
         "e2fsprogs": ["e2fsck"], "busybox": ["busybox-boot", ".config"],
         "wpa-supplicant": ["wpa_supplicant", "wpa_cli"],
         "bluez-alsa": ["bluealsad", "bluealsactl", "libasound_module_pcm_bluealsa.so",
                        "libasound_module_ctl_bluealsa.so", "LICENSE", "toolchain.txt"],
         "ppbt-audio": ["ppbt-audio", "toolchain.txt"]}
# Every package built per chip (build.chips: rk3326 and h700), the frontends': RetroArch and the libretro
# cores, which the custom menu packs from the build cache (its scripts/stage_packages.py).
CORES = {"libretro-gpsp": "gpsp_libretro.so", "libretro-gambatte": "gambatte_libretro.so",
         "libretro-fceumm": "fceumm_libretro.so", "libretro-snes9x": "snes9x_libretro.so",
         "libretro-pcsx-rearmed": "pcsx_rearmed_libretro.so", "libretro-picodrive": "picodrive_libretro.so",
         "libretro-mgba": "mgba_libretro.so", "libretro-beetle-pce-fast": "mednafen_pce_fast_libretro.so",
         "libretro-race": "race_libretro.so", "libretro-fake08": "fake08_libretro.so",
         "libretro-pokemini": "pokemini_libretro.so", "libretro-beetle-wswan": "mednafen_wswan_libretro.so",
         "libretro-potator": "potator_libretro.so", "libretro-fbneo": "fbneo_libretro.so",
         "libretro-stella": "stella_libretro.so", "libretro-handy": "handy_libretro.so",
         "libretro-parallel-n64": "parallel_n64_libretro.so", "libretro-flycastvl": "flycastvl_libretro.so",
         "libretro-ppsspp": "ppsspp_libretro.so", "libretro-arqgba": "arq_gba_libretro.so",
         "libretro-arqsnes": "arq_snes_libretro.so",
         "libretro-supafaust": "mednafen_supafaust_libretro.so",
         "libretro-mupen64plus-next": "mupen64plus_next_libretro.so",
         "libretro-puae2021": "puae2021_libretro.so", "libretro-arqm68k": "arq_m68k_libretro.so",
         "libretro-dsperate": "dsperate_libretro.so", "libretro-arqnds": "arq_nds_libretro.so"}
# FinalBurn Neo's and PPSSPP's packages also give files for the image's system folder (packages/libretro/pins.json
# system_files); standalone PPSSPP is a package of its own (packages/ppsspp-standalone/pins.json).
PER_CHIP = {"retroarch": ["retroarch"], **{name: [out] for name, out in CORES.items()},
            "libretro-fbneo": ["fbneo_libretro.so", "fbneo-system.tar"],
            "libretro-ppsspp": ["ppsspp_libretro.so", "ppsspp-system.tar"],
            "ppsspp-standalone": ["ppsspp-standalone.tar"]}
CHIPS = ["h700", "rk3326"]


def load(rel):
    return locks.read(ROOT, rel)


class Recipes(unittest.TestCase):
    def test_the_packages_with_a_build(self):
        self.assertEqual(sorted(pkg.packages()), sorted(list(BUILT) + [f"{n}:{c}" for n in PER_CHIP for c in CHIPS]))
        for name, outputs in list(BUILT.items()) + [(f"{n}:h700", o) for n, o in PER_CHIP.items()]:
            recipe = pkg.load(name)
            name = name.split(":")[0]
            self.assertEqual(recipe["name"], name)
            self.assertEqual(recipe["build"]["outputs"], outputs, name)
            self.assertTrue(recipe["build"]["script"].startswith(f"packages/{name}/"), name)
            self.assertTrue(recipe.get("licence"), name)

    def test_every_input_and_source_is_pinned(self):
        for name in list(BUILT) + [f"{n}:rk3326" for n in PER_CHIP]:
            files = pkg.input_files(pkg.load(name))
            self.assertIn(pkg.load(name)["build"]["script"], files)
            for s in pkg.sources(pkg.load(name)):
                self.assertTrue(s["tree"] or pkg.fetch.HEX64.fullmatch(s["sha256"]), name)

    def test_every_output_pin_names_a_known_output(self):
        pins = pkg.pins()
        self.assertTrue(pins)
        for p in pins:
            if p["chip"]:
                self.assertIn(p["chip"], CHIPS, p["where"])
                self.assertIn(p["output"], PER_CHIP[p["package"]], p["where"])
                continue
            self.assertIn(p["package"], BUILT, p["where"])
            self.assertIn(p["output"], BUILT[p["package"]], p["where"])

    def test_the_images_outputs_are_pinned_once_each(self):
        locks = {name: pkg.locks(name) for name in BUILT}
        self.assertEqual(sorted(locks["ppsntp"]), ["ppsntp"])
        self.assertEqual(sorted(locks["dropbear"]), ["dropbear"])
        self.assertEqual(sorted(locks["wpa-supplicant"]), ["wpa_cli", "wpa_supplicant"])
        self.assertEqual(sorted(locks["busybox"]), ["busybox-boot"])

    def test_linux_firmware_has_every_file_the_images_take(self):
        recipe = load("packages/linux-firmware/package.json")
        have = {f["path"]: f for f in recipe["files"]}
        for manifest in ("manifest/h700-firmware.json", "manifest/rk3326-firmware.json"):
            for e in load(manifest)["files"]:
                self.assertEqual(e["package"], "linux-firmware", e["name"])
                self.assertEqual((have[e["file"]]["sha256"], have[e["file"]]["bytes"]), (e["sha256"], e["bytes"]),
                                 e["name"])
                self.assertNotIn("path", e, e["name"])


class Keys(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pp-pkg-root-")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "packages", "x"))
        self.write("packages/x/build.sh", "set -eu\necho x > /out/x\n")
        self.write("packages/x/x.c", "int main(void) { return 0; }\n")
        self.recipe = {"format": 1, "name": "x", "licence": "ours", "build": {
            "sdk": "musl", "script": "packages/x/build.sh", "inputs": ["packages/x/x.c"], "outputs": ["x"]}}
        self.save()

    def write(self, rel, text):
        with open(os.path.join(self.root, rel), "w") as fh:
            fh.write(text)

    def save(self):
        self.write("packages/x/package.json", json.dumps(self.recipe))

    def test_the_key_is_stable_and_names_its_inputs(self):
        doc = pkg.key_doc("x", self.root)
        self.assertEqual(sorted(doc["inputs"]), ["packages/x/build.sh", "packages/x/x.c"])
        self.assertEqual(doc["sdk"], pkg.sdk.tag("musl"))
        self.assertEqual(pkg.key("x", self.root), pkg.key("x", self.root))
        self.assertRegex(pkg.key("x", self.root), r"^[0-9a-f]{64}$")

    def test_every_input_changes_the_key(self):
        before = pkg.key("x", self.root)
        self.write("packages/x/x.c", "int main(void) { return 1; }\n")
        after_source = pkg.key("x", self.root)
        self.write("packages/x/build.sh", "set -eu\necho y > /out/x\n")
        after_script = pkg.key("x", self.root)
        self.recipe["build"]["env"] = {"A": "1"}
        self.save()
        after_env = pkg.key("x", self.root)
        self.recipe["comment"] = "a comment edit rebuilds too"
        self.save()
        after_comment = pkg.key("x", self.root)
        keys = [before, after_source, after_script, after_env, after_comment]
        self.assertEqual(len(set(keys)), len(keys))
        self.assertNotEqual(pkg.key_of(pkg.key_doc("x", self.root, {"A": "2"})), after_comment)

    def test_bad_recipes_are_refused(self):
        for change, why in ((lambda r: r["build"].pop("script"), "needs script"),
                            (lambda r: r["build"].update(outputs=["a/b"]), "file names"),
                            (lambda r: r["build"].update(inputs=["../x"]), "not a repository path"),
                            (lambda r: r["build"].update(inputs=["packages/x/none"]), "is missing"),
                            (lambda r: r.update(source={"file": "a.tgz", "url": "https://x/a.tgz"}), "needs file")):
            with self.subTest(why=why):
                self.recipe = json.loads(json.dumps(self.recipe))
                saved = json.loads(json.dumps(self.recipe))
                change(self.recipe)
                self.save()
                with self.assertRaisesRegex(pkg.PkgError, why):
                    pkg.key("x", self.root)
                self.recipe = saved
                self.save()

    def test_locks_that_disagree_are_refused(self):
        os.makedirs(os.path.join(self.root, "chips", "c"))
        pin = {"package": "x", "output": "x", "sha256": "1" * 64, "bytes": 2}
        self.write("chips/c/chip.json", json.dumps({"a": pin, "b": dict(pin)}))
        self.assertEqual(pkg.locks("x", self.root)["x"][:2], ("1" * 64, 2))
        self.write("chips/c/chip.json", json.dumps({"a": pin, "b": dict(pin, sha256="2" * 64)}))
        with self.assertRaisesRegex(pkg.PkgError, "pin it differently"):
            pkg.locks("x", self.root)


    def test_a_build_per_chip(self):
        """build.chips: NAME:CHIP targets, each chip's values in its environment and its key; the chip is required and
        must be one the recipe names; a recipe without chips takes none."""
        self.recipe["build"]["chips"] = {"rk3326": {"CPU": "-mcpu=cortex-a35"}, "h700": {"CPU": "-mcpu=cortex-a53"}}
        self.save()
        a, b = pkg.key_doc("x:rk3326", self.root), pkg.key_doc("x:h700", self.root)
        self.assertEqual((a["chip"], a["env"]["CPU"], b["chip"], b["env"]["CPU"]),
                         ("rk3326", "-mcpu=cortex-a35", "h700", "-mcpu=cortex-a53"))
        self.assertNotEqual(pkg.key("x:rk3326", self.root), pkg.key("x:h700", self.root))
        self.assertEqual(sorted(pkg.packages(self.root)), ["x:h700", "x:rk3326"])
        for target, why in (("x", "built per chip"), ("x:sm8250", "built per chip"), ("x:", "NAME or NAME:CHIP")):
            with self.subTest(target=target), self.assertRaisesRegex(pkg.PkgError, why):
                pkg.key(target, self.root)
        self.recipe["build"].pop("chips")
        self.save()
        self.assertNotIn("chip", pkg.key_doc("x", self.root))
        with self.assertRaisesRegex(pkg.PkgError, "not built per chip"):
            pkg.key("x:h700", self.root)

    def test_a_chip_s_pins_are_its_own(self):
        os.makedirs(os.path.join(self.root, "packages", "y"))
        pin = {"package": "x", "output": "x", "sha256": "1" * 64, "bytes": 2}
        self.write("packages/y/pins.json", json.dumps({"rk3326": dict(pin, chip="rk3326"),
                                                       "h700": dict(pin, chip="h700", sha256="2" * 64)}))
        self.assertEqual(pkg.locks("x:rk3326", self.root)["x"][0], "1" * 64)
        self.assertEqual(pkg.locks("x:h700", self.root)["x"][0], "2" * 64)
        self.assertEqual(pkg.locks("x", self.root), {})

    def test_deps_are_checked_and_in_the_key_by_hash(self):
        """build.deps: a file pinned by path and sha256, a tree (…/root) by its listing; their hashes are in the key, a
        wrong file or tree is refused before any build."""
        os.makedirs(os.path.join(self.root, "work", "set", "root", "usr"))
        self.write("work/m.tgz", "mesa")
        self.write("work/set/root/usr/a", "a")
        tree = pkg.tree_listing(os.path.join(self.root, "work", "set"))
        os.makedirs(os.path.join(self.root, "packages", "mesa"))
        self.write("packages/mesa/pins.json", json.dumps({
            "install": {"tarball": {"path": "work/m.tgz", "sha256": pkg.sha256_file(os.path.join(self.root, "work/m.tgz"))}},
            "tree": {"path": "work/set/root", "listing_sha256": tree}}))
        self.recipe["build"]["deps"] = [{"from": "packages/mesa/pins.json", "key": "install.tarball", "as": "m.tgz"},
                                        {"from": "packages/mesa/pins.json", "key": "tree", "as": "set"}]
        self.save()
        doc = pkg.key_doc("x", self.root)
        self.assertEqual([d["as"] for d in doc["deps"]], ["m.tgz", "set"])
        self.assertNotIn("path", json.dumps(doc["deps"]))
        recipe = pkg.load("x", self.root)
        self.assertEqual([m[0] for m in pkg.check_deps(recipe, self.root)], ["m.tgz", "set"])
        self.write("work/set/root/usr/a", "b")
        with self.assertRaisesRegex(pkg.PkgError, "not the pinned tree"):
            pkg.check_deps(recipe, self.root)
        self.write("work/m.tgz", "other")
        with self.assertRaisesRegex(pkg.PkgError, "not the pinned file"):
            pkg.check_deps(recipe, self.root)
        self.recipe["build"]["deps"] = [{"from": "packages/mesa/pins.json", "key": "install", "as": "m"}]
        self.save()
        with self.assertRaisesRegex(pkg.PkgError, "names a repository path"):
            pkg.key("x", self.root)

    def test_finder_files_are_never_inputs(self):
        """A .DS_Store (locks.HOST_FILES: Finder's, and only that name) in a pinned tree or an input folder changes no
        listing, key or check; any other extra file still does. The menu's checks of the glvnd trees run the same
        listing (pkg.py listing)."""
        os.makedirs(os.path.join(self.root, "work", "set", "root", "usr"))
        os.makedirs(os.path.join(self.root, "work", "set", "copyright"))
        self.write("work/set/root/usr/a", "a")
        self.write("work/set/copyright/a", "c")
        os.makedirs(os.path.join(self.root, "packages", "set"))
        listing = pkg.tree_listing(os.path.join(self.root, "work", "set"))
        self.write("packages/set/pins.json", json.dumps({"tree": {"path": "work/set/root", "listing_sha256": listing}}))
        self.recipe["build"]["inputs"] = ["packages/x"]
        self.recipe["build"]["deps"] = [{"from": "packages/set/pins.json", "key": "tree", "as": "set"}]
        self.save()
        key = pkg.key("x", self.root)
        for rel in ("work/set/.DS_Store", "work/set/root/.DS_Store", "work/set/root/usr/.DS_Store",
                    "work/set/copyright/.DS_Store", "packages/x/.DS_Store"):
            self.write(rel, "Finder")
        self.assertEqual(pkg.tree_listing(os.path.join(self.root, "work", "set")), listing)
        self.assertEqual(pkg.key("x", self.root), key)
        pkg.check_deps(pkg.load("x", self.root), self.root)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(pkg.main(["listing", os.path.join(self.root, "work", "set")]), 0)
        self.assertEqual(out.getvalue(), listing + "\n")
        for rel in ("work/set/root/usr/._a", "work/set/root/usr/DS_Store", "work/set/copyright/.DS_Store.bak"):
            with self.subTest(extra=rel):
                self.write(rel, "x")
                with self.assertRaisesRegex(pkg.PkgError, "not the pinned tree"):
                    pkg.check_deps(pkg.load("x", self.root), self.root)
                os.unlink(os.path.join(self.root, rel))
        self.write("packages/x/notes.txt", "x")
        self.assertNotEqual(pkg.key("x", self.root), key)


class FrontendPackages(unittest.TestCase):
    """RetroArch and the libretro cores as PaperPlane's packages: numbered patches with their origin, one recipe per
    chip each, and every chip's output locked."""

    def test_retroarch_s_patches_in_number_order_with_their_origin(self):
        for name in ("retroarch", "libretro-flycastvl"):
            folder = os.path.join(ROOT, "packages", name, "patches")
            files = sorted(os.listdir(folder))
            self.assertEqual([p["file"] for p in pkg.load(f"{name}:h700")["patches"]], files, name)
            self.assertEqual([f[:5] for f in files], ["%04d-" % (i + 1) for i in range(len(files))], name)
            for f in files:
                with open(os.path.join(folder, f)) as fh:
                    self.assertEqual(fh.readline(), "Origin: ours (PaperPlane).\n", f)
        with open(os.path.join(ROOT, "packages", "retroarch", "build.sh")) as fh:
            code = fh.read()
        self.assertIn('for p in "$P"/patches/[0-9][0-9][0-9][0-9]-*.patch; do', code)
        self.assertLess(code.index("/patches/[0-9]"), code.index("grep -qiE 'fuzz|offset|reject|fail'"))

    def test_retroarch_is_built_without_cloud_sync(self):
        """Cloud Sync keeps one record for every system's save folder, so it would delete saves on the user's server. The
        rest of the network code stays."""
        for chip in CHIPS:
            path = os.path.join(pkg.entry_dir(f"retroarch:{chip}"), "retroarch")
            if not os.path.isfile(path):
                self.skipTest(f"retroarch:{chip} is not in the build cache (tools/pkg.py build retroarch:{chip})")
            with open(path, "rb") as fh:
                data = fh.read()
            found = [t for t in (b"[CloudSync]", b"Cloud Sync in progress", b"WWW-Authenticate") if t in data]
            self.assertEqual(found, [], chip)
            missing = [t for t in (b"cheevos_enable", b"netplay_nickname", b"ca-certificates.crt") if t not in data]
            self.assertEqual(missing, [], chip)

    def test_every_chip_has_its_cpu_flag_and_its_lock(self):
        flag = {"retroarch": "CPU", "ppsspp-standalone": "PP_CPU", **{n: "PP_CPU" for n in CORES}}
        for name, outputs in PER_CHIP.items():
            recipe = pkg.load(f"{name}:h700")
            self.assertEqual(recipe["build"]["chips"], {"rk3326": {flag[name]: "-mcpu=cortex-a35"},
                                                        "h700": {flag[name]: "-mcpu=cortex-a53"}}, name)
            gl = name in ("retroarch", "libretro-parallel-n64", "libretro-mupen64plus-next", "libretro-flycastvl", "libretro-ppsspp",
                          "ppsspp-standalone")
            self.assertEqual([d["as"] for d in recipe["build"].get("deps", [])],
                             ["mesa-install.tar.gz", "glvnd", "gl-build"] if gl else [], name)
            for chip in CHIPS:
                self.assertEqual(sorted(pkg.locks(f"{name}:{chip}")), sorted(outputs), f"{name}:{chip}")
        for name in list(CORES) + ["ppsspp-standalone"]:
            with open(os.path.join(ROOT, "packages", name, "build.sh")) as fh:
                self.assertIn(". /in/packages/libretro/core.sh\n", fh.read(), name)
            self.assertIn("packages/libretro/core.sh", pkg.load(f"{name}:h700")["build"]["inputs"], name)

    def test_standalone_ppsspp_is_the_cores_ppsspp(self):
        """Standalone PPSSPP builds the libretro core's commit: every source both use has the same pin; its own are
        nanosvg (its UI) and SDL3; its patches SDL3's, then PPSSPP's."""
        core = {s["name"]: s for s in pkg.load("libretro-ppsspp:h700")["sources"]}
        sa = {s["name"]: s for s in pkg.load("ppsspp-standalone:h700")["sources"]}
        self.assertEqual(set(sa) - set(core), {"ppsspp_nanosvg", "sdl3"})
        self.assertEqual(set(core) - set(sa), {"ppsspp_libretro_common"})
        for name in set(sa) & set(core):
            self.assertEqual(sa[name], core[name], name)
        self.assertEqual(pkg.load("ppsspp-standalone:h700")["version"], pkg.load("libretro-ppsspp:h700")["version"])
        # One series (tests/unit/test_patch_series.py), each file named for its project: SDL3's first, then PPSSPP's.
        names = sorted(os.listdir(os.path.join(ROOT, "packages", "ppsspp-standalone", "patches")))
        projects = [n.split("-")[1] for n in names]
        self.assertEqual(projects, sorted(projects, key=["sdl3", "ppsspp"].index))
        self.assertEqual(set(projects), {"sdl3", "ppsspp"})

    def test_standalone_ppsspp_takes_the_menus_save_requests(self):
        """Patch 0008 takes the custom menu's save and load requests as RetroArch's patches 0003 and 0008 do (the menu
        runs either emulator the same way): the same request and result files in $PAPERPLANE_RUN, the same variables,
        the same exit code for a state that does not load, and a file of its own for the load's end."""
        with open(os.path.join(ROOT, "packages", "ppsspp-standalone", "patches",
                               "0008-ppsspp-frontend-quit-save-and-resume-load.patch")) as fh:
            added = "\n".join(line[1:] for line in fh.read().splitlines() if line.startswith("+"))
        ra = ""
        for name in ("0003-resume-into-game.patch", "0008-game-switcher.patch"):
            with open(os.path.join(ROOT, "packages", "retroarch", "patches", name)) as fh:
                ra += fh.read()
        for word in ('"/resume-request"', '"resume-result"', '"switcher-result"', '"PP_SWITCHER_FRAME"',
                     '"PP_SWITCHER_LABEL"', '"PP_RESUME_LOAD"', '"PAPERPLANE_RUN"', '"/ppsspp-resume"',
                     "PP_RESUME_EXIT_FAILED = 75", '"PP_SWITCHER_TEST_MS"', '"PP_RESUME_TESTLOG"'):
            self.assertIn(word, added, word)
        for word in ("resume-request", "resume-result", "switcher-result", "PP_SWITCHER_FRAME", "PP_SWITCHER_LABEL",
                     "PP_RESUME_LOAD", "PP_SWITCHER_TEST_MS"):
            self.assertIn(word, ra, word)
        self.assertIn("PP_RESUME_EXIT_FAILED 75", ra.replace("  ", " "))
        # The Saving screen's timing is RetroArch's.
        self.assertIn("PP_SW_LABEL_DELAY_MS 500", ra)
        self.assertIn("PP_SAVE_LABEL_DELAY_S = 0.5", added)
        self.assertIn("PP_SW_LABEL_FADE_MS  150", ra)
        self.assertIn("PP_SAVE_LABEL_FADE_S = 0.15", added)


class Locks(unittest.TestCase):
    """tools/locks.py: a pins file and its lock, locks/<its path>, in a scratch repository; the real
    tree's locks as SPEC says."""
    REL = "chips/rk3326/chip.json"

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pp-locks-")
        self.addCleanup(shutil.rmtree, self.root)
        for rel in locks.SPEC:
            for path in (rel, locks.lock_path(rel)):
                os.makedirs(os.path.dirname(os.path.join(self.root, path)), exist_ok=True)
                shutil.copy(os.path.join(ROOT, path), os.path.join(self.root, path))

    def edit(self, rel, change):
        path = os.path.join(self.root, rel)
        with open(path) as fh:
            doc = json.load(fh)
        change(doc)
        with open(path, "w") as fh:
            json.dump(doc, fh, indent=1)

    def test_the_tree_s_locks(self):
        self.assertEqual(locks.check(ROOT), [])
        self.assertEqual(locks.check(self.root), [])
        for rel, spec in locks.SPEC.items():
            self.assertEqual(locks.missing(locks.read(ROOT, rel), spec), [], rel)

    def test_a_value_in_both_is_refused(self):
        self.edit(self.REL, lambda d: d["u_boot"]["variants"]["T4"].update(sha256="0" * 64))
        with self.assertRaisesRegex(locks.LockError, r"u_boot\.variants\.T4\.sha256 is in the pins file and in its lock"):
            locks.read(self.root, self.REL)
        self.assertTrue(any("locked values in the pins file" in p for p in locks.check(self.root)))

    def test_a_lost_entry_fails_the_check(self):
        self.edit(locks.lock_path(self.REL),
                  lambda d: d["locked"]["file_transfer"]["binaries"]["ppxferd"].pop("sha256"))
        self.assertEqual(locks.read(self.root, self.REL)["file_transfer"]["binaries"]["ppxferd"].get("sha256"), None)
        self.assertEqual(locks.check(self.root),
                         [f"{locks.lock_path(self.REL)}: no file_transfer.binaries.ppxferd.sha256 (each item's locked "
                          "values are in its lock)"])
        # tools/pkg.py check fails on it too (no package asked for here: only the locks).
        with mock.patch.object(pkg, "ROOT", self.root), mock.patch.object(pkg, "packages", return_value=[]), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(pkg.main(["check"]), 1)
        self.assertIn("locks: locks/chips/rk3326/chip.json: no file_transfer.binaries.ppxferd.sha256", out.getvalue())

    def test_a_finder_file_in_locks_is_not_a_lock(self):
        """A .DS_Store in locks/ is the host's (locks.HOST_FILES): not a stray lock. Any other stray file is."""
        for rel in ("locks/.DS_Store", "locks/chips/.DS_Store"):
            with open(os.path.join(self.root, rel), "w") as fh:
                fh.write("Finder")
        self.assertEqual(locks.check(self.root), [])
        with open(os.path.join(self.root, "locks", "chips", "notes.json"), "w") as fh:
            fh.write("{}")
        self.assertEqual(locks.check(self.root), ["locks/chips/notes.json: the lock of no pins file SPEC names"])

    def test_a_lost_lock_is_refused(self):
        os.unlink(os.path.join(self.root, locks.lock_path(self.REL)))
        with self.assertRaisesRegex(locks.LockError, r"chips/rk3326/chip\.json: its lock locks/chips/rk3326/chip\.json "
                                                     "is missing"):
            locks.read(self.root, self.REL)
        self.assertEqual(locks.check(self.root), [f"{self.REL}: no lock {locks.lock_path(self.REL)}"])
        # A merged copy (the tests' scratch roots) reads as it is.
        doc = locks.read(ROOT, self.REL)
        self.assertEqual(locks.merged(doc, self.root, self.REL), doc)

    def test_split_moves_a_rebuilt_record_whole(self):
        rel = "manifest/portlibs-build.json"
        before = locks.read(self.root, rel)
        record = json.loads(json.dumps(before))
        del record["install"]["links"]
        record["install"]["bytes"] = 1
        with open(os.path.join(self.root, rel), "w") as fh:
            json.dump(record, fh, indent=2)
        self.assertEqual(locks.split(self.root, rel), 2)
        with open(os.path.join(self.root, rel)) as fh:
            self.assertNotIn("install", json.load(fh))
        self.assertEqual(locks.read(self.root, rel)["install"], record["install"])
        self.assertEqual(locks.check(self.root), [])
        self.assertEqual(locks.split(self.root, rel), 0)


class Cache(unittest.TestCase):
    """ensure() with a stand-in build, in a cache of its own."""

    def setUp(self):
        self.cache = tempfile.mkdtemp(prefix="pp-pkg-cache-")
        self.addCleanup(self.cleanup)
        patcher = mock.patch.dict(os.environ, {"PP_CACHE": self.cache})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.builds = 0

    def cleanup(self):
        for dp, dn, fn in os.walk(self.cache):
            for n in dn + fn:
                os.chmod(os.path.join(dp, n), 0o755)
        shutil.rmtree(self.cache, True)

    def fake_build(self, name, out, root=pkg.ROOT, env=None, log=None, outputs=True):
        self.builds += 1
        os.makedirs(out)
        for o in pkg.load(name, root)["build"]["outputs"]:
            with open(os.path.join(out, o), "wb") as fh:
                fh.write(b"stand-in " + o.encode())
        with open(os.path.join(out, "toolchain.txt"), "w") as fh:
            fh.write("gcc\n")
        doc = pkg.key_doc(name, root, env)
        doc["sdk_image_id"] = "sha256:" + "0" * 64
        return doc

    def test_an_entry_is_made_once_and_never_changed(self):
        with mock.patch.object(pkg, "run_build", self.fake_build):
            entry = pkg.ensure("ppsntp")
            self.assertEqual(pkg.ensure("ppsntp"), entry)
            path = pkg.path("ppsntp", "ppsntp")
        self.assertEqual(self.builds, 1)
        self.assertEqual(os.path.dirname(path), entry)
        self.assertEqual(os.path.basename(entry), pkg.key("ppsntp"))
        self.assertEqual(os.path.dirname(entry), os.path.join(self.cache, "build"))
        with open(os.path.join(entry, "build.json")) as fh:
            record = json.load(fh)
        self.assertEqual(record["key"], pkg.key("ppsntp"))
        self.assertEqual(sorted(record["files"]), ["ppsntp", "toolchain.txt"])
        self.assertFalse(os.stat(path).st_mode & 0o222)  # not os.access: root may write any file
        self.assertFalse([n for n in os.listdir(os.path.join(self.cache, "build")) if not n.startswith(".")
                          and n != os.path.basename(entry)], "no scratch folder left")

    def test_the_locks_are_checked_against_the_entry(self):
        with mock.patch.object(pkg, "run_build", self.fake_build):
            entry = pkg.ensure("ppsntp")
        bad = pkg.check_locks("ppsntp", entry)
        self.assertEqual(len(bad), 1)
        # The pin as the lock has it (a rebuild of ppsntp changes the lock, not this test).
        sha, size, _where = pkg.locks("ppsntp")["ppsntp"]
        self.assertRegex(bad[0], rf"ppsntp ppsntp: [0-9a-f]{{12}} \(15 bytes\), pinned {sha[:12]} \({size} bytes\) in "
                                 r"chips/")

    def test_a_failed_build_leaves_no_entry(self):
        def broken(name, out, root=pkg.ROOT, env=None, log=None, outputs=True):
            os.makedirs(out)
            raise pkg.PkgError("the build failed (rc 2)")
        with mock.patch.object(pkg, "run_build", broken):
            with self.assertRaisesRegex(pkg.PkgError, "rc 2"):
                pkg.ensure("ppgrow")
        self.assertEqual([n for n in os.listdir(os.path.join(self.cache, "build")) if not n.endswith(".lock")], [])

    def test_an_unknown_output_is_refused(self):
        with self.assertRaisesRegex(pkg.PkgError, "has no output"):
            pkg.path("ppsntp", "ppxferd")


if __name__ == "__main__":
    unittest.main()
