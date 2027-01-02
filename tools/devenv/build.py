#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/dev build: a device's image, after every input it needs that is missing.

  tools/dev build DEVICE... [paperplane|diag] [tools/make_image.sh's options]
  tools/dev build --all [paperplane|diag] [options]     every folder of devices/
  tools/dev build --inputs [DEVICE...]                  the inputs only (all of them without a DEVICE)
  tools/dev build --list                                the devices

The inputs and their commands are tools/prepare_tests.py's. An input that has a pinned hash is built again when it is
not the pinned build, and compared with its lock after the build. --candidate is added for a device whose default.json
has no default yet. Logs: work/dev-build/<step>.log."""
import json
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import prepare_tests  # noqa: E402

LOGS = os.path.join(ROOT, "work", "dev-build")
# What a step says when the kernel's arm64 registration went away under it (tools/devenv/lib.sh, dev_guard).
LOST = re.compile(r"exec format error", re.I)
VALUED = {"--rebuild", "--frontend", "--test", "--dev-version", "--update-url", "--out"}


def say(text):
    print(text, flush=True)


def load(*parts):
    with open(os.path.join(ROOT, *parts)) as fh:
        return json.load(fh)


def devices():
    base = os.path.join(ROOT, "devices")
    return sorted(d for d in os.listdir(base) if os.path.isfile(os.path.join(base, d, "device.json")))


def step(name, argv, cwd=ROOT, env=None, show=False):
    """One logged step; again (twice at most) if the arm64 emulation was lost while it ran."""
    os.makedirs(LOGS, exist_ok=True)
    log = os.path.join(LOGS, name + ".log")
    for attempt in range(3):
        t0 = time.monotonic()
        with open(log, "w") as fh:
            fh.write(f"== {name}: {argv}\n")
            fh.flush()
            with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT) as p:
                for line in p.stdout:
                    fh.write(line.decode("utf-8", "replace"))
                    fh.flush()
                    if show:
                        sys.stdout.write("    " + line.decode("utf-8", "replace"))
                        sys.stdout.flush()
            rc = p.returncode
        secs = time.monotonic() - t0
        if rc == 0:
            say(f"  {name:28} built in {secs:.0f}s")
            return True
        with open(log) as fh:
            text = fh.read()
        if not LOST.search(text) or attempt == 2:
            break
        say(f"  {name:28} arm64 emulation was lost while it ran (another WSL distro started or stopped): again")
    say(f"  {name:28} FAILED (exit {rc}, {secs:.0f}s). The end of {log}:")
    say("".join("    " + line + "\n" for line in text.splitlines()[-25:]))
    return False


def build_inputs(chips):
    """Every missing input the chips' images read. A kernel's and a loader's names carry their chip; the rest is
    shared."""
    others = {c for c in os.listdir(os.path.join(ROOT, "chips")) if c not in chips}
    checked = []
    for inp in prepare_tests.inputs(ROOT):
        if any(inp.name.startswith((f"kernel-{c}-", f"loader-{c}-")) for c in others):
            continue
        state = inp.state(ROOT)
        if state == "current":
            say(f"  {inp.name:28} {'is the locked build' if inp.pins else 'is there'}")
        else:
            link = prepare_tests.under_link(ROOT, inp.folder)
            if link:
                say(f"  {inp.name:28} {state}, and {link} is a link: never built into. Build it there: {inp.command}")
                return False
            say(f"  {inp.name:28} {state}: building")
            if not step(inp.name, ["sh", "-c", inp.command]):
                return False
        if inp.pins:
            checked.append(inp)
    return compare(checked)


def compare(checked):
    """Says how each built part compares with its lock."""
    bad = [i.name for i in checked if i.state(ROOT) != "current"]
    say(f"Compared with their locks: {len(checked) - len(bad)} of {len(checked)} built inputs are byte for byte the "
        f"locked builds{'; DIFFERENT: ' + ', '.join(bad) if bad else ''}.")
    if bad:
        say("The image builder refuses a part that differs from its lock. A part whose source was changed needs its "
            "lock updated too (docs/building.md).")
    return not bad


def menu_parts(menu, chips):
    """The menu's own inputs (its out/ folder), without the test media and the frontends make_image.sh builds."""
    env = prepare_tests.menu_env(ROOT, menu)
    wanted = {"sources", "assets", "theme"} | {f"media-{c}" for c in chips}
    return all(step("menu-" + name, ["sh", "-c", command], menu, env)
               for name, command, _docker in prepare_tests.menu_steps(menu) if name in wanted)


def build_packages(chips, menu):
    """The packages the chips' images read that are not in the build cache, one step each. The image builder and the
    menu would build them as well, but without a word for many minutes. Only the menu's packages have a variant for
    each chip (NAME:CHIP)."""
    pkg = [sys.executable, "-I", os.path.join(ROOT, "tools", "pkg.py")]
    listed = subprocess.run([*pkg, "list"], cwd=ROOT, stdout=subprocess.PIPE, text=True, check=True).stdout
    names = [line.split()[0] for line in listed.splitlines() if not line.endswith(" cached")]
    names = [n for n in names if ":" not in n or (menu and n.split(":")[1] in chips)]
    if names:
        say(f"== {len(names)} packages")
    return all(step("package-" + n.replace(":", "-"), [*pkg, "build", n]) for n in names)


def packages():
    """The locks of every package in the build cache."""
    p = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "pkg.py"), "check"], cwd=ROOT,
                       capture_output=True, text=True)
    lines = (p.stdout + p.stderr).strip().splitlines()
    pinned = [x for x in lines if x.endswith(" as pinned") and not x.endswith(" NOT as pinned")]
    absent = [x for x in lines if x.endswith(" not in the build cache")]
    say(f"Packages: {len(pinned)} built ones are byte for byte their pins, {len(absent)} are not built yet.")
    for line in lines:
        if line not in pinned and line not in absent:
            say("    " + line)


