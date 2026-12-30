#!/usr/bin/env python3
"""Checks of the repository itself: what is committed, where binaries came from, and that nothing private or
unlicensed got in.

Run with: python3 -I tests/unit/test_repo.py
          PP_REPO_VIEW=worktree python3 -I tests/unit/test_repo.py   (the tree as "git add -A" would stage it)

Needs git. The checks read git's index, so stage a change before running them; the source pins read HEAD. Every git
call clears git's own environment variables (git_env), so a throwaway repository's commit never lands elsewhere.
"""

import fnmatch
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
import fetch  # noqa: E402
GITHUB_LIMIT = 100 * 1000 * 1000
# Upstream source and binaries: their text is not checked here. The upstream files kept byte for byte: the U-Boot
# files the image builders read.
VENDORED = ("tools/uboot-lz4-host/u-boot/",)
IDENTITY = "xpank@" + "outlook.com"
# Other projects' patches and device trees, kept unchanged: they carry their
# authors' addresses (From: and Signed-off-by: lines), which stay. Only the address check is
# lifted for them; local paths and the other checks still apply.
AUTHORS_KEPT = (
    # Upstream commits kept as published, with their authors' addresses.
    "packages/dosfstools/patches/0002-check-files-in-a-chain-of-4-gib.patch",
    "packages/linux/patches/0005-regulator-core-use-system_freezable_wq-for-init-complete-work.patch",
    "chips/a133p/kernel/patches/",
    "chips/a133p/loader/patches/",
    "chips/h700/kernel/patches/",
    "chips/rk3326/kernel/patches/",
    "devices/rg-sp/dts/",
    "packages/u-boot-sunxi/patches/",
    "packages/tf-a/patches/",
    # Licence texts copied byte for byte from the pinned sources (tools/licences.py).
    "system/usr/share/doc/paperplane/LICENSES",
)


# "index" (the default): what is staged. "worktree": what "git add -A" would stage, read-only.
VIEW = os.environ.get("PP_REPO_VIEW", "index")
if VIEW not in ("index", "worktree"):
    sys.exit(f"PP_REPO_VIEW={VIEW}: index or worktree")


def git_env():
    """This process's environment without git's own variables (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE,
    GIT_OBJECT_DIRECTORY and the rest): git then finds its repository from the working folder alone."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(*args, cwd=ROOT, check=True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=check, text=True,
                          stdin=subprocess.DEVNULL, env=git_env())


def git_bytes(*args, cwd=ROOT, data=b""):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True, input=data,
                          env=git_env()).stdout


def scratch_repo(path, cwd):
    """git init of a throwaway repository, and a check that git, asked from inside it, names that
    folder's own .git and no other repository's, before a test writes anything to it."""
    git("init", "-q", "-b", "main", path, cwd=cwd)
    found = os.path.realpath(git("rev-parse", "--absolute-git-dir", cwd=path).stdout.strip())
    if found != os.path.join(os.path.realpath(path), ".git"):
        raise AssertionError(f"git in {path} uses {found}: not this throwaway repository")


def staged_entries(cwd):
    entries = {}
    for record in git("ls-files", "-s", "-z", cwd=cwd).stdout.split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            mode, blob, _stage = meta.split()
            entries[path] = (mode, blob)
    return entries


def worktree_entries(cwd):
    """({path: (mode, blob id)}, {path: bytes}) as "git add -A" would leave the index, without
    writing it: the staged entries, minus the files deleted from the working tree, with every file
    that differs from the index and every new file that is not ignored taken from the working tree
    (the second dict holds those files' bytes; a link's bytes are its target). Read-only: git
    diff-files and ls-files --others; blob ids are computed here, nothing is added to git. An entry marked
    skip-worktree (as a Mac checkout sets for paths that differ only in case) whose file is gone counts as deleted,
    although "git add -A" leaves such an entry: stage those with git rm --cached."""
    entries = staged_entries(cwd)
    fields = git("diff-files", "-z", "--name-status", cwd=cwd).stdout.split("\0")
    changed = [path for status, path in zip(fields[0::2], fields[1::2])]
    changed += [r[2:] for r in git("ls-files", "-v", "-z", cwd=cwd).stdout.split("\0") if r.startswith("S ")]
    changed += [p for p in git("ls-files", "-z", "--others", "--exclude-standard", cwd=cwd).stdout.split("\0") if p]
    contents = {}
    for path in changed:
        full = os.path.join(cwd, path)
        if not os.path.lexists(full):
            entries.pop(path, None)
            continue
        info = os.lstat(full)
        if os.path.islink(full):
            mode, data = "120000", os.fsencode(os.readlink(full))
        elif os.path.isfile(full):
            mode = "100755" if info.st_mode & 0o100 else "100644"
            with open(full, "rb") as fh:
                data = fh.read()
        else:
            raise AssertionError(f"{path}: not a file or a link (a repository inside this one?); stage it and use "
                                 f"the index view")
        entries[path] = (mode, hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest())
        contents[path] = data
    # The index's order: by the path's bytes.
    return {path: entries[path] for path in sorted(entries, key=os.fsencode)}, contents


_ROOT_WORKTREE = []


def view_of(cwd, view):
    """(entries, contents of the files taken from the working tree) for one repository and view.
    The repository's own worktree view is read once per run."""
    view = view or (VIEW if cwd == ROOT else "index")
    if view == "index":
        return staged_entries(cwd), {}
    if cwd != ROOT:
        return worktree_entries(cwd)
    if not _ROOT_WORKTREE:
        _ROOT_WORKTREE.append(worktree_entries(cwd))
    return _ROOT_WORKTREE[0]


