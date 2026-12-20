#!/usr/bin/env python3
"""Tests of PaperPlane's clock: ppsntp (the SNTP client) and pptime (the service).

    python3 -I tests/behaviour/test_time.py

Ppsntp builds packages/ppsntp/ppsntp.c for the host with -DPPSNTP_TEST (the clock step goes to a file) and runs it
against a stand-in NTP server; PpsntpBinary checks the aarch64 binary from the build cache; Pptime runs pptime and
ppwifi-dhcp.sh under the pinned BusyBox in an arm64 container with no network (skipped without Docker).
"""

import hashlib
import importlib.util
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import lifeline  # noqa: E402  (a container that ends with this process)
import container_exec  # noqa: E402  (files and scripts into a container, no stdin)
SYSTEM = os.path.join(ROOT, "system")
PINS = locks.read(ROOT, "chips/rk3326/chip.json")
# The plain Debian 10 image the tests run the static BusyBox in (a test environment, local, never pulled here).
TEST_BASE_IMAGE = "mirror.gcr.io/library/debian@sha256:bb3dc79fddbca7e8903248ab916bb775c96ec61014b3d02b4f06043b604726dc"
IMAGE = TEST_BASE_IMAGE
NTP_DELTA = 2208988800
MIN_UNIX = 1794009600


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


builder = load("image.boot.rockchip", "image/boot/rockchip.py")


common = sys.modules["image.common"]
def to_ntp(t):
    sec = int(t) + NTP_DELTA
    frac = int((t - int(t)) * (1 << 32))
    return ((sec & 0xffffffff) << 32) | frac


