#!/usr/bin/env python3
"""tools/fetch.py, the download cache: get, fill, seed, check and the entries it reads from manifest/; and that no
builder downloads by itself. Every test runs on a cache of its own (PP_DL) with no network: the one download test
serves its file from a local HTTP server on 127.0.0.1."""
import contextlib
import functools
import gzip
import hashlib
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.dont_write_bytecode = True
import fetch  # noqa: E402

DATA = b"pinned bytes\n"
SHA = hashlib.sha256(DATA).hexdigest()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


class CacheCase(unittest.TestCase):
    """A cache of its own (PP_DL), offline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dl = os.path.join(self.tmp.name, "dl")
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env.update(PP_DL=self.dl, PP_OFFLINE="1")
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)

    def path(self, *parts):
        return os.path.join(self.tmp.name, *parts)


class Cache(CacheCase):
    def test_the_cache_is_pp_dl_one_file_per_sha256(self):
        self.assertEqual(fetch.cache_dir(), os.path.abspath(self.dl))
        self.assertEqual(fetch.entry_path(SHA), os.path.join(self.dl, "sha256", SHA))
        with mock.patch.dict(os.environ, {"PP_DL": ""}):
            self.assertEqual(fetch.cache_dir(), os.path.expanduser("~/.cache/paperplane"))

    def test_a_file_already_there_goes_into_the_cache(self):
        out = write(self.path("src", "a.tar.gz"), DATA)
        fetch.get(out, ["https://example.invalid/a.tar.gz"], SHA)
        with open(fetch.entry_path(SHA), "rb") as fh:
            self.assertEqual(fh.read(), DATA)
        self.assertEqual(os.stat(fetch.entry_path(SHA)).st_mode & 0o777, 0o444)

    def test_offline_from_the_cache(self):
        fetch.store(write(self.path("seed", "x"), DATA), SHA)
        out = self.path("build", "src", "a.tar.gz")
        os.makedirs(os.path.dirname(out))
        fetch.get(out, ["https://example.invalid/a.tar.gz"], SHA)
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), DATA)
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o644, "the copy is the builder's, writable")
        self.assertEqual([n for n in os.listdir(os.path.dirname(out)) if n.endswith(".part")], [])

    def test_offline_and_missing_names_the_url(self):
        with self.assertRaisesRegex(fetch.FetchError, r"not in the download cache .* PP_OFFLINE is set: "
                                    + SHA + r" from https://example.invalid/a.tar.gz \(13 bytes\)"):
            fetch.get(self.path("a.tar.gz"), ["https://example.invalid/a.tar.gz"], SHA, 13)
        self.assertFalse(os.path.exists(self.path("a.tar.gz")))

    def test_another_file_at_the_path_is_refused_and_kept(self):
        out = write(self.path("a.tar.gz"), b"something else")
        fetch.store(write(self.path("seed", "x"), DATA), SHA)
        with self.assertRaisesRegex(fetch.FetchError, r"a\.tar\.gz is not the pinned file"):
            fetch.get(out, ["https://example.invalid/a.tar.gz"], SHA)
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), b"something else")

    def test_a_damaged_entry_is_dropped(self):
        fetch.store(write(self.path("seed", "x"), DATA), SHA)
        entry = fetch.entry_path(SHA)
        os.chmod(entry, 0o644)
        write(entry, b"damaged")
        self.assertFalse(fetch.has(SHA))
        self.assertFalse(os.path.exists(entry))

    def test_store_checks_the_pin(self):
        with self.assertRaisesRegex(fetch.FetchError, "not the pinned"):
            fetch.store(write(self.path("x"), b"other"), SHA)
        self.assertEqual(os.listdir(os.path.join(self.dl, "sha256")), [])

    def test_the_cli(self):
        out = self.path("o", "a.tar.gz")
        r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "fetch.py"), "get", "--sha256", SHA,
                            "--url", "https://example.invalid/a.tar.gz", "--out", out],
                           capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(r.returncode, 1)
        self.assertIn("fetch: not in the download cache", r.stderr)
        fetch.store(write(self.path("seed", "x"), DATA), SHA)
        os.makedirs(os.path.dirname(out))
        r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "fetch.py"), "get", "--sha256", SHA,
                            "--url", "https://example.invalid/a.tar.gz", "--out", out],
                           capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_a_download_is_checked_before_it_is_kept(self):
        served = self.path("www")
        write(os.path.join(served, "a.tar.gz"), DATA)
        write(os.path.join(served, "bad.tar.gz"), b"not it")
        quiet = type("Quiet", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *a: None})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(quiet, directory=served))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        os.environ["PP_OFFLINE"] = ""
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(fetch.FetchError, "not the pinned"):
                fetch.get(self.path("o", "bad.tar.gz"), [base + "/bad.tar.gz"], SHA)
            self.assertFalse(fetch.has(SHA))
            os.makedirs(self.path("o"), exist_ok=True)
            fetch.get(self.path("o", "a.tar.gz"), [base + "/missing.tar.gz", base + "/a.tar.gz"], SHA)
        self.assertTrue(fetch.has(SHA))

    def test_debian_pool_files_try_the_mirror_first(self):
        snap = "https://snapshot.debian.org/archive/debian/20261101T000000Z"
        self.assertEqual(fetch.with_mirrors([f"{snap}/pool/main/z/zlib/z.deb"]),
                         ["https://deb.debian.org/debian/pool/main/z/zlib/z.deb", f"{snap}/pool/main/z/zlib/z.deb"])
        sec = "https://snapshot.debian.org/archive/debian-security/20261101T000000Z/pool/updates/main/e/x.deb"
        self.assertEqual(fetch.with_mirrors([sec])[0],
                         "https://security.debian.org/debian-security/pool/updates/main/e/x.deb")
        self.assertEqual(fetch.with_mirrors([f"{snap}/dists/trixie/InRelease"]), [f"{snap}/dists/trixie/InRelease"])

    def test_seed_by_name_suffix_and_size_and_never_a_wifi_folder(self):
        other = b"another pinned file"
        third = b"a third"
        entries = [fetch._entry(SHA, ["https://x.invalid/Sources.xz"], "Sources.xz", "t:1"),
                   fetch._entry(hashlib.sha256(other).hexdigest(), ["https://x.invalid/a.deb"], "a.deb", "t:2",
                                size=len(other)),
                   fetch._entry(hashlib.sha256(third).hexdigest(), ["https://x.invalid/c.tgz"], "c.tgz", "t:3")]
        top = self.path("top")
        write(os.path.join(top, "index", "trixie", "main-source-Sources.xz"), DATA)   # by the name's suffix
        write(os.path.join(top, "x", "renamed.bin"), other)                            # by size
        write(os.path.join(top, "wifi", "c.tgz"), third)                               # never read
        write(os.path.join(top, "src", "Wifi-build", "c.tgz"), third)
        logs = []
        self.assertEqual(fetch.seed([top], entries, log=logs.append), 2)
        self.assertTrue(fetch.has(entries[0]["sha256"]) and fetch.has(entries[1]["sha256"]))
        self.assertFalse(fetch.has(entries[2]["sha256"]))
        self.assertEqual(fetch.seed([os.path.join(top, "wifi")], entries, log=logs.append), 0)
        self.assertIn("a Wi-Fi folder", logs[-1])
        self.assertEqual(fetch.seed([os.path.join(top, "wifi")], entries, log=logs.append, include_wifi=True), 1)


def make_tar(path, files, prefix="src-1/", mtime=0, links=()):
    """A .tar.gz of {name: (bytes, mode)} and (name, target) links under prefix, as an archiver might."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        d = tarfile.TarInfo(prefix.rstrip("/"))
        d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o775, mtime
        tf.addfile(d)
        for name, (data, mode) in files.items():
            info = tarfile.TarInfo(prefix + name)
            info.size, info.mode, info.mtime = len(data), mode, mtime
            tf.addfile(info, io.BytesIO(data))
        for name, target in links:
            info = tarfile.TarInfo(prefix + name)
            info.type, info.linkname, info.mode, info.mtime = tarfile.SYMTYPE, target, 0o777, mtime
            tf.addfile(info)
    return write(path, gzip.compress(buf.getvalue(), 9, mtime=mtime))


