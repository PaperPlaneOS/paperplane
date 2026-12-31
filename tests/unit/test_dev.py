#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/dev: what it says without Docker, what it builds for a device, and which test failures it calls known.

Run with: python3 -I tests/unit/test_dev.py

Starts no container: Docker is left out of the PATH, and the builds are not run."""

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEV = os.path.join(ROOT, "tools", "devenv")


def module(name):
    spec = importlib.util.spec_from_file_location("dev_" + name, os.path.join(DEV, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


build, tests = module("build"), module("test")


class Shell(unittest.TestCase):
    """tools/dev itself, with a PATH that has no docker."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dev-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        for tool in ("sh", "cat", "sha256sum", "cut", "uname", "id", "df", "awk", "dirname", "sed", "du", "rm", "git"):
            path = shutil.which(tool)
            if path:
                os.symlink(path, os.path.join(self.bin, tool))

    def dev(self, *args):
        env = {"PATH": self.bin, "HOME": self.tmp, "PAPERPLANE_MENU": os.path.join(self.tmp, "no-menu")}
        return subprocess.run(["sh", os.path.join(ROOT, "tools", "dev"), *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def fake_docker(self, run):
        """A docker that answers, whose `run` of the dev container is the shell code given."""
        path = os.path.join(self.bin, "docker")
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\ncase "$*" in *--privileged*) exit 0 ;; "run "*) ;; *) exit 0 ;; esac\n' + run)
        os.chmod(path, 0o755)
        # A user of its own, as the temporary folder is named by the user's number.
        user = str(10**6 + os.getpid())
        os.remove(os.path.join(self.bin, "id"))
        with open(os.path.join(self.bin, "id"), "w") as fh:
            fh.write(f"#!/bin/sh\necho {user}\n")
        os.chmod(os.path.join(self.bin, "id"), 0o755)
        self.addCleanup(shutil.rmtree, f"/tmp/paperplane-dev-{user}", ignore_errors=True)
        for tool in ("mkdir", "sleep", "rmdir"):
            os.symlink(shutil.which(tool), os.path.join(self.bin, tool))

    def test_the_host_s_network_unless_the_command_publishes_a_port(self):
        self.fake_docker('echo "$@"; exit 5\n')
        for args, host in (("", 1), ("-p 127.0.0.1:1:1", 0), ("--network host", 1)):
            env = {"PATH": self.bin, "HOME": self.tmp, "PAPERPLANE_MENU": self.tmp + "/none", "DEV_ARGS": args}
            r = subprocess.run(["sh", os.path.join(ROOT, "tools", "dev"), "run", "true"], env=env, capture_output=True,
                               text=True, stdin=subprocess.DEVNULL)
            self.assertEqual((r.returncode, r.stdout.count("--network host")), (5, host), args + r.stderr)

    def test_the_container_gets_the_terminal_or_the_pipe(self):
        """Debian's sh gives a background command /dev/null for standard input, and docker refuses -t with that."""
        self.fake_docker('case " $* " in *" -t "*) t=-t ;; *) t= ;; esac\n'
                         '[ -t 0 ] && echo "terminal $t" || echo "pipe $t $(cat)"\n')
        command = ["sh", os.path.join(ROOT, "tools", "dev"), "run", "true"]
        env = {"PATH": self.bin, "HOME": self.tmp, "PAPERPLANE_MENU": os.path.join(self.tmp, "no-menu")}
        piped = subprocess.run(command, input="hello", capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(piped.stdout.split(), ["pipe", "hello"], piped.stderr)
        ours, theirs = os.openpty()
        with subprocess.Popen(command, stdin=theirs, stdout=theirs, stderr=subprocess.PIPE, env=env) as proc:
            os.close(theirs)
            self.assertEqual(proc.wait(60), 0, proc.stderr.read())
        self.assertEqual(os.read(ours, 1000).split(), [b"terminal", b"-t"])
        os.close(ours)

    def test_a_signal_to_tools_dev_reaches_the_container_and_is_waited_for(self):
        self.fake_docker("trap 'sleep 0.3; echo ended; exit 9' TERM\nsleep 0.3; echo up\nwhile :; do sleep 0.1; done\n")
        env = {"PATH": self.bin, "HOME": self.tmp, "PAPERPLANE_MENU": self.tmp + "/none"}
        with subprocess.Popen(["sh", os.path.join(ROOT, "tools", "dev"), "run", "true"], env=env, text=True,
                              stdout=subprocess.PIPE, stdin=subprocess.DEVNULL) as p:
            self.assertEqual(p.stdout.readline(), "up\n")
            p.send_signal(signal.SIGTERM)
            self.assertEqual(p.communicate(timeout=20)[0], "ended\n")
        self.assertEqual(p.returncode, 9)

    def test_the_container_is_tried_again_when_a_download_fails(self):
        self.fake_docker("")
        tries = os.path.join(self.tmp, "tries")
        for good, status in ((3, 0), (4, 1)):
            for name, text in (("docker", f"""case "$1 $2" in
"image inspect") [ -e {tries}.done ] ;;
"build -q") echo x >>{tries}; [ "$(grep -c x {tries})" -lt {good} ] && exit 1; : >{tries}.done ;;
*) exit 0 ;;
esac
"""), ("sleep", f"exec {shutil.which('sleep')} 0.05\n")):
                path = os.path.join(self.bin, name)
                os.remove(path)
                with open(path, "w") as fh:
                    fh.write("#!/bin/sh\n" + text)
                os.chmod(path, 0o755)
            if not os.path.lexists(os.path.join(self.bin, "grep")):
                os.symlink(shutil.which("grep"), os.path.join(self.bin, "grep"))
            r = self.dev("run", "true")
            self.assertEqual((r.returncode, r.stderr.count("try ")), (status, 2), r.stderr)
            for path in (tries, tries + ".done"):
                if os.path.exists(path):
                    os.remove(path)

    def test_check_asks_for_buildx(self):
        self.fake_docker("")
        self.assertIn("  ok       Docker's buildx", self.dev("check").stdout)
        with open(os.path.join(self.bin, "docker"), "w") as fh:
            fh.write('#!/bin/sh\n[ "$1" != buildx ]\n')
        self.assertIn("MISSING  Docker's buildx", self.dev("check").stdout)

    def test_check_names_what_is_missing_with_its_fix_and_writes_nothing(self):
        r = self.dev("check")
        self.assertEqual(r.returncode, 1, r.stderr)
        for missing in ("MISSING  Docker", "MISSING  the menu's checkout"):
            self.assertRegex(r.stdout, re.escape(missing) + r".*\n +fix: \S")
        self.assertEqual(os.listdir(self.tmp), ["bin"])

    def test_a_command_stops_at_what_is_missing_and_names_its_fix(self):
        self.fake_docker('echo started\n')
        os.symlink(shutil.which("tail"), os.path.join(self.bin, "tail"))
        # The menu's checkout is needed by a build and the tests only.
        r = self.dev("run", "true")
        self.assertEqual((r.returncode, r.stdout), (0, "started\n"), r.stderr)
        for cmd in ("build", "test"):
            r = self.dev(cmd, "rg35xx-sp")
            self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
            self.assertRegex(r.stderr, r"MISSING  the menu's checkout.*\n +fix: git clone")
        for docker, said in (('[ "$1" != buildx ]', r"MISSING  Docker's buildx.*\n +fix: install"),
                             ('echo "permission denied" >&2; exit 1',
                              r"MISSING  permission to use Docker\n +fix: sudo usermod"),
                             ('echo "cannot connect" >&2; exit 1',
                              r"MISSING  an answer from Docker.*\n +fix: start it")):
            with open(os.path.join(self.bin, "docker"), "w") as fh:
                fh.write("#!/bin/sh\n" + docker + "\n")
            r = self.dev("run", "true")
            self.assertEqual((r.returncode, r.stdout), (1, ""), docker)
            self.assertRegex(r.stderr, said)

    def test_low_disk_only_warns(self):
        self.fake_docker('echo started\n')
        os.makedirs(os.path.join(self.tmp, "no-menu", "scripts"))
        open(os.path.join(self.tmp, "no-menu", "scripts", "frontend.sh"), "w").close()
        os.remove(os.path.join(self.bin, "df"))
        with open(os.path.join(self.bin, "df"), "w") as fh:
            fh.write("#!/bin/sh\necho x 9 9 2097152 9 /\n")
        os.chmod(os.path.join(self.bin, "df"), 0o755)
        r = self.dev("build", "rg35xx-sp")
        self.assertEqual((r.returncode, r.stdout), (0, "started\n"), r.stderr)
        self.assertRegex(r.stderr, r"LOW .* GB of free disk.*\n +fix: ")

    def mac(self):
        """This computer as a Mac: its uname, its developer tools, and shasum in sha256sum's place."""
        for name, text in (("uname", '[ "$1" = -m ] && echo arm64 || echo Darwin'), ("xcode-select", ":"),
                           ("shasum", f"exec {shutil.which('sha256sum')}"), ("open", ":")):
            path = os.path.join(self.bin, name)
            if os.path.lexists(path):
                os.remove(path)
            with open(path, "w") as fh:
                fh.write(f"#!/bin/sh\n{text}\n")
            os.chmod(path, 0o755)
        os.remove(os.path.join(self.bin, "sha256sum"))

    def test_a_mac_takes_the_same_commands(self):
        self.mac()
        r = self.dev("check")
        self.assertIn("  ok       macOS arm64", r.stdout, r.stderr)
        self.assertIn("Docker Desktop", r.stdout)
        # No emulation to register, and Docker itself gives the files to the user.
        self.fake_docker('echo "$@"\n')
        r = self.dev("run", "true")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertRegex(r.stdout, r" PP_DEV_OWNED= .*paperplane-dev:[0-9a-f]{12} true\n")

    def test_the_emulator_s_commands_without_one(self):
        self.fake_docker("")
        for command in ("keys", "screenshot", "ssh", "stop"):
            r = self.dev("emulate", command)
            self.assertEqual((r.returncode, r.stderr), (1, "tools/dev: no emulator is running: tools/dev emulate\n"))

    def test_the_emulator_in_the_background(self):
        """tools/dev returns when the emulator says that it is ready, with its messages, or with its error."""
        for tool in ("nohup", "wc", "grep", "install"):
            os.symlink(shutil.which(tool), os.path.join(self.bin, tool))
        shutil.copytree(os.path.join(ROOT, "tools"), os.path.join(self.tmp, "tools"))  # the log is in the checkout
        env = {"PATH": self.bin, "HOME": self.tmp, "PAPERPLANE_MENU": os.path.join(self.tmp, "no-menu")}
        for run, want, last in (("echo '== ready: x'; exec sleep 3\n", 0, "== ready: x"),
                                ("echo no image; exit 7\n", 7, "no image"), ("echo early; exit 0\n", 1, "early")):
            with self.subTest(run=run):
                with contextlib.suppress(FileNotFoundError):
                    for tool in ("docker", "mkdir", "sleep", "rmdir"):
                        os.remove(os.path.join(self.bin, tool))
                self.fake_docker(run)
                r = subprocess.run(["sh", os.path.join(self.tmp, "tools/dev"), "emulate", "--background"], env=env,
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, want, r.stderr)
                self.assertIn(last + "\n", r.stderr)

    def test_a_command_that_needs_docker_says_so(self):
        r = self.dev("build", "rg-sp")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, r"MISSING  Docker\n +fix: install Docker Engine")

    def test_usage_for_anything_it_does_not_know(self):
        for args in ((), ("bogus",), ("../x",), ("check", "x"), ("clean", "--bogus")):
            self.assertEqual(self.dev(*args).returncode, 2, args)

    def test_clean_removes_nothing_without_an_answer(self):
        sub = os.path.join(self.tmp, "no-menu", "out")
        os.makedirs(sub)
        r = self.dev("clean")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(sub, r.stdout)
        self.assertTrue(os.path.isdir(sub))


