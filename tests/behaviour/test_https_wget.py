#!/usr/bin/env python3
"""BusyBox wget over https with the image's programs, as PICO-8's Splore downloads a cart.

    python3 -I tests/behaviour/test_https_wget.py

A root of the pinned BusyBox and the pinned games and Ports files, in an arm64 container with no network, and a server
on it (openssl s_server) whose certificate has a P-384 key: BusyBox's own TLS reads none, so wget needs the root's
openssl. Skipped without Docker or the two trees (tools/prepare_tests.py).
"""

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
from image import common, ports  # noqa: E402

TREES = {name: os.path.join(ROOT, "work", name, "root") for name in ("h700-libs", "h700-ports-libs")}
IMAGE_TAG = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "tag", "musl"],
                           capture_output=True, text=True, check=True).stdout.strip()

# The root is a copy: the trees stay as they are. /new holds this test's BusyBox and script.
SETUP = r"""
set -e
mkdir -p /r && cp -a /libs/. /ports/. /r/
mkdir -p /r/bin /r/dev /r/proc /r/tmp /r/etc/ssl/certs /r/usr/lib/ssl
cp /new/busybox /r/bin/busybox && ln -s busybox /r/bin/sh
cp /new/run.sh /r/run.sh
ln -s "$CERT_TARGET" "/r/$CERT_LINK"
echo "127.0.0.1 localhost other.test" >/r/etc/hosts
for n in null urandom; do touch /r/dev/$n; mount --bind /dev/$n /r/dev/$n; done
mount -t proc proc /r/proc
exec chroot /r /bin/sh /run.sh
"""

# One "@@ name wget's-exit-code same-file" line per download.
RUN = r"""
export PATH=/usr/bin:/bin
cd /tmp && mkdir www && head -c 70000 /dev/urandom >www/cart.png
cert() { # NAME: a P-384 certificate for localhost, and its key
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -days 2 -subj /CN=localhost \
        -addext subjectAltName=DNS:localhost -keyout "$1.key" -out "$1.pem" -config /dev/null 2>/dev/null
}
serve() { # NAME PORT: waits until it listens
    (cd www && exec openssl s_server -accept "$2" -cert "../$1.pem" -key "../$1.key" -WWW >"../$1.log" 2>&1) &
    until grep -q ACCEPT "$1.log" 2>/dev/null; do kill -0 $! 2>/dev/null || { cat "$1.log"; exit 1; }; usleep 20000; done
}
get() { # NAME URL
    /bin/sh -c "wget \"$2\" -q -O \"/tmp/got\""; rc=$?
    same=0; cmp -s got www/cart.png && same=1
    echo "@@ $1 $rc $same"; rm -f got
}
cert known; cert unknown
cp known.pem /etc/ssl/certs/ca-certificates.crt
serve known 4433; serve unknown 4434
get trusted https://localhost:4433/cart.png
get untrusted https://localhost:4434/cart.png
get other-name https://other.test:4433/cart.png
kill $(jobs -p) 2>/dev/null
"""


def have_docker():
    return shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


@unittest.skipUnless(have_docker() and all(map(os.path.isdir, TREES.values())), "needs Docker, work/h700-libs and work/h700-ports-libs")
class HttpsWget(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            pins = locks.read(ROOT, "chips/rk3326/chip.json")["busybox"]
            with open(os.path.join(tmp, "busybox"), "wb") as fh:
                fh.write(common.extract_deb_member(common.busybox_deb(ROOT, pins), pins["deb_member"]))
            os.chmod(os.path.join(tmp, "busybox"), 0o755)
            for name, text in (("setup.sh", SETUP), ("run.sh", RUN)):
                with open(os.path.join(tmp, name), "w") as fh:
                    fh.write(text)
            link, target = ports.PORTS_CERT_LINK
            r = subprocess.run(
                ["docker", "run", "--rm", "--name", f"pp-https-wget-{os.getpid()}", "--platform", "linux/arm64", "--pull=never",
                 "--network", "none", "--cap-add", "SYS_ADMIN", "--security-opt", "apparmor=unconfined",
                 "-e", f"CERT_LINK={link}", "-e", f"CERT_TARGET={target}", "-v", f"{tmp}:/new:ro",
                 "-v", f"{TREES['h700-libs']}:/libs:ro", "-v", f"{TREES['h700-ports-libs']}:/ports:ro",
                 IMAGE_TAG, "/bin/sh", "/new/setup.sh"], capture_output=True, text=True, timeout=100)
        cls.output = r.stdout + r.stderr
        cls.got = {f[1]: (int(f[2]), f[3] == "1") for f in map(str.split, r.stdout.splitlines()) if f[:1] == ["@@"]}

    def result(self, name):
        self.assertIn(name, self.got, self.output)
        return self.got[name]

    def test_a_file_from_a_site_with_a_p384_certificate(self):
        self.assertEqual(self.result("trusted"), (0, True), self.output)

    def test_a_certificate_the_image_does_not_know_is_refused(self):
        rc, same = self.result("untrusted")
        self.assertTrue(rc != 0 and not same, self.output)

    def test_a_certificate_for_another_name_is_refused(self):
        rc, same = self.result("other-name")
        self.assertTrue(rc != 0 and not same, self.output)


if __name__ == "__main__":
    unittest.main()
