#!/usr/bin/env python3
"""Tests of the Wi-Fi file transfer.

    python3 -I tests/behaviour/test_xfer.py
    PAPERPLANE_MENU=<a paperplane-menu checkout> python3 -I tests/behaviour/test_xfer.py   # also the menu's copy

Fileops: the shared file rules (tools/xfer/fileops.c and .h) build alone, and the menu's copy is byte-identical with
a pin naming these hashes. Behaviour: the real ppxferd (packages/ppxferd, from the build cache) in an arm64 container
on a FAT32 image mounted as the device mounts GAMES, asked from the host: path rules, uploads, Finder's and Windows'
requests, Host and Origin. XFER_SLOW=1 adds a real 4 GiB + 1 byte upload.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import lifeline  # noqa: E402  (a container that ends with this process)
import container_exec  # noqa: E402  (files and scripts into a container, no stdin)
XFER = os.path.join(ROOT, "tools", "xfer")
PINS = locks.read(ROOT, "chips/rk3326/chip.json")
FILEOPS = ("fileops.c", "fileops.h")


def sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def read_pin(path):
    """The menu's src/features/fileops.pin: key=value lines, # comments."""
    out = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


class Fileops(unittest.TestCase):
    def test_needs_nothing_from_the_menu(self):
        with open(os.path.join(XFER, "fileops.c")) as fh:
            src = fh.read()
        includes = [l.split()[1] for l in src.splitlines() if l.startswith("#include")]
        self.assertEqual([i for i in includes if i.startswith('"')], ['"fileops.h"'])

    @unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
    def test_builds_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-c", "-o",
                                os.path.join(tmp, "fileops.o"), os.path.join(XFER, "fileops.c")],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(os.environ.get("PAPERPLANE_MENU"), "set PAPERPLANE_MENU to a paperplane-menu checkout")
    def test_menu_copy_is_identical(self):
        menu = os.environ["PAPERPLANE_MENU"]
        pin = read_pin(os.path.join(menu, "src", "features", "fileops.pin"))
        for n in FILEOPS:
            ours = sha256_file(os.path.join(XFER, n))
            self.assertEqual(sha256_file(os.path.join(menu, "src", "features", n)), ours, f"menu src/features/{n} differs: sync it")
            self.assertEqual(pin.get(n), ours, f"menu src/features/fileops.pin names another {n}")



# ------------------------------------------------------------------ the server in a container

USER, PASSWORD = "paperplane", "482915"
# The QR code's login token (ppxfer's run/ppxfer/token): 16 symbols of Crockford's 32.
TOKEN = "7m2pq9x4tk3hv8wd"
# The plain Debian 10 image the tests run the static BusyBox in (a test environment, local, never pulled here).
TEST_BASE_IMAGE = "mirror.gcr.io/library/debian@sha256:bb3dc79fddbca7e8903248ab916bb775c96ec61014b3d02b4f06043b604726dc"
# The musl SDK (sdk/musl, stage sdk), the server's build image (tools/sdk.py names it from its files).
IMAGE_TAG = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "tag", "musl"],
                           capture_output=True, text=True, check=True).stdout.strip()


def have_docker():
    return shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


_SERVER = []


def server_binary():
    """ppxferd from the build cache (packages/ppxferd, the checked-out source; built when missing); a path that is not
    there when it cannot be built here (no Docker), so the classes that need it skip."""
    if not _SERVER:
        r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "pkg.py"), "path", "ppxferd", "ppxferd"],
                           capture_output=True, text=True)
        _SERVER.append(r.stdout.strip() if r.returncode == 0 else os.path.join(ROOT, "work", "no-ppxferd"))
    return _SERVER[0]


class Box:
    """One container: a FAT32 image of size_mb on /mnt/games, ppxferd on the container's address."""

    def __init__(self, size_mb=256, name="xfer"):
        self.top = tempfile.mkdtemp(prefix=f"{name}test-")
        self.name = f"a10cfw-{name}test-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        shutil.copy(server_binary(), os.path.join(self.top, "ppxferd"))
        # The image's GAMES skeleton's Roms/ (ppxfer passes it as --systems): two system folders.
        for d in ("GBA", "GB"):
            os.makedirs(os.path.join(self.top, "skel", "Roms", d))
        with open(os.path.join(self.top, "pass"), "w") as fh:
            fh.write(PASSWORD + "\n")
        with open(os.path.join(self.top, "token"), "w") as fh:
            fh.write(TOKEN + "\n")
        self.life = lifeline.start(["--init", "--privileged", "--name", self.name, "--pull=never", "--platform",
                                    "linux/arm64", "-p", "127.0.0.1::80", "-v", f"{self.top}:/t", IMAGE_TAG], "sh")
        self.ip = self.sh("ip -4 -o addr show eth0 | sed -e 's/.*inet //' -e 's|/.*||'").stdout.strip()
        assert re.match(r"^\d+\.\d+\.\d+\.\d+$", self.ip), self.ip
        # Docker Desktop can list the published port a moment after the container already runs (seen with many
        # containers starting at once): asked again for up to 30 s.
        for _ in range(300):
            out = subprocess.run(["docker", "port", self.name, "80"], capture_output=True, text=True, check=True).stdout
            if out.strip():
                break
            time.sleep(0.1)
        self.port = int(out.strip().splitlines()[0].rsplit(":", 1)[1])
        r = self.sh(f"truncate -s {size_mb}M /tmp/fat.img && mkfs.vfat -F 32 -n GAMES /tmp/fat.img >/dev/null && "
                    "mkdir -p /mnt/games && mount -o loop,rw,noatime,utf8,iocharset=ascii /tmp/fat.img /mnt/games && "
                    "grep ' /mnt/games ' /proc/mounts")
        assert r.returncode == 0, r.stderr
        self.mounts = r.stdout

    def sh(self, script, timeout=120):
        return subprocess.run(["docker", "exec", self.name, "sh", "-c", script], capture_output=True, text=True,
                              timeout=timeout)

    def put(self, name, text):
        """/t/NAME holds TEXT, written in the container: the running container read a host-side rewrite late (a
        token file rewritten for the next session read as before, "start failed: bad token file", under the suites'
        load)."""
        r = container_exec.put(self.name, "sh", "/t/" + name, text, timeout=120)
        assert r.returncode == 0, r.stderr

    def start(self, extra=""):
        self.sh("rm -f /t/summary /t/xfer.log")
        r = self.sh(f"cd /t && (setsid /t/ppxferd --root /mnt/games --bind {self.ip} --port 80 --user {USER} "
                    f"--pass-file /t/pass --token-file /t/token --status /t/summary --log /t/xfer.log --systems /t/skel/Roms {extra} "
                    "</dev/null >/t/out 2>&1 &) ; "
                    "i=0; while [ $i -lt 600 ] && ! grep -q state=on /t/summary 2>/dev/null; do sleep 0.1; i=$((i+1)); done; "
                    "cat /t/summary")
        assert "state=on" in r.stdout, r.stdout + r.stderr + self.file("out") + self.file("xfer.log")

    def stop(self):
        self.sh("p=$(sed -n 's/^pid=//p' /t/summary); [ -n \"$p\" ] && kill -TERM $p; "
                "i=0; while [ $i -lt 600 ] && [ -d /proc/$p ]; do sleep 0.1; i=$((i+1)); done")

    def file(self, name):
        p = os.path.join(self.top, name)
        if not os.path.exists(p):
            return ""
        with open(p, errors="replace") as fh:
            return fh.read()

    def summary(self):
        return dict(l.split("=", 1) for l in self.file("summary").splitlines() if "=" in l)

    def wait_summary(self, key, value, timeout=60):  # hang guard
        """Until the server's summary has KEY=VALUE; the summary as it is then."""
        end = time.time() + timeout
        while time.time() < end:
            sm = self.summary()
            if sm.get(key) == value:
                return sm
            time.sleep(0.05)
        return self.summary()

    def log_with(self, regex, timeout=60):  # hang guard
        """The server's log once regex is in it: a request's line is written after its answer is sent."""
        end = time.time() + timeout
        while time.time() < end and not re.search(regex, self.file("xfer.log")):
            time.sleep(0.05)
        return self.file("xfer.log")

    def close(self):
        lifeline.stop(self.life, self.name)
        shutil.rmtree(self.top, ignore_errors=True)


