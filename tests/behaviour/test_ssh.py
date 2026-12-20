#!/usr/bin/env python3
"""Tests of the SSH server and the game sampler (tools/device/).

    python3 -I tests/behaviour/test_ssh.py

Pins: dropbear and sftp-server (from the build cache) against the chip's ssh pins. Server: ppssh with them in an arm64
container (no network), logging in from inside it with dbclient-test: password, key, scp, sftp, Wi-Fi off and stops.
Sampler and Cap: tools/device/ppsample.sh and ppcap.sh against a busy stand-in process and a stand-in /sys and
fdinfo. Skipped without Docker or the client. The stand-ins are shaped from source.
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
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, ROOT)  # image/
from image import common  # noqa: E402

PINS = locks.read(ROOT, "chips/rk3326/chip.json")
SSH = PINS["ssh"]
with open(os.path.join(ROOT, "sdk", "musl", "sdk.json")) as fh:
    BASE_IMAGE = json.load(fh)["base_image"]  # the musl SDK's base image, which built the programs


def cached(package, output):
    """A package's output in the build cache (built first when missing); a path that is not there when it cannot be
    built here (no Docker), so the classes that need it skip."""
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "pkg.py"), "path", package, output],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else os.path.join(ROOT, "work", "no-" + output)


CLIENT = cached("dropbear", "dbclient-test")
DEFAULT_PASSWORD = "paperplane"


def sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def have_docker():
    return shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def have_base_image():
    return subprocess.run(["docker", "image", "inspect", BASE_IMAGE], capture_output=True).returncode == 0


class Pins(unittest.TestCase):
    def test_binaries_match_pins(self):
        """The build cache's builds are the pinned ones."""
        self.assertEqual({n: (SSH["binaries"][n]["package"], SSH["binaries"][n]["output"]) for n in common.SSH_TOOLS},
                         {"dropbear": ("dropbear", "dropbear"), "sftp-server": ("openssh-sftp", "sftp-server")})
        for name in common.SSH_TOOLS:
            pin = SSH["binaries"][name]
            path = common.pinned_file(ROOT, pin)
            self.assertEqual(sha256_file(path), pin["sha256"], name)
            self.assertEqual(os.path.getsize(path), pin["bytes"], name)

    def test_static_aarch64(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import elf_deps
        for name in common.SSH_TOOLS:
            with open(common.pinned_file(ROOT, SSH["binaries"][name]), "rb") as fh:
                info = elf_deps.parse_elf(fh.read())
            self.assertEqual(info["machine"], "AArch64", name)
            self.assertFalse(info.get("interp") or info.get("needed"), name)

    def test_h700_pins_are_copies(self):
        h700 = locks.read(ROOT, "chips/h700/chip.json")["wireless"]["tools"]["binaries"]
        for name in common.SSH_TOOLS:
            self.assertEqual(h700[name], SSH["binaries"][name], name)

    def test_shadow_is_roots_default_password(self):
        with open(os.path.join(ROOT, "system", "etc", "shadow")) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 1)
        name, hashed = lines[0].split(":")[:2]
        self.assertEqual(name, "root")
        self.assertTrue(hashed.startswith("$6$"), "SHA-512 crypt")
        self.assertEqual(common.overlay_mode("etc/shadow"), 0o600)

    def test_sources_are_the_pinned_tarballs(self):
        for name in ("dropbear", "openssh-sftp"):
            with open(os.path.join(ROOT, "packages", name, "package.json")) as fh:
                src = json.load(fh)["source"]
            self.assertRegex(src["sha256"], r"^[0-9a-f]{64}$", name)
            self.assertTrue(src["url"].startswith("https://snapshot.debian.org/archive/debian/20261101T000000Z/"), name)


