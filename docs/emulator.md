# The emulator

`tools/dev emulate` starts a PaperPlane image in QEMU, as an arm64 computer with a device's screen size, chip and
buttons. It runs the image's own programs from an SD card image, so it is for trying the menu, the start-up scripts,
settings and packages without a device. It needs only what [tools/dev](../tools/dev) needs.

```sh
tools/dev emulate --release 0.2.0                     # the published RG35XX SP image
tools/dev emulate --release 0.2.0 --device r36s       # another device
tools/dev emulate --device rg35xx-sp                  # the newest image tools/dev build made
tools/dev emulate --headless --release 0.2.0 --keys "a wait:1000" --screenshot work/shot.png
```

While it runs, from another terminal:

```sh
tools/dev emulate keys "right*2 a"
tools/dev emulate screenshot work/shot.png
tools/dev emulate ssh cat /run/paperplane/stage
tools/dev emulate stop                                # powers it off as the device does
tools/dev emulate reset                               # deletes the emulated card
```

The first run builds the emulator's kernel, once. `tools/dev emulate --help` lists every option.

| Key | Button | Key | Button |
| --- | --- | --- | --- |
| Arrows | D-pad | Enter | Start |
| X | A | Backspace | Select |
| Z | B | Esc | Menu |
| S | X | - and = | Volume |
| A | Y | P | Power |
| Q, W | L1, R1 | 1, 2 | L2, R2 |
| 3, 4 | L3, R3 | F12 | Power off |

F12 and `stop` power it off through the image's own shutdown. Closing the window is like pulling a device's battery.
Each checkout runs one emulator at a time.

On Linux and Windows the window is an ordinary one. A program in a container cannot open one on a Mac, so there the
command opens macOS's own Screen Sharing on the emulator's screen (VNC on 127.0.0.1, port 5905 or `PP_VNC_PORT`, with a
new password each time). It prints the address, so another VNC viewer can be used as well.

## What is the image's and what is not

The image's file is only read. It is copied to `work/emulate/DEVICE/card.img`, a card that takes little room until it is
filled. The first start makes GAMES on it, as on a device. A later image is put on the same card and GAMES stays, until
`reset`.

Nothing in the image is changed for the emulator. Three things come from outside it (`tools/devenv/emulate/`):

- The kernel. The devices' kernels have no drivers for QEMU's machine, so the emulator has its own, from the same Linux
  source. No image ever carries it: it is built in `work/emulate/kernel`, which the image builder does not read.
- The device tree: QEMU's own, with the compatible names of the image's device tree, by which the menu knows the chip.
- A small first program, which makes the gamepad from the keyboard, sends the kernel's log to
  `work/emulate/DEVICE/console.log`, starts the image's SSH server without waiting for Wi-Fi, and then starts the image.

SSH listens on 127.0.0.1 only, port 2222 (`--ssh-port`), with a key made for the emulator in `work/emulate/ssh_key`.

## Another device or chip

A device in `devices/` works without a change here: its screen, its gamepad's name and its button codes come from its
data, and the processor core and the kernel's words from the image. Only a chip with another processor core needs a line
(`CPUS` in `emulate.py`).

## What it cannot show

It says nothing about a device's kernel, drivers, panel, speed, battery, sound, Wi-Fi, Bluetooth or sleep: those need
the device. A panel mounted turned or upside down is shown upright, so the code that turns the picture is not used.
Analog sticks do not move. Games do not start: the image's graphics driver is only for the devices' GPUs, and QEMU has
none of them. An update made in the emulator is written to the other system on the card, but the emulator always starts
the first.