class Client:
    """HTTP to the box from here, with the Host header of the device's address."""

    def __init__(self, box, auth="digest", user=USER, password=PASSWORD):
        self.box, self.auth, self.user, self.password = box, auth, user, password
        self.host = box.ip
        self.nonce, self.nc = None, 0

    def conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.box.port, timeout=60)

    def fresh_nonce(self):
        c = self.conn()
        c.putrequest("HEAD", "/", skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", self.host)
        c.endheaders()
        r = c.getresponse()
        r.read()
        c.close()
        self.nonce = re.search(r'Digest [^\n]*nonce="([0-9a-f]+)"', "\n".join(r.headers.get_all("WWW-Authenticate") or [])).group(1)
        self.nc = 0

    def authorization(self, method, uri):
        if self.auth == "none":
            return None
        if self.auth == "basic":
            return "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        if not self.nonce:
            self.fresh_nonce()
        self.nc += 1
        nc, cnonce = f"{self.nc:08x}", os.urandom(8).hex()
        h = lambda t: hashlib.md5(t.encode()).hexdigest()
        ha1, ha2 = h(f"{self.user}:PaperPlane:{self.password}"), h(f"{method}:{uri}")
        resp = h(f"{ha1}:{self.nonce}:{nc}:{cnonce}:auth:{ha2}")
        return (f'Digest username="{self.user}", realm="PaperPlane", nonce="{self.nonce}", uri="{uri}", qop=auth, '
                f'nc={nc}, cnonce="{cnonce}", response="{resp}", algorithm=MD5')

    def request(self, method, path, body=None, headers=None, host=None, chunked=False, retry=True):
        c = self.conn()
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", host or self.host)
        a = self.authorization(method, path)
        if a:
            c.putheader("Authorization", a)
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        if chunked:
            c.putheader("Transfer-Encoding", "chunked")
        elif body is not None:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders()
        if chunked:
            for piece in body:
                c.send(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            c.send(b"0\r\n\r\n")
        elif body:
            c.send(body)
        r = c.getresponse()
        data = r.read()
        c.close()
        if r.status == 401 and self.auth == "digest" and retry and "stale=true" in str(r.headers):
            self.nonce = None
            return self.request(method, path, body, headers, host, chunked, retry=False)
        return r.status, r.headers, data

    def raw(self, data, read=True, wait=2.0):
        """Bytes as they are; the answer, or what came before the server closed."""
        s = socket.create_connection(("127.0.0.1", self.box.port), timeout=wait)
        s.sendall(data)
        out = b""
        if read:
            try:
                while True:
                    k = s.recv(65536)
                    if not k:
                        break
                    out += k
                    if b"\r\n\r\n" in out and re.search(rb"Content-Length: (\d+)", out):
                        head, _, rest = out.partition(b"\r\n\r\n")
                        n = int(re.search(rb"Content-Length: (\d+)", head).group(1))
                        if len(rest) >= n:
                            break
            except socket.timeout:
                pass
        s.close()
        return out


def q(path):
    return urllib.parse.quote(path, safe="/")


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class Behaviour(unittest.TestCase):
    """The server's behaviour checks, each with the expected answer."""

    @classmethod
    def setUpClass(cls):
        cls.box = Box(size_mb=256)
        b = cls.box
        b.sh("cd /mnt/games && mkdir -p Roms/GBA Roms/GB Roms/N64 Bios Saves States Screenshots Inbox PaperPlane/logs "
             "PaperPlane/wifi PaperPlane/accounts PaperPlane/tailscale PaperPlane/sync && echo hello > Roms/game.zip && "
             "echo log > PaperPlane/logs/menu.txt && "
             "echo 'network={ssid=\"home\" psk=\"secret\"}' > PaperPlane/wifi/wpa_supplicant.conf && "
             "echo user > PaperPlane/accounts/screenscraper.txt && echo 'ssid psk' > PaperPlane/wifi-test.txt && "
             "echo secret > PaperPlane/tailscale/tailscaled.state && echo secret > PaperPlane/sync/key.pem && sync")
        b.start()
        cls.c = Client(b)

    @classmethod
    def tearDownClass(cls):
        cls.box.stop()
        cls.box.close()

    def ls(self, rel):
        r = self.box.sh(f"ls -a '/mnt/games/{rel}'")
        return [n for n in r.stdout.split() if n not in (".", "..")]

    def put(self, path, data, headers=None):
        return self.c.request("PUT", q(path), data, headers)[0]

    # ---- the research's checks

    def test_options_says_class_2(self):
        st, h, _ = Client(self.box, auth="none").request("OPTIONS", "/")
        self.assertEqual(st, 200)
        self.assertEqual(h["DAV"], "1, 2")
        self.assertIn("PROPFIND", h["Allow"])

    def test_password_needed_digest_and_basic(self):
        st, h, _ = Client(self.box, auth="none").request("GET", "/Roms/game.zip")
        self.assertEqual(st, 401)
        www = h.get_all("WWW-Authenticate")
        self.assertTrue(www[0].startswith('Digest realm="PaperPlane", qop="auth", algorithm=MD5, nonce="'), www)
        self.assertTrue(www[1].startswith('Basic realm="PaperPlane"'), www)
        self.assertEqual(Client(self.box, auth="basic").request("GET", "/Roms/game.zip")[0], 200)
        self.assertEqual(Client(self.box, auth="basic", password="wrong").request("GET", "/Roms/game.zip")[0], 401)
        st, _, body = self.c.request("GET", "/Roms/game.zip")
        self.assertEqual((st, body), (200, b"hello\n"))

    def test_paths_outside_games_are_refused(self):
        for path in ("/../../etc/passwd", "/%2e%2e/%2e%2e/etc/passwd", "/Roms%2f..%2f..%2fetc%2fpasswd", "/Roms/../../etc",
                     "/Roms/%2e%2e/%2e%2e/etc/passwd", "/a%5c..%5cb", "/Roms/%00x"):
            st, _, body = self.c.request("GET", path)
            self.assertEqual(st, 400, (path, body))
            self.assertNotIn(b"root:", body)

    def test_put_with_other_case_replaces_the_one_file(self):
        self.box.sh("mkdir -p /mnt/games/Case && echo old > /mnt/games/Case/game.zip")
        self.assertEqual(self.put("/Case/Game.zip", b"new\n"), 204)
        self.assertEqual(self.ls("Case"), ["game.zip"])
        self.assertEqual(self.box.sh("cat /mnt/games/Case/game.zip").stdout, "new\n")

    def test_bad_names_get_a_reason(self):
        self.box.sh("mkdir -p /mnt/games/Names")
        want = {"a%3Ab.txt": "Can't contain", "q%3F.txt": "Can't contain", "star%2A.txt": "Can't contain",
                "lt%3C.txt": "Can't contain", "pipe%7C.txt": "Can't contain", "quote%22.txt": "Can't contain",
                "bs%5C.txt": None, "trail.": None, "trailspace%20": None, "ctl%01.txt": None,
                "CON": "Invalid name", "nul.txt": "Invalid name", "COM1.log": "Invalid name"}
        for name, why in want.items():
            st, h, body = self.c.request("PUT", "/Names/" + name, b"x")
            self.assertEqual(st, 400, (name, body))
            if why:
                self.assertIn(why, body.decode(), name)
        self.assertEqual(self.ls("Names"), [])
        st, _, body = self.c.request("PUT", "/Names/%2Edotfile", b"x")
        self.assertEqual(st, 201)
        self.assertEqual(self.ls("Names"), [".dotfile"])

    def test_mkcol_then_other_case_is_taken(self):
        self.assertEqual(self.c.request("MKCOL", "/New")[0], 201)
        st, h, body = self.c.request("MKCOL", "/new")
        self.assertEqual(st, 405)
        self.assertEqual(body, b"Name already in use\n")
        self.assertEqual([n for n in self.ls("") if n.lower() == "new"], ["New"])

    def test_case_only_move_renames_and_keeps_the_file(self):
        self.box.sh("mkdir -p /mnt/games/Mv && echo keep > /mnt/games/Mv/game.zip")
        st, _, _ = self.c.request("MOVE", "/Mv/game.zip", headers={"Destination": f"http://{self.box.ip}/Mv/GAME.ZIP"})
        self.assertEqual(st, 201)
        self.assertEqual(self.ls("Mv"), ["GAME.ZIP"])
        self.assertEqual(self.box.sh("cat /mnt/games/Mv/GAME.ZIP").stdout, "keep\n")

    def test_lock_existing_and_missing(self):
        self.box.sh("mkdir -p /mnt/games/Lk && echo x > /mnt/games/Lk/x.txt")
        body = (b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:"><D:lockscope><D:exclusive/></D:lockscope>'
                b'<D:locktype><D:write/></D:locktype><D:owner>me</D:owner></D:lockinfo>')
        st, h, data = self.c.request("LOCK", "/Lk/x.txt", body, {"Content-Type": "text/xml", "Timeout": "Second-600"})
        self.assertEqual(st, 200)
        self.assertRegex(h["Lock-Token"], r"^<opaquelocktoken:[0-9a-f-]{36}>$")
        self.assertIn(b"<D:timeout>Second-600</D:timeout>", data)
        st, h, data = self.c.request("LOCK", "/Lk/missing.txt", body)
        self.assertEqual(st, 201)
        self.assertEqual(self.box.sh("stat -c %s /mnt/games/Lk/missing.txt").stdout.strip(), "0")
        self.assertEqual(self.c.request("UNLOCK", "/Lk/x.txt", headers={"Lock-Token": h["Lock-Token"]})[0], 204)

    def interrupted(self, path, size, sent, headers=b""):
        a = self.c.authorization("PUT", path)
        s = socket.create_connection(("127.0.0.1", self.box.port))
        s.sendall(f"PUT {path} HTTP/1.1\r\nHost: {self.box.ip}\r\nAuthorization: {a}\r\nContent-Length: {size}\r\n".encode()
                  + headers + b"\r\n" + os.urandom(sent))
        sm = self.box.wait_summary("uploading", "1")
        s.close()
        self.assertEqual(sm.get("uploading"), "1", "the upload is under way when the client goes")
        # This request's own line: a request is logged when it ends, so until then the log may hold only an earlier
        # test's aborted line.
        for _ in range(600):  # hang guard: 60 s
            if any(f" PUT {path} " in l and "aborted=client_gone" in l for l in self.box.file("xfer.log").splitlines()):
                return
            time.sleep(0.1)

    def test_interrupted_new_upload_leaves_nothing(self):
        self.box.sh("mkdir -p /mnt/games/Int")
        self.interrupted("/Int/partial.bin", 50 << 20, 5 << 20)
        self.assertEqual(self.ls("Int"), [])
        self.assertNotIn("Int/", self.box.sh("cat /mnt/games/PaperPlane/files-temp.txt 2>/dev/null").stdout)

    def test_interrupted_overwrite_keeps_the_old_file(self):
        self.box.sh("mkdir -p /mnt/games/Ow && head -c 3000000 /dev/urandom > /mnt/games/Ow/keep.bin && "
                    "sha256sum /mnt/games/Ow/keep.bin > /tmp/keep.sum")
        self.interrupted("/Ow/keep.bin", 50 << 20, 5 << 20)
        self.assertEqual(self.ls("Ow"), ["keep.bin"])
        self.assertEqual(self.box.sh("sha256sum -c /tmp/keep.sum").returncode, 0)

    def test_chunked_put(self):
        data = os.urandom(1 << 20)
        st, _, _ = self.c.request("PUT", "/chunked.bin", [data[:300000], data[300000:]], chunked=True)
        self.assertEqual(st, 201)
        self.assertEqual(self.box.sh("sha256sum /mnt/games/chunked.bin").stdout.split()[0], hashlib.sha256(data).hexdigest())

    def test_propfind_depth_1_lists_with_quota(self):
        st, _, body = self.c.request("PROPFIND", "/Roms/", b"", {"Depth": "1"})
        self.assertEqual(st, 207)
        text = body.decode()
        self.assertIn("<D:href>/Roms/</D:href>", text)
        self.assertIn("<D:href>/Roms/game.zip</D:href>", text)
        self.assertIn("<D:href>/Roms/GBA/</D:href>", text)
        self.assertIn("<D:getcontentlength>6</D:getcontentlength>", text)
        self.assertRegex(text, r"<D:quota-available-bytes>\d+</D:quota-available-bytes>")
        st, _, body = self.c.request("PROPFIND", "/", b"", {"Depth": "infinity"})
        self.assertEqual(st, 403)
        self.assertIn(b"propfind-finite-depth", body)

    def test_propfind_named_props_and_unknown_ones(self):
        body = (b'<?xml version="1.0"?><D:propfind xmlns:D="DAV:" xmlns:Z="urn:schemas-microsoft-com:"><D:prop>'
                b'<D:getcontentlength/><Z:Win32FileAttributes/></D:prop></D:propfind>')
        st, _, data = self.c.request("PROPFIND", "/Roms/game.zip", body, {"Depth": "0"})
        self.assertEqual(st, 207)
        text = data.decode()
        self.assertIn("<D:getcontentlength>6</D:getcontentlength>", text)
        self.assertNotIn("displayname", text)
        self.assertIn('<X:Win32FileAttributes xmlns:X="urn:schemas-microsoft-com:"/>', text)
        self.assertIn("404 Not Found", text)

    # ---- size, space

    def test_over_4_gib_refused_before_the_body(self):
        st, h, body = self.c.request("PUT", "/big.bin", headers={"Content-Length": str(1 << 32), "Expect": "100-continue"}, body=None)
        self.assertEqual(st, 413)
        self.assertEqual(body, b"File too large (max 4 GB)\n")
        self.assertNotIn("big.bin", self.ls(""))
        # chunked: a chunk past the limit
        a = self.c.authorization("PUT", "/big2.bin")
        out = self.c.raw(f"PUT /big2.bin HTTP/1.1\r\nHost: {self.box.ip}\r\nAuthorization: {a}\r\n"
                         "Transfer-Encoding: chunked\r\n\r\n100000000\r\n".encode() + b"x" * 1000)
        self.assertTrue(out.startswith(b"HTTP/1.1 413"), out[:100])
        self.assertNotIn("big2.bin", self.ls(""))

    def test_more_than_free_space_refused_before_the_body(self):
        st, h, body = self.c.request("PUT", "/huge.bin", headers={"Content-Length": str(1 << 30), "Expect": "100-continue"})
        self.assertEqual((st, body), (507, b"Not enough space\n"))
        self.assertEqual(h["X-PP-Reason"], "No space")

    def test_card_filling_up_mid_upload_leaves_nothing(self):
        free = int(self.box.sh("df -k /mnt/games | tail -1 | awk '{print $4}'").stdout) * 1024
        self.box.sh("mkdir -p /mnt/games/Full")
        pieces = [b"\0" * (4 << 20)] * (free // (4 << 20) + 4)
        st, _, body = self.c.request("PUT", "/Full/fill.bin", pieces, chunked=True)
        self.assertEqual((st, body), (507, b"Not enough space\n"))
        self.assertEqual(self.ls("Full"), [])
        self.assertGreater(int(self.box.sh("df -k /mnt/games | tail -1 | awk '{print $4}'").stdout) * 1024, free - (1 << 20))

    # ---- clients' request sequences

    def test_finder_sequence(self):
        self.box.sh("mkdir -p /mnt/games/Fd")
        self.assertEqual(self.put("/Fd/game.gba", b""), 201)  # Finder's create: an empty PUT
        st, h, _ = self.c.request("LOCK", "/Fd/game.gba", b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:"><D:lockscope>'
                                  b'<D:exclusive/></D:lockscope><D:locktype><D:write/></D:locktype></D:lockinfo>',
                                  {"Timeout": "Second-600"})
        self.assertEqual(st, 200)
        data = os.urandom(2 << 20)
        st, _, _ = self.c.request("PUT", "/Fd/game.gba", [data[:1 << 20], data[1 << 20:]], {"If": f"({h['Lock-Token']})"}, chunked=True)
        self.assertEqual(st, 204)
        self.assertEqual(self.c.request("UNLOCK", "/Fd/game.gba", headers={"Lock-Token": h["Lock-Token"]})[0], 204)
        self.assertEqual(self.put("/Fd/._game.gba", b"apple double"), 201)
        self.assertEqual(self.c.request("PROPFIND", "/Fd/", b"", {"Depth": "1"})[0], 207)
        self.assertEqual(sorted(self.ls("Fd")), ["._game.gba", "game.gba"])
        self.assertEqual(self.box.sh("sha256sum /mnt/games/Fd/game.gba").stdout.split()[0], hashlib.sha256(data).hexdigest())

    def test_windows_sequence(self):
        self.box.sh("mkdir -p /mnt/games/Win")
        self.assertEqual(self.put("/Win/new.sav", b""), 201)
        st, h, _ = self.c.request("LOCK", "/Win/new.sav", b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:"><D:lockscope>'
                                  b'<D:exclusive/></D:lockscope><D:locktype><D:write/></D:locktype><D:owner>'
                                  b'<D:href>PC\\user</D:href></D:owner></D:lockinfo>')
        self.assertEqual(st, 200)
        self.assertEqual(self.put("/Win/new.sav", b"save data"), 204)
        body = (b'<?xml version="1.0" encoding="utf-8" ?><D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:schemas-microsoft-com:">'
                b'<D:set><D:prop><Z:Win32CreationTime>Mon, 09 Nov 2026 10:00:00 GMT</Z:Win32CreationTime>'
                b'<Z:Win32FileAttributes>00000020</Z:Win32FileAttributes></D:prop></D:set></D:propertyupdate>')
        st, _, data = self.c.request("PROPPATCH", "/Win/new.sav", body)
        self.assertEqual(st, 207)
        self.assertIn(b"Win32CreationTime", data)
        self.assertIn(b"200 OK", data)
        self.assertEqual(self.c.request("UNLOCK", "/Win/new.sav", headers={"Lock-Token": h["Lock-Token"]})[0], 204)
        self.assertEqual(self.box.sh("cat /mnt/games/Win/new.sav").stdout, "save data")

    # ---- who may ask

    def test_host_must_be_our_address(self):
        self.assertEqual(self.c.request("GET", "/Roms/game.zip", host="evil.example")[0], 400)
        self.assertEqual(self.c.request("GET", "/Roms/game.zip", host=f"{self.box.ip}:80")[0], 200)
        a = self.c.authorization("GET", "/Roms/game.zip")
        out = self.c.raw(f"GET /Roms/game.zip HTTP/1.0\r\nHost: evil.example\r\nAuthorization: {a}\r\n\r\n".encode())
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:80])
        a = self.c.authorization("GET", "/Roms/game.zip")
        out = self.c.raw(f"GET /Roms/game.zip HTTP/1.1\r\nAuthorization: {a}\r\n\r\n".encode())
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:80])

    def test_writes_from_another_origin_refused(self):
        st, _, _ = self.c.request("PUT", "/origin.txt", b"x", {"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        self.assertNotIn("origin.txt", self.ls(""))
        self.assertEqual(self.c.request("DELETE", "/Roms/game.zip", headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.c.request("PUT", "/origin.txt", b"x", {"Origin": f"http://{self.box.ip}"})[0], 201)
        self.assertEqual(self.c.request("GET", "/Roms/game.zip", headers={"Origin": "http://evil.example"})[0], 200)

    def test_private_folders_never_served_or_listed(self):
        for path in ("/PaperPlane/wifi/wpa_supplicant.conf", "/PaperPlane/wifi/", "/PaperPlane/WIFI/wpa_supplicant.conf",
                     "/paperplane/accounts/screenscraper.txt", "/PaperPlane/wifi-test.txt", "/PAPERP~1/wifi/wpa_supplicant.conf",
                     "/PaperPlane/wifi/wpa_supplicant.conf?pp=ls", "/PaperPlane/tailscale/tailscaled.state",
                     "/PaperPlane/Sync/key.pem", "/PaperPlane/sync/"):
            st, _, body = self.c.request("GET", q(path) if "~" not in path and "?" not in path else path)
            self.assertEqual(st, 404, path)
            self.assertNotIn(b"secret", body)
        st, _, body = self.c.request("PROPFIND", "/PaperPlane/", b"", {"Depth": "1"})
        self.assertEqual(st, 207)
        for word in (b"wifi", b"accounts", b"wpa_supplicant", b"tailscale", b"sync"):
            self.assertNotIn(word, body)
        st, _, body = self.c.request("GET", "/PaperPlane/?pp=ls")
        self.assertEqual(st, 200)
        self.assertEqual([i[0] for i in json.loads(body)["items"]], ["logs"])
        self.assertEqual(self.c.request("COPY", "/PaperPlane", headers={"Destination": "/Inbox/pp"})[0], 403)
        self.assertEqual(self.c.request("COPY", "/PaperPlane/wifi", headers={"Destination": "/Inbox/w"})[0], 404)
        self.assertEqual(self.c.request("PUT", "/PaperPlane/accounts/x.txt", b"x")[0], 404)
        self.assertEqual(self.c.request("MOVE", "/origin2.txt", headers={"Destination": "/PaperPlane/accounts/y"})[0] in (403, 404), True)

    def test_paperplane_is_read_only(self):
        st, h, body = self.c.request("GET", "/PaperPlane/logs/menu.txt")
        self.assertEqual((st, body), (200, b"log\n"))
        self.assertEqual(self.c.request("PUT", "/PaperPlane/logs/new.txt", b"x")[0], 403)
        self.assertEqual(self.c.request("PUT", "/PaperPlane/logs/menu.txt", b"x")[0], 403)
        self.assertEqual(self.c.request("DELETE", "/PaperPlane/logs/menu.txt")[0], 403)
        self.assertEqual(self.c.request("MKCOL", "/PaperPlane/x")[0], 403)
        self.assertEqual(self.c.request("MOVE", "/PaperPlane/logs", headers={"Destination": "/logs"})[0], 403)
        self.assertEqual(self.c.request("DELETE", "/Roms")[0], 403)
        self.assertEqual(self.c.request("DELETE", "/Roms/GBA")[0], 403)
        self.assertEqual(self.c.request("DELETE", "/Screenshots")[0], 403)
        self.assertEqual(self.c.request("MOVE", "/screenshots", headers={"Destination": "/Shots"})[0], 403)
        self.assertEqual(self.c.request("LOCK", "/PaperPlane/logs/menu.txt", b"")[0], 403)
        st, _, body = self.c.request("GET", "/PaperPlane/?pp=ls")
        self.assertEqual(json.loads(body)["ro"], 1)

    def test_system_folders_are_the_skeletons(self):
        # Kept: the skeleton's Roms/ folders (any case); a folder it does not have is an ordinary one.
        self.assertEqual(self.c.request("DELETE", "/Roms/gb")[0], 403)
        self.assertEqual(self.c.request("MOVE", "/Roms/GBA", headers={"Destination": "/Roms/GBA2"})[0], 403)
        self.assertIn("N64", self.ls("Roms"))
        self.assertEqual(self.c.request("DELETE", "/Roms/N64")[0], 204)
        self.assertNotIn("N64", self.ls("Roms"))
        self.assertRegex(self.box.file("xfer.log"), r"start ip=\S+ port=80 .* systems=2 ")
        # A systems folder it cannot read: no start.
        r = self.box.sh(f"/t/ppxferd --root /mnt/games --bind {self.box.ip} --port 81 --user {USER} --pass-file /t/pass "
                        "--status /t/summary-bad --log /t/xfer-bad.log --systems /t/nowhere; echo rc=$?")
        self.assertIn("rc=4", r.stdout)
        self.assertIn("start failed: systems folder", self.box.file("xfer-bad.log"))

    def test_temp_names_hidden_and_refused(self):
        self.box.sh("mkdir -p /mnt/games/Tmp && echo x > /mnt/games/Tmp/.pp-tmp-0123abcd")
        self.assertEqual(self.c.request("GET", "/Tmp/.pp-tmp-0123abcd")[0], 404)
        self.assertEqual(self.c.request("PUT", "/Tmp/.pp-tmp-89abcdef", b"x")[0], 404)
        st, _, body = self.c.request("PROPFIND", "/Tmp/", b"", {"Depth": "1"})
        self.assertNotIn(b".pp-tmp", body)

    # ---- downloads

    def test_download_headers_and_range(self):
        st, h, body = self.c.request("GET", "/Roms/game.zip")
        self.assertEqual(h["Content-Type"], "application/octet-stream")
        self.assertEqual(h["Content-Disposition"], "attachment; filename=\"game.zip\"; filename*=UTF-8''game.zip")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        st, h, body = self.c.request("GET", "/Roms/game.zip", headers={"Range": "bytes=1-3"})
        self.assertEqual((st, body, h["Content-Range"]), (206, b"ell", "bytes 1-3/6"))
        st, h, body = self.c.request("GET", "/Roms/game.zip", headers={"Range": "bytes=-2"})
        self.assertEqual((st, body), (206, b"o\n"))
        self.assertEqual(self.c.request("GET", "/Roms/game.zip", headers={"Range": "bytes=10-"})[0], 416)
        st, h, body = self.c.request("HEAD", "/Roms/game.zip")
        self.assertEqual((st, body, h["Content-Length"]), (200, b"", "6"))

    def test_page_has_a_strict_policy(self):
        st, h, body = self.c.request("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"<title>PaperPlane</title>", body)
        self.assertIn("script-src 'self'", h["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        for asset in ("/?pp=js", "/?pp=css"):
            self.assertEqual(self.c.request("GET", asset)[0], 200)

    # ---- limits

    def test_failed_logins_wait(self):
        bad = Client(self.box, auth="basic", password="nope")
        statuses = [bad.request("GET", "/")[0] for _ in range(11)]
        self.assertEqual(statuses[:10], [401] * 10)
        self.assertEqual(statuses[10], 429)
        # the right password from that address waits too
        self.assertEqual(Client(self.box, auth="basic").request("GET", "/")[0], 429)
        self.box.sh("sleep 0")  # the block is 30 s: later tests use the same address
        time.sleep(31)  # bound: waits out the server's 30 s block, which began before this
        self.assertEqual(Client(self.box, auth="basic").request("GET", "/Roms/game.zip")[0], 200)

    def test_header_limits(self):
        a = self.c.authorization("GET", "/")
        many = "".join(f"X-H{i}: v\r\n" for i in range(70))
        out = self.c.raw(f"GET / HTTP/1.1\r\nHost: {self.box.ip}\r\nAuthorization: {a}\r\n{many}\r\n".encode())
        self.assertTrue(out.startswith(b"HTTP/1.1 431"), out[:80])
        out = self.c.raw(f"GET / HTTP/1.1\r\nHost: {self.box.ip}\r\nX: {'y' * 20000}\r\n\r\n".encode())
        self.assertTrue(out.startswith(b"HTTP/1.1 431"), out[:80])
        out = self.c.raw(f"GET / HTTP/1.1\r\nHost: {self.box.ip}\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n".encode())
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:80])

    def test_nonce_reuse_is_stale(self):
        c = Client(self.box)
        self.assertEqual(c.request("GET", "/Roms/game.zip")[0], 200)
        c.nc -= 1  # the same nc again: a replay
        st, h, _ = c.request("GET", "/Roms/game.zip", retry=False)
        self.assertEqual(st, 401)
        self.assertIn("stale=true", h["WWW-Authenticate"])

    def test_keep_alive_and_pipelining(self):
        a1 = self.c.authorization("GET", "/Roms/game.zip")
        a2 = self.c.authorization("GET", "/Roms/game.zip")
        req = (f"GET /Roms/game.zip HTTP/1.1\r\nHost: {self.box.ip}\r\nAuthorization: {a1}\r\n\r\n"
               f"GET /Roms/game.zip HTTP/1.1\r\nHost: {self.box.ip}\r\nAuthorization: {a2}\r\nConnection: close\r\n\r\n").encode()
        s = socket.create_connection(("127.0.0.1", self.box.port), timeout=5)
        s.sendall(req)
        out = b""
        while True:
            k = s.recv(65536)
            if not k:
                break
            out += k
        s.close()
        self.assertEqual(out.count(b"HTTP/1.1 200 OK"), 2)
        self.assertEqual(out.count(b"hello\n"), 2)

    def test_status_file(self):
        s = self.box.summary()
        self.assertEqual(s["state"], "on")
        self.assertEqual(s["url"], f"http://{self.box.ip}/")
        self.assertEqual(s["user"], USER)
        self.assertNotIn(PASSWORD, self.box.file("summary"))
        self.assertNotIn(PASSWORD, self.box.file("xfer.log"))
        self.assertNotIn(TOKEN, self.box.file("summary"))
        self.assertNotIn(TOKEN, self.box.file("xfer.log"))
        self.assertRegex(self.box.file("xfer.log"), r"start ip=\S+ port=80 .* token=yes ")

    def test_copy_and_move_with_overwrite(self):
        self.box.sh("mkdir -p /mnt/games/Cp/a /mnt/games/Cp/b && echo one > /mnt/games/Cp/a/f.txt && echo two > /mnt/games/Cp/b/f.txt")
        self.assertEqual(self.c.request("COPY", "/Cp/a/f.txt", headers={"Destination": "/Cp/b/f.txt", "Overwrite": "F"})[0], 412)
        self.assertEqual(self.c.request("COPY", "/Cp/a/f.txt", headers={"Destination": "/Cp/b/f.txt"})[0], 204)
        self.assertEqual(self.box.sh("cat /mnt/games/Cp/b/f.txt").stdout, "one\n")
        self.assertEqual(self.c.request("COPY", "/Cp/a", headers={"Destination": "/Cp/c"})[0], 201)
        self.assertEqual(self.c.request("MOVE", "/Cp/c", headers={"Destination": "/Cp/b"})[0], 204)
        self.assertEqual(sorted(self.ls("Cp")), ["a", "b"])
        self.assertEqual(self.c.request("MOVE", "/Cp/a", headers={"Destination": "/Cp/a/inside"})[0], 403)
        self.assertEqual(self.c.request("MOVE", "/Cp/a", headers={"Destination": "http://other.example/Cp/z"})[0], 502)
        self.assertEqual(self.c.request("MOVE", "/Cp/a", headers={"Destination": "/Missing/z"})[0], 409)

    def test_stop_mid_upload_leaves_nothing_and_says_off(self):
        self.box.sh("mkdir -p /mnt/games/Stop")
        a = self.c.authorization("PUT", "/Stop/x.bin")
        s = socket.create_connection(("127.0.0.1", self.box.port))
        s.sendall(f"PUT /Stop/x.bin HTTP/1.1\r\nHost: {self.box.ip}\r\nAuthorization: {a}\r\nContent-Length: {20 << 20}\r\n\r\n".encode()
                  + os.urandom(3 << 20))
        self.assertEqual(self.box.wait_summary("uploading", "1")["uploading"], "1")
        self.box.stop()
        s.close()
        try:
            self.assertEqual(self.ls("Stop"), [])
            self.assertEqual(self.box.summary()["state"], "off")
            self.assertIn("aborted=server_stopped", self.box.file("xfer.log"))
        finally:
            self.box.start()
            self.c.nonce = None


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class GamesCard(unittest.TestCase):
    """A games card's folders mounted over GAMES's, as the menu mounts them; Bios is GAMES's own."""

    CARD = "/run/paperplane-gamescard"

    @classmethod
    def setUpClass(cls):
        cls.box = b = Box(size_mb=64, name="xfercard")
        r = b.sh(f"truncate -s 256M /tmp/card.img && mkfs.vfat -F 32 /tmp/card.img >/dev/null && mkdir -p {cls.CARD} && "
                 f"mount -o loop,rw,noatime,utf8,iocharset=ascii /tmp/card.img {cls.CARD} && cd /mnt/games && "
                 f"mkdir -p Roms/GBA Saves Bios Inbox/old PaperPlane {cls.CARD}/Roms/GBA {cls.CARD}/Saves && "
                 f"echo system > Inbox/old/f.txt && echo hidden > Roms/GBA/hidden.gba && "
                 f"for d in Roms Saves; do mount -o bind {cls.CARD}/$d $d || exit 1; done")
        assert r.returncode == 0, r.stderr
        b.start()
        cls.c = Client(b)

    @classmethod
    def tearDownClass(cls):
        cls.box.stop()
        cls.box.close()

    def quota(self, path):
        st, _, body = self.c.request("PROPFIND", path, b"", {"Depth": "0"})
        self.assertEqual(st, 207)
        return int(re.search(rb"<D:quota-available-bytes>(\d+)<", body).group(1))

    def cat(self, path):
        return self.box.sh(f"cat '{path}'").stdout

    def test_upload_browse_and_delete_on_the_games_card(self):
        self.assertEqual(self.c.request("PUT", "/Roms/GBA/new.gba", b"game\n")[0], 201)
        self.assertEqual(self.cat(f"{self.CARD}/Roms/GBA/new.gba"), "game\n")
        st, _, body = self.c.request("PROPFIND", "/Roms/GBA/", b"", {"Depth": "1"})
        self.assertIn(b"new.gba", body)
        self.assertNotIn(b"hidden.gba", body)
        self.assertEqual(self.c.request("DELETE", "/Roms/GBA/new.gba")[0], 204)
        self.assertEqual(self.box.sh(f"ls {self.CARD}/Roms/GBA").stdout, "")

    def test_free_space_is_the_cards_the_folder_is_on(self):
        self.assertGreater(self.quota("/Roms/"), 128 << 20)
        self.assertLess(self.quota("/"), 64 << 20)
        self.assertLess(self.quota("/Bios/"), 64 << 20)
        st = self.c.request("PUT", "/Saves/big.bin", bytes(80 << 20))[0]
        self.assertEqual(st, 201, "more than GAMES has free, less than the games card")
        self.assertEqual(self.c.request("DELETE", "/Saves/big.bin")[0], 204)
        self.assertEqual(self.c.request("PUT", "/Bios/big.bin", bytes(80 << 20))[0], 507)

    def test_move_between_two_folders_of_the_games_card(self):
        self.assertEqual(self.c.request("PUT", "/Roms/GBA/save.srm", b"sram")[0], 201)
        self.assertEqual(self.c.request("MOVE", "/Roms/GBA/save.srm", headers={"Destination": "/Saves/save.srm"})[0], 201)
        self.assertEqual(self.cat(f"{self.CARD}/Saves/save.srm"), "sram")
        self.assertEqual(self.box.sh(f"ls {self.CARD}/Roms/GBA").stdout, "")

    def test_move_to_the_other_card_is_refused_with_both_untouched(self):
        self.box.sh(f"mkdir -p {self.CARD}/Roms/old && echo card > {self.CARD}/Roms/old/f.txt")
        for replace in ("F", "T"):
            st, h, body = self.c.request("MOVE", "/Inbox/old", headers={"Destination": "/Roms/old", "Overwrite": replace})
            self.assertEqual((st, body, h["X-PP-Reason"]), (400, b"Can't move between cards\n", "Other card"))
            self.assertEqual(self.cat(f"{self.CARD}/Roms/old/f.txt"), "card\n")
            self.assertEqual(self.cat("/mnt/games/Inbox/old/f.txt"), "system\n")
        self.assertEqual(self.c.request("COPY", "/Inbox/old", headers={"Destination": "/Roms/copied"})[0], 201)
        self.assertEqual(self.cat(f"{self.CARD}/Roms/copied/f.txt"), "system\n")


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class TopFolderCard(unittest.TestCase):
    """A games card of a system that keeps its systems' folders, bios and all, in the top folder: that one is Roms."""

    CARD = "/run/paperplane-gamescard"

    @classmethod
    def setUpClass(cls):
        cls.box = b = Box(size_mb=64, name="xfertop")
        r = b.sh(f"truncate -s 256M /tmp/card.img && mkfs.vfat -F 32 /tmp/card.img >/dev/null && mkdir -p {cls.CARD} && "
                 f"mount -o loop,rw,noatime,utf8,iocharset=ascii /tmp/card.img {cls.CARD} && cd /mnt/games && "
                 f"mkdir -p Roms Saves Bios PaperPlane {cls.CARD}/snes {cls.CARD}/bios {cls.CARD}/Saves && "
                 f"mount -o bind {cls.CARD} Roms && mount -o bind {cls.CARD}/Saves Saves && mount -o bind {cls.CARD}/bios Bios")
        assert r.returncode == 0, r.stderr
        b.start()
        cls.c = Client(b)

    @classmethod
    def tearDownClass(cls):
        cls.box.stop()
        cls.box.close()

    def ask(self, method, path, to=None):
        return self.c.request(method, path, headers={"Destination": to} if to else {})[0]

    def files(self, path=""):
        return self.box.sh(f"cd {self.CARD}/{path} && find . -mindepth 1 | sort").stdout.split()

    def test_a_save_beside_its_game_moves_to_saves_and_back(self):
        self.assertEqual(self.c.request("PUT", "/Roms/snes/a.srm", b"sram")[0], 201)
        for src, dst, at in (("/Roms/snes/a.srm", "/Saves/a.srm", "Saves"), ("/Saves/a.srm", "/Bios/a.srm", "bios"),
                             ("/Bios/a.srm", "/Roms/snes/a.srm", "snes")):
            self.assertEqual(self.ask("MOVE", src, dst), 201, src)
            self.assertEqual(self.files(at), ["./a.srm"])
        self.assertEqual(self.ask("DELETE", "/Roms/snes/a.srm"), 204)

    def test_a_file_moves_to_a_bios_folder_that_is_muoss(self):
        r = self.box.sh(f"mkdir -p {self.CARD}/MUOS/bios && umount /mnt/games/Bios && mount -o bind {self.CARD}/MUOS/bios /mnt/games/Bios")
        self.assertEqual(r.returncode, 0, r.stderr)
        try:
            self.assertEqual(self.c.request("PUT", "/Roms/snes/b.bin", b"bios")[0], 201)
            self.assertEqual(self.ask("MOVE", "/Roms/snes/b.bin", "/Bios/b.bin"), 201)
            self.assertEqual(self.files("MUOS/bios"), ["./b.bin"])
            self.assertEqual(self.ask("DELETE", "/Bios/b.bin"), 204)
        finally:
            self.box.sh(f"umount /mnt/games/Bios && mount -o bind {self.CARD}/bios /mnt/games/Bios && rm -r {self.CARD}/MUOS")

    def test_the_games_folders_are_kept_by_their_other_name_too(self):
        for path in ("/Roms/Saves", "/Roms/bios"):
            self.assertEqual(self.ask("DELETE", path), 403)
            self.assertEqual(self.ask("MOVE", path, "/Roms/snes/x"), 403)
        self.assertEqual(self.files(), ["./Saves", "./bios", "./snes"])

    def test_roms_is_not_copied_into_a_folder_it_holds(self):
        for src, dst in (("/Roms", "/Saves/all"), ("/Roms/Saves", "/Saves/again")):
            self.assertEqual(self.ask("COPY", src, dst), self.into_itself())
        self.assertEqual(self.files(), ["./Saves", "./bios", "./snes"])

    def into_itself(self):
        """What a folder copied into itself by its name gets."""
        self.box.sh(f"mkdir -p {self.CARD}/snes/d")
        status = self.ask("COPY", "/Roms/snes/d", "/Roms/snes/d/e")
        self.box.sh(f"rmdir {self.CARD}/snes/d")
        self.assertGreaterEqual(status, 400)
        return status


COOKIE_RE = r"^pps=[0-9a-f]{32}; Path=/; HttpOnly; SameSite=Strict$"


def cookie_of(headers):
    """The pps=... pair a Set-Cookie header gives, or None."""
    v = headers.get("Set-Cookie")
    return v.split(";", 1)[0] if v else None


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class Token(unittest.TestCase):
    """The QR code's login: GET or HEAD /?k=TOKEN logs in
    without a password: the session cookie and a 303 to the same path without the token."""

    @classmethod
    def setUpClass(cls):
        cls.box = Box(size_mb=64, name="token")
        cls.box.sh("cd /mnt/games && mkdir -p Roms/GBA PaperPlane/logs && echo hello > Roms/game.zip && sync")
        cls.box.start()
        cls.none = Client(cls.box, auth="none")

    @classmethod
    def tearDownClass(cls):
        cls.box.stop()
        cls.box.close()

    def setUp(self):
        # A good login first: no test starts with failed logins left by another (the back-off).
        self.assertEqual(Client(self.box, auth="basic").request("GET", "/Roms/game.zip")[0], 200)

    def test_token_logs_in_and_redirects_without_it(self):
        st, h, body = self.none.request("GET", f"/?k={TOKEN}")
        self.assertEqual((st, body), (303, b""))
        self.assertEqual(h["Location"], "/")
        self.assertRegex(h["Set-Cookie"], COOKIE_RE)
        self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(h["Referrer-Policy"], "no-referrer")
        ck = cookie_of(h)
        st, h2, body = self.none.request("GET", "/", headers={"Cookie": ck})
        self.assertEqual(st, 200)
        self.assertIn(b"<title>PaperPlane</title>", body)
        self.assertIsNone(h2.get("Set-Cookie"))
        self.assertEqual(self.none.request("GET", "/Roms/game.zip", headers={"Cookie": ck})[:3:2], (200, b"hello\n"))
        # HEAD, a folder, another query part, and a cookie already there (none set again).
        st, h, _ = self.none.request("HEAD", f"/Roms/?k={TOKEN}")
        self.assertEqual((st, h["Location"]), (303, "/Roms/"))
        st, h, _ = self.none.request("GET", f"/Roms/GBA/?x=1&k={TOKEN}")
        self.assertEqual((st, h["Location"]), (303, "/Roms/GBA/"))
        st, h, _ = self.none.request("GET", f"/?k={TOKEN}", headers={"Cookie": ck})
        self.assertEqual((st, h["Location"], h.get("Set-Cookie")), (303, "/", None))
        # Never to another host: "//host" and an absolute-form target.
        st, h, _ = self.none.request("GET", f"//evil.example/?k={TOKEN}")
        self.assertEqual((st, h["Location"]), (303, "/"))
        st, h, _ = self.none.request("GET", f"http://{self.box.ip}/Roms/?k={TOKEN}")
        self.assertEqual((st, h["Location"]), (303, "/Roms/"))
        log = self.box.log_with(r" GET http://\S+/Roms/\?k=- 303 ")
        self.assertRegex(log, r" GET /\?k=- 303 bytes=\d+ ms=\d+ auth=token ua=-\n")
        self.assertRegex(log, r" HEAD /Roms/\?k=- 303 bytes=\d+ ms=\d+ auth=token ua=-\n")
        self.assertRegex(log, r" GET /Roms/GBA/\?x=1&k=- 303 ")
        self.assertNotIn(TOKEN, log)

    def test_the_cookie_is_bound_to_the_address(self):
        st, h, _ = self.none.request("GET", f"/?k={TOKEN}")
        # The cookie is MD5 of the session key and the client's address: one for another address fails.
        other = self.box.sh(f"cd /t && printf 'GET /Roms/game.zip HTTP/1.1\\r\\nHost: {self.box.ip}\\r\\nCookie: {cookie_of(h)}\\r\\n"
                            f"Connection: close\\r\\n\\r\\n' | nc {self.box.ip} 80 | head -1")
        # From inside the box the address differs from the published port's (the gateway's).
        self.assertIn("401", other.stdout, other.stdout + other.stderr)

    def test_a_wrong_token_is_a_failed_login(self):
        for k in ("wrong", "", TOKEN.upper(), TOKEN + "x", TOKEN[:-1], "0" * 16, TOKEN + "%00"):
            st, h, body = self.none.request("GET", f"/?k={k}", retry=False)
            self.assertEqual(st, 401, k)
            self.assertTrue(h.get_all("WWW-Authenticate")[0].startswith('Digest realm="PaperPlane"'), k)
            self.assertIsNone(h.get("Set-Cookie"), k)
            self.assertIsNone(h.get("Location"), k)
        bad = r" GET /\?k=- 401 bytes=\d+ ms=\d+ auth=bad token=bad ua=-\n"
        self.assertRegex(self.box.log_with(bad), bad)
        # With the password as well: in, and to the address without the dead token.
        st, h, _ = Client(self.box, auth="basic").request("GET", "/?k=wrong")
        self.assertEqual((st, h["Location"]), (303, "/"))
        self.assertRegex(h["Set-Cookie"], COOKIE_RE)
        good = r" GET /\?k=- 303 bytes=\d+ ms=\d+ auth=password token=bad ua=-\n"
        self.assertRegex(self.box.log_with(good), good)
        self.assertNotIn(TOKEN, self.box.file("xfer.log"))

    def test_only_get_and_head(self):
        # Any other method: k= is nothing, never a login (WebDAV and the page's writes keep theirs).
        for m in ("PUT", "DELETE", "MKCOL", "PROPFIND", "MOVE", "COPY", "LOCK", "PROPPATCH"):
            st, _, _ = self.none.request(m, f"/Roms/t-{m}.txt?k={TOKEN}", body=b"" if m == "PUT" else None)
            self.assertEqual(st, 401, m)
        self.assertEqual(self.box.sh("ls /mnt/games/Roms").stdout.split(), ["GBA", "game.zip"])
        put = r" PUT /Roms/t-PUT.txt\?k=- 401 bytes=0 ms=\d+ auth=none ua=-\n"
        self.assertRegex(self.box.log_with(put), put)
        # OPTIONS needs no login, and k= changes nothing there.
        st, h, _ = self.none.request("OPTIONS", f"/?k={TOKEN}")
        self.assertEqual((st, h.get("Location")), (200, None))

    def test_the_log_names_the_client_family_only(self):
        """ua= is the browser's family (or webdav for a system's WebDAV client): never the operating system or the
        device model the User-Agent names. Stand-in User-Agents only."""
        agents = (
            ("Mozilla/5.0 (iPhone; CPU iPhone OS 99_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
             "Version/99.0 Mobile/15E148 Safari/604.1", "safari"),
            ("Mozilla/5.0 (Macintosh; Intel Mac OS X 99_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/99.0 "
             "Safari/605.1.15", "safari"),
            ("Mozilla/5.0 (Linux; Android 99; FakePhone X9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/999.0.0.0 "
             "Mobile Safari/537.36", "chrome"),
            ("Mozilla/5.0 (iPhone; CPU iPhone OS 99_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
             "CriOS/999.0.0.0 Mobile/15E148 Safari/604.1", "chrome"),
            ("Mozilla/5.0 (iPad; CPU OS 99_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) FxiOS/999.0 "
             "Mobile/15E148 Safari/605.1.15", "firefox"),
            ("Mozilla/5.0 (X11; Linux x86_64; rv:999.0) Gecko/20100101 Firefox/999.0", "firefox"),
            ("Mozilla/5.0 (Windows NT 99.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/999.0.0.0 "
             "Safari/537.36 Edg/999.0.0.0", "edge"),
            ("WebDAVFS/99.0 (03808000) Darwin/99.0.0 (arm64)", "webdav"),
            ("Microsoft-WebDAV-MiniRedir/99.0.99999", "webdav"),
            ("FakeAgent/1.0 (FakeOS 3; FakePhone X9)", "other"),
        )
        for i, (agent, _) in enumerate(agents):
            st, _, _ = self.none.request("GET", f"/?n={i}&k={TOKEN}", headers={"User-Agent": agent})
            self.assertEqual(st, 303, agent)
        log = self.box.log_with(rf" GET /\?n={len(agents) - 1}&k=- 303 ")
        for i, (agent, word) in enumerate(agents):
            self.assertRegex(log, rf" GET /\?n={i}&k=- 303 bytes=\d+ ms=\d+ auth=token ua={word}\n", agent)
        for part in ("iPhone", "iPad", "Mac OS", "Macintosh", "Android", "FakePhone", "FakeOS", "X11", "Windows NT",
                     "Darwin", "MiniRedir", "ios", "mobile", "finder", "ua=windows"):
            self.assertNotIn(part, log, part)

    def test_never_in_the_status_the_page_or_the_log(self):
        self.none.request("GET", f"/?k={TOKEN}")
        c = Client(self.box, auth="basic")
        for path in ("/", "/?pp=js", "/?pp=css", "/?pp=ls", "/Roms/?pp=ls"):
            st, h, body = c.request("GET", path)
            self.assertEqual(st, 200, path)
            self.assertNotIn(TOKEN.encode(), body, path)
            self.assertNotIn(TOKEN, str(h), path)
        for name in ("summary", "xfer.log", "out"):
            self.assertNotIn(TOKEN, self.box.file(name), name)
        self.assertNotIn(TOKEN, self.box.sh("cat /proc/$(sed -n 's/^pid=//p' /t/summary)/cmdline | tr '\\0' ' '").stdout)


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class TokenSession(unittest.TestCase):
    """The token dies with the session: a new start (ppxfer writes a new token) refuses the old
    one and the old cookie; guessing is stopped by the failed-login back-off."""

    def test_a_new_session_refuses_the_old_token(self):
        box = Box(size_mb=64, name="tokensession")
        try:
            box.start()
            none = Client(box, auth="none")
            st, h, _ = none.request("GET", f"/?k={TOKEN}")
            self.assertEqual(st, 303)
            old_cookie = cookie_of(h)
            self.assertEqual(none.request("GET", "/", headers={"Cookie": old_cookie})[0], 200)
            box.stop()
            new = "z" * 8 + "0123456b"  # the next session's
            box.put("token", new + "\n")
            box.start()
            st, _, _ = none.request("GET", f"/?k={TOKEN}", retry=False)
            self.assertEqual(st, 401)
            st, _, _ = none.request("GET", f"/?k={TOKEN}", headers={"Cookie": old_cookie}, retry=False)
            self.assertEqual(st, 401)
            old = r" GET /\?k=- 401 bytes=\d+ ms=\d+ auth=bad token=bad cookie=old ua=-\n"
            self.assertRegex(box.log_with(old), old)
            st, h, _ = none.request("GET", f"/?k={new}")
            self.assertEqual((st, h["Location"]), (303, "/"))
            # A short or bad token file: no start (exit 4), as the pass file.
            box.stop()
            for bad in ("short123\n", "7M2PQ9X4TK3HV8WD\n", ""):
                box.put("token", bad)
                r = box.sh(f"/t/ppxferd --root /mnt/games --bind {box.ip} --port 80 --user {USER} --pass-file /t/pass "
                           "--token-file /t/token --status /t/summary2; echo rc=$?")
                self.assertIn("rc=4", r.stdout, bad)
            r = box.sh(f"/t/ppxferd --root /mnt/games --bind {box.ip} --port 80 --user {USER} --pass-file /t/pass "
                       "--token-file /t/none --status /t/summary2; echo rc=$?")
            self.assertIn("rc=4", r.stdout)
            box.put("token", new + "\n")
            box.start()
            # Guessing: ten wrong tokens in a row, then the address waits, the right token too.
            statuses = [none.request("GET", f"/?k={'x' * 16}", retry=False)[0] for _ in range(11)]
            self.assertEqual(statuses, [401] * 10 + [429])
            self.assertEqual(none.request("GET", f"/?k={new}")[0], 429)
            self.assertNotIn(TOKEN, box.file("xfer.log"))
            self.assertNotIn(new, box.file("xfer.log"))
        finally:
            box.stop()
            box.close()


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class Sampling(unittest.TestCase):
    """While an upload runs: a line every 10 s with its speed each second and the kernel's TCP counters, and the
    upload's own line with min/median/max, stalled seconds and its slowest write."""

    def test_rate_lines(self):
        box = Box(size_mb=64, name="sampling")
        try:
            box.start()
            self.assertRegex(box.file("xfer.log"), r"start .* tcp_rmem=\S+\n")
            c = Client(box)
            a = c.authorization("PUT", "/slow.bin")
            size = 12 * 256 << 10
            s = socket.create_connection(("127.0.0.1", box.port))
            s.sendall(f"PUT /slow.bin HTTP/1.1\r\nHost: {box.ip}\r\nAuthorization: {a}\r\nContent-Length: {size}\r\n\r\n".encode())
            # 256 KiB every 0.4 s: 640 KiB/s for 4.8 s, one gap of 2 s. The server samples once a second of its own
            # clock, so the counts below come from the gaps this side really made (a loaded host stretches them:
            # 9 samples and stall_s=3 once, against a fixed 6-8 and 1-2).
            sent_at = []
            for i in range(12):
                s.sendall(os.urandom(256 << 10))
                sent_at.append(time.monotonic())
                time.sleep(2.0 if i == 6 else 0.4)
            s.settimeout(10)
            self.assertIn(b" 201 ", s.recv(4096))
            s.close()
            end = time.monotonic() + 30  # the request's line, and its rate line after it
            while time.monotonic() < end and not re.search(r"PUT /slow.bin 201 .*\n(.*\n)*.*rate from=", box.file("xfer.log")):
                time.sleep(0.1)
            log = box.file("xfer.log")
            self.assertRegex(log, r"PUT /slow.bin 201 bytes=3145728 ms=\d+ kBps=\d+/\d+/\d+ stall_s=\d+ write_ms=\d+/\d+ "
                                  r"ofo=\+\d+ dup=\+\d+\n", log)
            # A stalled second needs a gap of more than a second between two sends: the 2 s one at least, and at most
            # one per second of every gap over one second (plus one for where a second's edge falls).
            gaps = [b - a for a, b in zip(sent_at, sent_at[1:])]
            stall = int(re.search(r" stall_s=(\d+) ", log).group(1))
            self.assertGreaterEqual(stall, 1, log)
            self.assertLessEqual(stall, sum(int(g) for g in gaps if g > 1) + 1, (gaps, log))
            lines = re.findall(r"rate from=\d+ kBps=([\d,]+) segs=([\d,]+) ofo=([\d,]+) dup=([\d,]+)\n", log)
            self.assertTrue(lines, log)
            kbps = [int(x) for l in lines for x in l[0].split(",")]
            self.assertEqual(sum(kbps), 3072, log)  # every byte counted once
            # A sample a second while data comes: about the seconds from the first send to the last (6.4 s on an idle
            # host), give or take where the seconds' edges fall.
            span = sent_at[-1] - sent_at[0]
            self.assertTrue(int(span) - 1 <= len(kbps) <= int(span) + 3, (span, log))
            # about 2,300 segments of up to 1,448 bytes for 3 MiB (loopback may merge them: at least 1 a second with data)
            segs = [int(x) for l in lines for x in l[1].split(",")]
            self.assertGreater(sum(segs), 0, log)
        finally:
            box.stop()
            box.close()


@unittest.skipUnless(have_docker(), "needs Docker")
class Fuzz(unittest.TestCase):
    """tests/behaviour/xfer_fuzz.c for XFER_FUZZ_S seconds (20 by default, the full tier's; set it for a longer run),
    with AddressSanitizer and UBSan, in the glibc SDK (sdk/glibc, stage sdk: Debian trixie's gcc with libasan8 and
    libubsan1; tools/sdk.py makes it offline when missing)."""

    def test_no_sanitizer_report(self):
        secs = int(os.environ.get("XFER_FUZZ_S", "20"))
        seed = os.environ.get("XFER_FUZZ_SEED", str(int(time.time())))
        image = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "image", "glibc"],
                               capture_output=True, text=True, check=True).stdout.strip()
        r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network", "none",
                            "--cap-add", "SYS_PTRACE", "-v", f"{ROOT}:/src:ro", image, "sh", "/src/tests/behaviour/xfer/fuzz.sh",
                            str(secs), seed], capture_output=True, text=True, timeout=secs + 600)
        self.assertEqual(r.returncode, 0, f"seed {seed}\n{r.stdout[-3000:]}\n{r.stderr[-6000:]}")
        n = int(re.search(r"inputs=(\d+)", r.stdout).group(1))
        self.assertGreater(n, 1000)
        answers = re.findall(r"(\d+) answer (\w+) (\d+)", r.stdout)
        reached = {(m, st) for _, m, st in answers}
        # The whole-connection target got past the head, the address and the login to handlers.
        self.assertTrue(any(st in ("200", "201", "204", "207") for _, st in reached), r.stdout)
        print(f"\nfuzz: {n} inputs in {secs} s, seed {seed}, {len(reached)} method/status pairs", file=sys.stderr)


