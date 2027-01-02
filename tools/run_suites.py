#!/usr/bin/env python3
"""Runs a repository's test suites by tier, in parallel: PaperPlane's own and the menu's (its
tests/run_suites.sh calls this file). The jobs are in the repository's tests/suites.json.

  python3 -I tools/run_suites.py --tier fast        every change (about 1 minute)
  python3 -I tools/run_suites.py --tier full        before a commit (the fast tier's jobs too)
  python3 -I tools/run_suites.py --tier full --only test_wifi,test_xfer
  python3 -I tools/run_suites.py --tier full --layer unit       one layer's jobs (unit, behaviour, integration, golden)
  python3 -I tools/run_suites.py --only NAME   a "manual" job (tier "manual"): only when named
  python3 -I tools/run_suites.py --tier full --no-alone    the timing jobs left out, for a check beside other
                                                           work (a build); run them later by --only on a quiet host
  options: --repo DIR (default: this checkout); -j N (jobs at once; default suites.json's "j", else 8);
  --out DIR (the logs; default suites.json's "out", else out/suites, then the tier); --list (the jobs only)

The tier's "prepare" steps run first, all at once; then the jobs, longest first by the last run's times, at most -j at
once. A job with "shards": N runs as N processes that share out its test classes by time. Logs: <out>/<name>.log,
<out>/summary.txt (one line a job) and <out>/times.json. Exit status 0 only if every step and job passed.

suites.json: {"prepare": [step...], "jobs": [job...]}, optional "j" and "out". A step or job has "name" and "argv" (run
from the repository's root), and optionally "env" ({repo}, {base} and {out} expand), "tier" (fast, full or manual),
"layer", "unittest", "shards", "fast_shards", "full_only", "exclude", "lock" (jobs with the same lock never run at
once), "alone" (runs with no other job: the timing tests, and a test that needs the Docker VM's kernel to itself, as
test_update_fat's case that no other container's sync(2) may flush) and "slots" (how many of -j it takes).

A step or job may also have "limit" (seconds: a few times its usual time; past it the job is ended as TIMEOUT,
with its processes and its Docker containers), "needs" and "uses" (names of "inputs"). "inputs" (top level):
{"name": {"paths": [...], "build": "the command that makes them"}}, the built files that are not in git and that no
prepare step makes; a path is relative to the repository and may name an environment variable ($NAME). Before
anything runs, the preflight checks the selected steps' and jobs' inputs: a missing "needs" input stops the run at
once (exit status 3), listing each missing path and its build command; a missing "uses" input only warns (its tests
skip), or stops the run too with PP_TEST_NEED_BUILDS=1.

  --preflight      the preflight only;  --no-preflight   none
  --no-prepare     the tier's prepare steps left out: with --only, for jobs that do not read what they build
  --fail-fast      the first failed or timed-out step or job stops the run: the running ones are ended (STOPPED),
                   the rest not started, and the failed one's log tail is printed
  --limit-scale F  every "limit" times F (0: no limits), for a slow or busy host
  --repeat N       the run N times in a row (each round's logs in <out>/round-K), stopping at the first failed round:
                   a tier that passes once can still hold a race
  --recheck        after a failed run, each failed or timed-out job again by itself; one that passes then is reported
                   FLAKY (summary.txt, progress.txt and a banner): it failed under the run's load and not alone, so
                   a race or a time limit is in it or in the code it tests. The run's exit status stays 1: a rerun that
                   passes is not a result.

Each step's and job's result line is printed as it ends and appended to <out>/progress.txt (a watcher can tail it).

Every job runs in a session of its own, and every process it started ends with it (Tracker). Its Docker containers
too: the job's PATH starts with a docker wrapper that labels every container it creates with the job (LABEL), and
those still running when the job ends, or when it is ended, are stopped (never removed or pruned)."""
import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TIERS = ("fast", "full")
LAYERS = ("unit", "behaviour", "integration", "golden")


def expand(value, repo, out=""):
    return value.replace("{repo}", repo).replace("{base}", BASE).replace("{out}", out)


