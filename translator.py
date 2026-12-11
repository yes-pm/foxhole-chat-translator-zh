"""Foxhole chat translator (external overlay, no game modification).

Reads the chat box by screen capture + Windows built-in OCR, translates new
lines with an OpenAI-compatible chat API (DeepSeek by default) and shows them
in a small always-on-top window.

It never injects into, reads memory of, or sends input to the game.
"""

import argparse
import asyncio
import ctypes
import difflib
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import simpledialog, messagebox

import numpy as np
import requests
from PIL import Image, ImageOps

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
GLOSSARY_PATH = HERE / "glossary.txt"

DEFAULT_CONFIG = {
    "api_key": "",
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-flash",
    "read_language": "简体中文",
    "ocr_engine": "rapid",
    "ocr_threads": 2,
    "ocr_language": "en-US",
    "ocr_scale": 2,
    "ocr_invert": True,
    "interval_seconds": 1.0,
    "skip_chinese_lines": True,
    "context_turns": 12,
    "ignore_patterns": ["在这里输入", "Press \\[TAB\\]", "Connected to .* Channel",
                        "杀死了友军", "killed teammate"],
    "region": None,
    "overlay_geometry": "718x560+20+200",
    "overlay_alpha": 0.85,
    "font_size": 11,
    "hide_overlay_from_capture": True,
    "hotkey_select_region": "ctrl+alt+s",
    "hotkey_pause": "ctrl+shift+f10",
    "game_process": "War-Win64-Shipping.exe",
    "debug": False,
}

user32 = ctypes.windll.user32


# --------------------------------------------------------------------------
# config / glossary
# --------------------------------------------------------------------------

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    env_key = os.environ.get("DEEPSEEK_API_KEY")
    if not cfg.get("api_key") and env_key:
        cfg["api_key"] = env_key
        cfg["_key_from_env"] = True
    return cfg


def save_config(cfg):
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    if cfg.get("_key_from_env"):
        data["api_key"] = ""
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def log(tag, msg):
    with open(HERE / "translator.log", "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} [{tag}] {msg}\n")


PLACES_PATH = HERE / "map_places.tsv"



GENERIC_WORDS = set("""north south east west upper lower great black white
grand little first second third river point coast bridge camp crossing
lake hill fort port marsh outpost station""".split())


def load_places():
    """name (lowercase) -> (name, region, direction, type) from map_places.tsv."""
    places, short = {}, {}
    if not PLACES_PATH.exists():
        return places
    import csv
    with open(PLACES_PATH, encoding="utf-8") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            name = row["name"]
            entry = (name, row["region"], row["direction"], row["type"])
            for key in {name.lower(), re.sub(r"^the ", "", name.lower())}:
                if len(key) >= 4:
                    places.setdefault(key, entry)
            first = re.sub(r"^the ", "", name.lower()).split(" ")[0].strip("'")
            if " " in name and len(first) >= 5 and first not in GENERIC_WORDS:
                short.setdefault(first, []).append(entry)
    # Players shorten names ("brackish" = Brackish Point); keep only
    # shortenings that point to a single place.
    for key, entries in short.items():
        if len(entries) == 1:
            places.setdefault(key, entries[0])
    return places


TERMS_PATH = HERE / "official_terms.tsv"


