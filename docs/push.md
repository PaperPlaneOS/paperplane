# Pushing to a device

`tools/dev push` puts packages onto a running device over SSH and takes them back, so a change can be tried without
writing a card. It works for every device in `devices/`: the device says which one it is, and it gets the build for
its chip.

```sh
export PP_PUSH_HOST=ADDRESS               # or --to [USER@]HOST[:PORT] on each command
tools/dev push --status                   # what is replaced now
tools/dev push --dry-run libretro-mgba    # what a push would replace
tools/dev push libretro-mgba              # builds the package if it is missing, then swaps its files
tools/dev push --undo                     # everything as the image had it
```

In PowerShell, set it with `$env:PP_PUSH_HOST = "ADDRESS"`; `dev.ps1` passes it on. `--to 127.0.0.1:2222` is a running
[emulator](emulator.md).

On the device, turn on Wi-Fi and SSH in Settings, which show the address. The login is the image's default one; `--key FILE`,
an SSH agent or the variable `PP_PUSH_PASSWORD` replaces it.

## What can be pushed

| Target | Files | Takes effect |
| --- | --- | --- |
| A package: `retroarch`, `libretro-mgba`, `ppsspp-standalone` | RetroArch, a core, a standalone emulator | At the next game's start |
| A package: `dropbear`, `ppupdate`, `wpa-supplicant` | A program of the system | After a restart |
| `pp-menu` | The menu's programs, built from `../paperplane-menu` | At once: the menu restarts |
| `menu` | The menu's whole folder, as an image takes it (`--rebuild quick`, `full` or `none`) | At once |
| `mesa` | Mesa's run-time files, from `tools/build_mesa.sh` | After a restart |
| `system`, `system/PATH` | `system/` with the device's overlay, or one file or folder of it | After a restart |

A package's place on the root is the image builder's: the chip's `chip.json` with the constants of `image/`, and the
menu's packer for what belongs to the menu. A package that the chip's images do not have is refused, and so are the
kernel, the boot loader, firmware and Debian's libraries, which come only with an image. Files that are already the
same are not sent.

## How it is undone

The first original of each replaced file is kept in `/.paperplane-push` on the same root, however many pushes follow;
files that were not there are listed. `--undo` puts the originals back and removes the rest. The folder names the
build and the partition it belongs to and is never used on another system. An update writes the other partition whole
([updates.md](updates.md)), so the new system has no pushed files; the system before it keeps its own.

The root is writable only during a swap, which is refused while a game or an update runs. A lost connection does not
stop a swap that has begun. After any other stop, push again or use `--undo`. Do not switch the device off during a
swap: the root has no journal. `GAMES` and a second card are never written by a push; a restart of the menu can add
PaperPlane's own boot record there.

A pushed start-up script or menu that does not work can leave the device without SSH. The card then needs the image
again.

The device's side is `tools/device/pppush.sh`; `tests/behaviour/test_push.py` stops it before each program it runs and
checks that undo gives back the same root.
