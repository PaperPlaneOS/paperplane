# Changelog

What changed in PaperPlane, newest first. The menu's own changes are in its repository's CHANGELOG.md.

A release's heading is `## MAJOR.MINOR.PATCH (YYYY-MM-DD)`, the version in `manifest/release.json`; its tag is
`vMAJOR.MINOR.PATCH`, in this repository and the menu's. Changes not yet in a release are under Unreleased.

## Unreleased

### Added
- **Boot record:** a full record (a test boot's, Diagnostic logs') now also has Bluetooth's lines (ppbt's last 200, the
  agent's, ppbt's errors, bluetoothd's, D-Bus's and BlueALSA's own output, BlueALSA's code maps at its first stream)
  without device names or addresses, and Tailscale's problem lines with no login name, key, node, tailnet name or
  link; every record has the load, memory and largest processes, the menu's settings and the boot's earlier records
  with their length. An update's trial or fallback start writes a record. Off a test boot the logger runs at nice 19.
  GAMES's rotation takes the menu's `kernel-<n>.txt` with the records. MAC addresses in BlueZ's object paths
  (`dev_AA_BB_...`) are masked too.
- **Update channels:** Stable and Beta. Every build is published first as a GitHub pre-release (Beta) and becomes
  Stable when it is promoted, with the same files. The online check reads the channel's signed index
  (`ppupdate online --channel stable|beta`); the index names the folder its update files are in, so both channels
  serve the same signed bytes. A device never installs a version at or below its own, so going back from Beta to
  Stable waits until Stable has a newer one.
- **Release keys:** `make_update.py add-key` lists a second release key from its public half only, so a backup key
  made on the offline volume signs updates as well as the first.

### Changed
- **Logs in one folder:** every boot record (a test boot's, a failure's, Diagnostic logs') goes to GAMES's
  `PaperPlane/logs` as `system-<n>.txt` and `.csv`, `<n>` the boot's log number, which the menu's `boot-<n>.txt` of
  the same boot shares; BOOT's `logs/` only when GAMES cannot be written (no GAMES partition, its first-boot setup not
  finished, mounted read-only, a failed mount or write), with why. The failure screens say where once the record is
  written: "Logs: GAMES, PaperPlane/logs" or "Logs: BOOT, logs". The soak and slot tests' own files stay on BOOT.
- **Versions:** `MAJOR.MINOR.PATCH`, each 0-999 (was `YYYY.MM.N`). Test images are `0.0.N`, below every release.
- **Index format 2:** `PPINDEX 2` with a `base=` line; the release file names `UPDATE_STABLE`, `UPDATE_BETA` and
  `UPDATE_FILES` instead of one `UPDATE_URL`. A test image's `--update-url` names a test server whose layout
  `tools/serve_updates.py` serves.
