# Devices

Each device has a folder in `devices/`, named as `tools/make_image.sh --device` takes it. Its `default.json` gives
the device's state:

- Supported: `default` names a boot loader, kernel and device tree that have been tested on the device. Plain
  images and releases are built from this pair.
- In testing: `default` is empty and `candidate` names the pair chosen for the device, not yet confirmed by boot
  records from the device. Test images (`--test`) boot the candidate. Plain images and releases are built on it
  only when asked (`--candidate`).

| Device | Folder | Chip | Screen | State |
| --- | --- | --- | --- | --- |
| A10 Mini V4 | `a10mini-v4` | RK3326 | 720 x 540 | Supported |
| R36S | `r36s` | RK3326 | 640 x 480 | Supported |
| R36S universal | `r36s-universal` | RK3326 | 640 x 480 | In testing |
| R36H Pro Max | `r36h-promax` | RK3326 | 1024 x 768 | In testing |
| R36 Plus | `r36plus` | RK3326 | 720 x 720 | In testing |
| Anbernic RG SP | `rg-sp` | H700 | 720 x 480 | Supported |
| Anbernic RG34XX | `rg34xx` | H700 | 720 x 480 | Supported |
| Anbernic RG40XXH | `rg40xxh` | H700 | 640 x 480 | Supported |
| Anbernic RG28XX | `rg28xx` | H700 | 640 x 480 (480 x 640 panel, turned) | Supported |
| Anbernic RG34XX SP | `rg34xx-sp` | H700 | 720 x 480 | Supported |
| Anbernic RG35XX H | `rg35xx-h` | H700 | 640 x 480 | In testing |
| Anbernic RG35XX Plus | `rg35xx-plus` | H700 | 640 x 480 | In testing |
| Anbernic RG35XX Pro | `rg35xx-pro` | H700 | 640 x 480 | In testing |
| Anbernic RG35XX SP | `rg35xx-sp` | H700 | 640 x 480 | In testing |
| Anbernic RG40XXV | `rg40xxv` | H700 | 640 x 480 | In testing |
| Anbernic RG CubeXX | `rgcubexx` | H700 | 720 x 720 | In testing |

R36S universal is for genuine R36S boards with Panel 4 (V12 Panel 4, V21, V22, R36XX, D3, R36H V20 and V21). Panel 0
boards and clones are not supported; on a clone (a different power map) its image can damage the device.

R36 Plus, also sold as R36S Plus, is an R36S board with a square 720 x 720 panel. Its image is not for the R36 Max
or R36 Ultra, which have the same screen size but a different power map: it can damage them.

Support for the Miyoo Flip (Rockchip RK3566) is planned; it has no device folder yet.

`tests/unit/test_device_data.py` checks every device's data and its default against the pins.

## Features by chip

| Feature | RK3326 | H700 |
| --- | --- | --- |
| Wi-Fi | RTL8188FU, RTL8188EUS or RTL8188EU | RTL8821CS |
| Bluetooth controllers and audio | No | Yes |
| HDMI output with sound | No | Yes |
| Ports (PortMaster) | Yes | Yes |
| Sleep (suspend to RAM) | Yes | Yes |

Whether a device has a lid, analogue sticks or a rumble motor is part of its data (`capabilities` in its
`device.json`, merged with its chip's `device_defaults`). The menu shows only the settings the device has.

## Memory types and panels

Every H700 model has one folder and one image, whatever memory its units carry and whichever of the model's panels
they have. The boot loader detects LPDDR3 or LPDDR4 at start-up and loads the device tree for that memory type, and
on models built with two panels it reads which panel is fitted. If the picture is missing or wrong, holding Volume
Down while powering on selects the other panel; the choice is kept on `BOOT` until Volume Down is held again.

## Adding a device

[porting.md](porting.md) describes how a device is added.
