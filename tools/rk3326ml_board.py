#!/usr/bin/env python3
"""The input, backlight and LED nodes of a 4.4 RK3326 device tree, written for the mainline tree.

    python3 -I tools/rk3326ml_board.py write DTB NAME OUT.dtsi
    python3 -I tools/rk3326ml_board.py check DTB NAME DTSI      # exit 1 unless DTSI is what write gives

DTB is the device's 4.4 device tree (U-Boot's, the first one boot.ini loads), read with fdtget and written as DT
source with mainline labels, value for value: /odroidgo3-joypad and its buttons (its driver is
chips/rk3326/kernel/patches/1004), /odroidgo3-keys, /backlight (on the base tree's &backlight, power-supply vcc_bl)
and /arkos4clone-leds (gpio-leds, active high, default-state "off": the level the 4.4 driver leaves the GPIO at
probe). GPIO, PWM and ADC phandles are mapped by the node they point at; anything else stops the tool.
"""
import hashlib
import os
import subprocess
import sys

FDTGET = os.environ.get("FDTGET", "fdtget")
LABELS = {"/pinctrl/gpio0@ff040000": "gpio0", "/pinctrl/gpio1@ff250000": "gpio1", "/pinctrl/gpio2@ff260000": "gpio2",
          "/pinctrl/gpio3@ff270000": "gpio3", "/pwm@ff200000": "pwm0", "/pwm@ff200010": "pwm1",
          "/saradc@ff288000": "saradc"}
PCFG = {"/pinctrl/pcfg-pull-up": "pcfg_pull_up", "/pinctrl/pcfg-pull-none": "pcfg_pull_none"}


