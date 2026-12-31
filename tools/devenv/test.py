#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/dev test: the test tiers of both repositories, with the failures already explained told apart from new ones.

  tools/dev test [fast|full] [--repo paperplane|menu] [tools/run_suites.py's options]
  tools/dev test prepare                        only builds what the tiers read (tools/prepare_tests.py)

What the chosen tests read and is not built yet is built first, which takes hours the first time.
Without --repo both repositories run, one after the other; --only and the like go with --repo. A failure listed in
tools/devenv/known-failures.json (each with its cause) is printed as KNOWN and does not fail the run; any other does,
and so does a listed one that fails in another way. Time limits are six times as long on an x86-64 computer, where
arm64 programs are emulated (--limit-scale). A job with a new failure runs again by itself; the run still fails."""
import glob
import json
import os
import platform
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import prepare_tests  # noqa: E402

FAILED = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^)]*)\)", re.M)
LOST = re.compile(r"exec format error", re.I)
FLAKY = "passed by itself afterwards: a race or a time limit"


def say(text):
    print(text, flush=True)


def known_failures(path=os.path.join(HERE, "known-failures.json"), machine=None):
    """The entries for this computer, one per test: those with no "machine", or this one's."""
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine or platform.machine(), machine or platform.machine())
    with open(path) as fh:
        entries = [{**e, **one} for e in json.load(fh)["failures"]
                   for one in ([{"test": t, "match": m} for t, m in e["tests"].items()] if "tests" in e else [{}])]
    return [e for e in entries if e.get("machine", machine) == machine]


def failures(log):
    """{test: its reports, one per subtest} of a job's log, or {"*": [the log]} for a job that names no failed test."""
    marks = list(FAILED.finditer(log))
    out = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(log)
        cls = m.group(2).split(".")
        name = m.group(1) if m.group(1) != "setUpClass" else f"{cls[-1]}.setUpClass"
        out.setdefault(name, []).append(log[m.start():end])
    return out or {"*": [log]}


def classify(repo, job, status, log, entries):
    """[(test, the known entry or None)] for a failed job. A job past its time limit is never known."""
    base = re.sub(r"\.\d+$", "", job)
    entries = [e for e in entries if e["repo"] == repo and re.fullmatch(e["job"], base)]
    if status == "TIMEOUT":
        return [("(time limit)", None)]
    return [(test, next((e for e in entries if e["test"] == test and all(re.search(e["match"], t) for t in reports)), None))
            for test, reports in failures(log).items()]


def as_user():
    """subprocess's arguments to run as the user who started tools/dev, with Docker's group. The menu's tests rely on
    read-only files, and for root, the container's own user, no file is read-only. PaperPlane's tests stay root's: their
    containers write as root into folders that the test then writes to as well (a Mac's Docker gives the files to the
    user)."""
    uid, gid = os.environ.get("PP_DEV_UID"), os.environ.get("PP_DEV_GID")
    if os.geteuid() or not uid or uid == "0":
        return {}
    return {"user": int(uid), "group": int(gid), "extra_groups": [os.stat("/var/run/docker.sock").st_gid]}


def hand_over(menu):
    """What this run has built so far is root's: the menu's jobs, which replace some of it, run as the user."""
    who = as_user()
    if who:
        subprocess.run(["find", menu, "-xdev", "!", "-uid", str(who["user"]),
                        "-exec", "chown", "-h", f"{who['user']}:{who['group']}", "{}", "+"])


def pull_images():
    """The arm64 images the tests run with --pull=never and skip without: nothing else in the repository pulls them."""
    folder, images = os.path.join(ROOT, "tests", "behaviour"), set()
    for name in sorted(os.listdir(folder)):
        if name.endswith(".py"):
            with open(os.path.join(folder, name)) as fh:
                images.update(re.findall(r'^TEST_BASE_IMAGE = "(\S+@sha256:[0-9a-f]{64})"$', fh.read(), re.M))
    for image in sorted(images):
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            say(f"== pulling the tests' image {image.split('@')[0]}")
            if subprocess.run(["docker", "pull", "-q", "--platform", "linux/arm64", image]).returncode:
                say("note: it could not be pulled: the tests that run in it skip")


