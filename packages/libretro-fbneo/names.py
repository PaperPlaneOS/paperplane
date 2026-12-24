#!/usr/bin/env python3
"""The arcade sets the core knows, from the list in its own source (dats/), for the menu's lists: one line a set, sorted
by set: set, tab, the place of its name among all names, tab, the name to show. BIOS sets, which can't be started, are
left out.
Usage: python3 -I names.py DAT OUT"""
import collections
import re
import sys
import xml.etree.ElementTree as ET


def parts(title):
    """A title's own words and its bracketed notes. After " / " come its names in other languages: left out."""
    words, notes = [], []
    for piece in re.findall(r"\([^)]*\)|\[[^\]]*\]|[^(\[]+", title):
        if piece[0] in "([":
            notes.append(piece)
        elif not words:
            words.append(piece.split(" / ")[0])
    name = re.sub(r" - Super Vehicle-001(/II)?", "", "".join(words)).strip()  # Metal Slug's, on most of its games
    return name, " ".join(notes)


def shown_names(games):
    """{set: name} of [(set, title, is a clone)]: a clone, and an original whose name another has, with its notes; still
    not its own: its whole title. An original goes without SNK's catalogue numbers, which only some clones need."""
    number = r"NG[MH]-\d+( ~ NG[MH]-\d+)?"
    split = {s: parts(title if clone else re.sub(rf" \({number}\)|, {number}|{number}, ", "", title))
             for s, title, clone in games}
    originals = collections.Counter(split[s][0].lower() for s, _, clone in games if not clone)
    names = {}
    for s, title, clone in games:
        name, notes = split[s]
        names[s] = f"{name} {notes}".strip() if name and (clone or originals[name.lower()] > 1) else name or title
    count = collections.Counter(n.lower() for n in names.values())
    return {s: title if count[names[s].lower()] > 1 else names[s] for s, title, _ in games}


def order(name):
    """The menu's order of names (its src/core/listing.c pp_name_cmp): any case, numbers by their value."""
    return [(48, len(p.lstrip("0")), p.lstrip("0")) if "0" <= p[0] <= "9" else (ord(p), 0, "")
            for p in re.findall(r"[0-9]+|[^0-9]", re.sub("[A-Z]", lambda m: m[0].lower(), name).encode().decode("latin-1"))]


def main(dat, out):
    games = [(g.get("name"), " ".join(g.findtext("description").split()), g.get("cloneof") is not None)
             for g in ET.parse(dat).getroot().iter("game") if g.get("isbios") != "yes"]
    names = shown_names(games)
    if len(names) != len(games) or len({n.lower() for n in names.values()}) != len(names):
        sys.exit(f"{dat}: a set or a name twice")
    place = {s: i for i, s in enumerate(sorted(names, key=lambda s: (order(names[s]), s)), 1)}
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.writelines(f"{s}\t{place[s]}\t{names[s]}\n" for s in sorted(names))
    print(f"{out}: {len(names)} sets")


if __name__ == "__main__":
    main(*sys.argv[1:])
