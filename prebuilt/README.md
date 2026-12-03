# prebuilt

Binary files the image builder uses that have no source to build them from. `PREBUILT.json` gives the SHA-256, size,
origin and public origin of every file; the builder checks the hashes before each build, and `tests/unit/test_repo.py`
fails if a file is unlisted or over GitHub's 100 MB limit. Licences are in `../THIRD_PARTY.md`.

| Folder | What | Why it is here | Used in |
| --- | --- | --- | --- |
| `bootloader/` | `idbloader.img` (Rockchip's DDR init and miniloader), `trust.img` (Rockchip's BL31 and BL32) and a range of empty FAT sectors, in their original sector positions. `LICENSE.rkbin` is Rockchip's licence text | Rockchip publishes these as binaries only (rkbin); the FAT sectors are an empty volume's, kept so the loader range stays identical to the tested images | Every RK3326 image |

Nothing here is executed on the build host: the builder reads these files as data. Everything else an image holds is
built from source into the build cache (`../tools/pkg.py`, from `../packages/<name>/package.json`) or taken from the
download cache by its pin (`../tools/fetch.py`).
