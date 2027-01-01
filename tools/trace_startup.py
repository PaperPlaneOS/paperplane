#!/usr/bin/env python3
"""Trace each device's start-up path under the BusyBox that runs it on the device, in Docker.

Run with: python3 -I tools/trace_startup.py [--device a10mini-v4|rg-sp|all] [--out DIR] [--system DIR]

system/init and system/lib/paperplane/boot.sh start with "#!/bin/busybox-boot sh", the small start-up BusyBox
(packages/busybox). Host shells cannot show what it does with them, so this stages each device's root with its
builder's own functions and a stand-in frontend, and boots it read-only in an arm64 container (the image
tools/build_busybox_h700.sh builds) as PID 1 under strace: plain and test boot, with and without set -x, and once
without /proc.

Checks (each failure is listed under BAD, exit 1): the first frame is reached; the pp_start stamps appear only on a
test boot, all of them and in order; every exec is /init, the interpreter, one of its applets, boot.sh or the stand-in;
every command before the first frame is a builtin, a function or an applet in the pinned applet table, and boot.sh's
list equals tests/fixtures/first-frame/census.json (the services subshell's is within its set); none reads the device's
facts; without /proc, nothing touches it before init mounts it; a plain and a test boot leave the same /run files.
Exit 2 when Docker, the container image or the busybox-boot binary is missing. Writes only under --out (or a temporary
folder) and in the container.
"""

import argparse
import difflib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND = "paperplane"
BUILD_ID = "pp-trace"
DEVICES = ("a10mini-v4", "rg-sp")
STAMPS_FRONTEND = ["init", "init_again", "init_proc", "boot", "mount_run", "mount_tmp", "mount_sys", "mount_shm",
                   "console", "services", "modules_done", "frontend_exec"]
STAMPS_MENU = STAMPS_FRONTEND[:10] + ["menu_exec"]
STARTUP = ("/init", "/lib/paperplane/boot.sh")
# Where a trace ends: the stand-in frontend (the first frame), and on the text menu's route the input
# daemon (boot.sh starts it just before the menu; it runs on the full BusyBox, its own #! line) and the
# stand-in menu.
STANDINS = ("/frontend/paperplane/start.sh", "/lib/paperplane/menu.sh", "/lib/paperplane/inputd.sh")
RUNS = (("plain", "B", False), ("test", "B", False), ("plain", "B", True), ("test", "B", True), ("plain", "A", False))


def load(name, rel):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


v4 = load("image.boot.rockchip", "image/boot/rockchip.py")
games_lib = sys.modules["image.games"]
wireless_lib = sys.modules["image.wireless"]
root_lib = sys.modules["image.root"]
h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
common = sys.modules["image.common"]
games = sys.modules["image.games"]


def container_image() -> str:
    with open(os.path.join(ROOT, "packages", "busybox", "pins.json")) as fh:
        return json.load(fh)["build"]["container"]["image_tag"]