LITMUS_TAG = "a10cfw-litmus:1"
# What litmus marks as failed by design: PROPPATCH is answered, not stored (Windows only needs the
# answer), and LOCK is answered, never enforced (Finder needs class 2 to mount read-write).
LITMUS_EXPECTED = {
    "props": {"propget"},
    "locks": {"notowner_modify", "notowner_lock", "copy", "cond_put_corrupt_token", "fail_complex_cond_put",
              "fail_cond_put_unlocked"},
}


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()), "needs Docker and the build cache's ppxferd")
class Litmus(unittest.TestCase):
    """litmus 0.13 (tests/behaviour/xfer/litmus.Dockerfile, built here if missing; a test tool, never shipped)
    against ppxferd on FAT, from a container on the server's own network."""

    @classmethod
    def setUpClass(cls):
        if subprocess.run(["docker", "image", "inspect", LITMUS_TAG], capture_output=True).returncode != 0:
            r = subprocess.run(["docker", "build", "--platform", "linux/arm64", "-t", LITMUS_TAG, "-f",
                                os.path.join(ROOT, "tests", "behaviour", "xfer", "litmus.Dockerfile"), os.path.join(ROOT, "tests", "behaviour", "xfer")],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise unittest.SkipTest("could not build the litmus image: " + r.stderr[-300:])
        cls.box = Box(size_mb=128, name="litmus")
        cls.box.sh("mkdir -p /mnt/games/Inbox")
        cls.box.start()

    @classmethod
    def tearDownClass(cls):
        cls.box.stop()
        cls.box.close()

    def suite(self, name):
        r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                            f"container:{self.box.name}", LITMUS_TAG, "env", f"TESTS={name}", "litmus",
                            f"http://{self.box.ip}/Inbox/", USER, PASSWORD], capture_output=True, text=True, timeout=600)
        out = r.stdout
        m = re.search(rf"summary for `{name}': of (\d+) tests run: (\d+) passed", out)
        self.assertTrue(m, out[-2000:])
        failed = set(re.findall(r"^\s*\d+\. (\w+)\.* FAIL", out, re.M))
        self.assertEqual(failed - LITMUS_EXPECTED.get(name, set()), set(), out[-4000:])
        print(f"\nlitmus {name}: {m.group(2)} of {m.group(1)} passed", file=sys.stderr)

    def test_basic(self):
        self.suite("basic")

    def test_copymove(self):
        self.suite("copymove")

    def test_props(self):
        self.suite("props")

    def test_locks(self):
        self.suite("locks")

    def test_http(self):
        self.suite("http")