def run(*args):
    out = subprocess.run([FDTGET, *args], capture_output=True, text=True)
    if out.returncode:
        raise SystemExit(f"fdtget {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout


class Tree:
    def __init__(self, dtb):
        self.dtb = dtb
        self.paths = {}
        self._walk("/")

    def _walk(self, path):
        for p in self.props(path):
            if p == "phandle":
                self.paths[self.u(path, p)[0]] = path
        for child in run("-l", self.dtb, path).split():
            self._walk(path.rstrip("/") + "/" + child)

    def props(self, path):
        return run("-p", self.dtb, path).split()

    def children(self, path):
        return run("-l", self.dtb, path).split()

    def u(self, path, prop):
        return [int(x) for x in run("-tu", self.dtb, path, prop).split()]

    def s(self, path, prop):
        raw = subprocess.run([FDTGET, "-tbx", self.dtb, path, prop], capture_output=True, text=True).stdout.split()
        data = bytes(int(x, 16) for x in raw)
        return [x.decode() for x in data.split(b"\0")[:-1]]

    def raw(self, path, prop):
        return bytes(int(x, 16) for x in run("-tbx", self.dtb, path, prop).split())

    def label(self, phandle, table=LABELS):
        path = self.paths.get(phandle)
        if path not in table:
            raise SystemExit(f"phandle {phandle} -> {path}: not one this tool maps")
        return table[path]


def is_string(data):
    return data.endswith(b"\0") and all(32 <= c < 127 or c == 0 for c in data) and b"\0\0" not in data and data[:1] != b"\0"


def value(tree, path, prop):
    data = tree.raw(path, prop)
    if not data:
        return None  # boolean property
    if prop.endswith("gpios") or prop.endswith("-gpio"):
        cells = tree.u(path, prop)
        if len(cells) != 3:
            raise SystemExit(f"{path} {prop}: not one GPIO")
        flag = {0: "GPIO_ACTIVE_HIGH", 1: "GPIO_ACTIVE_LOW"}[cells[2]]
        return f"<&{tree.label(cells[0])} {cells[1]} {flag}>"
    if prop in ("io-channels", "pwms"):
        cells = tree.u(path, prop)
        return f"<&{tree.label(cells[0])} " + " ".join(str(c) for c in cells[1:]) + ">"
    if is_string(data):
        return ", ".join(f'"{x.decode()}"' for x in data[:-1].split(b"\0"))
    if len(data) % 4:
        raise SystemExit(f"{path} {prop}: {len(data)} bytes, not cells")
    cells = [int.from_bytes(data[i:i + 4], "big") for i in range(0, len(data), 4)]
    return "<" + " ".join(f"0x{c:x}" for c in cells) + ">"


def node_text(tree, path, name, skip, indent=1):
    t = "\t" * indent
    lines = [f"{t}{name} {{"]
    for prop in tree.props(path):
        if prop in skip:
            continue
        v = value(tree, path, prop)
        lines.append(f"{t}\t{prop};" if v is None else f"{t}\t{prop} = {v};")
    for child in tree.children(path):
        lines.append("")
        lines += node_text(tree, f"{path}/{child}", child, ("phandle",), indent + 1)
    lines.append(f"{t}}};")
    return lines


def pins_text(tree, path):
    cells = tree.u(path, "rockchip,pins")
    out = []
    for i in range(0, len(cells), 4):
        bank, pin, func, cfg = cells[i:i + 4]
        name = f"RK_P{'ABCD'[pin // 8]}{pin % 8}"
        out.append(f"<{bank} {name} {'RK_FUNC_GPIO' if func == 0 else func} &{tree.label(cfg, PCFG)}>")
    return out


def render(dtb, name):
    tree = Tree(dtb)
    sha = hashlib.sha256(open(dtb, "rb").read()).hexdigest()
    jp = "/odroidgo3-joypad"
    pc = tree.u(jp, "pinctrl-0")
    if len(pc) != 1 or tree.paths[pc[0]] != "/pinctrl/btns/btn-pins":
        raise SystemExit("the joypad's pinctrl-0 is not /pinctrl/btns/btn-pins")
    pins = pins_text(tree, "/pinctrl/btns/btn-pins")
    joypad = node_text(tree, jp, "pp_joypad: odroidgo3-joypad", ("phandle", "pinctrl-0", "pinctrl-1", "pinctrl-names"))
    joypad.insert(1, '\t\tpinctrl-names = "default";\n\t\tpinctrl-0 = <&pp_btn_pins>;')
    keys = node_text(tree, "/odroidgo3-keys", "odroidgo3-keys", ("phandle",))
    bl = "/backlight"
    pwm = tree.u(bl, "pwms")
    if tree.label(pwm[0]) != "pwm1" or pwm[1] != 0 or pwm[3] != 0:
        raise SystemExit("the backlight is not pwm1 channel 0, normal polarity")
    levels = tree.u(bl, "brightness-levels")
    lv = "\n".join("\t\t" + " ".join(str(x) for x in levels[i:i + 16]) for i in range(0, len(levels), 16))
    led = "/arkos4clone-leds"
    if tree.s(led, "compatible") != ["arkos4clone-led"]:
        raise SystemExit("no arkos4clone-led node")
    lc = tree.u(led, "led-gpio")
    if len(lc) != 3 or lc[2] not in (0, 1):
        raise SystemExit("led-gpio is not one GPIO")
    # 4.4 requests it GPIOF_OUT_INIT_LOW (with GPIOF_ACTIVE_LOW when flagged), and its gpio_request_one() drives
    # the raw level (drivers/gpio/gpiolib-legacy.c, gpiod_direction_output_raw): the pin is LOW at probe whatever
    # the flag. Active high with "off" is that level here.
    ledg = f"<&{tree.label(lc[0])} {lc[1]} GPIO_ACTIVE_HIGH>"
    ledflag = "GPIO_ACTIVE_LOW" if lc[2] else "GPIO_ACTIVE_HIGH"
    p = "\n\t\t\t\t\t".join(x + ("," if i + 1 < len(pins) else ";") for i, x in enumerate(pins))
    return f"""// SPDX-License-Identifier: (GPL-2.0+ OR MIT)
/*
 * PaperPlane, RK3326 mainline: the {name}'s buttons, sticks, volume keys, backlight and LED.
 * Written by tools/rk3326ml_board.py from the device's 4.4 device tree,
 * {os.path.basename(dtb)} (SHA-256 {sha}), value for value: /odroidgo3-joypad
 * and its pin group, /odroidgo3-keys, /backlight, /arkos4clone-leds. Do not edit: rerun the tool; the
 * kernel build checks this file against the DTB.
 */

/ {{
{chr(10).join(joypad)}

{chr(10).join(keys)}

	arkos4clone-leds {{
		compatible = "gpio-leds";

		/* 4.4: led-gpio flagged {ledflag}; the pin is driven low at probe either way. */
		led-0 {{
			label = "arkos4clone-led";
			gpios = {ledg};
			default-state = "off";
		}};
	}};
}};

&backlight {{
	power-supply = <&vcc_bl>;
	pwms = <&pwm1 0 {pwm[2]} 0>;
	brightness-levels = <
{lv}>;
	default-brightness-level = <{tree.u(bl, "default-brightness-level")[0]}>;
}};

&pinctrl {{
	pp-btns {{
		pp_btn_pins: pp-btn-pins {{
			rockchip,pins = {p}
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
            print(f"{path} is not what tools/rk3326ml_board.py writes from {dtb}", file=sys.stderr)
            return 1
    print(f"{path}: matches {os.path.basename(dtb)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
