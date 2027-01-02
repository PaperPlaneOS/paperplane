#!/usr/bin/env python3
"""tools/run_suites.py: every process a job starts ends with the job; a job past its time limit ends as TIMEOUT; a job
ended early ends with its Docker containers; --fail-fast stops the run at the first failure; the preflight stops a run whose built inputs
are missing before anything runs; progress.txt has each result line as it comes. And this repository's
tests/suites.json: every step and job has a time limit, and the image builders' work/ inputs are preflight inputs.
Run with: python3 -I tests/unit/test_run_suites.py

A test's stand-ins once outlived it for hours, two of them spinning at 100 % CPU and deaf to SIGTERM,
which slowed every timing test after them. Here one job leaves three behind: one in its own process group that
ignores SIGTERM, one in a session of its own (out of the job's process group), and an orphan of an orphan.
A second job runs a stand-in from its TMPDIR, detached at once: found by that path. After the run none of
them is left, the jobs' logs name them and their summary lines say so."""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RUNNER = os.path.join(ROOT, "tools", "run_suites.py")

# Each leftover sleeps a number of seconds no other process uses, so that ps can find it.
MARK = 4000 + os.getpid() % 900
LEAKY = f"""
import os, signal, subprocess, sys, time
# 1. The job's own process group, SIGTERM ignored.
subprocess.Popen(["sh", "-c", "trap '' TERM; exec sleep {MARK}.1"])
# 2. A session of its own: out of reach of the job's process group.
subprocess.Popen([sys.executable, "-I", "-c", "import os, time; os.setsid(); os.execvp('sleep', ['sleep', '{MARK}.2'])"])
# 3. An orphan of an orphan.
subprocess.Popen(["sh", "-c", "(sleep {MARK}.3 &) ; exit 0"])
# The runner's tracker sees them while their parents still live: a look at the process table after all three run.
def running():
    out = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
    return all(f"sleep {MARK}.{{k}}" in out for k in (1, 2, 3))
def last_scan():
    try:
        with open(os.environ["PP_RUN_SUITES_SCAN_LOG"]) as fh:
            return max(float(t) for t in fh.read().split())
    except (FileNotFoundError, ValueError):
        return 0
end = time.time() + 30  # hang guard
while not running() and time.time() < end:
    time.sleep(0.02)
after = time.time()
while last_scan() <= after and time.time() < end:
    time.sleep(0.02)
print("OK")
"""
# A stand-in written to the job's TMPDIR and run from there, detached at once (its own session, its parent gone
# before the tracker can look): only its path in TMPDIR ties it to the job.
DETACHED = f"""
import os, sys, tempfile
d = tempfile.mkdtemp(prefix="stub-")
stub = os.path.join(d, "spin.sh")
with open(stub, "w") as fh:
    fh.write("trap '' TERM\\nwhile :; do sleep {MARK}.4; done\\n")
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.execvp("sh", ["sh", stub])
    os._exit(0)
# Not before the stand-in runs under its own path: that is what the runner looks for after the job.
import subprocess, time
end = time.time() + 30  # hang guard
while stub not in subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout and time.time() < end:
    time.sleep(0.02)
print("OK")
"""


def left(mark):
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if f"sleep {mark}." in l]