def index_entries(cwd=ROOT, view=None):
    """{path: (mode, blob id)} for every path in the index: what the next commit will hold. A path
    whose deletion is staged is not there; a file changed but not staged is there as staged. With
    PP_REPO_VIEW=worktree (or view="worktree"): as "git add -A" would leave it (worktree_entries)."""
    return view_of(cwd, view)[0]


def tracked(cwd=ROOT, view=None):
    """Every path in the index, in git's order (the index, not HEAD)."""
    return list(index_entries(cwd, view))


def index_blobs(paths, cwd=ROOT, view=None):
    """{path: bytes} as the index holds them, for files and links (a link's bytes are its target);
    a submodule has no blob here. Read with one git cat-file, never from the working tree (in the
    worktree view: the files that differ from the index come from the working tree)."""
    entries, contents = view_of(cwd, view)
    wanted = [(p, entries[p][1]) for p in paths if entries[p][0] != "160000" and p not in contents]
    out = git_bytes("cat-file", "--batch", cwd=cwd, data="".join(f"{blob}\n" for _p, blob in wanted).encode())
    found, at = {}, 0
    for path, blob in wanted:
        end = out.index(b"\n", at)
        sha, kind, size = out[at:end].decode().split()
        if sha != blob or kind != "blob":
            raise AssertionError(f"{path}: git cat-file gave {sha} {kind}")
        found[path] = out[end + 1:end + 1 + int(size)]
        at = end + 1 + int(size) + 1
    return {p: contents[p] if p in contents else found[p] for p in paths if entries[p][0] != "160000"}


def index_sizes(paths):
    """{path: bytes} of the index's blobs, without reading them."""
    entries, contents = view_of(ROOT, None)
    wanted = [(p, entries[p][1]) for p in paths if entries[p][0] != "160000" and p not in contents]
    out = git_bytes("cat-file", "--batch-check", data="".join(f"{blob}\n" for _p, blob in wanted).encode())
    sizes = {path: int(line.split()[2]) for (path, _blob), line in zip(wanted, out.decode().splitlines())}
    return {p: len(contents[p]) if p in contents else sizes[p] for p in paths if entries[p][0] != "160000"}


