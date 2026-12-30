"""Read the scanned six-column OGE 278-T form without general text recognition.

Every page is cut along its printed rules. Type, amount, notification and date
only have a small set of legal answers, so each answer is drawn in the form's own
typeface and compared with the cell. A value is kept only when independent
readings agree; anything else stays empty with a reason. The module never
publishes: it returns review observations bound to one PDF.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import subprocess

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

READER_VERSION = 'whitehouse-278t-scan-form/v1'
SCHEMA = 'whitehouse-278t-scan-form-review/v1'
DPI = 200
COLUMNS = ('number', 'description', 'type', 'date', 'notification', 'amount')
TYPES = ('purchase', 'sale', 'exchange')
AMOUNTS = ((1001, 15000), (15001, 50000), (50001, 100000), (100001, 250000),
           (250001, 500000), (500001, 1000000), (1000001, 5000000),
           (5000001, 25000000), (25000001, 50000000), (50000001, None))
AMOUNT_TEXT = tuple(f'${low:,} - ${high:,}' if high else 'Over $50,000,000' for low, high in AMOUNTS)
DATE_WINDOW_DAYS = 3 * 366
DAYS_FIRST_PASS = 720    # about one year of answers, each date in one or two spellings
PITCH = 40          # a flattened row is 40 px high, plus 4 px on every side
STRIPS = 6          # the wide description column is traced in six strips
NARROW = (0, 7, 8, 9, 10)
FONTS = {name: Path(__file__).resolve().parents[2] / f'data/font_references/form-278t-{name}.ttf'
         for name in 'ac'}


# --- page geometry ---------------------------------------------------------

def _runs(mask, gap):
    result, start, end = [], None, None
    for index in np.flatnonzero(mask):
        if start is None:
            start = end = index
        elif index - end <= gap:
            end = index
        else:
            result.append((start + end) / 2)
            start = end = index
    if start is not None:
        result.append((start + end) / 2)
    return result


def _straighten(gray):
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 12)
    small = cv2.resize(ink, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)

    def sharpness(angle):
        turn = cv2.getRotationMatrix2D((small.shape[1] / 2, small.shape[0] / 2), angle, 1)
        profile = cv2.warpAffine(small, turn, small.shape[::-1]).sum(1) / 255.
        return ((profile[1:] - profile[:-1]) ** 2).sum()
    angle = max(np.arange(-1.5, 1.51, .1), key=sharpness)
    turn = cv2.getRotationMatrix2D((gray.shape[1] / 2, gray.shape[0] / 2), angle, 1)
    return (cv2.warpAffine(gray, turn, gray.shape[::-1], borderValue=255),
            cv2.warpAffine(ink, turn, ink.shape[::-1]))


def _vertical_rules(ink):
    height = ink.shape[0]
    rules = cv2.morphologyEx(cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((9, 3), np.uint8)),
                             cv2.MORPH_OPEN, np.ones((height // 30, 1), np.uint8))
    body = rules[int(height * .4):int(height * .68)]
    found = _runs(cv2.dilate(body, np.ones((1, 5), np.uint8)).sum(0) / 255 > body.shape[0] * .5, 8)
    return rules, found


def _page_columns(gray):
    return _vertical_rules(_straighten(gray)[1])[1]


def _restore_columns(found, fractions):
    """Fill one or two broken rules from this file's own column proportions."""
    if 5 <= len(found) < 7:
        best = None
        for left in range(7):
            for right in range(left + 3, 7):
                width = (found[-1] - found[0]) / (fractions[right] - fractions[left])
                guess = [found[0] + (part - fractions[left]) * width for part in fractions]
                error = sum(min(abs(x - y) for y in guess) for x in found)
                if best is None or error < best[0]:
                    best = error, guess
        if best[0] < 6 * len(found):
            found = [min(found, key=lambda x: abs(x - want))
                     if min(abs(x - want) for x in found) < 12 else want for want in best[1]]
    if len(found) < 7:
        return None
    left, width = found[0], found[-1] - found[0]
    return [min(found, key=lambda x: abs((x - left) / width - part)) for part in fractions]


