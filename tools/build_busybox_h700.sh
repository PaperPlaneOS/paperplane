#!/bin/bash
# Build busybox-boot, the small start-up BusyBox, in both variants, and test it in a throwaway arm64 Docker
# container. The image's busybox-boot comes from the build cache (tools/pkg.py, packages/busybox: the musl variant);
# this script runs the same recipe into its own folder, never into the cache. How the config is derived and checked:
# packages/busybox/build.sh.
#
#   tools/build_busybox_h700.sh            # both variants (musl, glibc), each built twice and compared, then tested
#   tools/build_busybox_h700.sh glibc      # one variant (or musl), built once, no tests
#   tools/build_busybox_h700.sh test       # the start-up tests, on the outputs already built
#   tools/build_busybox_h700.sh trace      # the applet trace of the start-up path, full BusyBox only
#   tools/build_busybox_h700.sh config     # writes the derived config to work/ (to review and commit)
#
# Sources come from the download cache and are compiled only inside the container (--rm, --network none).
# Output: work/busybox-build/h700/<variant>/ (OUT_ROOT); with both variants also <OUT_ROOT>/repro/ and pins.json.
# Environment: OUT_ROOT, REPRO (0 or 1), TEST (0 or 1), PAPERPLANE_MENU (the menu's checkout, default
# ../paperplane-menu), MENU_H700_OVERLAY and MENU_FRONTEND (the menu's overlays the tests' root gets).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT_ROOT="${OUT_ROOT:-$ROOT/work/busybox-build/h700}"
MENU_DIR="${PAPERPLANE_MENU:-$(cd "$ROOT/.." && pwd)/paperplane-menu}"
MENU_H700_OVERLAY="${MENU_H700_OVERLAY:-$MENU_DIR/frontend/h700/overlay}"
MENU_FRONTEND="${MENU_FRONTEND:-$MENU_DIR/frontend/shared/overlay}"
CONFIG="$ROOT/packages/busybox/boot.config"

# The build environment: the glibc SDK with busybox-boot's build packages (sdk/glibc, set busybox: Debian trixie,
# arm64, packages at one snapshot date), made offline from the download cache by tools/sdk.py when missing. PaperPlane
# image and the snapshot go into the record; the recipe's environment (SOURCE_DATE_EPOCH) too.
BASE_IMAGE="$(python3 -I "$ROOT/tools/sdk.py" get glibc base_image)"
SNAPSHOT="$(python3 -I "$ROOT/tools/sdk.py" get glibc snapshot)"
IMAGE="$(python3 -I "$ROOT/tools/sdk.py" tag glibc busybox)"
recipe() { python3 -I -c 'import json,sys
d=json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."): d=d[int(k)] if isinstance(d, list) else d[k]
print(d)' "$ROOT/packages/busybox/package.json" "$1"; }
SOURCE_DATE_EPOCH="$(recipe build.env.SOURCE_DATE_EPOCH)"
ORIG_SHA256="$(recipe sources.0.sha256)"
DEBIAN_SHA256="$(recipe sources.1.sha256)"

sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }

ensure_image() { python3 -I "$ROOT/tools/sdk.py" image glibc busybox >/dev/null; }