def sdk_images(folders):
    """The SDK images the tests ask for only by name, and fail or skip without. A build makes them, but after
    tools/dev clean the packages come from the cache, and nothing is built."""
    images = set()
    for folder in folders:
        for path in glob.glob(os.path.join(folder, "tests", "**", "test_*.py"), recursive=True):
            with open(path, encoding="utf-8") as fh:
                images.update(re.findall(r'"sdk\.py"\), "tag", "(\w+)"(?:, "(\w+)")?\]', fh.read()))
    for image in sorted(images):
        if subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "image", *filter(None, image)],
                          stdout=subprocess.DEVNULL).returncode:
            say(f"note: the SDK image {' '.join(image).strip()} could not be made: the tests that need it fail or skip")


def packages():
    """The jobs build the packages they lack within their time limits: too short for that under emulation."""
    pkg = [sys.executable, "-I", os.path.join(ROOT, "tools", "pkg.py")]
    listed = subprocess.run([*pkg, "list"], cwd=ROOT, stdout=subprocess.PIPE, text=True, check=True).stdout
    names = [line.split()[0] for line in listed.splitlines()]
    done = subprocess.run([*pkg, "build", *names], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    if done.returncode:
        say(done.stdout)
    return done.returncode


def prepare(options=()):
    rc = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "prepare_tests.py"), *options],
                        cwd=ROOT).returncode
    return rc if rc or options else packages()


def lacks_inputs(folder, env, options):
    """Whether a built input is missing that the chosen jobs read, also one without which they only skip tests."""
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "run_suites.py"), "--repo", folder, *options,
                        "--preflight"], cwd=folder, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    return "preflight: built inputs missing" in r.stderr


def stale_inputs():
    """Whether a built input is not the one that is pinned now, or not there: after an update of the checkout, a new
    loader is missing and no job of the tier may say that it reads it."""
    return any(i.state(ROOT) in ("not pinned", "missing") for i in prepare_tests.inputs(ROOT))


