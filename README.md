<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/readme/logo-dark.svg">
    <img src=".github/readme/logo-light.svg" alt="PaperPlane" height="64">
  </picture>
</p>

<p align="center">
  <a href="#devices">Devices</a> &nbsp;·&nbsp;
  <a href="#features">Features</a> &nbsp;·&nbsp;
  <a href="#build">Build</a> &nbsp;·&nbsp;
  <a href="#flashing">Flashing</a>
</p>

PaperPlane is a fast-booting custom firmware for small Linux handhelds. A Linux 7.2 kernel and a BusyBox `/init` start
a read-only root file system and go straight to one frontend; games run in RetroArch, PSP games in standalone PPSSPP.
The game menu is the PaperPlane menu, maintained in its own repository (`paperplane-menu`). An image without a
frontend boots to a text menu with system information, an input test and logs.

## Boot time

From the SoC's timer start at power-on (boot ROM included) to the menu's first frame:

| Device | Boot loader | Linux to menu | Total |
| --- | --- | --- | --- |
| A10 Mini V4 | 0.8 s | 0.8 s | 1.5-1.6 s |
| R36S V30 | 0.8 s | 0.9 s | 1.7 s |
| Anbernic RG SP | 0.8-0.9 s | 0.7 s | 1.5-1.6 s |
| Anbernic RG34XX | 0.9 s | 0.6 s | 1.5-1.6 s |

## Screenshots

<table>
  <tr>
    <td><img src=".github/readme/screenshots/hangar-grid.png" alt="Hangar - Grid theme"></td>
    <td><img src=".github/readme/screenshots/art-book-next.png" alt="Art Book Next theme"></td>
  </tr>
  <tr>
    <td><img src=".github/readme/screenshots/cart.png" alt="Cart theme"></td>
    <td><img src=".github/readme/screenshots/pixel.png" alt="Pixel theme"></td>
  </tr>
</table>

## Devices

| Device | Chip | Status |
| --- | --- | --- |
| A10 Mini V4 | Rockchip RK3326 | Supported |
| R36S V30 | Rockchip RK3326 | Supported |
| R36S universal | Rockchip RK3326 | Supported |
| R36H Pro Max | Rockchip RK3326 | Supported |
| R36 Plus | Rockchip RK3326 | In testing |
| Anbernic RG SP | Allwinner H700 | Supported |
| Anbernic RG34XX | Allwinner H700 | Supported |
| Anbernic RG40XXH | Allwinner H700 | Supported |
| Anbernic RG28XX | Allwinner H700 | Supported |
| Anbernic RG34XXSP | Allwinner H700 | Supported |
| Anbernic RG35XX Pro | Allwinner H700 | Supported |
| Anbernic RG40XXV | Allwinner H700 | Supported |
| Anbernic RG35XXSP | Allwinner H700 | Supported |
| Anbernic RG35XX Plus | Allwinner H700 | Supported |
| Anbernic RG35XXH | Allwinner H700 | Supported |
| Anbernic RG CubeXX | Allwinner H700 | Supported |
| Miyoo Flip | Rockchip RK3566 | Planned |

R36S universal is for genuine R36S boards with Panel 4 (V12 Panel 4, V21, V22, R36XX, D3, R36H V20 and V21). Panel 0
boards and clones are not supported; on a clone (a different power map) its image can damage the device.

ROMs and BIOS files are not included. Games go in `Roms/` on the `GAMES` partition, a folder for each system with
ES-DE's name (`gba`, `psx`, `megadrive`). BIOS files go in `Bios/`. `README.txt` on `GAMES` lists the folders and files.

## Features

- Power-on to menu in under 2 seconds
- Sleep and wake (suspend to RAM)
- Resume into the last game
- Wi-Fi, SSH and file transfer
- Tailscale and Syncthing, off until switched on
- Bluetooth controllers and HDMI output with sound (H700)
- PortMaster, installed from Settings
- Box art and video previews, and a screensaver of the games' clips; list, grid and Art Book Next themes; dark and
  light backgrounds

## Tailscale and Syncthing

Both are off until switched on in Settings > Network. They run while Wi-Fi is connected and are paused during games.

- **Tailscale:** sign in with the QR code on Settings > Network > Tailscale, or put an auth key in
  `PaperPlane/tailscale/authkey` on `GAMES`. Turn off key expiry for the handheld in Tailscale's admin console. SSH
  works over the tailnet.
- **Syncthing:** the web page's address is on Settings > Network > Syncthing > Web page; over Tailscale the tailnet
  address works too. User `paperplane`, password `paperplane`: change it on the web page. Folders a computer shares
  appear on Folders as New.

## Technical overview