CURRENT=""
cleanup() { [ -z "$CURRENT" ] || docker stop -t 0 "$CURRENT" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# build_one <variant> <output dir> <run name> [config]: config only derives the config. The build is the recipe's
# (packages/busybox/build.sh through tools/pkg.py run), with this variant and mode.
build_one() {
  local variant="$1" out="$2" run="$3" mode="${4:-build}"
  rm -rf "$out" "$out.log"
  mkdir -p "$(dirname "$out")"
  echo "== $variant ($run, $mode): output $out"
  python3 -I "$ROOT/tools/pkg.py" run busybox --out "$out" --env VARIANT="$variant" --env MODE="$mode" 2>&1 \
    | tee "$out.log"
  mv "$out.log" "$out/build.log"
  if [ "$mode" = build ]; then
    (cd "$out" && shasum -a 256 busybox-boot .config > sha256)
  fi
}

# ------------------------------------------------------------------- tests ---
# Writes the test container's scripts into $1 (generated here, not committed separately).
write_harness() {
  local h="$1"
  mkdir -p "$h"
  # u1.sh <root> <mode>: runs as root of a first user namespace with its own pid namespace;
  # makes the stand-in /dev, and /proc as the mode needs, then starts init in a second user,
  # mount, network and pid namespace (so everything made here is locked there), as PID 1, with
  # the kernel's environment, after pivot_root into <root>: HOME, TERM and pp_testlog=1 (a test boot: the kernel
  # hands that command-line word to init's environment; init and boot.sh write their start-up stamps only with
  # it).
  #   A: no /proc; a proc mount at /.procref only so that init's own proc mount is allowed.
  #   B: /proc mounted here with the RG SP's command line bound over /proc/cmdline; init's own
  #      proc mount is then refused (EPERM), so this proc and its command line stay.
  cat > "$h/u1.sh" <<'EOF'
#!/bin/sh
set -eu
R=$1; MODE=$2
mount --bind "$R" "$R"
mount -t tmpfs -o mode=0755 tmpfs "$R/dev"
for n in null zero full random urandom tty; do : > "$R/dev/$n"; mount --bind "/dev/$n" "$R/dev/$n"; done
: > "$R/dev/kmsg"
: > "$R/dev/tty1"; mount --bind "$(tty)" "$R/dev/tty1"
case $MODE in
  A) mount -t proc proc "$R/.procref" ;;
  B) mount -t proc proc "$R/proc"; mount --bind "$R/../cmdline" "$R/proc/cmdline" ;;
esac
# pivot_root refuses a locked new root, so the root is bound again (with its mounts) in there.
exec unshare -U -r -m -n -p -f --kill-child /bin/sh -c '
mount --rbind "$1" "$1" && cd "$1" && pivot_root . .oldroot && cd / &&
exec /bin/busybox sh -c "/bin/busybox umount -l /.oldroot && exec /bin/busybox setsid /bin/busybox env -i HOME=/ TERM=linux pp_testlog=1 /init"' sh "$R"
EOF
  # The stand-in menu (B: pp-menu; A: the text menu's menu.sh). Runs on the full BusyBox, after
  # the start-up path; waits for the services timer's second sleep, then writes what it sees.
  cat > "$h/fake-menu" <<'EOF'
#!/bin/busybox sh
T=/trace
B=/bin/busybox
echo "argv0=$0 args=$*" > $T/menu-argv.txt
$B env | $B sort > $T/menu-env.txt
i=0
while [ $i -lt 60 ] && [ ! -e /run/paperplane/t_wifi_timer ]; do $B sleep 0.1; i=$((i+1)); done
$B ls -la /run/paperplane > $T/run-ls.txt
for f in /run/paperplane/*; do
  [ -f "$f" ] || continue
  echo "== ${f##*/}"; $B cat "$f"
done > $T/run-files.txt
$B cat /dev/kmsg > $T/kmsg.txt
$B cat /proc/mounts > $T/mounts.txt
for p in /proc/[0-9]*; do
  echo "${p#/proc/} $($B readlink $p/exe 2>/dev/null) :: $($B tr '\0' ' ' 2>/dev/null < $p/cmdline)"
done > $T/exe.txt
: > $T/done
exec $B sleep 1000
EOF
  chmod 755 "$h/u1.sh" "$h/fake-menu"
}