def write(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w" if isinstance(data, str) else "wb") as fh:
        fh.write(data)
    os.chmod(path, mode)


FRONTEND_STANDIN = r'''#!/bin/busybox sh
# The stand-in frontend (tools/trace_startup.py): its start is the first frame. It writes what it sees.
B=/bin/busybox
T=/trace
$B cp /trace/x-services.txt $T/x-services-at-frame.txt 2>/dev/null
$B env | $B sort > $T/frontend-env.txt
$B cat /dev/kmsg > $T/kmsg.txt
for p in /proc/[0-9]*; do
  echo "${p#/proc/} $($B readlink $p/exe 2>/dev/null) :: $($B tr '\0' ' ' 2>/dev/null < $p/cmdline)"
done > $T/procs.txt
for f in /run/paperplane/*; do
  [ -f "$f" ] || continue
  echo "== ${f##*/}"; $B cat "$f"
done > $T/run-files.txt 2>&1
$B ls /run/paperplane > $T/run-ls.txt 2>&1
: > $T/done
exec $B sleep 1000
'''

U1 = r'''#!/bin/sh
# u1.sh ROOT MODE TRACE CMDLINE KENV: runs as root of a user namespace with its own pid namespace; makes
# the stand-in /dev, and /proc as MODE needs (B: mounted, with the device's command line bound over
# /proc/cmdline; A: none, a proc mount at /.procref only so that init's own proc mount is allowed), then
# starts /init as PID 1 of a second user, mount, network and pid namespace after pivot_root, with the
# kernel's environment (HOME=/ TERM=linux and KENV). The root stays read-only; /trace is bound to TRACE.
set -eu
R=$1; MODE=$2; TRACE=$3; CMDLINE=$4; KENV=$5
mount --bind "$R" "$R"
mount --bind "$TRACE" "$R/trace"
mount -t tmpfs -o mode=0755 tmpfs "$R/dev"
for n in null zero full random urandom tty; do : > "$R/dev/$n"; mount --bind "/dev/$n" "$R/dev/$n"; done
: > "$R/dev/kmsg"
: > "$R/dev/tty1"; mount --bind "$(tty)" "$R/dev/tty1"
case $MODE in
  A) mount -t proc proc "$R/.procref" ;;
  B) mount -t proc proc "$R/proc"; mount --bind "$CMDLINE" "$R/proc/cmdline" ;;
esac
exec unshare -U -r -m -n -p -f --kill-child /bin/sh -c '
mount --rbind "$1" "$1" && cd "$1" && pivot_root . .oldroot && cd / &&
exec /bin/busybox sh -c "/bin/busybox umount -l /.oldroot && exec /bin/busybox setsid /bin/busybox env -i HOME=/ TERM=linux $2 /init"' sh "$R" "$KENV"
'''

INNER = r'''set -u
/in/busybox sh -c help > /out/help-busybox.txt 2>&1
[ -x /in/busybox-boot ] && /in/busybox-boot sh -c help > /out/help-busybox-boot.txt 2>&1
for run in $RUNS; do
  d=/out/$run; mkdir -p $d/trace
  mode=$(cat /in/$run/mode); kenv=$(cat /in/$run/kenv)
  script -q -f -e -c "strace -f -qq -s 256 -o $d/strace.txt -e trace=%file,%process unshare -U -r -m -p -f --kill-child /h/u1.sh /in/$run/root $mode $d/trace /in/$run/cmdline '$kenv'" \
    $d/tty.txt </dev/null >/dev/null 2>&1 &
  sp=$! i=0
  # Ends as soon as the first frame is reached; the limit only catches a hang (20 s was too short on a loaded host).
  while [ $i -lt 1800 ] && [ ! -e $d/trace/done ]; do sleep 0.1; i=$((i+1)); done
  if [ -e $d/trace/done ]; then echo "run $run: reached the first frame"; else echo "run $run: TIMEOUT"; fi
  for p in /proc/[0-9]*; do
    case "$(tr '\0' ' ' 2>/dev/null < "$p/cmdline")" in
      "unshare "*"/h/u1.sh /in/$run/root "*) kill -KILL "${p#/proc/}" 2>/dev/null ;;
    esac
  done
  wait $sp 2>/dev/null
  sleep 0.3
done
'''


# ------------------------------------------------------------------ staging ---

def full_busybox() -> bytes:
    with open(os.path.join(ROOT, "chips", "rk3326", "chip.json")) as fh:
        bb = json.load(fh)["busybox"]
    blob = common.extract_deb_member(common.busybox_deb(ROOT, bb), bb["deb_member"])
    if common.sha256_bytes(blob) != bb["binary_sha256"]:
        raise SystemExit("the full BusyBox is not the pinned binary")
    return blob


def stage(device: str, dest: str, system: str, busybox: bytes, busybox_boot: str) -> dict:
    """The device's root as its builder stages it; returns {"plain": cmdline, "test": cmdline, "applets":
    [the interpreter's applets]}."""
    if device == "a10mini-v4":
        pins = v4.load_pins()
        device_dir = os.path.join(ROOT, pins["device"]["path"])
        common.stage_rootfs(dest, system or os.path.join(ROOT, pins["system"]), busybox, BUILD_ID)
        if busybox_boot:
            pin = games.load_busybox_boot_pin(pins, v4.MANIFEST, ROOT)
            bb_boot = games.read_busybox_boot(busybox_boot, pin, v4.MANIFEST)
            write(os.path.join(dest, games.BUSYBOX_BOOT_PATH), bb_boot["blob"], 0o755)
            bb_report = bb_boot["report"]
        else:
            bb_report = root_lib.stage_busybox_boot(dest, root_lib.load_busybox_boot(pins, v4.MANIFEST, ROOT))
        common.write_modules_list(dest, ())
        boot = v4.load_boot_record(device_dir, pins)
        cut = boot["record"].get(v4.SD_POWERCUT_KEY)
        if cut:
            write(os.path.join(dest, v4.SD_POWERCUT_CONF), v4.sd_powercut_conf(cut, boot["source"]))
        wireless = wireless_lib.load_record(device_dir, pins, wireless_lib.firmware_manifest(pins))
        if wireless:
            write(os.path.join(dest, common.PPWIFI_DEVICE_CONF), wireless_lib.wifi_device_conf(wireless, pins, True))
        write(os.path.join(dest, common.GAMES_LAYOUT_FILE), common.games_layout_text())
        common.stage_device_facts(dest, common.load_device_facts(device_dir, pins))
        startup = games.check_startup_scripts(dest, None, {games.BUSYBOX_FULL_PATH: common.read_applets(busybox),
                                                           games.BUSYBOX_BOOT_PATH: bb_report["applets"]})
        return {"plain": v4.compose_bootargs(FRONTEND, boot["kernel_args"], False),
                "test": v4.compose_bootargs(FRONTEND, boot["kernel_args"], True),
                "applets": bb_report["applets"], "interpreter": "/bin/busybox-boot", "startup": startup}
    pins = h700.load_pins()
    device_dir = os.path.join(ROOT, pins["device"]["path"])
    record = h700.load_device_record(pins)
    common.stage_rootfs(dest, system or os.path.join(ROOT, pins["system"]), busybox, BUILD_ID)
    common.copy_overlay(dest, os.path.join(device_dir, pins["device"]["overlay"]))
    write(os.path.join(dest, h700.LOADER_CONF), h700.loader_conf({"sectors": 1, "logger_sha256": "0" * 64}))
    bb_boot = root_lib.load_busybox_boot(pins, h700.MANIFEST, ROOT, busybox_boot)
    pin = {"applets": bb_boot["report"]["applets"]}
    write(os.path.join(dest, games_lib.BUSYBOX_BOOT_PATH), bb_boot["blob"], 0o755)
    wireless = h700.wireless_record(pins)
    write(os.path.join(dest, common.PPWIFI_DEVICE_CONF), wireless_lib.device_conf(wireless["record"], {}, True))
    write(os.path.join(dest, common.GAMES_LAYOUT_FILE), common.games_layout_text())
    write(os.path.join(dest, "etc", "paperplane-modules"), "")
    common.stage_device_facts(dest, common.load_device_facts(device_dir, pins))
    words = list(record["kernel_args"])
    startup = games_lib.check_startup_scripts(dest, None, {games_lib.BUSYBOX_FULL_PATH: common.read_applets(busybox),
                                                      games_lib.BUSYBOX_BOOT_PATH: pin["applets"]})
    return {"plain": " ".join(words + [f"frontend={FRONTEND}"]),
            "test": " ".join(words + ["pp_testlog=1", f"frontend={FRONTEND}", "pp_entry=test"]),
            "applets": pin["applets"], "interpreter": "/bin/busybox-boot", "startup": startup}


def add_xtrace(root: str) -> None:
    """set -x as line 2 of init and boot.sh; boot.sh's two background starts send their child's first
    xtrace line (made before its own redirections) to /trace/x-bg.txt and the services subshell's xtrace
    to /trace/x-services.txt. Nothing else changes (the copy is the run's only)."""
    for rel in ("init", "lib/paperplane/boot.sh"):
        path = os.path.join(root, rel)
        with open(path) as fh:
            lines = fh.read().split("\n")
        lines.insert(1, "set -x")
        text = "\n".join(lines)
        if rel.endswith("boot.sh"):
            for old, new in (('    services_timer </dev/null >/dev/null 2>&1 &\n',
                              '    { services_timer </dev/null >/dev/null 2>>/trace/x-services.txt & } 2>>/trace/x-bg.txt\n'),
                             ('    setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>&1 &\n',
                              '    { setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>&1 & } 2>>/trace/x-bg.txt\n')):
                if text.count(old) != 1:
                    raise SystemExit(f"boot.sh: the line {old.strip()!r} is not there once")
                text = text.replace(old, new)
        with open(path, "w") as fh:
            fh.write(text)


def prepare(inp: str, devices, system, busybox_boot) -> dict:
    busybox = full_busybox()
    write(os.path.join(inp, "busybox"), busybox, 0o755)
    info = {}
    for device in devices:
        base = os.path.join(inp, "stage-" + device)
        info[device] = stage(device, base, system, busybox, busybox_boot)
        if device == "rg-sp":
            shutil.copyfile(os.path.join(base, games_lib.BUSYBOX_BOOT_PATH), os.path.join(inp, "busybox-boot"))
            os.chmod(os.path.join(inp, "busybox-boot"), 0o755)
        for kind, mode, xtrace in RUNS:
            run = f"{device}-{kind}-{mode}{'x' if xtrace else ''}"
            root = os.path.join(inp, run, "root")
            shutil.copytree(base, root, symlinks=True)
            for rel in ("trace", ".oldroot", ".procref"):
                os.makedirs(os.path.join(root, rel), exist_ok=True)
            write(os.path.join(root, "frontend", FRONTEND, "start.sh"), FRONTEND_STANDIN, 0o755)
            write(os.path.join(root, "lib", "paperplane", "menu.sh"), FRONTEND_STANDIN, 0o755)
            if xtrace:
                add_xtrace(root)
            write(os.path.join(inp, run, "cmdline"), info[device][kind] + "\n")
            write(os.path.join(inp, run, "mode"), mode + "\n")
            write(os.path.join(inp, run, "kenv"), ("pp_testlog=1" if kind == "test" else "") + "\n")
        shutil.rmtree(base)
    return info


# ------------------------------------------------------------------ reading ---

def text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def stamps(out, run):
    return [l.split("pp_start: ", 1)[1] for l in text(os.path.join(out, run, "trace", "kmsg.txt")).splitlines()
            if "pp_start: " in l]


def strace_lines(out, run):
    """strace.txt with every call strace split ("<unfinished ...>" ... "<... NAME resumed>", more often on a loaded
    host, where other processes' calls come between) put back on one line, at the place it began."""
    lines, open_at = [], {}
    for line in text(os.path.join(out, run, "strace.txt")).splitlines():
        m = re.match(r'(\d+) +<\.\.\. \w+ resumed>(.*)$', line)
        if m and m.group(1) in open_at:
            i = open_at.pop(m.group(1))
            lines[i] = lines[i][:-len(" <unfinished ...>")] + m.group(2)
            continue
        m = re.match(r'(\d+) .* <unfinished \.\.\.>$', line.rstrip())
        if m:
            open_at[m.group(1)] = len(lines)
            line = line.rstrip()
        lines.append(line)
    return lines


def execs(out, run):
    """Every successful execve from /init's on, up to the stand-in's: [(path, argv)]."""
    found, pending, seen = [], {}, False
    for line in strace_lines(out, run):
        r = re.match(r'(\d+) +<\.\.\. execve resumed>.*= (-?\d+)', line)
        if r:
            call = pending.pop(r.group(1), None)
            if call is None or r.group(2) != "0":
                continue
            path, argv = call
        else:
            m = re.match(r'(\d+) +execve\("([^"]*)", \[(.*?)\]', line)
            if not m:
                continue
            pid, path, argv = m.group(1), m.group(2), re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(3))
            if line.rstrip().endswith("<unfinished ...>"):
                pending[pid] = (path, argv)
                continue
            if not re.search(r"\) += 0$", line.rstrip()):
                continue
        if path == "/init":
            seen = True
        if seen:
            found.append((path, argv))
            if path in STANDINS:
                break
    return found


