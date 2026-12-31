# The emulator

`tools/dev emulate` starts a PaperPlane image in QEMU, as an arm64 computer with a device's screen size, chip and
buttons. It runs the image's own programs from an SD card image, games included, so it is for trying the menu, the
emulators and cores, the start-up scripts, settings and packages without a device. It needs only what
[tools/dev](../tools/dev) needs.

```sh
tools/dev emulate --release 0.3.0                     # a published one, of the device built here, else the RG35XX SP
tools/dev emulate --release 0.3.0 --device r36s       # another device
tools/dev emulate --device rg35xx-sp                  # the newest image tools/dev build made
tools/dev emulate --headless --release 0.3.0 --keys "a wait:1000" --screenshot work/shot.png
```

While it runs, from another terminal:

```sh
tools/dev emulate keys "right*2 a"
tools/dev emulate screenshot work/shot.png
tools/dev emulate ssh cat /run/paperplane/stage
tools/dev emulate stop                                # powers it off as the device does
tools/dev emulate reset                               # deletes the emulated card
```

The first run builds the emulator's kernel and graphics driver, once: about 10 minutes on 8 cores. `tools/dev emulate
--help` lists every option.

| Key | Button | Key | Button |
| --- | --- | --- | --- |
| Arrows | D-pad | Enter | Start |
| X | A | Backspace | Select |
| Z | B | Esc | Menu |
| S | X | - and = | Volume |
| A | Y | P | Power |
| Q, W | L1, R1 | 1, 2 | L2, R2 |
| 3, 4 | L3, R3 | F12 | Power off |

These are the device's buttons to the menu and the games, so PaperPlane's own button settings and hotkeys apply: Esc and
Enter together leave a game (Menu+Start). The keys are in one table, `BUTTONS` in `tools/devenv/emulate/emulate.py`.

F12, `stop` and closing the window power it off through the image's own shutdown. Each checkout runs one emulator at a
time.

On Linux and Windows the window is an ordinary one, and the sound comes from the computer's speakers. The volume buttons
show PaperPlane's volume bar but change nothing: they set the devices' sound chips, so use the computer's volume. A
window taller than the desktop shows a part of the screen; F8 opens its menu, with Full screen.

A program in a container cannot open a window on a Mac, so there the command opens macOS's own Screen Sharing on the
emulator's screen (VNC on 127.0.0.1, port 5905 or `PP_VNC_PORT`, with a new password each time), without sound. It prints
the address, so another VNC viewer can be used as well.

## Games

They go where they go on a device's card, in `Roms/SYSTEM` of GAMES (`/mnt/games`), through the running emulator:

```sh
tools/dev emulate ssh "mkdir -p /mnt/games/Roms/gba; cat > /mnt/games/Roms/gba/game.gba" < game.gba
tools/dev emulate stop                                # the menu lists it at the next start
```

They stay on the emulated card, with their saves and states, until `reset`.

No graphics card is needed, and none is used. The time goes into the emulated processor, not into a handheld's few
pixels: a 3D N64 game was no faster on a fast card than without one.

## What is the image's and what is not

The image's file is only read. It is copied to `work/emulate/DEVICE/card.img`, a card that takes little room until it is
filled. The first start makes GAMES on it, as on a device. A later image is put on the same card and GAMES stays, until
`reset`.

Nothing in the image is changed for the emulator. **The graphics driver and the kernel are not the device's.** Four
things come from outside it (`tools/devenv/emulate/`):

- The kernel. The devices' kernels have no drivers for QEMU's machine, so the emulator has its own, from the same Linux
  source. `virtio-gpu.patch` makes QEMU's display a built-in panel to the menu and the games, as a device's is. No image
  ever carries it: it is built in `work/emulate/kernel`, which the image builder does not read.
- The graphics driver, Mesa's `virgl` in place of Panfrost ([below](#the-graphics-driver)).
- The device tree: QEMU's own, with the compatible names of the image's device tree, by which the menu knows the chip.
- A small first program, which makes the gamepad from the keyboard, sends the kernel's log to
  `work/emulate/DEVICE/console.log`, starts the image's SSH server without waiting for Wi-Fi, and then starts the image.

SSH listens on 127.0.0.1 only, port 2222 (`--ssh-port`), with a key made for the emulator in `work/emulate/ssh_key`.

### The graphics driver

| | Device | Emulator |
| --- | --- | --- |
| GPU | Mali-G31, in the chip | QEMU's virtual GPU, drawn by the computer's processor |
| Mesa's driver | Panfrost | virgl |
| Mesa's version and source | `packages/mesa/package.json` | The same |
| Built by | `tools/build_mesa.sh` | `tools/devenv/emulate/build_mesa.sh` |
| Where it is | In the image | `work/emulate/kernel`; laid over the image's when the emulator starts, never in an image |

So the menu, RetroArch, the cores and PPSSPP draw through the same OpenGL ES, EGL and GBM libraries, and only the last
step differs. A wrong picture, a crash or a slow game that comes from Panfrost or the Mali shows only on a device, and
one seen only in the emulator can be virgl's. A change to Mesa or its patches (`packages/mesa/patches`) needs a device:
the emulator does not use them.

## Another device or chip

A device in `devices/` works without a change here: its screen, its gamepad's name and its button codes come from its
data, and the processor core and the kernel's words from the image. Only a chip with another processor core, or of
another maker than Allwinner and Rockchip, needs a line (`CPUS`, `DISPLAY_DRIVERS` in `emulate.py`).

## What it cannot show

It says nothing about a device's kernel, drivers, panel, speed, battery, sound chip, Wi-Fi, Bluetooth or sleep: those
need the device. That a game runs at full speed here, or does not, says nothing about the device, and a fault of the
GPU's driver shows only there. A panel mounted turned or upside down is shown upright, so the code that turns the
picture is not used. There are no analog sticks. As on a device without them, the D-pad is the stick in the systems that
need one, and Menu+A (Esc and X) switches it. An update made in the emulator is written to the other system on the card,
but the emulator always starts the first.