class SourceArchive(CacheCase):
    """get --tree: a source archive pinned by the git tree of its files, whatever archiver made it."""

    FILES = {"Makefile": (b"all:\n", 0o664), "tools/run.sh": (b"#!/bin/sh\n", 0o775), "a/b/c.txt": (b"c\n", 0o644)}
    LINKS = (("a/link", "b/c.txt"),)

    def git_tree(self):
        """The tree git itself gives these files (a throwaway repository; git's own variables cleared)."""
        repo = self.path("repo")
        for name, (data, mode) in self.FILES.items():
            os.chmod(write(os.path.join(repo, name), data), mode)
        for name, target in self.LINKS:
            os.symlink(target, os.path.join(repo, name))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        run = functools.partial(subprocess.run, cwd=repo, env=env, check=True, capture_output=True, text=True)
        run(["git", "init", "-q"])
        top = os.path.realpath(run(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
        self.assertEqual(top, os.path.realpath(repo))
        run(["git", "add", "-A"])
        return run(["git", "write-tree"]).stdout.strip()

    def test_the_tree_is_git_s_whatever_the_archiver(self):
        tree = self.git_tree()
        one = make_tar(self.path("one.tar.gz"), self.FILES, links=self.LINKS)
        other = make_tar(self.path("other.tar.gz"), self.FILES, prefix="Other-abc/", mtime=1791091503,
                         links=self.LINKS)
        self.assertNotEqual(fetch.sha256_file(one), fetch.sha256_file(other))
        self.assertEqual(fetch.git_tree_of_tar(one), tree)
        self.assertEqual(fetch.git_tree_of_tar(other), tree)
        self.assertEqual(fetch.tar_files(other, ["a/b/c.txt", "nope"]), {"a/b/c.txt": b"c\n"})
        changed = make_tar(self.path("x.tar.gz"), dict(self.FILES, Makefile=(b"all:\n", 0o775)), links=self.LINKS)
        self.assertNotEqual(fetch.git_tree_of_tar(changed), tree)

    def test_offline_from_the_cache_and_checked(self):
        tree = self.git_tree()
        src = make_tar(self.path("one.tar.gz"), self.FILES, links=self.LINKS)
        sha = fetch.store(src)
        out = self.path("o", "u.tar.gz")
        fetch.get_tree(out, ["https://example.invalid/u.tar.gz"], tree, sha)
        self.assertEqual(fetch.sha256_file(out), sha)
        with self.assertRaisesRegex(fetch.FetchError, "PP_OFFLINE"):
            fetch.get_tree(self.path("p", "u.tar.gz"), ["https://example.invalid/u.tar.gz"], tree, "0" * 64)
        with self.assertRaisesRegex(fetch.FetchError, "not the pinned"):
            fetch.get_tree(out, ["https://example.invalid/u.tar.gz"], "1" * 40, sha)

    def test_a_download_of_other_bytes_is_kept_only_for_its_tree(self):
        tree = self.git_tree()
        served = self.path("www")
        make_tar(os.path.join(served, "good.tar.gz"), self.FILES, prefix="Gh-1/", mtime=7, links=self.LINKS)
        make_tar(os.path.join(served, "bad.tar.gz"), {"Makefile": (b"other\n", 0o644)})
        quiet = type("Quiet", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *a: None})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(quiet, directory=served))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        os.environ["PP_OFFLINE"] = ""
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(fetch.FetchError, "not the pinned"):
                fetch.get_tree(self.path("o", "bad.tar.gz"), [base + "/bad.tar.gz"], tree, "0" * 64)
            self.assertEqual(os.listdir(os.path.join(self.dl, "sha256")), [])
            out = fetch.get_tree(self.path("o", "u.tar.gz"), [base + "/good.tar.gz"], tree, "0" * 64)
        self.assertTrue(fetch.has(fetch.sha256_file(out)))

    def test_the_u_boot_recipe_is_pinned_by_its_tree(self):
        u_boot = locks.read(ROOT, "chips/rk3326/chip.json")["u_boot"]
        src = u_boot["source"]
        self.assertEqual((src["tree"], src["file"]), ("05c9a316cc169fc2fac5affddfe9a078b8c32e7d",
                                                       "Clone-u-boot-dd9a5b9.tar.gz"))
        self.assertEqual(src["url"], f"https://github.com/lcdyk0517/Clone-u-boot/archive/{u_boot['commit']}.tar.gz")
        # Its build (packages/u-boot-rockchip-bsp, tools/pkg.py) takes it by that tree, checked every time.
        with open(os.path.join(ROOT, "tools", "pkg.py")) as fh:
            self.assertIn('fetch.get_tree(out, s["urls"], s["tree"], s["sha256"], s["strip"])', fh.read())
        with open(os.path.join(ROOT, "packages", "u-boot-rockchip-bsp", "package.json")) as fh:
            self.assertEqual(json.load(fh)["sources"], [{"from": "chips/rk3326/chip.json", "key": "u_boot.source"}])