def index_text(path):
    """One file's text as the index holds it."""
    return index_blobs([path])[path].decode("utf-8", "replace")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Prebuilt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = os.path.join(ROOT, "prebuilt")
        with open(os.path.join(cls.base, "PREBUILT.json")) as fh:
            cls.listing = json.load(fh)["files"]
        cls.on_disk, cls.links = {}, {}
        for base, _dirs, names in os.walk(cls.base):
            for name in names:
                path = os.path.join(base, name)
                rel = os.path.relpath(path, cls.base)
                if os.path.islink(path):
                    cls.links[rel] = os.readlink(path)
                elif rel not in ("PREBUILT.json", "README.md", "bootloader/LICENSE.rkbin", ".DS_Store") \
                        and name != ".DS_Store":
                    cls.on_disk[rel] = path

    def test_nothing_unlisted_and_nothing_missing(self):
        self.assertEqual(sorted(self.on_disk), sorted(self.listing))

    def test_hashes_and_sizes(self):
        for rel, entry in self.listing.items():
            self.assertEqual(sha256_file(self.on_disk[rel]), entry["sha256"], rel)
            self.assertEqual(os.path.getsize(self.on_disk[rel]), entry["bytes"], rel)

    def test_every_file_says_where_it_came_from(self):
        for rel, entry in self.listing.items():
            self.assertTrue(entry["origin"], rel)
            self.assertTrue(entry["public_origin"], rel)
            self.assertNotIn("Not yet compared", entry["public_origin"], rel)

    def test_links_point_at_listed_files(self):
        for rel, target in self.links.items():
            final = os.path.normpath(os.path.join(os.path.dirname(rel), target))
            self.assertIn(final, self.listing, rel)

    def test_no_two_names_differ_only_by_case(self):
        names = [name.lower() for name in list(self.listing) + list(self.links)]
        self.assertEqual(len(names), len(set(names)))

    def test_loader_is_only_what_the_builder_uses(self):
        """The loader range's pieces: the blobs with no source in prebuilt/bootloader/ (each one there is a piece), and
        the U-Boot slot, where the image builder puts the build of the variant a device's boot section (or a test kit)
        picks (tools/build_loader_rk3326.sh)."""
        pins = locks.read(ROOT, "chips/rk3326/chip.json")
        pieces = {os.path.relpath(p["path"], "prebuilt") for p in pins["loader"]["pieces"] if "path" in p}
        self.assertEqual(pieces, {rel for rel in self.listing if rel.startswith("bootloader/")})
        self.assertEqual([p for p in pins["loader"]["pieces"] if "path" not in p],
                         [{"u_boot_slot": True, "sector": 16384}])
        self.assertTrue(all("pins_file" in v for v in pins["u_boot"]["variants"].values()))

    def test_only_blobs_with_no_source_are_here(self):
        """prebuilt/ keeps only the rkbin loader blobs (idbloader, trust) and the FAT sectors that
        come with them. PaperPlane's programs and the Wi-Fi tools come from the build cache, U-Boot from
        tools/build_loader_rk3326.sh, Debian's
        BusyBox, the CA bundle and linux-firmware's files from the download cache."""
        self.assertEqual(sorted(self.listing), ["bootloader/idbloader.img", "bootloader/leftover-fat-sectors-2048-4566.bin",
                                                "bootloader/trust.img"])

    def test_u_boot_variants_are_listed_with_matching_hashes(self):
        variants = locks.read(ROOT, "chips/rk3326/chip.json")["u_boot"]["variants"]
        self.assertEqual(sorted(variants), ["T4", "T5"], "T4, every device's, and T5 for a test kit that names it")
        for name, entry in variants.items():
            self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$", name)
            # A build of tools/build_loader_rk3326.sh: its slot image and .config pinned in its pins file.
            pinned = locks.read(ROOT, entry["pins_file"])["outputs"][entry["loader"]]
            self.assertEqual(pinned[".config"]["sha256"], entry["config_sha256"], name)
            self.assertEqual(pinned["uboot.img"]["sha256"], entry["sha256"], name)
            self.assertFalse(entry["malloc_clear"], name)
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "rk3326", "loader")))


def local_account(text, user, host):
    """Where text gives away the account user of the machine host: its home folder (/Users, /home) or user@host. None
    when nowhere. The name alone is no sign: it can be any word."""
    name = re.escape(user)
    # Not the end of a longer path, such as /frontend/x/home/menu.
    places = [rf"(?<![\w.}})~-])/(?:Users|home)/{name}(?![\w-]|\.\w)"]
    machine = host.split(".")[0]
    if machine not in ("", "localhost"):
        places.append(rf"(?<![\w.+-]){name}@{re.escape(machine)}(?![\w-])")
    found = re.search("|".join(places), text, re.IGNORECASE)
    return found and found.group()


