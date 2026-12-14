#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Wall-clock limits and fixed sleeps in Python tests: the checks a repository's own test runs on its test files.

A test that passes only when the host is fast enough fails now and then under the suites' load, and a failure that
a rerun "fixes" gets waved through. So a test does not compare a time it measured with a limit, and does not sleep
a fixed time and then look; it waits for the event (a log line, a file, a count of calls), and its only time limit
is a hang guard (tens of seconds) that fails with a clear message. A device goal that must be measured stays, in a
timing job run alone ("alone" in tests/suites.json).

Found, in each function of each file:
  sleep       time.sleep(N) with N a constant, not in a loop (a loop that sleeps between its looks is a wait)
  clock       an upper bound on a time measured on the host's clock: a value from time.time(), time.monotonic() or
              time.perf_counter() (or a name set from one) on the small side of assertLess(Equal), assertGreater(Equal),
              assertTrue(a < b), or assert a < b
  log-time    an upper bound on a time the program under test logged: a value read with a pattern or field name for
              a time ("..._ms=(\\d+)", "label_ms", " ms=", "wait_us=") or a log line's first word (int(l.split()[0]),
              when it was logged) on the small side of the same comparisons
Lower bounds are not found: a wait the code makes itself only gets longer under load. Nor are two times compared
with each other (the order of two events), only a time against a limit.

A line found is allowed when it, or the comment lines just above it, say why:
  "# hang guard: ..."  a limit far past anything the test waits for, there only so that a hang ends with a message
  "# bound: ..."       a limit set by what the code must not have waited for (another job's length, a timeout the
                       code has), far from what it waits for itself
  "# window: ..."      a sleep that gives something that must not happen the time to happen, before a check that it
                       did not: a busy host only makes the window shorter, never fails the test
  "# timing: ..."      a device goal (a set target or one measured on a device) in a test of a timing job
