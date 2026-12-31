# SPDX-License-Identifier: GPL-3.0-or-later
"""The emulator's buttons, and which keys and controller inputs press them: the parts without a window or a device."""

import re
import struct

# Each button: its name here, the name in the device data's input.gamepad.buttons, the key that carries it into the
# emulator as QEMU names it and as Linux numbers it (linux/input-event-codes.h), and the inputs that press it. That key
# is also its key on the keyboard. A controller's four buttons are named by their place, as makers print other letters.
BUTTONS = [
    ("up", "dpup", "up", 103, "key:up pad:dpup pad:lsup"),
    ("down", "dpdown", "down", 108, "key:down pad:dpdown pad:lsdown"),
    ("left", "dpleft", "left", 105, "key:left pad:dpleft pad:lsleft"),
    ("right", "dpright", "right", 106, "key:right pad:dpright pad:lsright"),
    ("a", "a", "x", 45, "key:x pad:east"),
    ("b", "b", "z", 44, "key:z pad:south"),
    ("x", "x", "s", 31, "key:s pad:north"),
    ("y", "y", "a", 30, "key:a pad:west"),
    ("l1", "leftshoulder", "q", 16, "key:q pad:l1"),
    ("l2", "lefttrigger", "1", 2, "key:1 pad:l2"),
    ("r1", "rightshoulder", "w", 17, "key:w pad:r1"),
    ("r2", "righttrigger", "2", 3, "key:2 pad:r2"),
    ("l3", "leftstick", "3", 4, "key:3 pad:l3"),
    ("r3", "rightstick", "4", 5, "key:4 pad:r3"),
    ("select", "back", "backspace", 14, "key:backspace pad:back"),
    ("start", "start", "ret", 28, "key:enter pad:start"),
    ("menu", "guide", "esc", 1, "key:esc pad:guide"),
]
# The buttons beside the gamepad: KEY_VOLUMEDOWN, KEY_VOLUMEUP and KEY_POWER.
SIDE_KEYS = [("voldown", 114, "minus", 12, "key:minus"), ("volup", 115, "equal", 13, "key:equal"),
             ("power", 116, "p", 25, "key:p")]
QCODES = {b[0]: b[2] for b in BUTTONS} | {k[0]: k[2] for k in SIDE_KEYS}
DEFAULTS = {b[0]: b[4].split() for b in BUTTONS + SIDE_KEYS}
TITLES = {"voldown": "Volume down", "volup": "Volume up"} | {
    b: b.upper() if len(b) < 3 and b != "up" else b.capitalize() for b in DEFAULTS if not b.startswith("vol")}
STICK = {f"{s}{d}" for s in ("ls", "rs") for d in ("up", "down", "left", "right")}
PAD_INPUTS = {"south", "east", "north", "west", "l1", "r1", "l2", "r2", "l3", "r3", "back", "start", "guide",
              "dpup", "dpdown", "dpleft", "dpright"} | STICK
KEY_NAMES = {"return": "enter", "escape": "esc"}  # X's names that differ from the file's


def key_name(keysym: str) -> str:
    return "key:" + KEY_NAMES.get(keysym.lower(), keysym.lower())


# ---- the mapping file: "BUTTON = INPUT INPUT ...", a line for each button that differs or not