# run_tests: every scenario for each binary set (full = the image's BusyBox, with /bin/busybox-boot a link to it;
# glibc and musl = that variant's busybox-boot). init and boot.sh are system/'s on every device and start
# "#!/bin/busybox-boot sh"; tools/trace_startup.py traces each device's own root.
run_tests() {
  local t="$OUT_ROOT/test" variants="$*"
  rm -rf "$t"
  mkdir -p "$t/in"
  write_harness "$t/harness"
  # Inputs from the repository, copied as files (the tree is read only by the container).
  python3 -I - "$ROOT" "$t/in" <<'PY'
import ast, hashlib, json, os, shutil, sys
root, dest = sys.argv[1:]
tree = ast.parse(open(os.path.join(root, "image", "common.py")).read())
vals = {}
for node in tree.body:
    if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in (
            "REQUIRED_APPLETS", "APPLETS_WITHOUT_SYMLINK"):
        vals[node.targets[0].id] = ast.literal_eval(node.value)
links = [a for a in vals["REQUIRED_APPLETS"] if a not in vals["APPLETS_WITHOUT_SYMLINK"]]
open(os.path.join(dest, "links.txt"), "w").write("\n".join(links) + "\n")
pins = json.load(open(os.path.join(root, "chips", "h700", "chip.json")))["busybox"]  # the H700 chip-wide pins
# Debian's package from the download cache (tools/fetch.py checks its SHA-256; no network with PP_OFFLINE=1).
deb = os.path.join(dest, "busybox.deb")
import subprocess
if subprocess.run([sys.executable, "-I", os.path.join(root, "tools", "fetch.py"), "get", "--url", pins["url"],
                   "--sha256", pins["deb_sha256"], "--out", deb]).returncode:
    sys.exit("BusyBox package: not in the download cache")
if hashlib.sha256(open(deb, "rb").read()).hexdigest() != pins["deb_sha256"]:
    sys.exit("BusyBox package hash mismatch")
open(os.path.join(dest, "busybox.sha256"), "w").write(pins["binary_sha256"] + "\n")
PY
  mkdir -p "$t/in/system" "$t/in/frontend"
  (cd "$ROOT/system" && tar -cf - --exclude .DS_Store .) | (cd "$t/in/system" && tar -xf -)
  (cd "$MENU_H700_OVERLAY" && tar -cf - --exclude .DS_Store .) | (cd "$t/in/frontend" && tar -xf -)
  (cd "$MENU_FRONTEND" && tar -cf - --exclude .DS_Store .) | (cd "$t/in/frontend" && tar -xf -)
  for v in $variants; do
    mkdir -p "$t/in/$v"
    cp "$OUT_ROOT/$v/busybox-boot" "$t/in/$v/busybox-boot"
  done
  CURRENT="pp-h700-bb-test-$$"
  echo "== tests: container $CURRENT, output $t"
  # SYS_ADMIN, unmasked /proc paths and no AppArmor only so that unshare can make user namespaces and mount
  # proc in them; the scripts under test run as root of a nested user namespace, where the
  # kernel refuses every write that is not namespaced (kernel.printk, for one).
  docker run --rm -i --name "$CURRENT" --pull=never --platform linux/arm64 --network none \
    --cap-add SYS_ADMIN --security-opt systempaths=unconfined --security-opt apparmor=unconfined \
    -v "$t/in:/in:ro" -v "$t/harness:/h:ro" -v "$t:/out" -e VARIANTS="$variants" -e TZ=UTC \
    "$IMAGE" bash -s <<'INNER' 2>&1 | tee "$t/test.log"
set -uo pipefail
mkdir -p /x && dpkg-deb -x /in/busybox.deb /x
FULL=/x/usr/bin/busybox
[ "$(sha256sum "$FULL" | cut -d' ' -f1)" = "$(cat /in/busybox.sha256)" ] || { echo "full BusyBox hash" >&2; exit 1; }
CMDLINE='root=/dev/mmcblk0p2 rootfstype=ext4 rootwait ro init=/init console=tty0 quiet print-fatal-signals=1 consoleblank=0 vt.global_cursor_default=0 frontend=paperplane pp_entry=small2-lz4'

# make_root <dir> <set> <mode> <xtrace>
make_root() {
  local d="$1" set="$2" mode="$3" x="$4" R="$1/root"
  mkdir -p "$R"
  for p in bin sbin etc lib/paperplane proc sys dev run tmp mnt/games usr/bin usr/lib/aarch64-linux-gnu \
           trace .oldroot .procref; do mkdir -p "$R/$p"; done
  cp "$FULL" "$R/bin/busybox"
  while read -r a; do ln -s busybox "$R/bin/$a"; done < /in/links.txt
  cp -a /in/system/. "$R/"
  cp -a /in/frontend/. "$R/"
  echo "wp1-test" > "$R/etc/paperplane-build-id"
  chmod 755 "$R/init" "$R"/lib/paperplane/* "$R"/frontend/*/start.sh
  printf '%s\n' "$CMDLINE" > "$d/cmdline"
  cp /h/fake-menu "$R/frontend/paperplane/pp-menu"
  [ "$mode" = A ] && cp /h/fake-menu "$R/lib/paperplane/menu.sh"
  chmod 755 "$R/frontend/paperplane/pp-menu" "$R/lib/paperplane/menu.sh"
  if [ "$set" = full ]; then
    ln -s busybox "$R/bin/busybox-boot"
  else
    cp "/in/$set/busybox-boot" "$R/bin/busybox-boot"
    chmod 755 "$R/bin/busybox-boot"
  fi
  for f in "$R/init" "$R/lib/paperplane/boot.sh" "$R/frontend/paperplane/start.sh"; do
    head -n 1 "$f" | grep -qx '#!/bin/busybox-boot sh' || { echo "$f: not #!/bin/busybox-boot sh" >&2; exit 1; }
    if [ "$x" = 1 ]; then sed -i '1a set -x' "$f"; fi
  done
  if [ "$x" = 1 ]; then
    grep -q '^    services_timer </dev/null >/dev/null 2>&1 &$' "$R/lib/paperplane/boot.sh" || { echo "no services line" >&2; exit 1; }
    # Each background child prints its own first xtrace line before its redirections: the brace
    # group's redirection, made before the fork, sends it to x-bg.txt instead of the console, so
    # only one process writes there at a time. The commands themselves are unchanged.
    sed -i 's#^    services_timer </dev/null >/dev/null 2>&1 &$#    { services_timer </dev/null >/dev/null 2>>/trace/x-services.txt \& } 2>>/trace/x-bg.txt#' "$R/lib/paperplane/boot.sh"
    grep -q '^    setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>&1 &$' "$R/lib/paperplane/boot.sh" || { echo "no setsid line" >&2; exit 1; }
    sed -i 's#^    setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>&1 &$#    { setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>\&1 \& } 2>>/trace/x-bg.txt#' "$R/lib/paperplane/boot.sh"
  fi
}

# run_one <name> <set> <mode> <xtrace>: boots the root under strace, waits for the stand-in
# menu's done file (20 s at most), then ends every process of the run.
run_one() {
  local name="$1" d="/out/$1"
  rm -rf "$d"; mkdir -p "$d"
  make_root "$d" "$2" "$3" "$4"
  script -q -f -e -c "strace -f -qq -s 256 -o $d/strace.txt -e trace=%file,%process unshare -U -r -m -p -f --kill-child /h/u1.sh $d/root $3" \
    "$d/tty.txt" </dev/null >/dev/null 2>&1 &
  local sp=$! i=0
  while [ $i -lt 200 ] && [ ! -e "$d/root/trace/done" ]; do sleep 0.1; i=$((i+1)); done
  if [ -e "$d/root/trace/done" ]; then echo "run $name: reached the menu"; else echo "run $name: TIMEOUT"; fi
  for p in /proc/[0-9]*; do
    case "$(tr '\0' ' ' 2>/dev/null < "$p/cmdline")" in
      "unshare "*"/h/u1.sh $d/root "*) kill -KILL "${p#/proc/}" 2>/dev/null ;;
    esac
  done
  wait $sp 2>/dev/null
  sleep 0.3
  left=0
  for p in /proc/[0-9]*; do
    case "$(readlink "$p/exe" 2>/dev/null)" in *"$d/root/"*|/bin/busybox*) left=1 ;; esac
  done
  [ $left = 0 ] || echo "run $name: processes left"
  cp -a "$d/root/trace" "$d/trace"
}