A limit named for it (a name with HANG_GUARD in it) needs no comment. A test that a timing job of the repository's
tests/suites.json runs (one with "alone") is not checked at all.

  python3 -I tools/wallclock_check.py REPO [FILE...]    what is found, one line each; exit status 1 if anything"""
import ast
import json
import os
import re
import sys

CLOCKS = {"time", "monotonic", "perf_counter", "monotonic_ns", "time_ns", "perf_counter_ns"}
# A string naming a time the program logged: a field name, or a pattern that reads one.
# A field named for a time ("ms", "label_ms", "wait_us"), and the text that ends right before a regex group reading one.
FIELD = re.compile(r"^(?:\w*_)?(?:ms|us)$")
BEFORE_TIME_GROUP = re.compile(r"(?:^|[^\w])(?:\w*_)?(?:ms|us)=$")
MARK = re.compile(r"#\s*(hang guard|timing|bound|window)\s*:")
UPPER = {"assertLess": 0, "assertLessEqual": 0, "assertGreater": 1, "assertGreaterEqual": 1}


def is_clock_call(node):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in CLOCKS and
            isinstance(node.func.value, ast.Name) and node.func.value.id == "time")


def is_time_string(node):
    """A field name for a time (a key of a parsed line, a field helper's argument)."""
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(FIELD.match(node.value))


def time_groups(pattern):
    """(number of capturing groups, the 1-based ones that read a time: right after "ms=", "_us=" and the like)."""
    n, out, i = 0, set(), 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if c == "(" and (not pattern.startswith("(?", i) or pattern.startswith("(?P<", i)):
            n += 1
            if BEFORE_TIME_GROUP.search(pattern[:i]):
                out.add(n)
        i += 1
    return n, out


def regex_call(node, names=("search", "match", "fullmatch", "finditer", "findall")):
    """re.X(PATTERN, ...) with a constant pattern: (X, (groups, time groups)), else None."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in names and
            isinstance(node.func.value, ast.Name) and node.func.value.id == "re" and node.args and
            isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
        return node.func.attr, time_groups(node.args[0].value)
    return None


def log_stamp_of(node):
    """int(LINE.split()[0]), a log line's first word (the time it was logged): LINE's expression, else None."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "int" and node.args):
        return None
    a = node.args[0]
    if (isinstance(a, ast.Subscript) and isinstance(a.slice, ast.Constant) and a.slice.value == 0 and
            isinstance(a.value, ast.Call) and isinstance(a.value.func, ast.Attribute) and a.value.func.attr == "split"
            and not a.value.args):
        line = a.value.func.value
        # Not a piece of a line cut out by another split ("...bytes=123 ..." -> 123).
        if isinstance(line, ast.Subscript) and isinstance(line.value, ast.Call) and \
                isinstance(line.value.func, ast.Attribute) and line.value.func.attr == "split" and line.value.args:
            return None
        return line
    return None


def file_lines(node):
    """X.read().splitlines(), X.readlines() or an open file: lines of a file, not of the program's log."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "readlines":
            return True
        if node.func.attr == "splitlines" and isinstance(node.func.value, ast.Call) and \
                isinstance(node.func.value.func, ast.Attribute) and node.func.value.func.attr == "read":
            return True
    return isinstance(node, ast.Name) and node.id in ("fh", "f")


def call_name(node):
    """The called function's name (f(...), obj.f(...)), or None."""
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
    return None


class Func:
    """One function's names that hold a host-clock value (clock) or a logged time (logged), and its regex results:
    match objects (match: name -> the time groups) and findall lists (found: name -> (groups, time groups)). returns:
    what the file's functions return, by name: a list of kind sets, one per element of a returned tuple, or one."""

    def __init__(self, fn, returns=None):
        self.clock, self.logged = set(), set()
        self.match, self.found = {}, {}
        self.filelines = set()  # names that hold a line of a file read (its first word is not a log time)
        self.returns = returns or {}
        for node in ast.walk(fn):
            if isinstance(node, ast.For) and file_lines(node.iter):
                self.filelines |= {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
        # Twice: a name may be set from another set further down in a loop.
        for _ in range(2):
            for node in ast.walk(fn):
                if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    value = node.value
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    loop = False
                elif isinstance(node, (ast.For, ast.comprehension)):
                    value, targets, loop = node.iter, [node.target], True
                else:
                    continue
                if value is None:
                    continue
                if loop and file_lines(value):
                    continue
                rx = regex_call(value)
                if rx:
                    kind, (n, times) = rx
                    for t in targets:
                        if kind == "findall" and loop and n > 1 and isinstance(t, ast.Tuple):
                            for k, elt in enumerate(t.elts):  # for a, b in re.findall(...)
                                self.mark(elt, {"logged"} if k + 1 in times else set())
                        elif kind == "findall" and loop:  # each element: the one group's text
                            self.mark(t, {"logged"} if n == 1 and 1 in times else set())
                        elif kind == "findall" and isinstance(t, ast.Name):
                            self.found[t.id] = (n, times)
                        elif isinstance(t, ast.Name) and (kind != "finditer" or loop):
                            self.match[t.id] = times
                    continue
                per = self.returns.get(call_name(value))
                for t in targets:
                    if isinstance(t, ast.Tuple) and per and len(per) == len(t.elts):
                        for elt, kinds in zip(t.elts, per):  # r, secs = run(...): each name its element's kinds
                            self.mark(elt, kinds)
                    else:
                        self.mark(t, self.kinds(value))

    def mark(self, target, kinds):
        for n in ast.walk(target):
            if isinstance(n, ast.Name):
                if "clock" in kinds:
                    self.clock.add(n.id)
                if "logged" in kinds:
                    self.logged.add(n.id)

    def group_time(self, n):
        """n reads a time out of a regex result: m.group(k), m[k], re.search(...).group(k), f[i][j] or f[i] of a
        findall."""
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "group" and n.args and \
                isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, int):
            k, obj = n.args[0].value, n.func.value
            if isinstance(obj, ast.Name) and obj.id in self.match:
                return k in self.match[obj.id]
            rx = regex_call(obj, ("search", "match", "fullmatch"))
            return bool(rx) and k in rx[1][1]
        if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, int):
            k, obj = n.slice.value, n.value
            if isinstance(obj, ast.Name) and obj.id in self.match:
                return k in self.match[obj.id]
            if isinstance(obj, ast.Subscript) and isinstance(obj.value, ast.Name) and obj.value.id in self.found:
                groups, times = self.found[obj.value.id]
                return groups > 1 and k + 1 in times  # f[i][j]: group j + 1 of the i-th match
            if isinstance(obj, ast.Name) and obj.id in self.found:
                groups, times = self.found[obj.id]
                return groups == 1 and 1 in times  # f[i]: the one group's text
        return False

    def kinds(self, node, filelines=None):
        """The kinds of value node's expression holds: "clock", "logged" (and found with neither)."""
        filelines = self.filelines if filelines is None else filelines
        found = set()
        todo = [node]
        while todo:
            n = todo.pop()
            if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                # Its own loop names: a line of a file there, or of the log (shadowing the function's names).
                mine = {x.id for g in n.generators for x in ast.walk(g.target) if isinstance(x, ast.Name)}
                files = {x.id for g in n.generators if file_lines(g.iter)
                         for x in ast.walk(g.target) if isinstance(x, ast.Name)}
                inner = (filelines - mine) | files
                for part in [g.iter for g in n.generators] + [c for g in n.generators for c in g.ifs] + \
                        ([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]):
                    found |= self.kinds(part, inner)
                continue
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("len", "sum"):
                continue  # a count or a total of times is not a time
            if is_clock_call(n) or (isinstance(n, ast.Name) and n.id in self.clock):
                found.add("clock")
            line = log_stamp_of(n)
            stamp = line is not None and not (isinstance(line, ast.Name) and line.id in filelines)
            if (is_time_string(n) or stamp or self.group_time(n) or
                    (isinstance(n, ast.Name) and n.id in self.logged)):
                found.add("logged")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("max", "min", "sorted") and \
                    n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in self.found:
                groups, times = self.found[n.args[0].id]
                if groups == 1 and 1 in times:
                    found.add("logged")
            per = self.returns.get(call_name(n))
            if per:
                for kinds in per:
                    found |= kinds
            todo.extend(ast.iter_child_nodes(n))
        return found

