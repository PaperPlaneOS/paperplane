#!/usr/bin/env python3
"""Host tests for a quit before the start's state is loaded (packages/retroarch patch 0017, tasks/task_save.c).

Run with: python3 -I tests/unit/test_retroarch_early_quit.py

Builds pp_switcher_quit and pp_resume_quit, as patch 0008 has them and with this patch's changes, into a small C program
with a stand-in for the save itself. Skipped without a C compiler.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCHES = os.path.join(ROOT, "packages", "retroarch", "patches")
SOURCE = "tasks/task_save.c"

# argv: whether the state is in (pp_resume_show, 0 or 1). Prints what both quits do: "save PATH" for a state written,
# "answer TEXT" for the menu, and what each returns.
HARNESS = r"""
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#define PATH_MAX_LENGTH 4096
#define CORE_TYPE_DUMMY 1
#define string_is_empty(s) (!(s) || !*(s))
typedef struct { int current_core_type; struct { char savestate[64]; } name; } runloop_state_t;
static runloop_state_t runloop = { 0, { "/states/Game.state" } };
static runloop_state_t *runloop_state_get_ptr(void) { return &runloop; }
static volatile bool pp_resume_show;
struct pp_quit_save
{
   long long ms, part_ms[4], label, size, sbytes, screen_ms;
   size_t raw;
   unsigned threads;
   int muted;
   bool saving;
   const char *outcome, *why, *how;
};
static int pp_quit_save(const char *state, const char *frame, bool frame_alone, bool screen, const char *label,
      struct pp_quit_save *o)
{
   (void)frame; (void)frame_alone; (void)screen; (void)label;
   memset(o, 0, sizeof(*o));
   o->how = "core";
   printf("save %s\n", state);
   return 0;
}
static void pp_switcher_result(const char *run, const char *text) { (void)run; printf("answer %.4s\n", text); }
static void pp_resume_result(const char *run, const char *text) { (void)run; printf("answer %.4s\n", text); }
@FUNCTIONS@
int main(int argc, char **argv)
{
   pp_resume_show = argc > 1 && *argv[1] == '1';
   printf("switcher %d\n", pp_switcher_quit());
   printf("request %d\n", pp_resume_quit());
   return 0;
}
"""


def hunks(name):
    """(the text before, the text after) of each hunk of SOURCE in a patch."""
    out, on = [], False
    with open(os.path.join(PATCHES, name), encoding="latin-1") as fh:
        for line in fh:
            if line.startswith(("--- ", "+++ ")):
                on = line.split()[1].endswith(SOURCE)
            elif on and line.startswith("@@ "):
                out.append(["", ""])
            elif on and out and line[0] in " +-":
                for side, sign in enumerate("-+"):
                    if line[0] in (" ", sign):
                        out[-1][side] += line[1:]
    return out


def function(text, head):
    i = text.index(head)
    return text[i:text.index("\n}\n", i) + 3]


@unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
class EarlyQuit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-quit-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        text = "".join(after for _, after in hunks("0008-game-switcher.patch"))
        for before, after in hunks("0017-quit-before-the-state-is-in.patch"):
            if text.count(before) != 1:
                raise AssertionError("not once in patch 0008's text: " + before)
            text = text.replace(before, after)
        heads = ("static bool pp_resume_not_in(void)\n", "bool pp_switcher_quit(void)\n", "bool pp_resume_quit(void)\n")
        source, cls.bin = os.path.join(cls.tmp, "quit.c"), os.path.join(cls.tmp, "quit")
        with open(source, "w", encoding="latin-1") as fh:
            fh.write(HARNESS.replace("@FUNCTIONS@", "\n".join(function(text, h) for h in heads)))
        subprocess.run(["cc", "-std=gnu11", "-O1", "-Wall", "-Werror", "-Wno-format-truncation", "-D_GNU_SOURCE",
                        "-o", cls.bin, source], check=True)

    def quit(self, load, shown, state="/resume/game.state"):
        """What the game switcher's exit save and a resume request do, for a start with PP_RESUME_LOAD=load (None: not
        set)."""
        with open(os.path.join(self.tmp, "resume-request"), "w") as fh:
            fh.write(state + "\n")
        env = {"PP_SWITCHER_FRAME": "/recent/Game.frame", "PAPERPLANE_RUN": self.tmp}
        if load is not None:
            env["PP_RESUME_LOAD"] = load
        out = subprocess.run([self.bin, str(int(shown))], check=True, stdout=subprocess.PIPE, text=True, env=env).stdout
        switcher, request = out.split("switcher ")
        return switcher.split("\n")[:-1], int(request[0]), request.split("\n")[1:-1]

    SAVED = (["save /states/Game.state.auto", "answer ok b"], 1, ["save /resume/game.state", "answer ok b", "request 1"])

    def test_before_the_state_is_in(self):
        """No state is written and the menu hears "none"; RetroArch's own auto state is not written either (1)."""
        self.assertEqual(self.quit("/resume/game.state", False), (["answer none"], 1, ["answer none", "request 1"]))

    def test_once_it_is_in(self):
        self.assertEqual(self.quit("/resume/game.state", True), self.SAVED)

    def test_a_start_without_a_state(self):
        for load in (None, ""):
            self.assertEqual(self.quit(load, False), self.SAVED)


if __name__ == "__main__":
    unittest.main()
