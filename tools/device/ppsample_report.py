#!/usr/bin/env python3
"""Summarise a run of tools/device/ppsample.sh.

    python3 -I tools/device/ppsample_report.py sample-123.txt [--skip SECONDS] [--run N]

Each run in the file (from its '# ppsample start' line, numbered from 1; --run picks one) gets its header lines; the
count, mean, median, 95th percentile and max of each number; the time share of each clock; each thread by mean; and
the audio states. --skip leaves out the first seconds of each run. The file is read as data; standard library only.
"""

import argparse
import statistics
import sys

NOT_NUMBERS = ("t", "up", "threads", "pid", "audio_state")


def parse(path):
    """[{'info': [header lines], 'rows': [{key: value}]}], one per run."""
    runs = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            if raw.startswith("# ppsample start") or not runs:
                runs.append({"info": [], "rows": []})
            if raw.startswith("#"):
                runs[-1]["info"].append(raw)
                continue
            row = {}
            for word in raw.split():
                key, sep, value = word.partition("=")
                if sep:
                    row[key] = value
            runs[-1]["rows"].append(row)
    return runs


def number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def stats(values):
    values = sorted(values)
    n = len(values)
    p95 = values[min(n - 1, max(0, int(round(0.95 * n)) - 1))]
    return n, statistics.fmean(values), statistics.median(values), p95, values[-1]


def threads_of(text):
    """'name:12.5@2,other:3.0@0' -> {name: 12.5, other: 3.0}; '-' -> {}."""
    out = {}
    if not text or text == "-":
        return out
    for item in text.split(","):
        name, _, rest = item.rpartition(":")
        pct = number(rest.split("@", 1)[0])
        if name and pct is not None:
            out[name] = pct
    return out


def shares(rows, key):
    """'696 81%, 600 7%' from the samples' values of key, highest value first."""
    seen = {}
    for r in rows:
        if key in r:
            seen[r[key]] = seen.get(r[key], 0) + 1
    total = sum(seen.values())
    if not total:
        return None
    order = sorted(seen.items(), key=lambda kv: -(number(kv[0]) or 0))
    return ", ".join(f"{k} {100 * v // total}%" for k, v in order)


def report(run, skip):
    rows = [r for r in run["rows"] if (number(r.get("t")) or 0) >= skip]
    for line in run["info"]:
        print(line)
    if not rows:
        print("no samples")
        return
    print(f"{len(rows)} samples, t={rows[0].get('t')}..{rows[-1].get('t')} s")
    keys = []
    for r in rows:
        for k in r:
            if k not in keys and k not in NOT_NUMBERS:
                keys.append(k)
    print(f"{'field':<24}{'n':>5}{'mean':>9}{'median':>9}{'p95':>9}{'max':>9}")
    for k in keys:
        vals = [v for v in (number(r.get(k)) for r in rows) if v is not None]
        if vals:
            n, mean, med, p95, mx = stats(vals)
            print(f"{k:<24}{n:>5}{mean:>9.1f}{med:>9.1f}{p95:>9.1f}{mx:>9.1f}")
    for key, label in (("gpu_mhz", "GPU MHz"), ("cpu_mhz", "CPU MHz")):
        text = shares(rows, key)
        if text:
            print(f"{label}, share of samples: {text}")
    per = {}
    with_proc = [r for r in rows if r.get("threads") not in (None, "-")]
    for r in with_proc:
        for name, pct in threads_of(r.get("threads")).items():
            per.setdefault(name, []).append(pct)
    if per:
        print(f"\nthreads ({len(with_proc)} samples with the process; a thread missing from a sample counts 0)")
        print(f"{'thread':<32}{'mean':>9}{'median':>9}{'p95':>9}{'max':>9}")
        table = []
        for name, vals in per.items():
            vals = vals + [0.0] * (len(with_proc) - len(vals))
            table.append((name,) + stats(vals)[1:])
        for name, mean, med, p95, mx in sorted(table, key=lambda t: -t[1]):
            print(f"{name:<32}{mean:>9.1f}{med:>9.1f}{p95:>9.1f}{mx:>9.1f}")
    states = {}
    for r in rows:
        if "audio_state" in r:
            states[r["audio_state"]] = states.get(r["audio_state"], 0) + 1
    if states:
        print("\naudio states: " + ", ".join(f"{k} {v}" for k, v in sorted(states.items(), key=lambda kv: -kv[1])))
    pids = sorted({r.get("pid") for r in rows if r.get("pid") not in (None, "none")})
    if len(pids) > 1:
        print(f"note: the process changed during the run (pids {', '.join(pids)})")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file")
    ap.add_argument("--skip", type=int, default=0, help="leave out the first SECONDS of each run")
    ap.add_argument("--run", type=int, default=0, help="only run N (from 1)")
    args = ap.parse_args(argv)
    runs = parse(args.file)
    if args.run:
        if not 1 <= args.run <= len(runs):
            print(f"no run {args.run}: the file has {len(runs)}")
            return 1
        picked = [(args.run, runs[args.run - 1])]
    else:
        picked = list(enumerate(runs, 1))
    if not any(r["rows"] for _, r in picked):
        print("no samples")
        return 1
    for i, (n, run) in enumerate(picked):
        if i:
            print()
        if len(runs) > 1:
            print(f"== run {n} of {len(runs)}")
        report(run, args.skip)
    return 0


if __name__ == "__main__":
    sys.exit(main())