def returned(tree):
    """{function name: [kinds per returned tuple element] or [kinds]} for the file's functions that return a host-clock
    value or a logged time (by their own names; a name defined twice keeps the last)."""
    out = {}
    for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        f = Func(fn)
        for node in ast.walk(fn):
            if isinstance(node, ast.Return) and node.value is not None:
                if isinstance(node.value, ast.Tuple):
                    per = [f.kinds(e) for e in node.value.elts]
                else:
                    per = [f.kinds(node.value)]
                if any(per):
                    out[fn.name] = per
    return out


def bounds(call):
    """(small side, big side) of an assertion's comparison, or of an assert's: [(expression, limit)]."""
    if isinstance(call, ast.Assert):
        tests = [call.test]
    elif isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
        name = call.func.attr
        if name in UPPER and len(call.args) >= 2:
            k = UPPER[name]
            return [(call.args[k], call.args[1 - k])]
        if name == "assertTrue" and call.args:
            tests = [call.args[0]]
        else:
            return []
    else:
        return []
    out = []
    for t in tests:
        if isinstance(t, ast.Compare):
            items = [t.left] + t.comparators
            for i, op in enumerate(t.ops):
                if isinstance(op, (ast.Lt, ast.LtE)):
                    out.append((items[i], items[i + 1]))
                elif isinstance(op, (ast.Gt, ast.GtE)):
                    out.append((items[i + 1], items[i]))
    return out


def named_guard(node):
    """The limit is a named hang guard (a name with HANG_GUARD in it)."""
    return any(isinstance(n, ast.Name) and "HANG_GUARD" in n.id for n in ast.walk(node))