class Committed(unittest.TestCase):
    """What the next commit will hold: the index (git add first). Paths and contents come from the
    index, so a staged deletion is never opened and an unstaged edit is not checked."""

    @classmethod
    def setUpClass(cls):
        cls.paths = tracked()
        if not cls.paths:
            raise unittest.SkipTest("nothing staged or committed yet")

    def ours(self):
        return [p for p in self.paths if not p.startswith(VENDORED)]

    def test_nothing_over_githubs_limit(self):
        have = index_sizes(self.paths)
        self.assertEqual([p for p, n in have.items() if n >= GITHUB_LIMIT], [])

    def test_no_build_output_or_private_folders(self):
        for path in self.paths:
            self.assertFalse(path.startswith(("work/", "dist/", "overlay/")), path)
            self.assertNotIn("__pycache__", path)
            self.assertNotEqual(os.path.basename(path), ".DS_Store", path)
        self.assertNotIn("TODO.md", self.paths)
        self.assertFalse([p for p in self.paths if p == "private" or p.startswith("private/")])

    def test_no_finished_images_or_games(self):
        bad = ("*.img.xz", "*.7z*", "*.iso", "*.gba", "*.gbc", "*.sfc", "*.nes", "*.mp4", "*.chd", "*.cue")
        for path in self.ours():
            for pattern in bad:
                self.assertFalse(fnmatch.fnmatch(path.lower(), pattern), path)
            if path.endswith(".img"):
                self.assertTrue(path.startswith("prebuilt/bootloader/"), path)

    def test_no_local_paths_addresses_or_other_emails(self):
        home = "/" + "Users" + "/"
        lan = "192" + r"\.168\."
        # The local account and the checkout's parent folder, read from this machine (the account not on CI, where it
        # is generic).
        user = os.path.basename(os.path.expanduser("~"))
        owner = None if os.environ.get("CI") else user
        parent = os.path.relpath(os.path.dirname(ROOT), os.path.expanduser("~"))
        tilde = None if parent == "." else "~/" + parent  # a checkout in the home folder itself has none to find
        email = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
        blobs = index_blobs(self.ours())
        for path in self.ours():
            if path not in blobs:
                continue
            data = blobs[path]
            if b"\0" in data:
                continue
            text = data.decode("utf-8", "replace")
            self.assertNotIn(home, text, path)
            self.assertNotRegex(text, lan, path)
            if owner:
                self.assertIsNone(local_account(text, owner, socket.gethostname()), path)
            if tilde:
                self.assertNotIn(tilde, text, path)
            if path.startswith(AUTHORS_KEPT):
                continue
            for found in email.findall(text):
                # Sample addresses in test fixtures end in .invalid or .example.
                if found != IDENTITY and not found.endswith((".invalid", ".example")):
                    self.fail(f"{path}: address {found}")

    def test_doc_links_name_tracked_files(self):
        docs = [p for p in self.paths if p.endswith(".md") and (p.startswith("docs/") or "/" not in p)]
        blobs = index_blobs(docs)
        broken = []
        for path in docs:
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", blobs[path].decode("utf-8")):
                if "://" in target:
                    continue
                full = os.path.normpath(os.path.join(os.path.dirname(path), target))
                if full not in self.paths and not any(p.startswith(full + "/") for p in self.paths):
                    broken.append(f"{path}: {target}")
        self.assertEqual(broken, [])

    def test_no_private_doc_paths(self):
        # The private docs' folders; public text points at docs/ pages instead.
        private = re.compile(r"(?<![\w./-])docs/(design|devices|guides|testers|history)/")
        blobs = index_blobs(self.ours())
        found = [p for p, data in blobs.items() if b"\0" not in data and private.search(data.decode("utf-8", "replace"))]
        self.assertEqual(found, [])

    def test_required_files(self):
        for name in ("README.md", "LICENSE", "LICENSES/GPL-2.0-only.txt", "LICENSES/GPL-2.0-or-later.txt",
                     "THIRD_PARTY.md", "prebuilt/README.md", "CONTRIBUTING.md", "docs/README.md"):
            self.assertIn(name, self.paths)
        # LICENSE is the FSF's GPL-3.0 text (the project's own code); LICENSES/ holds the GPL-2.0 text for the kernel
        # and U-Boot parts. Both byte for byte as the FSF publishes them.
        texts = index_blobs(["LICENSE", "LICENSES/GPL-2.0-only.txt", "LICENSES/GPL-2.0-or-later.txt"])
        self.assertEqual(hashlib.sha256(texts["LICENSE"]).hexdigest(),
                         "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986")
        for name in ("LICENSES/GPL-2.0-only.txt", "LICENSES/GPL-2.0-or-later.txt"):
            self.assertEqual(hashlib.sha256(texts[name]).hexdigest(),
                             "8177f97513213526df2cf6184d8ff986c675afb514d4e68a404010521b880643", name)

    def test_ignore_rules(self):
        for name in ("work/x", "dist/x.img", "tools/__pycache__/x.pyc", ".DS_Store"):
            self.assertEqual(git("check-ignore", "-q", "--no-index", name, check=False).returncode, 0, name)
        self.assertEqual(git("check-ignore", "-q", "--no-index", "tools/dist/x", check=False).returncode, 1)


class LocalAccount(unittest.TestCase):
    """What gives away a local account, and what only looks like one."""

    def test_a_home_folder_or_a_login_here_is_found(self):
        for user in ("macs", "test", "menu", "root", "a.b+c"):
            for top in ("Users", "home"):
                home = f"/{top}/{user}"
                for text in (home, f"see {home}.", f'"{home}/src"', f"file://{home}/x"):
                    self.assertTrue(local_account(text, user, "mac.local"), text)
            for text in (f"{user}@mac", f"({user}@mac.local)", f"scp {user}@MAC:x"):
                self.assertTrue(local_account(text, user, "mac.local"), text)

    def test_the_name_as_a_word_or_in_a_repository_path_is_not(self):
        home = "/home"  # apart from the names, so that this file holds nobody's home folder
        for user, text in (("macs", "CONFIG_MACSEC; hashes, digests, and MACs"), ("macs", f"{home}/macs2"),
                           ("macs", f"{home}/macs.old/x"), ("a.c", f"{home}/abc"),
                           ("menu", f"/frontend/h700test{home}/menu"), ("menu", "/frontend/{NAME}" + f"{home}/menu"),
                           ("root", "root@127.0.0.1"), ("root", "root@macro"), ("test", "test@host"),
                           ("test", "a-test@mac")):
            self.assertIsNone(local_account(text, user, "mac.local"), text)

    def test_a_machine_named_localhost_gives_nobody_away(self):
        self.assertIsNone(local_account("root@localhost", "root", "localhost"))


