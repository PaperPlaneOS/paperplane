#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepares this checkout and the menu's for both repositories' full test tiers.

  python3 -I tools/prepare_tests.py [--menu DIR] [--logs DIR] [--lock FILE] [--check-inputs] [--dry-run]

1. PaperPlane's built inputs under work/: the Debian sets, the kernels, the boot loaders, Mesa, the Ports builds and
   ppbt-agent (tests/suites.json "inputs", and the build files the menu's tests read). Each one that is missing or is
   not the pinned build is built with its own tool. A Debian set or a Ports build is the pinned one when its folder
   holds exactly the files its set file or manifest lists. A folder reached through a link is never built into: it is
   reported with its build command.
2. The menu's out/ inputs (its tests/suites.json "inputs"): sources, assets, the built-in themes, test media, both
   chips' media helpers and frontends, and the frontend of each H700 device in the menu's frontend/chips/h700.json.
3. Both repositories' preflights for the full tier (tools/run_suites.py --preflight).

  --menu DIR       the menu's checkout (default PAPERPLANE_MENU, else ../paperplane-menu)
  --logs DIR       one log per step (default work/prepare-tests)
  --lock FILE      run each step that uses Docker under lockf -k FILE
  --check-inputs   check PaperPlane's built inputs and name each one to build with its build command; build none
  --dry-run        list every step and whether it would run; run nothing

Environment: MESA_TARBALL, MESA_INSTALL, GL_BUILD_DIR, GLVND_DIR, GAMES_LIBS (the menu's settings; default this
checkout's work/ builds); PP_DL, PP_CACHE and PP_OFFLINE reach every build (tools/fetch.py, tools/pkg.py). Exit status
0 only if every step and both preflights passed. Writes only under the two checkouts, the caches and the logs; never
prunes Docker."""
import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import kernel_recipe  # noqa: E402
import locks  # noqa: E402
from image import games  # noqa: E402

# (step, set file, output folder), in build order.
DEBIAN_SETS = (
    ("debs-games", "packages/debian-sets/games-libs.json", "work/h700-libs"),
    ("debs-glvnd", "packages/debian-sets/games-glvnd.json", "work/h700-glvnd"),
    ("debs-ports", "packages/debian-sets/ports-libs.json", "work/h700-ports-libs"),
    ("debs-mesa-build", "packages/mesa/build-debs.json", "work/mesa-build-debs"),
    ("debs-gl-build", "packages/debian-sets/gl-build-debs.json", "work/gl-build-debs"),
    ("debs-bt", "packages/debian-sets/bt-libs.json", "work/h700-bt-libs"),
    ("debs-btaudio", "packages/debian-sets/btaudio-libs.json", "work/h700-btaudio-libs"),
    ("debs-ppbt-build", "packages/ppbt-agent/build-debs.json", "work/ppbt-agent/sysroot"),
)
H700_LOADER = ("chips/h700/loader/pins.json", "work/loader-build/h700", "tools/build_loader_h700.sh")
MENU_ENV = {"MESA_TARBALL": "work/mesa-build/h700/mesa-install.tar.gz", "MESA_INSTALL": "work/mesa-build/h700/install",
            "GL_BUILD_DIR": "work/gl-build-debs", "GLVND_DIR": "work/h700-glvnd", "GAMES_LIBS": "work/h700-libs/root"}


class Input:
    """One built input: the folder its build writes, the paths that must exist, the files whose hashes are pinned
    ({path relative to folder: sha256}), everything the first of the paths holds (tree: pinned_tree's) and the shell
    command that builds it, run from the checkout."""

    def __init__(self, name, folder, command, paths=(), pins=None, tree=None):
        self.name, self.folder, self.command = name, folder, command
        self.paths = list(paths) or [folder]
        self.pins = pins or {}
        self.tree = tree

    def state(self, pp):
        """"current", "missing" or "not pinned"."""
        if not all(os.path.exists(os.path.join(pp, p)) for p in self.paths):
            return "missing"
        for name, sha in self.pins.items():
            path = os.path.join(pp, self.folder, name)
            if not os.path.isfile(path) or sha256(path) != sha:
                return "not pinned"
        if self.tree:
            try:
                found = games.read_tree(os.path.join(pp, self.paths[0]), self.name)
                games.check_tree_against(found, *self.tree, self.name, self.name)
            except games.BuildError:
                return "not pinned"
        return "current"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def pinned_builds(pp):
    """The builds an image reads by their pins: each chip's current kernels (chips/*/kernel/kernels.json), the
    RK3326 U-Boot variants (chips/rk3326/chip.json) and the H700 loaders (chips/h700/loader/pins.json)."""
    out = []
    for chip in sorted(os.listdir(os.path.join(pp, "chips"))):
        if not os.path.isfile(os.path.join(pp, "chips", chip, "chip.json")):
            continue    # a chip in bring-up (a133p): no image of the builder reads its builds yet, so nothing is pinned
        path = os.path.join(pp, "chips", chip, "kernel", "kernels.json")
        if os.path.isfile(path):
            with open(path) as fh:
                spec = json.load(fh)
            for kernel in spec["kernels"]:
                pins = {name: sha for name, (sha, _w) in kernel_recipe.pins_for(chip, kernel, root=pp).items()}
                out.append(Input(f"kernel-{chip}-{kernel}", f"{spec['chip']['out_dir']}/{kernel}",
                                 f"tools/build_kernel.sh {chip} {kernel}", pins=pins))
        path = os.path.join(pp, "chips", chip, "chip.json")
        if os.path.isfile(path):
            with open(path) as fh:
                variants = (json.load(fh).get("u_boot") or {}).get("variants") or {}
            seen = set()
            for _name, v in sorted(variants.items()):
                if not all(isinstance(v.get(k), str) for k in ("pins_file", "loader", "default_dir", "built_by")):
                    continue
                folder = f"{v['default_dir']}/{v['loader']}"
                if folder in seen:
                    continue
                seen.add(folder)
                outputs = locks.read(pp, v["pins_file"])["outputs"][v["loader"]]
                out.append(Input(f"loader-{chip}-{v['loader']}", folder, v["built_by"], pins=file_pins(outputs)))
    pins_file, out_dir, command = H700_LOADER
    for loader, outputs in sorted(locks.read(pp, pins_file)["outputs"].items()):
        if isinstance(outputs, dict):
            out.append(Input(f"loader-h700-{loader}", f"{out_dir}/{loader}", command, pins=file_pins(outputs)))
    return out


def pinned_tree(pp, rel):
    """(files {path: (size, sha256)}, links {path: target}) that a set file (packages, added_links) or a build's
    manifest (install) lists, for check_tree_against."""
    record = locks.read(pp, rel)
    install = record.get("install") or {}
    items = [item for package in record.get("packages") or [] for item in package.get("files") or []]
    items += (record.get("added_links") or []) + (install.get("files") or []) + (install.get("links") or [])
    files = {i["path"]: (i["size"], i["sha256"]) for i in items if "sha256" in i}
    return files, {i["path"]: i.get("link") or i["target"] for i in items if "sha256" not in i}


def file_pins(outputs):
    return {f: o["sha256"] for f, o in outputs.items() if isinstance(o, dict) and "sha256" in o}


def inputs(pp):
    """Every built input, in build order: a build reads only the ones before it."""
    out = [Input(name, folder, f"LIBS_MANIFEST=$PWD/{spec} OUT_ROOT=$PWD/{folder} tools/fetch_debian_set.sh",
                 paths=[f"{folder}/root"], tree=pinned_tree(pp, spec))
           for name, spec, folder in DEBIAN_SETS]
    out += pinned_builds(pp)
    mesa = locks.read(pp, "packages/mesa/pins.json")["install"]
    out.append(Input("mesa", "work/mesa-build/h700", "tools/build_mesa.sh",
                     paths=[mesa["tree"], mesa["tarball"]["path"]],
                     pins={os.path.relpath(mesa["tarball"]["path"], "work/mesa-build/h700"): mesa["tarball"]["sha256"]}))
    out.append(Input("portlibs", "work/portlibs-build/h700", "tools/build_portlibs.sh",
                     paths=["work/portlibs-build/h700/install"],
                     tree=pinned_tree(pp, "manifest/portlibs-build.json")))
    out.append(Input("ports", "work/ports-build/aarch64", "tools/build_ports.sh",
                     paths=["work/ports-build/aarch64/install"],
                     tree=pinned_tree(pp, "manifest/ports-build.json")))
    agent = locks.read(pp, "chips/h700/chip.json")["bluetooth"]["agent"]
    out.append(Input("ppbt-agent", "work/ppbt-agent/out", "tools/build_ppbt_agent.sh", paths=[agent["path"]],
                     pins={os.path.relpath(agent["path"], "work/ppbt-agent/out"): agent["sha256"]}))
    return out


def under_link(pp, folder):
    """The first link on the way from the checkout to folder (folder included), or None."""
    path = pp
    for part in folder.split("/"):
        path = os.path.join(path, part)
        if os.path.islink(path):
            return path
    return None


def menu_steps(menu):
    """(step, shell command, uses Docker) for the menu's out/ inputs, in order."""
    steps = [("sources", "sh scripts/fetch_sources.sh", False),
             ("assets", "python3 -I scripts/stage_assets.py", False),
             ("theme", "python3 -I scripts/build_theme.py", False),
             ("testmedia", "sh tests/make_test_media.sh", False),
             ("media-rk3326", "PLATFORM=rk3326 sh scripts/build_media.sh", True),
             ("media-h700", "PLATFORM=h700 sh scripts/build_media.sh", True),
             ("frontend-rk3326", "PLATFORM=rk3326 sh scripts/frontend.sh build quick", True),
             ("frontend-h700", "PLATFORM=h700 sh scripts/frontend.sh build quick", True)]
    with open(os.path.join(menu, "frontend", "chips", "h700.json")) as fh:
        devices = json.load(fh)["devices"]
    steps += [(f"frontend-h700-{d}", f"PLATFORM=h700 DEVICE={d} sh scripts/frontend.sh build none", False)
              for d in devices]
    return steps


def menu_env(pp, menu):
    env = dict(os.environ, PAPERPLANE_BASE=pp, PAPERPLANE_MENU=menu)
    for k, rel in MENU_ENV.items():
        env[k] = os.path.abspath(env.get(k) or os.path.join(pp, rel))
    return env


class Steps:
    """Runs the steps, each logged to its own file, and keeps the names of those that failed."""

    def __init__(self, logs, lock):
        self.logs, self.lock = logs, lock
        self.failed = []
        os.makedirs(logs, exist_ok=True)

    def run(self, name, command, cwd, env=None, docker=False):
        argv = ["sh", "-c", command]
        if docker and self.lock:
            argv = ["lockf", "-k", self.lock] + argv
        log = os.path.join(self.logs, name + ".log")
        t0 = time.monotonic()
        with open(log, "w") as fh:
            fh.write(f"== {name}: (cd {cwd} && {' '.join(shlex.quote(a) for a in argv)})\n")
            fh.flush()
            rc = subprocess.run(argv, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL).returncode
        secs = time.monotonic() - t0
        say(f"  {name:28} {'ok' if rc == 0 else f'FAILED (exit {rc}, {log})'} {secs:.0f}s")
        if rc:
            self.failed.append(name)
        return rc == 0


def say(text):
    print(text, flush=True)


def prepare_inputs(pp, steps, check_only, dry_run):
    """Builds the inputs that are missing or not pinned. Returns the notes on those left as they are."""
    notes = []
    for inp in inputs(pp):
        state = inp.state(pp)
        if state == "current":
            say(f"  {inp.name:28} current")
            continue
        link = under_link(pp, inp.folder)
        if check_only or link:
            why = f"{inp.folder} is reached through a link ({link})" if link else inp.folder
            notes.append(f"  {inp.name}: {why}: {state}. Build it with: {inp.command}")
            say(notes[-1])
            continue
        if dry_run:
            say(f"  {inp.name:28} {state}: would run {inp.command}")
            continue
        steps.run(inp.name, inp.command, pp, docker=True)
    return notes


def main(argv):
    ap = argparse.ArgumentParser(description="Prepares both checkouts for the full test tiers (see the file's header).")
    ap.add_argument("--menu", default=os.environ.get("PAPERPLANE_MENU") or os.path.join(ROOT, "..", "paperplane-menu"))
    ap.add_argument("--logs", default=os.path.join(ROOT, "work", "prepare-tests"))
    ap.add_argument("--lock", help="run each step that uses Docker under lockf -k LOCK")
    ap.add_argument("--check-inputs", action="store_true", help="build none of PaperPlane's inputs; name those to build")
    ap.add_argument("--dry-run", action="store_true", help="list the steps; run nothing")
    args = ap.parse_args(argv)
    pp, menu = ROOT, os.path.abspath(args.menu)
    if not os.path.isfile(os.path.join(menu, "tests", "suites.json")):
        raise SystemExit(f"prepare_tests: no menu checkout at {menu} (--menu or PAPERPLANE_MENU)")
    t0 = time.monotonic()
    steps = Steps(os.path.abspath(args.logs), args.lock)
    say(f"== PaperPlane's built inputs ({pp})")
    notes = prepare_inputs(pp, steps, args.check_inputs, args.dry_run)
    env = menu_env(pp, menu)
    say(f"== the menu's out/ inputs ({menu})")
    for name, command, docker in menu_steps(menu):
        if args.dry_run:
            say(f"  {name:28} would run {command}")
        else:
            steps.run(name, command, menu, env, docker)
    if args.dry_run:
        return 0
    say("== preflight (full tier)")
    for name, command, cwd in (("preflight-paperplane", "python3 -I tools/run_suites.py --tier full --preflight", pp),
                               ("preflight-menu", "sh tests/run_suites.sh --tier full --preflight", menu)):
        if not steps.run(name, command, cwd, env):
            with open(os.path.join(steps.logs, name + ".log")) as fh:
                sys.stdout.write("".join("    " + line for line in fh.readlines()[1:]))
    ready = not steps.failed and not notes
    say(f"== {'ready' if ready else 'NOT ready: ' + ', '.join(steps.failed + ['inputs'] * bool(notes))} "
        f"({time.monotonic() - t0:.0f}s; logs: {steps.logs})")
    if notes:
        say("Inputs left as they are:\n" + "\n".join(notes))
    settings = " ".join(f"{k}={shlex.quote(env[k])}" for k in MENU_ENV)
    say(f"Full tiers:\n  (cd {shlex.quote(pp)} && python3 -I tools/run_suites.py --tier full)\n"
        f"  (cd {shlex.quote(menu)} && {settings} sh tests/run_suites.sh --tier full)")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