def marked(lines, lineno):
    """The line, or the comment lines right above it, say why (MARK)."""
    if MARK.search(lines[lineno - 1]):
        return True
    i = lineno - 2
    while i >= 0 and lines[i].lstrip().startswith("#"):
        if MARK.search(lines[i]):
            return True
        i -= 1
    return False


def in_loop(parents, node):
    p = parents.get(node)
    while p is not None and not isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        if isinstance(p, (ast.While, ast.For)):
            return True
        p = parents.get(p)
    return False


def timing_tests(repo):
    """The tests the repository's timing jobs ("alone") run: {(file, "Class" or "Class.test")}."""
    try:
        with open(os.path.join(repo, "tests", "suites.json")) as fh:
            spec = json.load(fh)
    except OSError:
        return set()
    out = set()
    for job in spec.get("jobs", []):
        if not job.get("alone"):
            continue
        argv = job.get("argv", [])
        files = [a for a in argv if a.endswith(".py")]
        names = [a for a in argv[argv.index(files[-1]) + 1:] if not a.startswith("-")] if files else []
        for f in files[-1:]:
            for n in names:
                out.add((os.path.normpath(f), n))
    return out


def check_file(path, rel, exempt=()):
    """[(line, kind, text)] found in the file; exempt: the "Class" and "Class.test" names timing jobs run."""
    with open(path) as fh:
        text = fh.read()
    lines = text.splitlines()
    tree = ast.parse(text, path)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    found = []

    def owner(node):
        """Class and function names around node."""
        names, p = [], parents.get(node)
        while p is not None:
            if isinstance(p, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.append(p.name)
            p = parents.get(p)
        return list(reversed(names))

    def exempted(node):
        names = owner(node)
        for i in range(1, len(names) + 1):
            if ".".join(names[:i]) in exempt:
                return True
        return False

    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    returns = returned(tree)
    seen = set()
    for fn in funcs:
        f = Func(fn, returns)
        for node in ast.walk(fn):
            if id(node) in seen:
                continue
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "sleep" and
                    isinstance(node.func.value, ast.Name) and node.func.value.id == "time" and node.args and
                    not any(isinstance(n, ast.Name) for n in ast.walk(node.args[0])) and not in_loop(parents, node)):
                seen.add(id(node))
                found.append((node, "sleep"))
            for side, limit in bounds(node):
                kinds = f.kinds(side)
                # Two times compared (an order of events) or a limit named as a hang guard: not a limit on a time.
                if kinds and not f.kinds(limit) and not named_guard(limit):
                    seen.add(id(node))
                    found.append((node, "clock" if "clock" in kinds else "log-time"))
                    break
    out = []
    for node, kind in sorted(found, key=lambda x: x[0].lineno):
        if marked(lines, node.lineno) or exempted(node):
            continue
        out.append((node.lineno, kind, lines[node.lineno - 1].strip()))
    return out


def test_files(repo):
    """The repository's Python test files: tests/ and its folders, without tests/lib or fixtures."""
    out = []
    top = os.path.join(repo, "tests")
    for d, dirs, files in os.walk(top):
        dirs[:] = sorted(x for x in dirs if x not in ("lib", "fixtures", "kits", "layout_ref", "__pycache__"))
        for n in sorted(files):
            if n.endswith(".py"):
                out.append(os.path.join(d, n))
    return out


def check(repo, files=None):
    """[(relative path, line, kind, text)] for the repository's test files (or FILES)."""
    exempt = timing_tests(repo)
    out = []
    for path in files or test_files(repo):
        rel = os.path.relpath(path, repo)
        names = {n for f, n in exempt if f == os.path.normpath(rel)}
        for line, kind, text in check_file(path, rel, names):
            out.append((rel, line, kind, text))
    return out


def main(argv):
    if not argv:
        print(__doc__.split("\n\n")[-1].strip(), file=sys.stderr)
        return 2
    repo = os.path.abspath(argv[0])
    found = check(repo, [os.path.abspath(f) for f in argv[1:]] or None)
    for rel, line, kind, text in found:
        print(f"{rel}:{line}: {kind}: {text}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