| | RK3326 | Allwinner H700 |
| --- | --- | --- |
| Kernel | Mainline Linux 7.2 | Mainline Linux 7.2 |
| Boot loader | U-Boot 2026.01, rkbin BL31 | U-Boot 2026.01, TF-A 2.12 |
| GPU | Mali-G31, Mesa 26.2 Panfrost | Mali-G31, Mesa 26.2 Panfrost |
| Wi-Fi and Bluetooth | RTL8188FU or RTL8188EUS (Wi-Fi) | RTL8821CS (Wi-Fi and Bluetooth) |

- **Graphics:** OpenGL ES 3.1 through EGL and GBM on DRM/KMS, no X11 or Wayland. Desktop OpenGL through glvnd for
  Ports.
- **System:** a static BusyBox `/init`, a read-only ext4 root and a FAT32 `GAMES` partition. RetroArch, the cores and
  Ports use glibc 2.41 from Debian 13; PaperPlane's own programs are static musl binaries.
- **Emulation:** RetroArch 1.22.2 on KMS with 14 libretro cores, the same set on every device.
- **PSP:** standalone PPSSPP (SDL3, KMS) by default, on the device's screen and the TV; RetroArch's PPSSPP core in
  Settings > PSP emulator.
- **Services:** wpa_supplicant, Dropbear, BlueZ, Tailscale, Syncthing.
- **Build:** 503 upstream files pinned by URL and SHA-256, built in Docker containers with no network access. Lock
  files record the expected hash of every package and are checked on each rebuild.

## Build

The developer documentation is in [`docs/`](docs/README.md), and how to contribute in
[`CONTRIBUTING.md`](CONTRIBUTING.md).

The steps are the same on Linux, Windows and macOS: every tool runs in a container, so Linux needs only Docker and git,
Windows only WSL2, and a Mac only Docker Desktop and git. [`docs/development.md`](docs/development.md) goes from
nothing to a built image; on Windows its script `dev.ps1` replaces the first three lines.

```sh
git clone https://github.com/PaperPlaneOS/paperplane.git
git clone https://github.com/PaperPlaneOS/paperplane-menu.git
cd paperplane
tools/dev check               # what is missing on this computer
tools/dev build rg35xx-sp     # one device's image, in work/images-rg35xx-sp/
tools/dev emulate             # that image in an emulator
```

The first build compiles everything: about 2 hours on a desktop with 8 cores, about 5 on a laptop with 4. A later one
takes about ten minutes on the desktop, and `tools/dev push` puts a single change onto a running device or emulator in less.

Each build runs in a container without network access. Keep both repositories side by side, or set `PAPERPLANE_MENU`.
[`docs/building.md`](docs/building.md) describes the steps behind these commands, the build of a release, and how to
run them without `tools/dev`.

## Layout

| Path | Contents |
| --- | --- |
| `devices/` | Per-device data, device trees and default loader and kernel |
| `chips/` | Per-chip data, kernel and boot loader recipes |
| `packages/` | Package recipes and patches |
| `system/` | The root file system's own files and services |
| `image/` | The image builder |
| `sdk/` | Build environments |
| `prebuilt/` | Binary files with no source, listed in `PREBUILT.json` |
| `manifest/`, `locks/`, `schema/` | Pinned inputs, expected output hashes, data schemas |
| `tools/` | Build, download and inspection tools |
| `tests/` | Host tests |

## Test

```sh
tools/dev test fast
tools/dev test full
```

## Flashing

Writing an image erases the card.

1. Check the image: `shasum -a 256 -c <image>.img.sha256`.
2. Write it to a card of at least 8 GB with balenaEtcher or Raspberry Pi Imager.
3. Insert the card in the device's boot slot, with no other card, and power on with a charged battery.
4. The first start shows "Preparing card..." while it creates the `GAMES` partition. Copy games to `GAMES` after that.
5. PaperPlane detects the screen automatically. If the picture is missing or wrong, hold Volume Down while you power
   on, for a few seconds. The setting is kept; do the same again to switch back.

## Licence

PaperPlane is licensed under GPL-3.0-or-later; see `LICENSE`. Its changes to GPL-2.0 projects keep their GPL-2.0 terms:
the Linux kernel patches and device trees (each as its header states), the U-Boot changes, and the boot control tool
`ppbootctl`, which shares its record code with U-Boot (GPL-2.0-only, `LICENSES/GPL-2.0-only.txt`). Patches and build
configurations for other projects follow those projects' licences. Third-party components and their licences are listed
in `THIRD_PARTY.md`; every upstream file is pinned by URL and SHA-256 (`python3 -I tools/fetch.py list`). The Snes9x,
PicoDrive, FinalBurn Neo, ParaLLEl N64 and PUAE 2021 cores and the Art Book Next theme are for non-commercial use only;
the menu's `PP_NONCOMMERCIAL=0` builds images without them.
