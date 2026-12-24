#!/usr/bin/env python3
"""Write a panel table for the mainline panel driver panel-mipi-dpi-spi from a description of its values.

Run with: python3 -I tools/make_panel_h700.py DESCRIPTION.json OUT.panel
          python3 -I tools/make_panel_h700.py --check DESCRIPTION.json PANEL   (exit 1 if PANEL differs)
          python3 -I tools/make_panel_h700.py --show PANEL                     (the values of a table)

The file format is the driver's (chips/h700/kernel/patches/2005-...generic_mipi_panel_driver.patch, version 1, Source
verified): a 16-byte header, a 48-byte big-endian config, 32 bytes per timing, then the init sequence (per command a
length byte and the bytes; 0x00 is a 10 ms wait, 0x80 a 100 ms wait). After the list the driver sends exit-sleep (0x11),
waits "sleep", sends display-on (0x29), waits "backlight" and turns the light on.

So a list ends with both commands: exit-sleep, the controller's pause before its next command, display-on. The driver's
own two then change nothing, its "sleep" wait covers the panel's power-up with the picture already on, and "backlight" is
0. "sleep" stays 120 ms: the driver also waits it after enter-sleep, which the controllers need before they wake again.

A description (devices/<name>/panels/*.json) holds "file", "size_mm", "rotation", "waits_ms", "dsi", "bus_flags",
"preferred_timing", "timings", "init" (hex byte strings, or "wait 10" / "wait 100"), and "comment" and "sources" for
people. Every value is range-checked; the output is the same bytes every time.
"""

import json
import struct
import sys

MAGIC = b"PANEL-FIRMWARE\x00"
CONFIG = struct.Struct(">HHH2s8sHHHH8sHHII2sBB")
TIMING = struct.Struct(">8HII8s")
TIMING_KEYS = ("hactive", "hfp", "hslen", "hbp", "vactive", "vfp", "vslen", "vbp")
WAIT_ITEMS = {"wait 10": 0x00, "wait 100": 0x80}


class PanelError(Exception):
    pass


def _u16(value, what):
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 0xFFFF:
        raise PanelError(f"{what} must be a whole number 0-65535, not {value!r}")
    return value


def _u32(value, what):
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 0xFFFFFFFF:
        raise PanelError(f"{what} must be a whole number 0-4294967295, not {value!r}")
    return value


def _u8(value, what):
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 0xFF:
        raise PanelError(f"{what} must be a whole number 0-255, not {value!r}")
    return value


def init_bytes(items) -> bytes:
    """The init sequence's bytes from its items."""
    if not isinstance(items, list) or not items:
        raise PanelError("init must be a non-empty list of items")
    out = bytearray()
    for n, item in enumerate(items):
        if not isinstance(item, str):
            raise PanelError(f"init item {n} is not text")
        if item in WAIT_ITEMS:
            out.append(WAIT_ITEMS[item])
            continue
        try:
            data = bytes(int(x, 16) for x in item.split())
        except ValueError:
            raise PanelError(f"init item {n} {item!r} is not hex bytes")
        if any(len(x) != 2 for x in item.split()):
            raise PanelError(f"init item {n} {item!r}: two hex digits per byte")
        if not 1 <= len(data) <= 127:
            raise PanelError(f"init item {n} {item!r}: 1-127 bytes")
        out.append(len(data))
        out += data
    return bytes(out)