class Entries(unittest.TestCase):
    """What the cache holds: every pinned upstream file of manifest/ (and the menu's third_party/pins.json)."""

    @classmethod
    def setUpClass(cls):
        with mock.patch.object(fetch, "menu_checkout", return_value=None):
            cls.entries = fetch.catalogue()
        cls.by_file = {}
        for e in cls.entries:
            cls.by_file.setdefault(e["file"], []).append(e)

    def test_each_entry(self):
        self.assertGreater(len(self.entries), 250)
        for e in self.entries:
            self.assertRegex(e["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(e["urls"] and all(u.startswith(("https://", "http://")) for u in e["urls"]), e)
            self.assertTrue(e["file"] and "/" not in e["file"], e)
            self.assertTrue(e["pinned_in"], e)
        self.assertEqual(len({e["sha256"] for e in self.entries}), len(self.entries), "one entry per SHA-256")

    def test_the_builders_sources_are_entries(self):
        linux = self.by_file["linux-7.2.tar.xz"][0]
        self.assertEqual((linux["name"], linux["version"], linux["license"]),
                         ("linux", "7.2", "GPL-2.0 WITH Linux-syscall-note (COPYING)"))
        self.assertEqual(linux["sha256"], "f9fef3d14c0df53819026f4be74459835c2a0b0dcbf5b5bbd9ea19f0829402b3")
        for name in ("v2026.01.tar.gz", "v2.12.0.tar.gz", "mesa-26.2.4.tar.xz", "SDL2-2.32.10.tar.gz",
                     "busybox_1.37.0.orig.tar.bz2", "dropbear_2025.89.orig.tar.bz2", "dosfstools-4.2.tar.gz",
                     "ffmpeg_4.3.9.orig.tar.xz", "InRelease", "Packages.xz", "Sources.xz"):
            self.assertIn(name, self.by_file)

    def test_shell_pins_match_the_manifests(self):
        """Every SHA-256 a builder script names beside a URL is an entry (so seed and check know it)."""
        known = {e["sha256"] for e in self.entries}
        for script in ("build_kernel.sh", "build_loader_h700.sh",
                       "build_mesa.sh", "build_ports.sh", "build_portlibs.sh"):
            with open(os.path.join(ROOT, "tools", script)) as fh:
                text = fh.read()
            for sha in re.findall(r"\b[0-9a-f]{64}\b", text):
                if sha.startswith("a72b4433"):  # the Debian base image's digest, a Docker image
                    continue
                self.assertIn(sha, known, f"{script}: {sha[:12]}")

    def test_the_sdk_debs_are_a_set_at_the_snapshot(self):
        with open(os.path.join(ROOT, "sdk", "glibc", "sets", "ports.json")) as fh:
            debs = json.load(fh)["debs"]
        got = fetch.entries_of(fetch.ROOT, "sdk/glibc/sets/ports.json")
        self.assertEqual(len(got), len(debs))
        self.assertEqual(got[0]["urls"], [f"https://snapshot.debian.org/archive/{debs[0]['archive']}/20261101T000000Z/"
                                          f"{debs[0]['pool']}"])


class NoBuilderDownloadsByItself(unittest.TestCase):
    """Every download goes through tools/fetch.py: no curl, wget or urllib anywhere else under tools/ (a Dockerfile's
    apt-get, inside an image build, is the SDK's)."""

    def test_no_curl_or_urlopen(self):
        bad = []
        for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, "tools")):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for n in filenames:
                path = os.path.join(dirpath, n)
                if n == "fetch.py" and dirpath.endswith("tools") or not n.endswith((".sh", ".py")):
                    continue
                with open(path, errors="replace") as fh:
                    for i, line in enumerate(fh, 1):
                        code = line.split("#", 1)[0] if n.endswith(".sh") else line
                        if re.search(r"\bcurl\s+-|\bwget\s|urllib\.request|urlopen|urlretrieve", code):
                            bad.append(f"{os.path.relpath(path, ROOT)}:{i}: {line.strip()}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
