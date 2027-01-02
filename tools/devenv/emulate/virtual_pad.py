#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A controller for Linux that is not there, to test the emulator with (as root, with /dev/uinput):

  virtual_pad.py [STEPS]    an Xbox 360 controller; STEPS as for "tools/dev emulate pad", or lines from standard input

"tools/dev emulate pad" is the way without root. It enters behind Linux's part, this one before it."""

import fcntl
import os
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import controls  # noqa: E402

KEYS = {name: code for code, name in controls.KEYS.items() if code < 0x200 and name not in ("l2", "r2")}
KEYS |= {"west": 0x133, "north": 0x134}  # as Linux's Xbox driver has them
AXES = {"lsleft": (0, -32768), "lsright": (0, 32767), "lsup": (1, -32768), "lsdown": (1, 32767), "l2": (2, 255),
        "rsleft": (3, -32768), "rsright": (3, 32767), "rsup": (4, -32768), "rsdown": (4, 32767), "r2": (5, 255),
        "dpleft": (16, -1), "dpright": (16, 1), "dpup": (17, -1), "dpdown": (17, 1)}
RANGES = {0: (-32768, 32767), 1: (-32768, 32767), 2: (0, 255), 3: (-32768, 32767), 4: (-32768, 32767), 5: (0, 255),
          16: (-1, 1), 17: (-1, 1)}


def ioctl(fd: int, direction: int, number: int, data) -> None:
    size = len(data) if isinstance(data, bytes) else 4 if direction else 0
    fcntl.ioctl(fd, direction << 30 | size << 16 | ord("U") << 8 | number, data)


def create() -> int:
    fd = os.open("/dev/uinput", os.O_WRONLY)
    ioctl(fd, 1, 100, controls.EV_KEY)  # UI_SET_EVBIT
    ioctl(fd, 1, 100, controls.EV_ABS)
    for code in KEYS.values():
        ioctl(fd, 1, 101, code)  # UI_SET_KEYBIT
    for axis, (low, high) in RANGES.items():
        ioctl(fd, 1, 4, struct.pack("H2x6i", axis, 0, low, high, 0, 0, 0))  # UI_ABS_SETUP
    ioctl(fd, 1, 3, struct.pack("4H80sI", 3, 0x45E, 0x28E, 0x110, b"Virtual Xbox 360 pad", 0))  # UI_DEV_SETUP
    ioctl(fd, 0, 1, 0)  # UI_DEV_CREATE
    return fd


def press(fd: int, names: set) -> None:
    events = [(controls.EV_KEY, code, int(name in names)) for name, code in KEYS.items()]
    events += [(controls.EV_ABS, axis, next((v for n, (a, v) in AXES.items() if a == axis and n in names), 0))
               for axis in RANGES]
    os.write(fd, b"".join(controls.EVENT.pack(0, 0, *event) for event in [*events, (0, 0, 0)]))


if __name__ == "__main__":
    device = create()
    time.sleep(2)  # the emulator looks for new controllers each second
    if len(sys.argv) > 1:
        for line, ms in controls.pad_steps(" ".join(sys.argv[1:])):
            press(device, set(line.split()))
            time.sleep(ms / 1000)
    else:
        for line in sys.stdin:
            press(device, set(line.split()))
    time.sleep(0.2)