SERVER_SCRIPT = r"""
set -u
ln -s /bin/busybox /bin/setsid 2>/dev/null
cp /p/dropbear /p/sftp-server /usr/sbin/
ln -sf dropbear /usr/sbin/dropbearkey; ln -sf dropbear /usr/sbin/scp
cp /client /usr/bin/dbclient
cp /sys2/etc/passwd /sys2/etc/shadow /etc/; chmod 600 /etc/shadow
mkdir -p /run/paperplane /run/user/0 /run/ppwifi; echo on >/run/ppwifi/state
L=/lib/paperplane
say() { echo "@@ $*"; }
$L/ppssh on; say "on $($L/ppssh status | tr '\n' ' ')"
say "enabled $(cat /mnt/games/PaperPlane/ssh/enabled)"
export DROPBEAR_PASSWORD=__PW__
say "login $(dbclient -y -T root@127.0.0.1 'id -un; echo $PATH' 2>/dev/null | tr '\n' ' ')"
say "wrong $(DROPBEAR_PASSWORD=wrong dbclient -y -T root@127.0.0.1 'echo IN' 2>/dev/null)"
dropbearkey -t ed25519 -f /tmp/k >/dev/null 2>&1
dropbearkey -y -f /tmp/k | grep '^ssh-' >/mnt/games/PaperPlane/ssh/authorized_keys
H1=$(sha256sum /mnt/games/PaperPlane/ssh/hostkey_ed25519)
$L/ppssh off; $L/ppssh on
H2=$(sha256sum /mnt/games/PaperPlane/ssh/hostkey_ed25519)
[ "$H1" = "$H2" ] && say "hostkey same"
say "key $(DROPBEAR_PASSWORD= dbclient -y -T -i /tmp/k root@127.0.0.1 'echo key-ok' 2>/dev/null)"
echo payload >/tmp/src.txt
scp -S /usr/bin/dbclient /tmp/src.txt root@127.0.0.1:/tmp/dst.txt && say "scp-to $(cat /tmp/dst.txt)"
scp -S /usr/bin/dbclient root@127.0.0.1:/tmp/src.txt /tmp/back.txt && say "scp-from $(cat /tmp/back.txt)"
say "sftp $( (printf '\000\000\000\005\001\000\000\000\003'; sleep 1) | dbclient -y -s root@127.0.0.1 sftp 2>/dev/null | od -An -tx1 | head -1 | tr -s ' ')"
dbclient -y -T root@127.0.0.1 'sleep 300' >/dev/null 2>&1 &
n() { ps -o comm | grep -c "^$1\$"; }
# Until the session's sleep 300 runs.
i=0; while [ "$(n sleep)" -lt 1 ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i + 1)); done
say "sleeps-before $(n sleep)"
$L/ppssh stop test
i=0; while [ "$(n sleep)$(n dropbear)" != 00 ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i + 1)); done
say "after-stop sleeps=$(ps -o comm | grep -c '^sleep$') dropbears=$(ps -o comm | grep -c '^dropbear$') $($L/ppssh status | tr '\n' ' ')"
$L/ppssh on
say "inside $(dbclient -y -T root@127.0.0.1 '/lib/paperplane/ppssh stop inside; echo still-here' 2>/dev/null)"
$L/ppssh stop
echo off >/run/ppwifi/state
$L/ppssh follow
say "wifi-off dropbears=$(ps -o comm | grep -c '^dropbear$') $($L/ppssh status | tr '\n' ' ')"
say "log"; cat /run/paperplane/ssh.log
"""


@unittest.skipUnless(have_docker() and os.path.exists(CLIENT), "needs Docker and the build cache's dbclient-test")
class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not have_base_image():
            raise unittest.SkipTest(f"{BASE_IMAGE} is not pulled")
        cls.tmp = tempfile.mkdtemp(prefix="pp-ssh-test-")
        games = os.path.join(cls.tmp, "games", "PaperPlane")
        os.makedirs(games)
        script = os.path.join(cls.tmp, "t.sh")
        with open(script, "w") as fh:
            fh.write(SERVER_SCRIPT.replace("__PW__", DEFAULT_PASSWORD))
        programs = os.path.join(cls.tmp, "p")
        os.makedirs(programs)
        for name in common.SSH_TOOLS:
            shutil.copy(common.pinned_file(ROOT, SSH["binaries"][name]), os.path.join(programs, name))
        r = subprocess.run(
            ["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network", "none",
             "-v", programs + ":/p:ro", "-v", CLIENT + ":/client:ro",
             "-v", os.path.join(ROOT, "system", "lib", "paperplane") + ":/lib/paperplane:ro",
             "-v", os.path.join(ROOT, "system") + ":/sys2:ro", "-v", os.path.join(cls.tmp, "games") + ":/mnt/games",
             "-v", script + ":/t.sh:ro", BASE_IMAGE, "sh", "/t.sh"],
            capture_output=True, text=True, timeout=180)
        cls.out = r.stdout
        cls.lines = {l[3:].split(" ", 1)[0]: l[3:] for l in r.stdout.splitlines() if l.startswith("@@ ")}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def line(self, key):
        self.assertIn(key, self.lines, self.out)
        return self.lines[key]

    def test_on_saves_and_starts(self):
        self.assertIn("state=on", self.line("on"))
        self.assertEqual(self.line("enabled"), "enabled 1")

    def test_password_login_as_root(self):
        self.assertEqual(self.line("login"), "login root /usr/sbin:/usr/bin:/sbin:/bin ")
        self.assertEqual(self.line("wrong"), "wrong ")

    def test_key_login_and_host_key_kept(self):
        self.assertEqual(self.line("key"), "key key-ok")
        self.line("hostkey")

    def test_scp_both_ways_and_sftp(self):
        self.assertEqual(self.line("scp-to"), "scp-to payload")
        self.assertEqual(self.line("scp-from"), "scp-from payload")
        # SSH_FXP_VERSION (2), version 3.
        self.assertIn(" 02 00 00 00 03", self.line("sftp"))

    def test_stop_ends_sessions(self):
        self.assertEqual(self.line("sleeps-before"), "sleeps-before 1")
        self.assertIn("after-stop sleeps=0 dropbears=0 enabled=1 state=off", self.line("after-stop"))

    def test_stop_from_a_session_leaves_its_caller(self):
        self.assertEqual(self.line("inside"), "inside still-here")
        self.assertIn("stop why=inside", self.out)
        self.assertIn("from_session=1", self.out)

    def test_follow_with_wifi_off_stops(self):
        self.assertIn("wifi-off dropbears=0 enabled=1 state=off", self.line("wifi-off"))