class LeftoversEnd(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="pp-runner-")
        os.makedirs(os.path.join(self.repo, "tests"))
        with open(os.path.join(self.repo, "tests", "leaky.py"), "w") as fh:
            fh.write(LEAKY)
        with open(os.path.join(self.repo, "tests", "detached.py"), "w") as fh:
            fh.write(DETACHED)
        spec = {"j": 3, "out": "out", "jobs": [
            {"name": "leaky", "tier": "fast", "argv": [sys.executable, "-I", "tests/leaky.py"]},
            {"name": "detached", "tier": "fast", "argv": [sys.executable, "-I", "tests/detached.py"]},
            {"name": "clean", "tier": "fast", "argv": [sys.executable, "-I", "-c", "print('OK')"]}]}
        with open(os.path.join(self.repo, "tests", "suites.json"), "w") as fh:
            json.dump(spec, fh)

    def tearDown(self):
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
        for line in left(MARK) + [l for l in out.splitlines() if "/spin.sh" in l and "stub-" in l]:
            # never leave them, even if the runner failed to
            try:
                os.kill(int(line.split()[0]), 9)
            except OSError:
                pass
        subprocess.run(["rm", "-rf", "--", self.repo])

    def test_a_jobs_leftovers_end_with_it(self):
        env = dict(os.environ, PP_RUN_SUITES_SCAN_LOG=os.path.join(self.repo, "scans"))
        r = subprocess.run([sys.executable, "-I", RUNNER, "--repo", self.repo, "--tier", "fast"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # A leftover KILLed at the job's end can still be listed for a moment after the runner exits (hang guard: 30 s).
        end = time.time() + 30
        while left(MARK) and time.time() < end:
            time.sleep(0.02)
        self.assertEqual(left(MARK), [])
        with open(os.path.join(self.repo, "out", "fast", "leaky.log")) as fh:
            log = fh.read()
        self.assertIn("process(es) left running after the job", log)
        for k in (1, 2, 3):
            self.assertIn(f"sleep {MARK}.{k}", log)
        self.assertRegex(r.stdout, r"leaky rc=0 \d+s OK \[ended [3-9] leftover process\(es\), see the log\]")
        self.assertRegex(r.stdout, r"clean rc=0 \d+s OK\n")
        # The detached stand-in: found by its TMPDIR path, ended, named.
        out = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
        self.assertEqual([l for l in out.splitlines() if "/spin.sh" in l and "stub-" in l], [])
        with open(os.path.join(self.repo, "out", "fast", "detached.log")) as fh:
            self.assertRegex(fh.read(), r"left running after the job:\n(   .*\n)*   \d+ sh \S+/stub-\S+/spin\.sh\n")
        self.assertRegex(r.stdout, r"detached rc=0 \d+s OK \[ended [1-9] leftover process\(es\), see the log\]")


def make_repo(spec, files=None):
    """A repository of the runner's shape in a temporary folder: tests/suites.json and the given files."""
    repo = tempfile.mkdtemp(prefix="pp-runner-")
    os.makedirs(os.path.join(repo, "tests"))
    with open(os.path.join(repo, "tests", "suites.json"), "w") as fh:
        json.dump(spec, fh)
    for rel, text in (files or {}).items():
        os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
        with open(os.path.join(repo, rel), "w") as fh:
            fh.write(text)
    return repo


def run(repo, *args, env=None, timeout=90):
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, "-I", RUNNER, "--repo", repo, "--tier", "fast", *args], capture_output=True,
                       text=True, timeout=timeout, env=env)
    return r, time.monotonic() - t0


def job(name, script, **kw):
    return dict(name=name, tier="fast", argv=["sh", "-c", script], **kw)


class TimeLimit(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo({"j": 3, "out": "out", "jobs": [
            job("slow", f"echo started; sleep {MARK}.5", limit=2),
            job("quick", "echo OK", limit=30)]})

    def tearDown(self):
        for line in left(MARK):
            os.kill(int(line.split()[0]), 9)
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_a_job_past_its_limit_ends_as_timeout(self):
        r, secs = run(self.repo)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        # hang guard: the run ends at the job's limit, not after the job's own sleep of over an hour.
        self.assertLess(secs, 120)
        # Ended at its limit or later (a busy host notices it later): 2 s or more.
        self.assertRegex(r.stdout, r"slow rc=TIMEOUT (?:[2-9]|\d\d+)s \(limit 2s\) ")
        self.assertRegex(r.stdout, r"quick rc=0 \d+s OK\n")
        self.assertEqual(left(MARK), [])
        with open(os.path.join(self.repo, "out", "fast", "slow.log")) as fh:
            self.assertRegex(fh.read(), r"== slow: TIMEOUT after (?:[2-9]|\d\d+)s \(past its limit of 2s\): ending it")
        with open(os.path.join(self.repo, "out", "fast", "summary.txt")) as fh:
            self.assertTrue(fh.read().rstrip().endswith("FAILED"))

    def test_the_limit_scales_and_zero_turns_it_off(self):
        spec = {"out": "out", "jobs": [job("a", "sleep 1.5; echo OK", limit=1)]}
        with open(os.path.join(self.repo, "tests", "suites.json"), "w") as fh:
            json.dump(spec, fh)
        r, _ = run(self.repo, "--limit-scale", "40")  # 40 s for its 1.5 s
        self.assertEqual(r.returncode, 0, r.stdout)
        r, _ = run(self.repo, "--limit-scale", "0")
        self.assertEqual(r.returncode, 0, r.stdout)
        spec["jobs"][0]["argv"][2] = f"sleep {MARK}.7"  # past any limit
        with open(os.path.join(self.repo, "tests", "suites.json"), "w") as fh:
            json.dump(spec, fh)
        r, _ = run(self.repo)
        self.assertRegex(r.stdout, r"a rc=TIMEOUT (?:[1-9]|\d\d+)s \(limit 1s\)")

    def test_progress_has_each_line_as_it_comes(self):
        r, _ = run(self.repo)
        with open(os.path.join(self.repo, "out", "fast", "progress.txt")) as fh:
            lines = fh.read().splitlines()
        self.assertRegex(lines[0], r"^== tier=fast -j 3: 0 steps, 2 jobs, started ")
        # quick ends first, then slow at its limit; the last line is the run's.
        self.assertRegex(lines[1], r"^quick rc=0 ")
        self.assertRegex(lines[2], r"^slow rc=TIMEOUT ")
        self.assertRegex(lines[3], r"^tier=fast wall=\d+s -j 3 FAILED$")


def docker_image():
    """The musl SDK's image (tools/sdk.py), if Docker runs and has it; else None."""
    if not shutil.which("docker"):
        return None
    tag = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "tag", "musl"],
                         capture_output=True, text=True).stdout.strip()
    ok = tag and subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0
    return tag if ok else None


