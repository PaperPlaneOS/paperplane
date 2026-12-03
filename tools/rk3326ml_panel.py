#!/usr/bin/env python3
"""The panel of a 4.4 RK3326 device tree as ROCKNIX generic-dsi's panel_description.

    python3 -I tools/rk3326ml_panel.py write DTB NAME OUT.dtsi   # writes the include
    python3 -I tools/rk3326ml_panel.py check DTB NAME DTSI       # exit 1 unless DTSI is what write gives

DTB is the device's 4.4 device tree (U-Boot's, the first one boot.ini loads). Its panel node /dsi@ff450000/panel@0 is
read as data and rewritten for the generic-dsi driver (chips/rk3326/kernel/patches/1001, from ROCKNIX), which takes
the panel as panel_description strings:

  G size=W,H delays=P,R,I,E,0 format=rgb888 lanes=N flags=0xF   size in mm, delays in ms, the DSI format and flags
  M clock=K horizontal=A,FP,S,BP vertical=A,FP,S,BP default=1    the native mode (clock in whole kHz)
  I seq=HEX wait=HEX    one per DCS write of panel-init-sequence (types 0x05, 0x15, 0x39); the driver reads wait as
                        hex (200 ms is wait=c8)

Host only, standard library, fdtget for reading the DTB.
"""
import hashlib
import os
import subprocess
import sys

PANEL = "/dsi@ff450000/panel@0"
DCS_TYPES = {0x05: 1, 0x15: 2, 0x39: None}  # type: payload length it allows (None: any, the long write)
FDTGET = os.environ.get("FDTGET", "fdtget")


def fdt(dtb, node, prop, kind="u"):
    out = subprocess.run([FDTGET, "-t", kind, dtb, node, prop], capture_output=True, text=True)
    if out.returncode:
        raise SystemExit(f"{dtb}: no {node} {prop}: {out.stderr.strip()}")
    return out.stdout.split()


def one(dtb, node, prop):
    v = fdt(dtb, node, prop)
    if len(v) != 1:
        raise SystemExit(f"{node} {prop}: {v} is not one cell")
    return int(v[0])


def describe(dtb):
    if fdt(dtb, PANEL, "compatible", "s")[0] != "simple-panel-dsi":
        raise SystemExit(f"{PANEL} is not simple-panel-dsi")
    if one(dtb, PANEL, "dsi,format") != 0:
        raise SystemExit("dsi,format is not 0 (RGB888)")
    lanes, flags = one(dtb, PANEL, "dsi,lanes"), one(dtb, PANEL, "dsi,flags")
    w, h = one(dtb, PANEL, "width-mm"), one(dtb, PANEL, "height-mm")
    delays = [one(dtb, PANEL, p) for p in ("prepare-delay-ms", "reset-delay-ms", "init-delay-ms", "enable-delay-ms")]
    timings = PANEL + "/display-timings"
    native = one(dtb, timings, "native-mode")
    subs = subprocess.run([FDTGET, "-l", dtb, timings], capture_output=True, text=True).stdout.split()
    mode = [s for s in subs if one(dtb, f"{timings}/{s}", "phandle") == native]
    if len(mode) != 1:
        raise SystemExit("native-mode names no single timing")
    t = f"{timings}/{mode[0]}"
    clock = one(dtb, t, "clock-frequency")
    if clock % 1000:
        raise SystemExit(f"clock-frequency {clock} is not whole kHz")
    hz = [one(dtb, t, p) for p in ("hactive", "hfront-porch", "hsync-len", "hback-porch")]
    vt = [one(dtb, t, p) for p in ("vactive", "vfront-porch", "vsync-len", "vback-porch")]
    if one(dtb, t, "hsync-active") or one(dtb, t, "vsync-active"):
        raise SystemExit("hsync or vsync active high: the driver always sets negative syncs")
    raw = [int(x, 16) for x in fdt(dtb, PANEL, "panel-init-sequence", "bx")]
    cmds, i = [], 0
    while i < len(raw):
        if i + 3 > len(raw):
            raise SystemExit("panel-init-sequence ends inside a command header")
        kind, wait, n = raw[i:i + 3]
        payload = bytes(raw[i + 3:i + 3 + n])
        if len(payload) != n:
            raise SystemExit("panel-init-sequence ends inside a command")
        if kind not in DCS_TYPES or (DCS_TYPES[kind] is not None and DCS_TYPES[kind] != n) or not n:
            raise SystemExit(f"command {len(cmds)}: type 0x{kind:02x} with {n} bytes is not a DCS write")
        cmds.append((kind, wait, payload))
        i += 3 + n
    refresh = clock / ((sum(hz)) * sum(vt))
    lines = [f"G size={w},{h} delays={','.join(map(str, delays))},0 format=rgb888 lanes={lanes} flags=0x{flags:x}",
             f"M clock={clock // 1000} horizontal={','.join(map(str, hz))} vertical={','.join(map(str, vt))} default=1"]
    lines += [f"I seq={p.hex()}" + (f" wait={w_:x}" if w_ else "") for _k, w_, p in cmds]
    timing = {p: one(dtb, t, p) for p in ("clock-frequency", "hactive", "vactive", "hfront-porch", "hback-porch",
                                          "hsync-len", "vfront-porch", "vback-porch", "vsync-len", "hsync-active",
                                          "vsync-active", "de-active", "pixelclk-active")}
    return {"lines": lines, "cmds": cmds, "refresh": refresh, "mode": mode[0], "clock": clock, "lanes": lanes,
            "flags": flags, "delays": delays, "timing": timing}