def load_terms():
    """English -> official Chinese name, taken from the game's own zh text."""
    terms = {}
    if TERMS_PATH.exists():
        import csv
        with open(TERMS_PATH, encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                terms[row["en"].lower()] = (row["en"], row["zh"])
    return terms


def load_glossary():
    if not GLOSSARY_PATH.exists():
        return ""
    lines = []
    for raw in GLOSSARY_PATH.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if s and not s.startswith("#"):
            lines.append(s)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# translation API
# --------------------------------------------------------------------------

class ContentRejected(RuntimeError):
    """The API refused this text (e.g. sensitive content)."""


class Translator:
    """One running conversation with the model, so names and places stay
    consistent between batches. The system prompt never changes, which lets
    the API reuse its prompt cache."""

    UNAVAILABLE = "（无法翻译）"

    def __init__(self, cfg):
        self.cfg = cfg
        self.glossary = load_glossary()
        self.places = load_places()
        self.terms = load_terms()
        self.max_history = int(cfg.get("context_turns", 12)) * 2
        self.history = []
        self.usage = {"hit": 0, "miss": 0, "out": 0, "calls": 0}
        self.system = self._system_prompt()

    def _chat(self, user):
        url = self.cfg["base_url"].rstrip("/") + "/chat/completions"
        messages = [{"role": "system", "content": self.system}, *self.history,
                    {"role": "user", "content": user}]
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {self.cfg['api_key']}"},
            json={"model": self.cfg["model"], "messages": messages,
                  "temperature": 0.2, "stream": False,
                  "thinking": {"type": "disabled"}},
            timeout=30,
        )
        if r.status_code == 400:
            raise ContentRejected(r.text[:200])
        if r.status_code != 200:
            raise RuntimeError(f"API {r.status_code}: {r.text[:200]}")
        data = r.json()
        u = data.get("usage", {})
        self.usage["hit"] += u.get("prompt_cache_hit_tokens", 0)
        self.usage["miss"] += u.get("prompt_cache_miss_tokens", u.get("prompt_tokens", 0))
        self.usage["out"] += u.get("completion_tokens", 0)
        self.usage["calls"] += 1
        choice = data["choices"][0]
        if choice.get("finish_reason") == "content_filter":
            raise ContentRejected("content_filter")
        return (choice["message"].get("content") or "").strip()

    def _system_prompt(self):
        target = self.cfg["read_language"]
        s = (
            "You translate chat messages from the online war game Foxhole, as "
            "one continuous conversation. The text was read from the screen by "
            "OCR, so it may contain small recognition errors; fix obvious ones "
            "silently.\n"
            "Each item looks like `[Region (channel)] [[TAG] Name]: message`. The "
            "speaker is the name in the second bracket and the message follows "
            "it. The word in parentheses is the channel (情报 Intel, 后勤 Logi, "
            "团队 Team; all channels are faction-only) and is UI text that OCR "
            "often garbles. "
            "Output each item as `[X] Name: translated message`, where X is the "
            "first bracket without the channel: a map region such as Endless "
            "Shore, or 世界/地区 when that is what it says. Drop the channel "
            "and the regiment tag.\n"
            "Player names: keep them in their original spelling. If OCR spells a "
            "name slightly differently from earlier in this conversation, use "
            "the earlier spelling. Use earlier messages as context.\n"
            "Places: never translate a town, region or base name. Write it in "
            "English exactly as in the place list (Old Jack Tar, never 老杰克 or "
            "老杰克酒馆; Silver, never 银). The user message may list possible "
            "places per item id. A word is a real place only when it is used as "
            "a location (at X, took X, push X, X is falling, X base ...). "
            "Everyday words (foundry, gold, silver, scorpion, stand ...) marked "
            "'other region' are almost never the place. If it is a place, write "
            "the English name and a short Chinese note after its first mention, "
            "e.g. `Old Jack Tar（Endless Shore 西·遗迹基地）`; otherwise translate "
            "the word normally with no note.\n"
            f"Translate every item into {target}. Keep game slang short and "
            "natural. Input is a JSON object mapping ids to items. Reply with "
            "ONLY a JSON object with the same ids, one translation per id. "
            "Never split or merge items.\n"
        )
        if self.glossary:
            s += (
                "\nGlossary (English game name = name the Chinese players use). "
                "Always use these:\n" + self.glossary + "\n"
            )
        return s

    def _places_note(self, lines):
        notes = []
        for i, line in enumerate(lines):
            m = re.match(r"\s*\[([^\]\(]+)", line)
            speaker_region = m.group(1).strip().lower() if m else ""
            text = line.lower()
            found = []
            for key, row in self.places.items():
                if row in found:
                    continue
                if re.search(r"(?<![a-z])" + re.escape(key) + r"(?![a-z])", text):
                    found.append(row)
            for n, r, d, t in found[:8]:
                here = "same region as speaker" if r.lower() == speaker_region else "other region"
                notes.append(f"id {i}: {n} | {r} {d}" + (f"·{t}" if t else "") + f" | {here}")
        if not notes:
            return ""
        return ("\nPossible places (id: name | region direction·what is there | "
                "relation to speaker):\n" + "\n".join(notes))

    def _terms_note(self, lines):
        text = " ".join(lines).lower()
        keys = [k for k in self.terms
                if k in text and re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", text)]
        # "rifle" is not worth listing when "assault rifle ammo" is
        keys = [k for k in keys if not any(k != o and k in o for o in keys)]
        found = [f"{self.terms[k][0]} = {self.terms[k][1]}" for k in keys]
        if not found:
            return ""
        return ("\nOfficial Chinese names from the game (use when the word is meant "
                "as this game item; the glossary wins if both list it):\n" + "\n".join(found[:20]))

    def translate_incoming(self, lines):
        """Translate a batch; if the API rejects it (e.g. sensitive content),
        retry one by one so only the offending message is left untranslated,
        shown as the original text."""
        try:
            return self._translate_batch(lines)
        except ContentRejected:
            if len(lines) == 1:
                return [lines[0] + self.UNAVAILABLE]
        out = []
        for line in lines:
            try:
                out.append(self._translate_batch([line])[0] or line + self.UNAVAILABLE)
            except ContentRejected:
                out.append(line + self.UNAVAILABLE)
        return out

    def _translate_batch(self, lines):
        payload = {str(i): l for i, l in enumerate(lines)}
        user = (json.dumps(payload, ensure_ascii=False) + self._places_note(lines)
                + self._terms_note(lines))
        out = self._chat(user)
        clean = re.sub(r"^```(?:json)?|```$", "", out.strip(), flags=re.M).strip()
        try:
            obj = json.loads(clean)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            result = [str(obj.get(str(i), "")) for i in range(len(lines))]
        elif isinstance(obj, list) and len(obj) == len(lines):
            result = [str(x) for x in obj]
        else:
            return [clean] + [""] * (len(lines) - 1)
        self.history.append({"role": "user", "content": user})
        self.history.append({"role": "assistant", "content": clean})
        if len(self.history) > self.max_history:
            # Drop the older half at once, not one turn at a time, so the
            # start of the conversation stays the same and the cache keeps hitting.
            self.history = self.history[-(self.max_history // 2):]
        return result

# --------------------------------------------------------------------------
# OCR (Windows.Media.Ocr)
# --------------------------------------------------------------------------

class WinOcr:
    def __init__(self, language_tag):
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        lang = Language(language_tag)
        if not OcrEngine.is_language_supported(lang):
            available = [l.language_tag for l in OcrEngine.available_recognizer_languages]
            raise RuntimeError(
                f"Windows OCR has no '{language_tag}'. Installed: {available}"
            )
        self.engine = OcrEngine.try_create_from_language(lang)
        self.loop = asyncio.new_event_loop()

    async def _recognize(self, img):
        from winrt.windows.graphics.imaging import (
            BitmapAlphaMode,
            BitmapPixelFormat,
            SoftwareBitmap,
        )
        from winrt.windows.storage.streams import DataWriter

        rgba = img.convert("RGBA")
        r, g, b, a = rgba.split()
        bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
        writer = DataWriter()
        writer.write_bytes(bgra)
        bmp = SoftwareBitmap.create_copy_from_buffer(
            writer.detach_buffer(),
            BitmapPixelFormat.BGRA8,
            rgba.width,
            rgba.height,
            BitmapAlphaMode.PREMULTIPLIED,
        )
        result = await self.engine.recognize_async(bmp)
        return [line.text for line in result.lines]

    def read(self, img):
        return self.loop.run_until_complete(self._recognize(img))


class RapidOcrEngine:
    """PaddleOCR models via onnxruntime: reads Chinese + English, more accurate.

    Finding text boxes is cheap; reading them is the slow part. Lines that were
    already read in an earlier frame (same text pixels, maybe scrolled) are
    taken from a cache, so usually only the new lines are read."""

    def __init__(self, threads):
        from rapidocr import RapidOCR
        from rapidocr.ch_ppocr_rec import TextRecInput

        self.TextRecInput = TextRecInput
        self.engine = RapidOCR(params={
            "Global.use_cls": False,
            "Global.log_level": "error",
            "EngineConfig.onnxruntime.intra_op_num_threads": threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        })
        self.cache = deque(maxlen=300)  # (width, height, signature, text)

    @staticmethod
    def _signature(crop):
        # Whole grey-level pattern of the line, normalised. A thresholded
        # bright-pixel mask was not enough: dim lines all looked empty and
        # got each other's text.
        g = np.asarray(Image.fromarray(crop.max(axis=2)).resize((160, 16), Image.BILINEAR),
                       dtype=np.float32)
        return (g - g.mean()) / (g.std() + 1e-6)

    def _lookup(self, w, h, sig):
        for cw, ch, csig, text in reversed(self.cache):
            if abs(cw - w) <= 3 and abs(ch - h) <= 2 and np.abs(csig - sig).mean() < 0.35:
                return text
        return None

    def read(self, img):
        arr = np.asarray(img.convert("RGB"))[:, :, ::-1].copy()
        if self.engine.text_rec is None:  # first call loads the models
            res = self.engine(arr)
            boxes = [] if res.boxes is None else list(res.boxes)
            texts = list(res.txts or [])
            return boxes_to_lines(boxes, texts)
        det = self.engine(arr, use_det=True, use_cls=False, use_rec=False)
        boxes = [] if det.boxes is None else list(det.boxes)
        crops, sigs, texts, todo = [], [], [], []
        for i, box in enumerate(boxes):
            b = np.asarray(box).astype(int)
            x0, y0 = max(b[:, 0].min() - 2, 0), max(b[:, 1].min() - 2, 0)
            x1, y1 = b[:, 0].max() + 2, b[:, 1].max() + 2
            crop = arr[y0:y1, x0:x1]
            if crop.size == 0:
                crops.append(None); sigs.append(None); texts.append("")
                continue
            sig = self._signature(crop)
            hit = self._lookup(crop.shape[1], crop.shape[0], sig)
            crops.append(crop); sigs.append(sig); texts.append(hit)
            if hit is None:
                todo.append(i)
        if todo:
            out = self.engine.text_rec(self.TextRecInput(img=[crops[i].copy() for i in todo]))
            for i, txt, score in zip(todo, out.txts, out.scores):
                txt = txt if score >= 0.5 else ""
                texts[i] = txt
                self.cache.append((crops[i].shape[1], crops[i].shape[0], sigs[i], txt))
        keep = [(b, t) for b, t in zip(boxes, texts) if t]
        return boxes_to_lines([b for b, _ in keep], [t for _, t in keep])


def boxes_to_lines(boxes, txts):
    """Put text pieces that sit on the same row into one line, top to bottom.
    A piece far to the right of the rest (text in the game world behind the
    chat panel) becomes its own line instead of being glued on."""
    items = []
    for box, txt in zip(boxes, txts):
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        items.append(((min(ys) + max(ys)) / 2, max(ys) - min(ys), min(xs), max(xs), txt))
    items.sort()
    rows = []
    for yc, h, x0, x1, txt in items:
        if rows and abs(yc - rows[-1]["y"]) < h * 0.5:
            rows[-1]["parts"].append((x0, x1, h, txt))
        else:
            rows.append({"y": yc, "parts": [(x0, x1, h, txt)]})
    lines = []
    for r in rows:
        parts = sorted(r["parts"])
        current = [parts[0]]
        for p in parts[1:]:
            if p[0] - current[-1][1] > 2.5 * max(p[2], current[-1][2]):
                lines.append(" ".join(t for *_, t in current))
                current = [p]
            else:
                current.append(p)
        lines.append(" ".join(t for *_, t in current))
    return lines


class WinOcrEngine:
    def __init__(self, cfg):
        self.ocr = WinOcr(cfg["ocr_language"])
        self.cfg = cfg

    def read(self, img):
        return self.ocr.read(preprocess(img, self.cfg["ocr_scale"], self.cfg["ocr_invert"]))


def make_ocr(cfg):
    if cfg.get("ocr_engine", "rapid") == "rapid":
        return RapidOcrEngine(int(cfg.get("ocr_threads", 2)))
    return WinOcrEngine(cfg)


def preprocess(img, scale, invert):
    img = img.convert("L")
    if scale and scale != 1:
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    if invert:
        img = ImageOps.invert(img)
    img = ImageOps.autocontrast(img)
    return img


# --------------------------------------------------------------------------
# line bookkeeping
# --------------------------------------------------------------------------

CJK_RE = re.compile(r"[一-鿿]")


def normalize(s):
    return re.sub(r"\s+", " ", s).strip().lower()


def split_message(msg):
    """'[Region] [[TAG] Name]: text' -> ('[Region] [[TAG] Name]', 'text')."""
    cut = msg.rfind("]", 0, 80)
    if cut < 0:
        return "", msg
    return msg[:cut + 1], msg[cut + 1:].lstrip(" :：")


def _plain(s):
    return re.sub(r"[\W_]+", "", s.lower())


def same_message(a, b):
    ha, ba = split_message(a)
    hb, bb = split_message(b)
    if difflib.SequenceMatcher(None, _plain(ha), _plain(hb)).ratio() < 0.75:
        return False
    pa, pb = _plain(ba), _plain(bb)
    if min(len(pa), len(pb)) < 10:
        return pa == pb
    return difflib.SequenceMatcher(None, pa, pb).ratio() >= 0.85


class SeenLines:
    """Remembers messages so one that stays on screen is translated once.

    Speaker and text are compared separately, so 'yes' and 'no' from the same
    player are two messages. A message that was not on screen for a while is
    forgotten, and the same text twice in one frame counts twice."""

    def __init__(self, forget_after=300):
        self.items = []  # [message, last_seen_time]
        self.forget_after = forget_after

    def new_messages(self, msgs):
        now = time.time()
        self.items = [it for it in self.items if now - it[1] < self.forget_after]
        used, new = set(), []
        for m in msgs:
            match = None
            for idx in range(len(self.items) - 1, -1, -1):
                if idx not in used and same_message(m, self.items[idx][0]):
                    match = idx
                    break
            if match is None:
                self.items.append([m, now])
                used.add(len(self.items) - 1)
                new.append(m)
            else:
                self.items[match][1] = now
                used.add(match)
        return new


def group_messages(lines, ignore=()):
    """Join wrapped lines: every Foxhole chat message has a [tag] near its start."""
    msgs = []
    for raw in lines:
        s = raw.strip()
        if not s or any(re.search(p, s) for p in ignore):
            continue
        m = re.search(r"[\[(]", s[:7])
        if m and re.search(r"[\]:]", s[:60]):
            msgs.append(s[m.start():])
        elif msgs and re.search(r"[A-Za-z0-9\u0400-\u04ff]", s):
            msgs[-1] += " " + s
    return msgs


NAMEPLATE_RE = re.compile(r"^\[[^\]]{1,10}\]\s*[^\[\]:]{1,32}\(\s*[A-Za-z ]{2,12}\)\s*$")


def useful(line, skip_chinese):
    s = line.strip()
    if len(s) < 2 or NAMEPLATE_RE.match(s):
        return False
    letters = len(re.findall(r"[A-Za-zЀ-ӿ一-鿿]", s))
    if letters < 3 or letters < len(re.sub(r"\s", "", s)) * 0.6:
        return False
    if skip_chinese:
        cjk = len(CJK_RE.findall(s))
        if cjk and cjk >= len(re.sub(r"\s", "", s)) * 0.3:
            return False
    return True


# --------------------------------------------------------------------------
# worker thread: capture -> OCR -> translate
# --------------------------------------------------------------------------

class Worker(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.paused = False
        self.seen = SeenLines()
        self.last_frame = None
        self.pending = queue.Queue()

    def run(self):
        import mss

        cfg = self.app.cfg
        try:
            ocr = make_ocr(cfg)
        except Exception as e:  # noqa: BLE001
            self.app.post("error", f"OCR 初始化失败：{e}")
            return
        threading.Thread(target=self._translate_loop, daemon=True).start()
        with mss.mss() as sct:
            while True:
                time.sleep(cfg["interval_seconds"])
                region = cfg.get("region")
                if self.paused or not region or not game_in_front(cfg):
                    continue
                try:
                    shot = sct.grab(region)
                    img = Image.frombytes("RGB", shot.size, shot.rgb)
                    if not self._changed(img):
                        continue
                    t0 = time.time()
                    lines = ocr.read(img)
                    msgs = group_messages(lines, cfg.get("ignore_patterns", []))
                    msgs = [m for m in msgs if useful(m, cfg["skip_chinese_lines"])]
                    new = self.seen.new_messages(msgs)
                    if cfg.get("debug"):
                        img.save(HERE / "debug_capture.png")
                        log("OCR", f"{time.time() - t0:.2f}s " + " | ".join(lines))
                    for m in new:
                        self.pending.put(m)
                except Exception as e:  # noqa: BLE001
                    self.app.post("error", str(e)[:200])
                    log("ERROR", repr(e))
                    time.sleep(3)

    def _translate_loop(self):
        cfg = self.app.cfg
        translator = Translator(cfg)
        recent = []
        while True:
            batch = [self.pending.get()]
            while not self.pending.empty() and len(batch) < 20:
                batch.append(self.pending.get_nowait())
            # Shown as they are, without asking the API: one-character messages
            # ("F", "?") and the same player repeating the same words.
            now = time.time()
            recent = [(m, t) for m, t in recent if now - t < 120]
            trivial = []
            for m in batch:
                if (len(_plain(split_message(m)[1])) <= 1
                        or any(same_message(m, old) for old, _ in recent)):
                    trivial.append(m)
                recent.append((m, now))
            for m in trivial:
                self.app.post("line", (m, ""))
            batch = [m for m in batch if m not in trivial]
            if not batch:
                continue
            if not cfg.get("api_key"):
                for m in batch:
                    self.app.post("line", (m, "（没有 API key，未翻译）"))
                continue
            try:
                t0 = time.time()
                out = translator.translate_incoming(batch)
                for src, dst in zip(batch, out):
                    self.app.post("line", (src, dst))
                    if cfg.get("debug"):
                        log("TR", f"{time.time() - t0:.2f}s {src}  =>  {dst}")
            except Exception as e:  # noqa: BLE001
                for m in batch:
                    self.app.post("line", (m, m + "（翻译出错）"))
                self.app.post("error", str(e)[:200])
                log("ERROR", repr(e))
                time.sleep(2)

    def _changed(self, img):
        # Only bright pixels count: chat text is bright, the game world seen
        # through the translucent chat panel is darkened, so walking around
        # does not trigger a new OCR pass.
        mask = np.asarray(img.convert("RGB")).max(axis=2) > 170
        if self.last_frame is not None and self.last_frame.shape == mask.shape:
            if (mask != self.last_frame).mean() < 0.002:
                return False
        self.last_frame = mask
        return True


# --------------------------------------------------------------------------
# Windows helpers
# --------------------------------------------------------------------------

def foreground_process_name():
    """Executable name of the window in front, e.g. War-Win64-Shipping.exe."""
    hwnd = user32.GetForegroundWindow()
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = ctypes.c_ulong(len(buf))
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h)


def game_in_front(cfg):
    name = foreground_process_name().lower()
    game = cfg.get("game_process", "").lower()
    # our own overlay counts too: the game is still on screen behind it
    return not game or name == game or name in ("python.exe", "pythonw.exe")


def set_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        user32.SetProcessDPIAware()


def hwnd_of(win):
    win.update_idletasks()
    return int(win.wm_frame(), 16)


def exclude_from_capture(win):
    # WDA_EXCLUDEFROMCAPTURE: keeps the overlay out of our own screenshots.
    user32.SetWindowDisplayAffinity(hwnd_of(win), 0x11)


def bring_to_front(hwnd):
    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None)
    me = ctypes.windll.kernel32.GetCurrentThreadId()
    if fg_thread != me:
        user32.AttachThreadInput(me, fg_thread, True)
    user32.ShowWindow(hwnd, 5)
    user32.SetForegroundWindow(hwnd)
    if fg_thread != me:
        user32.AttachThreadInput(me, fg_thread, False)


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

class App:
    BG = "#16181c"
    FG = "#f2f2f2"
    DIM = "#8a8f98"
    WARN = "#f0b44c"

    def __init__(self):
        self.cfg = load_config()
        self.events = queue.Queue()
        self.root = tk.Tk()
        self.root.title("Foxhole 翻译")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.cfg["overlay_alpha"])
        self.root.configure(bg=self.BG)
        self.root.geometry(self.cfg["overlay_geometry"])
        self._build()
        self.worker = Worker(self)
        self._drag = None

    # ---- layout ----
    def _build(self):
        fs = self.cfg["font_size"]
        bar = tk.Frame(self.root, bg="#2a2e35")
        bar.pack(fill="x")
        self.title = tk.Label(
            bar, bg="#2a2e35", fg=self.FG, font=("Microsoft YaHei UI", 9),
            text=self._title_text(),
        )
        self.title.pack(side="left", padx=6, pady=2)
        close = tk.Label(bar, text="×", bg="#2a2e35", fg=self.FG, font=("Segoe UI", 11), cursor="hand2")
        close.pack(side="right", padx=6)
        close.bind("<Button-1>", lambda e: self.quit())
        for w in (bar, self.title):
            w.bind("<ButtonPress-1>", self._start_move)
            w.bind("<B1-Motion>", self._move)
            w.bind("<ButtonRelease-1>", lambda e: self._save_geometry())

        self.text = tk.Text(
            self.root, bg=self.BG, fg=self.FG, bd=0, wrap="word",
            font=("Microsoft YaHei UI", fs), padx=8, pady=4, cursor="arrow",
        )
        self.text.pack(fill="both", expand=True)
        self.text.tag_configure("src", foreground=self.DIM, font=("Segoe UI", fs - 2))
        self.text.tag_configure("dst", foreground=self.FG)
        self.text.tag_configure("sys", foreground=self.WARN, font=("Microsoft YaHei UI", fs - 1))
        self.text.configure(state="disabled")

        grip = tk.Label(self.root, text="◢", bg=self.BG, fg=self.DIM, cursor="size_nw_se")
        grip.place(relx=1.0, rely=1.0, anchor="se")
        grip.bind("<ButtonPress-1>", self._start_move)
        grip.bind("<B1-Motion>", self._resize)
        grip.bind("<ButtonRelease-1>", lambda e: self._save_geometry())

    def _title_text(self):
        c = self.cfg
        state = "  [暂停]" if getattr(self, "worker", None) and self.worker.paused else ""
        return (
            f"{c['hotkey_select_region'].upper()} 框选聊天  "
            f"{c['hotkey_pause'].upper()} 暂停{state}"
        )

    def _start_move(self, e):
        self._drag = (e.x_root, e.y_root, self.root.winfo_x(), self.root.winfo_y(),
                      self.root.winfo_width(), self.root.winfo_height())

    def _move(self, e):
        x0, y0, wx, wy, _, _ = self._drag
        self.root.geometry(f"+{wx + e.x_root - x0}+{wy + e.y_root - y0}")

    def _resize(self, e):
        x0, y0, _, _, w, h = self._drag
        self.root.geometry(f"{max(220, w + e.x_root - x0)}x{max(100, h + e.y_root - y0)}")

    def _save_geometry(self):
        self.cfg["overlay_geometry"] = self.root.geometry()
        save_config(self.cfg)

    # ---- output ----
    def post(self, kind, payload):
        self.events.put((kind, payload))

    def _append(self, chunks):
        self.text.configure(state="normal")
        for s, tag in chunks:
            self.text.insert("end", s, tag)
        lines = int(self.text.index("end-1c").split(".")[0])
        if lines > 200:
            self.text.delete("1.0", f"{lines - 200}.0")
        self.text.see("end")
        self.text.configure(state="disabled")

    def _pump(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "line":
                    src, dst = payload
                    chunks = [(src + "\n", "src")]
                    if dst:
                        chunks.append((dst + "\n", "dst"))
                    self._append(chunks)
                elif kind in ("error", "info"):
                    self._append([(payload + "\n", "sys")])
                elif kind == "select":
                    self.select_region()
                elif kind == "pause":
                    self.worker.paused = not self.worker.paused
                    self.title.configure(text=self._title_text())
        except queue.Empty:
            pass
        self.root.after(100, self._pump)

    # ---- region selection ----
    def select_region(self):
        if getattr(self, "_selecting", False):
            return
        self._selecting = True
        prev = user32.GetForegroundWindow()
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        top = tk.Toplevel(self.root)
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.attributes("-alpha", 0.3)
        top.geometry(f"{vw}x{vh}+{vx}+{vy}")
        cv = tk.Canvas(top, bg="black", highlightthickness=0, cursor="crosshair")
        cv.pack(fill="both", expand=True)
        cv.create_text(vw // 2, 60, fill="white", font=("Microsoft YaHei UI", 20),
                       text="拖动鼠标框住聊天框，Esc 取消")
        state = {}

        def close():
            self._selecting = False
            if not top.winfo_exists():
                return
            top.destroy()
            if prev:
                bring_to_front(prev)

        def down(e):
            state["p"] = (e.x, e.y)
            state["r"] = cv.create_rectangle(e.x, e.y, e.x, e.y, outline="#ff4040", width=3)

        def drag(e):
            if "r" in state:
                x, y = state["p"]
                cv.coords(state["r"], x, y, e.x, e.y)

        def up(e):
            if "p" not in state:
                return
            x, y = state["p"]
            left, right = sorted((x, e.x))
            top_, bottom = sorted((y, e.y))
            close()
            if right - left < 20 or bottom - top_ < 20:
                self.post("info", "框太小，没有保存。")
                return
            self.cfg["region"] = {"left": vx + left, "top": vy + top_,
                                  "width": right - left, "height": bottom - top_}
            save_config(self.cfg)
            self.worker.last_frame = None
            self.post("info", f"已保存聊天框位置：{self.cfg['region']}")

        cv.bind("<ButtonPress-1>", down)
        cv.bind("<B1-Motion>", drag)
        cv.bind("<ButtonRelease-1>", up)
        top.bind("<Escape>", lambda e: close())
        top.after(30000, close)
        top.after(50, lambda: (bring_to_front(hwnd_of(top)), top.focus_force()))

    # ---- lifecycle ----
    def ask_key(self):
        key = simpledialog.askstring(
            "DeepSeek API key",
            "粘贴你自己的 DeepSeek API key（只保存在本机 config.json）：",
            show="*", parent=self.root,
        )
        if key:
            self.cfg["api_key"] = key.strip()
            save_config(self.cfg)

    def register_hotkeys(self):
        import keyboard

        keyboard.add_hotkey(self.cfg["hotkey_select_region"], lambda: self.post("select", None))
        keyboard.add_hotkey(self.cfg["hotkey_pause"], lambda: self.post("pause", None))

    def quit(self):
        self._save_geometry()
        self.root.destroy()

    def run(self):
        if not CONFIG_PATH.exists():
            save_config(self.cfg)
        if not self.cfg.get("api_key"):
            self.ask_key()
        if self.cfg.get("hide_overlay_from_capture"):
            exclude_from_capture(self.root)
        self.register_hotkeys()
        self.worker.start()
        if not self.cfg.get("region"):
            self.post("info", f"先按 {self.cfg['hotkey_select_region'].upper()} 框选游戏里的聊天框。")
        else:
            self.post("info", "开始读取聊天框。")
        self._pump()
        self.root.mainloop()


# --------------------------------------------------------------------------
# command line test: python translator.py --test-image chat.png
# --------------------------------------------------------------------------

def test_image(path, translate):
    cfg = load_config()
    img = Image.open(path)
    lines = make_ocr(cfg).read(img)
    print("OCR lines:")
    for l in lines:
        print("  ", l)
    keep = [l for l in group_messages(lines, cfg.get("ignore_patterns", [])) if useful(l, cfg["skip_chinese_lines"])]
    if translate and keep:
        print("\nTranslations:")
        for s, d in zip(keep, Translator(cfg).translate_incoming(keep)):
            print("  ", s, "->", d)


def main():
    set_dpi_aware()
    p = argparse.ArgumentParser()
    p.add_argument("--test-image", help="run OCR on an image file and exit")
    p.add_argument("--no-translate", action="store_true")
    a = p.parse_args()
    if a.test_image:
        sys.stdout.reconfigure(encoding="utf-8")
        test_image(a.test_image, not a.no_translate)
        return
    App().run()


if __name__ == "__main__":
    main()
