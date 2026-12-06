# Third-party components

PaperPlane is licensed under GPL-2.0-only; see `LICENSE`. Third-party components keep their own licences. Each
package recipe (`packages/*/package.json`), kernel recipe (`chips/*/kernel/kernels.json`) and patch (`Origin:` line)
names its source and licence; committed binaries are listed in `prebuilt/PREBUILT.json`.

The frontend folder is covered by the PaperPlane menu's `THIRD_PARTY.md`. The Snes9x, PicoDrive and ParaLLEl N64
cores and the Art Book Next theme are for non-commercial use only.

## Boot loader

| Component | Licence | Source |
| --- | --- | --- |
| U-Boot 2017.09, Rockchip BSP (RK3326) | GPL-2.0-or-later | https://github.com/lcdyk0517/Clone-u-boot |
| Rockchip DDR init, miniloader, BL31 and BL32 (RK3326) | Rockchip binary licence, `prebuilt/bootloader/LICENSE.rkbin` | https://github.com/rockchip-linux/rkbin |
| Linux 4.4 BSP device-tree sources, `devices/*/u-boot-tree/` | GPL-2.0; device trees GPL-2.0-or-later OR MIT | https://github.com/lcdyk0517/arkos.bsp.4.4 |
| Empty FAT sectors, `prebuilt/bootloader/` | No copyrightable content | — |
| U-Boot 2026.01 (H700; RK3326 test loaders) | GPL-2.0-or-later | https://github.com/u-boot/u-boot |
| RK3326 U-Boot device tree written from ROCKNIX's `rk3326-common-handheld.dts`, `chips/rk3326/loader-mainline/` | GPL-2.0-or-later OR MIT | https://github.com/ROCKNIX/distribution |
| Trusted Firmware-A 2.12 (H700) | BSD-3-Clause | https://github.com/TrustedFirmware-A/trusted-firmware-a |
| h700-suspend-stub | GPL-2.0-or-later | https://github.com/MagnominusGit/h700-suspend-stub |
| ROCKNIX U-Boot and TF-A patches and configurations | GPL-2.0-or-later; BSD-3-Clause | https://github.com/ROCKNIX/distribution |

## Kernel

| Component | Licence | Source |
| --- | --- | --- |
| Linux 7.2 | GPL-2.0 WITH Linux-syscall-note | https://www.kernel.org |
| ROCKNIX patches, drivers, device trees and kernel configurations | GPL-2.0; device trees as marked | https://github.com/ROCKNIX/distribution |
| Batocera patches: Allwinner audio hub driver and device-tree nodes | GPL-2.0-or-later | https://github.com/batocera-linux/batocera.linux |
| ROCKNIX single-ADC joypad driver (H700 stick models) | GPL-2.0-or-later | https://github.com/ROCKNIX/rocknix-joypad |
| Linux 4.4 BSP joypad driver (RK3326) | GPL-2.0-or-later | https://github.com/lcdyk0517/arkos.bsp.4.4 |
| Panel initialisation tables from ROCKNIX, `devices/*/firmware/panels/` | GPL-2.0 | https://github.com/ROCKNIX/distribution |
| Panel initialisation tables from vendor kernels, `devices/*/firmware/panels/` | No licence stated | Vendor firmware |

## Firmware

| Component | Licence | Source |
| --- | --- | --- |
| Realtek Wi-Fi and Bluetooth firmware | Redistributable, `LICENCE.rtlwifi_firmware.txt` | https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git |

## Root file system

| Component | Licence | Source |
| --- | --- | --- |
| BusyBox | GPL-2.0 | https://busybox.net |
| dosfstools | GPL-3.0-or-later | https://github.com/dosfstools/dosfstools |
| musl | MIT | https://musl.libc.org |
| wpa_supplicant | BSD-3-Clause | https://w1.fi |
| libnl | LGPL-2.1 | https://github.com/thom311/libnl |
| Dropbear | MIT and others listed in its `LICENSE` | https://matt.ucc.asn.au/dropbear/dropbear.html |
| OpenSSH `sftp-server` | BSD-2-Clause AND BSD-3-Clause | https://www.openssh.com |
| Mozilla CA certificates | MPL-2.0 | https://curl.se/ca/cacert.pem |
| Mesa | MIT and others listed in `docs/license.rst` | https://mesa3d.org |
| SDL2, SDL2_image, SDL2_ttf, SDL2_mixer | Zlib | https://www.libsdl.org |
| SDL3, linked into standalone PPSSPP (`packages/ppsspp-standalone`; the program and its other parts are in the menu's `THIRD_PARTY.md`) | Zlib | https://www.libsdl.org |
| libjpeg-turbo | IJG AND BSD-3-Clause AND Zlib | https://libjpeg-turbo.org |
| FluidSynth | LGPL-2.1-or-later | https://www.fluidsynth.org |
| FFmpeg 4.3 | LGPL-2.1-or-later | https://ffmpeg.org |
| Debian 13 binary packages: glibc, GCC runtime, libglvnd, ALSA, BlueZ, D-Bus, GLib, Python, OpenSSL, curl and others; lists in `packages/debian-sets/` | As stated in each package's `copyright` file | https://snapshot.debian.org |

## Build tools

Not installed on the device.

| Component | Licence | Source |
| --- | --- | --- |
| Build environments, `sdk/`: Debian, Alpine and Linaro toolchains | As stated by each package | https://snapshot.debian.org, https://alpinelinux.org, https://www.linaro.org |
| Rockchip tools in the U-Boot source, `tools/rk_tools/` | No licence stated | https://github.com/lcdyk0517/Clone-u-boot |
| LLVM 19 | Apache-2.0 WITH LLVM-exception | https://llvm.org |
| litmus | GPL-2.0 | https://github.com/notroj/litmus |
| Playwright with WebKit | Apache-2.0; LGPL-2.1 and BSD | https://playwright.dev |

## Notices

- Portions of this software are copyright © The FreeType Project (www.freetype.org). All rights reserved.
- This software is based in part on the work of the Independent JPEG Group.
- This product includes software developed by Computing Services at Carnegie Mellon University
  (http://www.cmu.edu/computing/).
