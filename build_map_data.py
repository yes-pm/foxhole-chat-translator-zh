"""Download Foxhole map data from the official War API and build map_places.tsv.

Each row: place name, region, direction inside the region, what is there
(town base / relic base / keep, victory point). Run again when a new war
starts: python build_map_data.py
"""

import csv
import json
import math
import re
import sys
import time
import urllib.request
from pathlib import Path

API = "https://war-service-live.foxholeservices.com/api/worldconquest/maps"
OUT = Path(__file__).resolve().parent / "map_places.tsv"

REGION_NAMES = {
    "AllodsBight": "Allod's Bight",
    "CallahansPassage": "Callahan's Passage",
    "CallumsCape": "Callum's Cape",
    "DeadLands": "Deadlands",
    "FishermansRow": "Fisherman's Row",
    "KingsCage": "King's Cage",
    "LinnMercy": "Linn of Mercy",
    "LochMor": "Loch Mór",
    "MorgensCrossing": "Morgen's Crossing",
    "Oarbreaker": "Oarbreaker Isles",
    "OlavisWake": "Olavi's Wake",
    "PipersEnclave": "Piper's Enclave",
    "ReaversPass": "Reaver's Pass",
    "TheFingers": "The Fingers",
}

BASES = {56: "城镇基地", 57: "城镇基地", 58: "城镇基地",
         45: "遗迹基地", 46: "遗迹基地", 47: "遗迹基地",
         27: "Keep"}
VICTORY = 0x01


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "foxhole-chat-translator"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def region_name(key):
    k = re.sub(r"Hex$", "", key)
    return REGION_NAMES.get(k) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", k)


def direction(x, y):
    dx, dy = x - 0.5, 0.5 - y  # y grows downward in the API
    if math.hypot(dx, dy) < 0.12:
        return "中部"
    names = ["东", "东北", "北", "西北", "西", "西南", "南", "东南"]
    return names[round(math.degrees(math.atan2(dy, dx)) / 45) % 8]


def build(data):
    rows = []
    for key, d in sorted(data.items()):
        region = region_name(key)
        texts = d["static"].get("mapTextItems", [])
        majors = [t for t in texts if t["mapMarkerType"] == "Major"]
        info = {t["text"]: set() for t in texts}
        for item in d["dynamic"].get("mapItems", []):
            kind = BASES.get(item["iconType"])
            if not kind or not majors:
                continue
            near = min(majors, key=lambda t: math.hypot(t["x"] - item["x"], t["y"] - item["y"]))
            info[near["text"]].add(kind)
            if item["flags"] & VICTORY:
                info[near["text"]].add("胜利点")
        for t in texts:
            tags = sorted(info[t["text"]], key=lambda s: (s == "胜利点", s))
            rows.append([t["text"], region, direction(t["x"], t["y"]), "·".join(tags)])
    return rows


def main():
    maps = get(API)
    data = {}
    for i, m in enumerate(maps, 1):
        print(f"\r{i}/{len(maps)} {m}      ", end="", file=sys.stderr)
        data[m] = {"static": get(f"{API}/{m}/static"),
                   "dynamic": get(f"{API}/{m}/dynamic/public")}
        time.sleep(0.15)
    print(file=sys.stderr)
    write(build(data))


def write(rows):
    with open(OUT, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["name", "region", "direction", "type"])
        w.writerows(rows)
    print(f"{len(rows)} places -> {OUT}")


if __name__ == "__main__":
    if len(sys.argv) == 2:  # build from an already downloaded all.json
        write(build(json.load(open(sys.argv[1], encoding="utf-8"))))
    else:
        main()