class SourcePins(unittest.TestCase):
    """The upstream trees are not in the repository, and no two paths differ only by case (so any checkout, a Mac's
    too, holds every file)."""

    def test_no_upstream_trees_and_no_case_collisions(self):
        paths = tracked()
        self.assertFalse([p for p in paths if p.startswith(("kernel/", "u-boot/"))])
        groups = {}
        for path in paths:
            groups.setdefault(path.lower(), []).append(path)
        self.assertEqual([names for names in groups.values() if len(names) > 1], [])

    def test_no_upstream_history(self):
        count = int(git("rev-list", "--count", "HEAD").stdout)
        self.assertLess(count, 1000)


class MakeImage(unittest.TestCase):
    """tools/make_image.sh: what it refuses before it builds anything. The builds themselves
    are the image builder's and the frontend's, with their own tests."""

    SCRIPT = os.path.join(ROOT, "tools", "make_image.sh")

    def run_script(self, *args, **env):
        # No frontend checkout unless the test names one.
        clean = {k: v for k, v in os.environ.items() if k != "PAPERPLANE_MENU"}
        return subprocess.run(["sh", self.SCRIPT, *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, cwd=ROOT, env=dict(clean, **env))

    def test_it_parses_and_is_executable(self):
        subprocess.run(["sh", "-n", self.SCRIPT], check=True)
        self.assertTrue(os.access(self.SCRIPT, os.X_OK))

    def test_usage_for_anything_it_does_not_know(self):
        for args in (("bogus",), ("diag", "--logo", "maybe"), ("paperplane", "--rebuild", "some"),
                     ("diag", "--out"), ("diag", "--frontend-dir", "x")):
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("tools/make_image.sh [--device NAME] KIND", result.stdout, args)

    def test_no_arguments_and_no_terminal_asks_nothing(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Select", result.stdout)

    def test_diag_has_nothing_to_rebuild(self):
        for mode in ("quick", "full"):
            result = self.run_script("diag", "--rebuild", mode)
            self.assertEqual(result.returncode, 1, mode)
            self.assertIn("diag has no frontend to rebuild", result.stderr)

    def test_a_frontend_needs_its_checkout_and_its_entry_point(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_script("paperplane", PAPERPLANE_MENU=tmp)
            self.assertEqual(result.returncode, 1)
            self.assertRegex(result.stderr, r"Stopped: no \S+/frontend\.sh in ")

    def test_a_frontend_that_fails_to_build_stops_it_before_any_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = os.path.join(tmp, "scripts", "frontend.sh")
            os.makedirs(os.path.dirname(entry))
            with open(entry, "w") as fh:
                fh.write("#!/bin/sh\necho \"asked: $*\"\nexit 3\n")
            out = os.path.join(tmp, "out")
            result = self.run_script("paperplane", "--rebuild", "none", "--out", out, PAPERPLANE_MENU=tmp)
            self.assertEqual(result.returncode, 1)
            self.assertIn("asked: build none", result.stdout)
            self.assertIn("the paperplane frontend did not build", result.stderr)
            self.assertEqual(os.listdir(out), [])

    @staticmethod
    def stub_frontend(top, verify_exit):
        """A frontend checkout at top whose build packs top/out/frontend-x and whose verify prints a line and exits
        with verify_exit."""
        entry = os.path.join(top, "scripts", "frontend.sh")
        os.makedirs(os.path.dirname(entry))
        folder = os.path.join(top, "out", "frontend-x")
        with open(entry, "w") as fh:
            fh.write("#!/bin/sh\n"
                     "case $1 in\n"
                     f"build) mkdir -p '{folder}' && echo '{{}}' > '{folder}/frontend.json' && "
                     f"echo FRONTEND_DIR='{folder}' ;;\n"
                     f"verify) echo \"verify $2: out/device-h700/pp-media is stale\" >&2; exit {verify_exit} ;;\n"
                     "*) exit 3 ;;\n"
                     "esac\n")
        return folder

    def test_a_frontend_that_is_not_current_stops_it_before_any_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = self.stub_frontend(tmp, 1)
            out = os.path.join(tmp, "images")
            result = self.run_script("paperplane", "--rebuild", "none", "--out", out, PAPERPLANE_MENU=tmp)
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"verify {folder}: out/device-h700/pp-media is stale", result.stderr)
            self.assertIn("Stopped: the paperplane frontend is not current", result.stderr)
            self.assertEqual(os.listdir(out), [])

    def test_a_frontend_folder_inside_a_checkout_is_verified_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            top = os.path.join(tmp, "menu")
            folder = self.stub_frontend(top, 1)
            os.makedirs(folder)
            with open(os.path.join(folder, "frontend.json"), "w") as fh:
                fh.write("{}\n")
            git("init", "-q", top, cwd=tmp)
            out = os.path.join(tmp, "images")
            result = self.run_script("paperplane", "--frontend", folder, "--out", out)
            self.assertEqual(result.returncode, 1)
            # tools/build_image.py runs the checkout's verify and refuses with its lines.
            self.assertIn(f"verify {folder}: out/device-h700/pp-media is stale", result.stderr)
            self.assertIn(f"Build refused: the frontend in {folder} is not current", result.stderr)
            self.assertIn("Stopped: the image builder refused", result.stderr)
            self.assertEqual(os.listdir(out), [])

    def test_device_is_a10mini_v4_r36s_rg_sp_or_rg34xx(self):
        for args in (("--device", "bogus", "diag"), ("diag", "--device", "bogus"), ("--device", "rg-sp"),
                     ("--device", "rg34xx"), ("--device",), ("--device", "a10mini-v4", "bogus")):
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("tools/make_image.sh [--device NAME] KIND", result.stdout, args)

    def test_every_build_is_build_image_with_the_device(self):
        # Through the one entry point, never an old wrapper; a10mini-v4 when no --device is given.
        with open(self.SCRIPT) as fh:
            code = [line.strip() for line in fh.read().splitlines() if not line.lstrip().startswith("#")]
        calls = [line for line in code if "tools/build" in line]
        self.assertEqual(calls, ['if ! python3 -I tools/build_image.py --device "$DEVICE" "$@" >"$log" 2>&1; then'])
        self.assertIn('[ -n "$DEVICE" ] || DEVICE=a10mini-v4', code)

    def test_candidate_goes_without_a_test_kit(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_script("--device", "rg35xx-plus", "diag", "--candidate", "--test", tmp,
                                     "--out", os.path.join(tmp, "out"))
            self.assertEqual(result.returncode, 1)
            self.assertIn("--candidate goes without --test", result.stderr)
            self.assertFalse(os.path.exists(os.path.join(tmp, "out")))
        with open(self.SCRIPT) as fh:
            self.assertIn('[ "$CANDIDATE" = 0 ] || set -- "$@" --candidate', fh.read())

    def test_a_test_kit_must_have_its_kit_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_script("diag", "--test", tmp, "--out", os.path.join(tmp, "out"))
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"no kit.json in {tmp}", result.stderr)
            self.assertFalse(os.path.exists(os.path.join(tmp, "out")))
        with open(self.SCRIPT) as fh:
            self.assertIn('[ -z "$KIT" ] || set -- "$@" --test "$KIT"', fh.read())

    def test_every_device_takes_the_same_options(self):
        # One CLI for every device; a frontend folder already built, or the menu built here for the
        # device's chip; diag has none.
        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "frontend")
            os.makedirs(empty)
            out = os.path.join(tmp, "out")
            for device in ("a10mini-v4", "r36s", "r36s-universal", "r36h-promax", "r36plus", "rg-sp", "rg34xx",
                           "rg40xxh", "rg35xx-plus", "rg35xx-sp", "rg40xxv", "rgcubexx", "rg35xx-h", "rg35xx-pro",
                           "rg34xx-sp", "rg28xx"):
                for args, message in (
                        (("diag", "--frontend", empty), "--frontend: diag has no frontend"),
                        (("diag", "--rebuild", "quick"), "--rebuild: diag has no frontend to rebuild"),
                        (("paperplane", "--frontend", empty, "--rebuild", "quick"),
                         "--rebuild: --frontend takes a folder already built"),
                        (("paperplane", "--frontend", empty, "--out", out), "no frontend.json in"),
                ):
                    for where in ("first", "among the options"):
                        full = ("--device", device) + args if where == "first" else args[:1] + ("--device", device) + args[1:]
                        result = self.run_script(*full)
                        self.assertEqual(result.returncode, 1, full)
                        self.assertIn(f"Stopped: {message}", result.stderr, full)
            self.assertFalse(os.path.exists(out))

    def test_it_never_names_a_disk_tool(self):
        with open(self.SCRIPT) as fh:
            code = "\n".join(line for line in fh.read().splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"\b(dd|diskutil|mkfs\S*|mount|sudo)\b|/dev/(r?disk|sd|mmc)")


# A device overlay (devices/<name>/overlay/) never holds a path that system/ also has, so every device runs system/'s
# shared scripts and a device's differences are facts, capabilities and hooks. An exception would be named here with
# the change that removes it; the list must be exact both ways (a second shadowing path fails, and so does an
# exception whose overlay file is gone). It is empty. The RG SP's builder refuses such a path in the device's own
# overlay folder too (image/root.py check_own_overlay).
OVERLAY_SHADOWS_ALLOWED = {}


def overlay_shadows(paths) -> list:
    """The paths under devices/<name>/overlay/ whose path below the overlay is also a path under system/, sorted."""
    have = set(paths)
    found = []
    for path in paths:
        parts = path.split("/")
        if len(parts) > 3 and parts[0] == "devices" and parts[2] == "overlay":
            if "system/" + "/".join(parts[3:]) in have:
                found.append(path)
    return sorted(found)


class DeviceOverlays(unittest.TestCase):
    """No device overlay path shadows a path of system/ (the index: what the next commit holds), except the
    named exceptions, exactly."""

    def test_no_overlay_path_shadows_system(self):
        paths = tracked()
        if not paths:
            self.skipTest("nothing staged or committed yet")
        self.assertEqual(overlay_shadows(paths), sorted(OVERLAY_SHADOWS_ALLOWED),
                         "a devices/<name>/overlay/ path that system/ also has (or a named exception that no longer "
                         "shadows: delete its line in OVERLAY_SHADOWS_ALLOWED)")

    def test_the_rule_itself(self):
        paths = ["system/init", "system/lib/paperplane/common.sh", "system/lib/paperplane/ppwifi",
                 "devices/rg-sp/overlay/lib/paperplane/ppwifi", "devices/rg-sp/overlay/etc/data.txt",
                 "devices/rg-sp/overlay.txt", "devices/x/overlay/init", "devices/x/other/lib/paperplane/common.sh"]
        self.assertEqual(overlay_shadows(paths), ["devices/rg-sp/overlay/lib/paperplane/ppwifi", "devices/x/overlay/init"])
        self.assertEqual(overlay_shadows([p for p in paths if p != "system/lib/paperplane/ppwifi"]),
                         ["devices/x/overlay/init"])
        self.assertEqual(overlay_shadows(["devices/a/overlay/lib/x", "system/lib/x/y"]), [])


class TagFreeVersion(unittest.TestCase):
    """The menu's version in every build path of tools/ is its commit as the menu's own build takes it (its
    scripts/build_menu.sh): git describe --always --dirty --exclude='*' --abbrev=12. A plain git describe names the
    newest tag, so a tag would change the programs' bytes and a fresh clone's image would differ from the normal
    build's."""

    DESCRIBE = re.compile(r"""describe["',\s]+--always""")

    def test_every_describe_in_tools_is_tag_free(self):
        found = []
        tools = os.path.join(ROOT, "tools")
        for name in sorted(os.listdir(tools)):
            if not name.endswith((".sh", ".py")) or not os.path.isfile(os.path.join(tools, name)):
                continue
            with open(os.path.join(tools, name), encoding="utf-8") as fh:
                for n, line in enumerate(fh, 1):
                    if self.DESCRIBE.search(line) and not line.lstrip().startswith("#"):
                        found.append((f"tools/{name}:{n}", line))
        self.assertIn("tools/clean_build.sh", {where.split(":")[0] for where, _ in found})
        for where, line in found:
            with self.subTest(where=where):
                self.assertRegex(line, r"""--exclude=['"]?\*""")
                self.assertIn("--abbrev=12", line)


class IndexNotHead(unittest.TestCase):
    """tracked() and index_blobs() on a tiny repository: they follow the index, not HEAD or the files."""

    def scenario(self, tmp):
        scratch_repo(tmp, tmp)
        write_files(tmp, {"kept.txt": "one\n", "gone.txt": "two\n"})
        git("add", "-A", cwd=tmp)
        commit_x(tmp)
        git("rm", "-q", "gone.txt", cwd=tmp)
        write_files(tmp, {"new.txt": "three\n"})
        git("add", "new.txt", cwd=tmp)
        write_files(tmp, {"kept.txt": "edited, not staged\n"})
        return tracked(tmp), index_blobs(["kept.txt", "new.txt"], tmp)

    def test_staged_new_staged_deletion_and_unstaged_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.scenario(tmp), (["kept.txt", "new.txt"], {"kept.txt": b"one\n", "new.txt": b"three\n"}))


