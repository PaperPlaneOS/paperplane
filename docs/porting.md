# Porting

A new device of a supported chip, the RK3326 or the H700, is added as data: a device folder, its pins, its device
trees and the tests that list devices by name. It adds no image build code and no test image class. A device of
another chip needs a new boot module in `image/boot/` and a kernel and boot loader recipe of its own, and is not
covered here.

## Step by step

The commands for a new H700 device, `rg-new`, that is closest to the RG40XXV. They work on Linux, Windows and macOS
([development.md](development.md)). The sections after this one say where the values come from.

1. **Copy the closest device**, its pins and its lock, and put the new name everywhere:

   ```sh
   cp -r devices/rg40xxv devices/rg-new
   for d in manifest locks/manifest; do
     sed 's/rg40xxv/rg-new/g' $d/rg40xxv-image-inputs.json > $d/rg-new-image-inputs.json
   done
   cd devices/rg-new/dts && for f in *; do mv "$f" "$(echo "$f" | sed 's/rg40xxv/rg-new/')"; done && cd -
   sed -i.bak 's/rg40xxv/rg-new/g' devices/rg-new/*.json devices/rg-new/dts/*
   rm devices/rg-new/*.bak devices/rg-new/dts/*.bak
   ```

2. **Fill in what differs**: the names, the screen, the buttons, the memory voltage and the capabilities in
   `device.json`, the wiring in `dts/`, the panel in `panels/` ([The device folder](#the-device-folder),
   [H700 devices](#h700-devices)). In `default.json` the pair is a `candidate` and `default` is `null`, as nothing
   has started on the device yet.
3. **Name its lock** in `SPEC` in `tools/locks.py`: a line as the other devices have.
4. **Check the data**: `tools/dev run python3 -I tools/device_facts.py rg-new`.
5. **Build its device trees**: `tools/dev run tools/build_kernel.sh h700 h1`. The kernel takes every folder of
   `devices/`. The end of the output lists each tree with its hash: `= pin` for the others, `NOT the pin` for the new
   ones once they differ from the copy. Put the new hashes (`sha256sum work/kernel-build/h700/h1/rg-new*.dtb`) into
   `locks/manifest/rg-new-image-inputs.json`. The other devices' must not have changed.
6. **Start the text menu in the emulator.** It needs nothing from the menu's repository, so it shows first whether the
   data is right:

   ```sh
   tools/dev build rg-new diag
   tools/dev emulate --device rg-new
   ```

7. **Add it to the menu's repository** (H700 only; the RK3326 devices share one frontend), in three places:
   `frontend/chips/h700.json` (`devices`; the entry needs `values`, which may be `{}`, and `like` takes another device's
   buttons, but only of one without a `like` of its own), `scripts/make_frontend.py` (its folder and model name) and `SCREENS` in `scripts/build_previews.py`.
8. **Start the menu**: `tools/dev build rg-new`, then `tools/dev emulate --device rg-new`. Press every button.
9. **Add it to the tests that list devices** ([below](#tests-that-list-devices)), then `tools/dev test fast`.
10. **Start it on the device** ([Testing on the device](#testing-on-the-device)). The emulator shows the screen's size,
    the menu, the buttons' codes and the start-up scripts. It says nothing about the device's kernel, tree, panel,
    sound, Wi-Fi or sleep. From the first start with Wi-Fi on, `tools/dev push` replaces single packages.

An RK3326 device has its tree with the chip's instead ([RK3326 devices](#rk3326-devices)), and needs no step 7 unless
its screen has a size no other RK3326 device has.

## Device facts

Every value comes from a source that can be named: the device's own device tree, its stock firmware, published
source code at a known version, or a boot record from the device. A value that cannot be traced to a source is not
used. Downloaded firmware is read as data only, never run on the host.

Code from other open-source projects may be used where its licence allows, with its source and licence recorded in
`THIRD_PARTY.md`.

## The device folder

| Path | Contents |
| --- | --- |
| `devices/<name>/device.json` | The device's `format` (2), `chip`, `name` (shown on the About page), `title` (the text menu's title), `pins`, and only the values in which the device differs from its chip's `device_defaults` |
| `devices/<name>/default.json` | The device's default boot loader, kernel and device tree, or a candidate before any boot ([devices.md](devices.md)) |
| `devices/<name>/dts/` | H700 only: the device's Linux device trees, `sun50i-h700-pp-<tree>.dts` |
| `devices/<name>/panels/`, `devices/<name>/firmware/panels/` | H700 only: each panel's description and its init table |
| `devices/<name>/hooks.sh` | Optional: shell functions `pp_dev_<what>` for what no value can express |
| `manifest/<name>-image-inputs.json` | The device's part of the image pins: its folder and files, its device trees and their pairings, the image name prefix |
| `locks/manifest/<name>-image-inputs.json` | The expected hashes of the device's built outputs |

Start from the closest supported device of the same chip: copy its pins file, set `device.path` to
`devices/<name>`, list the files the build reads in `device.files`, replace every pin that is the device's own, and
name the file in `device.json`. `tools/build_image.py` refuses a device without its own pins file and a pins file
whose `device.path` is another device's.

## Device data

`image/devicedata.py` merges `device.json` over the chip's `device_defaults` in `chips/<chip>/chip.json` (objects
key by key; `null` removes the chip's value) and checks both the file and the result against
`schema/device.schema.json`. Everything the builder derives from the device comes from that merged view: the
device facts file, the kernel arguments, Wi-Fi and Bluetooth.

- The panel's size, `display.width_px` and `display.height_px`, is required. The builder writes it to the kernel
  command line as `pp_screen=WxH` and checks it against the panel timing in the device tree or panel table.
- `capabilities` states whether the device has a lid, analogue sticks, a rumble motor, HDMI output and the like.
  State each one; none is inferred from the hardware.
- `input` holds the key codes the system scripts use, such as `input.select_code` and `input.start_code`.
- `wireless` describes the Wi-Fi chip and its host, when they differ from the chip's.

`python3 -I tools/device_facts.py <name>` prints the facts the device's image receives in `/etc/paperplane-device`.

A value holds no prose. The reason for a value and its source go in the device tree's comments, the commit message
or `THIRD_PARTY.md`.

## RK3326 devices

The device's Linux tree is kept with the chip's trees: `chips/rk3326/kernel/dts/rk3326-pp-<name>-g7.dts`, with its
`-board.dtsi` and `-panel.dtsi`, and its name is added to the trees of the current kernel in
`chips/rk3326/kernel/kernels.json`. Every RK3326 device uses the same mainline U-Boot build.

The panel's pixel clock must be a whole number of MHz: the RK3326's video PLL is exact only in integer mode, and a
clock it cannot make exactly shows a picture at boot but none after a wake from sleep. For another refresh rate,
keep the clock and change the porches.

The panel's init commands and waits are the `panel_description` lines of the `-panel.dtsi`. The `delays` are the power,
reset, init and enable waits in ms; a command's own `wait` is hex. Vendor lists often wait longer than the controller
needs, at the start and at every wake. Where its datasheet allows it, end the list with exit-sleep, a 10 ms wait and
display-on, and give the rest of the 120 ms power-up to the enable wait: it runs with the video on and the light off.

If the panel is mounted rotated, `display.rotation_degrees` (0 or 180) sets the console and frontend rotation.

## H700 devices

Every H700 device shares one kernel, one boot loader, one set of kernel arguments and one system configuration.
Only what the board wires differently is per device: its device trees, panels, the memory voltage of each memory
type (`memory.vdd_dram_mv`), keys, sticks, lid, LEDs and rumble. A per-device value that duplicates a chip value
needs a source showing that the chip value is wrong for the board.

A new model's tree starts from the device tree of the closest supported board, or from a published tree for the
model, wrapped in PaperPlane's tree `devices/<name>/dts/sun50i-h700-pp-<name>-hdmi-wifi-gpu.dts`. The wrapper sets fixed MMC names, the memory voltage,
the SD timing, HDMI with its sound, the Wi-Fi host and the GPU operating points, from the chip's includes in
`chips/h700/kernel/dts/`. The file's header names its source. Compare the wrapper
with the existing devices' wrappers; node names can differ between boards.

Every driver the tree names must exist in the shared kernel `h1`, built in or as a module. A node without a driver
does nothing and reports no error. A missing driver is a change to the shared kernel, or the node is left out and
the feature stays off.

`tools/build_kernel.sh h700 h1` builds every H700 device's trees; a new tree is built first, then pinned in the
device's lock.

A model built with two panels declares both in `display.panels`, each with its init table, its tree and the level
`pe6` at which the boot loader recognises it. `tools/make_panel_h700.py` makes an init table from its description
and shows the values of an existing table. End the list with exit-sleep, a 10 ms wait and display-on, and give a
"backlight" wait of 0: one 120 ms wait then covers the panel's power-up, at the start and at every wake. Tables from
other projects usually wait twice.

A panel mounted a quarter turn (the RG28XX's 480 x 640 panel) keeps its own size in `display`; its init table's
rotation becomes the connector's "panel orientation", from which the menu, RetroArch and SDL turn the picture to a
640 x 480 screen. The builder also writes the table's rotation to the kernel command line as `pp_rotate=270` (or
`90`): the menu takes it for its first frame, before the kernel can answer for the connector, and checks it against
the connector afterwards. HDMI is never turned.

## Tests that list devices

A new device needs its line in:

- `tests/unit/test_device_data.py` `DEVICES`;
- `tests/unit/test_repo.py` `MakeImage`, which runs `tools/make_image.sh` for every device (add the device to the
  script's help too);
- `tests/unit/test_kernels.py`, for the device's trees and its default against the kernel's pins;
- the tests that loop over the devices of a chip, such as `tests/integration/test_boot_speed.py` (RK3326) and
  `tests/integration/test_rg34xx.py` (H700);
- `tests/kits/testlog/kit.json` (RK3326) or a `tests/kits/tester-<name>/kit.json` of its own (H700);
- in the menu's repository, for an H700 device, `tests/test_h700_package.py`, `tests/test_menu.py` and
  `tests/suites.json`.

## Testing on the device

The first images of a device are test images with a candidate pair ([testing.md](testing.md#test-images)). A test
boot writes a record to `GAMES/PaperPlane/logs/` with the kernel log, the start-up times, the input devices, the
regulators and the frontend's log. On the H700, a kit can boot a sequence of entries, one per boot, and its
`README.txt` says what to do at each one.

Check on the device, from the records where possible:

- the picture at boot and after a wake from sleep, its position and its refresh rate;
- every key, with the input test of the text menu or the menu's Input test (a device tree's key labels can be
  wrong);
- sleep and wake, from the menu and with the lid if there is one;
- sound on the speaker and the headphone jack, and HDMI where present;
- Wi-Fi, and Bluetooth on the H700;
- charging, the battery level and power-off;
- the boot time, which must not grow.

When the records confirm the candidate, it becomes the device's `default` in `default.json`.