for set in full $VARIANTS; do
  run_one "$set-B" "$set" B 0
  run_one "$set-A" "$set" A 0
  run_one "$set-Bx" "$set" B 1
done

# Direct checks of the binaries: the name as the multiplexer, an applet it lacks, PATH fallback.
"$FULL" sh -c help > /out/ash-help.txt
mkdir -p /out/direct /fb
cp "$FULL" /fb/busybox; ln -s busybox /fb/tail; ln -s busybox /fb/sync
for v in $VARIANTS; do
  o=/out/direct/$v.txt
  mkdir -p /bb/$v; cp "/in/$v/busybox-boot" /bb/$v/busybox-boot
  BB=/bb/$v/busybox-boot
  {
    echo "== $BB sh -c 'echo ok'"; $BB sh -c 'echo ok'; echo "rc=$?"
    echo "== $BB mount (lists mounts)"; $BB mount | head -2; echo "rc=$?"
    echo "== $BB tail (not in it)"; $BB tail /dev/null; echo "rc=$?"
    echo "== PATH=/fb $BB sh -c 'printf \"a\\nb\\n\" | tail -n 1' (falls back to PATH)"
    PATH=/fb $BB sh -c 'printf "a\nb\n" | tail -n 1'; echo "rc=$?"
    echo "== PATH=/fb $BB sh -c 'command -v tail; command -v mount; command -v sleep'"
    PATH=/fb $BB sh -c 'command -v tail; command -v mount; command -v sleep'; echo "rc=$?"
    echo "== PATH=/nonexistent $BB sh -c 'tail'"; PATH=/nonexistent $BB sh -c 'tail' 2>&1; echo "rc=$?"
    echo "== $BB sh -c 'sleep 0.25; echo slept'"; $BB sh -c 'sleep 0.25; echo slept'; echo "rc=$?"
    echo "== $BB sh -c: setsid sleep in the background, kill -KILL to its group, wait (boot.sh's way)"
    $BB sh -c 'setsid sleep 5 & p=$!; sleep 0.2; kill -KILL "-$p"; wait "$p"; echo "wait rc=$?"'
    echo "== $BB insmod /nonexistent.ko"; $BB insmod /nonexistent.ko 2>&1; echo "rc=$?"
    echo "== full: insmod /nonexistent.ko"; "$FULL" insmod /nonexistent.ko 2>&1; echo "rc=$?"
    echo "== $BB --help | head -1"; $BB --help 2>&1 | head -1
  } > "$o" 2>&1
