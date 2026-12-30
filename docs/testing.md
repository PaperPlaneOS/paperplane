# Testing

Every test runs on the host; no test needs a device. Programs and scripts that run on a device are tested against
stand-ins for the hardware, and images are built and inspected as data. What can only be seen on a device is
checked with a test image, whose boots write records that the host tools read.

## Test layers

| Layer | Location | What it checks |
| --- | --- | --- |
| Unit | `tests/unit/` | Loaders, schemas, parsers, the build tools, the repository itself |
| Behaviour | `tests/behaviour/` | The system's scripts and programs run against stand-ins: Wi-Fi, Bluetooth, time, file transfer, SSH, start-up, power-off, the boot control record |
| Integration | `tests/integration/` | Images built from real and synthetic inputs: what the builder writes and what it refuses |

Fixtures are in `tests/fixtures/`, shared test code in `tests/lib/`, and test kits in `tests/kits/`. The menu's
tests are in its own repository and run the same way
([its `docs/testing.md`](https://github.com/PaperPlaneOS/paperplane-menu/blob/main/docs/testing.md)).

## Tiers

`tools/run_suites.py` runs the jobs listed in `tests/suites.json` by tier, in parallel.

| Tier | When |
| --- | --- |
| `fast` | After each change |
| `full` | Before a commit; it includes the fast tier's jobs |

```sh
python3 -I tools/run_suites.py --tier fast
python3 -I tools/run_suites.py --tier full
python3 -I tools/run_suites.py --tier full --only test_wifi,test_xfer
python3 -I tests/behaviour/test_wifi.py
```

The last form runs one test file by itself. `tools/dev test fast` and `tools/dev test full` run both
repositories' tiers in a container and first build what they read ([development.md](development.md#testing)). Useful
options of the runner:

| Option | Effect |
| --- | --- |
| `--only NAMES` | Only the named jobs, comma-separated |
| `--layer LAYER` | Only the jobs of one layer: `unit`, `behaviour` or `integration` |
| `--fail-fast` | Stop at the first failed or timed-out job and print the end of its log |
| `--no-alone` | Leave out the timing jobs, for a run on a busy machine |
| `--no-prepare` | Leave out the tier's prepare steps, for `--only` with jobs that do not read what they build |
| `--list` | List the jobs and run nothing |
| `--preflight` | Check the built inputs the selected jobs read, and run nothing |
| `--recheck` | After a failed run, run each failed job again by itself; the run still fails |
| `--repeat N` | Run the tier N times, stopping at the first failed round |

The runner's header describes every option and the format of `tests/suites.json`.

Logs are written to `work/suites/<tier>/`: one log per job, `summary.txt` with one line per job, and
`progress.txt`, which grows as jobs finish. Each job runs in a session of its own; every process and Docker
container it started is stopped when it ends.

## Built inputs and the preflight

Many jobs read built inputs that are not in git: the kernels, the boot loaders, Mesa, the Debian library sets and
the Ports builds under `work/`. They are listed with their build commands under `"inputs"` in `tests/suites.json`.
Before anything runs, the runner checks the inputs of the selected jobs. A missing input that a job needs stops the
run within seconds, with exit status 3 and the command that builds it; a missing input that a job only uses makes
its tests skip.

One command prepares a pair of fresh clones for both repositories' full tiers:

```sh
python3 -I tools/prepare_tests.py
```

It builds each of PaperPlane's inputs that is missing, and each kernel, boot loader, Mesa build and Bluetooth agent
that is not the pinned build, with its own tool; then the menu's inputs in its `out/` folder; then it runs both
repositories' preflights. It never builds into a folder reached through a symbolic link, and reports such a folder
with its build command instead. The first run on a machine downloads the pinned sources and takes a long time;
later runs build only what changed.

| Option | Effect |
| --- | --- |
| `--menu DIR` | The menu's checkout (default `PAPERPLANE_MENU`, else `../paperplane-menu`) |
| `--check-inputs` | Build none of PaperPlane's inputs; name each missing one with its build command |
| `--dry-run` | List every step and whether it would run |
| `--lock FILE` | Run each step that uses Docker under `lockf -k FILE`, to keep it apart from other Docker work |
| `--logs DIR` | Where each step's log goes (default `work/prepare-tests/`) |

At the end it prints the commands that run both full tiers, including the five settings the menu's full tier needs.

## Requirements of the tests

Several jobs use Docker. `test_games_setup` and `test_fat_repair` run privileged containers for loop devices.

The timing jobs (`"alone": true` in `tests/suites.json`) check real time limits, such as how long the power-off
waits for a module to unload. The runner gives each the whole machine. Run the full tier by itself, not beside an
image build or another test run, as other load changes their timing.

## Rules for tests

- A test checks behaviour, not the shape of the code.
- A test waits for an event (a log line, a file, a count of calls, a process's exit), never for a fixed time. A
  time limit around such a wait guards against a hang and is marked with a comment that says so.
  `tools/wallclock_check.py` checks this in both repositories.
- A failing test is investigated to its cause. A job that passes when run again still counts as failed.

## Test images

A test image is a device's image built with a test kit:

```sh
tools/make_image.sh --device a10mini-v4 paperplane --test tests/kits/testlog
```

A kit is a folder `tests/kits/<name>/` with a `kit.json`, read by `image/testkit.py`: the devices it is for, the
test words for each boot entry, and on the H700 a sequence of boot entries with the card's `README.txt`. Everything
a test image has that a plain image lacks comes from the kit, and the builder refuses a test word on a plain image.
A new kind of test image is a new kit, not new builder code. A test image takes the development version `0.0.N`
(`--dev-version N`) and trusts the development update key as well as the release keys ([updates.md](updates.md)).

A boot whose kernel command line has `pp_testlog=1` is a test boot. It writes a record of the boot to
`PaperPlane/logs/` on the `GAMES` partition, as `system-<n>.txt` and `system-<n>.csv`, beside the menu's own logs
of the same boot. A plain boot writes a record only when something fails or when Settings > General > Diagnostic
logs is on. Network names and addresses are masked in every record. Logging and checks for tests run only on a test
boot.

The test words are listed in `manifest/test-words.json`; each chip's `chip.json` says what each word does in its
`frontend_args` and `entry_args`. `pp_livelog=1`, with `pp_testlog=1`, is for chasing a hang on an H700 device: the
menu writes its log to the card every 2 seconds and starts `system/lib/paperplane/livelog.sh`, which adds a line a
second to `PaperPlane/logs/live-<n>.txt` with kernel messages and regulator and display changes. Only a diagnostic
kit (`tests/kits/diag<N>-<device>`) sets it; without the word none of it runs.

The records are read on the host with `tools/trace_startup.py` and `tools/initcall_times.py`.