def _trace_rows(ink, columns):
    """Follow each printed rule across the page. Row heights are not assumed equal."""
    height = ink.shape[0]
    rules = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, 40), np.uint8))
    rules = cv2.dilate(rules, np.ones((3, 9), np.uint8))
    strips = []
    for column in range(6):
        edges = np.linspace(columns[column], columns[column + 1], (STRIPS if column == 1 else 1) + 1)
        strips += [(edges[i] + 3, edges[i + 1] - 3) for i in range(len(edges) - 1)]
    middle = np.array([(a + b) / 2 for a, b in strips])
    # A rule fills a whole narrow column; printed text never does.
    lines = [np.array(_runs((rules[:, int(a):int(b)] > 0).mean(1) > (.72 if i in NARROW else .35), 3))
             for i, (a, b) in enumerate(strips)]
    steps = np.concatenate([np.diff(found) for found in lines if len(found) > 1] or [np.array([])])
    steps = steps[(steps > height * .018) & (steps < height * .027)]
    if len(steps) < 40:
        return None
    pitch = float(np.median(steps))
    start = max((7, 8, 9), key=lambda i: (len(lines[i]) > 25, -abs(i - 8.4)))
    tracks = [{start: y} for y in lines[start]]
    for order in (range(start + 1, len(strips)), range(start - 1, -1, -1)):
        last = {id(track): track.get(start, track[min(track)]) for track in tracks}
        for strip in order:
            found = lines[strip]
            if not len(found):
                continue
            base = [last[id(track)] for track in tracks]
            moved = np.array([found[np.argmin(abs(found - y))] - y for y in base])
            near = abs(moved) < pitch * .3
            shift = np.median(moved[near]) if near.any() else 0
            used = set()
            for track, y in zip(tracks, base):
                k = int(np.argmin(abs(found - y - shift)))
                if abs(found[k] - y - shift) < pitch * .2 and k not in used:
                    track[strip] = last[id(track)] = found[k]
                    used.add(k)
                else:
                    last[id(track)] = y + shift
            for k, y in enumerate(found):
                if k not in used and all(abs(last[id(track)] - y) > pitch * .4 for track in tracks):
                    track = {strip: y}
                    tracks.append(track)
                    last[id(track)] = y
    # Description strips may refine a rule, never create one.
    tracks = [track for track in tracks if sum(i in track for i in NARROW) >= 3]
    for track in tracks:
        known = [i for i in NARROW if i in track]
        expected = np.interp(middle, middle[known], [track[i] for i in known])
        for i in range(1, 1 + STRIPS):
            if i in track and abs(track[i] - expected[i]) > pitch * .12:
                del track[i]
    if not tracks:
        return None
    count = len(strips)
    whole = [track for track in tracks if len(track) == count]
    shapes = []
    for track in tracks:
        known = sorted(track)
        if len(known) == count or not whole:
            shapes.append(np.interp(middle, middle[known], [track[i] for i in known]))
            continue
        twin = min(whole, key=lambda other: abs(np.mean([other[i] - track[i] for i in known])))
        offset = np.median([track[i] - twin[i] for i in known])
        shapes.append(np.array([track[i] if i in track else twin[i] + offset for i in range(count)], float))
    shapes.sort(key=lambda shape: shape.mean())
    rows = [shapes[0]]
    for shape in shapes[1:]:
        if (shape - rows[-1]).mean() >= pitch * .5:
            rows.append(shape)
    gaps = np.diff([row.mean() for row in rows]) / pitch
    first = 0
    for i, gap in enumerate(gaps):      # the heading row is much taller than a data row
        if gap > 2.2 and i < 14 and rows[i].mean() < height * .5:
            first = i + 1
    kept = [rows[first]]
    for row in rows[first + 1:]:
        steps = int(round((row - kept[-1]).mean() / pitch)) if (row - kept[-1]).mean() / pitch > 1.75 else 1
        if steps > 2:
            break
        if steps == 2:
            kept.append((kept[-1] + row) / 2)
        kept.append(row)
    grid = np.array(kept).T
    if grid.shape[1] > 6:               # neighbouring rules share one shape
        for _ in range(2):
            relative = grid - np.median(grid, 0)
            padded = np.pad(relative, ((0, 0), (4, 4)), 'edge')
            smooth = np.median(np.lib.stride_tricks.sliding_window_view(padded, 9, axis=1), axis=2)
            centre = np.median(grid - smooth, 0)
            grid = np.where(abs(grid - smooth - centre) > 2.5, centre + smooth, grid)
    return (grid, middle, pitch) if grid.shape[1] > 1 else None