class Cross(unittest.TestCase):
    """The compiler that runs without emulation (tools/devenv/cross)."""

    def test_it_is_of_the_sdk_s_own_debian_snapshot(self):
        with open(os.path.join(DEV, "Dockerfile")) as fh:
            dates = set(re.findall(r"/(20[0-9]{6}T[0-9]{6}Z) ", fh.read()))
        with open(os.path.join(ROOT, "sdk", "glibc", "sdk.json")) as fh:
            self.assertEqual(dates, set(re.findall(r"20[0-9]{6}T[0-9]{6}Z", fh.read())))

    def test_only_a_glibc_sdk_container_gets_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools, real, shim = (os.path.join(tmp, n) for n in ("cross", "real", "docker"))
            with open(os.path.join(DEV, "cross", "docker")) as fh:
                text = fh.read().replace("/opt/cross", tools).replace("/usr/bin/docker", real)
            for path, content in ((shim, text), (real, '#!/bin/sh\nprintf "%s\\n" "$@"\n')):
                with open(path, "w") as fh:
                    fh.write(content)
                os.chmod(path, 0o755)

            def run(*args, **env):
                out = subprocess.run([shim, *args], env={"PATH": os.environ["PATH"], "PP_CACHE": tmp + "/c", **env},
                                     capture_output=True, text=True, check=True)
                return out.stdout.splitlines()
            sdk = ("run", "--rm", "-v", "a b:/w", "pp-sdk-glibc-kernel:0123", "sh", "-c", "x y")
            self.assertEqual(run(*sdk), list(sdk), "arm64: the folder is empty")
            os.makedirs(tools)
            for gcc in ("13", "14"):
                os.makedirs(os.path.join(tools, gcc))
            with open(os.path.join(tools, "id"), "w") as fh:
                fh.write("0011")
            for args in (("run", "--rm", "pp-sdk-musl-menu:0123", "sh"), ("ps",), ("build", "-t", "pp-sdk-glibc:1", ".")):
                self.assertEqual(run(*args), list(args))
            self.assertEqual(run(*sdk, PP_CROSS="0"), list(sdk))
            for _again in range(2):
                got = run(*sdk)
                self.assertEqual((got[0], got[-len(sdk) + 1:]), ("run", list(sdk[1:])))
                mounted = {v.split(":")[1] for f, v in zip(got, got[1:]) if f == "-v"} - {"/w"}
                self.assertEqual({os.path.basename(m) for m in mounted},
                                 {"pp-cross", "cc1", "cc1plus", "lto1", "aarch64-linux-gnu-as"})
            self.assertEqual(os.listdir(tmp + "/c/cross"), ["0011"])
            for image, versions in (("pp-sdk-glibc:01", {"14"}), ("pp-sdk-glibc-gcc13:01", {"13", "14"}),
                                    ("pp-sdk-glibc-gcc13-cores:01", {"13", "14"}), ("pp-sdk-glibc-gcc12:01", {"14"})):
                got = [a.split(":")[1].split("/") for a in run("run", image, "sh") if a.endswith("/cc1:ro")]
                self.assertEqual({p[-2] for p in got}, versions, image)

    def test_every_compiler_of_the_glibc_sdks_has_its_cross_build(self):
        with open(os.path.join(DEV, "Dockerfile")) as fh:
            made = set(re.search(r"for v in ([\d ]+); do", fh.read())[1].split())
        named = {m[1] for m in (re.fullmatch(r"glibc-gcc(\d+)", n) for n in os.listdir(os.path.join(ROOT, "sdk"))) if m}
        self.assertLessEqual(named | {"14"}, made)


