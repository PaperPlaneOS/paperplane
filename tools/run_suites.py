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
once), "alone" (runs with no other job: the timing tests) and "slots" (how many of -j it takes).

Every job runs in a session of its own, and every process it started ends with it (Tracker)."""
import argparse
import importlib.util
import json
import os
import shutil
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
    for item in spec.get("prepare", []) + spec["jobs"]:
        if item.get("tier", "full") not in TIERS + ("manual",):
            raise SystemExit(f"run_suites: {item['name']}: tier must be fast, full or manual")
    return spec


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
        rows = self.table()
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


TRACKER = Tracker()


# ---- the jobs ----

class Job:
    def __init__(self, item, repo, out, shard=None, skip=""):
        self.item, self.repo, self.shard, self.skip, self.out = item, repo, shard, skip, out
        self.name = item["name"] + (f".{shard[0] + 1}" if shard and shard[1] > 1 else "")
        self.log = os.path.join(out, self.name + ".log")
        self.slots = item.get("slots", 1)
        self.alone = item.get("alone", False)
        self.lock = item.get("lock")
        self.rc = self.secs = None
        self.leftover = []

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
        t0 = time.monotonic()
        with open(self.log, "w") as fh:
            fh.write(f"== {self.name}: {' '.join(self.argv(weights))}\n")
            fh.flush()
            p = subprocess.Popen(self.argv(weights), cwd=self.repo, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            TRACKER.add(p.pid)
            try:
                self.rc = p.wait()
            finally:
                self.leftover = TRACKER.end(p.pid, tmpdir)
                shutil.rmtree(tmpdir, ignore_errors=True)
            if self.leftover:
                fh.write(f"== {self.name}: ended {len(self.leftover)} process(es) left running after the job:\n")
                fh.writelines(f"   {line}\n" for line in self.leftover)
        self.secs = time.monotonic() - t0
        return self.rc

    def leftover_note(self):
        return f" [ended {len(self.leftover)} leftover process(es), see the log]" if self.leftover else ""

    def result_line(self):
        try:
            with open(self.log, errors="replace") as fh:
                lines = [l.strip() for l in fh if l.strip()]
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
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args(argv)
    repo = os.path.abspath(args.repo)
    spec = load(repo)
    out = os.path.abspath(args.out or os.path.join(repo, spec.get("out", "out/suites"), args.tier))
    args.j = args.j or spec.get("j", 8)
    os.makedirs(out, exist_ok=True)
    times_path = os.path.join(out, "times.json")
    try:
        with open(times_path) as fh:
            last = json.load(fh)
    except (OSError, ValueError):
        last = {}
    only = set(filter(None, args.only.split(",")))
    steps = [s for s in spec.get("prepare", []) if in_tier(s, args.tier)]
    items = [j for j in spec["jobs"] if in_tier(j, args.tier, only) and (not only or j["name"] in only)
             and (not args.layer or layer_of(j) == args.layer) and not (args.no_alone and j.get("alone"))]
    if only - {j["name"] for j in spec["jobs"]}:
        raise SystemExit(f"run_suites: no such job: {', '.join(sorted(only - {j['name'] for j in spec['jobs']}))}")
    jobs = []
    for item in items:
        # "fast_shards": the fast tier's count; "full_only": classes the fast tier leaves out (run as a shard of 1).
        n = item.get("fast_shards", item.get("shards", 1)) if args.tier == "fast" else item.get("shards", 1)
        skip = ",".join(item.get("exclude", []) + (item.get("full_only", []) if args.tier == "fast" else []))
        if n > 1 or skip:
            jobs += [Job(item, repo, out, (k, n), skip) for k in range(n)]
        else:
            jobs.append(Job(item, repo, out))
    if args.list:
        for s in steps:
            print(f"prepare {s['name']}")
        for j in jobs:
            print(f"{j.item.get('tier', 'full'):6} {layer_of(j.item) or '-':11} {j.name}")
        return 0
    # A job that runs alone first (while nothing else has started), then the rest longest first.
    jobs.sort(key=lambda j: (not j.alone, -last.get("jobs", {}).get(j.name, 0)))
    t_start = time.monotonic()
    summary = []
    failed = False
    # The prepare steps at once (each is one build of its own), all before any job.
    prepared = [Job(s, repo, out) for s in steps]
    threads = [threading.Thread(target=step.run, args=("",)) for step in prepared]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for step in prepared:
        summary.append(f"prepare {step.name} rc={step.rc} {step.secs:.0f}s {step.result_line()}")
        print(summary[-1], flush=True)
        failed = failed or step.rc != 0
    if not failed:
        lock = threading.Condition()
        free = [max(1, args.j)]
        running = [0]
        alone_running = [False]
        locks = set()

        def worker(job):
            job.run(times_path if os.path.exists(times_path) else "")
            with lock:
                free[0] += job.slots
                running[0] -= 1
                alone_running[0] = alone_running[0] and not job.alone
                locks.discard(job.lock)
                line = f"{job.name} rc={job.rc} {job.secs:.0f}s {job.result_line()}{job.leftover_note()}"
                print(line, flush=True)
                lock.notify_all()

        threads = []
        pending = list(jobs)
        with lock:
            while pending:
                pick = None
                for j in pending:
                    if alone_running[0]:
                        break
                    if j.lock and j.lock in locks:
                        continue
                    if j.alone and running[0] == 0:
                        pick = j
                        break
                    if not j.alone and free[0] >= min(j.slots, args.j):
                        pick = j
                        break
                if pick is None:
                    lock.wait()
                    continue
                pending.remove(pick)
                free[0] -= pick.slots
                running[0] += 1
                alone_running[0] = pick.alone
                if pick.lock:
                    locks.add(pick.lock)
                t = threading.Thread(target=worker, args=(pick,))
                t.start()
                threads.append(t)
        for t in threads:
            t.join()
        for job in sorted(jobs, key=lambda j: j.name):
            summary.append(f"{job.name} rc={job.rc} {job.secs:.0f}s {job.result_line()}{job.leftover_note()}")
            failed = failed or job.rc != 0
    wall = time.monotonic() - t_start
    summary.append(f"tier={args.tier} wall={wall:.0f}s -j {args.j} {'FAILED' if failed else 'ALL OK'}")
    with open(os.path.join(out, "summary.txt"), "w") as fh:
        fh.write("\n".join(summary) + "\n")
    print(summary[-1])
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
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