# A stand-in /sys for the RG SP's CPU and GPU clocks (Linux 7.2: drivers/devfreq/devfreq.c,
# drivers/cpufreq/cpufreq.c; the steps from the default device tree and the CPU table's rows for
# the unit's speed bin, as read from source). cpu0/cpufreq is a link to policy0, as in sysfs.
FAKE_SYS = r"""
F=$1
G=$F/sys/class/devfreq/1800000.gpu
C=$F/sys/devices/system/cpu/cpufreq/policy0
mkdir -p $G $C $F/sys/bus/platform/drivers/panfrost/1800000.gpu $F/sys/class/thermal/thermal_zone0
mkdir -p $F/sys/devices/system/cpu/cpu0
ln -s ../cpufreq/policy0 $F/sys/devices/system/cpu/cpu0/cpufreq
echo 420000000 456000000 504000000 552000000 600000000 696000000 >$G/available_frequencies
echo 696000000 >$G/cur_freq; echo 420000000 >$G/min_freq; echo 696000000 >$G/max_freq
echo simple_ondemand >$G/governor; echo 50 >$G/polling_interval
echo 0 >$F/sys/bus/platform/drivers/panfrost/1800000.gpu/profiling
echo 480000 720000 936000 1008000 1104000 1200000 1320000 1416000 >$C/scaling_available_frequencies
echo 1416000 >$C/scaling_cur_freq; echo 480000 >$C/scaling_min_freq; echo 1416000 >$C/scaling_max_freq
echo 480000 >$C/cpuinfo_min_freq; echo 1416000 >$C/cpuinfo_max_freq
echo performance >$C/scaling_governor; echo 0 1 2 3 >$C/related_cpus
echo gpu-thermal >$F/sys/class/thermal/thermal_zone0/type; echo 48500 >$F/sys/class/thermal/thermal_zone0/temp
"""

CAP_SCRIPT = r"""
sh /fake.sh /fake
G=/fake/sys/class/devfreq/1800000.gpu
C=/fake/sys/devices/system/cpu/cpufreq/policy0
cap() { PPCAP_ROOT=/fake /bb/busybox sh /td/ppcap.sh "$@"; echo "@@ rc=$? $(cat $G/max_freq) $(cat $C/scaling_max_freq) $(cat $G/min_freq) $(cat $C/scaling_min_freq) $(cat $C/scaling_governor) $(cat $G/governor)"; }
cap show
cap gpu 504
cap cpu 1008
cap gpu 500
cap cpu 1512
cap gpu
cap reset
"""


def device_busybox(tmp):
    bb = common.extract_deb_member(common.busybox_deb(ROOT, PINS["busybox"]), "./usr/bin/busybox")
    with open(os.path.join(tmp, "busybox"), "wb") as fh:
        fh.write(bb)
    os.chmod(os.path.join(tmp, "busybox"), 0o755)


