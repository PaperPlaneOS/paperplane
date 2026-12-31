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
tools/dev emulate --background --release 0.3.0        # for scripts: returns when the menu is drawn, and runs on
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

| Button | Key | Controller |
| --- | --- | --- |
| D-pad | Arrows | D-pad, left stick |
| A | X | Right button (B on an Xbox controller) |
| B | Z | Lower button (A) |
| X | S | Upper button (Y) |
| Y | A | Left button (X) |
| L1, L2 | Q, 1 | Left shoulder button, left trigger |
| R1, R2 | W, 2 | Right shoulder button, right trigger |
| L3, R3 | 3, 4 | Stick clicks |
| Select, Start | Backspace, Enter | Back, Start |
| Menu | Esc | Guide; also the right stick's click if the device has no R3 |
| Volume | - and = | |
| Power | P | |
| Map keys and buttons | F10 | |
| Power off | F12 | |

These are the device's buttons to the menu and the games, so PaperPlane's own button settings and hotkeys apply: Esc and
Enter together leave a game (Menu+Start). The defaults are in one table, `BUTTONS` in
`tools/devenv/emulate/controls.py`.

### Mapping keys and controllers

A button is down while any of its keys or controller inputs is held. F10 asks for one button after the other: press what
should be it, or hold anything to skip. A new key replaces the button's old keys and leaves the controller's inputs, and
the other way round; after F9 it is added instead. F10 again saves. This screen belongs to the emulator: it is in no image,
and changes nothing on a device.

The choice is in `work/emulate/input.conf`, for every emulated device, and can be edited while no emulator runs. Delete it
for the defaults:

```
a = key:x key:space pad:east
menu = key:esc pad:guide pad:l3
```

The names after `pad:` are `south east north west` (the four buttons by their place, as makers print other letters on
them), `l1 r1 l2 r2 l3 r3 back start guide`, `dpup` to `dpright`, and `lsup` to `rsright` for the sticks. A key has X's
name in small letters.

| Computer | Controllers |
| --- | --- |
| Linux | Those Linux has as a gamepad: Xbox, PlayStation, Nintendo, 8BitDo and others. Tested with a virtual one only |
| Windows | Those that work as an Xbox controller (XInput). WSL has no driver for controllers, so `xinput.ps1` reads them in Windows. A PlayStation or Switch controller needs a program that makes it one |
| macOS | None yet: the keyboard only |

A controller can be connected at any time, and works also while another window has the keyboard. Windows may open its Game
Bar for the guide button (Settings, Gaming, Game Bar).

`tools/dev emulate pad "dpdown*3 east back+start:500"` presses the buttons of a virtual controller, through the mapping.
With `keys`, the buttons are the device's own and the mapping plays no part.

F12, `stop` and closing the window power it off through the image's own shutdown. Each checkout runs one emulator at a
time.

On Linux and Windows the window is an ordinary one, and the sound comes from the computer's speakers. The volume buttons
show PaperPlane's volume bar but change nothing: they set the devices' sound chips, so use the computer's volume. On a
desktop too small for the device's screen it fills the desktop; F8 opens its menu, with Full screen. A window that stays black
on Windows, with `[WARN:COPY MODE]` in its title, is a fault of WSL's display: `wsl --shutdown` and another start end it.

A program in a container cannot open a window on a Mac, so there the command opens macOS's own Screen Sharing on the
emulator's screen (VNC on 127.0.0.1, port 5905 or `PP_VNC_PORT`, with a new password each time), without sound. It prints
the address, so another VNC viewer can be used as well.

## Games

They go where they go on a device's card, in `Roms/SYSTEM` of GAMES (`/mnt/games`), through the running emulator:

```sh
tools/dev emulate ssh "mkdir -p /mnt/games/Roms/gba; cat > /mnt/games/Roms/gba/game.gba" < game.gba
tools/dev emulate stop                                # the menu lists it at the next start
```

A whole folder at once, here every file in `~/roms/gba`:

```sh
tar -C ~/roms/gba -c . | tools/dev emulate ssh "mkdir -p /mnt/games/Roms/gba; tar -C /mnt/games/Roms/gba -xo"
```

In WSL, a folder of Windows is under `/mnt`: `C:\Games` is `/mnt/c/Games`. The card holds about 5 GB of games;
`reset`, then `--card 32` at the next start, makes a bigger one.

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
GPU's driver shows only there. Its display has a hardware cursor, and a device's may not, so a program that fails on the
cursor can run here. A panel mounted turned or upside down is shown upright, so the code that turns the
picture is not used. There are no analog sticks. As on a device without them, the D-pad is the stick in the systems that
need one, and Menu+A (Esc and X) switches it. The menu shows no Wi-Fi, but programs reach the internet through the
computer. An update made in the emulator is written to the other system on the card,
but the emulator always starts the first.