def render(dtb, name):
    d = describe(dtb)
    sha = hashlib.sha256(open(dtb, "rb").read()).hexdigest()
    waits = [(i, w) for i, (_k, w, _p) in enumerate(d["cmds"]) if w]
    body = ",\n".join(f'\t\t"{l}"' for l in d["lines"])
    tim = "\n".join(f"\t\t\t{k} = <{v}>;" for k, v in d["timing"].items())
    return f"""// SPDX-License-Identifier: (GPL-2.0+ OR MIT)
/*
 * PaperPlane, RK3326 mainline: the {name} panel for ROCKNIX's generic-dsi driver.
 * Written by tools/rk3326ml_panel.py from the device's 4.4 device tree,
 * {os.path.basename(dtb)} (SHA-256 {sha}), node {PANEL}:
 * {len(d['cmds'])} init commands as 4.4 sends them, waits after command(s) {', '.join(f'{i} ({w} ms)' for i, w in waits)};
 * timing '{d['mode']}' (native-mode), {d['clock']} Hz, {d['refresh']:.2f} Hz refresh; {d['lanes']} lanes; flags 0x{d['flags']:x};
 * waits prepare/reset/init/enable {'/'.join(map(str, d['delays']))} ms. Waits in I lines are hex (the driver's parse).
 * What the driver does that 4.4's panel-simple did not (panel-generic-dsi.c): after the
 * sequence it sends display on (0x29) and exit sleep (0x11) itself, then sleeps the enable wait inside
 * prepare; at unprepare it sends display off and enter sleep with no waits (4.4: the exit sequence with
 * 20 and 10 ms). display-timings: 4.4's native timing, value for value, as data only: generic-dsi reads
 * panel_description alone.
 * Do not edit: rerun the tool; the kernel build checks this file against the DTB.
 */

&internal_display {{
	compatible = "rocknix,generic-dsi";
	panel_description =
{body};

	display-timings {{
		native-mode = <&pp_native_timing>;

		pp_native_timing: {d['mode']} {{
{tim}
		}};
	}};
}};
"""


def main(argv):
    if len(argv) != 5 or argv[1] not in ("write", "check"):
        raise SystemExit(__doc__)
    _p, what, dtb, name, path = argv
    text = render(dtb, name)
    if what == "write":
        with open(path, "w") as fh:
            fh.write(text)
        return 0
    with open(path) as fh:
        if fh.read() != text:
            print(f"{path} is not what tools/rk3326ml_panel.py writes from {dtb}", file=sys.stderr)
            return 1
    print(f"{path}: matches {os.path.basename(dtb)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