def _erase_rules(gray, rules, columns, edges, grid, middle):
    clean, dark = gray.copy(), gray < 160
    height, width = gray.shape
    for row in range(grid.shape[1]):
        xs = np.arange(int(columns[0]), min(width, int(columns[-1]) + 1))
        for x, y in zip(xs, np.interp(xs, middle, grid[:, row])):
            top = max(0, int(round(y)) - 7)
            line = dark[top:top + 15, x]
            hits = np.flatnonzero(line[4:11])
            if not len(hits):
                continue
            up = down = hits[np.argmin(abs(hits - 3))] + 4
            while up > 0 and line[up - 1]:
                up -= 1
            while down < len(line) - 1 and line[down + 1]:
                down += 1
            if down - up + 1 <= 5:      # a longer run is a letter crossing the rule
                clean[top + max(0, up - 1):top + down + 2, x] = 255
    for column in range(7):
        for y in range(int(grid[:, 0].min()), min(height, int(grid[:, -1].max()))):
            left = max(0, int(round(np.interp(y, grid[-1], edges[:, column]))) - 4)
            hits = np.flatnonzero(dark[y, left:left + 9])
            if len(hits) and rules[y, left:left + 9].any():
                clean[y, left + (hits[0] - 1 if hits[0] > 1 else 0):left + hits[-1] + 2] = 255
    return clean


def _page_cells(task):
    gray, fractions = task
    gray, ink = _straighten(gray)
    rules, found = _vertical_rules(ink)
    columns = _restore_columns(found, fractions)
    traced = _trace_rows(ink, columns) if columns else None
    if traced is None:
        return None
    grid, middle, pitch = traced
    lines = grid.shape[1]
    edges = np.zeros((lines, 7))
    for column in range(7):
        x0, seen = max(0, int(columns[column]) - 9), []
        for line in range(lines):
            y = int(np.interp(columns[column], middle, grid[:, line]))
            votes = (rules[max(0, y - 60):y + 60, x0:int(columns[column]) + 10] > 0).sum(0)
            seen.append(x0 + np.average(np.arange(len(votes)), weights=votes)
                        if votes.max(initial=0) > 25 else np.nan)
        seen = np.array(seen)
        if np.isnan(seen).all():
            seen[:] = columns[column]
        index, good = np.arange(lines), ~np.isnan(seen)
        seen = np.interp(index, index[good], seen[good])
        edges[:, column] = np.convolve(np.pad(seen, 2, 'edge'), np.ones(5) / 5, 'valid')
    clean = _erase_rules(gray, rules, columns, edges, grid, middle)
    scale = PITCH / pitch
    widths = [int(round((fractions[i + 1] - fractions[i]) * (columns[-1] - columns[0]) * scale)) for i in range(6)]
    result = []
    for row in range(lines - 1):
        cells = {'top': round(float(grid[:, row].mean()) * 72 / DPI, 2)}
        for column, name in enumerate(COLUMNS):
            across, down = np.meshgrid(np.arange(-4, widths[column] + 4), np.arange(-4, PITCH + 4))
            left = np.interp(down / PITCH, [0, 1], edges[[row, row + 1], column])
            right = np.interp(down / PITCH, [0, 1], edges[[row, row + 1], column + 1])
            x = left + (right - left) * across / widths[column]
            bottom = np.interp(x.ravel(), middle, grid[:, row + 1]).reshape(x.shape)
            y = bottom - (PITCH - down) * pitch / PITCH     # text sits on the lower rule
            cells[name] = cv2.remap(clean, x.astype(np.float32), y.astype(np.float32),
                                    cv2.INTER_CUBIC, borderValue=255)
        result.append(cells)
    return result


# --- drawing and comparing answers ----------------------------------------

@lru_cache(None)
def _font(name, size):
    return ImageFont.truetype(str(FONTS[name]), size, layout_engine=ImageFont.Layout.BASIC)


