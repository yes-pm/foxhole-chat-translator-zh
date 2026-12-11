"""Build official_terms.tsv from YOUR OWN Foxhole install.

Reads the English and Chinese localization files inside the game's
War-WindowsNoEditor.pak (read only, nothing is changed) and keeps the item /
structure / vehicle names that have an official Chinese translation.

The output is game text owned by Siege Camp, so it is not shipped with this
project: run this once on your own computer.

    python build_official_terms.py                 # finds the game via Steam
    python build_official_terms.py "D:/steam/steamapps/common/Foxhole"
"""

import collections
import csv
import re
import struct
import sys
import winreg
from pathlib import Path

OUT = Path(__file__).resolve().parent / "official_terms.tsv"
PAK_REL = Path("War/Content/Paks/War-WindowsNoEditor.pak")
PAK_MAGIC = 0x5A6F12E1
ENTRY_HEADER = 53  # copy of the index entry in front of each uncompressed file (pak v8)


def find_game():
    if len(sys.argv) > 1:
        return Path(sys.argv[1])
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
        steam = Path(winreg.QueryValueEx(k, "SteamPath")[0])
    libs = [steam]
    vdf = steam / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        libs += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', vdf.read_text("utf-8"))]
    for lib in libs:
        game = lib / "steamapps" / "common" / "Foxhole"
        if (game / PAK_REL).exists():
            return game
    sys.exit("Foxhole not found. Pass the game folder as an argument.")


class Reader:
    def __init__(self, data):
        self.d, self.pos = data, 0

    def u(self, fmt):
        v = struct.unpack_from(fmt, self.d, self.pos)
        self.pos += struct.calcsize(fmt)
        return v[0]

    def fstring(self):
        n = self.u("<i")
        if n == 0:
            return ""
        if n < 0:
            s = self.d[self.pos:self.pos - 2 * n].decode("utf-16-le")
            self.pos += -2 * n
        else:
            s = self.d[self.pos:self.pos + n].decode("utf-8", "replace")
            self.pos += n
        return s.rstrip("\0")


def pak_index(pak):
    with open(pak, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(size - 512)
        tail = f.read()
        i = tail.rfind(struct.pack("<I", PAK_MAGIC))
        version, off, isz = struct.unpack_from("<IQQ", tail, i + 4)
        if version != 8 or tail[i - 1]:
            sys.exit(f"Unsupported pak (version {version}, encrypted index {tail[i - 1]})")
        f.seek(off)
        r = Reader(f.read(isz))
    r.fstring()  # mount point
    files = {}
    for _ in range(r.u("<i")):
        name = r.fstring()
        offset, csize, _usize = r.u("<q"), r.u("<q"), r.u("<q")
        comp = r.u("<I")
        r.pos += 20
        if comp:
            r.pos += 16 * r.u("<I")
        r.u("<B")
        r.u("<I")
        files[name] = (offset, csize, comp)
    return files


def read_file(pak, files, name):
    offset, size, comp = files[name]
    if comp:
        sys.exit(f"{name} is compressed; not supported")
    with open(pak, "rb") as f:
        f.seek(offset + ENTRY_HEADER)
        return f.read(size)


def parse_locres(data):
    r = Reader(data)
    r.pos = 16
    ver = r.u("<B")
    strings_at = r.u("<q")
    if ver >= 2:
        r.u("<I")
    entries = []
    for _ in range(r.u("<I")):
        if ver >= 2:
            r.u("<I")
        ns = r.fstring()
        for _ in range(r.u("<I")):
            if ver >= 2:
                r.u("<I")
            key = r.fstring()
            r.u("<I")
            entries.append((ns, key, r.u("<i")))
    r.pos = strings_at
    strings = []
    for _ in range(r.u("<i")):
        strings.append(r.fstring())
        if ver >= 2:
            r.u("<i")
    return {(ns, key): strings[i] for ns, key, i in entries}


TITLE = re.compile(r"^[A-Z0-9][\w'’\-\.]*(?: (?:[A-Z0-9(\-][\w'’\-\.)]*|of|the|and|for|to|in|on|with))*$")


def main():
    pak = find_game() / PAK_REL
    files = pak_index(pak)
    base = "War/Content/Localization/Foxhole-Content/{0}/Foxhole-Content.locres"
    en = parse_locres(read_file(pak, files, base.format("en")))
    zh = parse_locres(read_file(pak, files, base.format("zh")))
    terms = {}
    for k, e in en.items():
        e, z = e.strip(), zh.get(k, "").strip()
        if not z or e == z or len(e) < 4 or len(e) > 36 or len(e.split()) > 5:
            continue
        if (e.isupper() and len(e) > 4) or not TITLE.match(e) or not re.search(r"[\u4e00-\u9fff]", z):
            continue
        if e.lower().startswith(("destroyed ", "switch to", "read about", "learn about")):
            continue
        terms.setdefault(e, collections.Counter())[z] += 1
    rows = sorted((e, c.most_common(1)[0][0]) for e, c in terms.items())
    with open(OUT, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["en", "zh"])
        w.writerows(rows)
    print(f"{len(rows)} terms -> {OUT}")


if __name__ == "__main__":
    main()