def menu_media(menu, env):
    """Builds the menu's media helpers that are older than its source: the full tier's tests run them, and its own
    preflight only sees whether they are there."""
    steps = prepare_tests.Steps(os.path.join(ROOT, "work", "prepare-tests"), None)
    for name, command, _docker in prepare_tests.menu_steps(menu):
        if name.startswith("media-") and subprocess.run(
                [sys.executable, "-I", "scripts/buildstamp.py", "check", name], cwd=menu, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            steps.run(name, "sh scripts/fetch_sources.sh && " + command, menu, env)
    return len(steps.failed)


def core_files(folder):
    """What QEMU writes into the checkout for each emulated program that a test makes crash."""
    return set(glob.glob(os.path.join(glob.escape(folder), "qemu_*.core")))


def limit_scale(options):
    return options[options.index("--limit-scale") + 1] if "--limit-scale" in options else "1"


def failed(repo, out, entries):
    """[(job, test, the known entry or None, why)] from the summary and the logs of a run."""
    found = []
    with open(os.path.join(out, "summary.txt")) as fh:
        lines = fh.readlines()
    flaky = {line.split()[1] for line in lines if line.startswith("FLAKY ")}
    for line in lines:
        m = re.match(r"(?:prepare )?(\S+) rc=(\S+) ", line)
        if not m or m.group(2) == "0":
            continue
        job, status = m.groups()
        with open(os.path.join(out, job + ".log"), errors="replace") as log_file:
            log = log_file.read()
        why = ("arm64 emulation was lost while it ran (another WSL distro started or stopped): run it again"
               if LOST.search(log) else FLAKY if job in flaky else "")
        found += [(job, test, entry, why) for test, entry in classify(repo, job, status, log, entries)]
    return found


def run(repo, folder, env, options, entries):
    """One repository's tier: (exit status of the runner, new failures, known failures)."""
    with open(os.path.join(folder, "tests", "suites.json")) as fh:
        spec = json.load(fh)
    tier = options[options.index("--tier") + 1]
    if "--out" in options:
        out = os.path.abspath(options[options.index("--out") + 1])
    else:
        out = os.path.join(folder, spec.get("out", "out/suites"), tier)
    if "-j" not in options:
        # Emulated jobs keep a processor busy each.
        options = options + ["-j", str(max(1, min(spec.get("j", 8), (os.cpu_count() or 2) * 3 // 4)))]
    if "--limit-scale" not in options and platform.machine() in ("x86_64", "amd64"):
        options = options + ["--limit-scale", "6"]
    summary = os.path.join(out, "summary.txt")
    if os.path.exists(summary):
        os.remove(summary)
    say(f"== {repo}: {tier} tier (logs: {out})")

    def suites(args):
        return subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "run_suites.py"), "--repo", folder,
                               *args], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              **(as_user() if repo == "menu" else {})).returncode
    rc = suites(options)
    if rc == 0 or not os.path.exists(summary):
        return rc, [], []
    found = failed(repo, out, entries)
    new, known = [f for f in found if not f[2]], [f for f in found if f[2]]
    # Not --recheck, which also repeats the known failures: under emulation those take many minutes.
    again = {job for job, _test, _entry, why in new if not why}
    jobs = {j["name"] for j in spec["jobs"]}
    passed = set()
    for job in sorted(again):
        base = job if job in jobs else re.sub(r"\.\d+$", "", job)
        if "--recheck" not in options and "--repeat" not in options and base in jobs:
            say(f"== {repo}: {base} again, by itself")
            second = os.path.join(out, "again", base)
            if os.path.exists(os.path.join(second, "summary.txt")):
                os.remove(os.path.join(second, "summary.txt"))
            status = suites(["--tier", tier, "--only", base, "--no-prepare", "--limit-scale", limit_scale(options),
                             "--out", second])
            left = failed(repo, second, entries) if os.path.exists(os.path.join(second, "summary.txt")) else []
            # What is known fails again; the rest is what counts.
            if status == 0 or left and all(entry for _job, _test, entry, _why in left):
                passed.add(job)
    new = [(job, test, entry, FLAKY if job in passed else why) for job, test, entry, why in new]
    if not new and not known:
        new.append(("(the run)", f"exit {rc}", None, ""))
    return rc, new, known


def main(argv):
    if "-h" in argv or "--help" in argv:
        say(__doc__)
        return 0
    if argv[:1] == ["prepare"]:
        return prepare(argv[1:])
    options, repos = list(argv), ["paperplane", "menu"]
    tier = options.pop(0) if options[:1] in (["fast"], ["full"]) else "fast"
    if options and not options[0].startswith("-"):
        say(__doc__)
        return 2
    if "--repo" in options:
        i = options.index("--repo")
        repos = options[i + 1:i + 2]
        del options[i:i + 2]
        if repos not in (["paperplane"], ["menu"]):
            say(__doc__)
            return 2
    elif "--only" in options:
        repos = ["paperplane"]
    menu = os.path.abspath(os.environ.get("PAPERPLANE_MENU") or os.path.join(ROOT, "..", "paperplane-menu"))
    if "menu" in repos and not os.path.isfile(os.path.join(menu, "tests", "suites.json")):
        say(f"tools/dev test: no menu checkout at {menu} (PAPERPLANE_MENU, or --repo paperplane)")
        return 2
    env, entries = prepare_tests.menu_env(ROOT, menu), known_failures()
    folders = {"paperplane": ROOT, "menu": menu}
    if not {"--list", "--preflight", "--no-preflight"} & set(options):
        if any(lacks_inputs(folders[repo], env, ["--tier", tier, *options]) for repo in repos) or (
                "--only" not in options and stale_inputs()):
            say("== building what the tests read and is missing or old; the first time takes hours (logs: "
                "work/prepare-tests)")
            rc = prepare()
        else:
            rc = 0 if "--only" in options else packages()
        if not rc and tier == "full" and "menu" in repos:
            rc = menu_media(menu, env)
        if rc:
            say("== the tests were not run: something they read could not be built (above)")
            return 1
        sdk_images([folders[repo] for repo in repos])
        if "paperplane" in repos:
            pull_images()
    bad = False
    for repo in repos:
        if repo == "menu":
            hand_over(menu)
        before = core_files(folders[repo])
        rc, new, known = run(repo, folders[repo], env, ["--tier", tier, *options], entries)
        for path in core_files(folders[repo]) - before:
            os.remove(path)
        for job, test, entry, _why in known:
            say(f"KNOWN {repo} {job} {test}: {entry['reason']}")
        for job, test, _entry, why in new:
            say(f"NEW   {repo} {job} {test}" + (f": {why}" if why else ""))
        say(f"== {repo}: " + ("passed" if rc == 0 else "NOT RUN" if not (new or known) else
                               f"{len(new)} new failures, {len(known)} known ones"))
        bad = bad or bool(new) or (rc != 0 and not known)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
