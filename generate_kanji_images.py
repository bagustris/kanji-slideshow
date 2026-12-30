#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JLPT N2 Kanji Image Generator
Processes kanji data from CSV file and creates wallpaper images.

Input format expected (CSV file with header):
```
kanji,meaning,readings,compounds
腕,"arm, ability, talent",ワン; うで,"右腕 (うわん) = right arm; 手腕 (しゅわん) = ability; ..."
```
"""

import csv
import glob
import math
import os
import re
import subprocess
import sys
import tempfile
import argparse
import logging
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pitch-accent helpers
# ---------------------------------------------------------------------------

# Small kana that attach to the preceding character to form a single mora
# (e.g. き + ょ → "きょ")
_COMBINING_SMALL_KANA = frozenset("ゃゅょぁぃぅぇぉゎャュョァィゥェォヮ")


def split_into_morae(text):
    """Split kana text into mora units, grouping digraphs such as きょ."""
    morae = []
    i = 0
    while i < len(text):
        if i + 1 < len(text) and text[i + 1] in _COMBINING_SMALL_KANA:
            morae.append(text[i] + text[i + 1])
            i += 2
        else:
            morae.append(text[i])
            i += 1
    return morae


def pitch_pattern(n_morae, accent):
    """Return a list of bool (True = HIGH pitch) for each mora.

    accent 0  – heiban:    mora 1 LOW,  morae 2..n HIGH,  no drop
    accent 1  – atamadaka: mora 1 HIGH, morae 2..n LOW
    accent N  – (naka/odaka): mora 1 LOW, morae 2..N HIGH, morae N+1.. LOW
    """
    if n_morae == 1 and accent == 0:
        # Match 10ten's single-mora heiban display.
        return [True]

    result = []
    for k in range(1, n_morae + 1):
        if accent == 0:
            high = k > 1
        elif accent == 1:
            high = k == 1
        else:
            high = 2 <= k <= accent
        result.append(high)
    return result


from typing import Optional
from PIL import Image, ImageDraw, ImageFont

# Default image configuration (wallpaper baseline)
BASE_IMAGE_WIDTH = 1920
BASE_IMAGE_HEIGHT = 1080
BACKGROUND_COLOR = (0, 0, 0)
TEXT_COLOR = (255, 255, 255)
KANJI_COLOR = (255, 255, 255)
ACCENT_COLOR = (80, 200, 255)  # blue: the studied kanji inside words
READING_COLOR = (255, 165, 0)  # orange: every reading
MUTED_COLOR = (150, 150, 150)  # gray: secondary info
LABEL_COLOR = (110, 210, 140)  # green: 音 訓 部首 混同 tags (not the blue target kanji)
ITEM_COLOR = (200, 200, 200)  # light gray: radical / confusable characters
BOX_FILL_COLOR = (20, 20, 20)
PILL_COLOR = (40, 40, 40, 255)

MAX_KUN_READINGS = 4  # keep the card glanceable
MAX_COMPOUNDS = 3

# Resolve data/output paths against the script so it works from any cwd.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KANJI_DIR = os.path.join(BASE_DIR, "vendor/kanji-data/kanji")
SENTENCE_FILE = os.path.join(BASE_DIR, "vendor/kanji-data/sentences/examples.utf")

# "一杯 (いっぱい·(名)1,(副)0) = a cup of ...": word, reading·accent, meaning.
# The accent part may hold its own parentheses with a part of speech.
COMPOUND_RE = re.compile(
    r"([^\s(\"]+)\s*\"?\(((?:[^()]|\([^()]*\))*)\)\s*=\s*(.+)"
)


def split_outside_parens(text, separator):
    """Split text on a separator character, except inside parentheses."""
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += (ch == "(") - (ch == ")" and depth > 0)
        if ch == separator and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return [p for p in parts + [cur.strip()] if p]


def count_words():
    """Count how often each word occurs in the example sentences ("B:" lines)."""
    counts = Counter()
    if os.path.exists(SENTENCE_FILE):
        with open(SENTENCE_FILE, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("B: "):
                    # 会う[01], 彼(かれ)[01], 無い{ない}, ...: the word comes first.
                    counts.update(re.split(r"[(\[{~|]", t)[0] for t in line[3:].split())
    else:
        logger.warning(f"No word counts, keeping the CSV order: {SENTENCE_FILE} not found")
    return counts


class KanjiImageGenerator:
    def __init__(
        self,
        image_width=BASE_IMAGE_WIDTH,
        image_height=BASE_IMAGE_HEIGHT,
        show_pitch_accent=False,
        show_sentence=False,
    ):
        self.image_width = int(image_width)
        self.image_height = int(image_height)
        self.show_pitch_accent = show_pitch_accent
        self.show_sentence = show_sentence
        self.scale = min(
            self.image_width / float(BASE_IMAGE_WIDTH),
            self.image_height / float(BASE_IMAGE_HEIGHT),
        )
        self.font_large = None
        self.font_meaning = None
        self.font_compound = None
        self._load_fonts()

    def _s(self, px, minimum=1):
        """Scale a pixel value from the 1920x1080 baseline."""
        return max(int(round(px * self.scale)), minimum)

    def _load_fonts(self):
        """Load suitable fonts for Japanese characters."""
        font_paths = [
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",  # Now using regular (non-bold) font
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",  # Fallback Bold
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Regular.ttf",  # Fallback Regular
            "/System/Library/Fonts/Hiragino Sans GB.ttc",  # macOS
            "/Windows/Fonts/msgothic.ttc",  # Windows
        ]

        # Try to load fonts in different sizes.
        # Font sizes are scaled based on the chosen output resolution.
        for font_path in font_paths:
            if not os.path.exists(font_path):
                continue

            fonts = {}
            font_sizes = {
                "font_large": ("Main kanji", 400, 40),
                "font_meaning": ("Meaning", 68, 18),
                "font_reading": ("Reading pills", 54, 15),
                "font_compound": ("Compounds / sentence", 50, 15),
                "font_label": ("Labels / small text", 30, 11),
            }

            success = True
            for attr_name, (desc, size, minimum) in font_sizes.items():
                try:
                    setattr(
                        self,
                        attr_name,
                        ImageFont.truetype(font_path, self._s(size, minimum=minimum)),
                    )
                except Exception as e:
                    logger.warning(f"Failed to load {desc} from {font_path}: {e}")
                    success = False
                    break

            if success:
                logger.info(f"Successfully loaded font: {font_path}")
                return

        # Fallback to default font
        logger.warning(
            "Using default font. Japanese characters may not display correctly."
        )
        try:
            for name in (
                "font_large",
                "font_meaning",
                "font_reading",
                "font_compound",
                "font_label",
            ):
                setattr(self, name, ImageFont.load_default())
        except Exception as e:
            logger.error(f"Could not load any font: {e}")

    def parse_csv_entry(self, row):
        """
        Parse a kanji entry from CSV format.

        Args:
            row (dict): CSV row with keys: kanji, meaning, readings, compounds

        Returns:
            dict: Parsed kanji data
        """
        kanji = self._get_csv_value(row, "kanji")
        meaning = self._get_csv_value(row, "meaning")
        readings_str = self._get_csv_value(row, "readings")
        compounds_str = self._get_csv_value(row, "compounds")

        # Parse readings - separate hiragana and katakana
        hiragana_readings = []
        katakana_readings = []

        if readings_str:
            # Split by semicolon and comma
            reading_parts = []
            for part in readings_str.split(";"):
                reading_parts.extend([p.strip() for p in part.split(",") if p.strip()])

            for reading in reading_parts:
                reading = reading.strip()
                if reading:
                    # Check if it's hiragana or katakana
                    if re.match(r"^[\u3040-\u309F\s・.,ー]+$", reading):  # Hiragana
                        hiragana_readings.append(reading)
                    elif re.match(r"^[\u30A0-\u30FF\s・,ー]+$", reading):  # Katakana
                        katakana_readings.append(reading)
                    else:
                        # Mixed or other - try to separate
                        hiragana_part = re.findall(r"[\u3040-\u309F・.,ー]+", reading)
                        katakana_part = re.findall(r"[\u30A0-\u30FF・,ー]+", reading)
                        if hiragana_part:
                            hiragana_readings.extend(hiragana_part)
                        if katakana_part:
                            katakana_readings.extend(katakana_part)

        # Deduplicate while preserving order
        hiragana_readings = list(dict.fromkeys(hiragana_readings))
        katakana_readings = list(dict.fromkeys(katakana_readings))

        # Cap kun'yomi to avoid overwhelming the layout
        if len(hiragana_readings) > MAX_KUN_READINGS:
            hiragana_readings = hiragana_readings[:MAX_KUN_READINGS]

        # Parse compounds - format: "右腕 (うわん) = right arm; 手腕 (しゅわん) = ability; ..."
        compounds = []
        if compounds_str:
            for compound_part in split_outside_parens(compounds_str, ";"):
                match = COMPOUND_RE.match(compound_part)
                if match:
                    compound_kanji = match.group(1)
                    # Skip entries that are just the learned kanji alone
                    if compound_kanji == kanji:
                        continue
                    reading, _, accent = match.group(2).partition("·")
                    # Accent numbers only: "(名)1,(副)0" -> "1,0"
                    accents = re.findall(r"\d+", re.sub(r"\([^()]*\)", "", accent))
                    compounds.append(
                        {
                            "kanji": compound_kanji,
                            "reading": reading.strip(),
                            "pitch_accent": ",".join(accents) or None,
                            "meaning": match.group(3).strip(),
                        }
                    )

        # Optional enrichment fields (added by enrich_kanji_csv.py)
        sentence = row.get("sentence", "").strip() if "sentence" in row else ""
        translation = row.get("translation", "").strip() if "translation" in row else ""
        radicals = row.get("radicals", "").strip() if "radicals" in row else ""
        confusables = row.get("confusables", "").strip() if "confusables" in row else ""

        return {
            "kanji": kanji,
            "meaning": meaning,
            "hiragana_readings": hiragana_readings,
            "katakana_readings": katakana_readings,
            "compounds": compounds,
            "sentence": sentence,
            "translation": translation,
            "radicals": radicals.split() if radicals else [],
            "confusables": [c for c in confusables.split(",") if c]
            if confusables
            else [],
        }

    @staticmethod
    def _get_csv_value(row, field_name):
        """Return a normalized CSV field value or raise a clear error."""
        if field_name not in row:
            raise KeyError("Missing required CSV column: {}".format(field_name))

        value = row[field_name]
        if value is None:
            return ""

        return value.strip()

    def _truncate_text(self, text, font, max_width, draw, strip_parens=False):
        """Truncate text to fit max_width by removing comma-separated segments or using ellipsis."""
        if not text or max_width <= 0:
            return ""

        # Initial check
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width:
            return text

        # Try removing segments separated by commas
        # Glosses only: drop parenthetical asides first, e.g.
        # "(making) concentrated attack (on)" -> "concentrated attack".
        if strip_parens:
            bare = re.sub(r"\s*\([^()]*\)", "", text).strip()
            if bare and bare != text:
                bbox = draw.textbbox((0, 0), bare, font=font)
                if bbox[2] - bbox[0] <= max_width:
                    return bare
                text = bare

        parts = split_outside_parens(text, ",")
        while len(parts) > 1:
            parts.pop()
            truncated = ", ".join(parts)
            if not truncated:
                break
            bbox = draw.textbbox((0, 0), truncated, font=font)
            if bbox[2] - bbox[0] <= max_width:
                return truncated

        # Still too long: cut at a word boundary (or per character for
        # Japanese text, which has no spaces) and add an ellipsis.
        first = parts[0] if parts else text
        units = first.split(" ") if " " in first else list(first)
        joiner = " " if " " in first else ""
        while units:
            cand = joiner.join(units) + "…"
            bbox = draw.textbbox((0, 0), cand, font=font)
            if bbox[2] - bbox[0] <= max_width:
                return cand
            units.pop()
        # Even the first word does not fit: cut it per character.
        chars = first
        while chars:
            cand = chars + "…"
            bbox = draw.textbbox((0, 0), cand, font=font)
            if bbox[2] - bbox[0] <= max_width:
                return cand
            chars = chars[:-1]
        return ""

    def _text_w(self, draw, text, font):
        b = draw.textbbox((0, 0), text, font=font)
        return b[2] - b[0]

    def _render(self, draw, d, top):
        """Draw the whole card with its top edge at `top`; return the bottom y.

        Called twice: once on a scratch canvas to measure the height (so the
        card can be vertically centred), then for real.
        """
        kanji = d["kanji"]
        W = self.image_width
        left_x = self._s(100)
        right_x = self._s(620)
        right_w = W - right_x - self._s(80)
        gap = self._s(26)

        # --- Left: the big kanji, then small radicals / confusables ---
        kb = draw.textbbox((0, 0), kanji, font=self.font_large)
        glyph_h = kb[3] - kb[1]
        # Offset so the visible glyph (not the font box) starts at `top`.
        draw.text((left_x - kb[0], top - kb[1]), kanji, font=self.font_large, fill=KANJI_COLOR)
        left_y = top + glyph_h + self._s(30)
        for label, items in (("部首", d["radicals"]), ("混同", d["confusables"])):
            if items:
                draw.text((left_x, left_y), label, font=self.font_label, fill=LABEL_COLOR)
                label_w = int(self.font_label.getlength(label + "  "))  # advance width, includes the spaces
                text = self._truncate_text(
                    " ".join(items),
                    self.font_label,
                    right_x - left_x - self._s(40) - label_w,
                    draw,
                )
                draw.text(
                    (left_x + label_w, left_y),
                    text,
                    font=self.font_label,
                    fill=ITEM_COLOR,
                )
                left_y += self._s(44)

        # --- Right: meaning ---
        y = top
        senses = [s.strip() for s in d["meaning"].split(",") if s.strip()][:3]
        meaning = self._truncate_text(", ".join(senses), self.font_meaning, right_w, draw)
        draw.text((right_x, y), meaning, font=self.font_meaning, fill=TEXT_COLOR)
        y += self._s(125)

        # --- Readings: on'yomi / kun'yomi as pills ---
        def readings_row(readings, marker, y):
            pad_x, pad_y = self._s(12), self._s(6)
            x = right_x
            draw.text((x, y + self._s(8)), marker, font=self.font_label, fill=LABEL_COLOR)
            x += self._s(52)
            line_start = x
            row_h = self._s(92)
            for r in readings:
                head, _, tail = r.replace("・", ".").partition(".")
                w_head = self._text_w(draw, head, self.font_reading)
                w_tail = self._text_w(draw, tail, self.font_reading) if tail else 0
                w = w_head + w_tail
                if x + w + 2 * pad_x > W - self._s(80) and x != line_start:
                    x = line_start
                    y += row_h
                draw.rounded_rectangle(
                    (x - pad_x, y - pad_y, x + w + pad_x, y + self._s(62) + pad_y),
                    radius=self._s(12),
                    fill=PILL_COLOR,
                )
                draw.text((x, y), head, font=self.font_reading, fill=READING_COLOR)
                if tail:
                    draw.text((x + w_head, y), tail, font=self.font_reading, fill=MUTED_COLOR)
                x += w + 2 * pad_x + self._s(18)
            return y + row_h

        if d["katakana_readings"]:
            y = readings_row(d["katakana_readings"], "音", y)
        if d["hiragana_readings"]:
            y = readings_row(d["hiragana_readings"], "訓", y)
        y += gap

        # --- Compounds: a few, with the studied kanji highlighted ---
        row_h = self._s(84)
        compounds = d["compounds"][:MAX_COMPOUNDS]
        box_pad = self._s(18)
        box_x1 = W - self._s(80)
        if compounds:
            draw.rectangle(
                (
                    right_x - box_pad,
                    y - box_pad // 2 - self._s(8),
                    box_x1,
                    y + len(compounds) * row_h + box_pad // 2,
                ),
                fill=BOX_FILL_COLOR,
                outline=TEXT_COLOR,
                width=max(1, self._s(2)),
            )
            y += box_pad // 2 + self._s(4)
        inner_w = box_x1 - box_pad - right_x
        for c in compounds:
            x = right_x
            # Keep the word and its reading inside the box (narrow canvases,
            # very long entries); the gloss gets whatever width is left.
            word = self._truncate_text(
                c["kanji"], self.font_compound, inner_w // 2, draw
            )
            for ch in word:
                draw.text(
                    (x, y),
                    ch,
                    font=self.font_compound,
                    fill=ACCENT_COLOR if ch == kanji else TEXT_COLOR,
                )
                x += self._text_w(draw, ch, self.font_compound)
            x += self._s(22)

            reading = self._truncate_text(
                c["reading"], self.font_compound, box_x1 - box_pad - x, draw
            )
            fits = reading == c["reading"]
            morae = split_into_morae(reading) if fits else []
            pos, mx = [], x
            for m in morae:
                mw = self._text_w(draw, m, self.font_compound)
                pos.append((mx, mw))
                mx += mw
            draw.text((x, y), reading, font=self.font_compound, fill=READING_COLOR)
            x = x + self._text_w(draw, reading, self.font_compound)

            accents = [v.strip() for v in (c.get("pitch_accent") or "").split(",")]
            accents = [v for v in accents if v.isdecimal()]
            if accents and morae:
                self._draw_pitch_line(
                    draw, pos, pitch_pattern(len(morae), int(accents[0])), y
                )
                if self.show_pitch_accent:
                    tag = "·" + ",".join(accents)
                    draw.text((x, y), tag, font=self.font_compound, fill=READING_COLOR)
                    x += self._text_w(draw, tag, self.font_compound)

            x += self._s(30)
            gloss = self._truncate_text(
                c["meaning"], self.font_compound, box_x1 - box_pad - x, draw,
                strip_parens=True,
            )
            draw.text((x, y), gloss, font=self.font_compound, fill=MUTED_COLOR)
            y += row_h
        if compounds:
            y += box_pad // 2
        y += gap

        # --- Example sentence, then the "translation" column if it adds something:
        # usually it is the same sentence split into words, some with a reading ---
        if self.show_sentence and d["sentence"]:
            s = self._truncate_text(d["sentence"], self.font_compound, right_w, draw)
            draw.text((right_x, y), s, font=self.font_compound, fill=TEXT_COLOR)
            y += self._s(66)
            # Drop dictionary ids such as で(#2028980)
            second = re.sub(r"\(#\d+\)", "", d["translation"])
            has_reading = re.search(r"\([\u3040-\u30FF]", second)
            is_english = not re.search(r"[\u3040-\u30FF\u4E00-\u9FFF]", second)
            if second and (has_reading or is_english):
                t = self._truncate_text(second, self.font_label, right_w, draw)
                draw.text((right_x, y), t, font=self.font_label, fill=MUTED_COLOR)
                y += self._s(44)

        return max(y, left_y)

    def _draw_pitch_line(self, draw, mora_positions, is_high, y):
        """Thin solid pitch contour: high morae above the text, low below."""
        ref = draw.textbbox((0, 0), "あ", font=self.font_compound)
        high_y = y + ref[1] - self._s(2)
        low_y = y + ref[3] + self._s(2)
        lw = max(1, self._s(2))
        n = len(mora_positions)
        i = 0
        while i < n:
            j = i + 1
            while j < n and is_high[j] == is_high[i]:
                j += 1
            x0 = mora_positions[i][0]
            x1 = mora_positions[j - 1][0] + mora_positions[j - 1][1]
            ly = high_y if is_high[i] else low_y
            draw.line([(x0, ly), (x1, ly)], fill=READING_COLOR, width=lw)
            if j < n:
                ny = high_y if is_high[j] else low_y
                draw.line([(x1, ly), (x1, ny)], fill=READING_COLOR, width=lw)
            i = j

    def create_kanji_image(self, kanji_data: dict, output_path: str) -> bool:
        """Create one kanji wallpaper image and save it to output_path."""
        if not kanji_data or not kanji_data.get("kanji"):
            logger.warning(f"Invalid kanji data for {output_path}")
            return False

        size = (self.image_width, self.image_height)
        # Measure on a scratch canvas, then centre the card vertically.
        height = self._render(ImageDraw.Draw(Image.new("RGB", size)), kanji_data, 0)
        top = max(self._s(40), (self.image_height - height) // 2)

        image = Image.new("RGB", size, BACKGROUND_COLOR)
        self._render(ImageDraw.Draw(image), kanji_data, top)

        # Written in a new folder first, so that stopping halfway keeps the old image.
        try:
            with tempfile.TemporaryDirectory(dir=os.path.dirname(output_path)) as folder:
                partial = os.path.join(folder, "image.png")
                image.save(partial, "PNG", compress_level=1)  # fast, slightly larger
                os.replace(partial, output_path)
            return True
        except Exception as e:
            logger.error(f"✗ Error saving {output_path}: {e}")
            return False


def parse_kanji_csv_file(file_path: str, parser=None) -> list:
    """
    Parse the CSV file containing kanji data.

    Args:
        file_path (str): Path to the CSV file
        parser: Optional KanjiImageGenerator instance

    Returns:
        list: List of parsed kanji data dictionaries
    """
    if not os.path.exists(file_path):
        logger.error(f"File not found: {file_path}")
        return []

    parsed_kanji = []
    parser = parser or KanjiImageGenerator()

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)

            for row_num, row in enumerate(reader, start=2):
                try:
                    kanji_data = parser.parse_csv_entry(row)
                    if kanji_data and kanji_data.get("kanji"):
                        parsed_kanji.append(kanji_data)
                    else:
                        logger.warning(f"Invalid kanji data at row {row_num}")
                except Exception as e:
                    logger.error(f"Error parsing row {row_num}: {e}")
                    continue

    except Exception as e:
        logger.error(f"Error reading CSV file: {e}")
        return []

    return parsed_kanji


def _native_modes():
    """Resolution of each connected display, read from the kernel."""
    modes = []
    for status in glob.glob("/sys/class/drm/*/status"):
        try:
            with open(status) as f:
                connected = f.read().strip() == "connected"
            with open(os.path.join(os.path.dirname(status), "modes")) as f:
                mode = re.match(r"(\d+)x(\d+)", f.readline())  # the native one is first
        except OSError:
            continue
        if connected and mode:
            modes.append(mode.groups())
    return modes


def detect_screen_size():
    """Return (width, height) of the screen, or None if it cannot be found out."""
    # Under Wayland, tkinter and xrandr only see Xwayland, which reports a scaled
    # size (3072x1728 for a 1920x1080 screen at 125%), so ask the display first.
    modes = _native_modes() if os.environ.get("WAYLAND_DISPLAY") else []
    if not modes:
        try:
            import tkinter as tk  # optional: Ubuntu's python3 needs python3-tk for it

            root = tk.Tk()
            root.withdraw()
            width = root.winfo_screenwidth()
            height = root.winfo_screenheight()
            root.destroy()
            return int(width), int(height)
        except Exception:
            pass

        try:
            out = subprocess.run(
                ["xrandr", "--current"], capture_output=True, text=True, timeout=5
            ).stdout
            # The mode in use is marked with a star: "   3072x1728     59.94*+"
            modes = re.findall(r"^\s+(\d+)x(\d+)\s.*\*", out, re.MULTILINE)
        except (OSError, subprocess.SubprocessError):
            pass
    sizes = [(int(w), int(h)) for w, h in modes or _native_modes()]
    return max(sizes, key=lambda size: size[0] * size[1], default=None)


# Each worker process builds its own generator once (fonts cannot be shared).
_worker_generator = None


def _init_worker(options):
    global _worker_generator
    logger.setLevel(logging.WARNING)  # the main process already reports the font
    _worker_generator = KanjiImageGenerator(**options)


def _create_image(task):
    return _worker_generator.create_kanji_image(*task)


def main():
    """Generate kanji images from one or more CSV files; return the exit status."""
    parser = argparse.ArgumentParser(
        description="Generate JLPT kanji wallpaper images from CSV files."
    )
    parser.add_argument(
        "csv",
        nargs="?",
        help="Optional input CSV file. If omitted, processes vendor/kanji-data/kanji/kanji_n1.csv..kanji_n5.csv",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=BASE_IMAGE_WIDTH,
        help="Output image width in pixels (default: 1920)",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=BASE_IMAGE_HEIGHT,
        help="Output image height in pixels (default: 1080)",
    )
    parser.add_argument(
        "--screen",
        action="store_true",
        help="Auto-detect screen resolution (requires a GUI session).",
    )
    parser.add_argument(
        "--pitch-accent",
        action="store_true",
        default=False,
        help="Also print the pitch-accent number (·N) after compound readings. The pitch contour line is always drawn.",
    )

    parser.add_argument(
        "--sentence",
        action="store_true",
        help="Also show the example sentence (hidden by default).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        help="Number of images to draw at the same time (default: all CPU cores)",
    )

    args = parser.parse_args()

    if args.width <= 0 or args.height <= 0:
        parser.error("--width and --height must be positive integers")
    if args.jobs <= 0:
        parser.error("--jobs must be a positive integer")

    if args.csv:
        input_files = [args.csv]
        in_vendor = os.path.join(KANJI_DIR, args.csv)
        if not os.path.exists(args.csv) and os.path.exists(in_vendor):
            input_files = [in_vendor]  # e.g. just "kanji_n2.csv"
    else:
        input_files = [
            os.path.join(KANJI_DIR, f"kanji_n{level}.csv") for level in range(1, 6)
        ]

    if args.screen:
        detected = detect_screen_size()
        if detected:
            args.width, args.height = detected
            logger.info(f"Using detected screen size: {args.width}x{args.height}")
        else:
            logger.warning(
                f"Could not detect screen size; using {args.width}x{args.height}"
            )

    options = dict(
        image_width=args.width,
        image_height=args.height,
        show_pitch_accent=args.pitch_accent,
        show_sentence=args.sentence,
    )
    generator = KanjiImageGenerator(**options)

    created = 0
    problems = 0
    word_counts = None

    with ProcessPoolExecutor(
        args.jobs, initializer=_init_worker, initargs=(options,)
    ) as pool:
        for input_file in input_files:
            if not os.path.exists(input_file):
                logger.error(f"Input file not found: {input_file}")
                problems += 1
                continue

            # Validate CSV has required columns
            with open(input_file, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                required_cols = {"kanji", "meaning", "readings", "compounds"}
                if not required_cols.issubset(reader.fieldnames or []):
                    missing = required_cols - set(reader.fieldnames or [])
                    logger.error(f"Missing required columns in {input_file}: {missing}")
                    problems += 1
                    continue

            kanji_list = parse_kanji_csv_file(input_file, parser=generator)

            if not kanji_list:
                logger.error(f"No valid kanji data found in {input_file}")
                problems += 1
                continue

            # Show the most common words first (ties keep the CSV order).
            if word_counts is None:
                word_counts = count_words()
            for kanji_data in kanji_list:
                kanji_data["compounds"].sort(key=lambda c: -word_counts[c["kanji"]])

            # Determine output directory and JLPT level from filename
            # pattern: kanji_xxx.csv -> JLPT-XXX
            input_basename = os.path.splitext(os.path.basename(input_file))[0]

            if "_" in input_basename:
                after_first_underscore = input_basename.split("_", 1)[1]
                suffix = after_first_underscore.upper().replace("_", "-")
            else:
                suffix = input_basename.upper()

            output_dir = "JLPT-{}".format(suffix)
            # Never write through a symlinked output directory (it could point
            # at files elsewhere that this process is able to overwrite).
            if os.path.islink(output_dir):
                logger.error(f"Refusing to write to symlinked directory: {output_dir}")
                problems += 1
                continue
            os.makedirs(output_dir, exist_ok=True)

            tasks = []
            for i, kanji_data in enumerate(kanji_list):
                filename = "JLPT_{}_{:05d}.png".format(suffix, i + 1)
                output_path = os.path.join(output_dir, filename)
                if os.path.islink(output_path):
                    logger.error(f"Refusing to overwrite symlink: {output_path}")
                    problems += 1
                    continue
                tasks.append((kanji_data, output_path))

            done = sum(pool.map(_create_image, tasks, chunksize=8))
            created += done
            problems += len(tasks) - done
            logger.info(f"✓ {output_dir}: {done} of {len(kanji_list)} images")

    if not created:
        logger.error(
            "No images were generated. The kanji lists are in a git submodule; "
            "if they are missing, run: git submodule update --init"
        )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