def load(repo):
    with open(os.path.join(repo, "tests", "suites.json")) as fh:
        spec = json.load(fh)
    inputs = spec.setdefault("inputs", {})
    for name, inp in inputs.items():
        if not inp.get("paths") or not inp.get("build"):
            raise SystemExit(f"run_suites: input {name}: needs \"paths\" and \"build\"")
    for item in spec.get("prepare", []) + spec["jobs"]:
        if item.get("tier", "full") not in TIERS + ("manual",):
            raise SystemExit(f"run_suites: {item['name']}: tier must be fast, full or manual")
        for name in item.get("needs", []) + item.get("uses", []):
            if name not in inputs:
                raise SystemExit(f"run_suites: {item['name']}: no input {name!r} in \"inputs\"")
        if "limit" in item and not (isinstance(item["limit"], (int, float)) and item["limit"] > 0):
            raise SystemExit(f"run_suites: {item['name']}: limit must be a number of seconds")
    return spec


# ---- the preflight: the built inputs the selected steps and jobs read ----

VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


def input_path(path, repo):
    """The path made absolute (None if it names an environment variable that is not set) and the unset names."""
    unset = [v for v in VAR.findall(path) if not os.environ.get(v)]
    if unset:
        return None, unset
    return os.path.join(repo, os.path.expandvars(expand(path, repo))), []


def preflight(spec, repo, items):
    """[(input name, kind, [missing path or unset variable], [step or job names])] for the inputs of items that are
    missing. kind is "needs" or "uses"; with PP_TEST_NEED_BUILDS=1 every input counts as "needs"."""
    strict = os.environ.get("PP_TEST_NEED_BUILDS") == "1"
    wanted = {}
    for item in items:
        for kind in ("needs", "uses"):
            for name in item.get(kind, []):
                was, users = wanted.get(name, ("uses", []))
                hard = strict or kind == "needs" or was == "needs"
                wanted[name] = ("needs" if hard else "uses", users + [item["name"]])
    missing = []
    for name, (kind, users) in wanted.items():
        gone = []
        for path in spec["inputs"][name]["paths"]:
            full, unset = input_path(path, repo)
            if unset:
                gone += [f"{path} (${v} is not set)" for v in unset]
            elif not os.path.exists(full):
                gone.append(path)
        if gone:
            missing.append((name, kind, gone, sorted(set(users))))
    return missing


def preflight_report(spec, missing):
    lines = []
    for kind, head in (("needs", "missing, the run cannot pass without them"),
                       ("uses", "missing, the tests that read them skip")):
        group = [m for m in missing if m[1] == kind]
        if group:
            lines.append(f"run_suites: preflight: built inputs {head}:")
        for name, _, gone, users in group:
            lines.append(f"  {name} (for {', '.join(users)})")
            lines += [f"    missing: {path}" for path in gone]
            lines.append(f"    build:   {spec['inputs'][name]['build']}")
    return "\n".join(lines)


def in_tier(item, tier, only=()):
    if item.get("tier", "full") == "manual":
        return item["name"] in only
    return TIERS.index(item.get("tier", "full")) <= TIERS.index(tier)


def layer_of(item):
    """The job's test layer: its "layer", else the tests/<layer>/ folder its argv names, else None."""
    if item.get("layer"):
        return item["layer"]
    for a in item.get("argv", []):
        parts = a.replace("\\", "/").split("/")
        if len(parts) >= 3 and parts[0] == "tests" and parts[1] in LAYERS:
            return parts[1]
    return None


# ---- one shard of a unittest file: its classes shared out by the last run's times, else by test count ----

def tests_of(suite, out):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            tests_of(t, out)
        else:
            out.append(t)
    return out


def test_key(t):
    return type(t).__qualname__ + "." + t._testMethodName