def proc_before_mount(out, run):
    """Syscalls naming /proc between the exec of /init and init's proc mount (that mount last)."""
    seen, found = False, []
    for line in strace_lines(out, run):
        if re.match(r'\d+ +execve\("/init"', line):
            seen = True
            continue
        if not seen:
            continue
        if re.search(r'mount\("proc", "/proc"', line):
            found.append("MOUNT: " + line.split(" ", 1)[1].strip())
            break
        if '"/proc' in line:
            found.append(line.split(" ", 1)[1].strip())
    return found


def builtins_of(out, name):
    """The shell's builtins from its "help": the sorted list after the heading; with FEATURE_SH_STANDALONE
    the applets follow in a second sorted list, which starts where the order breaks."""
    words = text(os.path.join(out, name)).split()
    found = []
    if "." in words:
        for w in words[words.index("."):]:
            if found and w < found[-1]:
                break
            found.append(w)
    return set(found)


def xcommands(body):
    """The commands in xtrace output: the text after each "+ ", first line only."""
    found = []
    for piece in re.split(r"(?:^|\n)\+ ", body.replace("\r", ""))[1:]:
        piece = piece.strip()
        if piece:
            found.append(piece.split("\n")[0].strip())
    return found


def functions_of(root):
    names = set()
    for rel in ("init", "lib/paperplane/boot.sh", "lib/paperplane/common.sh"):
        names.update(re.findall(r"^\s*([A-Za-z_]\w*)\(\)", text(os.path.join(root, rel)), re.M))
    return names


