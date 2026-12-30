# Updates

A PaperPlane card holds two complete systems, `SYSTEM-A` and `SYSTEM-B` ([architecture.md](architecture.md#card-layout)).
One runs; an update writes the other and starts it on trial. A system that fails to start on its trial is never
started again, and the card returns to the system it ran before. An update never writes `BOOT` or `GAMES`; on H700
devices the updated system may replace [the boot loader](#the-boot-loader).

## Versions

The version of a release is `MAJOR.MINOR.PATCH`, set in `manifest/release.json`. Updates compare it as one number,
`MAJOR * 1000000 + MINOR * 1000 + PATCH`; a device installs only a version above the one it runs. A test image takes
the development version `0.0.N`, which sorts below every release. The running system's version, device, chip and
update addresses are in `/etc/paperplane-release`.

## The boot control record

Sectors 8 and 9 of the card hold two copies of a 20-byte record: the good system partition (2 or 4), the partition
on trial if any, the tries left, the result of the last trial, a sequence number and a CRC-32
(`packages/ppbootctl/ppbc.h`). The valid copy with the higher sequence number is the record; a change writes the new
record into the other copy, so a power cut during the write leaves the previous record in force. A card with no
valid copy starts `SYSTEM-A`.

At each start the boot loader reads the record:

- With no trial, it starts the good system and writes nothing.
- With a trial and tries left, it counts one try down and starts the trial system. A kernel panic then restarts the
  device after 5 seconds.
- With a trial and no tries left, it starts the good system.

After the menu has drawn its first frame on a trial start, `ppbootctl boot` marks the trial system good. If the
trial system fails to come up, the next start returns to the good system and the record notes the failed trial. The
menu then shows "Updated to VERSION" or "Update not installed" once.

The same code reads and writes the record in U-Boot (the `ppslot` command) and in Linux (`ppbootctl`).

## The boot loader

Installing an update does not write the boot loader. On H700 devices the updated system may replace it: at a
power-off or restart, `pploader` (`packages/pploader`) brings the card's loader to the one the system was built with if
the card's loader is one of the released loaders in `chips/h700/loader/upgrades.json`, and reads the card back. This
happens only when the result is exactly the system's own loader, the running system is the good one with no trial
pending, and the battery is at 10 % or more or a charger is connected.

Power lost during the write leaves a card that does not start until the boot loader is written again on a computer.

## Update files

An update file is `GAMES/Update/paperplane-<device>-<version>.update`. It has a text header (the format, version,
device, chip, card layout, the boot loader capability it needs, the sizes and SHA-256 hashes of the payload and of
the system, the build id and a signature) followed by the system's ext4 file system, compressed with zstd. One file
serves one device.

Settings > General > Update lists the newest file on `GAMES` that is signed by a trusted key, is for this device and
card, and is newer than the running system. Installing it verifies the file again, writes the system to the
partition that is not running, reads it back and compares its hash, and only then puts the new system on trial. A
power cut before that last step leaves the running system in place. The menu checks the battery level before an
install. Files put onto the running system with `tools/dev push` ([push.md](push.md)) stay with that system and are not
in the new one.

`tools/make_update.py build` makes an update file from a built image; `tools/make_update.py verify` performs every
check the device performs that needs no card. On the device, `/usr/sbin/ppupdate` checks, installs and downloads
updates (`packages/ppupdate`).

## Channels

Settings > General > Update channel selects Stable or Beta. Each channel is a signed index file that names the
newest version and its update files:

| Channel | Index |
| --- | --- |
| Stable | `paperplane.index` of the latest release on GitHub |
| Beta | `updates/beta.index` on the project's website |

Both addresses are in `manifest/release.json` and in every image. The index is signed like an update file. A device takes an index only if its version is above the running one; after
moving from Beta back to Stable, a device waits until a stable release passes the version it runs. Downgrades are
not offered. The device checks only when asked, never at start-up.

A test image can be built with `--update-url URL` to use a test server instead; `tools/serve_updates.py` serves that
layout.

## Signing

Update files and indexes are signed with Ed25519. `manifest/update-keys.json` lists the public keys, each with the
role `release` or `development`. A plain image trusts the release keys; a test image also trusts the development
key. The release keys sign only release versions and the development key only development versions, and the image
builder refuses a plain image that holds a development key. A device accepts a file signed by any of its trusted
release keys.

The maintainer holds the private release keys.
