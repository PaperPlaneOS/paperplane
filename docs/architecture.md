# Architecture

PaperPlane is a system image for handhelds built on two chips, the Rockchip RK3326 and the Allwinner H700. Both
families share one card layout, one root file system design and one image builder; what differs per chip is the
boot loader and the kernel. The repository's layout is listed in the [README](../README.md#layout).

## Boot chain

The RK3326 devices start as follows:

1. The boot ROM loads `idbloader.img` from sector 64 of the card: Rockchip's DDR initialisation and miniloader,
   closed binaries kept in `prebuilt/bootloader/`.
2. The miniloader loads U-Boot proper from sector 16384 and the trust image, which holds only BL31, from sector
   24576.
3. U-Boot is mainline U-Boot, one build for every RK3326 device, made from `chips/rk3326/loader-mainline/`. Its
   built-in boot command reads the SD tuning cache `sdtune.bin` from `BOOT`, chooses a system partition from the
   boot control record ([updates.md](updates.md)), and boots that partition's `/boot/extlinux/extlinux.conf`, which
   starts an LZ4-compressed kernel. If that fails it tries `/boot/extlinux/fallback.conf`, which starts the
   uncompressed kernel.
4. Linux, built from `chips/rk3326/kernel/`, mounts the system partition read-only and runs `/init`.

The H700 devices start as follows:

1. The boot ROM loads `u-boot-sunxi-with-spl.bin` from sector 16 of the card. It holds U-Boot's SPL, TF-A's BL31
   and U-Boot proper, one build for every H700 device, made from `chips/h700/loader/`.
2. SPL reads the board's memory type from strap pins, sets the memory voltage and trains the memory.
3. U-Boot proper chooses a system partition from the boot control record, reads the panel revision on models with
   two panels, and boots the partition's `/boot/extlinux/extlinux.conf`. The device tree it loads is the one for
   the detected memory type.
4. Linux, built from `chips/h700/kernel/`, mounts the system partition read-only and runs `/init`.

Neither loader shows a logo or waits for a key. The kernel has no initramfs.

## Card layout

| Region | Start sector | Size | Contents |
| --- | --- | --- | --- |
| MBR | 0 | 1 sector | Partition entries 1, 2 and 4; entry 3 is added on the first start |
| Boot control record | 8 | 2 sectors | Two copies of the record that chooses the system partition |
| Loader | 16 (H700), 64 (RK3326) | up to sector 32767 | The boot loader; never written by an update |
| Partition 1, `BOOT` | 32768 | 256 MiB | FAT32: the card's own files (`card.txt`, the SD tuning cache, the panel choice, `logs/`, `README.txt`) |
| Partition 2, `SYSTEM-A` | 557056 | 1 GiB | ext4: a complete system, its kernel and device trees in `/boot` |
| Partition 4, `SYSTEM-B` | 2654208 | 1 GiB | ext4: the second system, filled by the first update |
| Partition 3, `GAMES` | 4751360 | to the end of the card | FAT32: games, saves, settings and logs |

The image file ends where the file system of `SYSTEM-A` ends; it holds no `SYSTEM-B` or `GAMES`. On the first start
the system creates `GAMES` over the rest of the card and copies its folder skeleton there. `image/common.py` defines
the layout.

A device with a second slot can keep its games on another card, FAT32, exFAT or ext4. The menu mounts it at
`/run/paperplane-gamescard` and binds its game folders over the same ones in `/mnt/games`; settings, logs and updates
stay on `GAMES`. A card that was not unmounted is repaired first (`system/lib/paperplane/fatrepair.sh`: `fsck.fat`,
`fsck.exfat` or `e2fsck`). Syncthing never
runs a folder on another card than the one it was synced on (`ppsync`). On the RK3326 the two slots' signals share one supply, so a card in the second slot keeps the boot
card at High Speed (kernel patch `1024`).

## The system

`/init` and the start-up scripts are BusyBox `ash` scripts in `system/`, run by a small static BusyBox. They mount
the memory file systems (`/run`, `/tmp`, `/dev/shm`), create or repair `GAMES` when needed, read `frontend=` from the
kernel command line and start `/frontend/<name>/start.sh` in a session of its own. There is no udev, systemd or
display server. The root file system is read-only; programs write to `GAMES`, `/tmp` or `/run`.

PaperPlane's own programs are static binaries linked against musl. RetroArch, the cores, PPSSPP and Ports use glibc
and other libraries from pinned Debian packages. Graphics use Mesa's Panfrost driver through EGL and GBM on DRM/KMS.

Services start only when they are switched on: Wi-Fi (`system/lib/paperplane/ppwifi`), Bluetooth (`ppbt`, H700
only), time (`pptime`), file transfer (`ppxfer`), SSH (`ppssh`), Tailscale and Syncthing (`netapps.sh`). None of
them runs before the menu's first frame.

At power-off, `system/lib/paperplane/shutdown.sh` stops the frontend's session, stops the services and radios,
writes all data to the cards, unmounts the games card and `GAMES`, and writes the card log to `BOOT`. A watchdog powers the device off if
any step hangs.

The shared scripts hold no device's names, numbers or addresses. The image builder writes the device's facts to
`/etc/paperplane-device` (`PP_*` lines made from the device data), and the scripts read them after the first frame.
`python3 -I tools/device_facts.py <name>` prints a device's facts.

## The menu as frontend

A frontend is a folder with a start script, chosen by one word on the kernel command line. PaperPlane's images use
the PaperPlane menu (`paperplane-menu`), which `tools/make_image.sh` builds and packs for the device's chip. An image
without a frontend starts a text menu with system information, an input test and logs. The contract between the
system and a frontend is described in [frontends.md](frontends.md).

## The image builder

`tools/build_image.py --device <name>` builds every device's image with the same sequence (`image/pipeline.py`):

- The device's data is its chip's `device_defaults` in `chips/<chip>/chip.json`, overlaid with the values in
  `devices/<name>/device.json`, and checked against `schema/` (`image/devicedata.py`).
- The pins are the chip's part, in `chips/<chip>/chip.json`, and the device's part, in
  `manifest/<name>-image-inputs.json`. The expected hash of every built output is kept apart in `locks/`, at the pins
  file's path (`tools/locks.py`).
- The chip's family selects the only chip-specific code, a boot module in `image/boot/`: `rockchip.py` for the
  RK3326 and `extlinux.py` for the H700. It writes `BOOT` and the loader range.
- `image/root.py` builds the root file system for every device: BusyBox, `system/`, the frontend, the games
  libraries, Wi-Fi, Bluetooth, Ports and the kernel modules, each checked as it is staged.
- `devices/<name>/default.json` names the device's default boot loader and kernel.

The image's build id is a hash of its inputs and of the code that builds it, so the same inputs give the same
image. `tests/unit/test_build_code.py` checks that the id covers every file the build imports.

## Kernels and boot loaders

Each chip has one kernel recipe, `chips/<chip>/kernel/kernels.json`: the shared patch series in
`packages/linux/patches/`, the chip's own patches, one pinned configuration and the device trees it builds.
`tools/build_kernel.sh <chip> <kernel>` builds it. A change to the configuration or a patch is a new kernel for
every device of the chip.

The boot loaders are built by `tools/build_loader_rk3326.sh` and `tools/build_loader_h700.sh` from their recipes,
patches and configuration fragments, and are pinned in each recipe's `pins.json`.

Every H700 device uses the same kernel, boot loader, kernel arguments and system configuration. Only what the board
wires differently is per device: device trees, panels, memory voltage, lid, sticks, LEDs and rumble.
