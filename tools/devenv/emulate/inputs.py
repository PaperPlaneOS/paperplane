#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The emulator's keyboard and controllers (started by emulate.py, with Debian's Python for its Tk).

It has the window's keyboard, reads the controllers, and presses the buttons in QEMU: each stays down while any of its
inputs is held, on whatever device. F10 opens the mapping screen. Controllers come from Linux's /dev/input, and over the
socket pad.sock from Windows (xinput.ps1) and from "tools/dev emulate pad"."""

import ctypes
import fcntl
import glob
import json
import os
import socket
import sys
import time
import tkinter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import controls  # noqa: E402

RUN, CONF, LABELS = sys.argv[1], sys.argv[2], set(sys.argv[3].split(","))
OWN = {"key:f7", "key:f9", "key:f10", "key:f12"}


def ioctl_read(fd: int, number: int, size: int) -> bytes:
    return fcntl.ioctl(fd, 2 << 30 | size << 16 | ord("E") << 8 | number, bytes(size))


def open_pad(path: str):
    """(fd, LinuxPad) of a controller; None for a keyboard, a mouse or anything else."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        keys = int.from_bytes(ioctl_read(fd, 0x20 + controls.EV_KEY, 96), "little")
        if not keys >> controls.BTN_GAMEPAD & 1:
            raise OSError
        have = int.from_bytes(ioctl_read(fd, 0x20 + controls.EV_ABS, 8), "little")
        axes = {}
        for n in range(64):
            if have >> n & 1:
                info = ioctl_read(fd, 0x40 + n, 24)
                axes[n] = tuple(int.from_bytes(info[i:i + 4], "little", signed=True) for i in (4, 8))
        driver = os.path.realpath(f"/sys/class/input/{os.path.basename(path)}/device/device/driver")
        return fd, controls.LinuxPad(os.path.basename(driver), axes)
    except OSError:
        os.close(fd)
        return None


def no_repeat() -> None:
    """A held key would come as pressed and released again and again. The menu repeats by itself."""
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    display = ctypes.c_void_p(x11.XOpenDisplay(None))
    x11.XAutoRepeatOff(display)
    x11.XCloseDisplay(display)