def classify(cmds, builtins, functions):
    """[(kind, name)] for each command: builtin, function, script (a path), applet (a name, or the
    applet a "/bin/busybox[-boot] <applet>" names)."""
    out = []
    for cmd in cmds:
        try:
            words = shlex.split(cmd)
        except ValueError:
            words = cmd.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words.pop(0)
        if not words:
            continue
        w = words[0]
        if w in functions:
            out.append(("function", w))
        elif w in builtins:
            out.append(("builtin", w))
        elif "/" in w and os.path.basename(w).startswith("busybox"):
            out.append(("applet", words[1] if len(words) > 1 else "?"))
        elif "/" in w:
            out.append(("script", w))
        else:
            out.append(("applet", w))
    return out


def xtrace_parts(out, run):
    """{part: [commands]} before the first frame: init and boot.sh's own process (the console, cut at
    the frontend's start), the services subshell (copied by the stand-in at its start), the two
    background children's first lines."""
    console = text(os.path.join(out, run, "tty.txt")).replace("\r", "")
    cmds = xcommands(console)
    main = []
    for c in cmds:
        if c.startswith("frontend_pid="):
            break
        main.append(c)
    return {"init+boot.sh": main,
            "services": xcommands(text(os.path.join(out, run, "trace", "x-services-at-frame.txt"))),
            "background": xcommands(text(os.path.join(out, run, "trace", "x-bg.txt")))}