done
echo "== tests done"
INNER
  CURRENT=""
  python3 -I - "$t" full $variants <<'PY'
# Compare the runs: steps (stamps), files under /run/paperplane, notes, the console, the xtrace
# lines; which binary ran each process; every exec on the path to the menu. Data only.
import os, re, sys
t, *sets = sys.argv[1:]
report, bad = [], []

def text(path):
    try:
        return open(path, encoding="utf-8", errors="replace").read()
    except FileNotFoundError:
        return None

def norm(s):
    s = s.replace("\r", "")
    s = s.replace("busybox-boot", "busybox")
    s = re.sub(r"\d+\.\d+", "N.N", s)
    s = re.sub(r"\b\d+\b", "N", s)
    return s

def stamps(run):
    k = text(os.path.join(t, run, "trace", "kmsg.txt")) or ""
    return [l.split("pp_start: ", 1)[1] for l in k.splitlines() if "pp_start: " in l]

def run_files(run):
    s = text(os.path.join(t, run, "trace", "run-files.txt")) or ""
    return norm(s)

def run_names(run):
    s = text(os.path.join(t, run, "trace", "run-ls.txt")) or ""
    return sorted(l.split()[-1] for l in s.splitlines()[1:] if l.split())

def console(run, loop=False):
    s = text(os.path.join(t, run, "tty.txt")) or ""
    s = "\n".join(l for l in s.replace("\r", "").split("\n") if not l.startswith("Script "))
    return norm(no_zero_loop(s) if loop else s)

def no_zero_loop(s):
    """to_ms (system/lib/paperplane/common.sh) takes the leading zeros off the milliseconds one per pass of its loop,
    so its xtrace has one "[ X != 0X ]" and "f=X" pair per leading zero of the uptime it was given: as many as that
    reading has, a different count from run to run. Those pairs are dropped (the test that ends the loop stays), so
    the traces compared do not depend on the uptime read. The scripts are not changed; only the comparison."""
    lines, out, i = s.split("\n"), [], 0
    while i < len(lines):
        m = re.fullmatch(r"\+ '\[' (\S*) '!=' (\S*) \]", lines[i].rstrip("\r"))
        if m and i + 1 < len(lines):
            a = "" if m.group(1) == "''" else m.group(1)
            nxt = lines[i + 1].rstrip("\r")
            if m.group(2) == "0" + a and nxt in (f"+ f={a}",) + (("+ f=''",) if a == "" else ()):
                i += 2
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)

