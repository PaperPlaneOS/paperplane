"""A test kit's game library for GAMES: many invented games with box art and a gamelist.xml, for the menu's lists.

A kit with "test_library": {"system": "GBA", "games": 2000} gets, on its root only, one archive (ARCHIVE) and hooks in
gamessetup.sh (HOOKS) that unpack it onto GAMES on the first boot, after the skeleton. The library is made here from
fixed word lists and SHA-256 of its inputs (no random state), so one kit always makes the same bytes: empty game files
with invented names (no real titles), a PNG cover for about nine games in ten, and a gamelist.xml with every kind of
rating, date and synopsis the list shows (none, short, medium, long with paragraphs, Chinese, Spanish, Portuguese).
The games are empty files: they are listed and never start.

GAMES is formatted on the device, so the library cannot be in the image as files, and the root's inode budget
(common.ROOT_INODES) has no room for thousands of them: the one archive goes on the root and BusyBox's tar unpacks it.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import colorsys
import gzip
import hashlib
import io
import os
import struct
import tarfile
import zlib
from xml.sax.saxutils import escape

from image import common

BuildError = common.BuildError

KIT_KEY = "test_library"
ARCHIVE = "usr/share/paperplane/test-library.tar.gz"
# The systems a library can be made for: the folder under Roms and the games' extension.
SYSTEMS = {"GBA": ("gba", "gba")}
MAX_GAMES = 5000
# The applets the hook runs (tar -z unpacks with BusyBox's own gzip code, which its gunzip applet is).
APPLETS = ("tar", "gunzip")
# Each file's time on GAMES (FAT keeps no time before 1980).
MTIME = common.FIXED_EPOCH
# A name's longest UTF-8 form: a cover's ustar name ("<name>.png") stays within 100 bytes.
NAME_MAX_BYTES = 90
FAT_FORBIDDEN = set('\\/:*?"<>|')

# The hooks (common.add_hooks): the unpack after the skeleton is copied (setup, and a resume that formats again) and
# after the missing skeleton files are copied (a resume that keeps p3).
DEFINE = (
    "# The test kit's library (image/testlibrary.py), unpacked onto the new GAMES after the skeleton. A failed\n"
    "# unpack is logged and the setup goes on, so GAMES is finished either way. After a cut before the finish, p3\n"
    "# holds files that are not the skeleton's: the resume keeps p3 and unpacks the library again over them.\n"
    "TEST_LIBRARY=${PAPERPLANE_TEST_LIBRARY:-$PAPERPLANE_ROOT/" + ARCHIVE + "}\n"
    "unpack_test_library() {\n"
    "    \"$BUSYBOX\" tar -xzof \"$TEST_LIBRARY\" -C \"$SETUP_MNT\"\n"
    "}\n"
    "test_library() {\n"
    "    step test_library unpack_test_library\n"
    "    [ \"$STEP_RC\" -eq 0 ] || glog \"test library not complete, rc=$STEP_RC\"\n"
    "}\n\n")
SCRIPT = "lib/paperplane/gamessetup.sh"
HOOKS = (
    (SCRIPT, "before", "do_format() {\n", DEFINE),
    (SCRIPT, "after", "    [ \"$STEP_RC\" -eq 0 ] || fail skeleton \"$STEP_RC\"\n", "    test_library\n"),
    (SCRIPT, "after", "                    [ \"$STEP_RC\" -eq 0 ] || fail skeleton \"$STEP_RC\"\n",
     "                    test_library\n"),
)


def check(value, where: str) -> dict:
    """A kit's test_library: {"system": one of SYSTEMS, "games": 1..MAX_GAMES}. Returns it."""
    if not (isinstance(value, dict) and set(value) == {"system", "games"} and value["system"] in SYSTEMS
            and isinstance(value["games"], int) and not isinstance(value["games"], bool)
            and 1 <= value["games"] <= MAX_GAMES):
        raise BuildError(f"{where}: {KIT_KEY} must be {{\"system\": {' or '.join(map(repr, SYSTEMS))}, "
                         f"\"games\": 1-{MAX_GAMES}}}")
    return {"system": value["system"], "games": value["games"]}


def wanted(kit):
    """The kit's test_library (checked), or None."""
    if not kit or KIT_KEY not in kit["spec"]:
        return None
    return check(kit["spec"][KIT_KEY], kit["where"])


# ------------------------------------------------------------- choices ---

def _h(*parts) -> int:
    return int.from_bytes(hashlib.sha256("|".join(map(str, parts)).encode()).digest()[:8], "big")


def _pick(seq, *parts):
    return seq[_h(*parts) % len(seq)]