class Build(unittest.TestCase):
    def plan(self, *argv, step=None):
        """(exit status, what was printed, the steps it would have run)."""
        steps, out = [], io.StringIO()

        def refuse(name, argv, *_a, **_k):
            steps.append((name, argv))
            return False  # the image itself: nothing is built here
        with mock.patch.object(build, "step", step or refuse), mock.patch.object(build, "build_inputs", lambda chips: True), \
                mock.patch.object(build, "menu_parts", lambda menu, chips: True), \
                mock.patch.object(build, "packages", lambda: None), \
                mock.patch.object(build, "build_packages", lambda chips, menu: True), \
                mock.patch.dict(os.environ, {"PAPERPLANE_MENU": self.menu}), contextlib.redirect_stdout(out):
            rc = build.main(list(argv))
        return rc, out.getvalue(), steps

    def setUp(self):
        self.menu = tempfile.mkdtemp(prefix="dev-menu-")
        self.addCleanup(shutil.rmtree, self.menu, ignore_errors=True)
        os.makedirs(os.path.join(self.menu, "scripts"))
        with open(os.path.join(self.menu, "scripts", "frontend.sh"), "w"):
            pass

    def test_every_device_builds_and_only_one_with_no_default_as_a_candidate(self):
        for device in build.devices():
            with open(os.path.join(ROOT, "devices", device, "default.json")) as fh:
                default = json.load(fh)["default"]
            _rc, out, steps = self.plan(device)
            self.assertEqual([n for n, _ in steps], [f"image-{device}"])
            self.assertEqual("--candidate" in steps[0][1], not default, device)
            self.assertEqual("building with --candidate" in out, not default, device)

    def test_each_missing_package_is_a_step(self):
        listed = "a 1 cached\nb 2 missing\nc:h700 3 missing\nc:rk3326 4 missing\nd:h700 5 cached\n"
        for menu, want in ((True, ["package-b", "package-c-h700"]), (False, ["package-b"])):
            steps = []
            with mock.patch.object(build.subprocess, "run", lambda *a, **k: mock.Mock(stdout=listed)), \
                    mock.patch.object(build, "step", lambda name, argv: steps.append((name, argv[-1])) or True), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(build.build_packages({"h700"}, menu))
            self.assertEqual([n for n, _ in steps], want)
        self.assertEqual(steps, [("package-b", "b")])

    def test_a_test_image_is_never_a_candidate_build(self):
        device = next(d for d in build.devices() if not build.load("devices", d, "default.json")["default"])
        _rc, _out, steps = self.plan(device, "--test", "tests/kits/x")
        self.assertNotIn("--candidate", steps[0][1])

    def test_all_is_every_folder_of_devices(self):
        _rc, _out, steps = self.plan("--all", "diag")
        self.assertEqual([n for n, _ in steps], [f"image-{d}" for d in build.devices()])

    def test_the_menu_is_built_once_for_each_chip(self):
        chips = {d: build.load("devices", d, "device.json")["chip"] for d in build.devices()}
        for given in ([], ["--rebuild", "full"]):
            seen, steps = set(), {}
            with tempfile.TemporaryDirectory() as logs, mock.patch.object(build, "LOGS", logs):
                def step(name, argv, *_a, _logs=logs, _steps=steps, **_k):
                    _steps[name[len("image-"):]] = argv
                    with open(os.path.join(_logs, name + ".log"), "w") as fh:
                        fh.write("Image:   /x.img\nSHA-256: 00\n")
                    return True
                self.assertEqual(self.plan("--all", *given, step=step)[0], 0)
            for device, argv in steps.items():
                mode = argv[argv.index("--rebuild") + 1] if "--rebuild" in argv else None
                self.assertEqual(mode, "full" if given else "none" if chips[device] in seen else None, device)
                seen.add(chips[device])
            self.assertEqual(set(steps), set(chips))

    def test_an_unknown_device_is_refused_with_the_list(self):
        rc, out, steps = self.plan("no-such-device")
        self.assertEqual((rc, steps), (2, []))
        self.assertIn("rg-sp", out)

    def test_a_chip_s_build_leaves_out_the_other_chip_s_kernel_and_loader(self):
        made = []
        with mock.patch.object(build.prepare_tests.Input, "state", lambda self, pp: "current"), \
                mock.patch.object(build, "say", made.append):
            self.assertTrue(build.build_inputs({"h700"}))
        text = "\n".join(made)
        self.assertRegex(text, r"kernel-h700-")
        self.assertNotRegex(text, r"kernel-rk3326-|loader-rk3326-")


