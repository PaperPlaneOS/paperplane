# Frontends

A frontend is the program a PaperPlane device shows after it starts. The PaperPlane menu (`paperplane-menu`) is the
frontend of every released image; the system takes any frontend that follows the contract below. A frontend is
kept outside this repository and is packed into an image at build time.

## Choosing a frontend

The `APPEND` line of each extlinux file on the card names the frontend:

| Word | Result |
| --- | --- |
| `frontend=<name>` | Runs `/frontend/<name>/start.sh` |
| `frontend=diag`, or no word | The text menu, on an image that has it |
| A name without a folder, or not made of `a-z`, `0-9`, `_` and `-` | The text menu, with the problem on its status line |

Only an image built without a frontend has the text menu. On any other image, wherever the text menu would open,
the system shows a failure screen with the reason and writes a boot record.

## Adding a frontend to an image

```sh
python3 -I tools/build_image.py --device rg-sp --frontend /path/to/frontend
```

A frontend folder holds:

| Path | Contents |
| --- | --- |
| `frontend.json` | The description below |
| `overlay/` | Merged over the root file system; must hold `frontend/<name>/start.sh` |
| `release/` | The frontend's zip, and optionally a file with its hash |
| `games-readme.txt` | Optional: copied to `GAMES` as `README.txt` on the first start |

The main keys of `frontend.json`:

| Key | Meaning |
| --- | --- |
| `name` | `a-z`, `0-9`, `_` and `-`; becomes `frontend=<name>`. `base` and `diag` are reserved |
| `release.asset`, `release.cache_path` | The zip's name and its path inside the folder |
| `release.sha256` or `release.sha256_path` | The zip's hash, or a file in the folder whose first word is the hash |
| `zip_prefix` | The folder inside the zip to read from, ending in `/`, or an empty string |
| `root_path` | Where the listed files go on the root, such as `/frontend/<name>/home` |
| `files` | The paths inside `zip_prefix` to copy; nothing else enters the image |
| `links_to_game_partition` | Names under `root_path` that become links into `GAMES`, as the root is read-only |
| `game_partition_dirs` | Folders created on `GAMES` on the first start |
| `wifi_sleep_hook` | `true` only if every suspend the frontend performs calls `ppwifi suspend` before and `ppwifi resume` after; without it the system refuses to turn Wi-Fi on |
| `ports` | `true` stages the userland PortMaster needs (bash, Python, SDL2 and the libraries ports link to) |

`load_frontend` in `image/common.py` reads and checks the folder. The builder copies the listed
files with the zip's modes, merges the overlay, stages the games libraries, Mesa and the kernel modules (a frontend
folder carries none of them), checks that every program on the root finds its libraries, and puts
`frontend=<name>` on the kernel command line.

## The entry point

A frontend's repository provides one script that `tools/make_image.sh` calls; the menu's is `scripts/frontend.sh`.

| Command | Effect |
| --- | --- |
| `build quick` | Rebuild the parts that changed, then pack the folder |
| `build full` | Rebuild everything from source, then pack |
| `build none` | Pack what is already built |
| `verify FOLDER` | Exit with a non-zero status if a packed folder no longer matches its checkout |
| `check IMAGE ROOTFS` | Check a built image; a non-zero status stops `make_image.sh` |

`build` prints `FRONTEND_DIR=<folder>` as its last line, and receives this checkout's path in `PAPERPLANE_BASE`.
`tools/build_image.py` runs `verify` before any image work for a `--frontend` folder inside a checkout that has the
script; a folder outside any checkout is taken as it is. A new kind of frontend also needs its own `KIND` in
`tools/make_image.sh`.

## The contract

`/frontend/<name>/start.sh` is an executable script on the read-only root; `#!/bin/sh` is BusyBox `ash`. It runs
in a session of its own, with standard input from `/dev/null` and its output in `/run/paperplane/frontend.log`, the
end of which is copied into the card log.

| Variable | Value |
| --- | --- |
| `PAPERPLANE_FRONTEND`, `PAPERPLANE_FRONTEND_FOLDER` | The frontend's name and folder |
| `PAPERPLANE_GAMES` | `/mnt/games`, where `GAMES` is mounted |
| `PAPERPLANE_REQUEST` | The file a request is written to |
| `PAPERPLANE_RUN` | `/run/paperplane`, on a memory file system |
| `PAPERPLANE_LIB`, `PAPERPLANE_BUILD_ID` | `/lib/paperplane`, and the image's build id |
| `HOME`, `XDG_RUNTIME_DIR` | `/run/user/0` |
| `TMPDIR` | `/tmp` |

`/lib/paperplane/common.sh` provides helpers, among them `mount_games`, which mounts `GAMES` read-write, and
`mark NAME`, which records the time since start. The system does not mount `GAMES` or read input for the frontend.

| To ask for | Do this |
| --- | --- |
| Power off, restart or the text menu | Write `poweroff`, `reboot` or `menu` to `$PAPERPLANE_REQUEST`, then exit |
| No further attempts | Write the reason to `$PAPERPLANE_RUN/frontend_reason`, then exit with status 78 |
| A restart of the frontend | Exit with any other status; after three exits in a row, each within 30 seconds of its start, the system stops trying |

A frontend must not write to the root, must not run `poweroff` itself (the system unmounts `GAMES` first) and must
not rely on device nodes or links that udev would create: only the kernel's devtmpfs is present.

When the frontend exits or the device powers off, the system ends every process in the frontend's session. At
power-off it signals the session, waits up to 2 seconds (5 seconds while RetroArch runs, so a game can save), stops
the services and radios, unmounts `GAMES` and writes the card log.

## Tests

The menu's `scripts/frontend.sh` and its `tests/check_frontend.py` are the reference implementation of the entry
point and the image check. With `PAPERPLANE_FRONTEND_DIR` set to a frontend folder,
`tests/integration/test_diag_image.py` also checks an image built with that frontend.