def xtrace(run):
    # Each part without to_ms's leading-zero passes (no_zero_loop): what they count is the uptime, not the BusyBox.
    out = []
    out.append(console(run, loop=True))
    out.append(norm(no_zero_loop(text(os.path.join(t, run, "trace", "x-services.txt")) or "")))
    rf = text(os.path.join(t, run, "trace", "run-files.txt")) or ""
    m = re.search(r"== frontend.log\n(.*?)(?:\n== |\Z)", rf, re.S)
    out.append(norm(no_zero_loop(m.group(1) if m else "")))
    # The two background children's first lines (two processes): compared as a set.
    out.append("\n".join(sorted(norm(no_zero_loop(text(os.path.join(t, run, "trace", "x-bg.txt")) or "")).splitlines())))
    return "\n=====\n".join(out)

def xcmds(body):
    """The commands in xtrace output: the text after each "+ ", first line only."""
    out = []
    for piece in re.split(r"\+ ", body.replace("\r", ""))[1:]:
        piece = piece.strip()
        if piece:
            out.append(piece.split("\n")[0].strip())
    return out

def execs(run):
    """Every successful execve after /init, up to the stand-in menu: (pid, path, argv0)."""
    s = text(os.path.join(t, run, "strace.txt")) or ""
    seen, out, pending = False, [], {}
    for line in s.splitlines():
        r = re.match(r'(\d+) +<\.\.\. execve resumed>.*= (-?\d+)', line)
        if r:
            call = pending.pop(r.group(1), None)
            if call is None or r.group(2) != "0":
                continue
            path, arg0 = call
        else:
            m = re.match(r'(\d+) +execve\("([^"]*)", \["([^"]*)"', line)
            if not m:
                continue
            pid, path, arg0 = m.groups()
            if line.rstrip().endswith("<unfinished ...>"):
                pending[pid] = (path, arg0)
                continue
            if not re.search(r"\) += 0$", line.rstrip()):
                continue
        if path == "/init":
            seen = True
        if seen:
            out.append((path, arg0))
            if path.endswith("/pp-menu") or path.endswith("/menu.sh") or path.endswith("/inputd.sh"):
                break
    return out

def proc_before_mount(run):
    """Syscalls naming /proc between the exec of /init and init's proc mount."""
    s = text(os.path.join(t, run, "strace.txt")) or ""
    seen, out = False, []
    for line in s.splitlines():
        if re.match(r'\d+ +execve\("/init"', line):
            seen = True
            continue
        if not seen:
            continue
        if re.search(r'mount\("proc", "/proc"', line):
            out.append("MOUNT: " + line.split(" ", 1)[1].strip())
            break
        if '"/proc' in line:
            out.append(line.split(" ", 1)[1].strip())
    return out