class Inputs:
    def __init__(self):
        self.qmp = socket.socket(socket.AF_UNIX)
        self.qmp.connect(f"{RUN}/input.sock")
        self.qmp.sendall(b'{"execute": "qmp_capabilities"}\n')
        self.held = {}  # source -> its inputs that are down
        self.keys = {}  # X keycode -> the name it had when pressed, as Shift changes it
        self.down, self.known, self.mapper = set(), set(), None
        self.load()

        self.tk = tkinter.Tk()
        self.tk.geometry("1x1+-5+-5")
        self.tk.bindtags(("inputs",))  # not Tk's own keys, such as F10 and Tab
        self.tk.bind_class("inputs", "<KeyPress>", self.key_down)
        self.tk.bind_class("inputs", "<KeyRelease>", self.key_up)
        self.watch(self.qmp, self.from_qemu)
        self.server = socket.socket(socket.AF_UNIX)
        if os.path.exists(f"{RUN}/pad.sock"):  # of one that ended
            os.remove(f"{RUN}/pad.sock")
        self.server.bind(f"{RUN}/pad.sock")
        self.server.listen()
        self.watch(self.server, lambda: self.serve(self.server.accept()[0]))
        self.focus()
        self.find_pads()

    def load(self) -> None:
        try:
            with open(CONF, encoding="utf-8") as f:
                self.mapping = controls.read_mapping(f.read())
        except FileNotFoundError:
            self.mapping = controls.read_mapping("")
        except (OSError, ValueError) as exc:
            print(f"== the default keys and buttons are used: {CONF}: {exc}", file=sys.stderr, flush=True)
            self.mapping = controls.read_mapping("")
        self.active = controls.for_device(self.mapping, LABELS)

    def watch(self, source, call) -> None:
        self.tk.createfilehandler(source, tkinter.READABLE, lambda *_: call())

    def focus(self) -> None:
        """There is no window manager, and QEMU's window takes the keyboard when it opens. Tk does not notice that, so this
        does not ask it."""
        (self.screen if self.mapper else self.tk).focus_force()
        self.tk.after(300, self.focus)

    def show_hint(self) -> None:
        """Below the viewer's own "Press F8 to open the context menu", and like it only for some seconds."""
        hint = tkinter.Toplevel(self.tk)
        tkinter.Label(hint, text="Press F10 to configure input", bg="#303030", fg="#ffffff", padx=14, pady=8,
                      font=("DejaVu Sans", -15)).pack()
        hint.update_idletasks()
        hint.geometry(f"+{(hint.winfo_screenwidth() - hint.winfo_reqwidth()) // 2}+92")
        hint.after(6000, hint.destroy)

    # ---- QEMU

    def from_qemu(self) -> None:
        if not self.qmp.recv(65536):
            self.tk.destroy()

    def send(self, button: str, down: bool) -> None:
        key = {"type": "qcode", "data": controls.QCODES.get(button, button)}
        event = {"type": "key", "data": {"down": down, "key": key}}
        self.qmp.sendall(json.dumps({"execute": "input-send-event", "arguments": {"events": [event]}}).encode() + b"\n")

    def changed(self) -> None:
        held = set().union(*self.held.values())
        if self.mapper:
            self.mapper.held(held, time.monotonic())
            self.draw()
        down = set() if self.mapper else controls.pressed(self.active, held)
        for button in self.down - down:
            self.send(button, False)
        for button in down - self.down:
            self.send(button, True)
        self.down = down

    # ---- the keyboard

    def key_down(self, event) -> None:
        name = controls.key_name(event.keysym)
        if event.keycode in self.keys:
            return  # its repeat
        self.keys[event.keycode] = name
        if name in OWN:
            self.own_key(name)
            return
        self.held.setdefault("keyboard", set()).add(name)
        self.changed()

    def key_up(self, event) -> None:
        name = self.keys.pop(event.keycode, None)
        if name == "key:f12":
            self.send("f12", False)
        self.held.setdefault("keyboard", set()).discard(name)
        self.changed()

    def own_key(self, name: str) -> None:
        if name == "key:f12":
            self.send("f12", True)
        elif name == "key:f10":
            self.close() if self.mapper else self.open()
        elif self.mapper and name == "key:f9":
            self.mapper.add = not self.mapper.add
            self.draw()
        elif self.mapper:
            self.mapper.defaults()
            self.draw()

    # ---- the controllers

    def find_pads(self) -> None:
        paths = set(glob.glob("/dev/input/event*")) if os.environ.get("PP_CONTROLLERS") else set()
        self.known &= paths
        for path in paths - self.known:
            self.known.add(path)
            try:
                found = open_pad(path)
            except OSError:
                continue
            if found:
                fd, pad = found
                self.watch(fd, lambda fd=fd, pad=pad: self.from_pad(fd, pad))
        self.tk.after(1000, self.find_pads)

    def from_pad(self, fd: int, pad) -> None:
        try:
            data = os.read(fd, controls.EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError:  # unplugged
            data = b""
        if not data:
            self.tk.deletefilehandler(fd)
            os.close(fd)
            self.held.pop(pad, None)
            self.changed()
            return
        for _, _, kind, code, value in controls.EVENT.iter_unpack(data):
            pad.event(kind, code, value)
            if kind == 0:  # EV_SYN: a whole report
                self.set_held(pad, pad.held())

    def set_held(self, source, inputs: set) -> None:
        if inputs != self.held.get(source, set()):
            self.held[source] = inputs
            self.changed()

    def serve(self, client) -> None:
        rest = b""

        def read() -> None:
            nonlocal rest
            data = client.recv(4096)
            *lines, rest = (rest + data).split(b"\n")
            for line in lines:
                if line == b"hint":  # from emulate.py
                    self.show_hint()
                    continue
                self.set_held(client, controls.pad_line(line.decode("ascii", "replace")))
            if not data:
                self.tk.deletefilehandler(client)
                client.close()
                self.set_held(client, set())
                self.held.pop(client, None)

        self.watch(client, read)

    # ---- the mapping screen

    def open(self) -> None:
        width, height = self.tk.winfo_screenwidth(), self.tk.winfo_screenheight()
        self.screen = tkinter.Toplevel(self.tk, bg="#101418")
        self.screen.bindtags(("inputs",))
        self.screen.geometry(f"{width}x{height}+0+0")
        self.canvas = tkinter.Canvas(self.screen, bg="#101418", highlightthickness=0, width=width, height=height)
        self.canvas.pack()
        self.screen.focus_force()
        self.mapper = controls.Mapper(self.mapping, [b for b in controls.DEFAULTS if b in self.active])
        self.changed()  # lets go of every button, and draws

    def close(self) -> None:
        self.mapping = self.mapper.mapping
        with open(CONF + ".new", "w", encoding="utf-8") as f:
            f.write(controls.write_mapping(self.mapping))
        os.replace(CONF + ".new", CONF)
        self.active, self.mapper = controls.for_device(self.mapping, LABELS), None
        self.screen.destroy()
        self.tk.focus_force()
        self.held.pop("keyboard", None)
        self.changed()

    def draw(self) -> None:
        mapper, canvas = self.mapper, self.canvas
        if not mapper.button:
            self.tk.after_idle(lambda: self.mapper and self.close())
            return
        width, height = self.tk.winfo_screenwidth(), self.tk.winfo_screenheight()
        size, x = max(height // 34, 11), width // 32

        def text(at, line, colour="#ffffff", scale=1.0, anchor="nw"):
            return canvas.create_text(*at, text=line, fill=colour, anchor=anchor,
                                      font=("DejaVu Sans", -int(size * scale)))

        canvas.delete("all")
        text((x, size), f"Press {controls.TITLES[mapper.button]}", scale=2)
        text((x, size * 3.6), "on the keyboard or a controller. Hold anything to skip.", "#a0a8b0")
        rows = (len(mapper.buttons) + 1) // 2
        step = (height - size * 9) / rows
        for n, button in enumerate(mapper.buttons):
            left, top = x + (n >= rows) * (width // 2 - x // 2), size * 5.8 + n % rows * step
            now = n == mapper.at
            if now:
                canvas.create_rectangle(left - 4, top - 2, left + width // 2 - x, top + step - 3, fill="#178040", width=0)
            text((left, top + step / 2 - 2), controls.TITLES[button], "#ffffff" if now else "#50a868", anchor="w")
            inputs = ", ".join(i[4:] if i.startswith("key:") else f"({i[4:]})" for i in mapper.mapping[button])
            scale, right = 0.85, left + width // 2 - x
            while True:  # smaller until it fits its column
                drawn = text((left + size * 8, top + step / 2 - 2), inputs, "#ffffff" if now else "#c8d0d8", scale, "w")
                if canvas.bbox(drawn)[2] <= right or scale < 0.5:
                    break
                canvas.delete(drawn)
                scale -= 0.05
        mode = "adds to" if mapper.add else "replaces"
        text((x, height - size * 2.4), f"A new one {mode} the old (F9)", "#a0a8b0", 0.9)
        text((width - x, height - size * 2.4), "F7 defaults   F10 save", "#a0a8b0", 0.9, "ne")


if __name__ == "__main__":
    no_repeat()
    Inputs().tk.mainloop()