@unittest.skipUnless(os.environ.get("XFER_SLOW") == "1" and have_docker() and os.path.exists(server_binary()),
                     "XFER_SLOW=1: a real 4 GiB upload")
class Slow(unittest.TestCase):
    """A chunked upload of 4 GiB and one byte (no Content-Length, as a client that can't say the size
    first): refused when it passes the limit, nothing left under any name, the space given back."""

    def test_past_4_gib_chunked(self):
        box = Box(size_mb=5300, name="xferslow")
        try:
            box.start()
            c = Client(box)
            before = box.sh("df -k /mnt/games | tail -1 | awk '{print $4}'").stdout
            piece = b"\0" * (8 << 20)
            pieces = [piece] * 512 + [b"x"]  # 4 GiB + 1
            t0 = time.time()
            try:
                st, _, body = c.request("PUT", "/big.bin", pieces, chunked=True)
            except (ConnectionError, BrokenPipeError) as e:
                st, body = 0, str(e).encode()
            secs = time.time() - t0
            self.assertIn(st, (413, 0), body)
            end = time.time() + 60  # until the server has logged the refusal (a 60 s hang guard); then what is left on GAMES
            while time.time() < end and "PUT /big.bin 413 " not in box.file("xfer.log"):
                time.sleep(0.05)
            left = box.sh("find /mnt/games -type f").stdout.split()
            self.assertEqual(left, [], left)  # no big.bin, no .pp-tmp-, no journal
            after = int(box.sh("df -k /mnt/games | tail -1 | awk '{print $4}'").stdout)
            self.assertLessEqual(int(before) - after, 64)  # PaperPlane/, made for the journal, keeps a cluster
            self.assertRegex(box.file("xfer.log"), r"files_put path=big.bin bytes=\d+ ms=\d+ result=aborted\n.*PUT /big.bin 413 ")
            print(f"\n4 GiB + 1 chunked: {st} after {secs:.0f} s", file=sys.stderr)
        finally:
            box.stop()
            box.close()