for mode in ("B", "A", "Bx"):
    base = "full-" + mode
    report.append(f"## mode {mode}")
    for s in sets:
        run = f"{s}-{mode}"
        done = os.path.exists(os.path.join(t, run, "trace", "done"))
        st = stamps(run)
        report.append(f"{run}: menu reached {done}; stamps {' '.join(st)}")
        if not done:
            bad.append(f"{run}: menu not reached")
        if s == "full":
            continue
        for what, f in (("stamps", stamps), ("run files", run_files), ("run names", run_names),
                        ("console", console)):
            if mode == "Bx" and what == "console":
                continue
            if f(run) != f(base):
                bad.append(f"{run}: {what} differ from {base}")
                report.append(f"  DIFFERENT {what}")
        if mode == "Bx":
            a, b = xtrace(base), xtrace(run)
            if a != b:
                bad.append(f"{run}: xtrace differs from {base}")
                import difflib
                report.append("  xtrace diff:\n" + "\n".join(list(difflib.unified_diff(
                    a.splitlines(), b.splitlines(), lineterm="", n=1))[:60]))
            else:
                report.append("  xtrace identical to the full BusyBox's (normalized)")
        if mode in ("B", "A"):
            ex = execs(run)
            report.append("  execs: " + " | ".join(f"{p} [{a}]" for p, a in ex))
            allowed = ("/init", "/bin/busybox-boot", "/proc/self/exe", "/lib/paperplane/boot.sh",
                       "/frontend/paperplane/start.sh", "/frontend/paperplane/pp-menu",
                       "/lib/paperplane/menu.sh", "/lib/paperplane/inputd.sh")
            other = [p for p, a in ex if p not in allowed]
            if other:
                bad.append(f"{run}: exec of {other} before the menu")
            exe = text(os.path.join(t, run, "trace", "exe.txt")) or ""
            n = 0
            for line in exe.splitlines():
                ex, _, cmd = line.partition(" :: ")
                words = cmd.split()
                if not words or words[0] not in ("/bin/sh", "/bin/busybox-boot"):
                    continue
                if not any(w in ("/init", "/lib/paperplane/boot.sh", "/frontend/paperplane/start.sh") for w in words):
                    continue
                n += 1
                report.append("  proc: " + line)
                if ex.split()[-1] != "/bin/busybox-boot":
                    bad.append(f"{run}: a start-up script not on busybox-boot: {line}")
            if n < (4 if mode == "B" else 3):
                bad.append(f"{run}: only {n} start-up script processes seen")
        if mode == "A":
            pb = proc_before_mount(run)
            report.append("  /proc before init's mount: " + (" | ".join(pb) or "(none)"))
            # Allowed: glibc's start-up readlink of /proc/self/exe failing (static glibc does it
            # for $ORIGIN; nothing uses it here), the exec that names /proc, and the mount itself.
            other = [x for x in pb[:-1] if not (
                x.startswith('readlinkat(AT_FDCWD, "/proc/self/exe"') and "= -1 ENOENT" in x)
                and not (x.startswith("execve(") and x.endswith("= 0") and '"/proc/self' not in x)]
            if not pb or not pb[-1].startswith("MOUNT:") or not pb[-1].endswith("= 0") or other:
                bad.append(f"{run}: /proc used before the mount, or the mount failed: {pb}")
    if mode == "A":
        pb = proc_before_mount(base)
        report.append("  full: /proc before init's mount: " + (" | ".join(pb) or "(none)"))
# The trace: every command of the start-up scripts' xtrace (run <set>-Bx: init and boot.sh on
# the console, the services timer's subshell, start.sh in frontend.log), each one a builtin, a
# function of the scripts, or an external command (an applet, or a file run by path).
import shlex
words = (text(os.path.join(t, "ash-help.txt")) or "").split()
builtins = []
if "." in words:
    for w in words[words.index("."):]:
        if w == "[" and "[" in builtins:
            break
        builtins.append(w)
report.append("## ash builtins (full BusyBox, help): " + " ".join(builtins))
for s in sets:
    run = f"{s}-Bx"
    funcs = set()
    for base, _dirs, files in os.walk(os.path.join(t, run, "root")):
        if "/proc" in base or "/dev" in base:
            continue
        for f in files:
            if f.endswith(".sh") or f == "init":
                for m in re.finditer(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\(\)", text(os.path.join(base, f)) or "", re.M):
                    funcs.add(m.group(1))
    rf = text(os.path.join(t, run, "trace", "run-files.txt")) or ""
    m = re.search(r"== frontend.log\n(.*?)(?:\n== |\Z)", rf, re.S)
    sources = (("init+boot.sh", (text(os.path.join(t, run, "tty.txt")) or "").replace("\r", "")),
               ("services", text(os.path.join(t, run, "trace", "x-services.txt")) or ""),
               ("start.sh", m.group(1) if m else ""),
               ("background", text(os.path.join(t, run, "trace", "x-bg.txt")) or ""))
    kinds = {"builtin": {}, "external": {}}
    for src, body in sources:
        for cmd in xcmds(body):
            try:
                w = shlex.split(cmd)
            except ValueError:
                w = cmd.split()
            while w and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w[0]):
                w.pop(0)
            if not w or w[0] in funcs:
                continue
            k = "builtin" if w[0] in builtins else "external"
            kinds[k].setdefault(w[0], set()).add(src)
    for k in ("external", "builtin"):
        report.append(f"## trace {run}, {k}: " + "; ".join(
            f"{c} ({','.join(sorted(v))})" for c, v in sorted(kinds[k].items())))
