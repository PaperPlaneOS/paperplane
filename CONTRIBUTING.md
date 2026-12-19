# Contributing to PaperPlane

PaperPlane is developed in two repositories: this one, for the system, the boot chain and the image builder, and
[paperplane-menu](https://github.com/PaperPlaneOS/paperplane-menu), for the game menu. A change that spans both is
sent as one pull request to each.

## Building and testing

[docs/building.md](docs/building.md) describes the requirements and the builds, and
[docs/testing.md](docs/testing.md) the tests. The main commands are:

```sh
python3 -I tools/prepare_tests.py               # once, and after a change to a pinned input
python3 -I tools/run_suites.py --tier fast      # after each change
python3 -I tools/run_suites.py --tier full      # before a pull request, by itself
```

## Changes

A good change does one thing, comes with tests for what it changes, and leaves everything else as it was.

- A test checks behaviour, not the shape of the code, and waits for events rather than for time.
- Start-up time and the time to start and leave a game are the project's first priorities. A change on either
  path states its effect, measured on a device; a change that makes either slower needs a strong reason.
- Allwinner H700 settings apply to the whole chip. Every H700 device shares the kernel, the boot loader, the kernel
  arguments and the system configuration; only what a board wires differently goes in its device folder.
- A change to what a device does or shows is discussed in an issue first.
- Every upstream file a build reads is pinned by URL and SHA-256. A binary with no source to build from goes in
  `prebuilt/`, with its origin and hash in `prebuilt/PREBUILT.json` and its terms in `THIRD_PARTY.md`.
- A changed build input is a new build: rebuild the package (`python3 -I tools/pkg.py build NAME`) and update its
  lock in `locks/` in the same change.
- Logging and checks added for tests run only on a test boot (`pp_testlog=1`).
- A change that makes a page in `docs/` wrong updates that page in the same change.

Facts about hardware (device nodes, pins, voltages, timings, boot loader offsets) come from a source that can be
named: a device tree, stock firmware, published source code at a known version, or a boot record. State in the pull
request which facts were seen on a device and which were read from a source.

Downloaded firmware is not run on the host.

## Code style

Follow the code around the change. Python tools use only the standard library and run with `python3 -I`. Scripts
that run on a device are BusyBox `ash` scripts and use no other shell's features. Device and chip data are JSON,
checked against the schemas in `schema/`.

Comments are short and explain why, not what; most code needs none. Update or remove a comment when its code
changes.

## Licences

PaperPlane's own code is licensed under GPL-3.0-or-later. A new source file starts with the line
`SPDX-License-Identifier: GPL-3.0-or-later` in the file's comment syntax. The changes to GPL-2.0 projects keep their
terms: the Linux kernel patches and device trees (as each file's header states), the U-Boot changes, and the boot
control tool `ppbootctl`, which shares its code with U-Boot (GPL-2.0-only). Patches and build configurations for
other projects follow those projects' licences.

Code from other open-source projects may be used where its licence allows. Record its source and licence in
`THIRD_PARTY.md`.

## Reporting bugs

Report bugs as GitHub issues. Include the device, the version shown in Settings > General > About, what you did,
what you expected and what happened.

Attach the diagnostic logs. Turn on Settings > General > Diagnostic logs, make the problem happen again, power the
device off from the menu, and attach the `PaperPlane/logs/` folder from the `GAMES` partition. If the card's `BOOT`
partition has a `logs/` folder, attach it too. Network names and addresses are masked in the logs.

## Pull requests

- Base the pull request on `main` and keep it to one subject.
- Say what changed and why, which tests you ran, and on which devices the change was tried.
- Write each commit message to say what changed and why.
- The full tier passes before review. A failing test is investigated to its cause.