ADJECTIVES = ("Crystal", "Turbo", "Shadow", "Neon", "Iron", "Silver", "Crimson", "Pixel", "Thunder", "Cosmic", "Lucky",
              "Frozen", "Rusty", "Velvet", "Atomic", "Solar", "Lunar", "Hidden", "Brave", "Tiny", "Wild", "Secret",
              "Ancient", "Midnight", "Electric", "Paper", "Clockwork", "Copper", "Hollow", "Sleepy", "Bouncy",
              "Distant",
              "Glowing", "Stormy", "Quiet", "Restless", "Marble", "Woolly", "Spiral", "Feral")
NOUNS = ("Knight", "Kart", "Rocket", "Dragon", "Garden", "Harbor", "Wizard", "Ninja", "Panda", "Comet", "Castle",
         "Robot", "Pilot", "Tiger", "Lantern", "Falcon", "Circus", "Racer", "Ranger", "Island", "Tower", "Golem",
         "Kitten", "Bandit", "Voyager", "Orchard", "Engine", "Meadow", "Phantom", "Beacon", "Glacier", "Cobra",
         "Badger",
         "Sparrow", "Trolley", "Canyon", "Puzzle", "Bakery", "Volcano", "Submarine", "Walrus", "Teapot", "Lighthouse",
         "Caravan", "Monsoon", "Lagoon")
TAILS = ("Saga", "Quest", "Adventure", "Rally", "Tactics", "League", "Legends", "Chronicles", "Party", "Heroes",
         "Escape", "Odyssey", "Showdown", "Frenzy", "Academy", "Deluxe", "Tournament", "Expedition", "Mysteries",
         "Builder", "Derby", "Outpost", "Workshop", "Patrol")
SEQUELS = ("II", "III", "IV", "2", "3", "64", "Advance", "DX", "Plus", "Zero", "Turbo", "Gold", "Returns", "Forever")
PEOPLE = ("Captain Moss", "Professor Quill", "Granny Plum", "Doctor Fizz", "Baron Pickle", "Auntie Juniper",
          "Sir Waffle")
ACCENTED = ("Café", "Señor", "Déjà Vu", "Über", "Niño", "Crème", "Jalapeño", "Açaí", "São Bento", "Piñata", "Crêpe",
            "Fiancé")


def _name(i: int, attempt: int) -> str:
    """Game i's name (attempt: the next try after a clash)."""
    k = (i, attempt)
    a, a2 = _pick(ADJECTIVES, "a", *k), _pick(ADJECTIVES, "a2", *k)
    n, n2 = _pick(NOUNS, "n", *k), _pick(NOUNS, "n2", *k)
    t, s = _pick(TAILS, "t", *k), _pick(SEQUELS, "s", *k)
    if i % 100 == 43:
        name = f"The Truly Extraordinary {t} of the {a} {n} and the {a2} {n2}"
    elif i % 50 == 7:
        name = f"{_pick(PEOPLE, 'p', *k)}'s {n} {t}"
    elif i % 50 == 13:
        name = f"{n} & {n2} {t}"
    elif i % 50 == 21:
        name = f"{a}-{n} {t} {s}"
    elif i % 50 == 29:
        name = f"Go Go {n}!" if _h("bang", *k) % 2 else f"{a} {n} {t}!"
    elif i % 50 == 37:
        name = f"{_pick(ACCENTED, 'acc', *k)} {n} {t}"
    elif i % 100 == 91:
        name = f"{1 + _h('num', *k) % 999} {a} {n}s"
    elif i % 100 == 83:
        name = f"tiny {n.lower()} {t.lower()}"
    else:
        form = _h("form", *k) % 7
        name = (f"{a} {n} {t}", f"{a} {n}", f"{n} {t} {s}", f"{a} {n} {t} {s}", f"The {a} {n}",
                f"{n} of the {a} {n2}", f"{a} {n} {s}")[form]
    return name


def game_names(count: int) -> list:
    """count names, unique as FAT compares them (case folded), each a usable FAT name within NAME_MAX_BYTES."""
    seen, out = set(), []
    for i in range(count):
        attempt = 0
        while True:
            name = _name(i, attempt)
            key = name.casefold()
            if key not in seen and len(name.encode()) <= NAME_MAX_BYTES:
                break
            attempt += 1
        if FAT_FORBIDDEN & set(name) or name != name.strip() or name.endswith("."):
            raise BuildError(f"test library: {name!r} is no FAT name")
        seen.add(key)
        out.append(name)
    return out


# ------------------------------------------------------------- synopses ---

