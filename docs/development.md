# Developing on Linux, Windows and macOS

`tools/dev` builds, tests and tries PaperPlane, with the same commands on every computer. Every tool it needs is in a
container, so Linux and a Mac need only git and Docker, and Windows only WSL.

1. Set the computer up, once: [Linux](#linux), [Windows](#windows) or [macOS](#macos).
2. Build an image, once: [Building](#building). It takes hours the first time and minutes after that
   ([How long it takes](#how-long-it-takes)).
3. Then work as in [From a change to a pull request](#from-a-change-to-a-pull-request).

A device that PaperPlane does not have yet: [Adding a device](#adding-a-device).

Nothing has to be chosen for the kind of processor: `tools/dev` finds out by itself. PaperPlane's programs are built in
arm64 containers. An arm64 computer runs those directly. An x86-64 computer emulates them, with the compiler itself
exchanged for the same version built for x86-64, whose output is the same byte for byte.

## What is supported

| | |
| --- | --- |
| Linux, x86-64 | Yes |
| Windows 11, x86-64 | Yes, with WSL 2.4.4 or later |
| macOS, Apple silicon | Expected to work with Docker Desktop. Tried only on a stand-in with a Mac's shell and tools, not yet on a Mac |
| Linux on arm64, Windows on Arm, a Mac with an Intel processor | Expected to work, but not tried |
| WSL 1, a checkout on a Windows drive (`/mnt/c`), a path with spaces | No: `tools/dev` says so and stops |
| Docker Desktop on Windows or Linux | Not tried. The Windows setup below does not use it |

Disk: 30 GB free for a first build of one device (measured: 22 GB with the WSL distro itself),
80 GB for every device and the tests. Memory: 8 GB, for the tests 16 GB.

## Linux

1. Install git and Docker Engine ([docs.docker.com](https://docs.docker.com/engine/install/); on Debian and Ubuntu
   `sudo apt install git docker.io docker-buildx`), and let your user run it: `sudo usermod -aG docker $USER`, then
   log out and in. A member of the `docker` group has root's rights on the computer.
2. Clone both repositories side by side:

   ```sh
   git clone https://github.com/PaperPlaneOS/paperplane.git
   git clone https://github.com/PaperPlaneOS/paperplane-menu.git
   cd paperplane
   ```

3. `tools/dev check` names everything that is missing, each with its fix. It changes nothing. The other commands look
   first too, and stop at what is missing.

## Windows

`tools\dev.ps1` makes a WSL distro of its own, named `PaperPlane`, with Docker and both checkouts in it, and passes
every other command to `tools/dev` there. It installs nothing on Windows but WSL itself, and asks before it does. Your
other distros and the default one stay as they are.

1. In PowerShell, download the script:

   ```powershell
   curl.exe -LO https://raw.githubusercontent.com/PaperPlaneOS/paperplane/main/tools/dev.ps1
   ```

2. Make the distro. If WSL is missing, the script offers to install it, and Windows needs a restart before a second run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File dev.ps1 setup
   ```

3. Every command below is then `powershell -ExecutionPolicy Bypass -File dev.ps1 COMMAND`, for example
   `... dev.ps1 build rg35xx-sp`.

The checkouts are in the distro, in the folder `src` of your home. `dev.ps1 shell` opens a shell in the container there;
Explorer shows the files under `\\wsl.localhost\PaperPlane`. `dev.ps1 remove` deletes the distro with everything in
it.

To use a distro you already have instead, follow the Linux steps in it, with the checkouts in its own file system.

### What WSL does differently

- **Do not start or stop another WSL distro during a build.** All distros share one kernel. When a distro with systemd
  starts or stops, also when it stops by itself because nothing uses it, systemd clears the kernel's list of emulated
  programs, and the arm64 programs of a running build fail with `Exec format error`. While a command runs, `tools/dev`
  puts the entry back within a fraction of a second and prints when it was lost, and `tools/dev build` runs the step
  again. A program that starts in that moment still fails, so a test or a command of your own may have to be run again.
  The distro `dev.ps1` makes does not clear the list itself, except once, at its first start.
- **WSL stops a distro that nothing uses**, with its background work. A `tools/dev` command keeps it running until the
  command ends, so leave the window open.
- **All distros share one network and one firewall.** When a Docker daemon starts, it deletes the firewall rules of a
  daemon in another distro, whose containers then have no network until it restarts. The Docker of the distro
  `dev.ps1` makes writes no rules of that kind and has a bridge of its own (`ppdev0`, 172.29.213.1/24), so it can run
  beside another. In a distro you set up yourself, run only one Docker daemon at a time.

## macOS

1. Install [Docker Desktop](https://docs.docker.com/desktop/setup/install/mac-install/) and open it. In its Settings,
   under Resources, give it at least 8 GB of memory and 60 GB of disk.
2. Install git with Apple's command line tools: `xcode-select --install`.
3. Clone both repositories side by side, inside your home folder, which Docker Desktop shares with containers:

   ```sh
   git clone https://github.com/PaperPlaneOS/paperplane.git
   git clone https://github.com/PaperPlaneOS/paperplane-menu.git
   cd paperplane
   ```

4. `tools/dev check` names everything that is missing, each with its fix. It changes nothing. The other commands look
   first too, and stop at what is missing.

Nothing from Homebrew is needed. [building.md](building.md#requirements) lists what the build needs without `tools/dev`.

## From a change to a pull request

An example with the RG35XX SP. On Windows, put `powershell -ExecutionPolicy Bypass -File dev.ps1` in place of
`tools/dev`, or open the distro with `wsl -d PaperPlane` and work there as on Linux.

**1. Start from an image.** Built once, or a published one, which needs no build at all:

```sh
tools/dev build rg35xx-sp                # or skip this and use --release below
```

**2. Start it in the emulator** and leave it running ([how to put games on it](emulator.md#games)). The keyboard and any game controller are the gamepad, both at once. The first start
builds the emulator's own kernel and graphics driver, once.

```sh
tools/dev emulate --device rg35xx-sp     # the image just built
tools/dev emulate --release 0.3.0        # or a published one
```

The defaults, on every computer and for every device:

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

F10 in the window changes them for you. That screen belongs to the emulator: it is in no image, and changes nothing on a
device. The defaults live in one table, `BUTTONS` in
`tools/devenv/emulate/controls.py`. The device's own button codes come from `input.gamepad` in its data (`chips/CHIP/chip.json`, `devices/DEVICE/device.json`). What a button does
in a game is PaperPlane's, as on a device. In the menu's repository, `frontend/chips/CHIP.json` has RetroArch's buttons
and `scripts/render_frontend.py` the hotkeys. A player changes the hotkeys in the menu's Hotkeys settings. Esc
and Enter together (Menu+Start) leave a game. More in [emulator.md](emulator.md).

**3. Change something, and push it into the emulator** from another terminal. This is the short way round: only what
changed is built, and no image.

```sh
tools/dev push system/lib/paperplane/fatrepair.sh --to 127.0.0.1:2222   # a file of system/
tools/dev push pp-menu --to 127.0.0.1:2222                              # the menu, after a change to ../paperplane-menu
tools/dev push --undo --to 127.0.0.1:2222                               # back to the image
```

The menu restarts at once. The rest takes effect at the next start: `tools/dev emulate stop`, then step 2 again. The
card keeps pushed files and [games](emulator.md#games) between starts. The emulator has a
[graphics driver of its own](emulator.md#the-graphics-driver), so a change to Mesa cannot be tried in it. Speed,
drivers, Wi-Fi and sleep need a real device ([emulator.md](emulator.md#what-it-cannot-show)).

**4. Look at it on the other devices.** Screens differ from 640 x 480 to 1024 x 768, so a change to the menu needs
this. One emulator runs at a time:

```sh
tools/dev emulate stop
tools/dev emulate --device rgcubexx --release 0.3.0                     # 720 x 720
tools/dev emulate --headless --device r36h-promax --release 0.3.0 --keys "a wait:1000" --screenshot work/shot.png
```

A published image does not have the change: push it again, or build that device's image, which reuses everything
built for the chip. `tools/dev build --all` builds every device.

**5. Try it on a real device** of any supported model. Turn on Wi-Fi and SSH in its Settings, which show the address:

```sh
export PP_PUSH_HOST=192.0.2.10                                          # the device's address
tools/dev push --dry-run libretro-mgba                                  # what would be replaced
tools/dev push libretro-mgba                                            # builds it if needed, then swaps its files
tools/dev push --undo
```

[push.md](push.md) lists what can be pushed. A kernel, a boot loader or Debian's libraries come only with an image,
written to a card ([README](../README.md#flashing)). On Windows, the image is in Explorer under
`\\wsl.localhost\PaperPlane`; write it with balenaEtcher or Raspberry Pi Imager.

**6. Run the tests**: the fast tier after each change, the full tier before a pull request.

```sh
tools/dev test fast --repo paperplane --only test_fat_repair            # one test
tools/dev test fast
tools/dev test full
```

`KNOWN` failures are the emulation's; a `NEW` one is the change's or needs a look ([Testing](#testing)).

**7. Open the pull request**, one for each repository ([CONTRIBUTING.md](../CONTRIBUTING.md)). Say on which devices the
change was tried, and which only in the emulator.

## Building

```sh
tools/dev build rg35xx-sp            # one device, with the menu
tools/dev build rg35xx-sp diag       # the text menu only
tools/dev build --all                # every folder of devices/
tools/dev build --inputs rg35xx-sp   # what the image needs, but no image
tools/dev build --list               # the devices
```

The command builds each input that is missing, in the order of [`tools/prepare_tests.py`](../tools/prepare_tests.py),
then the menu's parts, then the image with `tools/make_image.sh`, whose options it takes
([building.md](building.md#one-image)). The image is in `work/images-<device>/`, each step's log in
`work/dev-build/`. A device that has only a candidate in its `default.json` is built with `--candidate`, and the
command says so.

At the end it says how the kernels, loaders, Mesa and packages compare with their locks: each must be byte for byte
the locked build, on every kind of computer. An image is not the release's image without the ScreenScraper key, as the
menu is then built without the Scraper ([building.md](building.md#licensing-options)). Put the key's file in
`~/.config/paperplane/`; the container reads that folder.

`JOBS=N` sets how many compilers run at once. Two builds at a time do not work, even from two checkouts: the menu's
build containers have fixed names. `PP_CROSS=0` leaves the x86-64 compiler out, to compare. `tools/dev run
COMMAND` runs any command of the other pages in the container, for example `tools/dev run python3 -I tools/pkg.py
check`, and `tools/dev shell` opens a shell there.

## How long it takes

The first build is long, as the kernel, Mesa, RetroArch and the cores are all compiled. After it, only what changed is
built. Both chips' inputs are needed for the tests and for `--all`; for one device only its chip's.

Measured on two x86-64 computers:

- **8 cores**: a desktop with an AMD Ryzen 7 7700X (8 cores, 16 threads), 64 GB of memory, Windows 11 with WSL, which
  had half of the memory. It did other work as well.
- **4 cores**: a laptop with an Intel Core i7-1065G7 (4 cores, 8 threads), 16 GB of memory, Pop!_OS, with `JOBS=6`.

| | 8 cores | 4 cores |
| --- | --- | --- |
| **The first build of one device**, from nothing | 1 h 55 min | 4 h 49 min |
| `tools/dev build` of it again, whatever changed in `system/` or the menu | 9 min | 15 min |
| The menu's programs: `tools/dev push pp-menu` | 5 min | not measured |
| RetroArch after a change to its recipe: `tools/dev push retroarch` | 1 min | 4 min |
| One core, the same way: `tools/dev push libretro-mgba` | 30 s | 1 min |
| A file of `system/`: `tools/dev push system/...` | A few seconds | A few seconds |
| The first `tools/dev test`: builds what the tests read, also for the RK3326 | About 1 h | 5 h |
| Starting an image in the emulator | 5 to 10 s | 5 s |

So a new image is needed only at the end: most of its time is the menu's own clean build. A change to a kernel, a boot
loader or Mesa costs that part's time below.

The parts of a first build:

| Part | 8 cores | 4 cores |
| --- | --- | --- |
| The dev container's image, once | 3 min | 5 min |
| Debian library sets | 3 min | 9 min |
| H700 kernel | 9 min | 40 min |
| H700 boot loader | 7 min | 14 min |
| Mesa for the H700, built twice and compared | 19 min | 50 min |
| The ports and their libraries | 14 min | 38 min |
| The H700's packages: RetroArch, the cores, PPSSPP and the tools | 33 min | 1 h 36 min |
| RK3326 kernel, for an RK3326 device | 7 min | 44 min |
| The menu, and an image from finished inputs | 10 min | 36 min |

Most of this is the compiler, which runs without emulation. With `PP_CROSS=0` it is emulated too, and the H700 kernel
alone takes 68 minutes on the 8 cores.

## Testing

```sh
tools/dev test                  # the fast tier of both repositories
tools/dev test full             # the full tier of both
tools/dev test full --repo paperplane --only test_wifi,test_xfer
```

What the tests read is built first if it is missing or no longer the pinned build: both chips' kernels, loaders and
packages and the menu's parts, which takes hours the first time. `tools/dev test prepare` does only that. The options
are those of `tools/run_suites.py` ([testing.md](testing.md)). A few tests fail under emulation because of the
emulator, not of PaperPlane. They are listed with their causes in
[`tools/devenv/known-failures.json`](../tools/devenv/known-failures.json). The command still runs and prints them, as
`KNOWN`, and fails only on a failure that is not listed or that has another cause. Time limits are six times as long on
an x86-64 computer; the timing jobs still need a computer with nothing else to do.

## Adding a device

A new device of a supported chip is data. `tools/dev` has no list of devices: `build`, `emulate`, `push` and `--all`
know it as soon as its folder is in `devices/`. [porting.md](porting.md#step-by-step) goes through
it command by command, from a copy of the closest device to its first start in the emulator and on the device.

## Cleaning up

`tools/dev clean` lists what was made with its size, asks, and removes it: `work/`, `dist/`, the menu's `out/`, the
compiler for x86-64, and the Docker images of the build. The caches in `~/.cache/paperplane` stay (downloads, packages,
releases, the devices' host keys), unless `--cache` is given. Docker's own build cache also stays and can be the largest
part: `docker builder prune` empties it, for other projects as well.

## How it works

| File | Purpose |
| --- | --- |
| `tools/dev`, `tools/dev.ps1` | The commands; the second passes them on from Windows |
| `tools/devenv/Dockerfile` | The tools, pinned by version or hash: Debian 13, mke2fs, mtools, FreeType and Python |
| `tools/devenv/lib.sh` | The container's image, its mounts and the arm64 emulation |
| `tools/devenv/cross/` | On x86-64: puts the compiler built for x86-64 into the build containers |
| `tools/devenv/host-<command>.sh`, `cmd-<command>.sh` | A command that runs on the computer, or in the container |

The container starts the SDK containers through the computer's Docker, so it is given Docker's socket: a script run in
it can do anything there, as every member of the `docker` group can. The checkouts have the same path inside and
outside, and files it makes belong to your user, also after Ctrl-C, which stops the build containers as well. mtools is
built with two added lines, so that an image's `BOOT` partition has the bytes of the releases, which are made on a Mac;
the Dockerfile says what they change.