def check_one_login(test, log, upload):
    """After the page's first login, no request of the page needs a 401 (the session cookie), and
    the upload is one PUT: its body is never sent twice."""
    reqs = re.findall(r"^\d+ \S+ ([A-Z]+) (\S+) (\d{3}) bytes=\d+ ms=\d+(.*)$", log, re.M)
    first_ok = next(i for i, (m, p, st, _) in enumerate(reqs) if st == "200")
    late = [r for r in reqs[first_ok:] if r[2] == "401"]
    test.assertEqual(late, [], log)
    test.assertTrue(all("auth=none" in r[3] for r in reqs[:first_ok] if r[2] == "401"), log)
    puts = [r for r in reqs if r[0] == "PUT" and r[1] == upload]
    test.assertEqual(len(puts), 1, log)
    test.assertEqual(puts[0][2], "201", log)
    test.assertRegex(puts[0][3], r"^ (kBps=\d+/\d+/\d+ stall_s=\d+ )?write_ms=\d+/\d+ ofo=\+\d+ dup=\+\d+$", log)


CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


@unittest.skipUnless(have_docker() and os.path.exists(server_binary()) and os.path.exists(CHROME) and shutil.which("node"),
                     "needs Docker, node and Chrome (CHROME)")
class Browser(unittest.TestCase):
    """The page in headless Chrome (tests/behaviour/xfer/browser.mjs, over Chrome's DevTools protocol), through a
    local proxy that gives each request the device's Host (tests/behaviour/xfer/host_proxy.py): list, upload,
    a name taken (skip, then replace), new folder, rename (and onto a taken name), a bad name,
    delete, the read-only and private folders, a download's headers; no console error and no
    Content-Security-Policy report; Chrome logs in with Digest."""

    def test_page(self):
        self.page()

    def test_page_without_preemptive_login(self):
        """As Safari on the iPhone: no password sent before a 401 (the proxy takes it off
        the first try of each request). The session cookie still saves every 401 after the first."""
        self.page("--no-preemptive")

    def test_page_without_cookies(self):
        """A browser that keeps no cookies, and no password before a 401: every request is
        challenged and the upload's body goes twice; the bar still never goes back."""
        self.page("--no-preemptive", "--no-cookie", env={"ONE_MB": "24"}, one_login=False)

    def test_page_from_the_qr_code(self):
        """As a phone that scanned the screen's QR code: /?k=TOKEN, no password ever asked for and
        no 401 in the whole visit (the token's cookie), and the token gone from the address."""
        self.page("--no-preemptive", env={"TOKEN": TOKEN}, token=True)

    def page(self, *proxy_args, env=None, one_login=True, token=False):
        box = Box(size_mb=64, name="browser")
        work = tempfile.mkdtemp(prefix="browser-")
        try:
            box.sh("cd /mnt/games && mkdir -p Roms/GBA PaperPlane/logs PaperPlane/wifi PaperPlane/accounts && "
                   "echo log > PaperPlane/logs/menu.txt && echo s > PaperPlane/wifi/wpa_supplicant.conf")
            box.start()
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                lport = s.getsockname()[1]
            px = subprocess.Popen([sys.executable, "-I", os.path.join(ROOT, "tests", "behaviour", "xfer", "host_proxy.py"), str(lport),
                                   str(box.port), box.ip, *proxy_args], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(px.stdout.readline().strip(), "ready")
                r = subprocess.run(["node", os.path.join(ROOT, "tests", "behaviour", "xfer", "browser.mjs"), str(lport), USER, PASSWORD, work],
                                   capture_output=True, text=True, timeout=900, env=dict(os.environ, **(env or {})))
            finally:
                px.terminate()
                out = px.stdout.read()
            self.assertIn("ALL PASSED", r.stdout, r.stdout + r.stderr)
            print("\n" + next((l for l in r.stdout.splitlines() if l.startswith("widths ")), "no widths")[:300], file=sys.stderr)
            if token:
                log = box.log_with(r" PUT /one.gba 201 ")
                self.assertEqual([l for l in out.splitlines() if l.startswith("auth ")], [], out)  # no password sent
                self.assertNotRegex(log, r" 401 bytes=", log)
                self.assertRegex(log, r" GET /\?k=- 303 bytes=\d+ ms=\d+ auth=token ua=chrome\n")
                self.assertNotIn(TOKEN, log)
                check_one_login(self, log, "/one.gba")
            elif one_login:
                self.assertEqual({l.split()[1] for l in out.splitlines() if l.startswith("auth ")}, {"Digest"})
                check_one_login(self, box.log_with(r" PUT /one.gba 201 "), "/one.gba")
            else:
                self.assertEqual({l.split()[1] for l in out.splitlines() if l.startswith("auth ")}, {"Digest"})
                self.assertRegex(box.file("xfer.log"), r"PUT /one.gba 401 bytes=0 ms=\d+ auth=none ua=chrome\n", box.file("xfer.log"))
            print("\nbrowser: " + str(r.stdout.count("PASS ")) + " checks passed", file=sys.stderr)
        finally:
            box.stop()
            box.close()
            shutil.rmtree(work, ignore_errors=True)


WEBKIT_TAG = "a10cfw-webkit:1.48.0"
WEBKIT_BASE = "mcr.microsoft.com/playwright/python@sha256:acc6300abda1a16dba3a0d39583c8be53e619a3f23d4a0eeeb8de0a9275c47ac"


def have_image(tag):
    return have_docker() and subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0


@unittest.skipUnless(os.path.exists(server_binary()) and (have_image(WEBKIT_TAG) or have_image(WEBKIT_BASE)),
                     "needs Docker, the build cache's ppxferd and Playwright's image (docker pull "
                     "mcr.microsoft.com/playwright/python:v1.48.0-noble; tests/behaviour/xfer/webkit.Dockerfile adds the package; "
                     "a test tool, never shipped)")
class WebKit(unittest.TestCase):
    """The page in WebKit, the engine of Safari on the iPhone (tests/behaviour/xfer/webkit.py, in Playwright's
    own image, on the server container's network): it sends no password before a 401, as Safari on an iPhone does.
    After the first login no request needs a 401 (the session cookie), the upload is one PUT (its body sent once),
    and the progress bar never goes back. Playwright's WebKit uses libsoup for its network, not Safari's CFNetwork."""

    @classmethod
    def setUpClass(cls):
        if not have_image(WEBKIT_TAG):
            r = subprocess.run(["docker", "build", "--platform", "linux/arm64", "-t", WEBKIT_TAG, "-f",
                                os.path.join(ROOT, "tests", "behaviour", "xfer", "webkit.Dockerfile"), os.path.join(ROOT, "tests", "behaviour", "xfer")],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise unittest.SkipTest("could not build the WebKit image: " + r.stderr[-300:])

    def test_one_login_one_put(self):
        self.visit()

    def test_from_the_qr_code(self):
        """No credentials at all: the QR code's address logs in (no 401 in the whole visit), and the
        token leaves the address bar."""
        log = self.visit(TOKEN)
        self.assertNotRegex(log, r" 401 bytes=", log)
        self.assertRegex(log, r" GET /\?k=- 303 bytes=\d+ ms=\d+ auth=token ua=safari\n")
        self.assertNotIn(TOKEN, log)

    def visit(self, *token):
        box = Box(size_mb=128, name="webkit")
        try:
            box.sh("cd /mnt/games && mkdir -p Roms/GBA PaperPlane/logs && head -c 41943040 /dev/urandom > /t/big.bin")
            box.start()
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--network", f"container:{box.name}",
                                "-v", f"{os.path.join(ROOT, 'tests', 'behaviour', 'xfer')}:/x:ro", "-v", f"{box.top}:/t:ro", WEBKIT_TAG,
                                "python3", "-I", "/x/webkit.py", box.ip, USER, PASSWORD, "/t/big.bin", *token],
                               capture_output=True, text=True, timeout=600)
            self.assertIn("ALL PASSED", r.stdout, r.stdout + r.stderr[-3000:])
            log = box.log_with(r" PUT /big.bin 201 ")
            check_one_login(self, log, "/big.bin")
            self.assertEqual(box.sh("stat -c %s /mnt/games/big.bin").stdout.strip(), "41943040")
            print("\nwebkit: " + str(r.stdout.count("PASS ")) + " checks passed; 401s: "
                  + str(len(re.findall(r" 401 bytes=", log))), file=sys.stderr)
            return log
        finally:
            box.stop()
            box.close()