def read_mapping(text: str) -> dict:
    """The defaults with the file's lines over them. ValueError: what is wrong, with its line."""
    mapping, seen = {b: list(i) for b, i in DEFAULTS.items()}, {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.partition("#")[0].strip()
        if not line:
            continue
        button, _, inputs = (part.strip() for part in line.lower().partition("="))
        if button not in DEFAULTS:
            raise ValueError(f"line {number}: no button {button!r} ({' '.join(DEFAULTS)})")
        for one in inputs.split():
            if not (re.fullmatch(r"key:\S+", one) or one.startswith("pad:") and one[4:] in PAD_INPUTS):
                raise ValueError(f"line {number}: {one!r} is not key:NAME or pad:NAME ({' '.join(sorted(PAD_INPUTS))})")
            seen[one] = button
        mapping[button] = inputs.split()
    # An input presses one button: the file's line wins over a default.
    return {b: [i for i in dict.fromkeys(inputs) if seen.get(i, b) == b] for b, inputs in mapping.items()}


def write_mapping(mapping: dict) -> str:
    return ("# Which keys and controller inputs press each button, for every emulated device. F10 in the emulator's\n"
            "# window changes it; docs/emulator.md has the names. Without this file the defaults are back.\n"
            + "".join(f"{button} = {' '.join(inputs)}\n" for button, inputs in mapping.items()))


def for_device(mapping: dict, labels) -> dict:
    """The mapping of the buttons the device has. The right stick's click is Menu too where it is no button: Windows
    may keep the guide button for itself."""
    own = {b[0] for b in BUTTONS if b[1] in labels} | {k[0] for k in SIDE_KEYS}
    out = {b: list(i) for b, i in mapping.items() if b in own}
    if "r3" not in own and "menu" in out and "pad:r3" in mapping["r3"]:
        out["menu"].append("pad:r3")
    return out


def pressed(mapping: dict, held) -> set:
    """The buttons that are down: each while any of its inputs is held."""
    return {button for button, inputs in mapping.items() if any(i in held for i in inputs)}


# ---- the mapping screen

def bind(mapping: dict, button: str, new: str, add: bool) -> None:
    """Give an input to a button. It leaves the button that had it, and without add it takes the place of the button's
    others of its kind: a new key leaves the controller's inputs alone, and a D-pad the stick."""
    def kind(i):
        return "stick" if i[4:] in STICK and i.startswith("pad:") else i[:3]

    for inputs in mapping.values():
        inputs[:] = [i for i in inputs if i != new]
    if not add:
        mapping[button][:] = [i for i in mapping[button] if kind(i) != kind(new)]
    mapping[button].append(new)


class Mapper:
    """Asks for one button after the other. An input counts when it is released; held for HOLD s it skips instead."""
    HOLD = 0.8

    def __init__(self, mapping: dict, buttons: list):
        self.mapping, self.buttons = {b: list(i) for b, i in mapping.items()}, buttons
        self.at, self.add, self.first, self.since = 0, False, None, 0.0

    @property
    def button(self):
        return self.buttons[self.at] if self.at < len(self.buttons) else None

    def move(self, step: int) -> None:
        self.at, self.first = min(max(self.at + step, 0), len(self.buttons)), None

    def held(self, inputs, now: float) -> None:
        """The inputs that are down now. A stick on its way or a second button is not a second answer."""
        if self.first is None:
            if inputs and self.button:
                self.first, self.since = sorted(inputs)[0], now
        elif self.first not in inputs:
            if self.button and now - self.since < self.HOLD:
                bind(self.mapping, self.button, self.first, self.add)
            self.at += 1
            self.first = "" if inputs else None  # wait until everything is let go
        if self.first == "" and not inputs:
            self.first = None

    def defaults(self) -> None:
        self.mapping, self.at, self.first = {b: list(i) for b, i in DEFAULTS.items()}, 0, None


# ---- a controller as Linux has it (linux/input-event-codes.h)

EVENT = struct.Struct("llHHi")
EV_KEY, EV_ABS, BTN_GAMEPAD = 1, 3, 0x130
KEYS = {0x130: "south", 0x131: "east", 0x133: "north", 0x134: "west", 0x136: "l1", 0x137: "r1", 0x138: "l2",
        0x139: "r2", 0x13a: "back", 0x13b: "start", 0x13c: "guide", 0x13d: "l3", 0x13e: "r3",
        0x220: "dpup", 0x221: "dpdown", 0x222: "dpleft", 0x223: "dpright"}
# Linux's drivers for these give the upper two buttons by their place. The others give them by the Xbox's letters, where
# X is the left one and has the number of the upper one.
BY_PLACE = {"playstation", "sony", "nintendo"}
ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ, ABS_GAS, ABS_BRAKE, ABS_HAT0X, ABS_HAT0Y = 0, 1, 2, 3, 4, 5, 9, 10, 16, 17


class LinuxPad:
    """The names of the inputs that are down, from a controller's events."""

    def __init__(self, driver: str, axes: dict):
        """axes: number -> (minimum, maximum), for those it has."""
        self.keys = dict(KEYS)
        if driver not in BY_PLACE:
            self.keys |= {0x133: "west", 0x134: "north"}
        self.pairs = {ABS_X: ("lsleft", "lsright"), ABS_Y: ("lsup", "lsdown"),
                      ABS_HAT0X: ("dpleft", "dpright"), ABS_HAT0Y: ("dpup", "dpdown")}
        self.triggers = {ABS_BRAKE: "l2", ABS_GAS: "r2"}
        if ABS_RX in axes and ABS_RY in axes:
            self.pairs |= {ABS_RX: ("rsleft", "rsright"), ABS_RY: ("rsup", "rsdown")}
            self.triggers |= {ABS_Z: "l2", ABS_RZ: "r2"}
        elif ABS_Z in axes and ABS_RZ in axes:
            self.pairs |= {ABS_Z: ("rsleft", "rsright"), ABS_RZ: ("rsup", "rsdown")}
        self.axes, self.down, self.moved = axes, set(), {}

    def event(self, kind: int, code: int, value: int) -> None:
        if kind == EV_KEY and code in self.keys:
            (self.down.add if value else self.down.discard)(self.keys[code])
        elif kind == EV_ABS and code in self.axes:
            low, high = self.axes[code]
            place = (value - low) / ((high - low) or 1)  # 0 to 1
            if code in self.pairs:  # half of the way from the middle, as a worn stick does not rest there
                self.moved[code] = {self.pairs[code][place > 0.5]} if abs(place - 0.5) > 0.25 else set()
            elif code in self.triggers:
                self.moved[code] = {self.triggers[code]} if place > 0.3 else set()

    def held(self) -> set:
        return {f"pad:{name}" for name in self.down.union(*self.moved.values())}


# ---- a controller from outside the container, and the virtual one: a line for each change, the inputs that are down

def pad_line(line: str) -> set:
    return {f"pad:{name}" for name in line.split() if name in PAD_INPUTS}


def pad_steps(text: str) -> list:
    """STEPS for the virtual controller as [(line, ms)]: "east dpdown*3 back+start:500 wait:200"."""
    steps = []
    for word in text.lower().split():
        m = re.fullmatch(r"([a-z0-9+]+)(?:\*([1-9][0-9]?))?(?::([1-9][0-9]{0,4}))?", word)
        names = m[1].split("+") if m else []
        if names == ["wait"] and m[3]:
            steps.append(("", int(m[3])))
        elif names and PAD_INPUTS.issuperset(names):
            steps += [(" ".join(names), int(m[3] or 100)), ("", 100)] * int(m[2] or 1)
        else:
            raise ValueError(f"{word!r} is not a step: wait:MS, or inputs joined with + ({' '.join(sorted(PAD_INPUTS))})")
    return steps
