#!/usr/bin/env python3
"""The scripts on the path to the first frame do not grow (tests/fixtures/first-frame/budget.json).

Run with: python3 -I tests/unit/test_first_frame_budget.py

Every image holds system/'s file as it is (no device overlay may shadow a system/ file: tests/unit/test_repo.py), so
the figure is per file. A change that grows one on purpose updates its figure in budget.json and says why.
"""

import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BUDGET = os.path.join(ROOT, "tests", "fixtures", "first-frame", "budget.json")
FIRST_FRAME_FILES = ("init", "lib/paperplane/boot.sh", "lib/paperplane/common.sh",
                     "lib/paperplane/menu.sh", "lib/paperplane/inputd.sh")


class ByteBudget(unittest.TestCase):
    def test_no_script_on_the_path_grows(self):
        with open(BUDGET, encoding="utf-8") as fh:
            budget = json.load(fh)
        self.assertEqual(sorted(budget["files"]), sorted(FIRST_FRAME_FILES))
        margin = budget["margin_bytes"]
        for rel in FIRST_FRAME_FILES:
            with self.subTest(file=rel):
                size = os.path.getsize(os.path.join(ROOT, "system", rel))
                self.assertLessEqual(size, budget["files"][rel] + margin,
                                     f"system/{rel} grew past its recorded size plus {margin} bytes")


if __name__ == "__main__":
    unittest.main()
