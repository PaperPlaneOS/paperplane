#!/usr/bin/env python3
"""Host tests for RetroArch's writing of in-game saves (packages/retroarch patch 0017, pp_save_write in save.c).

Run with: python3 -I tests/unit/test_retroarch_save_whole.py

Takes the functions from the patch into a small C program and lets the power go before each of its calls: what was written
and not synced is lost then, as on a card. Skipped without a C compiler, or not on Linux.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "retroarch", "patches", "0017-save-file-whole-at-any-moment.patch")

# argv: PATH, the byte it is filled with, its size, the call before which the power goes (0: none), the call that fails
# (0: none), how: "whole" a plain save, "zip" a compressed one, "short" one of those whose last write fails without a
# word, or a number: a full card, on which a file can have at most that many bytes and no second one fits.
HARNESS = r"""
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#define PATH_MAX_LENGTH 4096
#define STRLEN_CONST(x) ((sizeof((x))-1))
static size_t test_cpy(char *d, const char *s, size_t n) { snprintf(d, n, "%s", s); return strlen(s); }
static size_t test_cat(char *d, const char *s, size_t n) { size_t l = strlen(d); return l + test_cpy(d + l, s, n - l); }
#define strlcpy test_cpy
#define strlcat test_cat

static int calls, cut, fail;
static long room = -1;
static int beside = -1; /* the open ".tmp" */
static bool lost;
static char dirty[4096];
#define RARCH_ERR(...) fprintf(stderr, __VA_ARGS__)
/* 1: this call fails, as on a full card */
static int step(void)
{
   if (++calls == cut)
   {
      if (*dirty && truncate(dirty, 0) != 0 && errno != ENOENT)
         _exit(9);
      _exit(77);
   }
   errno = ENOSPC;
   return calls == fail;
}
static int t_open(const char *p, int f, int m)
{
   if (step())
      return -1;
   if (f & O_CREAT)
      snprintf(dirty, sizeof(dirty), "%s", p);
   m = open(p, f, m);
   if (!strcmp(p + strlen(p) - 4, ".tmp"))
      beside = m;
   return m;
}
static int t_close(int fd) { if (fd == beside) beside = -1; return close(fd); }
static ssize_t t_pwrite(int fd, const void *b, size_t n, off_t at)
{
   n = n > 5000 ? 5000 : n;
   if (step() || (room >= 0 && (fd == beside || at >= room)))
      return -1;
   return pwrite(fd, b, room >= 0 && at + (off_t)n > room ? (size_t)(room - at) : n, at);
}
static int t_ftruncate(int fd, off_t n) { return step() ? -1 : ftruncate(fd, n); }
static int t_fsync(int fd) { if (step()) return -1; *dirty = 0; return fsync(fd); }
static int t_rename(const char *a, const char *b) { return step() ? -1 : rename(a, b); }
#define open(...) T_OPEN(__VA_ARGS__, 0)
#define T_OPEN(p, f, m, ...) t_open(p, f, m)
#define close t_close
#define pwrite t_pwrite
#define ftruncate t_ftruncate
#define fsync t_fsync
#define rename t_rename
#define HAVE_ZLIB
/* A compressed file here: a Z and the bytes. */
static bool rzipstream_write_file(const char *path, const void *data, int64_t len)
{
   int fd  = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0666);
   bool ok = fd >= 0 && pwrite(fd, "Z", 1, 0) == 1;
   off_t at;
   for (at = 1; ok && at <= len && !(lost && at > 1);)
   {
      ssize_t n = pwrite(fd, (const char*)data + at - 1, (size_t)(len - at + 1), at);
      ok        = n > 0;
      at       += n;
   }
   if (fd >= 0)
      close(fd);
   return ok;
}
static bool read_file(const char *path, void **buf, int64_t *len, off_t at)
{
   struct stat st;
   int fd = (open)(path, O_RDONLY);
   if (fd < 0 || fstat(fd, &st) != 0 || !(*buf = malloc((size_t)st.st_size + 1)))
      return false;
   *len   = pread(fd, *buf, (size_t)st.st_size, at);
   (close)(fd);
   return true;
}
static bool rzipstream_read_file(const char *path, void **buf, int64_t *len) { return read_file(path, buf, len, 1); }
static int64_t filestream_read_file(const char *path, void **buf, int64_t *len) { return read_file(path, buf, len, 0); }
@FUNCTIONS@
int main(int argc, char **argv)
{
   size_t n  = (size_t)atoi(argv[3]);
   char *b   = malloc(n + 1);
   cut       = atoi(argv[4]);
   fail      = atoi(argv[5]);
   memset(b, *argv[2], n);
   lost      = !strcmp(argv[6], "short");
   if (*argv[6] >= '0' && *argv[6] <= '9')
      room   = atol(argv[6]);
   n         = (size_t)pp_save_write(argv[1], b, n, !strcmp(argv[6], "zip") || lost);
   printf("%d %d\n", (int)n, calls);
   free(b);
   return argc != 7;
}
"""


FUNCTIONS = ("pp_save_put", "pp_save_sync", "pp_save_same", "pp_save_zip", "pp_save_whole", "pp_save_over", "pp_save_write")
OLD, NEW = b"o" * 8192, b"n" * 32768


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("cc"), "needs Linux and a C compiler")
class SaveWhole(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-save-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        with open(PATCH) as fh:
            added = "\n".join(line[1:] for line in fh.read().splitlines() if line.startswith("+"))
        found = [re.search(r"^static (?:bool|void) %s\(.*?^}" % name, added, re.M | re.S).group(0) for name in FUNCTIONS]
        source, cls.bin = os.path.join(cls.tmp, "save.c"), os.path.join(cls.tmp, "save")
        with open(source, "w") as fh:
            fh.write(HARNESS.replace("@FUNCTIONS@", "\n".join(found)))
        subprocess.run(["cc", "-std=gnu11", "-O1", "-Wall", "-Wextra", "-Werror", "-D_GNU_SOURCE", "-o", cls.bin, source],
                       check=True)

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=self.tmp)
        self.path = os.path.join(self.dir, "Game (USA).srm")

    def old(self):
        with open(self.path, "wb") as fh:
            fh.write(OLD)

    def go(self, cut=0, fail=0, size=len(NEW), how="whole"):
        """(saved, the calls it took), or None when the power went."""
        p = subprocess.run([self.bin, self.path, "n", str(size), str(cut), str(fail), str(how)],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=20)
        self.assertIn(p.returncode, (0, 77))
        if p.returncode:
            return None
        saved, calls = p.stdout.split()
        return saved == "1", int(calls)

    def read(self):
        with open(self.path, "rb") as fh:
            return fh.read()

    def alone(self):
        self.assertEqual(os.listdir(self.dir), ["Game (USA).srm"])

    def test_written(self):
        """A first save, then a longer and a shorter one; nothing else is left in the folder."""
        for size in (32768, 65536, 512):
            self.assertTrue(self.go(size=size)[0])
            self.assertEqual(self.read(), b"n" * size)
            self.alone()

    def test_the_same_again(self):
        """A save that is there already is not written again."""
        self.go()
        self.assertEqual(self.go(), (True, 0))
        self.assertEqual(self.read(), NEW)

    def test_the_power_goes(self):
        """Before each call: the save there is the old one or the new one, whole."""
        self.old()
        calls, seen = self.go()[1], set()
        self.assertGreater(calls, 8)
        for cut in range(1, calls + 1):
            self.old()
            self.assertIsNone(self.go(cut=cut))
            self.assertIn(self.read(), (OLD, NEW), cut)
            seen.add(self.read())
        self.assertEqual(seen, {OLD, NEW})

    def test_a_call_that_fails(self):
        """The new save is there all the same, and nothing beside it."""
        self.old()
        for fail in range(1, self.go()[1] + 1):
            self.old()
            self.assertTrue(self.go(fail=fail)[0], fail)
            self.assertEqual(self.read(), NEW)
            self.alone()

    def test_a_full_card(self):
        """Over the old one, in its place: the same size, and a shorter one. No moment without a save: power that goes
        meanwhile leaves one of the old one's length."""
        for size in (8192, 512):
            self.old()
            self.assertTrue(self.go(size=size, how=8192)[0])
            self.assertEqual(self.read(), b"n" * size)
            self.alone()
        self.old()
        for cut in range(1, self.go(size=8192, how=8192)[1] + 1):
            self.old()
            self.assertIsNone(self.go(cut=cut, size=8192, how=8192))
            self.assertEqual(len(self.read()), 8192, cut)

    def test_a_longer_one_on_a_full_card(self):
        """No room for what it has more: the old one stays, whole. With room for that: the new one."""
        for room, size in ((8192, 32768), (10000, 32768), (20000, 20000)):
            self.old()
            saved = self.go(size=size, how=room)[0]
            self.assertEqual((saved, self.read()), (True, b"n" * size) if room == size else (False, OLD))
            self.alone()

    def test_the_first_one_on_a_full_card(self):
        """No half save, which the game would begin with."""
        for room in (0, 6000):
            self.assertFalse(self.go(how=room)[0])
            self.assertEqual(os.listdir(self.dir), [])

    def test_compressed(self):
        self.old()
        saved, calls = self.go(how="zip")
        self.assertEqual((saved, self.read()), (True, b"Z" + NEW))
        for cut in range(1, calls + 1):
            self.old()
            self.assertIsNone(self.go(cut=cut, how="zip"))
            self.assertIn(self.read(), (OLD, b"Z" + NEW), cut)
        for fail in range(1, calls + 1):
            self.old()
            self.assertTrue(self.go(fail=fail, how="zip")[0], fail)
            self.assertEqual(self.read(), b"Z" + NEW)
            self.alone()

    def test_a_compressed_one_cut_short(self):
        """Its last write failed and nothing said so: it does not count as saved."""
        self.old()
        self.assertFalse(self.go(how="short")[0])
        self.alone()


if __name__ == "__main__":
    unittest.main()