def write_files(folder, files):
    for name, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(folder, name)), exist_ok=True)
        with open(os.path.join(folder, name), "w") as fh:
            fh.write(text)


def commit_x(repo):
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "x", cwd=repo)


class WorktreeView(unittest.TestCase):
    """PP_REPO_VIEW=worktree on a tiny repository: exactly what "git add -A" then stages, and nothing written."""

    def test_it_is_what_git_add_all_would_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch_repo(tmp, tmp)
            write_files(tmp, {".gitignore": "*.log\nbuilt/\n", "kept.txt": "one\n", "gone.txt": "two\n",
                              "edit.txt": "three\n", "run.sh": "#!/bin/sh\n", "d/deep.txt": "four\n"})
            os.symlink("kept.txt", os.path.join(tmp, "link"))
            git("add", "-A", cwd=tmp)
            commit_x(tmp)
            # Not staged: a deletion, an edit, a mode change, a retargeted link, new files and a new link,
            # ignored files. Staged: one new file, and one new file that is then deleted again.
            os.remove(os.path.join(tmp, "gone.txt"))
            write_files(tmp, {"edit.txt": "three, edited\n", "new.txt": "five\n", "d/more/new.txt": "six\n",
                              "notes.log": "ignored\n", "built/out.bin": "ignored\n",
                              "staged.txt": "seven\n", "staged-gone.txt": "eight\n"})
            os.chmod(os.path.join(tmp, "run.sh"), 0o755)
            os.remove(os.path.join(tmp, "link"))
            os.symlink("edit.txt", os.path.join(tmp, "link"))
            os.symlink("d/deep.txt", os.path.join(tmp, "link2"))
            git("add", "staged.txt", "staged-gone.txt", cwd=tmp)
            os.remove(os.path.join(tmp, "staged-gone.txt"))

            def index_file():
                with open(os.path.join(tmp, ".git", "index"), "rb") as fh:
                    return fh.read()

            before, objects = index_file(), sorted(os.listdir(os.path.join(tmp, ".git", "objects")))
            entries = index_entries(tmp, view="worktree")
            blobs = index_blobs(list(entries), tmp, view="worktree")
            self.assertEqual(index_file(), before, "the worktree view wrote the index")
            self.assertEqual(sorted(os.listdir(os.path.join(tmp, ".git", "objects"))), objects)
            self.assertEqual(index_entries(tmp)["edit.txt"], staged_entries(tmp)["edit.txt"])  # the default: the index

            git("add", "-A", cwd=tmp)
            staged = index_entries(tmp, view="index")
            self.assertEqual(list(entries), list(staged))
            self.assertEqual(entries, staged)
            self.assertEqual(blobs, index_blobs(list(staged), tmp, view="index"))
            self.assertEqual(list(staged), [".gitignore", "d/deep.txt", "d/more/new.txt", "edit.txt", "kept.txt", "link",
                                            "link2", "new.txt", "run.sh", "staged.txt"])
            self.assertEqual((staged["run.sh"][0], staged["link"][0], blobs["link"], blobs["link2"]),
                             ("100755", "120000", b"edit.txt", b"d/deep.txt"))