@lru_cache(60000)
def _draw(text, size, stretch, font, gain, advances=False):
    face = _font(font, size * 4)
    image = Image.new('L', (int(face.getlength(text)) + 32, int(size * 4) + 32), 0)
    ImageDraw.Draw(image).text((16, 8), text, fill=255, font=face)
    ink = cv2.resize(np.asarray(image, np.float32) / 255, None, fx=.25 * stretch, fy=.25,
                     interpolation=cv2.INTER_AREA)
    ink = np.clip(cv2.GaussianBlur(ink, (0, 0), .7) * gain, 0, 1)
    ys, xs = np.flatnonzero(ink.max(1) > .15), np.flatnonzero(ink.max(0) > .15)
    top, left = max(0, ys[0] - 1), max(0, xs[0] - 1)
    drawn = ink[top:ys[-1] + 2, left:xs[-1] + 2]
    if not advances:
        return drawn
    return drawn, [(16 + face.getlength(text[:i])) * .25 * stretch - left for i in range(len(text) + 1)]


def _ink(cell):
    padded = np.pad(cell[6:-3], ((2, 2), (8, 8)), constant_values=255)
    return np.clip((235 - padded.astype(np.float32)) / 170, 0, 1)


def _weight(ink):
    return float((ink ** 2).sum())


def _explained(ink, text, size, stretch, font, gain):
    """Share of the cell's ink that the drawn answer accounts for."""
    drawn = _draw(text, size, stretch, font, gain)[:ink.shape[0], :ink.shape[1]]
    overlap = float(cv2.matchTemplate(ink, drawn, cv2.TM_CCORR).max())
    return (2 * overlap - _weight(drawn)) / (_weight(ink) + 1e-6)


