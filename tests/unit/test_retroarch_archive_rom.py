#!/usr/bin/env python3
"""Host tests for RetroAchievements' N64 games in archives (packages/retroarch patch 0016, pp_archive_rom.h).

Run with: python3 -I tests/unit/test_retroarch_archive_rom.py

Builds pp_archive_rom.h from the patch into a small C harness with stand-ins for RetroArch's archive reader, which note
what is asked of them. Skipped without a C compiler.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "retroarch", "patches", "0016-cheevos-n64-game-in-an-archive.patch")
HEADER = "cheevos/pp_archive_rom.h"

# RetroArch's own headers, as far as the patch's needs them.
STANDINS = {
    "file/file_path.h": """#pragma once
#include <stdbool.h>
#include <stddef.h>
#define PATH_MAX_LENGTH 4096
bool path_is_compressed_file(const char *path);
size_t fill_pathname_join_delim(char *s, const char *dir, const char *path, const char delim, size_t len);
""",
    "lists/string_list.h": """#pragma once
#include <stddef.h>
struct string_list_elem { char *data; };
struct string_list { struct string_list_elem *elems; size_t size; };
void string_list_free(struct string_list *list);
""",
    "file/archive_file.h": """#pragma once
#include <stdint.h>
struct string_list *file_archive_get_file_list(const char *path, const char *valid_exts);
int file_archive_compressed_read(const char *path, void **buf, const char *optional_filename, int64_t *length);
""",
}

# argv: PATH MEMBER ROM. MEMBER "" for an archive without an N64 game, "-" for one that cannot be read; ROM "" for a game
# that cannot be read. Prints what was asked, then the game.
HARNESS = r"""
#include <stdio.h>
#include "pp_archive_rom.h"

static char **g_arg;

bool path_is_compressed_file(const char *path)
{
   const char *dot = strrchr(path, '.');
   return dot && (!strcmp(dot, ".zip") || !strcmp(dot, ".7z"));
}

size_t fill_pathname_join_delim(char *s, const char *dir, const char *path, const char delim, size_t len)
{
   return (size_t)snprintf(s, len, "%s%c%s", dir, delim, path);
}

struct string_list *file_archive_get_file_list(const char *path, const char *valid_exts)
{
   struct string_list *l = calloc(1, sizeof(*l));
   printf("list %s %s\n", path, valid_exts);
   if (!strcmp(g_arg[2], "-"))
   {
      free(l);
      return NULL;
   }
   l->elems = calloc(1, sizeof(*l->elems));
   l->size = g_arg[2][0] != 0;
   l->elems[0].data = g_arg[2];
   return l;
}

void string_list_free(struct string_list *list)
{
   printf("list freed\n");
   free(list->elems);
   free(list);
}

int file_archive_compressed_read(const char *path, void **buf, const char *optional_filename, int64_t *length)
{
   printf("read %s%s\n", path, optional_filename ? " to a file" : "");
   *length = (int64_t)strlen(g_arg[3]);
   if (!*length)
      return 0;
   *buf = malloc((size_t)*length);
   memcpy(*buf, g_arg[3], (size_t)*length);
   return 1;
}

int main(int argc, char **argv)
{
   size_t len = 0;
   char *rom;
   if (argc != 4)
      return 2;
   g_arg = argv;
   rom = pp_archive_n64_rom(argv[1], &len);
   if (rom)
      printf("game %.*s\n", (int)len, rom);
   free(rom);
   return 0;
}
"""


def lines_of(patch, name):
    """The new file name of a patch, from its added lines."""
    out, on = [], False
    with open(patch, encoding="latin-1") as fh:
        for line in fh:
            if line.startswith("+++ "):
                on = line.split()[1] == "b/" + name
            elif on and line.startswith("+"):
                out.append(line[1:])
            elif on and line.startswith("--- "):
                on = False
    return "".join(out)


class ArchiveRom(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            raise unittest.SkipTest("no C compiler")
        cls.dir = tempfile.mkdtemp(prefix="pp-archive-rom-")
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        files = dict(STANDINS)
        files["pp_archive_rom.h"] = lines_of(PATCH, HEADER)
        files["harness.c"] = HARNESS
        for name, text in files.items():
            path = os.path.join(cls.dir, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        cls.exe = os.path.join(cls.dir, "harness")
        subprocess.run([cc, "-Wall", "-Werror", "-fsanitize=undefined,address", "-I", cls.dir, "-o", cls.exe,
                        os.path.join(cls.dir, "harness.c")], check=True)

    def run_it(self, *args):
        return subprocess.run([self.exe, *args], check=True, capture_output=True, text=True).stdout.splitlines()

    def test_a_game_in_an_archive(self):
        for path in ("/g/F-Zero X.zip", "/g/F-Zero X.7z"):
            with self.subTest(path=path):
                self.assertEqual(self.run_it(path, "F-Zero X (USA).z64", "ROM"),
                                 ["list %s n64|v64|z64" % path, "read %s#F-Zero X (USA).z64" % path, "list freed", "game ROM"])

    def test_an_arcade_set_keeps_its_name(self):
        """No N64 game in it: nothing is read, and upstream identifies it by the archive's name."""
        self.assertEqual(self.run_it("/g/mslug.zip", "", "ROM"), ["list /g/mslug.zip n64|v64|z64", "list freed"])

    def test_no_archive(self):
        self.assertEqual(self.run_it("/g/F-Zero X.z64", "F-Zero X.z64", "ROM"), [])

    def test_what_cannot_be_read(self):
        self.assertEqual(self.run_it("/g/a.zip", "-", "ROM"), ["list /g/a.zip n64|v64|z64"])
        self.assertEqual(self.run_it("/g/a.zip", "a.z64", ""), ["list /g/a.zip n64|v64|z64", "read /g/a.zip#a.z64", "list freed"])


if __name__ == "__main__":
    unittest.main()