class FakeServer:
    """A UDP NTP server. behave(request, n) returns the reply bytes, or None for no reply."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.offset = 0.0          # the server's time minus the client's, in s
        self.absolute = None       # or a fixed Unix time for the server's clock
        self.mode = "good"
        self.count = 0
        self.stop = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def server_time(self):
        return self.absolute if self.absolute is not None else time.time() + self.offset

    def reply(self, req, li=0, vn=4, mode=4, stratum=2, origin=None, root_disp=0, kiss=b"RATE"):
        t = self.server_time()
        refid = kiss if stratum == 0 else b"\x7f\x00\x00\x01"
        org = req[40:48] if origin is None else origin
        head = struct.pack("!BBbbII", li << 6 | vn << 3 | mode, stratum, 6, -20, 0, root_disp)
        return head + refid + struct.pack("!Q", to_ntp(t - 1)) + org + struct.pack("!QQ", to_ntp(t), to_ntp(t))

    def behave(self, req):
        m = self.mode
        if callable(m):
            return m(self, req)
        if m == "good":
            return self.reply(req)
        if m == "silent":
            return None
        if m == "kod":
            return self.reply(req, stratum=0)
        if m == "wrong_origin":
            return self.reply(req, origin=b"\x01" * 8)
        if m == "client_mode":
            return self.reply(req, mode=3)
        if m == "unsynced":
            return self.reply(req, li=3)
        if m == "stratum16":
            return self.reply(req, stratum=16)
        if m == "short":
            return self.reply(req)[:40]
        if m == "dispersion":
            return self.reply(req, root_disp=17 << 16)
        raise AssertionError(m)

    def run(self):
        self.sock.settimeout(0.1)
        while not self.stop:
            try:
                req, addr = self.sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                return
            self.count += 1
            self.pending = None
            out = self.behave(req)
            if out is not None:
                self.sock.sendto(out, addr)
            if self.pending is not None:
                self.sock.sendto(self.pending, addr)

    def close(self):
        self.stop = True
        self.thread.join(1)
        self.sock.close()


def parse(line):
    return dict(w.split("=", 1) for w in line.split() if "=" in w)


@unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
class Ppsntp(unittest.TestCase):
    """The client's rules, against a stand-in server. The binary is this computer's own build."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="ppsntp-test-")
        cls.exe = os.path.join(cls.dir, "ppsntp")
        subprocess.run(["cc", "-std=gnu11", "-O1", "-Wall", "-Wextra", "-Werror", "-DPPSNTP_TEST", "-o", cls.exe,
                        os.path.join(ROOT, "packages", "ppsntp", "ppsntp.c")], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self.srv = FakeServer()
        self.addCleanup(self.srv.close)
        self.step = os.path.join(self.dir, f"step-{self.id().split('.')[-1]}")
        if os.path.exists(self.step):
            os.remove(self.step)

    def run_sntp(self, *args, servers=("127.0.0.1",), timeout=60):  # hang guard
        # The fake server answers from a Python thread, which a busy host can hold up for a while: unless a test is
        # about the waits, the try and the total are far longer than a reply takes.
        if "-w" not in args:
            args = ("-w", "10000") + args
        if "-t" not in args:
            args = ("-t", "30000") + args
        env = dict(os.environ, PPSNTP_TEST_STEP_FILE=self.step)
        p = subprocess.run([self.exe, "-p", str(self.srv.port), *args, *servers], capture_output=True, text=True,
                           env=env, timeout=timeout)
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 1, p.stdout + p.stderr)
        return p.returncode, parse(lines[0]), lines[0]

    def stepped_to(self):
        with open(self.step) as fh:
            return float(fh.read())

    def assert_offset_and_step(self, r, offset_s, before, after):
        """NTP's arithmetic, with no added time margin: the offset is off by at most half the round trip (delay_ms),
        and the clock was stepped to a moment between the run's start and end plus that offset."""
        delay_ms = int(r["delay_ms"])
        self.assertGreaterEqual(delay_ms, 0)
        err_ms = delay_ms / 2 + 1  # + 1: whole milliseconds
        self.assertLessEqual(abs(int(r["offset_ms"]) - offset_s * 1000), err_ms, r)  # bound: NTP's arithmetic, the offset within half the delay
        step = self.stepped_to()
        self.assertGreaterEqual(step, before + offset_s - err_ms / 1000 - 0.01)  # bound: NTP's arithmetic, the step between the run's start and end
        self.assertLessEqual(step, after + offset_s + err_ms / 1000 + 0.01)

    def test_offset_and_step(self):
        self.srv.offset = 3600.25
        before = time.time()
        rc, r, line = self.run_sntp("-s")
        after = time.time()
        self.assertEqual(rc, 0, line)
        self.assertEqual(r["result"], "ok")
        self.assertEqual(r["server"], "127.0.0.1")
        self.assertEqual(r["addr"], "127.0.0.1")
        self.assertEqual(r["stratum"], "2")
        self.assertEqual(r["step"], "1")
        self.assertTrue(r["offset_ms"].startswith("+"), line)
        self.assert_offset_and_step(r, 3600.25, before, after)

    def test_negative_offset(self):
        self.srv.offset = -90.5
        before = time.time()
        rc, r, line = self.run_sntp("-s")
        after = time.time()
        self.assertEqual(rc, 0, line)
        self.assertTrue(r["offset_ms"].startswith("-"), line)
        self.assert_offset_and_step(r, -90.5, before, after)

    def test_query_only_does_not_step(self):
        rc, r, line = self.run_sntp()
        self.assertEqual(rc, 0, line)
        self.assertEqual(r["step"], "0")
        self.assertFalse(os.path.exists(self.step))

    def test_skip_file_holds_the_step(self):
        skip = os.path.join(self.dir, "asleep")
        open(skip, "w").close()
        self.addCleanup(os.remove, skip)
        rc, r, line = self.run_sntp("-s", "-x", skip)
        self.assertEqual(rc, 0, line)
        self.assertEqual(r["step"], "skipped")
        self.assertFalse(os.path.exists(self.step))

    def test_after_the_2036_era_change(self):
        # 2040-01-01: NTP seconds wrap in 2036; the offset is right across the change.
        self.srv.absolute = 2208988800.0
        rc, r, line = self.run_sntp("-s")
        self.assertEqual(rc, 0, line)
        # An era mistake is 2**32 s off; the rest is the host's time from the reply to the step.
        self.assertAlmostEqual(self.stepped_to(), 2208988800.0, delta=60)

    def test_a_clock_decades_behind(self):
        # As if rtc0 had lost its time: the server says now, the device's clock says 1970. Here the
        # server is set ahead of the client by as much instead, which is the same arithmetic.
        self.srv.offset = 56 * 365.25 * 86400
        before = time.time()
        rc, r, line = self.run_sntp("-s")
        after = time.time()
        self.assertEqual(rc, 0, line)
        self.assert_offset_and_step(r, self.srv.offset, before, after)

    def test_server_time_before_the_build_is_refused(self):
        self.srv.absolute = MIN_UNIX - 86400.0
        for args in (("-s",), ()):
            rc, r, line = self.run_sntp(*args)
            self.assertEqual(rc, 1, line)
            self.assertEqual(r["result"], "bad_time", line)
        self.assertFalse(os.path.exists(self.step))

    def test_bad_replies_are_ignored(self):
        for mode in ("wrong_origin", "client_mode", "unsynced", "stratum16", "short", "dispersion"):
            self.srv.mode = mode
            rc, r, line = self.run_sntp("-s", "-w", "1300", "-t", "3000")  # each mode waits out its try
            self.assertEqual(rc, 1, f"{mode}: {line}")
            self.assertEqual(r["result"], "bad_reply", f"{mode}: {line}")
            self.assertIn("127.0.0.1:bad_reply", r["tried"])
        self.assertFalse(os.path.exists(self.step))

    def test_a_good_reply_after_a_stray_one(self):
        def stray_then_good(srv, req):
            srv.pending = srv.reply(req)  # sent by run() after the stray one
            return srv.reply(req, origin=b"\x02" * 8)
        self.srv.mode = stray_then_good
        rc, r, line = self.run_sntp()
        self.assertEqual(rc, 0, line)
        self.assertEqual(r["result"], "ok")

    def test_kiss_of_death_goes_to_the_next_server(self):
        def kod_first(srv, req):
            return srv.reply(req, stratum=0) if srv.count == 1 else srv.reply(req)
        self.srv.mode = kod_first
        rc, r, line = self.run_sntp(servers=("127.0.0.1", "localhost"))
        self.assertEqual(rc, 0, line)
        self.assertEqual(r["server"], "localhost")
        self.assertEqual(self.srv.count, 2)

    def test_kiss_of_death_alone(self):
        self.srv.mode = "kod"
        rc, r, line = self.run_sntp()
        self.assertEqual(rc, 1)
        self.assertEqual(r["result"], "kod")
        self.assertEqual(r["tried"], "127.0.0.1:kod/RATE")

    def test_no_reply_is_bounded(self):
        self.srv.mode = "silent"
        rc, r, line = self.run_sntp("-w", "400", "-t", "30000", servers=("127.0.0.1", "127.0.0.1"))
        self.assertEqual(rc, 1, line)
        # Each try ended at its own wait (no_reply, both): had one waited out the total, the result would be timeout.
        self.assertEqual(r["result"], "no_reply")
        self.assertEqual(r["tried"], "127.0.0.1:no_reply,127.0.0.1:no_reply")

    def test_total_time_is_a_hard_limit(self):
        self.srv.mode = "silent"
        rc, r, line = self.run_sntp("-w", "5000", "-t", "1000", servers=("127.0.0.1", "127.0.0.1", "127.0.0.1"))
        self.assertEqual(rc, 1, line)
        # The total (1 s, the alarm's whole second) ended it, long before the first server's own wait (5 s) would have:
        # by its result and the run's own ms (the alarm line's ms is the elapsed time, not the asked total).
        # A timing check: the job test_time_timing runs it alone.
        self.assertEqual(r["result"], "timeout", line)
        self.assertGreaterEqual(int(r["ms"]), 1000, line)
        self.assertLess(int(r["ms"]), 2000, line)

    def test_nothing_listening(self):
        port = self.srv.port
        self.srv.close()
        p = subprocess.run([self.exe, "-p", str(port), "-w", "500", "-t", "2000", "127.0.0.1"], capture_output=True,
                           text=True, timeout=10)
        r = parse(p.stdout)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(r["result"], "no_reply")

    def test_name_that_does_not_resolve(self):
        rc, r, line = self.run_sntp("-t", "5000", servers=("name.invalid",))
        self.assertEqual(rc, 1, line)
        if r["result"] == "timeout":
            # The host's lookup outlasted the total: the alarm's line names the server before it is in tried.
            self.assertEqual((r["server"], r["tried"]), ("name.invalid", "none"), line)
        else:
            self.assertEqual((r["result"], r["tried"]), ("dns_failed", "name.invalid:dns_failed"), line)

    def test_usage(self):
        for args in ([], ["-t", "x", "a"], ["-p", "0", "a"], ["-q", "a"]):
            p = subprocess.run([self.exe, *args], capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 2, args)
            self.assertEqual(p.stdout, "")

    def test_request_is_a_version_4_client_with_a_random_transmit_field(self):
        seen = []

        def capture(srv, req):
            seen.append(req)
            return srv.reply(req)
        self.srv.mode = capture
        self.run_sntp()
        self.run_sntp()
        self.assertEqual(len(seen), 2)
        for req in seen:
            self.assertEqual(len(req), 48)
            self.assertEqual(req[0], 0x23)
            self.assertEqual(req[1:40], b"\0" * 39)
        self.assertNotEqual(seen[0][40:48], seen[1][40:48])