class GitEnvironment(unittest.TestCase):
    """Git's variables set from outside (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, GIT_OBJECT_DIRECTORY, as a
    wrapper may set them) do not reach any git call here: a throwaway repository's commit stays in
    it, and the repository's own checks still read this repository. The decoy stands in for the real one."""

    def test_a_throwaway_commit_cannot_land_in_the_repository_git_was_pointed_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            decoy, other = os.path.join(tmp, "decoy"), os.path.join(tmp, "other")
            os.makedirs(decoy)
            os.makedirs(other)
            scratch_repo(decoy, decoy)
            write_files(decoy, {"real.txt": "the real repository's file\n"})
            git("add", "-A", cwd=decoy)
            commit_x(decoy)

            def state():
                found = [git("rev-parse", "HEAD", cwd=decoy).stdout, git("for-each-ref", cwd=decoy).stdout,
                         git("ls-files", "-s", cwd=decoy).stdout, git("status", "--porcelain", cwd=decoy).stdout]
                for name in ("logs/HEAD", "logs/refs/heads/main"):
                    with open(os.path.join(decoy, ".git", name), "rb") as fh:
                        found.append(fh.read())
                return found

            before = state()
            hostile = {"GIT_DIR": os.path.join(decoy, ".git"), "GIT_WORK_TREE": decoy,
                       "GIT_INDEX_FILE": os.path.join(tmp, "scratch-index"),
                       "GIT_OBJECT_DIRECTORY": os.path.join(tmp, "scratch-objects"),
                       "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.path.join(decoy, ".git", "objects")}
            os.makedirs(hostile["GIT_OBJECT_DIRECTORY"])
            saved = {name: os.environ.get(name) for name in hostile}
            os.environ.update(hostile)
            try:
                self.assertEqual(IndexNotHead().scenario(other),
                                 (["kept.txt", "new.txt"], {"kept.txt": b"one\n", "new.txt": b"three\n"}))
                self.assertEqual(git("rev-parse", "--show-toplevel").stdout.strip(), os.path.realpath(ROOT))
                here = staged_entries(ROOT)
                self.assertNotIn("real.txt", here)
                if here:
                    self.assertIn("README.md", here)
            finally:
                for name, value in saved.items():
                    if value is None:
                        del os.environ[name]
                    else:
                        os.environ[name] = value
            self.assertEqual(state(), before, "the decoy repository changed")
            self.assertEqual(os.listdir(hostile["GIT_OBJECT_DIRECTORY"]), [])
            self.assertFalse(os.path.exists(hostile["GIT_INDEX_FILE"]))
            self.assertEqual(git("log", "--format=%s", cwd=other).stdout, "x\n")

    def test_no_git_call_here_keeps_the_callers_environment(self):
        with open(os.path.abspath(__file__)) as fh:
            code = fh.read()
        calls = re.findall(r"subprocess\.run\(\[\"git\".*?\)\n", code, re.S)
        self.assertGreaterEqual(len(calls), 2)  # git() and git_bytes()
        for call in calls:
            self.assertRegex(call, r"env=", call)


if __name__ == "__main__":
    unittest.main()