SUBJECTS = ("A young pilot", "The last knight of the valley", "Two rival inventors", "A runaway robot",
            "A small panda with a big dream", "The captain of a flying bakery", "An apprentice wizard",
            "A retired racer", "A curious kitten", "The mayor of a floating island", "A lighthouse keeper",
            "Three bored ninjas")
VERBS = ("must recover", "sets out to find", "races to rebuild", "sneaks past", "teams up to rescue", "tries to outwit",
         "has one week to repair", "learns to tame", "goes looking for", "promises to protect")
OBJECTS = ("the stolen crystal lantern", "a map to the clockwork tower", "the town's only working engine",
           "a dragon who is afraid of the dark", "the missing pieces of a giant robot",
           "the recipe for the perfect pie",
           "an ancient comet engine", "the keys to the midnight circus", "a garden that grows overnight",
           "the champion's golden trophy")
ENDINGS = ("before the season ends.", "before the volcano wakes up.", "across twelve hand-drawn worlds.",
           "with a little help from friends.", "while the whole kingdom watches.", "in under a hundred days.",
           "without waking the guards.", "one puzzle at a time.")
EXTRAS = ("Each stage hides three secret coins and a shortcut.", "Up to four players can join on one screen.",
          "The music changes with the weather.", "Collect parts to upgrade your kart between races.",
          "Boss battles reward new moves and outfits.", "A save point waits at every village inn.",
          "Time trials open after the main story.", "Your choices change who joins the party.",
          "Mini-games appear on the world map at night.", "The final chapter opens only with every badge.",
          "Hold the shoulder button to dash.", "Trade cards with a friend over the link cable.",
          "The desert level is the hardest, and the shortest.", "Every enemy has a weak spot; most have two.",
          "Some doors open only when it rains.", "The map fills in as you explore, room by room.")
TRICKY = 'Enter "LEFT & RIGHT" at the title screen for the <secret> mode, then press A.'

ZH_SUBJECTS = ("年轻的飞行员", "山谷里最后的骑士", "两位发明家", "一只勇敢的小熊猫", "会飞的面包店船长", "见习魔法师",
               "退休的赛车手", "好奇的小猫", "漂浮岛的镇长", "灯塔看守人")
ZH_VERBS = ("必须找回", "出发寻找", "努力修好", "悄悄穿过", "联手拯救", "想办法智胜", "决定守护")
ZH_OBJECTS = ("被偷走的水晶灯", "通往钟楼的地图", "小镇唯一的引擎", "怕黑的小龙", "巨型机器人的零件", "完美馅饼的配方",
              "古老的彗星引擎", "午夜马戏团的钥匙", "一夜长成的花园")
ZH_TAILS = ("在季节结束之前", "在火山醒来之前", "穿越十二个手绘世界", "在朋友的帮助下", "一次解开一个谜题")
ZH_EXTRAS = ("每一关都藏着三枚秘密金币。", "最多四名玩家可以同屏游戏！", "音乐会随着天气变化。",
             "在比赛之间收集零件，升级你的赛车。", "打败首领可以获得新的招式和服装。", "每个村庄的旅店都有存档点。",
             "你准备好了吗？", "森林、沙漠、雪山和海底都在等着你！", "收集金币、宝石、钥匙和星星。",
             "有些门只在下雨时打开。", "你能找到所有隐藏的道路吗？")
ES_SENTENCES = ("Un caballero valiente debe cruzar el bosque encantado y rescatar al dragón más pequeño del reino.",
                "La aventura continúa en montañas heladas, ciudades mágicas y castillos olvidados.",
                "¿Podrás llegar a la meta antes de que caiga la noche?",
                "Incluye niveles secretos, jefes enormes y una canción que no olvidarás.")
PT_SENTENCES = ("Uma aventura mágica através de montanhas geladas, onde cada decisão importa.",
                "O jovem piloto precisa consertar o avião antes do pôr do sol.",
                "Você consegue encontrar todas as estrelas escondidas?",
                "Coração, coragem e muita ação em cada fase.")


def _sentence(*k) -> str:
    return (f"{_pick(SUBJECTS, 'su', *k)} {_pick(VERBS, 've', *k)} {_pick(OBJECTS, 'ob', *k)} "
            f"{_pick(ENDINGS, 'en', *k)}")


def _sentences(count: int, *k) -> list:
    return [_sentence(*k, 0)] + [_pick(EXTRAS, "ex", *k, j) for j in range(1, count)]