class PpsntpBinary(unittest.TestCase):
    """The aarch64 binary images carry: packages/ppsntp's build in the build cache (built when missing)."""

    def setUp(self):
        self.pin = PINS["time_sync"]["binaries"]["ppsntp"]
        with open(common.pinned_file(ROOT, self.pin), "rb") as fh:
            self.data = fh.read()

    def test_pinned_static_and_listed(self):
        self.assertEqual(hashlib.sha256(self.data).hexdigest(), self.pin["sha256"])
        self.assertEqual(len(self.data), self.pin["bytes"])
        info = common.elf_deps.parse_elf(self.data)
        self.assertEqual(info["machine"], "AArch64")
        self.assertIsNone(info["interp"])
        self.assertEqual(info["needed"], [])
        # The build cache's entry is the build of the checked-out source (its key covers it): the pin is what it gives.
        self.assertEqual((self.pin["package"], self.pin["output"]), ("ppsntp", "ppsntp"))
        self.assertIn("packages/ppsntp/ppsntp.c", sys.modules["pkg"].key_doc("ppsntp")["inputs"])

    def test_strings_say_what_it_does(self):
        for s in (b"result=ok server=%s addr=%s stratum=%d offset_ms=%s%lld delay_ms=%lld step=%s ms=%lld",
                  b"result=timeout server=%s tried=%s ms=", b"/dev/urandom"):
            self.assertIn(s, self.data)

    @unittest.skipUnless(shutil.which("docker"), "needs Docker")
    def test_runs_on_arm64(self):
        if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode:
            self.skipTest(f"needs the arm64 image {IMAGE}")
        d = os.path.dirname(common.pinned_file(ROOT, self.pin))  # the build cache's entry (ppsntp in it)
        p = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network", "none",
                            "-v", f"{d}:/b:ro", IMAGE, "/b/ppsntp", "-t", "1000", "-w", "300", "127.0.0.1"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(parse(p.stdout)["result"], "no_reply", p.stdout)
        p = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network", "none",
                            "-v", f"{d}:/b:ro", IMAGE, "/b/ppsntp"], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2)