IMAGE = docker_image()


def containers_running(text):
    """The running containers whose command has text."""
    out = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Command}}"], capture_output=True,
                         text=True).stdout
    return [l for l in out.splitlines() if text in l]


@unittest.skipUnless(IMAGE, "needs Docker and the musl SDK's image (tools/sdk.py image musl)")
class Containers(unittest.TestCase):
    """A job's containers end with it: by the label the job's docker adds, or by --name when the job's PATH lost
    the runner's docker. The jobs are ended by --fail-fast once their containers run (a time limit could come first
    on a busy Docker)."""

    def setUp(self):
        self.name = f"pp-run-suites-test-{os.getpid()}"
        drun = f"docker run --rm --pull=never --network none --platform linux/arm64"
        up = " && ".join(f"docker ps --no-trunc --format '{{{{.Command}}}}' | grep -q 'sleep {MARK}{k}'" for k in (1, 2))
        self.repo = make_repo({"j": 4, "out": "out", "jobs": [
            job("named", f"PATH=/usr/bin:/bin:/usr/local/bin:$PATH {drun} --name {self.name} {IMAGE} sleep {MARK}1",
                limit=100),
            job("labelled", f"{drun} {IMAGE} sleep {MARK}2", limit=100),
            job("detached", f"{drun} -d {IMAGE} sleep {MARK}3 >/dev/null; echo OK", limit=60),
            job("trigger", f"until {{ {up}; }} && grep -q '^detached rc=0' out/fast/progress.txt; do sleep 0.2; done; "
                           "exit 1", limit=60)]})

    def tearDown(self):
        for mark in (1, 2, 3):
            for line in containers_running(f"sleep {MARK}{mark}"):
                subprocess.run(["docker", "stop", "-t", "0", line.split()[0]], capture_output=True)
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_a_jobs_containers_are_stopped_with_it(self):
        r, secs = run(self.repo, "--fail-fast", timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertLess(secs, 110)  # hang guard: the run ends at the trigger, not with the containers' sleeps
        self.assertRegex(r.stdout, r"trigger rc=1 ")
        self.assertRegex(r.stdout, r"named rc=STOPPED \d+s .*\[stopped 1 container\(s\), see the log\]")
        self.assertRegex(r.stdout, r"labelled rc=STOPPED \d+s .*\[stopped 1 container\(s\)")
        self.assertRegex(r.stdout, r"detached rc=0 \d+s OK \[stopped 1 container\(s\), see the log\]")
        # docker stop's container is gone (--rm) within a moment (hang guard: 60 s).
        end = time.time() + 60
        while any(containers_running(f"sleep {MARK}{k}") for k in (1, 2, 3)) and time.time() < end:
            time.sleep(0.2)
        for k in (1, 2, 3):
            self.assertEqual(containers_running(f"sleep {MARK}{k}"), [], k)


class FailFast(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo({"j": 2, "out": "out", "jobs": [
            job("bad", "sleep 1; echo boom-detail; exit 3"),
            job("long", f"sleep {MARK}.6"),
            job("waiting", "echo OK")]})

    def tearDown(self):
        for line in left(MARK):
            os.kill(int(line.split()[0]), 9)
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_the_first_failure_stops_the_run(self):
        r, secs = run(self.repo, "--fail-fast")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertLess(secs, 80)  # hang guard: stopped at the failure, not after the long job's hour
        self.assertRegex(r.stdout, r"bad rc=3 \d+s boom-detail")
        self.assertRegex(r.stdout, r"long rc=STOPPED \d+s ")
        self.assertIn("run_suites: --fail-fast: bad failed; the end of ", r.stdout)
        self.assertIn("  | boom-detail\n", r.stdout)
        self.assertRegex(r.stdout, r"tier=fast wall=\d+s -j 2 FAILED \(stopped: --fail-fast\)")
        self.assertEqual(left(MARK), [])
        with open(os.path.join(self.repo, "out", "fast", "summary.txt")) as fh:
            self.assertIn("waiting not run (the run stopped first)\n", fh.read())

    def test_without_it_every_job_runs(self):
        spec = {"j": 2, "out": "out", "jobs": [job("bad", "exit 3"), job("short", "sleep 1; echo OK"),
                                               job("waiting", "echo OK")]}
        with open(os.path.join(self.repo, "tests", "suites.json"), "w") as fh:
            json.dump(spec, fh)
        r, _ = run(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"short rc=0 \d+s OK")
        self.assertRegex(r.stdout, r"waiting rc=0 \d+s OK")


class Preflight(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo({"out": "out", "inputs": {
            "thing": {"paths": ["out/thing/bin", "out/thing/data"], "build": "make thing"},
            "setting": {"paths": ["$PP_RUN_SUITES_TEST_TREE/root"], "build": "set PP_RUN_SUITES_TEST_TREE"}},
            "prepare": [dict(job("step", "echo OK"), needs=["thing"])],
            "jobs": [job("a", "echo OK", uses=["setting"]), job("b", "echo OK")]})
        self.env = {k: v for k, v in os.environ.items() if k not in ("PP_RUN_SUITES_TEST_TREE", "PP_TEST_NEED_BUILDS")}

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def touch(self, rel):
        os.makedirs(os.path.dirname(os.path.join(self.repo, rel)), exist_ok=True)
        open(os.path.join(self.repo, rel), "w").close()

    def test_a_missing_input_stops_the_run_before_anything_runs(self):
        self.touch("out/thing/data")
        r, _ = run(self.repo, env=self.env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("run_suites: preflight: built inputs missing, the run cannot pass without them:\n"
                      "  thing (for step)\n"
                      "    missing: out/thing/bin\n"
                      "    build:   make thing\n", r.stderr)
        self.assertIn("  setting (for a)\n    missing: $PP_RUN_SUITES_TEST_TREE/root ($PP_RUN_SUITES_TEST_TREE is not "
                      "set)\n    build:   set PP_RUN_SUITES_TEST_TREE\n", r.stderr)
        self.assertIn("run_suites: preflight FAILED: nothing was run", r.stderr)
        self.assertEqual(glob.glob(os.path.join(self.repo, "out", "fast", "*.log")), [])

    def test_a_missing_uses_input_only_warns_unless_builds_are_required(self):
        self.touch("out/thing/bin")
        self.touch("out/thing/data")
        r, _ = run(self.repo, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("preflight: built inputs missing, the tests that read them skip:\n  setting (for a)", r.stderr)
        r, _ = run(self.repo, env=dict(self.env, PP_TEST_NEED_BUILDS="1"))
        self.assertEqual(r.returncode, 3)
        os.makedirs(os.path.join(self.repo, "tree", "root"))
        r, _ = run(self.repo, env=dict(self.env, PP_TEST_NEED_BUILDS="1",
                                       PP_RUN_SUITES_TEST_TREE=os.path.join(self.repo, "tree")))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("preflight", r.stderr)

    def test_only_the_selected_jobs_count_and_it_can_run_alone_or_not_at_all(self):
        self.touch("out/thing/bin")
        self.touch("out/thing/data")
        r, _ = run(self.repo, "--preflight", env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, "run_suites: preflight OK (1 steps, 2 jobs)\n"))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "out", "fast")))
        r, _ = run(self.repo, "--only", "b", env=dict(self.env, PP_TEST_NEED_BUILDS="1"))
        self.assertEqual(r.returncode, 0, r.stderr)
        os.remove(os.path.join(self.repo, "out", "thing", "bin"))
        r, _ = run(self.repo, "--no-preflight", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_prepare_steps_can_be_left_out(self):
        r, _ = run(self.repo, "--no-prepare", "--list", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("prepare ", r.stdout)
        r, _ = run(self.repo, "--list", env=self.env)
        self.assertIn("prepare ", r.stdout)

    def test_an_unknown_input_is_refused(self):
        with open(os.path.join(self.repo, "tests", "suites.json"), "w") as fh:
            json.dump({"jobs": [job("a", "echo OK", needs=["nothing"])]}, fh)
        r, _ = run(self.repo, env=self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run_suites: a: no input 'nothing' in \"inputs\"", r.stderr)


# A job that fails the first N times it runs in the repository (a count in a file of its own), then passes: as a
# race does under load, without one.
def fails_first(name, n):
    return job(name, f'c=$(cat {name}.count 2>/dev/null || echo 0); echo $((c + 1)) >{name}.count; '
                     f'if [ "$c" -lt {n} ]; then echo {name}-failed; exit 1; fi; echo OK')


class Recheck(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo({"j": 3, "out": "out", "jobs": [fails_first("racy", 1), job("broken", "exit 4"),
                                                               job("fine", "echo OK")]})

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_a_job_that_passes_alone_is_flaky_and_the_run_still_fails(self):
        r, _ = run(self.repo, "--recheck")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"recheck racy rc=0 \d+s OK: FLAKY\n")
        self.assertRegex(r.stdout, r"recheck broken rc=4 \d+s \S*: failed again alone\n")
        self.assertIn("FLAKY: racy: failed in the run, passed alone.", r.stdout)
        self.assertNotIn("recheck fine", r.stdout)
        with open(os.path.join(self.repo, "out", "fast", "summary.txt")) as fh:
            summary = fh.read()
        self.assertIn("\nFLAKY racy\n", summary)
        self.assertNotIn("FLAKY broken", summary)
        self.assertTrue(os.path.exists(os.path.join(self.repo, "out", "fast", "recheck", "racy.log")))
        with open(os.path.join(self.repo, "out", "fast", "progress.txt")) as fh:
            self.assertIn("FLAKY: racy", fh.read())

    def test_without_it_nothing_runs_again(self):
        r, _ = run(self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("recheck", r.stdout)
        with open(os.path.join(self.repo, "racy.count")) as fh:
            self.assertEqual(fh.read().strip(), "1")


class Repeat(unittest.TestCase):
    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_every_round_passes(self):
        self.repo = make_repo({"j": 2, "out": "out", "jobs": [job("a", "echo OK"), job("b", "echo OK")]})
        r, _ = run(self.repo, "--repeat", "3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("run_suites: --repeat: 3 of 3 rounds ALL OK", r.stdout)
        for k in (1, 2, 3):
            with open(os.path.join(self.repo, "out", "fast", f"round-{k}", "summary.txt")) as fh:
                self.assertTrue(fh.read().rstrip().endswith("ALL OK"))

    def test_the_first_failed_round_stops_it(self):
        self.repo = make_repo({"j": 2, "out": "out", "jobs": [job("a", "echo OK"), job(
            "second", 'c=$(cat n 2>/dev/null || echo 0); echo $((c + 1)) >n; [ "$c" -ne 1 ] || exit 1; echo OK')]})
        r, _ = run(self.repo, "--repeat", "4")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run_suites: --repeat: round 2 of 4 FAILED: the run stops here", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "out", "fast", "round-3")))
        with open(os.path.join(self.repo, "n")) as fh:
            self.assertEqual(fh.read().strip(), "2")


class ThisRepository(unittest.TestCase):
    """PaperPlane's own tests/suites.json."""

    def setUp(self):
        with open(os.path.join(ROOT, "tests", "suites.json")) as fh:
            self.spec = json.load(fh)

    def test_every_step_and_job_has_a_time_limit(self):
        for item in self.spec.get("prepare", []) + self.spec["jobs"]:
            self.assertIsInstance(item.get("limit"), (int, float), item["name"])

    def test_every_work_folder_the_image_builders_read_is_a_preflight_input(self):
        paths = [p for inp in self.spec["inputs"].values() for p in inp["paths"]]
        dirs = set()
        for top in ("manifest", "chips", "devices"):
            for f in glob.glob(os.path.join(ROOT, top, "**", "*.json"), recursive=True):
                with open(f) as fh:
                    dirs.update(re.findall(r'"default_dir": "(work/[^"]+)"', fh.read()))
        self.assertTrue(dirs)
        for d in sorted(dirs):
            self.assertTrue(any(p == d or p.startswith(d + "/") or d.startswith(p + "/") for p in paths), d)


if __name__ == "__main__":
    unittest.main()