def _long_text(*k) -> str:
    """Paragraphs with a blank line between them, 1,500 to 3,000 characters."""
    target = 1500 + _h("target", *k) % 1400
    paragraphs, size, p = [], 0, 0
    while size < target:
        words = [_sentence(*k, p, j) if j % 2 == 0 else _pick(EXTRAS, "lx", *k, p, j)
                 for j in range(3 + _h("plen", *k, p) % 4)]
        text = " ".join(words)
        if paragraphs and size + len(text) > 3000:
            break
        paragraphs.append(text)
        size += len(text) + 2
        p += 1
    return "\n\n".join(paragraphs)


def _zh_text(long: bool, *k) -> str:
    """Chinese (Simplified) with its own punctuation and no spaces; long: 600 to 1,200 characters in paragraphs."""
    def one(*kk):
        return (f"{_pick(ZH_SUBJECTS, 'zs', *kk)}{_pick(ZH_VERBS, 'zv', *kk)}{_pick(ZH_OBJECTS, 'zo', *kk)}，"
                f"{_pick(ZH_TAILS, 'zt', *kk)}。{_pick(ZH_EXTRAS, 'ze', *kk)}")
    if not long:
        return one(*k) + _pick(ZH_EXTRAS, "ze2", *k)
    target = 600 + _h("ztarget", *k) % 600
    paragraphs, size, p = [], 0, 0
    while size < target:
        text = "".join(one(*k, p, j) for j in range(2 + _h("zlen", *k, p) % 3))
        paragraphs.append(text)
        size += len(text)
        p += 1
    return "\n\n".join(paragraphs)


# ----------------------------------------------------------- gamelist ---

RATINGS = ("0", "0.1", "0.2", "0.25", "0.3", "0.4", "0.45", "0.5", "0.55", "0.6", "0.65", "0.7", "0.75", "0.8", "0.85",
           "0.9", "0.95", "1", ".5", "1.0", "0.850000")
BAD_DATES = ("not-a-date-time", "19xx", "1995-03-12", "0")
STUDIOS = ("Moonlit Byte", "Pocket Comet", "Tin Robot Works", "Lantern Lane", "Velvet Kite", "Owl & Anchor",
           "Studio Pistachio", "Northwind Arcade", "Paper Crane Games", "Little Volcano")
GENRES = ("Platform", "Racing", "Puzzle", "Role-playing", "Action", "Sports", "Shooter", "Adventure", "Strategy")
PLAYERS = ("1", "1-2", "1-4", "2")