# ------------------------------------------------------------------ the service, under BusyBox

def load_builder():
    import importlib.util
    spec = importlib.util.spec_from_file_location("image.boot.rockchip", os.path.join(ROOT, "image", "boot", "rockchip.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["image.boot.rockchip"] = module
    spec.loader.exec_module(module)
    return module


SYSTEM = os.path.join(ROOT, "system")
SH = "#!/t/bb/sh\n"
# A stand-in for ppxferd: writes its arguments, a summary with state=on and its pid; on TERM,
# state=off and exit, unless $FAKE/ignore_term (then only KILL ends it).
FAKE_XFERD = r"""
echo "$*" >"$FAKE/args"
st=""
while [ $# -gt 0 ]; do [ "$1" = --status ] && st=$2; shift; done
if [ -e "$FAKE/ignore_term" ]; then trap '' TERM; else trap 'printf "state=off\n" >"$st"; exit 0' TERM; fi
printf 'state=on\npid=%s\nurl=http://x/\nclients=0\nuploading=0\n' "$$" >"$st"
i=0
while [ $i -lt 600 ]; do sleep 0.1; i=$((i+1)); done
"""
PASSWORD_FORM = r"^[0-9]{6}$"
CROCKFORD_TOKEN = r"^[0-9abcdefghjkmnpqrstvwxyz]{16}$"


@unittest.skipUnless(have_docker(), "needs Docker")
class Service(unittest.TestCase):
    """system/lib/paperplane/ppxfer, and its calls from ppwifi, ppwifi-dhcp.sh and shutdown.sh, under the
    pinned aarch64 BusyBox ash in an arm64 container with no network, with a stand-in ppxferd."""

    @classmethod
    def setUpClass(cls):
        builder = load_builder()
        cls.top = tempfile.mkdtemp(prefix="xfersvc-")
        bb_dir = os.path.join(cls.top, "bb")
        os.makedirs(bb_dir)
        pins = PINS["busybox"]
        blob = sys.modules["image.common"].extract_deb_member(sys.modules["image.common"].busybox_deb(ROOT, pins), pins["deb_member"])
        assert hashlib.sha256(blob).hexdigest() == pins["binary_sha256"]
        with open(os.path.join(bb_dir, "busybox"), "wb") as fh:
            fh.write(blob)
        os.chmod(os.path.join(bb_dir, "busybox"), 0o755)
        for applet in sys.modules["image.common"].read_applets(blob):
            if "/" not in applet and applet != "busybox":
                os.symlink("busybox", os.path.join(bb_dir, applet))
        shutil.copy(server_binary(), os.path.join(cls.top, "ppxferd"))
        cls.container = f"a10cfw-xfersvc-{os.getpid()}"
        image = TEST_BASE_IMAGE
        cls.life = lifeline.start(["--init", "--name", cls.container, "--pull=never", "--platform", "linux/arm64",
                                   "--network", "none", "-v", f"{cls.top}:/t", image], "/t/bb/sh")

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
        self.mounts(True)
        lib = os.path.join(self.host, "lib")
        os.makedirs(lib)
        for n in os.listdir(os.path.join(SYSTEM, "lib", "paperplane")):
            with open(os.path.join(SYSTEM, "lib", "paperplane", n)) as fh:
                text = fh.read()
            with open(os.path.join(lib, n), "w") as fh:
                fh.write(text.replace("#!/bin/sh\n", SH, 1))
            os.chmod(os.path.join(lib, n), 0o755)
        fake = os.path.join(self.root, "usr", "sbin", "fakexferd")
        with open(fake, "w") as fh:
            fh.write(SH + FAKE_XFERD)
        os.chmod(fake, 0o755)
        self.sh(f"/t/bb/mkfifo {self.case}/root/run/paperplane/log.fifo")
        self.env = {"PAPERPLANE_ROOT": f"{self.case}/root", "PAPERPLANE_LIB": f"{self.case}/lib", "PAPERPLANE_PATH": "/t/bb",
                    "PPXFER_XFERD": f"{self.case}/root/usr/sbin/fakexferd", "PPXFER_COMM": "fakexferd",
                    "FAKE": f"{self.case}/root/fake"}

    def mounts(self, games):
        self.put("proc/mounts", "/dev/mmcblk0p2 / ext4 ro 0 0\n" + ("/dev/mmcblk0p3 /mnt/games vfat rw,noatime 0 0\n" if games else ""))

    # Files the scripts read, once a case runs, are written and removed in the container (a removed driver folder was
    # still there for the running case under the suites' load: "restore skipped why=no_driver" missing).
    def put(self, rel, text=""):
        r = container_exec.put(self.container, "/t/bb/sh", f"{self.case}/root/{rel}", text)
        self.assertEqual(r.returncode, 0, r.stderr)

    def drop(self, rel):
        r = self.sh(f"rm -rf '{self.case}/root/{rel}'")
        self.assertEqual(r.returncode, 0, r.stderr)

    def wifi(self, ip="192.0.2.20/24", connected=1):
        self.put("run/ppwifi/summary", f"gen=1\nwifi=on\nlink=COMPLETED\nssid_hex=6869\nip={ip}\nconnected={connected}\n")

    def ppxfer(self, *args, env=None):
        return self.sh(f"{self.case}/lib/ppxfer " + " ".join(args), dict(self.env, **(env or {})))

    def read(self, rel):
        p = os.path.join(self.root, rel)
        if not os.path.exists(p):
            return ""
        with open(p) as fh:
            return fh.read()

    def status(self):
        return dict(l.split("=", 1) for l in self.ppxfer("status").stdout.splitlines() if "=" in l)

    def wait_state(self, state, timeout=60):  # hang guard
        end = time.time() + timeout
        while time.time() < end:
            if f"state={state}" in self.read("run/ppxfer/summary"):
                return
            time.sleep(0.05)
        self.fail(f"never state={state}: {self.read('run/ppxfer/summary')}")

    def test_refusals_say_why(self):
        r = self.ppxfer("start", env={"PPXFER_XFERD": "/nonexistent"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.status()["error"], "unavailable")
        self.assertEqual(self.ppxfer("start").returncode, 1)
        self.assertEqual(self.status()["error"], "no_wifi")
        self.wifi(connected=0)
        self.assertEqual(self.ppxfer("start").returncode, 1)
        self.assertEqual(self.status()["error"], "no_wifi")
        self.wifi()
        self.mounts(False)
        self.assertEqual(self.ppxfer("start").returncode, 1)
        self.assertEqual(self.status()["error"], "no_games")
        self.mounts(True)
        self.put("run/ppwifi/asleep")
        self.assertEqual(self.ppxfer("start").returncode, 1)
        self.assertEqual(self.status()["error"], "asleep")
        self.drop("run/ppwifi/asleep")
        self.put("run/paperplane/shutting_down")
        self.assertEqual(self.ppxfer("start").returncode, 1)
        self.assertEqual(self.status()["error"], "shutting_down")
        self.assertEqual(self.status()["state"], "off")
        self.assertIn("start refused why=shutting_down", self.read("run/paperplane/xfer.log"))

    def test_start_then_stop(self):
        self.wifi()
        r = self.ppxfer("start")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.wait_state("on")
        args = self.read("fake/args").split()
        self.assertEqual(args, ["--root", f"{self.case}/root/mnt/games", "--bind", "192.0.2.20", "--port", "80", "--user",
                                "paperplane", "--pass-file", f"{self.case}/root/run/ppxfer/pass", "--token-file",
                                f"{self.case}/root/run/ppxfer/token", "--status",
                                f"{self.case}/root/run/ppxfer/summary", "--log", f"{self.case}/root/run/paperplane/xfer.log"])
        pw = self.read("run/ppxfer/pass").strip()
        self.assertRegex(pw, PASSWORD_FORM)
        tok = self.read("run/ppxfer/token").strip()
        self.assertRegex(tok, CROCKFORD_TOKEN)
        for name in ("pass", "token"):
            mode = self.sh(f"/t/bb/stat -c %a {self.case}/root/run/ppxfer/{name}").stdout.strip()
            self.assertEqual(mode, "600", name)
        st = self.status()
        self.assertEqual(st["state"], "on")
        for secret in (pw, tok):
            self.assertNotIn(secret, self.ppxfer("status").stdout)
            self.assertNotIn(secret, self.read("run/paperplane/xfer.log"))
            self.assertNotIn(secret, self.read("run/ppxfer/summary"))
        self.assertNotIn(pw, tok)
        pid = st["pid"]
        # again: the same server
        self.assertEqual(self.ppxfer("start").returncode, 0)
        self.assertEqual(self.status()["pid"], pid)
        self.assertEqual(self.read("run/ppxfer/pass").strip(), pw)
        self.assertEqual(self.read("run/ppxfer/token").strip(), tok)
        # TERM was enough (killed=0 below): no wait for a KILL.
        self.assertEqual(self.ppxfer("stop").returncode, 0)
        self.assertEqual(self.sh(f"[ -d /proc/{pid} ] && echo alive").stdout, "")
        self.assertEqual(self.status()["state"], "off")
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppxfer/pass")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppxfer/token")))
        self.assertRegex(self.read("run/paperplane/xfer.log"), r"\d+ stop why=request ms=\d+ killed=0\n")

    def test_system_folders_from_the_games_skeleton(self):
        # The image's GAMES skeleton (as gamessetup.sh's): its Roms/ is the server's list of system folders.
        os.makedirs(os.path.join(self.root, "usr/share/paperplane/games/Roms/GBA"))
        self.wifi()
        self.assertEqual(self.ppxfer("start").returncode, 0)
        self.wait_state("on")
        args = self.read("fake/args").split()
        self.assertEqual(args[-2:], ["--systems", f"{self.case}/root/usr/share/paperplane/games/Roms"])
        self.ppxfer("stop")

    def test_passwords_differ(self):
        self.wifi()
        seen, tokens = set(), set()
        for _ in range(4):
            self.ppxfer("start")
            seen.add(self.read("run/ppxfer/pass").strip())
            tokens.add(self.read("run/ppxfer/token").strip())
            self.ppxfer("stop")
        self.assertEqual(len(seen), 4)
        self.assertEqual(len(tokens), 4)
        for t in tokens:
            self.assertRegex(t, CROCKFORD_TOKEN)

    def test_stop_kills_one_that_ignores_term(self):
        self.wifi()
        self.put("fake/ignore_term")
        self.ppxfer("start")
        self.wait_state("on")
        pid = self.status()["pid"]
        self.ppxfer("stop")
        self.assertEqual(self.sh(f"[ -d /proc/{pid} ] && echo alive").stdout, "")
        self.assertIn("killed=1", self.read("run/paperplane/xfer.log"))
        self.assertEqual(self.status()["state"], "off")

    def test_new_address_restarts_with_the_same_password(self):
        self.wifi()
        self.ppxfer("start")
        self.wait_state("on")
        pw, pid = self.read("run/ppxfer/pass").strip(), self.status()["pid"]
        tok = self.read("run/ppxfer/token").strip()
        self.assertEqual(self.ppxfer("lease").returncode, 0)  # same address: nothing
        self.assertEqual(self.status()["pid"], pid)
        self.wifi(ip="192.0.2.77/24")
        self.ppxfer("lease")
        self.wait_state("on")
        self.assertNotEqual(self.status()["pid"], pid)
        self.assertIn("--bind 192.0.2.77", self.read("fake/args"))
        self.assertEqual(self.read("run/ppxfer/pass").strip(), pw)
        self.assertEqual(self.read("run/ppxfer/token").strip(), tok)
        self.wifi(ip="", connected=0)
        self.ppxfer("lease")
        st = self.status()
        self.assertEqual((st["state"], st["error"]), ("off", "no_wifi"))
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppxfer/token")))

    def test_dhcp_script_hands_a_new_lease_to_ppxfer(self):
        self.wifi()
        self.ppxfer("start")
        self.wait_state("on")
        self.put("run/ppwifi/state", "off\n")
        self.wifi(ip="192.0.2.99/24")
        env = dict(self.env, ip="192.0.2.99", mask="24", interface="wlan0", PPWIFI_IP="/t/bb/true")
        r = self.sh(f"{self.case}/lib/ppwifi-dhcp.sh bound", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        end = time.time() + 60  # hang guard
        while time.time() < end and "192.0.2.99" not in self.read("fake/args"):
            time.sleep(0.1)
        self.assertIn("--bind 192.0.2.99", self.read("fake/args"))
        self.ppxfer("stop")

    def test_ppwifi_stops_it_first(self):
        self.wifi()
        self.ppxfer("start")
        self.wait_state("on")
        pid = self.status()["pid"]
        r = self.sh(f"PPWIFI_SOURCE_ONLY=1 . {self.case}/lib/ppwifi; stop_xfer suspend", self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.sh(f"[ -d /proc/{pid} ] && echo alive").stdout, "")
        self.assertIn("stop why=suspend", self.read("run/paperplane/xfer.log"))
        with open(os.path.join(SYSTEM, "lib", "paperplane", "ppwifi")) as fh:
            ppwifi = fh.read()
        for fn, first in (("cmd_suspend", 'stop_xfer suspend'), ("cmd_shutdown", 'stop_xfer shutdown'),
                          ("do_off", 'stop_xfer wifi_off')):
            body = ppwifi.split(f"\n{fn}() {{\n", 1)[1]
            lines = [l.strip() for l in body.splitlines()[:5]]
            self.assertIn(first, lines, fn)
        with open(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")) as fh:
            shutdown = fh.read()
        # The transfer, then SSH, then the network services (Tailscale, Syncthing), all before Wi-Fi (and Bluetooth,
        # which stops beside it).
        self.assertIn("stop_frontend\nstop_xfer\nstop_ssh\nstop_netapps\nstop_bt &\nbt_stop=$!\nstop_wifi\n"
                      "wait \"$bt_stop\"\n", shutdown)

    def test_real_server_on_loopback(self):
        shutil.copy(os.path.join(self.top, "ppxferd"), os.path.join(self.root, "usr/sbin/ppxferd"))
        self.wifi(ip="127.0.0.1/8")
        env = {"PPXFER_XFERD": f"{self.case}/root/usr/sbin/ppxferd", "PPXFER_COMM": "ppxferd", "PPXFER_PORT": "8080"}
        r = self.ppxfer("start", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.wait_state("on")
        st = dict(l.split("=", 1) for l in self.ppxfer("status", env=env).stdout.splitlines())
        self.assertEqual((st["state"], st["url"]), ("on", "http://127.0.0.1:8080/"))
        r = self.sh("/t/bb/wget -q -O - http://127.0.0.1:8080/ 2>&1; echo rc=$?")
        self.assertIn("401", r.stdout + r.stderr)
        # The QR code's address: a 303 to / (BusyBox wget keeps no cookie, so / is then a 401).
        tok = self.read("run/ppxfer/token").strip()
        r = self.sh(f"/t/bb/wget -S -O /dev/null http://127.0.0.1:8080/?k={tok} 2>&1; echo rc=$?")
        self.assertIn("HTTP/1.1 303 See Other", r.stdout)
        self.assertIn("Location: /", r.stdout)
        self.assertRegex(r.stdout, r"Set-Cookie: pps=[0-9a-f]{32}; Path=/; HttpOnly; SameSite=Strict")
        self.assertIn(" token=yes ", self.read("run/paperplane/xfer.log"))
        self.ppxfer("stop", env=env)
        self.assertIn("state=off", self.read("run/ppxfer/summary"))
        log = self.read("run/paperplane/xfer.log")
        self.assertRegex(log, r" GET /\?k=- 303 bytes=\d+ ms=\d+ auth=token ua=other\n")
        self.assertIn("start ip=set port=8080", log)
        self.assertRegex(log, r"stop uploads=0 bytes=0 aborted=0 s=\d+")


if __name__ == "__main__":
    unittest.main()
