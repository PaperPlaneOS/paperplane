#!/usr/bin/env python3
"""tools/run_suites.py: every process a job starts ends with the job. Run with: python3 -I tests/unit/test_run_suites.py

A test's stand-ins once outlived it for hours, two of them spinning at 100 % CPU and deaf to SIGTERM,
which slowed every timing test after them. Here one job leaves three behind: one in its own process group that
ignores SIGTERM, one in a session of its own (out of the job's process group), and an orphan of an orphan.
A second job runs a stand-in from its TMPDIR, detached at once: found by that path. After the run none of
them is left, the jobs' logs name them and their summary lines say so."""
import json
import os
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
time.sleep(1.5)  # the runner's tracker sees them while their parents still live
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
        r = subprocess.run([sys.executable, "-I", RUNNER, "--repo", self.repo, "--tier", "fast"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # A leftover KILLed at the job's end can still be listed for a moment after the runner exits: up to 1 s.
        end = time.time() + 1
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


if __name__ == "__main__":
    unittest.main()