class Step(unittest.TestCase):
    def run_step(self, script):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(build, "LOGS", d), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            return build.step("x", ["sh", "-c", script], cwd=d), out.getvalue()

    def test_a_step_that_lost_the_emulation_runs_again(self):
        ok, out = self.run_step('[ -e again ] || { : >again; echo "sh: rm: Exec format error"; exit 127; }')
        self.assertTrue(ok)
        self.assertIn("arm64 emulation was lost", out)

    def test_any_other_failure_does_not(self):
        ok, out = self.run_step("echo again >>n; [ $(wc -l <n) = 2 ] || { echo broken; exit 1; }")
        self.assertFalse(ok)
        self.assertIn("broken", out)


class Known(unittest.TestCase):
    ENTRY = {"repo": "paperplane", "job": "test_a", "test": "test_x", "match": "cause", "reason": "r"}

    def classify(self, log, job="test_a", status="1"):
        return [(t, e is not None) for t, e in tests.classify("paperplane", job, status, log, [self.ENTRY])]

    def test_only_the_listed_test_failing_for_the_listed_cause_is_known(self):
        bar = "=" * 70 + "\n"
        log = f"{bar}FAIL: test_x (m.C.test_x)\nthe cause\n{bar}ERROR: test_y (m.C.test_y)\nthe cause\n"
        self.assertEqual(self.classify(log), [("test_x", True), ("test_y", False)])
        self.assertEqual(self.classify(log, job="test_a.2"), [("test_x", True), ("test_y", False)])
        self.assertEqual(self.classify(log, job="test_b"), [("test_x", False), ("test_y", False)])
        self.assertEqual(self.classify(f"{bar}FAIL: test_x (m.C.test_x)\nanother\n"), [("test_x", False)])

    def test_every_subtest_must_fail_for_the_listed_cause(self):
        bar = "=" * 70 + "\n"
        log = f"{bar}FAIL: test_x (m.C.test_x) (case=1)\nthe cause\n{bar}FAIL: test_x (m.C.test_x) (case=2)\nother\n"
        self.assertEqual(self.classify(log), [("test_x", False)])

    def test_a_job_past_its_limit_or_with_no_failed_test_is_new(self):
        self.assertEqual(self.classify("FAIL: test_x (m.C.test_x)\ncause\n", status="TIMEOUT"),
                         [("(time limit)", False)])
        self.assertEqual(self.classify("cause\nSegmentation fault\n"), [("*", False)])

    def test_every_entry_names_a_job_and_a_cause(self):
        with open(os.path.join(ROOT, "tests", "suites.json")) as fh:
            jobs = {j["name"] for j in json.load(fh)["jobs"]}
        for machine in ("x86_64", "aarch64"):
            for e in tests.known_failures(machine=machine):
                self.assertTrue(e["reason"] and e["match"] and e["test"], e)
                self.assertIn(e["repo"], ("paperplane", "menu"))
                if e["repo"] == "paperplane":
                    self.assertIn(e["job"], jobs)


