#!/usr/bin/env python3
"""The arcade sets' names for the menu's lists (packages/libretro-fbneo/names.py), from a made-up list in the core's
format."""
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NAMES = os.path.join(ROOT, "packages", "libretro-fbneo", "names.py")


def names(*games):
    """{set: (place, name)} the script writes for [(set, title, parent or None)], and the sets in the file's order."""
    xml = "".join(f'<game name="{s}"{f" cloneof={chr(34)}{p}{chr(34)}" if p else ""}><description>{t}</description></game>'
                  for s, t, p in games)
    with tempfile.TemporaryDirectory() as d:
        dat, out = os.path.join(d, "list.dat"), os.path.join(d, "names.txt")
        with open(dat, "w", encoding="utf-8") as fh:
            fh.write('<?xml version="1.0"?>\n<datafile><header/>' + xml +
                     '<game name="neogeo" isbios="yes"><description>Neo Geo</description></game></datafile>')
        subprocess.run([sys.executable, "-I", NAMES, dat, out], check=True, capture_output=True)
        with open(out, encoding="utf-8") as fh:
            rows = [line.rstrip("\n").split("\t") for line in fh]
    return {s: (int(place), name) for s, place, name in rows}, [r[0] for r in rows]


class Names(unittest.TestCase):
    def test_an_original_by_its_title_alone_a_clone_with_its_notes(self):
        got, order = names(("sfa", "Star Fight / Hoshi Tatakai (World 910522)", None),
                           ("sfaj", "Star Fight / Hoshi Tatakai (Japan 910530) [b]", "sfa"),
                           ("ab", "Moon (World) / Tsuki (Korea) (ver 3)", "zz"),
                           ("zz", "Tsuki", None))
        self.assertEqual({s: n for s, (_, n) in got.items()},
                         {"sfa": "Star Fight", "sfaj": "Star Fight (Japan 910530) [b]", "ab": "Moon (World) (Korea) (ver 3)",
                          "zz": "Tsuki"})
        self.assertEqual(order, ["ab", "sfa", "sfaj", "zz"])  # and no BIOS set

    def test_no_two_sets_have_one_name(self):
        got, _ = names(("a1", "Crash (set 1)", None), ("a2", "Crash (Maze)", None), ("b1", "Duel (NGM-012)", None),
                       ("b2", "Duel (JAMMA PCB)", None), ("c1", "Ball / Tama (x)", "a1"), ("c2", "Ball / Kyuu (x)", "a1"))
        self.assertEqual({s: n for s, (_, n) in got.items()},
                         {"a1": "Crash (set 1)", "a2": "Crash (Maze)", "b1": "Duel", "b2": "Duel (JAMMA PCB)",
                          "c1": "Ball / Tama (x)", "c2": "Ball / Kyuu (x)"})

    def test_places_are_the_menus_order(self):
        got, _ = names(("a", "Star 10", None), ("b", "star 2", None), ("c", "'88 Games", None), ("d", "1942", None),
                       ("e", "Star", None), ("f", "2020 Ball", None))
        self.assertEqual(sorted(got, key=lambda s: got[s][0]), ["c", "d", "f", "e", "b", "a"])


if __name__ == "__main__":
    unittest.main()