def run_shard(path, k, n, weights_path, split, skip=""):
    sys.path.insert(0, os.path.dirname(os.path.abspath(path)))
    name = os.path.splitext(os.path.basename(path))[0]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    left_out = set(filter(None, skip.split(",")))
    tests = [t for t in tests_of(unittest.defaultTestLoader.loadTestsFromModule(mod), [])
             if type(t).__qualname__ not in left_out and test_key(t) not in left_out]
    secs = {}
    if weights_path and os.path.exists(weights_path):
        with open(weights_path) as fh:
            secs = json.load(fh).get("tests", {}).get(name, {})
    # The units shared out: whole classes (their setUpClass runs once), or with "split": "tests" single tests (a
    # class's set-up then runs in each shard that has any of its tests). A unit's weight: its tests' last times, 1 s
    # for a test without one.
    units = {}
    for t in tests:
        units.setdefault(test_key(t) if split == "tests" else type(t).__qualname__, []).append(t)
    weight = {u: sum(secs.get(test_key(t), 1.0) for t in ts) for u, ts in units.items()}
    load_of = [0.0] * n
    picked = []
    # Heaviest unit first, each to the shard with the least so far: the same split in every shard process.
    for u in sorted(units, key=lambda u: (-weight[u], u)):
        i = min(range(n), key=lambda j: (load_of[j], j))
        load_of[i] += weight[u]
        if i == k:
            picked += units[u]
    # In the file's own order, so that a class's tests run together and its set-up runs once in this shard.
    order = {id(t): i for i, t in enumerate(tests)}
    mine = unittest.TestSuite(sorted(picked, key=lambda t: order[id(t)]))
    print(f"shard {k + 1} of {n}: {mine.countTestCases()} tests"
          + (f" (left out: {', '.join(sorted(left_out))})" if left_out else ""), flush=True)
    result = unittest.TextTestRunner(verbosity=1, durations=0).run(mine)
    return 0 if result.wasSuccessful() else 1


# ---- every process a job starts ends with it ----

SCAN_LOG = os.environ.get("PP_RUN_SUITES_SCAN_LOG")


class Tracker:
    """Watches the process table (one `ps` every POLL_S for all jobs) and keeps, for each running job, every
    process descended from it, with its start time. A process whose parent ended is still known by the time
    it was seen under the job: a stand-in that outlives its test (reparented to launchd, in a session of its
    own, or deaf to SIGTERM) is ended with its job. Jobs start in a session of their own as well, so even a
    process born and orphaned between two polls is ended with the job's process group."""
    POLL_S = 0.5

    def __init__(self):
        self.lock = threading.Lock()
        self.roots = {}  # job pid -> {pid: start time}
        self.thread = None

    @staticmethod
    def table():
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,lstart="], capture_output=True, text=True).stdout
        rows = {}
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) == 4 and parts[0].isdigit():
                rows[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3].strip())
        return rows

    def scan(self):
        t = time.time()
        rows = self.table()
        if SCAN_LOG:  # when each look began, so that a test's stand-in can wait for one that saw its children
            with open(SCAN_LOG, "a") as fh:
                fh.write(f"{t}\n")
        with self.lock:
            for root, seen in self.roots.items():
                grew = True
                while grew:
                    grew = False
                    for pid, (ppid, pgid, start) in rows.items():
                        if pid in seen or pid == root:
                            continue
                        if ppid == root or pgid == root or (ppid in seen and seen[ppid] == rows.get(ppid, (0, 0, ""))[2]):
                            seen[pid] = start
                            grew = True
        return rows

    def loop(self):
        while True:
            with self.lock:
                if not self.roots:
                    self.thread = None
                    return
            self.scan()
            time.sleep(self.POLL_S)

    def add(self, root):
        with self.lock:
            self.roots[root] = {}
            if self.thread is None:
                self.thread = threading.Thread(target=self.loop, daemon=True)
                self.thread.start()

    def end(self, root, tmpdir=None):
        """After the job's own process has exited: ends what it left behind. Returns their commands. Besides
        what the tracker saw, any process whose command line names the job's own TMPDIR: the stand-ins tests
        write there and run from there, however they detached (between two polls, in a group of their own)."""
        rows = self.scan()
        with self.lock:
            seen = self.roots.pop(root, {})
        left = [pid for pid, start in seen.items() if pid in rows and rows[pid][2] == start]
        left += [pid for pid, (ppid, pgid, start) in rows.items() if pgid == root and pid not in left]
        names = {}
        groups = set()
        if tmpdir:
            marks = {tmpdir.rstrip("/"), os.path.realpath(tmpdir)}
            out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
            found = []
            for line in out.splitlines():
                pid, _, cmd = line.strip().partition(" ")
                if pid.isdigit() and int(pid) != os.getpid() and any(m in cmd for m in marks):
                    found.append(int(pid))
                    names[int(pid)] = f"{pid} {cmd.strip()[:400]}"
            # Their children (a stand-in's own sleep names no path) and their process groups go with them.
            mine = os.getpgid(0)
            grew = True
            while grew:
                grew = False
                for pid, (ppid, pgid, start) in rows.items():
                    if ppid in found and pid not in found:
                        found.append(pid)
                        grew = True
            for pid in found:
                if pid in rows and rows[pid][1] not in (mine, 0, 1):
                    groups.add(rows[pid][1])
                if pid not in left:
                    left.append(pid)
        for pid in left:  # named first: the group kill below ends most of them
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            if cmd:
                names[pid] = f"{pid} {cmd[:400]}"
        for group in {root} | groups:
            try:
                os.killpg(group, 9)
            except OSError:
                pass
        for pid in names:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        return list(names.values())

    def commands(self, root):
        """The command lines of the job's processes now running (its own first)."""
        self.scan()
        with self.lock:
            pids = [root] + list(self.roots.get(root, {}))
        r = subprocess.run(["ps", "-o", "command=", "-p", ",".join(map(str, pids))], capture_output=True, text=True)
        return r.stdout.splitlines()


