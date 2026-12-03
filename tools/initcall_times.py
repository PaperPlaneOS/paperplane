#!/usr/bin/env python3
"""Reads a boot log taken with initcall_debug and names each initcall.

  python3 -I tools/initcall_times.py <boot log> <System.map of that Image> [min_ms]

The kernel has no KALLSYMS, so the log has addresses only. Durations come from the log's
own timestamps, because the initcall's own figure is in 4 ms steps until the clocksource
switches at about 0.18 s.
"""
import bisect
import re
import sys


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    min_ms = float(sys.argv[3]) if len(sys.argv) > 3 else 2.0
    symbols = []
    with open(sys.argv[2]) as fh:
        for line in fh:
            fields = line.split()
            symbols.append((int(fields[0], 16), fields[2]))
    symbols.sort()
    addresses = [s[0] for s in symbols]
    started = {}
    total = 0.0
    with open(sys.argv[1], errors="replace") as fh:
        for line in fh:
            m = re.search(r"\[\s*([\d.]+)\] calling\s+(0x[0-9a-f]+)", line)
            if m:
                started[m[2]] = float(m[1])
                continue
            m = re.search(r"\[\s*([\d.]+)\] initcall (0x[0-9a-f]+)\S* returned (-?\d+)", line)
            if m:
                end = float(m[1])
                ms = (end - started.get(m[2], end)) * 1e3
                total += ms
                if ms >= min_ms:
                    name = symbols[bisect.bisect_right(addresses, int(m[2], 16)) - 1][1]
                    print(f"{end:8.3f} {ms:8.2f} ms  rc={m[3]:>4}  {name}")
    print(f"all initcalls: {total:.1f} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