def _fit(cells, answers, fonts='a', gains=(1.5, 1.9, 2.4, 3.), sizes=(11.5, 20.6)):
    """Find the type size, width and weight this file was printed with."""
    def quality(style):
        return float(np.median([max(_explained(cell, text, *style) for text in options)
                                for cell, options in zip(cells, answers)]))
    middle = gains[len(gains) // 2]
    size, stretch, font, _ = max(((round(float(size), 2), stretch, font, middle) for font in fonts
                                  for size in np.arange(*sizes, .5) for stretch in (.95, .98, 1.01, 1.04)),
                                 key=quality)
    return max(((round(size + ds, 2), round(stretch + dw, 3), font, gain) for ds in (-.3, -.15, 0, .15, .3)
                for dw in (-.015, 0, .015) for gain in gains), key=quality)


def _closest(ink, options, style, keep=4):
    """Best answer, its fit, and its lead over the next different answer."""
    size, stretch, font, gain = style
    ranked, seen = sorted(((_explained(ink, text, *style), text, value) for text, value in options), reverse=True), {}
    for _, text, value in ranked:
        if value not in seen and len(seen) < keep:
            seen[value] = max((_explained(ink, text, round(size * a, 2), round(stretch * b, 3), font, gain), text)
                              for a in (.97, 1, 1.03) for b in (.985, 1, 1.015))
    ranked = sorted(((fit, text, value) for value, (fit, text) in seen.items()), reverse=True)
    second = ranked[1][0] if len(ranked) > 1 else 0
    return ranked[0][2], ranked[0][0], (ranked[0][0] - second) * _weight(ink)


# --- second, independent reading ------------------------------------------

def _tesseract(image, mode, allowed=None):
    command = ['tesseract', '-', '-', '-l', 'eng', '--psm', str(mode), '--dpi', '300']
    if allowed:
        command += ['-c', 'tessedit_char_whitelist=' + allowed]
    output = subprocess.run([*command, 'tsv'], input=cv2.imencode('.png', image)[1].tobytes(),
                            capture_output=True, check=True,
                            env={**os.environ, 'OMP_THREAD_LIMIT': '1'}).stdout.decode()
    parts = (line.split('\t') for line in output.splitlines()[1:])
    return sorted((int(p[6]), int(p[7]) + int(p[9]) / 2, p[11]) for p in parts
                  if len(p) == 12 and p[11].strip() and float(p[10]) >= 0)


def _sheet_text(cells, *, step, margin, scale, mode, blur=0, allowed=None):
    width = cells[0].shape[1]
    sheet = np.full((step * len(cells) + 2 * margin, width + 60), 255, np.uint8)
    for row, cell in enumerate(cells):
        cell = cell.copy()
        cell[:6] = cell[-3:] = 255
        if allowed:
            cell[:, :5] = np.maximum(cell[:, :5], 200)
        sheet[margin + row * step:margin + row * step + cell.shape[0], 30:30 + width] = cell
    sheet = cv2.resize(sheet, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if blur:
        sheet = cv2.GaussianBlur(sheet, (0, 0), blur)
    text = defaultdict(list)
    for _, y, word in _tesseract(sheet, mode, allowed):
        row = int((y / scale - margin) // step)
        if 0 <= row < len(cells):
            text[row].append(word)
    return [' '.join(text[row]) for row in range(len(cells))]


def _page_text(rows):
    dates = _sheet_text([row['date'] for row in rows], step=60, margin=10, scale=2.5, mode=6, allowed='0123456789/')
    first = _sheet_text([row['description'] for row in rows], step=60, margin=10, scale=2.5, mode=6)
    second = []
    for start in range(0, len(rows), 17):
        second += _sheet_text([row['description'] for row in rows[start:start + 17]],
                              step=70, margin=15, scale=3.4, mode=4, blur=1.6)
    return dates, first, second


# --- dates -----------------------------------------------------------------

@lru_cache(None)
def _date_answers(latest):
    answers = {}
    for back in range(DATE_WINDOW_DAYS):
        day = latest - timedelta(back)
        answers[f'{day.month}/{day.day}/{day.year}'] = day.isoformat()
        answers[f'{day.month:02}/{day.day:02}/{day.year}'] = day.isoformat()
    return tuple(answers.items())


def _exact_date(text, answers):
    """OCR counts only when every digit is present; a slash may be read as 1 or 7."""
    text = text.replace(' ', '')
    found = {value for shown, value in answers if len(shown) == len(text) and
             all(a == b or a == '/' and b in '17' for a, b in zip(shown, text))}
    return found.pop() if len(found) == 1 else None


def _digit_size(style):
    size, stretch, font, gain = style
    return (int(round(_font(font, size * 4).getlength('0') * .25 * stretch)) + 2,
            _draw('0123456789/', *style).shape[0] + 1)


def _page_dates(task):
    cells, answers, style = task
    size, stretch, font, gain = style
    recent = answers[:DAYS_FIRST_PASS]
    years = defaultdict(list)
    for shown, value in answers:
        years[shown[:-4]].append((shown, value))
    box, result = _digit_size(style), []
    for ink in cells:
        if _weight(ink) <= 25:
            result.append(None)
            continue
        # Month and day first, then every year in the window for the best of them.
        rough = sorted(((_explained(ink, text, *style), text) for text, _ in recent), reverse=True)[:12]
        fit, text, value = max((max(_explained(ink, text, round(size * a, 2), round(stretch * b, 3), font, gain)
                                    for a in (.98, 1, 1.02) for b in (.99, 1, 1.01)), text, value)
                               for _, near in rough for text, value in years[near[:-4]])
        drawn, starts = _draw(text, *style, advances=True)
        _, _, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(ink, drawn[:ink.shape[0], :ink.shape[1]], cv2.TM_CCORR))
        digits = []
        for i, character in enumerate(text):
            if character != '/':
                digits.append(np.array([cv2.warpAffine(
                    ink, np.float32([[1, 0, x + starts[i] - 1 + dx], [0, 1, y + dy]]), box,
                    flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP).ravel()
                    for dx in (-1.4, -.7, 0, .7, 1.4) for dy in (-1, -.5, 0, .5, 1)], np.float32))
        result.append((fit, text, value, digits))
    return result


def _digit_models(readings, ocr, style):
    """Average digits, taken only from rows that drawing and OCR both proved."""
    samples = defaultdict(list)
    for reading, exact in zip(readings, ocr):
        if reading and reading[0] > .72 and reading[2] == exact:
            for character, patches in zip(reading[1].replace('/', ''), reading[3]):
                samples[character].append(patches[12])
    width, height = _digit_size(style)
    models = {}
    for character in '0123456789':
        found = np.array(samples[character])
        if len(found) >= 5:
            model = np.median(found, 0)
            for _ in range(2):
                closest = np.argsort(((found - model) ** 2).sum(1))[:max(5, int(len(found) * .8))]
                model = found[closest].mean(0)
        else:
            drawn, blank = _draw(character, *style)[:height, :width - 1], np.zeros((height, width), np.float32)
            blank[:drawn.shape[0], 1:1 + drawn.shape[1]] = drawn
            model = blank.ravel()
        models[character] = model
    return models


def _settle_date(reading, exact, models, answers):
    fit, text, drawn, digits = reading
    cost = [{c: float(((patches - model) ** 2).sum(1).min()) for c, model in models.items()} for patches in digits]
    shape = [i for i, c in enumerate(text) if c == '/']
    ranked = sorted((sum(row[c] for row, c in zip(cost, shown.replace('/', ''))), value) for shown, value in answers
                    if len(shown) == len(text) and [i for i, c in enumerate(shown) if c == '/'] == shape)
    learned = ranked[0][1]
    other = next((c for c, value in ranked if value != learned), 99.)
    lead = (other - ranked[0][0]) / (ranked[0][0] / len(cost) + .5)
    value, votes = Counter(v for v in (learned, drawn, exact) if v).most_common(1)[0]
    # The digits veto a clear mismatch, and any mismatch in the year: 5 and 6 look alike when clipped.
    contradicted = drawn == exact != learned and (lead > 1 or learned[:4] != drawn[:4])
    accepted = value if votes >= 2 and fit >= .6 and not contradicted else None
    return accepted, {'drawn': drawn, 'digits': learned, 'ocr': exact, 'fit': round(fit, 3)}


# --- names -----------------------------------------------------------------

def _tidy(text):
    return re.sub(r"^[^\w*]+|[\s|_.,'‘`\-~:;\]\[)]+$", '', text)


def _letters(text):
    return re.sub('[^A-Z0-9%]', '', text.upper())


def _similar(a, b):
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= (2 if len(a) > 6 else 1)
    a, b = sorted((a, b), key=len)
    return any(b[:i] + b[i + 1:] == a for i in range(len(b)))


def _word_alternatives(words, trusted):
    """Known words one stroke away. They are only offered to the image, never imposed."""
    by_length = defaultdict(list)
    for word, count in trusted.items():
        if count >= 3 and len(word) >= 3 and word.isascii():
            by_length[len(word)].append(word)
    result = {}
    for word in words:
        if len(word) >= 3 and trusted.get(word, 0) < 3:
            near = [other for size in (len(word) - 1, len(word), len(word) + 1)
                    for other in by_length[size] if _similar(word, other)]
            if near:
                result[word] = sorted(near, key=lambda other: (-trusted[other], other))[:8]
    return result


def _page_name_styles(agreed):
    """One report may switch typeface between pages or rows, so fit both on every page."""
    agreed = _spread(agreed, 8)
    return [_fit([ink for ink, _ in agreed], [(text,) for _, text in agreed], font, (1.9,)) for font in 'ac']


def _page_names(task):
    rows, alternatives, styles = task
    result = []
    for ink, readings in rows:
        def fit(text):
            return max(_explained(ink, text, round(size * a, 2), stretch, font, gain)
                       for size, stretch, font, gain in styles for a in (.98, 1, 1.02))
        settled = []
        if _weight(ink) > 25:
            for text in dict.fromkeys(t for t in readings if len(t) > 2 and t.isascii()):
                quality, doubt = fit(text), None
                for _ in range(3):
                    words, best, lead = text.split(' '), (quality, text), None
                    for i, word in enumerate(words):
                        for other in alternatives.get(word.upper(), ()):
                            shown = other if word.isupper() else other.title() if word.istitle() else other
                            option = ' '.join([*words[:i], shown, *words[i + 1:]])
                            value = fit(option)
                            lead = value if lead is None else max(lead, value)
                            if value > best[0] + (.0002 if best[1] == text else 0):
                                best = value, option
                    doubt = None if lead is None else quality - lead
                    if best[1] == text:
                        break
                    quality, text = best
                settled.append((quality, text, doubt))
        settled.sort(key=lambda item: (-item[0], item[1]))
        if not settled:
            result.append(None)
            continue
        other = next((settled[0][0] - item[0] for item in settled
                      if _letters(item[1]) != _letters(settled[0][1])), None)
        result.append((*settled[0], other, len(settled)))
    return result


# --- whole report ----------------------------------------------------------

def _page_choices(task):
    page, rows, amount_style, type_style = task
    result = []
    for index, row in enumerate(rows):
        amount, kind = _ink(row['amount']), _ink(row['type'])
        if _weight(amount) <= 25 or _weight(kind) <= 25:
            result.append(None)
            continue
        guess = (page - 2) * 33 + index + 1
        notice, number = _ink(row['notification']), _ink(row['number'])
        result.append({
            'amount': _closest(amount, [(text, i) for i, text in enumerate(AMOUNT_TEXT)], amount_style),
            'type': _closest(kind, [(text, text) for text in TYPES], type_style),
            'notification': _closest(notice, [(t, t.lower()) for t in ('Yes', 'No', 'yes', 'no')], amount_style)
            if _weight(notice) > 25 else None,
            'number': _closest(number, [(str(i), i) for i in range(max(1, guess - 40), guess + 41)], amount_style)
            if _weight(number) > 12 else None})
    return result


def _render_pages(pdf):
    import pypdfium2
    document = pypdfium2.PdfDocument(pdf)
    return [np.asarray(page.render(scale=DPI / 72, grayscale=True).to_pil().convert('L')) for page in document]


def _spread(items, count):
    return [items[i] for i in sorted({int(x) for x in np.linspace(0, len(items) - 1, min(count, len(items)))})]


def is_scanned(pdf: bytes) -> int:
    """Page count when most table pages are one full-page image, otherwise 0."""
    import pypdfium2
    from pypdfium2 import raw
    document = pypdfium2.PdfDocument(pdf)
    inner, images = range(1, min(len(document), 6)), 0
    for index in inner:
        width, height = document[index].get_size()
        for item in document[index].get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=2):
            left, bottom, right, top = item.get_bounds()
            if (right - left) * (top - bottom) > .8 * width * height:
                images += 1
                break
    return len(document) if images and images * 2 > len(inner) else 0


def read_scanned_form(pdf: bytes, *, latest_date: date, trusted_words: dict[str, int], workers=None) -> dict | None:
    """Read one report. None means the pages do not show this form."""
    pages = _render_pages(pdf)
    with ProcessPoolExecutor(workers or os.cpu_count()) as pool:
        found = list(pool.map(_page_columns, pages[1:]))
        shares = [[(x - xs[0]) / (xs[-1] - xs[0]) for x in xs] for xs in found if len(xs) == 7]
        if len(shares) < max(2, (len(pages) - 1) // 3):
            return None
        fractions = list(np.median(np.array(shares), 0))
        tables = {number: rows for number, rows in
                  zip(range(2, len(pages) + 1), pool.map(_page_cells, [(page, fractions) for page in pages[1:]])) if rows}
        flat = [row for rows in tables.values() for row in rows]
        usable = [row for row in flat if _weight(_ink(row['amount'])) > 25 and _weight(_ink(row['type'])) > 25]
        if len(usable) < 10:
            return None
        sample = _spread(usable, 24)
        amount_job = pool.submit(_fit, [_ink(r['amount']) for r in sample], [AMOUNT_TEXT] * len(sample))
        type_job = pool.submit(_fit, [_ink(r['type']) for r in sample], [TYPES] * len(sample))
        text = dict(zip(tables, pool.map(_page_text, tables.values())))
        answers = _date_answers(latest_date)
        exact = {n: [_exact_date(t, answers) for t in text[n][0]] for n in tables}
        # Cells that OCR read completely fix the type size; without enough of them try every date.
        dated = [(_ink(row['date']), [shown for shown, value in answers if value == day])
                 for n, rows in tables.items() for row, day in zip(rows, exact[n]) if day]
        if len(dated) < 5:
            recent = [shown for shown, _ in answers[:DAYS_FIRST_PASS]]
            dated = [(_ink(row['date']), recent) for row in _spread(usable, 4)]
        dated = [item for item in _spread(dated, 14) if _weight(item[0]) > 25]
        date_job = pool.submit(_fit, [ink for ink, _ in dated], [options for _, options in dated], 'ac', (2.4,))
        amount_style, type_style, date_style = amount_job.result(), type_job.result(), date_job.result()
        choices = dict(zip(tables, pool.map(_page_choices, [(n, rows, amount_style, type_style)
                                                            for n, rows in tables.items()])))
        readings = dict(zip(tables, pool.map(_page_dates, [([_ink(r['date']) for r in rows], answers, date_style)
                                                           for rows in tables.values()])))
        models = _digit_models([r for n in tables for r in readings[n]], [v for n in tables for v in exact[n]], date_style)
        names = {n: [(_tidy(a), _tidy(b)) for a, b in zip(text[n][1], text[n][2])] for n in tables}
        agreed = {n: [(_ink(row['description']), a) for row, (a, b) in zip(rows, names[n])
                      if len(_letters(a)) > 4 and _letters(a) == _letters(b) and a.isascii()]
                  for n, rows in tables.items()}
        everywhere = [item for page in agreed.values() for item in page]
        settled = {n: [None] * len(rows) for n, rows in tables.items()}
        name_fit = None
        if len(everywhere) >= 3:
            styles = dict(zip(tables, pool.map(_page_name_styles, [
                agreed[n] if len(agreed[n]) >= 3 else _spread(everywhere, 8) for n in tables])))
            words = {w for n in tables for pair in names[n] for t in pair for w in t.upper().split()}
            options = _word_alternatives(words, trusted_words)
            settled = dict(zip(tables, pool.map(_page_names, [
                ([(_ink(r['description']), pair) for r, pair in zip(rows, names[n])], options, styles[n])
                for n, rows in tables.items()])))
            name_fit = float(np.median([item[0] for page in settled.values() for item in page if item]))
    repeated = Counter(_letters(item[1]) for page in settled.values() for item in page if item)
    records, problems, expected = [], [], 1
    for number, rows in tables.items():
        filled = [i for i, choice in enumerate(choices[number]) if choice]
        if not filled:
            continue
        votes = Counter()
        for i in filled:
            printed = choices[number][i]['number']
            if printed and printed[1] > .6:
                votes[printed[0] - i] += min(printed[2], 8)
        first = votes.most_common(1)[0][0] if votes else None
        if first is None or first + filled[0] != expected or filled != list(range(filled[0], filled[-1] + 1)):
            problems.append({'page_number': number, 'expected_row_number': expected,
                             'printed_row_number': None if first is None else first + filled[0]})
            first = expected - filled[0]
        for i in filled:
            records.append(_record(number, first + i, rows[i], choices[number][i], readings[number][i], exact[number][i],
                                   settled[number][i], names[number][i], name_fit, repeated, models, answers))
        expected = first + filled[-1] + 1
    return {'schema_version': SCHEMA, 'reader_version': READER_VERSION, 'source_sha256': hashlib.sha256(pdf).hexdigest(),
            'page_count': len(pages), 'table_pages': len(tables), 'row_count': len(records),
            'numbering_complete': not problems, 'numbering_problems': problems,
            'latest_date': latest_date.isoformat(), 'rows': records}


def _record(page, number, cells, choice, reading, exact, name, readings, name_fit, repeated, models, answers):
    reasons = []
    amount, amount_quality, amount_lead = choice['amount']
    low, high = AMOUNTS[amount]
    if amount_quality < .6 or amount_lead < 8:
        low = high = None
        reasons.append('amount_unproven')
    elif high is None:
        reasons.append('amount_has_no_upper_limit')
    kind, kind_quality, kind_lead = choice['type']
    if kind_quality < .6 or kind_lead < 10:
        kind = None
        reasons.append('type_unproven')
    day, evidence = _settle_date(reading, exact, models, answers) if reading else (None, None)
    if day is None:
        reasons.append('date_unproven')
    notice = choice['notification']
    notice = notice[0] if notice and notice[1] > .6 and notice[2] > 5 else None
    text = None
    if name and name_fit is not None:
        quality, candidate, doubt, lead, _ = name
        if (quality >= max(.6, name_fit - .2) and (doubt is None or doubt >= .008) and len(_letters(candidate)) > 2 and
                (lead is None or lead >= .012 or repeated[_letters(candidate)] >= 4)):
            text = candidate
    if text is None:
        reasons.append('name_unproven')
    return {'page_number': page, 'row_number': number, 'geometry_top': cells['top'], 'asset_name': text,
            'transaction_type': kind, 'transaction_date': day, 'amount_low': low, 'amount_high': high,
            'late_notification': notice, 'reasons': reasons,
            'evidence': {'date': evidence, 'name_readings': list(readings),
                         'name_fit': round(name[0], 3) if name else None,
                         'amount_fit': round(amount_quality, 3), 'type_fit': round(kind_quality, 3)}}