class Prepare(unittest.TestCase):
    """tools/dev test builds by itself what the tests read."""

    def main(self, *argv, lacks=False, stale=False, built=0, packages=0):
        self.done = []

        def step(name, value):
            return lambda *a, **k: self.done.append(name) or value
        with mock.patch.multiple(tests, lacks_inputs=lambda *a: lacks, stale_inputs=lambda: stale,
                                 prepare=step("prepare", built),
                                 packages=step("packages", packages), pull_images=step("pull", None),
                                 sdk_images=step("sdk", None),
                                 run=step("run", (0, [], []))), \
                mock.patch.object(tests.prepare_tests, "menu_env", lambda *a: {}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = tests.main([*argv, "--repo", "paperplane"])
        return rc, self.done, out.getvalue()

    def test_a_new_or_changed_input_is_built_first(self):
        for state, wanted in (("current", False), ("not pinned", True), ("missing", True)):
            with mock.patch.object(tests.prepare_tests, "inputs", lambda root, s=state: [mock.Mock(state=lambda r: s)]):
                self.assertEqual(tests.stale_inputs(), wanted, state)

    def test_missing_inputs_are_built_and_the_tests_then_run(self):
        self.assertEqual(self.main(lacks=True)[:2], (0, ["prepare", "sdk", "pull", "run"]))
        self.assertEqual(self.main(stale=True)[:2], (0, ["prepare", "sdk", "pull", "run"]))

    def test_nothing_missing(self):
        self.assertEqual(self.main()[:2], (0, ["packages", "sdk", "pull", "run"]))
        self.assertEqual(self.main("--only", "test_x")[:2], (0, ["sdk", "pull", "run"]))
        self.assertEqual(self.main("--list", lacks=True)[:2], (0, ["run"]))

    def test_the_sdk_images_the_tests_name_are_made(self):
        with mock.patch.object(tests.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            tests.sdk_images([ROOT])
        made = [" ".join(c.args[0][c.args[0].index("image") + 1:]) for c in run.call_args_list]
        self.assertEqual(made, ["glibc btaudio", "glibc games", "musl"])

    def test_a_failed_build_runs_no_test(self):
        for how in ({"lacks": True, "built": 1}, {"packages": 1}):
            rc, done, out = self.main(**how)
            self.assertEqual((rc, "run" in done), (1, False))
            self.assertIn("not run", out)

    def test_an_old_media_helper_is_built_again(self):
        with tempfile.TemporaryDirectory() as menu:
            os.makedirs(os.path.join(menu, "scripts"))
            for name, text in (("buildstamp.py", "import os, sys\nsys.exit(not os.path.exists(sys.argv[2]))\n"),
                               ("fetch_sources.sh", ""), ("build_media.sh", "touch media-$PLATFORM; echo x >>built\n")):
                with open(os.path.join(menu, "scripts", name), "w") as fh:
                    fh.write(text)
            steps = [(f"media-{c}", f"PLATFORM={c} sh scripts/build_media.sh", True) for c in ("rk3326", "h700")]
            with open(os.path.join(menu, "media-h700"), "w"), \
                    mock.patch.object(tests, "ROOT", menu), \
                    mock.patch.object(tests.prepare_tests, "menu_steps", lambda _menu: steps), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual([tests.menu_media(menu, dict(os.environ)) for _ in range(2)], [0, 0])
            with open(os.path.join(menu, "built")) as fh:
                self.assertEqual(fh.read(), "x\n")

    def test_the_menu_s_folder_is_the_user_s_before_its_tests(self):
        with mock.patch.object(tests, "as_user", lambda: {"user": 1001, "group": 1002, "extra_groups": [9]}), \
                mock.patch.object(tests.subprocess, "run") as ran:
            tests.hand_over("/m")
            self.assertEqual(ran.call_args.args[0], ["find", "/m", "-xdev", "!", "-uid", "1001", "-exec", "chown", "-h",
                                                     "1001:1002", "{}", "+"])
        with mock.patch.object(tests, "as_user", dict), mock.patch.object(tests.subprocess, "run") as ran:
            tests.hand_over("/m")
            ran.assert_not_called()

    def test_a_crash_file_of_a_test_does_not_stay_in_the_checkout(self):
        with tempfile.TemporaryDirectory() as root:
            def crash(*_a):
                with open(os.path.join(root, "qemu_new_1.core"), "w"):
                    return 0, [], []
            with open(os.path.join(root, "qemu_old_1.core"), "w"), \
                    mock.patch.multiple(tests, ROOT=root, run=crash, lacks_inputs=lambda *a: False,
                                        stale_inputs=lambda: False, packages=lambda: 0, pull_images=lambda: None, sdk_images=lambda f: None), \
                    mock.patch.object(tests.prepare_tests, "menu_env", lambda *a: {}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tests.main(["--repo", "paperplane"]), 0)
            self.assertEqual(os.listdir(root), ["qemu_old_1.core"])

    def test_run_suites_words_for_a_missing_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "tests"))
            for kind in ("needs", "uses"):
                with open(os.path.join(tmp, "tests", "suites.json"), "w") as fh:
                    json.dump({"inputs": {"i": {"paths": ["work/i"], "build": "make i"}},
                               "jobs": [{"name": "a", "cmd": "true", "tier": "fast", kind: ["i"]},
                                        {"name": "b", "cmd": "true", "tier": "fast"}]}, fh)
                env = dict(os.environ)
                self.assertTrue(tests.lacks_inputs(tmp, env, ["--tier", "fast"]), kind)
                self.assertFalse(tests.lacks_inputs(tmp, env, ["--tier", "fast", "--only", "b"]), kind)