SH = "#!/t/bb/sh\n"
STUBS = {
    # ppsntp: logs its arguments, prints $FAKE/sntp_out (or a good line); with $FAKE/sntp_hold, only once the test
    # has made $FAKE/sntp_go (a query that lasts as long as the test wants, whatever the host's load).
    "ppsntp": r'''
echo "ppsntp $*" >>"$TLOG"
[ -e "$FAKE/sntp_touch" ] && : >"$(cat "$FAKE/sntp_touch")"
if [ -e "$FAKE/sntp_hold" ]; then while [ ! -e "$FAKE/sntp_go" ]; do sleep 0.05; done; fi
# A program that never ends, as one process (the real client is one): KILL ends it.
[ -e "$FAKE/sntp_hang" ] && exec sleep 30
if [ -e "$FAKE/sntp_out" ]; then cat "$FAKE/sntp_out"; else
echo "result=ok server=time.cloudflare.com addr=203.0.113.5 stratum=3 offset_ms=+1234 delay_ms=21 step=1 ms=40"; fi
exit "$(cat "$FAKE/sntp_rc" 2>/dev/null || echo 0)"
''',
    "hwclock": r'''
echo "hwclock $*" >>"$TLOG"
exit "$(cat "$FAKE/hwclock_rc" 2>/dev/null || echo 0)"
''',
    "ip": r'''
echo "ip $*" >>"$TLOG"
exit 0
''',
}


# The job's own start (PPTIME_SELF): the real pptime, sourced, with its one retry wait (sleep RETRY_S) on a stand-in
# clock when FAKE_RETRY_GATE is set: "retry wait" in commands.log, then nothing until the test makes that file. A
# function runs ahead of BusyBox's own sleep applet.
CLOCK_WRAPPER = r'''
sleep() {
    if [ -n "${FAKE_RETRY_GATE:-}" ] && [ "$1" = "$PPTIME_RETRY_S" ]; then
        echo "retry wait" >>"$TLOG"
        while [ ! -e "$FAKE_RETRY_GATE" ]; do command sleep 0.05; done
        return 0
    fi
    command sleep "$@"
}
. "$PPTIME_REAL"
'''