TRACKER = Tracker()


# ---- the jobs' Docker containers ----

LABEL = "org.paperplane.run-suites.job"
DOCKER = shutil.which("docker")
# The job's docker: labels each container it creates (docker run, create, container run, container create) with the
# job, and marks the job as one that used Docker. Global options before the command pass through unlabelled.
WRAPPER = """#!/bin/sh
: > {used}
case ${{1:-}} in
run | create) c=$1; shift; exec {docker} "$c" --label {label} "$@" ;;
container) case ${{2:-}} in run | create) c=$2; shift 2; exec {docker} container "$c" --label {label} "$@" ;; esac ;;
esac
exec {docker} "$@"
"""
NAMED = re.compile(r"(?:^|\s)--name(?:=|\s+)([A-Za-z0-9][A-Za-z0-9_.-]*)")


def containers(label, names=()):
    """The IDs of the running containers with the job's label or one of the names."""
    ids = set()
    for f in [f"label={LABEL}={label}"] + [f"name=^/?{re.escape(n)}$" for n in names]:
        try:
            r = subprocess.run([DOCKER, "ps", "-q", "--filter", f], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        ids.update(r.stdout.split())
    return sorted(ids)


def stop_containers(ids):
    """docker stop: SIGTERM, then SIGKILL after 2 s. A container started with --rm goes away with it."""
    if ids:
        try:
            subprocess.run([DOCKER, "stop", "-t", "2", *ids], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            pass


# ---- the jobs ----

class Job:
    def __init__(self, item, repo, out, shard=None, skip=""):
        self.item, self.repo, self.shard, self.skip, self.out = item, repo, shard, skip, out
        self.name = item["name"] + (f".{shard[0] + 1}" if shard and shard[1] > 1 else "")
        self.log = os.path.join(out, self.name + ".log")
        self.slots = item.get("slots", 1)
        self.alone = item.get("alone", False)
        self.lock = item.get("lock")
        self.limit = None
        self.rc = self.secs = None
        self.ended_as = None  # "TIMEOUT" (past its limit) or "STOPPED" (--fail-fast, or the runner was stopped)
        self.leftover = []
        self.stopped = []  # the containers stopped

    def argv(self, weights):
        argv = [expand(a, self.repo) for a in self.item["argv"]]
        if self.shard:
            k, n = self.shard
            return [sys.executable, "-I", os.path.abspath(__file__), "--shard", argv[-1], str(k), str(n),
                    self.item.get("split", "classes"), weights, self.skip]
        if self.item.get("unittest"):
            argv += ["--durations", "0"]
        return argv

    def run(self, weights):
        env = dict(os.environ)
        env.update({k: expand(v, self.repo, self.out) for k, v in self.item.get("env", {}).items()})
        # The job's own temporary folder: its tests' temp files, stand-ins included, live there (Tracker.end).
        tmpdir = tempfile.mkdtemp(prefix="pps-" + "".join(c if c.isalnum() else "-" for c in self.name)[:24] + "-")
        env["TMPDIR"] = tmpdir + "/"
        label = f"{os.getpid()}.{os.path.basename(tmpdir)}"
        used = os.path.join(tmpdir, ".run-suites-bin", "used")
        if DOCKER:
            os.mkdir(os.path.dirname(used))
            wrapper = os.path.join(os.path.dirname(used), "docker")
            with open(wrapper, "w") as fh:
                fh.write(WRAPPER.format(docker=shlex.quote(DOCKER), label=shlex.quote(f"{LABEL}={label}"),
                                        used=shlex.quote(used)))
            os.chmod(wrapper, 0o755)
            env["PATH"] = os.path.dirname(used) + os.pathsep + env.get("PATH", os.defpath)
        t0 = time.monotonic()
        with open(self.log, "w") as fh:
            fh.write(f"== {self.name}: {' '.join(self.argv(weights))}\n")
            fh.flush()
            p = subprocess.Popen(self.argv(weights), cwd=self.repo, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            TRACKER.add(p.pid)
            ending = False
            try:
                while True:
                    try:
                        self.rc = p.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if self.ended_as is None and self.limit and time.monotonic() - t0 >= self.limit:
                        self.ended_as = "TIMEOUT"
                    if self.ended_as and not ending:
                        ending = True
                        self.end(p, fh, label, time.monotonic() - t0)
            finally:
                if DOCKER and os.path.exists(used):
                    left = containers(label)
                    if left:
                        stop_containers(left)
                        self.stopped += left
                        fh.write(f"\n== {self.name}: stopped {len(left)} container(s) left running after the job: "
                                 f"{' '.join(left)}\n")
                self.leftover = TRACKER.end(p.pid, tmpdir)
                shutil.rmtree(tmpdir, ignore_errors=True)
            if self.leftover:
                fh.write(f"\n== {self.name}: ended {len(self.leftover)} process(es) left running after the job:\n")
                fh.writelines(f"   {line}\n" for line in self.leftover)
        self.secs = time.monotonic() - t0
        return self.rc

    def end(self, p, fh, label, secs):
        """Ends the running job (TIMEOUT or STOPPED): its containers first, so that their docker clients return, then
        its process group, SIGTERM and after 3 s SIGKILL. Tracker.end then ends whatever left the group."""
        why = f"past its limit of {self.limit:.0f}s" if self.ended_as == "TIMEOUT" else "stopped by the runner"
        fh.write(f"\n== {self.name}: {self.ended_as} after {secs:.0f}s ({why}): ending it\n")
        fh.flush()
        if DOCKER:
            names = set()
            for cmd in TRACKER.commands(p.pid):
                if "docker" in cmd and (" run " in cmd or " create " in cmd):
                    names.update(NAMED.findall(cmd))
            ids = containers(label, sorted(names))
            stop_containers(ids)
            self.stopped += ids
            if ids:
                fh.write(f"\n== {self.name}: stopped {len(ids)} container(s): {' '.join(ids)}\n")
                fh.flush()
        for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 0)):
            try:
                os.killpg(p.pid, sig)
            except OSError:
                return
            try:
                p.wait(timeout=wait or None)
                return
            except subprocess.TimeoutExpired:
                pass

    def failed(self):
        return self.ended_as is not None or self.rc != 0

    def leftover_note(self):
        note = f" [ended {len(self.leftover)} leftover process(es), see the log]" if self.leftover else ""
        if self.stopped:
            note += f" [stopped {len(self.stopped)} container(s), see the log]"
        return note

    def line(self):
        """The job's result line: name rc=<exit status, TIMEOUT or STOPPED> <seconds>s <the log's result line>."""
        if self.secs is None:
            return f"{self.name} not run (the run stopped first)"
        limit = f" (limit {self.limit:.0f}s)" if self.ended_as == "TIMEOUT" else ""
        return f"{self.name} rc={self.ended_as or self.rc} {self.secs:.0f}s{limit} {self.result_line()}{self.leftover_note()}"

    def tail(self, n=40):
        try:
            with open(self.log, errors="replace") as fh:
                return fh.readlines()[-n:]
        except OSError:
            return []

    def result_line(self):
        try:
            with open(self.log, errors="replace") as fh:
                lines = [l.strip() for l in fh if l.strip() and not l.startswith(f"== {self.name}:")]
        except OSError:
            return ""
        for line in reversed(lines):
            if line.startswith(("OK", "FAILED")) or "checks," in line or line.endswith("-OK") or "passed=" in line:
                return line
        return lines[-1] if lines else ""


def test_times(log):
    """{"Class.test": seconds} from a unittest --durations listing ("1.234s     test_x (module.Class.test_x)")."""
    out = {}
    try:
        with open(log, errors="replace") as fh:
            for line in fh:
                parts = line.split(None, 1)
                if len(parts) < 2 or not parts[0].endswith("s") or not parts[1].rstrip().endswith(")"):
                    continue
                try:
                    secs = float(parts[0][:-1])
                except ValueError:
                    continue
                inner = parts[1][parts[1].rindex("(") + 1:parts[1].rstrip().rindex(")")]
                if inner.count(".") < 2:
                    continue
                key = inner.split(".", 1)[1]
                out[key] = out.get(key, 0.0) + secs
    except OSError:
        pass
    return out


def main(argv):
    if argv[:1] == ["--shard"]:
        return run_shard(argv[1], int(argv[2]), int(argv[3]), argv[5] if len(argv) > 5 else "", argv[4],
                         argv[6] if len(argv) > 6 else "")
    ap = argparse.ArgumentParser(description="Runs the test suites by tier.")
    ap.add_argument("--tier", choices=TIERS, default="fast")
    ap.add_argument("--repo", default=BASE)
    ap.add_argument("-j", type=int)
    ap.add_argument("--out")
    ap.add_argument("--only", default="")
    ap.add_argument("--layer", choices=LAYERS, help="only the jobs of this test layer")
    ap.add_argument("--no-alone", action="store_true", help="leave out the timing jobs (\"alone\"): for a run beside "
                                                             "other work; run them by --only on a quiet host")
    ap.add_argument("--no-prepare", action="store_true", help="leave out the tier's prepare steps: with --only, for "
                                                               "jobs that do not read what they build")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--fail-fast", action="store_true", help="the first failed or timed-out step or job stops the run")
    ap.add_argument("--limit-scale", type=float, default=1.0, help="every job's time limit times this (0: no limits)")
    ap.add_argument("--repeat", type=int, default=1, metavar="N",
                    help="the selected tier N times in a row, each round's logs in <out>/round-K; the first failed "
                         "round stops it")
    ap.add_argument("--recheck", action="store_true",
                    help="after a failed run, each failed job again by itself: one that passes then is FLAKY")
    pf = ap.add_mutually_exclusive_group()
    pf.add_argument("--preflight", action="store_true", help="only check the built inputs the selected jobs read")
    pf.add_argument("--no-preflight", action="store_true", help="do not check them")
    args = ap.parse_args(argv)
    repo = os.path.abspath(args.repo)
    spec = load(repo)
    out = os.path.abspath(args.out or os.path.join(repo, spec.get("out", "out/suites"), args.tier))
    args.j = args.j or spec.get("j", 8)
    only = set(filter(None, args.only.split(",")))
    steps = [s for s in spec.get("prepare", []) if in_tier(s, args.tier) and not args.no_prepare]
    items = [j for j in spec["jobs"] if in_tier(j, args.tier, only) and (not only or j["name"] in only)
             and (not args.layer or layer_of(j) == args.layer) and not (args.no_alone and j.get("alone"))]
    if only - {j["name"] for j in spec["jobs"]}:
        raise SystemExit(f"run_suites: no such job: {', '.join(sorted(only - {j['name'] for j in spec['jobs']}))}")
    if not args.no_preflight and not args.list:
        missing = preflight(spec, repo, steps + items)
        if missing:
            print(preflight_report(spec, missing), file=sys.stderr, flush=True)
        if any(m[1] == "needs" for m in missing):
            print("run_suites: preflight FAILED: nothing was run", file=sys.stderr)
            return 3
        if args.preflight:
            print(f"run_suites: preflight OK ({len(steps)} steps, {len(items)} jobs)")
            return 0
    if args.list:
        for st in steps:
            print(f"prepare {st['name']}")
        for j in make_jobs(items, repo, out, args.tier):
            print(f"{j.item.get('tier', 'full'):6} {layer_of(j.item) or '-':11} {j.name}")
        return 0
    os.makedirs(out, exist_ok=True)
    times_path = os.path.join(out, "times.json")
    rounds = max(1, args.repeat)
    for k in range(rounds):
        # --repeat: each round's logs in a folder of its own; the times (the order, the shards' split) shared.
        rout = out if rounds == 1 else os.path.join(out, f"round-{k + 1}")
        os.makedirs(rout, exist_ok=True)
        if rounds > 1:
            print(f"run_suites: --repeat: round {k + 1} of {rounds} ({rout})", flush=True)
        rc, jobs, stop = run_round(args, repo, rout, steps, items, times_path)
        if rc:
            if args.recheck and stop in (None, "--fail-fast"):
                recheck(jobs, repo, rout, times_path)
            if rounds > 1:
                print(f"run_suites: --repeat: round {k + 1} of {rounds} FAILED: the run stops here", flush=True)
            return rc
    if rounds > 1:
        print(f"run_suites: --repeat: {rounds} of {rounds} rounds ALL OK", flush=True)
    return 0


def make_jobs(items, repo, out, tier):
    """The jobs of the selected items: one, or one per shard."""
    jobs = []
    for item in items:
        # "fast_shards": the fast tier's count; "full_only": classes the fast tier leaves out (run as a shard of 1).
        n = item.get("fast_shards", item.get("shards", 1)) if tier == "fast" else item.get("shards", 1)
        skip = ",".join(item.get("exclude", []) + (item.get("full_only", []) if tier == "fast" else []))
        if n > 1 or skip:
            jobs += [Job(item, repo, out, (k, n), skip) for k in range(n)]
        else:
            jobs.append(Job(item, repo, out))
    return jobs


def recheck(jobs, repo, out, times_path):
    """--recheck: each job that failed or timed out in the run, again by itself (nothing else running), its log in
    <out>/recheck/. One that passes now is FLAKY: it fails under the run's load and not alone, a race or a time limit
    in it or in the code it tests; the run stays FAILED, and the cause is to be found."""
    failed = [j for j in jobs if j.secs is not None and j.failed() and j.ended_as != "STOPPED"]
    if not failed:
        return
    rdir = os.path.join(out, "recheck")
    os.makedirs(rdir, exist_ok=True)
    flaky, lines = [], []
    for j in failed:
        again = Job(j.item, repo, rdir, j.shard, j.skip)
        again.limit = j.limit
        print(f"run_suites: --recheck: {j.name} again, by itself", flush=True)
        again.run(times_path if os.path.exists(times_path) else "")
        if again.failed():
            lines.append(f"recheck {again.line()}: failed again alone")
        else:
            flaky.append(j.name)
            lines.append(f"recheck {again.line()}: FLAKY")
    banner = []
    if flaky:
        banner = ["", "=" * 78,
                  f"FLAKY: {', '.join(flaky)}: failed in the run, passed alone.",
                  "A race or a time limit in the test or the code it tests: find the cause; a rerun that passes is",
                  "not a result.", "=" * 78]
    with open(os.path.join(out, "summary.txt"), "a") as fh:
        fh.write("\n".join(lines + [f"FLAKY {n}" for n in flaky]) + "\n")
    with open(os.path.join(out, "progress.txt"), "a") as fh:
        fh.write("\n".join(lines + banner[1:]) + "\n")
    print("\n".join(lines + banner), flush=True)


def run_round(args, repo, out, steps, items, times_path):
    """One run of the selected steps and jobs, logs in out. (exit status, the jobs, why it stopped early or None)."""
    try:
        with open(times_path) as fh:
            last = json.load(fh)
    except (OSError, ValueError):
        last = {}
    jobs = make_jobs(items, repo, out, args.tier)
    prepared = [Job(s, repo, out) for s in steps]
    for job in prepared + jobs:
        if job.item.get("limit") and args.limit_scale > 0:
            job.limit = job.item["limit"] * args.limit_scale
    # A job that runs alone first (while nothing else has started), then the rest longest first.
    jobs.sort(key=lambda j: (not j.alone, -last.get("jobs", {}).get(j.name, 0)))
    t_start = time.monotonic()
    summary = []
    lock = threading.Condition()
    running = set()
    state = {"stop": None, "first": None}  # why the run stops early ("--fail-fast", a signal), the first failure
    progress_path = os.path.join(out, "progress.txt")
    with open(progress_path, "w") as fh:
        fh.write(f"== tier={args.tier} -j {args.j}: {len(prepared)} steps, {len(jobs)} jobs, started "
                 f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n")

    def progress(line):
        """Prints a result line as its step or job ends and appends it to progress.txt (under lock)."""
        print(line, flush=True)
        with open(progress_path, "a") as fh:
            fh.write(line + "\n")

    def stop_all(why):
        """Ends every running step or job (STOPPED); none starts after this (under lock)."""
        if state["stop"] is None:
            state["stop"] = why
            for job in running:
                if job.ended_as is None:
                    job.ended_as = "STOPPED"
            lock.notify_all()

    def finished(job, prefix=""):
        """A step or job has ended (under lock): its line, and with --fail-fast the run stops at its failure."""
        running.discard(job)
        progress(prefix + job.line())
        if job.failed() and job.ended_as != "STOPPED" and state["first"] is None:
            state["first"] = job
            if args.fail_fast:
                stop_all("--fail-fast")
        lock.notify_all()

    def on_signal(signum, _frame):
        with lock:
            stop_all(signal.Signals(signum).name)

    old_handlers = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    failed = False
    try:
        # The prepare steps at once (each is one build of its own), all before any job.
        def prepare(step):
            step.run("")
            with lock:
                finished(step, "prepare ")

        threads = []
        with lock:
            for step in prepared:
                running.add(step)
                threads.append(threading.Thread(target=prepare, args=(step,)))
                threads[-1].start()
        for t in threads:
            t.join()
        for step in prepared:
            summary.append("prepare " + step.line())
            failed = failed or step.failed()
        if not failed and state["stop"] is None:
            free = [max(1, args.j)]
            alone_running = [False]
            locks = set()

            def worker(job):
                job.run(times_path if os.path.exists(times_path) else "")
                with lock:
                    free[0] += job.slots
                    alone_running[0] = alone_running[0] and not job.alone
                    locks.discard(job.lock)
                    finished(job)

            threads = []
            pending = list(jobs)
            with lock:
                while pending and state["stop"] is None:
                    pick = None
                    for j in pending:
                        if alone_running[0]:
                            break
                        if j.lock and j.lock in locks:
                            continue
                        if j.alone and not running:
                            pick = j
                            break
                        if not j.alone and free[0] >= min(j.slots, args.j):
                            pick = j
                            break
                    if pick is None:
                        lock.wait(1)
                        continue
                    pending.remove(pick)
                    free[0] -= pick.slots
                    running.add(pick)
                    alone_running[0] = pick.alone
                    if pick.lock:
                        locks.add(pick.lock)
                    t = threading.Thread(target=worker, args=(pick,))
                    t.start()
                    threads.append(t)
            for t in threads:
                t.join()
            for job in sorted(jobs, key=lambda j: j.name):
                summary.append(job.line())
                failed = failed or job.failed()
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    failed = failed or state["stop"] is not None
    if state["first"] is not None and state["stop"] == "--fail-fast":
        first = state["first"]
        print(f"run_suites: --fail-fast: {first.name} {first.ended_as or 'failed'}; the end of {first.log}:")
        sys.stdout.writelines("  | " + line for line in first.tail())
        sys.stdout.flush()
    wall = time.monotonic() - t_start
    summary.append(f"tier={args.tier} wall={wall:.0f}s -j {args.j} {'FAILED' if failed else 'ALL OK'}")
    with open(os.path.join(out, "summary.txt"), "w") as fh:
        fh.write("\n".join(summary) + "\n")
    progress(summary[-1] + (f" (stopped: {state['stop']})" if state["stop"] else ""))
    if not failed:
        new = {"jobs": dict(last.get("jobs", {})), "tests": dict(last.get("tests", {}))}
        for job in jobs:
            new["jobs"][job.name] = round(job.secs, 1)
        for item in items:
            if item.get("unittest"):
                logs = [j.log for j in jobs if j.item is item]
                merged = {}
                for log in logs:
                    for key, secs in test_times(log).items():
                        merged[key] = round(merged.get(key, 0) + secs, 3)
                mod = os.path.splitext(os.path.basename(item["argv"][-1]))[0]
                if merged:
                    new["tests"][mod] = merged
        with open(times_path, "w") as fh:
            json.dump(new, fh, indent=1, sort_keys=True)
    return (1 if failed else 0), jobs, state["stop"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