class Again(unittest.TestCase):
    """A job with a new failure runs a second time by itself, a known one does not."""

    def test_new_flaky_and_known(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "tests"))
            fail = "echo x >>{0}; echo 'FAIL: test_{0} (m.C.test_{0})'; [ $(wc -l <{0}) -gt {1} ]"
            with open(os.path.join(tmp, "tests", "suites.json"), "w") as fh:
                json.dump({"jobs": [{"name": n, "tier": "fast", "argv": ["sh", "-c", f"cd {tmp}; " + fail.format(n, times)]}
                                    for n, times in (("flaky", 1), ("known", 9), ("new", 9))]}, fh)
            entry = {"repo": "paperplane", "job": "known", "test": "test_known", "match": "FAIL", "reason": "r"}
            with contextlib.redirect_stdout(io.StringIO()):
                rc, new, known = tests.run("paperplane", tmp, dict(os.environ), ["--tier", "fast"], [entry])
            self.assertEqual((rc, [(j, bool(why)) for j, _t, _e, why in sorted(new)]), (1, [("flaky", True), ("new", False)]))
            self.assertEqual([j for j, *_ in known], ["known"])
            runs = {}
            for name in ("flaky", "known", "new"):
                with open(os.path.join(tmp, name)) as fh:
                    runs[name] = len(fh.readlines())
            self.assertEqual(runs, {"flaky": 2, "known": 1, "new": 2})

    def test_only_the_known_part_fails_the_second_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "tests"))
            argv = ["sh", "-c", f"cd {tmp}; [ -e ran ] || echo new; : >ran; echo old; exit 1"]
            with open(os.path.join(tmp, "tests", "suites.json"), "w") as fh:
                json.dump({"jobs": [{"name": "both", "tier": "fast", "argv": argv}]}, fh)
            entry = {"repo": "menu", "job": "both", "test": "*", "match": r"(?sm)\A(?!.*^new$).*^old$", "reason": "r"}
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(tests, "as_user", dict):
                _rc, new, known = tests.run("menu", tmp, dict(os.environ), ["--tier", "fast"], [entry])
            self.assertEqual(([(j, bool(why)) for j, _t, _e, why in new], known), ([("both", True)], []))


if __name__ == "__main__":
    unittest.main()