def candidate(device, options):
    """The options with --candidate, when the device has only a candidate pair."""
    spec = load("devices", device, "default.json")
    if spec.get("default") or not spec.get("candidate") or "--candidate" in options or "--test" in options:
        return options
    say(f"note: devices/{device}/default.json names no default yet, only a candidate: building with --candidate")
    return options + ["--candidate"]


def main(argv):
    if not argv or "-h" in argv or "--help" in argv:
        say(__doc__)
        return 0 if argv else 2
    known, chosen, options, kind = devices(), [], [], "paperplane"
    every = only_inputs = False
    args = iter(argv)
    for a in args:
        if a == "--all":
            every = True
        elif a == "--inputs":
            only_inputs = True
        elif a == "--list":
            for d in known:
                spec = load("devices", d, "default.json")
                say(f"{d:16} {load('devices', d, 'device.json')['chip']:8} "
                    f"{'default' if spec.get('default') else 'candidate only'}")
            return 0
        elif a in VALUED:
            options += [a, next(args, "")]
        elif a.startswith("-"):
            options.append(a)
        elif a in ("paperplane", "diag"):
            kind = a
        elif a in known:
            chosen.append(a)
        else:
            say(f"tools/dev build: no devices/{a}. The devices: {' '.join(known)}")
            return 2
    if every or (only_inputs and not chosen):
        chosen = known
    if not chosen:
        say("tools/dev build: which device? " + " ".join(known))
        return 2
    if "--out" in options and len(chosen) > 1:
        say("tools/dev build: --out takes one device")
        return 2
    chips = {load("devices", d, "device.json")["chip"] for d in chosen}

    menu = os.path.abspath(os.environ.get("PAPERPLANE_MENU") or os.path.join(ROOT, "..", "paperplane-menu"))
    needs_menu = kind == "paperplane" and "--frontend" not in options and not only_inputs
    if needs_menu and not os.path.isfile(os.path.join(menu, "scripts", "frontend.sh")):
        say(f"tools/dev build: no menu checkout at {menu} (PAPERPLANE_MENU)")
        return 1
    say(f"== the inputs of {', '.join(sorted(chips))}")
    if not build_inputs(chips):
        return 1
    if only_inputs:
        return 0
    if not build_packages(chips, needs_menu):
        return 1
    if needs_menu:
        say(f"== the menu's parts ({menu})")
        if not menu_parts(menu, chips):
            return 1
    failed, images, packed = [], [], set()
    for d in chosen:
        say(f"== {d}")
        argv = ["sh", "tools/make_image.sh", "--device", d, kind] + candidate(d, options)
        chip = load("devices", d, "device.json")["chip"]
        if needs_menu and chip in packed and "--rebuild" not in options:
            # The menu's programs are the same for every device of a chip: only what is stale is built again.
            argv += ["--rebuild", "none"]
        if step(f"image-{d}", argv, show=len(chosen) == 1):
            with open(os.path.join(LOGS, f"image-{d}.log")) as fh:
                images += [(d, m) for m in re.findall(r"^Image:   (\S+)$\n^SHA-256: (\S+)$", fh.read(), re.M)]
            packed.add(chip)
        else:
            failed.append(d)
    packages()
    for d, (path, sha) in images:
        say(f"{d}: {path}\n  SHA-256 {sha}")
    key = os.environ.get("PP_SS_ENV") or os.path.expanduser("~/.config/paperplane/screenscraper.env")
    if images and kind == "paperplane" and not os.path.isfile(key):
        say("These images differ from a release's: the releases' menu has the Scraper, which needs a ScreenScraper "
            "developer key at build time (docs/building.md). Every other part can be compared by its lock, as above.")
    if failed:
        say(f"FAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