def boot_sh_census(classified_main):
    """The applets boot.sh's own process ran, in order, as tests/fixtures/first-frame/census.json lists them."""
    names, started = [], False
    for kind, name in classified_main:
        if kind == "script" and name == "/lib/paperplane/boot.sh":
            started = True
            continue
        if started and kind == "applet":
            names.append(name)
    return names


# Files boot.sh's services timer writes after the first frame (its Wi-Fi step about 2 s on, the settled step): in
# the snapshot at the first frame or not, by the host's timing alone (a loaded host can start the stand-in frontend
# after the Wi-Fi step in one boot of a pair).
TIMER_FILES = ("t_wifi_timer", "wifi_deferred", "t_settled")


def drop_timer_files(s):
    """run-files.txt ("== name" then the file's lines) without the timer's files."""
    out, skip = [], False
    for line in s.splitlines(keepends=True):
        if line.startswith("== "):
            skip = line[3:].strip() in TIMER_FILES
        if not skip:
            out.append(line)
    return "".join(out)


def norm(s):
    return re.sub(r"\b\d+\b", "N", re.sub(r"\d+\.\d+", "N.N", s.replace("\r", "")))


def analyse(out, info) -> tuple:
    report, bad = [], []
    with open(os.path.join(ROOT, "tests", "fixtures", "first-frame", "census.json")) as fh:
        census = json.load(fh)["devices"]
    for device, dinfo in info.items():
        table = set(dinfo["applets"])
        interp = dinfo["interpreter"]
        builtins = builtins_of(out, "help-busybox-boot.txt" if device == "rg-sp" else "help-busybox.txt")
        report.append(f"## {device}: interpreter /bin/busybox-boot -> {interp}; applet table ({len(table)}): "
                      + (" ".join(sorted(table)) if len(table) < 20 else "the full BusyBox's"))
        report.append("  builder's start-up check: " + json.dumps(dinfo["startup"], sort_keys=True))
        for kind, mode, xtrace in RUNS:
            run = f"{device}-{kind}-{mode}{'x' if xtrace else ''}"
            done = os.path.exists(os.path.join(out, run, "trace", "done"))
            st = stamps(out, run)
            report.append(f"{run}: first frame {'reached' if done else 'NOT reached'}; stamps: {' '.join(st) or 'none'}")
            if not done:
                bad.append(f"{run}: the first frame was not reached")
                continue
            want = [] if kind == "plain" else (STAMPS_FRONTEND if mode == "B" else STAMPS_MENU)
            if st != want:
                bad.append(f"{run}: stamps {st}, expected {want}")
            ex = execs(out, run)
            report.append("  execs: " + " | ".join(f"{p} [{' '.join(a[:2])}]" for p, a in ex))
            allowed = ("/init", "/bin/busybox-boot", "/proc/self/exe") + STARTUP + STANDINS
            other = [p for p, _a in ex if p not in allowed]
            if other:
                bad.append(f"{run}: exec of {other} before the first frame (a command outside the interpreter)")
            for p, a in ex:
                if p == "/proc/self/exe" and a and a[0] not in table:
                    bad.append(f"{run}: /proc/self/exe ran {a[0]}, not in the applet table")
                if p == "/bin/busybox-boot" and (len(a) < 2 or a[1] not in table):
                    bad.append(f"{run}: /bin/busybox-boot ran {a[1:2]}, not in the applet table")
            procs = text(os.path.join(out, run, "trace", "procs.txt")).splitlines()
            n = 0
            for line in procs:
                exe, _sep, cmd = line.partition(" :: ")
                words = cmd.split()
                if not any(w in STARTUP for w in words[:3]):
                    continue
                n += 1
                report.append("  process: " + line.strip())
                if exe.split()[-1:] != [interp] or words[:2] != ["/bin/busybox-boot", "sh"]:
                    bad.append(f"{run}: a start-up script not run as /bin/busybox-boot sh by {interp}: {line}")
            if n < 2:
                bad.append(f"{run}: only {n} start-up script processes seen")
            if mode == "A":
                pb = proc_before_mount(out, run)
                report.append("  /proc before init's mount: " + (" | ".join(pb) or "(none)"))
                others = [x for x in pb[:-1] if not (
                    x.startswith('readlinkat(AT_FDCWD, "/proc/self/exe"') and "= -1 ENOENT" in x)
                    and not (x.startswith("execve(") and x.endswith("= 0") and '"/proc/self' not in x)]
                if not pb or not pb[-1].startswith("MOUNT:") or not pb[-1].endswith("= 0") or others:
                    bad.append(f"{run}: /proc used before init's mount, or the mount failed: {pb}")
            if xtrace:
                parts = xtrace_parts(out, run)
                functions = functions_of(os.path.join(os.path.dirname(out), "in", run, "root"))
                used = {}
                for part, cmds in parts.items():
                    for k, name in classify(cmds, builtins, functions):
                        used.setdefault(k, {}).setdefault(name, set()).add(part)
                for k in ("applet", "script", "builtin", "function"):
                    report.append(f"  {k}s: " + "; ".join(f"{n} ({','.join(sorted(p))})"
                                                         for n, p in sorted(used.get(k, {}).items())))
                # The device's facts are never read on the way to the first frame.
                facts = [c for cmds in parts.values() for c in cmds
                         if c.split()[:1] == ["device_facts"]
                         or (c.split()[:1] in (["."], ["source"]) and "paperplane-device" in c)]
                if facts:
                    bad.append(f"{run}: the device facts read before the first frame: {facts[:3]}")
                missing = sorted(set(used.get("applet", {})) - table)
                if missing:
                    bad.append(f"{run}: applets before the first frame that {interp} lacks: {missing}")
                main = boot_sh_census(classify(parts["init+boot.sh"], builtins, functions))
                bg = [n + " &" for k, n in classify(parts["background"], builtins, functions)
                      if k == "applet" and n == "setsid"]
                got = main + bg
                report.append("  boot.sh's applets in order: " + " ".join(got))
                if got != census[device]["boot.sh"]:
                    bad.append(f"{run}: boot.sh's applets {got} are not the census's {census[device]['boot.sh']}")
                svc = sorted({n for k, n in classify(parts["services"], builtins, functions) if k == "applet"})
                report.append("  services subshell's applets: " + " ".join(svc))
                # The subshell races the frontend's start, so by the first frame it may not have run them all yet.
                if not set(svc) <= set(census[device]["other processes"]):
                    bad.append(f"{run}: the services subshell's applets {svc} are not among the census's")
        a = norm(drop_timer_files(text(os.path.join(out, f"{device}-plain-B", "trace", "run-files.txt"))))
        b = norm(drop_timer_files(text(os.path.join(out, f"{device}-test-B", "trace", "run-files.txt"))))
        if a != b:
            bad.append(f"{device}: the /run files of a plain and a test boot differ:\n" + "\n".join(
                difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=1)))
    return report, bad