def docker_ok():
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@unittest.skipUnless(docker_ok(), f"needs Docker and the arm64 image {IMAGE}")
class Pptime(unittest.TestCase):
    """pptime and the DHCP script's call to it, under BusyBox ash."""

    @classmethod
    def setUpClass(cls):
        cls.top = tempfile.mkdtemp(prefix="timetest-")
        bb_dir = os.path.join(cls.top, "bb")
        os.makedirs(bb_dir)
        pins = PINS["busybox"]
        blob = common.extract_deb_member(common.busybox_deb(ROOT, pins), pins["deb_member"])
        assert hashlib.sha256(blob).hexdigest() == pins["binary_sha256"]
        with open(os.path.join(bb_dir, "busybox"), "wb") as fh:
            fh.write(blob)
        os.chmod(os.path.join(bb_dir, "busybox"), 0o755)
        for applet in common.read_applets(blob):
            if "/" not in applet and applet != "busybox":
                os.symlink("busybox", os.path.join(bb_dir, applet))
        cls.container = f"a10cfw-timetest-{os.getpid()}"
        cls.life = lifeline.start(["--init", "--name", cls.container, "--pull=never", "--platform", "linux/arm64",
                                   "--network", "none", "-v", f"{cls.top}:/t", IMAGE], "/t/bb/sh")

    @classmethod
    def tearDownClass(cls):
        lifeline.stop(cls.life, cls.container)
        shutil.rmtree(cls.top, ignore_errors=True)

    @classmethod
    def sh(cls, script, env=None, timeout=60):
        cmd = ["docker", "exec"]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [cls.container, "/t/bb/sh", "-c", script]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    def setUp(self):
        name = self.id().split(".")[-1]
        self.case = f"/t/{name}"
        self.host = os.path.join(self.top, name)
        self.root = os.path.join(self.host, "root")
        for sub in ("proc", "run/paperplane", "run/ppwifi", "mnt/games/PaperPlane", "usr/sbin", "fake"):
            os.makedirs(os.path.join(self.root, sub))
        with open(os.path.join(self.root, "proc", "mounts"), "w") as fh:
            fh.write("/dev/mmcblk0p2 / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw,noatime 0 0\n")
        lib = os.path.join(self.host, "lib")
        os.makedirs(lib)
        for n in os.listdir(os.path.join(SYSTEM, "lib", "paperplane")):
            with open(os.path.join(SYSTEM, "lib", "paperplane", n)) as fh:
                text = fh.read()
            with open(os.path.join(lib, n), "w") as fh:
                fh.write(text.replace("#!/bin/sh\n", SH, 1))
            os.chmod(os.path.join(lib, n), 0o755)
        stubs = os.path.join(self.host, "stubs")
        os.makedirs(stubs)
        for n, body in STUBS.items():
            target = os.path.join(self.root, "usr/sbin", n) if n == "ppsntp" else os.path.join(stubs, n)
            with open(target, "w") as fh:
                fh.write(SH + body)
            os.chmod(target, 0o755)
        with open(os.path.join(stubs, "pptime-job"), "w") as fh:
            fh.write(SH + CLOCK_WRAPPER)
        os.chmod(os.path.join(stubs, "pptime-job"), 0o755)
        # The logger's FIFO: wake_logger writes to it with <>, which needs one.
        self.sh(f"/t/bb/mkfifo {self.case}/root/run/paperplane/log.fifo")
        self.env = {"PAPERPLANE_ROOT": f"{self.case}/root", "PAPERPLANE_LIB": f"{self.case}/lib",
                    "PAPERPLANE_PATH": f"{self.case}/stubs:/t/bb", "PPTIME_SELF": f"{self.case}/stubs/pptime-job",
                    "PPTIME_REAL": f"{self.case}/lib/pptime",
                    "PPTIME_HWCLOCK": f"{self.case}/stubs/hwclock", "PPWIFI_IP": f"{self.case}/stubs/ip",
                    "TLOG": f"{self.case}/commands.log", "FAKE": f"{self.case}/root/fake",
                    # The one retry after a failure: far off unless a test is about it.
                    "PPTIME_RETRY_S": "3600"}

    # Every file the scripts read that a test writes or removes once the case has started is written or removed
    # inside the container: on the Mac, Docker's file sharing let a running case read a host-side change late (a
    # servers file read at its old length, "a b c" of "a b c d e"; a removed sntp_out still listed, then empty),
    # under the suites' load.
    def cpath(self, path):
        return "/t/" + os.path.relpath(path, self.top)

    def put(self, path, text=""):
        """PATH (on the host) holds TEXT, written in the container."""
        r = container_exec.put(self.container, "/t/bb/sh", self.cpath(path), text)
        self.assertEqual(r.returncode, 0, r.stderr)

    def drop(self, *paths):
        """Removes PATHS (on the host) in the container."""
        r = self.sh("rm -rf " + " ".join(f"'{self.cpath(p)}'" for p in paths))
        self.assertEqual(r.returncode, 0, r.stderr)

    def fake(self, name, text):
        self.put(os.path.join(self.root, "fake", name), text)

    def pptime(self, *args, env=None):
        e = dict(self.env, **(env or {}))
        return self.sh(f"{self.case}/lib/pptime " + " ".join(args), e)

    def log(self):
        p = os.path.join(self.root, "run/paperplane/time.log")
        return open(p).read() if os.path.exists(p) else ""

    def cmds(self):
        p = os.path.join(self.host, "commands.log")
        return open(p).read() if os.path.exists(p) else ""

    def wait_lines(self, count=1, timeout=60):  # hang guard
        end = time.time() + timeout
        while time.time() < end:
            lines = [l for l in self.log().splitlines() if " sync " in l]
            if len(lines) >= count and not os.path.isdir(os.path.join(self.root, "run/pptime/lock")):
                return lines
            time.sleep(0.1)
        self.fail(f"{count} sync lines never came:\n{self.log()}\n{self.cmds()}")

    def jobs(self):
        """This case's pptime jobs running in the container."""
        return [l for l in self.sh("ps").stdout.splitlines() if "__job" in l and self.case + "/" in l]

    def status(self):
        out = self.pptime("status").stdout
        return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)

    def connected(self):
        self.put(os.path.join(self.root, "run/ppwifi/state"), "on\n")
        self.put(os.path.join(self.root, "run/ppwifi/lease"), "ip=192.0.2.20/24\n")

    def retry_gate(self):
        """The retry's stand-in clock (CLOCK_WRAPPER): the env for pptime, and the file that ends the wait."""
        gate = os.path.join(self.root, "fake", "retry_go")
        return {"FAKE_RETRY_GATE": self.cpath(gate)}, gate

    def wait_cmd(self, text, timeout=60):  # hang guard
        end = time.time() + timeout
        while time.time() < end:
            if text in self.cmds():
                return
            time.sleep(0.05)
        self.fail(f"{text!r} never came:\n{self.cmds()}")

    def wait_no_job(self, timeout=60):  # hang guard
        """Until this case has no pptime process left, a job's start included (spawn: setsid "$SELF" __job, SELF
        the stand-in pptime-job): whatever a job would still do is done. By this case's path: the cases share one
        container, and an earlier case's job can still be in its hour-long retry wait."""
        end = time.time() + timeout
        while time.time() < end:
            ps = self.sh("for d in /proc/[0-9]*; do /t/bb/tr '\\0' ' ' <$d/cmdline 2>/dev/null; echo; done").stdout.splitlines()
            if not [l for l in ps if f"{self.case}/" in l and "pptime" in l]:
                return
            time.sleep(0.05)
        self.fail(f"a pptime job never ended:\n{self.log()}\n{self.cmds()}")

    # ----------------------------------------------------------------- tests

    def test_sync_sets_the_clock_then_the_rtc_and_logs_one_line(self):
        r = self.pptime("sync", "lease")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = self.wait_lines()[0]
        w = parse(line)
        self.assertEqual(w["result"], "ok")
        self.assertEqual(w["why"], "lease")
        self.assertEqual(w["server"], "time.cloudflare.com")
        self.assertEqual(w["offset_ms"], "+1234")
        self.assertEqual(w["rtc"], "ok")
        self.assertEqual(w["sntp_ms"], "40")
        self.assertTrue(w["ms"].isdigit())
        cmds = self.cmds().splitlines()
        self.assertEqual(cmds[0], f"ppsntp -s -t 6000 -w 2000 -x {self.case}/root/run/ppwifi/asleep "
                                  "time.cloudflare.com time.google.com")
        self.assertEqual(cmds[1], "hwclock -w -u -f /dev/rtc0")
        st = self.status()
        self.assertEqual(st["available"], "1")
        self.assertEqual(st["auto"], "1")
        self.assertEqual(st["busy"], "0")
        self.assertIn("result=ok", st["last"])
        self.assertTrue(st["last_ok_ms"].isdigit())

    def test_a_lease_soon_after_a_good_sync_does_nothing_but_now_does(self):
        self.pptime("sync", "lease")
        self.wait_lines(1)
        self.pptime("sync", "lease")
        lines = self.wait_lines(2)
        self.assertIn("sync skipped why=lease last_ok_s_ago=", lines[1])
        self.assertEqual(self.cmds().count("ppsntp "), 1)
        self.pptime("sync", "now")
        lines = self.wait_lines(3)
        self.assertIn("result=ok why=now", lines[2])
        self.assertEqual(self.cmds().count("ppsntp "), 2)

    def test_a_lease_after_a_failed_sync_tries_again(self):
        self.fake("sntp_out", "result=no_reply server=time.google.com tried=time.cloudflare.com:no_reply,"
                              "time.google.com:no_reply ms=6001\n")
        self.fake("sntp_rc", "1")
        self.pptime("sync", "lease")
        line = self.wait_lines(1)[0]
        self.assertIn("sync result=no_reply why=lease server=time.google.com "
                      "tried=time.cloudflare.com:no_reply,time.google.com:no_reply rc=1 rtc=none sntp_ms=6001", line)
        self.assertNotIn("hwclock", self.cmds())
        self.assertNotIn("last_ok_ms", self.status())
        self.drop(os.path.join(self.root, "fake/sntp_out"), os.path.join(self.root, "fake/sntp_rc"))
        self.pptime("sync", "lease")
        self.assertIn("result=ok", self.wait_lines(2)[1])

    NO_REPLY = ("result=no_reply server=time.google.com tried=time.cloudflare.com:no_reply,"
                "time.google.com:no_reply ms=6001\n")

    def failing(self, out=None):
        self.fake("sntp_out", out or self.NO_REPLY)
        self.fake("sntp_rc", "1")

    def answering(self):
        self.drop(os.path.join(self.root, "fake/sntp_out"), os.path.join(self.root, "fake/sntp_rc"))

    def test_a_failed_sync_is_tried_once_more(self):
        self.connected()
        self.failing()
        env, gate = self.retry_gate()
        self.pptime("sync", "lease", env=dict(env, PPTIME_RETRY_S="3"))
        first = self.wait_lines(1)[0]
        self.wait_cmd("retry wait")
        self.answering()
        self.assertIn("result=no_reply why=lease", first)
        self.assertTrue(first.endswith(" retry_in_s=3"), first)
        self.assertEqual(self.status()["busy"], "0", "the lock is let go for the wait")
        self.put(gate)
        second = self.wait_lines(2)[1]
        self.assertIn("sync result=ok why=retry ", second)
        self.assertIn("rtc=ok", second)
        self.assertEqual(self.cmds().count("ppsntp "), 2)

    def test_a_failed_retry_is_not_tried_again(self):
        # The retry's wait on the stand-in clock, its gate open: a second retry would come at once, and the job's
        # end shows whether it came.
        self.connected()
        self.failing()
        env, gate = self.retry_gate()
        self.put(gate)
        self.pptime("sync", "lease", env=dict(env, PPTIME_RETRY_S="1"))
        lines = self.wait_lines(2)
        self.assertIn("why=lease", lines[0])
        self.assertIn("result=no_reply why=retry ", lines[1])
        self.assertNotIn("retry_in_s", lines[1])
        self.wait_no_job()
        self.assertEqual(self.cmds().count("retry wait"), 1)
        self.assertEqual(len([l for l in self.log().splitlines() if " sync " in l]), 2, self.log())
        self.assertEqual(self.cmds().count("ppsntp "), 2)

    def test_no_retry_without_the_lease(self):
        self.failing()
        self.pptime("sync", "lease", env={"PPTIME_RETRY_S": "1"})
        lines = self.wait_lines(2)
        self.assertIn("sync skipped why=retry no_lease=1", lines[1])
        self.assertEqual(self.cmds().count("ppsntp "), 1)

    def test_no_retry_after_a_good_sync_meanwhile(self):
        self.connected()
        self.failing()
        env, gate = self.retry_gate()
        self.pptime("sync", "lease", env=dict(env, PPTIME_RETRY_S="3"))
        self.wait_lines(1)
        self.wait_cmd("retry wait")
        self.answering()
        self.pptime("sync", "now")
        self.assertIn("result=ok why=now", self.wait_lines(2)[1])
        self.put(gate)
        self.assertIn("sync skipped why=retry last_ok_s_ago=", self.wait_lines(3)[2])
        self.assertEqual(self.cmds().count("ppsntp "), 2)

    def test_no_retry_after_a_kiss_of_death(self):
        self.connected()
        self.failing("result=kod server=time.google.com code=RATE tried=time.cloudflare.com:kod ms=50\n")
        # The retry's wait on the stand-in clock, its gate open: a retry would come at once.
        env, gate = self.retry_gate()
        self.put(gate)
        self.pptime("sync", "lease", env=dict(env, PPTIME_RETRY_S="1"))
        line = self.wait_lines(1)[0]
        self.assertIn("result=kod", line)
        self.assertNotIn("retry_in_s", line)
        self.wait_no_job()
        self.assertNotIn("retry wait", self.cmds())
        self.assertEqual(len([l for l in self.log().splitlines() if " sync " in l]), 1, self.log())

    def test_off_on_games_skips_and_auto_saves_the_choice(self):
        r = self.pptime("auto", "off")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.root, "mnt/games/PaperPlane/time/auto")) as fh:
            self.assertEqual(fh.read(), "0\n")
        self.assertEqual(self.status()["auto"], "0")
        self.pptime("sync", "lease")
        self.assertIn("sync skipped why=lease auto=off", self.wait_lines(1)[0])
        self.assertNotIn("ppsntp", self.cmds())
        # On again, not connected: saved, no sync.
        self.pptime("auto", "on")
        time.sleep(0.5)  # window: a sync while not connected would start in this time
        self.assertEqual(self.status()["auto"], "1")
        self.assertNotIn("ppsntp", self.cmds())
        self.assertIn(" auto on", self.log())
        # On while connected: a sync at once.
        self.pptime("auto", "off")
        self.connected()
        self.pptime("auto", "on")
        self.assertIn("result=ok why=now", self.wait_lines(2)[1])

    def test_auto_without_games_is_refused(self):
        self.put(os.path.join(self.root, "proc", "mounts"), "/dev/mmcblk0p2 / ext4 ro 0 0\n")
        self.assertEqual(self.pptime("auto", "off").returncode, 1)
        self.assertEqual(self.pptime("auto", "maybe").returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.root, "mnt/games/PaperPlane/time")))

    def test_no_sntp_client_means_nothing_happens(self):
        self.drop(os.path.join(self.root, "usr/sbin/ppsntp"))
        self.assertEqual(self.pptime("sync", "lease").returncode, 0)
        time.sleep(0.5)  # window: a sync would be logged in this time
        self.assertEqual(self.log(), "")
        self.assertEqual(self.status()["available"], "0")
        self.connected()
        self.assertEqual(self.pptime("auto", "on").returncode, 0)
        time.sleep(0.5)  # window: a sync would be logged in this time
        self.assertNotIn(" sync ", self.log())

    def test_not_during_a_sleep_or_power_off(self):
        for n, flag in enumerate(("run/ppwifi/asleep", "run/ppwifi/shutdown", "run/paperplane/shutting_down")):
            self.put(os.path.join(self.root, flag))
            self.pptime("sync", "now")
            self.assertIn("sync skipped why=now sleep_or_poweroff=1", self.wait_lines(n + 1)[n])
            self.drop(os.path.join(self.root, flag))
        self.assertEqual(self.cmds(), "")

    def test_a_sleep_that_starts_during_the_query_keeps_the_rtc_as_it_is(self):
        self.fake("sntp_touch", f"{self.case}/root/run/ppwifi/asleep")
        self.pptime("sync", "now")
        self.assertIn("rtc=skipped", self.wait_lines(1)[0])
        self.assertNotIn("hwclock", self.cmds())

    def test_a_held_step_writes_no_rtc(self):
        self.fake("sntp_out", "result=ok server=time.cloudflare.com addr=203.0.113.5 stratum=3 offset_ms=+5 "
                              "delay_ms=21 step=skipped ms=40\n")
        self.pptime("sync", "now")
        line = self.wait_lines(1)[0]
        self.assertIn("step=skipped rtc=none", line)
        self.assertNotIn("hwclock", self.cmds())

    def test_rtc_write_failure_is_logged(self):
        self.fake("hwclock_rc", "1")
        self.pptime("sync", "now")
        self.assertIn("result=ok", self.wait_lines(1)[0])
        self.assertIn("rtc=failed", self.wait_lines(1)[0])

    def test_a_stuck_client_is_killed(self):
        self.fake("sntp_hang", "")
        t = time.time()
        self.pptime("sync", "now", env={"PPTIME_T_SNTP_KILL": "1"})
        # The kill is the script's own (timeout -s KILL after 1 s: rc=137 below); the host's clock only catches a hang.
        line = self.wait_lines(1, timeout=30)[0]
        self.assertLess(time.time() - t, 30)  # hang guard: the script's own 1 s KILL ends it
        self.assertIn("sync result=killed why=now", line)
        self.assertIn("rc=137", line)
        self.assertEqual(self.status()["busy"], "0")

    def test_one_sync_at_a_time(self):
        self.fake("sntp_hold", "")
        self.pptime("sync", "now")
        self.wait_cmd("ppsntp ")  # the query is under way, held until sntp_go
        self.assertEqual(self.status()["busy"], "1")
        self.pptime("sync", "now")
        # The second job, there once pptime returns, finds the lock held and ends: only then is the first let go.
        end = time.time() + 30  # hang guard
        while len(self.jobs()) > 1 and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(len(self.jobs()), 1, self.jobs())
        self.fake("sntp_go", "")
        self.wait_lines(1)
        time.sleep(1.5)  # window: a second query would start in this time
        self.assertEqual(self.cmds().count("ppsntp "), 1)

    def test_a_stale_lock_is_broken(self):
        self.put(os.path.join(self.root, "run/pptime/lock/pid"), "999999\n")
        self.pptime("sync", "now")
        self.assertIn("result=ok", self.wait_lines(1)[0])

    def test_servers_from_games(self):
        d = os.path.join(self.root, "mnt/games/PaperPlane/time")
        self.put(os.path.join(d, "servers"), "ntp.example 192.0.2.123\n")
        self.pptime("sync", "now")
        self.wait_lines(1)
        self.assertIn(" ntp.example 192.0.2.123\n", self.cmds())
        for bad in ("-s evil.example\n", "a;b\n", "$(x)\n", "a b c d e\n"):
            self.put(os.path.join(d, "servers"), bad)
            self.put(os.path.join(self.host, "commands.log"))
            n = len(self.wait_lines(1))
            self.pptime("sync", "now")
            self.wait_lines(n + 1)
            self.assertIn(" time.cloudflare.com time.google.com\n", self.cmds(), bad)

    def test_usage(self):
        self.assertEqual(self.pptime("sync", "soon").returncode, 2)
        self.assertEqual(self.pptime("frob").returncode, 2)

    def test_dhcp_bound_starts_a_sync_and_renew_does_not(self):
        env = dict(self.env, interface="wlan0", ip="198.51.100.3", mask="24", router="198.51.100.1",
                   dns="203.0.113.53", lease="600")
        self.put(os.path.join(self.root, "run/ppwifi/state"), "on\n")
        r = self.sh(f"{self.case}/lib/ppwifi-dhcp.sh renew", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        time.sleep(0.5)  # window: a sync started by renew would show in this time
        self.assertNotIn("ppsntp", self.cmds())
        # bound returns while the query is still held (sntp_hold): it never waits for the sync.
        self.fake("sntp_hold", "")
        r = self.sh(f"{self.case}/lib/ppwifi-dhcp.sh bound", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("result=", self.log())
        self.fake("sntp_go", "")
        self.assertIn("result=ok why=lease", self.wait_lines(1)[0])
        # The address and the route came first, then the query.
        cmds = self.cmds()
        self.assertLess(cmds.rindex("ip -4 route add default"), cmds.index("ppsntp "))

    def test_status_is_key_value_only(self):
        for line in self.pptime("status").stdout.splitlines():
            self.assertRegex(line, r"^[a-z_]+=")


class Staging(unittest.TestCase):
    def test_timeout_and_hwclock_are_in_the_image(self):
        for name in ("timeout", "hwclock", "setsid", "renice", "ionice"):
            self.assertIn(name, common.REQUIRED_APPLETS)

    def test_ppsntp_is_staged_with_the_wifi_tools(self):
        self.assertEqual(common.TIME_TOOLS, ("ppsntp",))
        self.assertEqual(common.WIFI_TOOLS_DIR, "usr/sbin")


if __name__ == "__main__":
    unittest.main()