for s in sets[1:]:
    d = text(os.path.join(t, "direct", s + ".txt"))
    report.append(f"## direct checks, {s}\n{d}")
open(os.path.join(t, "summary.txt"), "w").write("\n".join(report) + "\n" + (
    "BAD:\n" + "\n".join(bad) if bad else "OK") + "\n")
print("\n".join(report))
if bad:
    print("BAD:\n" + "\n".join(bad))
    sys.exit(1)
print("OK")
PY
}

# ------------------------------------------------------------------- main ---
WHAT="${1:-all}"
case "$WHAT" in
  all) VARIANTS=(glibc musl); REPRO="${REPRO:-1}"; TEST="${TEST:-1}" ;;
  glibc | musl) VARIANTS=("$WHAT"); REPRO="${REPRO:-0}"; TEST="${TEST:-0}" ;;
  test) ensure_image; run_tests glibc musl; exit ;;
  config) ensure_image
          build_one glibc "$OUT_ROOT/config" config config
          echo "== derived config: $OUT_ROOT/config/boot.config (compare with $CONFIG)"; exit ;;
  trace) ensure_image; run_tests; exit ;;
  *) echo "usage: $0 [all|glibc|musl|test|trace|config]" >&2; exit 2 ;;
esac

ensure_image
mkdir -p "$OUT_ROOT"
for v in "${VARIANTS[@]}"; do
  build_one "$v" "$OUT_ROOT/$v" a
done
if [ "$REPRO" = 1 ]; then
  for v in "${VARIANTS[@]}"; do
    build_one "$v" "$OUT_ROOT/repro/$v" b
  done
fi

python3 -I - "$ROOT" "$OUT_ROOT" "$REPRO" "$BASE_IMAGE" "$SNAPSHOT" \
  "$(docker image inspect --format '{{.Id}}' "$IMAGE")" "$IMAGE" "$SOURCE_DATE_EPOCH" \
  "$ORIG_SHA256" "$DEBIAN_SHA256" "$(sha256 "$CONFIG")" "${VARIANTS[@]}" <<'PY'
import hashlib, json, os, sys
root, out, repro, base, snap, image_id, image_tag, epoch, orig, deb, config, *variants = sys.argv[1:]

def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def entry(path):
    return {"path": os.path.relpath(path, root), "sha256": sha(path), "size": os.path.getsize(path)}

compared = ("busybox-boot", ".config", "busybox_unstripped")
pins = {
    "note": "Written by tools/build_busybox_h700.sh. Built and tested in Docker, never run on the device.",
    "container": {"base_image": base, "debian_snapshot": snap, "image_tag": image_tag,
                  "image_id": image_id, "platform": "linux/arm64"},
    "SOURCE_DATE_EPOCH": int(epoch),
    "sources": {"busybox_1.37.0.orig.tar.bz2": orig, "busybox_1.37.0-6.debian.tar.xz": deb},
    "config_sha256": config,
    "variants": {},
}
for v in variants:
    d = os.path.join(out, v)
    info = dict(line.rstrip("\n").split(" ", 1) for line in open(os.path.join(d, "info.txt")) if " " in line)
    var = {name: entry(os.path.join(d, name)) for name in compared}
    var["info"] = info
    if repro == "1":
        r = os.path.join(out, "repro", v)
        var["second_build_identical"] = {n: sha(os.path.join(d, n)) == sha(os.path.join(r, n)) for n in compared}
    pins["variants"][v] = var
with open(os.path.join(out, "pins.json"), "w") as fh:
    json.dump(pins, fh, indent=2)
    fh.write("\n")
bad = [(v, n) for v, var in pins["variants"].items()
       for n, ok in var.get("second_build_identical", {}).items() if not ok]
for v, var in pins["variants"].items():
    print(v, var["busybox-boot"]["sha256"], var["busybox-boot"]["size"], var.get("second_build_identical"))
if bad:
    sys.exit("not reproduced: %s" % bad)
PY
if [ "$TEST" = 1 ]; then
  run_tests "${VARIANTS[@]}"
fi
echo "== done: $OUT_ROOT"
