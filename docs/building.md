# Building

PaperPlane builds images for every supported device from two repositories: this one, which holds the system, the
boot chain and the image builder, and `paperplane-menu`, which holds the game menu and builds RetroArch, the cores
and PPSSPP. Every upstream file is pinned by URL and SHA-256, and every compiler runs in a Docker container without
network access. The host copies files, makes the file systems and checks hashes.

## Requirements

- A Mac with Apple silicon. Linux hosts are not supported yet.
- Docker with arm64 containers (Docker Desktop).
- Python 3.12 or later. The tools use only the standard library; run each with `python3 -I`.
- git and the Xcode command line tools (`xcode-select --install`).
- `brew install e2fsprogs mtools lz4`, and for the menu's build `brew install ffmpeg freetype librsvg`. The image
  builder uses only the `mke2fs` of e2fsprogs 1.47.4, because the root file system's bytes depend on its version.
- The menu's checkout beside this one, as `../paperplane-menu`, or its path in `PAPERPLANE_MENU`.

```sh
git clone https://github.com/PaperPlaneOS/paperplane.git
git clone https://github.com/PaperPlaneOS/paperplane-menu.git
```

The menu's build is described in its
[`docs/building.md`](https://github.com/PaperPlaneOS/paperplane-menu/blob/main/docs/building.md).

## Caches

Every file a build downloads is kept in the download cache, `~/.cache/paperplane/sha256/`, one read-only file per
SHA-256. Every package built from a recipe is kept in the build cache, `~/.cache/paperplane/build/<key>/`, where the
key is a hash of the recipe, its build script, its inputs, its sources' pins and the SDK image. A changed input is
therefore a new build, and a cached build is never changed. Both caches are shared by the two repositories.

| Variable | Effect |
| --- | --- |
| `PP_DL` | Parent folder of the download cache's `sha256/` (default `~/.cache/paperplane`) |
| `PP_CACHE` | Parent folder of the build cache's `build/` (default `~/.cache/paperplane`) |
| `PP_OFFLINE=1` | Never download; a build that needs a missing file stops and names it |

```sh
python3 -I tools/fetch.py list       # every pinned upstream file
python3 -I tools/fetch.py check      # the files the download cache lacks, with their URLs and sizes
python3 -I tools/fetch.py seed DIR   # copy files already on this disk into the cache, checked by hash
python3 -I tools/pkg.py list         # every package with a recipe, its key and whether it is cached
python3 -I tools/pkg.py build NAME   # build one package if it is missing, and check it against its lock
python3 -I tools/pkg.py check        # check every cached build against its lock
python3 -I tools/locks.py check      # check every lock against its pins file
```

The SDK images (`sdk/glibc`, `sdk/musl`) are named by the hash of their inputs and are made from the download cache
when missing (`tools/sdk.py`).

To build Beetle Supafaust separately for SNES, run
`python3 -I tools/pkg.py build libretro-supafaust:h700` or use `:rk3326` for the RK3326.
The output is `mednafen_supafaust_libretro.so`, with build outputs locked for both chips.
The companion menu build can stage it with `PP_SUPAFAUST=1`; Snes9x remains the default.

## Full build

`tools/clean_build.sh` builds every default image from fresh clones, in a folder of its own:

```sh
cd paperplane
tools/clean_build.sh --network ../build
```

It clones both repositories into the folder, builds every input that is not in git and every package, and writes
the images to `../build/images/<device>/`. Each step's log is in `logs/`, its time in `times.tsv`, and the result in
`summary.txt`. A second run skips the steps already done; delete `steps/<step>.done` to run one again.

| Option | Effect |
| --- | --- |
| `--network` | The builders may download what the cache lacks. Use it for the first build on a machine |
| (none) | Offline: the cache is seeded from `~/.cache/paperplane/sha256` and nothing is downloaded |
| `--online` | Starts from an empty cache and lists what a build would download |
| `--no-images` | Every input, but no image |
| `--ref DIR` | Compares each image with `DIR/<device>/*.img`, file by file and byte by byte |

The environment variables `PP_REPO`, `MENU_REPO`, `PP_REV`, `MENU_REV` and `DEVICES` select what is cloned, which
commits are built and which images are made; the script's header lists them all.

## One image

`tools/make_image.sh` builds one finished image from a checkout:

```sh
tools/make_image.sh --device rg-sp paperplane      # with the menu
tools/make_image.sh --device r36s diag             # the text menu only
tools/make_image.sh                                # asks what to build
```

| Option | Effect |
| --- | --- |
| `--device NAME` | A folder of `devices/`; the default is `a10mini-v4`. A device that has only a candidate in its `default.json` builds with `--test`, or with `--candidate` |
| `paperplane` or `diag` | With the menu, or with the text menu only |
| `--rebuild quick` | Rebuild the menu's parts that changed (the default) |
| `--rebuild full` | Rebuild everything the menu builds, from source |
| `--rebuild none` | Pack what is already built |
| `--frontend DIR` | Use a frontend folder that is already built |
| `--test KIT` | Build a test image with a test kit from `tests/kits/` ([testing.md](testing.md)) |
| `--candidate` | Build the plain image of a device that has only a candidate, on that pair |
| `--out DIR` | Write the image here instead of `work/images-<device>/` |
| `--verify` | Build the image twice and compare the two byte for byte |

The output is the image, its `.sha256` and its manifest. The script never writes a card. It runs
`tools/build_image.py`, which takes every input from the device's data (`devices/<name>/`), its chip's data
(`chips/<chip>/`) and the pins, and refuses any kernel, module, loader or package whose hash differs from its lock.

An image needs the built inputs below in `work/`. Build them once, in this order, or let
`python3 -I tools/prepare_tests.py` build every one that is missing ([testing.md](testing.md)):

```sh
LIBS_MANIFEST=$PWD/packages/debian-sets/games-libs.json OUT_ROOT=$PWD/work/h700-libs tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/debian-sets/games-glvnd.json OUT_ROOT=$PWD/work/h700-glvnd tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/debian-sets/ports-libs.json OUT_ROOT=$PWD/work/h700-ports-libs tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/mesa/build-debs.json OUT_ROOT=$PWD/work/mesa-build-debs tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/debian-sets/gl-build-debs.json OUT_ROOT=$PWD/work/gl-build-debs tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/debian-sets/bt-libs.json OUT_ROOT=$PWD/work/h700-bt-libs tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/debian-sets/btaudio-libs.json OUT_ROOT=$PWD/work/h700-btaudio-libs tools/fetch_debian_set.sh
LIBS_MANIFEST=$PWD/packages/ppbt-agent/build-debs.json OUT_ROOT=$PWD/work/ppbt-agent/sysroot tools/fetch_debian_set.sh
tools/build_kernel.sh rk3326 g7
tools/build_kernel.sh h700 h1
tools/build_loader_h700.sh
tools/build_loader_rk3326.sh
tools/build_mesa.sh
tools/build_portlibs.sh
tools/build_ports.sh
tools/build_ppbt_agent.sh
```

Each Debian set needs absolute paths, as its folders are mounted into containers. Each script's header describes
its options and outputs. The first image after these steps should use `--rebuild full`.

## Licensing options

The Snes9x, PicoDrive, FinalBurn Neo and ParaLLEl N64 cores and the Art Book Next theme are for non-commercial use only. With
`PP_NONCOMMERCIAL=0` in the environment, the menu's build leaves out every part with such terms; the menu's
`scripts/frontend.sh` lists them.

The menu's Scraper needs a ScreenScraper developer key at build time, in the file named by `PP_SS_ENV` (default
`~/.config/paperplane/screenscraper.env`); the menu's `scripts/ss_key.py` describes its format. A build without it
omits the Scraper.

## Reproducibility

Every output is built to the same bytes on every run. These commands check it:

- `python3 -I tools/pkg.py build --again NAME` builds a package again and compares it with the cached build.
- `REPRO=1 tools/build_kernel.sh CHIP KERNEL` builds the kernel twice and compares the two.
- `tools/make_image.sh --verify` builds an image twice and compares the two.
- `python3 -I tools/compare_images.py OLD.img NEW.img` lists the differences between two images, file by file.

The image manifest names the commits of both checkouts it was built from. The image itself does not carry them, so
the same inputs give the same image.

## Writing an image

Writing an image to a card is described in the repository's [README](../README.md#flashing).