# --------------------------------------------------------------------- main ---

def docker_ready(image) -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--device", choices=DEVICES + ("all",), default="all")
    parser.add_argument("--out", help="keep the inputs, traces and report here (default: a temporary folder)")
    parser.add_argument("--system", help="the system/ folder to stage (default: the manifests'); a scratch copy "
                                         "for a deliberate break")
    parser.add_argument("--busybox-boot", help="the RG SP's busybox-boot (default: the manifest's, from the build "
                                               "cache: tools/pkg.py builds it when missing)")
    args = parser.parse_args(argv)
    devices = DEVICES if args.device == "all" else (args.device,)
    image = container_image()
    if not docker_ready(image):
        print(f"SKIP: no docker or no image {image} (tools/build_busybox_h700.sh makes it)")
        return 2
    if "rg-sp" in devices and args.busybox_boot and not os.path.isfile(args.busybox_boot):
        print(f"SKIP: no busybox-boot at {args.busybox_boot}")
        return 2
    work = os.path.abspath(args.out) if args.out else tempfile.mkdtemp(prefix="pp-trace-")
    inp, out, harness = os.path.join(work, "in"), os.path.join(work, "out"), os.path.join(work, "h")
    for d in (inp, out, harness):
        if os.path.exists(d):
            shutil.rmtree(d)
        os.makedirs(d)
    try:
        info = prepare(inp, devices, args.system and os.path.abspath(args.system), args.busybox_boot)
        write(os.path.join(harness, "u1.sh"), U1, 0o755)
        runs = [f"{d}-{k}-{m}{'x' if x else ''}" for d in devices for k, m, x in RUNS]
        name = f"pp-s3-trace-{os.getpid()}"
        r = subprocess.run(["docker", "run", "--rm", "-i", "--name", name, "--pull=never", "--platform", "linux/arm64",
                            "--network", "none", "--cap-add", "SYS_ADMIN", "--security-opt", "systempaths=unconfined",
                            "--security-opt", "apparmor=unconfined", "-v", f"{inp}:/in:ro", "-v", f"{harness}:/h:ro",
                            "-v", f"{out}:/out", "-e", "RUNS=" + " ".join(runs), "-e", "TZ=UTC",
                            image, "bash", "-c", INNER],
                           capture_output=True, text=True, timeout=3600)
        report = [r.stdout.rstrip("\n")]
        if r.returncode != 0:
            report.append(r.stderr)
        more, bad = analyse(out, info)
        report += more
        text_out = "\n".join(report) + "\n" + ("BAD:\n" + "\n".join(bad) if bad else "OK") + "\n"
        with open(os.path.join(work, "report.txt"), "w") as fh:
            fh.write(text_out)
        print(text_out, end="")
        return 1 if bad else 0
    finally:
        if not args.out:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