def panel_bytes(desc: dict) -> bytes:
    """The table's bytes from a description (the module docstring)."""
    need = {"file", "size_mm", "rotation", "waits_ms", "dsi", "bus_flags", "preferred_timing", "timings", "init"}
    missing = sorted(need - set(desc))
    if missing:
        raise PanelError(f"the description lacks {', '.join(missing)}")
    extra = sorted(set(desc) - need - {"comment", "sources"})
    if extra:
        raise PanelError(f"the description has unknown keys {', '.join(extra)}")
    width, height = desc["size_mm"]
    waits, dsi = desc["waits_ms"], desc["dsi"]
    if set(waits) != {"reset", "init", "sleep", "backlight"} or set(dsi) != {"lanes", "format", "mode_flags"}:
        raise PanelError("waits_ms has reset, init, sleep and backlight; dsi has lanes, format and mode_flags")
    timings = desc["timings"]
    if not isinstance(timings, list) or not 1 <= len(timings) <= 255:
        raise PanelError("timings must be a list of 1-255 timings")
    if _u8(desc["preferred_timing"], "preferred_timing") >= len(timings):
        raise PanelError("preferred_timing is not one of the timings")
    config = CONFIG.pack(
        _u16(width, "size_mm[0]"), _u16(height, "size_mm[1]"), _u16(desc["rotation"], "rotation"), bytes(2), bytes(8),
        _u16(waits["reset"], "waits_ms.reset"), _u16(waits["init"], "waits_ms.init"),
        _u16(waits["sleep"], "waits_ms.sleep"), _u16(waits["backlight"], "waits_ms.backlight"), bytes(8),
        _u16(dsi["lanes"], "dsi.lanes"), _u16(dsi["format"], "dsi.format"), _u32(dsi["mode_flags"], "dsi.mode_flags"),
        _u32(desc["bus_flags"], "bus_flags"), bytes(2), desc["preferred_timing"], len(timings))
    out = MAGIC + b"\x01" + config
    for n, t in enumerate(timings):
        if set(t) != set(TIMING_KEYS) | {"dclk_khz", "flags"}:
            raise PanelError(f"timing {n} has {', '.join(TIMING_KEYS)}, dclk_khz and flags")
        out += TIMING.pack(*(_u16(t[k], f"timing {n} {k}") for k in TIMING_KEYS),
                           _u32(t["dclk_khz"], f"timing {n} dclk_khz"), _u32(t["flags"], f"timing {n} flags"), bytes(8))
    return out + init_bytes(desc["init"])


def show(blob: bytes) -> dict:
    """A table's values, as a description has them (without file, comment and sources)."""
    if blob[:15] != MAGIC or blob[15] != 1 or len(blob) < 64:
        raise PanelError("not a version 1 panel table")
    (w, h, rot, _r1, _r2, reset, init, sleep, backlight, _r3, lanes, fmt, mflags, bflags, _r4, pref,
     count) = CONFIG.unpack_from(blob, 16)
    off = 64
    timings = []
    for _ in range(count):
        values = TIMING.unpack_from(blob, off)
        off += TIMING.size
        timings.append(dict(zip(TIMING_KEYS + ("dclk_khz", "flags"), values[:10])))
    items, seq, i = [], blob[off:], 0
    while i < len(seq):
        length = seq[i] & 0x7F
        if length == 0:
            items.append("wait 100" if seq[i] & 0x80 else "wait 10")
            i += 1
            continue
        items.append(" ".join(f"{x:02x}" for x in seq[i + 1:i + 1 + length]))
        i += 1 + length
    return {"size_mm": [w, h], "rotation": rot, "waits_ms": {"reset": reset, "init": init, "sleep": sleep,
            "backlight": backlight}, "dsi": {"lanes": lanes, "format": fmt, "mode_flags": mflags}, "bus_flags": bflags,
            "preferred_timing": pref, "timings": timings, "init": items}


def main(argv) -> int:
    try:
        if argv[:1] == ["--show"] and len(argv) == 2:
            with open(argv[1], "rb") as fh:
                print(json.dumps(show(fh.read()), indent=1))
            return 0
        check = argv[:1] == ["--check"]
        args = argv[1:] if check else argv
        if len(args) != 2:
            print(__doc__.split("\n\n")[1], file=sys.stderr)
            return 2
        with open(args[0]) as fh:
            blob = panel_bytes(json.load(fh))
        if check:
            with open(args[1], "rb") as fh:
                same = fh.read() == blob
            print(f"{args[1]}: {'the same bytes as' if same else 'DIFFERS from'} {args[0]}")
            return 0 if same else 1
        with open(args[1], "wb") as fh:
            fh.write(blob)
        return 0
    except (OSError, ValueError, PanelError) as exc:
        print(f"make_panel_h700: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