def run_container(tmp, script, extra=()):
    with open(os.path.join(tmp, "t.sh"), "w") as fh:
        fh.write(script)
    with open(os.path.join(tmp, "fake.sh"), "w") as fh:
        fh.write(FAKE_SYS)
    return subprocess.run(
        ["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network", "none",
         "-v", tmp + ":/bb:ro", "-v", os.path.join(ROOT, "tools", "device") + ":/td:ro",
         "-v", os.path.join(tmp, "fake.sh") + ":/fake.sh:ro", "-v", os.path.join(tmp, "t.sh") + ":/t.sh:ro",
         "-v", tmp + ":/out", *extra, BASE_IMAGE, "/bb/busybox", "sh", "/t.sh"],
        capture_output=True, text=True, timeout=90)


def words(line):
    return dict(w.split("=", 1) for w in line.split() if "=" in w)


@unittest.skipUnless(have_docker(), "needs Docker")
class Sampler(unittest.TestCase):
    def setUp(self):
        if not have_base_image():
            self.skipTest(f"{BASE_IMAGE} is not pulled")
        self.tmp = tempfile.mkdtemp(prefix="pp-sample-test-")
        device_busybox(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def report(self, name, *args):
        rep = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "device", "ppsample_report.py"),
                              os.path.join(self.tmp, name), *args], capture_output=True, text=True)
        self.assertEqual(rep.returncode, 0, rep.stderr)
        return rep.stdout

    def test_lines_and_report(self):
        script = ('/bb/busybox sh -c "printf %s retroarch >/proc/\\$\\$/comm; while :; do :; done" & '
                  'sleep 0.3; /bb/busybox sh /td/ppsample.sh -s 4 -o /out/s.txt >/dev/null\n')
        r = run_container(self.tmp, script)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.tmp, "s.txt")) as fh:
            lines = [l for l in fh.read().splitlines() if not l.startswith("#")]
        self.assertGreaterEqual(len(lines), 3)
        last = words(lines[-1])
        # The spinning stand-in's share of a core is what the host leaves it (73 % in a full run, 100 % alone): more
        # than the sampler's own, which sleeps between its looks, is what shows the sampler measured it.
        self.assertIn("self", last)
        self.assertGreater(int(last["proc"]), int(last["self"]), last)
        self.assertTrue(last["threads"].startswith("retroarch:"), last["threads"])
        self.assertIn("retroarch", self.report("s.txt"))

@unittest.skipUnless(have_docker(), "needs Docker")
class Cap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not have_base_image():
            raise unittest.SkipTest(f"{BASE_IMAGE} is not pulled")
        cls.tmp = tempfile.mkdtemp(prefix="pp-cap-test-")
        device_busybox(cls.tmp)
        r = run_container(cls.tmp, CAP_SCRIPT)
        cls.out = r.stdout + r.stderr
        cls.results = [l[3:] for l in r.stdout.splitlines() if l.startswith("@@ ")]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_show(self):
        self.assertEqual(self.results[0], "rc=0 696000000 1416000 420000000 480000 performance simple_ondemand")
        for want in ("CPU policy0 (cores 0 1 2 3)", "steps     480 720 936 1008 1104 1200 1320 1416 MHz",
                     "GPU 1800000.gpu", "steps     420 456 504 552 600 696 MHz", "highest   696 MHz"):
            self.assertIn(want, self.out)

    def test_caps_only_to_listed_steps(self):
        self.assertEqual(self.results[1], "rc=0 504000000 1416000 420000000 480000 performance simple_ondemand")
        self.assertEqual(self.results[2], "rc=0 504000000 1008000 420000000 480000 performance simple_ondemand")
        self.assertIn("GPU highest: 504 MHz (asked 504 MHz)", self.out)
        self.assertIn("CPU policy0 highest: 1008 MHz (asked 1008 MHz)", self.out)
        # Not a step, above the table, or no value: refused, nothing written.
        self.assertEqual(self.results[3], "rc=1 504000000 1008000 420000000 480000 performance simple_ondemand")
        self.assertEqual(self.results[4], "rc=1 504000000 1008000 420000000 480000 performance simple_ondemand")
        self.assertEqual(self.results[5], "rc=2 504000000 1008000 420000000 480000 performance simple_ondemand")
        self.assertIn("500 MHz is not a step", self.out)
        self.assertIn("1512 MHz is not a step", self.out)
        self.assertIn("Nothing is saved: a restart or power-off puts everything back.", self.out)

    def test_reset_to_table_top(self):
        self.assertEqual(self.results[6], "rc=0 696000000 1416000 420000000 480000 performance simple_ondemand")


if __name__ == "__main__":
    unittest.main()
