#!/usr/bin/env python3
"""The second SD slot in every built device tree, for a card with games.

Run with: python3 -I tests/integration/test_second_slot.py

Reads the trees tools/build_kernel.sh wrote. Host only, standard library only; writes nothing.
"""

import glob
import os
import struct
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)  # image/
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
from image import common  # noqa: E402

GPIO_ACTIVE_LOW = 1
PORT_E = 4


class Tree:
    def __init__(self, path):
        with open(path, "rb") as fh:
            self.blob = fh.read()
        self.nodes = dict(common.fdt_nodes(self.blob))

    def raw(self, node, prop):
        offset, length = self.nodes[node][prop]
        return self.blob[offset:offset + length]

    def text(self, node, prop):
        return self.raw(node, prop).rstrip(b"\0").decode()

    def cells(self, node, prop):
        raw = self.raw(node, prop)
        return list(struct.unpack(f">{len(raw) // 4}I", raw))

    def by_phandle(self, phandle):
        return next(n for n, props in self.nodes.items() if "phandle" in props and self.cells(n, "phandle") == [phandle])


def trees(chip, kernel):
    found = sorted(glob.glob(os.path.join(ROOT, "work", "kernel-build", chip, kernel, "*.dtb")))
    if not found:
        needs.missing(f"needs the {kernel} build (tools/build_kernel.sh)")
    return [(os.path.basename(p), Tree(p)) for p in found]


class SecondSlot(unittest.TestCase):
    def check_names(self, tree, boot, second):
        """The boot card is mmcblk0 whatever is in the second slot."""
        self.assertEqual((tree.text("/aliases", "mmc0"), tree.text("/aliases", "mmc1")), (boot, second))
        for node in (boot, second):
            self.assertEqual(tree.text(node, "status"), "okay")
            self.assertEqual(tree.cells(node, "bus-width"), [4])
            self.assertIn("cd-gpios", tree.nodes[node])

    def test_h700(self):
        boot, second = "/soc/mmc@4020000", "/soc/mmc@4022000"
        for name, tree in trees("h700", "h1"):
            with self.subTest(tree=name):
                self.check_names(tree, boot, second)
                pio, port, pin, flags = tree.cells(second, "cd-gpios")
                self.assertEqual((port, pin, flags), (PORT_E, 22, GPIO_ACTIVE_LOW))
                self.assertIn("no-1-8-v", tree.nodes[second])
                supply = tree.by_phandle(*tree.cells(second, "vmmc-supply"))
                self.assertEqual(tree.cells(supply, "gpio"), [pio, PORT_E, 4, 0])
                self.assertEqual({*tree.cells(supply, "regulator-min-microvolt"),
                                  *tree.cells(supply, "regulator-max-microvolt")}, {3300000})
                self.assertIn("regulator-always-on", tree.nodes[supply], "the card's pins would feed it in a sleep")
                # The slot's signals are the pin bank's supply, which nothing may move.
                self.assertEqual(tree.cells(second, "vqmmc-supply"), tree.cells(boot, "vmmc-supply"))

    def test_rk3326(self):
        boot, second = "/dwmmc@ff370000", "/mmc@ff380000"
        for name, tree in trees("rk3326ml", "g7"):
            with self.subTest(tree=name):
                self.check_names(tree, boot, second)
                for node in (boot, second):
                    self.assertIn("paperplane,shared-vqmmc", tree.nodes[node])
                self.assertIn("vqmmc-supply", tree.nodes[boot])
                self.assertNotIn("vqmmc-supply", tree.nodes[second])
                self.assertFalse([p for p in tree.nodes[second] if p.startswith("sd-uhs")])


if __name__ == "__main__":
    unittest.main()
