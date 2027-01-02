# Third-party components

PaperPlane is licensed under GPL-3.0-or-later; see `LICENSE`. Its kernel patches, device trees and U-Boot changes, and
`ppbootctl`, keep their GPL-2.0 terms (`LICENSES/`); patches and build configurations for other projects follow those
projects' licences. Third-party components keep their own licences. Each package recipe (`packages/*/package.json`),
kernel recipe (`chips/*/kernel/kernels.json`) and patch (`Origin:` line) names its source and licence; committed
binaries are listed in `prebuilt/PREBUILT.json`.

Every image carries the notices in its system: `/usr/share/doc/paperplane/LICENSES` (made by `tools/licences.py` from
`manifest/licences.json`: each component's licence and notice texts, copied from its pinned source) and each Debian
package's own `copyright` file at `/usr/share/doc/<package>/copyright`. BOOT carries no copy: BOOT is never updated,
so a copy there would go stale after the first system update.

The frontend folder is covered by the PaperPlane menu's `THIRD_PARTY.md`; the notices file covers RetroArch, the
cores and PPSSPP, which PaperPlane's package recipes pin. The Snes9x, PicoDrive, FinalBurn
Neo, ParaLLEl N64 and PUAE 2021 cores and the Art Book Next theme are for non-commercial use only. FinalBurn Neo's
licence also forbids asking for donations for a project that uses it. PUAE 2021 holds WHDLoad and AmigaOS files that
are not under its licence: `packages/libretro-puae2021/package.json` lists them.

## Boot loader

| Component | Licence | Source |
| --- | --- | --- |
| Rockchip DDR init, miniloader and BL31 (RK3326), `prebuilt/bootloader/` | Rockchip binary licence, `prebuilt/bootloader/LICENSE.rkbin` | https://github.com/rockchip-linux/rkbin |
| Empty FAT sectors, `prebuilt/bootloader/` | No copyrightable content | — |
| U-Boot 2026.01 (H700 and RK3326 loaders; its LZ4 decoder in `tools/uboot-lz4-host/u-boot/` for host checks) | GPL-2.0-or-later; `lib/lz4.c` GPL-2.0-or-later OR BSD-2-Clause, `lib/lz4_wrapper.c` GPL-2.0-or-later OR BSD-3-Clause | https://github.com/u-boot/u-boot |
| RK3326 U-Boot device tree written from ROCKNIX's `rk3326-common-handheld.dts`, `chips/rk3326/loader-mainline/` | GPL-2.0-or-later OR MIT | https://github.com/ROCKNIX/distribution |
| Trusted Firmware-A 2.12 (H700) | BSD-3-Clause | https://github.com/TrustedFirmware-A/trusted-firmware-a |
| h700-suspend-stub | GPL-2.0-or-later | https://github.com/MagnominusGit/h700-suspend-stub |
| ROCKNIX U-Boot and TF-A patches and configurations | GPL-2.0-or-later; BSD-3-Clause | https://github.com/ROCKNIX/distribution |
| Trusted Firmware-A 5f1b5d6d (A133P bring-up) | BSD-3-Clause | https://github.com/ARM-software/arm-trusted-firmware |
| `xr829_bt_up` of the Trimui-Squeezers' mainline port, changed, `packages/ppxrbt/` (A133P bring-up) | GPL-2.0-only | https://github.com/GetTuh/trimui-a133-mainline-port |
| TetsuOS (iDentitY4) U-Boot and TF-A patches for the TrimUI Brick, `chips/a133p/loader/patches/` | GPL-2.0-or-later; BSD-3-Clause | https://github.com/iDentitY4/TetsuOS |

The U-Boot in every image is built from the U-Boot 2026.01 source archive pinned by SHA-256 in
`packages/u-boot-sunxi/package.json`, with the patches, configurations and files in `packages/u-boot-sunxi/`,
`chips/h700/loader/` and `chips/rk3326/loader-mainline/`, by `tools/build_loader_h700.sh` and
`tools/build_loader_rk3326.sh`. That archive and this repository at the image's commit are its complete source.

## Kernel

| Component | Licence | Source |
| --- | --- | --- |
| Linux 7.2 | GPL-2.0 WITH Linux-syscall-note | https://www.kernel.org |
| TrimUI Smart Pro mainline port (GetTuh, leow149): the A133 kernel patches, `chips/a133p/kernel/patches/`, and one for U-Boot, `chips/a133p/loader/patches/` | GPL-2.0 | https://github.com/GetTuh/trimui-a133-mainline-port |
| TetsuOS (iDentitY4): the TrimUI Brick's kernel patches and device tree, `chips/a133p/kernel/`; its controls' pins and panel init sequence from jkingston's trimui-brick-kernel | GPL-2.0; the device tree GPL-2.0-or-later OR MIT | https://github.com/iDentitY4/TetsuOS, https://github.com/jkingston/trimui-brick-kernel |
| ROCKNIX patches, drivers, device trees and kernel configurations | GPL-2.0; device trees as marked | https://github.com/ROCKNIX/distribution |
| Batocera patches: Allwinner audio hub driver and device-tree nodes | GPL-2.0-or-later | https://github.com/batocera-linux/batocera.linux |
| ROCKNIX single-ADC joypad driver (H700 stick models) | GPL-2.0-or-later | https://github.com/ROCKNIX/rocknix-joypad |
| Linux 4.4 BSP joypad driver (RK3326) | GPL-2.0-or-later | https://github.com/lcdyk0517/arkos.bsp.4.4 |
| R36 Plus panel description from arkos4clone's 4.4 device tree, `chips/rk3326/kernel/dts/rk3326-pp-r36plus-panel.dtsi` | MIT | https://github.com/lcdyk0517/arkos4clone |
| Panel initialisation tables from ROCKNIX, with changed waits, `devices/*/firmware/panels/` | GPL-2.0 | https://github.com/ROCKNIX/distribution |

## Firmware

| Component | Licence | Source |
| --- | --- | --- |
| Realtek Wi-Fi and Bluetooth firmware | Redistributable, `LICENCE.rtlwifi_firmware.txt` | https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git |

## Root file system

| Component | Licence | Source |
| --- | --- | --- |
| BusyBox | GPL-2.0 | https://busybox.net |
| dosfstools, its `fsck.fat`, with the patches in `packages/dosfstools/patches/` | GPL-3.0-or-later | https://github.com/dosfstools/dosfstools |
| exfatprogs, its `fsck.exfat` | GPL-2.0-or-later | https://github.com/exfatprogs/exfatprogs |
| e2fsprogs, its `e2fsck` | GPL-2.0-only | https://e2fsprogs.sourceforge.net |
| Monocypher 4.0.3, its Ed25519 check (`src/monocypher.c`, `src/optional/monocypher-ed25519.c`), linked into `ppupdate` (`packages/ppupdate`), unchanged | BSD-2-Clause (dual-licensed BSD-2-Clause or CC0-1.0; BSD-2-Clause chosen), `LICENCE.md` in its source | https://monocypher.org |
| zstd 1.5.7, its decompressor (`lib/common`, `lib/decompress`), linked into `ppupdate` (`packages/ppupdate`), unchanged | BSD-3-Clause (dual-licensed BSD-3-Clause or GPL-2.0-only; BSD-3-Clause chosen), `LICENSE` in its source | https://github.com/facebook/zstd |
| musl | MIT | https://musl.libc.org |
| wpa_supplicant | BSD-3-Clause | https://w1.fi |
| libnl | LGPL-2.1 | https://github.com/thom311/libnl |
| Dropbear | MIT and others listed in its `LICENSE` | https://matt.ucc.asn.au/dropbear/dropbear.html |
| OpenSSH `sftp-server` | BSD-2-Clause AND BSD-3-Clause | https://www.openssh.com |
| Mozilla CA certificates | MPL-2.0 | https://curl.se/ca/cacert.pem |
| Tailscale 1.106.4 (`tailscaled`, `tailscale`; upstream release, unchanged) | BSD-3-Clause, with `PATENTS`; its Go modules under BSD-3-Clause, Apache-2.0, MIT, BSD-2-Clause and ISC, listed in the source's `licenses/tailscale.md` (golang/freetype, in `tailscale` only: FreeType licence or GPL-2.0-or-later) | https://github.com/tailscale/tailscale |
| Syncthing 2.1.7 (`syncthing`; upstream release, unchanged) | MPL-2.0; source form: https://github.com/syncthing/syncthing/releases/download/v2.1.7/syncthing-source-v2.1.7.tar.gz; its Go modules under MIT, BSD-3-Clause and Apache-2.0, SQLite public domain | https://syncthing.net |
| Go standard library and runtime, in Tailscale and Syncthing | BSD-3-Clause | https://go.dev |
| Mesa | MIT and others listed in `docs/license.rst` | https://mesa3d.org |
| SDL2, SDL2_image, SDL2_ttf, SDL2_mixer | Zlib | https://www.libsdl.org |
| SDL3, linked into standalone PPSSPP (`packages/ppsspp-standalone`; the program and its other parts are in the menu's `THIRD_PARTY.md`) | Zlib | https://www.libsdl.org |
| libjpeg-turbo | IJG AND BSD-3-Clause AND Zlib | https://libjpeg-turbo.org |
| FluidSynth | LGPL-2.1-or-later | https://www.fluidsynth.org |
| FFmpeg 4.3 | LGPL-2.1-or-later | https://ffmpeg.org |
| libudev-zero 1.0.5 (`libudev.so.1` in `/usr/lib/aarch64-linux-gnu/ports`, for Ports only) | ISC | https://github.com/illiliti/libudev-zero |
| BlueALSA 5.0.0 (`bluealsad` and its ALSA PCM plugin, `packages/bluez-alsa`; `bluealsactl` only in a Bluetooth audio test kit's image): in the H700 images with Bluetooth, with its licence at `/usr/share/doc/bluez-alsa/LICENSE` | MIT | https://github.com/arkq/bluez-alsa |
| Debian 13 binary packages: glibc, GCC runtime, libglvnd, ALSA, BlueZ, D-Bus, GLib, Python, OpenSSL (its libraries and the program, for BusyBox wget), curl (the program, ppupdate's downloader, and libcurl), SBC (Bluetooth audio) and others; lists in `packages/debian-sets/` | As stated in each package's `copyright` file | https://snapshot.debian.org |

## Build tools

Not installed on the device.

| Component | Licence | Source |
| --- | --- | --- |
| Build environments, `sdk/`: Debian, Alpine and Linaro toolchains | As stated by each package | https://snapshot.debian.org, https://alpinelinux.org, https://www.linaro.org |
| LLVM 19 | Apache-2.0 WITH LLVM-exception | https://llvm.org |
| litmus | GPL-2.0 | https://github.com/notroj/litmus |
| Playwright with WebKit | Apache-2.0; LGPL-2.1 and BSD | https://playwright.dev |

## Test kits

Only on a test image's BOOT, to be copied by hand; never in an image's system.

| Component | Licence | Source |
| --- | --- | --- |
| sharp-shimmerless shader (`sharp-shimmerless.glsl` and `LICENSE.txt` at 2a74e7af, unchanged), `tests/kits/gamedef-*/shimmerless/` | CC0-1.0 (`LICENSE.txt`) | https://github.com/Woohyun-Kang/Sharp-Shimmerless-Shader |

## Notices

- Portions of this software are copyright © The FreeType Project (www.freetype.org). All rights reserved.
- This software is based in part on the work of the Independent JPEG Group.
- This product includes software developed by Computing Services at Carnegie Mellon University
  (http://www.cmu.edu/computing/).