def _game(i: int, count: int, name: str, ext: str) -> dict:
    """Game i's files and gamelist fields: {"name", "file", "art": bool, "fields": [(tag, text)], "kind"}."""
    full = i % 250 == 1
    bare = i % 250 == 2
    longs = {3 + j * (count // 20) for j in range(20)} if count >= 40 else set()
    fields = []
    kind = "none"
    art = not bare and (full or _h("art", i) % 10 != 0)
    if not bare:
        if i % 20 == 11:
            kind = "zh-long" if i % 100 == 11 else "zh"
            desc = _zh_text(kind == "zh-long", i)
        elif i % 150 == 17:
            kind, desc = "es", " ".join(ES_SENTENCES[:2 + _h("es", i) % 3])
        elif i % 150 == 77:
            kind, desc = "pt", " ".join(PT_SENTENCES[:2 + _h("pt", i) % 3])
        elif i in longs:
            kind, desc = "long", _long_text(i)
        else:
            r = _h("desc", i) % 1000
            if r < 100 and not full:
                kind, desc = "none", None
            elif r < 550:
                kind, desc = "short", _sentence(i)
            else:
                kind, desc = "medium", " ".join(_sentences(3 + _h("mlen", i) % 3, i))
                if i % 40 == 9:
                    desc += " " + TRICKY
        r = _h("rating", i) % 100
        if full or r >= 15:
            fields.append(("rating", _pick(RATINGS, "rv", i)))
        r = _h("date", i) % 100
        if full or r >= 13:
            year, month, day = 1984 + _h("y", i) % 29, 1 + _h("m", i) % 12, 1 + _h("d", i) % 28
            fields.append(("releasedate", f"{year:04d}{month:02d}{day:02d}T000000"))
        elif r >= 10:
            fields.append(("releasedate", _pick(BAD_DATES, "bd", i)))
        if full or _h("dev", i) % 10 < 8:
            fields.append(("developer", _pick(STUDIOS, "dv", i)))
        if full or _h("pub", i) % 10 < 6:
            fields.append(("publisher", _pick(STUDIOS, "pb", i)))
        if full or _h("genre", i) % 10 < 7:
            fields.append(("genre", _pick(GENRES, "gn", i)))
        if full or _h("players", i) % 2:
            fields.append(("players", _pick(PLAYERS, "pl", i)))
        if desc is not None:
            fields.insert(0, ("desc", desc))
        if art:
            fields.append(("image", f"./boxart/{name}.png"))
    return {"name": name, "file": f"{name}.{ext}", "art": art, "fields": fields, "kind": "bare" if bare else kind,
            "full": full}


def gamelist_xml(games: list) -> bytes:
    """EmulationStation's gamelist.xml for games (_game), XML-escaped."""
    out = ['<?xml version="1.0"?>\n<gameList>\n']
    for g in games:
        out.append(f"\t<game>\n\t\t<path>./{escape(g['file'])}</path>\n\t\t<name>{escape(g['name'])}</name>\n")
        for tag, text in g["fields"]:
            out.append(f"\t\t<{tag}>{escape(text)}</{tag}>\n")
        out.append("\t</game>\n")
    out.append("</gameList>\n")
    return "".join(out).encode()


# ---------------------------------------------------------------- covers ---

def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def cover_png(name: str) -> bytes:
    """A plain cover: a colour from the name's hash with a dark title band and a lighter foot band; most are 200x280,
    some square (240x240) or wide (280x200)."""
    h = _h("cover", name)
    width, height = ((240, 240), (280, 200))[h % 10 - 8] if h % 10 >= 8 else (200, 280)
    r, g, b = colorsys.hsv_to_rgb((h >> 8) % 360 / 360, 0.45 + (h >> 20) % 40 / 100, 0.6 + (h >> 28) % 35 / 100)

    def row(scale):
        return b"\0" + bytes((int(r * 255 * scale), int(g * 255 * scale), int(b * 255 * scale))) * width
    plain, title, foot = row(1.0), row(0.45), row(0.75)
    rows = []
    for y in range(height):
        if height * 12 // 100 <= y < height * 30 // 100:
            rows.append(title)
        elif height * 84 // 100 <= y < height * 94 // 100:
            rows.append(foot)
        else:
            rows.append(plain)
    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", head) + _chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
            + _chunk(b"IEND", b""))


# --------------------------------------------------------------- archive ---

def make(spec: dict) -> dict:
    """The library of spec (check): {"games": [_game], "gamelist": bytes, "members": [(path, bytes or None for a
    folder)] in the archive's order}."""
    system, count = spec["system"], spec["games"]
    folder, ext = SYSTEMS[system]
    games = [_game(i, count, name, ext) for i, name in enumerate(game_names(count))]
    gamelist = gamelist_xml(games)
    top = f"Roms/{folder}"
    members = [("Roms", None), (top, None), (f"{top}/boxart", None), (f"{top}/gamelist.xml", gamelist)]
    members += [(f"{top}/{g['file']}", b"") for g in games]
    members += [(f"{top}/boxart/{g['name']}.png", cover_png(g["name"])) for g in games if g["art"]]
    return {"games": games, "gamelist": gamelist, "members": members}


def archive(library: dict) -> bytes:
    """The library as a gzip'd ustar archive: fixed times, owner 0, modes 0644 and 0755, gzip time 0."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT, encoding="utf-8") as tar:
        for path, data in library["members"]:
            info = tarfile.TarInfo(path)
            info.mtime, info.uid, info.gid, info.uname, info.gname = MTIME, 0, 0, "root", "root"
            if data is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                info.mode, info.size = 0o644, len(data)
                tar.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue(), compresslevel=9, mtime=0)


def stage(stage_dir: str, spec: dict, applets) -> dict:
    """The archive at ARCHIVE and the hooks in gamessetup.sh, on a staged root whose BusyBox has APPLETS. Refused:
    an archive already there, a missing applet. Returns the report."""
    missing = [a for a in APPLETS if a not in applets]
    if missing:
        raise BuildError(f"the test library needs BusyBox's {', '.join(missing)}")
    target = os.path.join(stage_dir, *ARCHIVE.split("/"))
    if os.path.lexists(target):
        raise BuildError(f"/{ARCHIVE} is on the root before the test library")
    library = make(spec)
    data = archive(library)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(data)
    os.chmod(target, 0o644)
    hooks = common.add_hooks(stage_dir, HOOKS, "the test library")
    return {"archive": "/" + ARCHIVE, "sha256": common.sha256_bytes(data), "bytes": len(data),
            "files": sum(1 for _p, d in library["members"] if d is not None),
            "games": len(library["games"]), "covers": sum(1 for g in library["games"] if g["art"]),
            "gamelist_bytes": len(library["gamelist"]), "hooks": hooks}
