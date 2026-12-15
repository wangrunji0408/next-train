#!/usr/bin/env python3
"""Per-line timetable parsing pipeline.

The digit reader is tesseract applied to a *clean re-rendering* of each table
row (every extracted glyph drawn as black-on-white at its original position).
That is far more reliable than classifying individual glyphs, while the glyph
extraction still provides accurate segmentation, row grouping and marker colour.

Usage:
  python3 work/parse/parse_line.py build <line> [--meta meta.json]
  python3 work/parse/parse_line.py build-all [--lines 1,2,...]
  python3 work/parse/parse_line.py one <image>
"""
import sys, os, glob, json, argparse, re, threading
import numpy as np
from collections import defaultdict
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import compact
import common, checker

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.getcwd()
TT = os.path.join(ROOT, 'timetables')
OUT = os.path.join(ROOT, 'work', 'ocr')
META = os.path.join(HERE, 'meta')
OVERRIDES = os.path.join(ROOT, 'work', 'overrides.json')
_VISION_LOCK = threading.Lock()


def images_for(line):
    return sorted(glob.glob(os.path.join(TT, f'{line}-*.jpg'))) + \
           sorted(glob.glob(os.path.join(TT, f'{line}-*.png')))


def parse_station_name(path):
    base = os.path.basename(path).rsplit('.', 1)[0]
    parts = base.split('-')
    return parts[1] if len(parts) > 1 else base


# ---------------------------------------------------------------- table logic
def cluster_rows(nums, tol):
    ys = sorted(nums, key=lambda n: n['row_y'])
    rows = []
    for n in ys:
        if rows and n['row_y'] - rows[-1]['yc'] <= tol:
            rows[-1]['items'].append(n)
            rows[-1]['yc'] = float(np.mean([i['row_y'] for i in rows[-1]['items']]))
        else:
            rows.append(dict(yc=n['row_y'], items=[n]))
    return rows


def select_table_rows(rows, med_h):
    rows = [r for r in rows if len(r['items']) >= 2]
    if len(rows) < 3:
        return []
    ys = [r['yc'] for r in rows]
    gaps = [b - a for a, b in zip(ys, ys[1:]) if b - a > 0]
    if not gaps:
        return rows
    pitch = float(np.median(gaps))
    best, cur = [], [rows[0]]
    for r in rows[1:]:
        if 0.55 * pitch <= r['yc'] - cur[-1]['yc'] <= 1.7 * pitch and len(r['items']) >= 2:
            cur.append(r)
        else:
            if len(cur) > len(best):
                best = cur
            cur = [r]
    if len(cur) > len(best):
        best = cur
    return best


def split_panels(nums, img_w):
    if not nums:
        return [nums]
    bins = np.zeros(img_w // 10 + 2, int)
    for n in nums:
        bins[min(len(bins) - 1, n['x0'] // 10)] += 1
    # candidate empty bands
    cands = []
    empty_start = None
    for i, v in enumerate(bins):
        if v == 0:
            if empty_start is None:
                empty_start = i
        else:
            if empty_start is not None:
                w = i - empty_start
                if empty_start > 2 and w * 10 > max(120, 0.045 * img_w):
                    cands.append(((empty_start + w / 2) * 10, w))
                empty_start = None
    if not cands:
        return [nums]

    total = len(nums)
    y0 = min(n['y0'] for n in nums); y1 = max(n['y1'] for n in nums)
    span = max(1, y1 - y0)

    def side_y(side):
        return (min(n['y0'] for n in side), max(n['y1'] for n in side))

    def looks_like_table(side):
        if len(side) < 0.25 * total:
            return False
        sy0, sy1 = side_y(side)
        return (sy1 - sy0) >= 0.6 * span

    # prefer a wide gap near the middle whose two sides are both full tables
    valid = []
    for cut, w in cands:
        left = [n for n in nums if n['x0'] < cut]
        right = [n for n in nums if n['x0'] >= cut]
        if not (looks_like_table(left) and looks_like_table(right)):
            continue
        # a genuine two-panel poster has two tables with the SAME vertical extent
        ly0, ly1 = side_y(left); ry0, ry1 = side_y(right)
        if abs(ly0 - ry0) > 0.12 * span or abs(ly1 - ry1) > 0.12 * span:
            continue
        if not (0.30 * img_w <= cut <= 0.72 * img_w):
            continue
        valid.append((w, cut, left, right))
    if not valid:
        return [nums]
    valid.sort(reverse=True)
    return [valid[0][2], valid[0][3]]


def _vertical_strip_ranges(image, nums):
    """Detect tall bright vertical banners on dark posters.

    Line 18 puts the direction/weekday banner directly left of each table.
    Its white Chinese text is extracted as digit-like glyphs and then mixed
    into the table rows.  On dark posters, a vertical run of bright columns
    is that banner; normal white-background posters are skipped by the
    overall luminance check.
    """
    if image is None or not nums:
        return []
    ys = [n['row_y'] for n in nums]
    y0 = max(0, int(min(ys)))
    y1 = min(image.shape[0], int(max(ys)) + 1)
    if y1 <= y0:
        return []
    gray = common.lum(image)[y0:y1, :].astype(float)
    overall = float(np.median(gray))
    if overall >= 100:
        return []
    column_median = np.median(gray, axis=0)
    bright = column_median > overall + 30.0
    ranges = []
    start = None
    for x, value in enumerate(bright):
        if value and start is None:
            start = x
        if not value and start is not None:
            if x - start >= 15 and 20 < start < image.shape[1] - 20:
                ranges.append((start, x - 1))
            start = None
    if start is not None and len(bright) - start >= 15 and 20 < start < image.shape[1] - 20:
        ranges.append((start, len(bright) - 1))
    return ranges


def _first_minute_x(rows, med_h):
    """Find the left edge of the minute grid.

    Hour labels can be real table cells (sometimes extracted, sometimes
    dropped) while the minute columns are consistently two-digit numbers.
    On posters such as line 15 the hour cells sit on a grey sheet and are only
    partially picked up, so use the first high-coverage two-glyph column as the
    minute-grid start.
    """
    if not rows:
        return None
    bin_width = max(4, int(round(med_h / 2.0)))
    max_x = max((n['x0'] for row in rows for n in row['items']), default=0)
    coverage = np.zeros(max_x // bin_width + 2, dtype=int)
    for row in rows:
        seen = set()
        for n in row['items']:
            if n['n_glyphs'] != 2:
                continue
            index = int(n['x0'] // bin_width)
            if index not in seen:
                seen.add(index)
                coverage[index] += 1
    if not len(coverage):
        return None
    maximum = int(coverage.max())
    if maximum < max(3, 0.5 * len(rows)):
        return None
    candidates = np.where(coverage >= 0.8 * maximum)[0]
    if not len(candidates):
        return None
    first_bin = int(candidates[0])
    xs = [n['x0'] for row in rows for n in row['items']
          if n['n_glyphs'] == 2 and int(n['x0'] // bin_width) == first_bin]
    if not xs:
        return None
    return float(np.median(xs))


def _minute_column_candidates(rows, med_h):
    """Candidate table columns, left to right, for hour-column lookup.

    The first minute column can lose a few two-glyph items when a poster has
    many marker circles, so start from item columns (any glyph count) instead
    of only two-glyph columns.  The caller tries columns nearest to the first
    guess until one exposes a readable hour column.
    """
    if not rows:
        return []
    bin_width = max(4, int(round(med_h)))
    max_x = max((n['x0'] for row in rows for n in row['items']), default=0)
    coverage = np.zeros(max_x // bin_width + 2, dtype=int)
    for row in rows:
        seen = set()
        for n in row['items']:
            index = int(n['x0'] // bin_width)
            if index not in seen:
                seen.add(index)
                coverage[index] += 1
    if not len(coverage) or coverage.max() == 0:
        return []
    threshold = max(3, 0.5 * int(coverage.max()))
    candidates = []
    for index in np.where(coverage >= threshold)[0]:
        xs = [n['x0'] for row in rows for n in row['items']
              if int(n['x0'] // bin_width) == index]
        if xs:
            candidates.append(float(np.median(xs)))
    merged = []
    for x in sorted(candidates):
        if merged and x - merged[-1] < 0.75 * med_h:
            continue
        merged.append(x)
    return merged


# ---------------------------------------------------------------- row reading
def render_items(items, pad=4):
    x0 = min(n['x0'] for n in items) - pad; x1 = max(n['x1'] for n in items) + pad
    y0 = min(n['y0'] for n in items) - pad; y1 = max(n['y1'] for n in items) + pad
    canvas = np.full((y1 - y0, x1 - x0), 255, np.uint8)
    for n in items:
        for g in n['glyphs']:
            sub = g['mask']; yy = g['y0'] - y0; xx = g['x0'] - x0
            reg = canvas[yy:yy + sub.shape[0], xx:xx + sub.shape[1]]
            canvas[yy:yy + sub.shape[0], xx:xx + sub.shape[1]] = np.where(sub, 0, reg)
    return canvas


def upscale(canvas, items, cap=5):
    hs = [g['h'] for n in items for g in n['glyphs']]
    sc = max(2, int(round(60.0 / max(1, np.median(hs))))) if hs else 3
    sc = min(sc, cap)
    return Image.fromarray(canvas).resize((canvas.shape[1] * sc, canvas.shape[0] * sc),
                                          Image.LANCZOS)


def split_by_width(items, maxw=800):
    chunks = []
    cur = [items[0]]
    x0 = items[0]['x0']
    for n in items[1:]:
        if n['x1'] - x0 > maxw:
            chunks.append(cur); cur = [n]; x0 = n['x0']
        else:
            cur.append(n)
    chunks.append(cur)
    return chunks


def align_digits(digits, items, hour_first):
    """Align a digit string to the numbers of one row.

    Two alignments are tried - the fixed two-digit minute layout and the
    extracted glyph count - and the one yielding more valid minutes wins.
    """
    N = len(items)

    def valid(out):
        mins = out[1:] if hour_first else out
        return sum(1 for m in mins if m and m.isdigit() and 0 <= int(m) <= 59)

    cands = []
    if hour_first:
        for hl in (1, 2, 0):
            if len(digits) == 2 * (N - 1) + hl:
                out = [digits[:hl] if hl else None]
                rest = digits[hl:]
                out += [rest[2 * i:2 * i + 2] for i in range(N - 1)]
                cands.append(('fixed', out))
    elif len(digits) == 2 * N:
        cands.append(('fixed', [digits[2 * i:2 * i + 2] for i in range(N)]))
    E = sum(n['n_glyphs'] for n in items)
    if len(digits) == E and E > 0:
        out = []; k = 0
        for n in items:
            out.append(digits[k:k + n['n_glyphs']]); k += n['n_glyphs']
        cands.append(('glyphcount', out))
    if not cands:
        return None, 'fail'
    best = max(cands, key=lambda c: valid(c[1]))
    if valid(best[1]) < (N - 1 if hour_first else N) * 0.7:
        return None, 'fail'
    return best[1], best[0]


def read_rows_batch(rows, hour_flags):
    """OCR every row of one panel in a single tesseract call.

    All rows are rendered white-on-black onto one tall canvas; tesseract's TSV
    line boxes are matched back to the rows by vertical overlap.  This avoids
    one tesseract process per row, which dominates the runtime.
    """
    if not rows:
        return []
    tiles = [render_items(r, pad=8) for r in rows]
    hs = [g['h'] for r in rows for n in r for g in n['glyphs']]
    sc = min(3, max(2, int(round(60.0 / max(1, np.median(hs)))))) if hs else 2
    gap = 24
    W = max(c.shape[1] for c in tiles)
    H = sum(c.shape[0] + gap for c in tiles) + gap
    # keep the OCR canvas within a sane pixel budget (huge line-6 images)
    sc = max(1, min(sc, int(4200 / max(1, W)), int(7000 / max(1, H))))
    canvas = np.full((H, W), 255, np.uint8)
    pos = []
    y = gap
    for c in tiles:
        canvas[y:y + c.shape[0], :c.shape[1]] = c
        pos.append((y, y + c.shape[0])); y += c.shape[0] + gap
    img = Image.fromarray(canvas).resize((W * sc, H * sc), Image.LANCZOS)
    lines = common.ocr_tsv(img, psm=6)
    acc = [''] * len(rows)
    for ln in sorted(lines, key=lambda l: (l['top'], l['left'])):
        top = ln['top'] / sc; bot = (ln['top'] + ln['height']) / sc
        best = None
        for i, (a, b) in enumerate(pos):
            ov = min(bot, b) - max(top, a)
            if ov > 0 and (best is None or ov > best[0]):
                best = (ov, i)
        if best and best[0] > 0.35 * (pos[best[1]][1] - pos[best[1]][0]):
            acc[best[1]] += ''.join(ch for ch in ln['text'] if ch.isdigit())
    out = []
    for i, r in enumerate(rows):
        if not acc[i]:
            out.append((None, '', 'fail')); continue
        toks, how = align_digits(acc[i], r, hour_flags[i])
        out.append((toks, acc[i], how))
    return out


def read_hour_column(hour_items):
    """OCR the stacked hour labels as one narrow strip; returns list of texts."""
    if not hour_items:
        return [], ''
    x0 = min(n['x0'] for n in hour_items) - 6; x1 = max(n['x1'] for n in hour_items) + 6
    y0 = min(n['y0'] for n in hour_items) - 6; y1 = max(n['y1'] for n in hour_items) + 6
    canvas = np.full((y1 - y0, x1 - x0), 255, np.uint8)
    for n in hour_items:
        for g in n['glyphs']:
            sub = g['mask']; yy = g['y0'] - y0; xx = g['x0'] - x0
            reg = canvas[yy:yy + sub.shape[0], xx:xx + sub.shape[1]]
            canvas[yy:yy + sub.shape[0], xx:xx + sub.shape[1]] = np.where(sub, 0, reg)
    img = upscale(canvas, hour_items)
    txt = common.ocr_image(img, psm=6)
    toks = [t for t in re.split(r'\s+', txt) if t.isdigit()]
    return toks, txt


def read_hour_column_img(a, rows, med_h, minute_x=None):
    """Read the hour column straight from the image.

    Returns (row_hours, separate).  `row_hours` has one entry per row (the
    detected hour, or None).  `separate` is True when the hour digits sit to
    the LEFT of each row's first number (so they are not part of the row
    items) - e.g. line 11, where the hour sits on a grey cell that merges with
    the table rules.  When False the hour label is the row's leftmost number.
    """
    if a is None or not rows:
        return [], False
    gray = common.lum(a)
    m = common.ink_mask(a)
    y0 = max(0, int(min(r['yc'] for r in rows) - 1.3 * med_h))
    y1 = min(a.shape[0], int(max(r['yc'] for r in rows) + 1.3 * med_h))
    if minute_x is not None:
        xa = max(0, int(minute_x - 4.5 * med_h))
        xb = max(0, int(minute_x - 0.25 * med_h))
    else:
        lx = min(r['items'][0]['x0'] for r in rows)
        xa = max(0, int(lx - 4.0 * med_h)); xb = max(0, int(lx - 0.25 * med_h))
    if xb <= xa:
        return [], False
    ys = sorted(r['yc'] for r in rows)
    gaps = [b - a for a, b in zip(ys, ys[1:]) if b > a]
    pitch = float(np.median(gaps)) if gaps else med_h * 2.0
    row_tol = max(0.8 * med_h, 0.55 * pitch)
    sub = m[y0:y1, xa:xb]
    if sub.sum() < 0.02 * sub.size:
        return [], False
    cols = sub.sum(0); nz = np.where(cols > 0)[0]
    x0 = xa + int(nz[0]); x1 = xa + int(nz[-1]) + 1
    crop = gray[y0:y1, x0:x1].astype(np.uint8)
    t = common.otsu(crop)
    text = crop < t
    if text.mean() > 0.5:
        text = ~text
    img = Image.fromarray(np.where(text, 0, 255).astype(np.uint8))
    sc = min(3, max(2, int(round(60.0 / max(1, med_h)))))
    img = img.resize((img.size[0] * sc, img.size[1] * sc), Image.LANCZOS)
    lines = common.ocr_tsv(img, psm=6)
    buckets = [[] for _ in rows]
    for line in lines:
        digits = ''.join(ch for ch in line['text'] if ch.isdigit())
        if not digits:
            continue
        cy = (line['top'] + line['height'] / 2) / sc + y0
        distances = [abs(r['yc'] - cy) for r in rows]
        index = int(np.argmin(distances))
        if distances[index] <= row_tol:
            buckets[index].append((line['left'], digits))
    row_hours = []
    for bucket in buckets:
        if not bucket:
            row_hours.append(None)
            continue
        bucket.sort(key=lambda item: item[0])
        text = ''.join(item[1] for item in bucket)
        try:
            row_hours.append(int(text) % 24)
        except ValueError:
            row_hours.append(None)
    def sequence_score(values):
        observed = sum(value is not None for value in values)
        best_score = 0
        for start in range(24):
            hours = [(start + i) % 24 for i in range(len(rows))]
            score = sum(
                1 for value, hour in zip(values, hours)
                if value is not None and value == hour
            )
            best_score = max(best_score, score)
        good = (observed >= 0.5 * len(rows)
                and best_score >= max(3, 0.5 * observed))
        return observed, best_score, good

    # Coloured hour pills defeat the grey-level threshold in the crop above.
    # Vision (when available, on macOS) reads those cells directly from the
    # colour image.  Map its tokens back to the row y positions and use them
    # as a fallback observation for any row tesseract could not read.
    try:
        with _VISION_LOCK:
            from ocrmac import ocrmac
            crop_rgb = a[y0:y1, xa:xb]
            anns = ocrmac.OCR(Image.fromarray(crop_rgb), framework='livetext').recognize()
    except Exception:
        anns = []
    vision_buckets = [[] for _ in rows]
    for text, confidence, bbox in anns:
        digits = ''.join(ch for ch in text if ch.isdigit())
        if not digits:
            continue
        bx, by, bw, bh = bbox
        cy = y0 + (1.0 - (by + bh / 2.0)) * (y1 - y0)
        distances = [abs(r['yc'] - cy) for r in rows]
        index = int(np.argmin(distances))
        if distances[index] <= row_tol:
            vision_buckets[index].append((bx, cy, digits))
    vision_values = [None] * len(rows)
    for i, bucket in enumerate(vision_buckets):
        if not bucket:
            continue
        # Vision sometimes returns the two digits of a two-digit hour as
        # separate boxes, with the tens digit higher on the page.  Pixel y
        # increases downwards, so ascending y puts the tens digit first.
        bucket.sort(key=lambda item: (item[1], item[0]))
        text = ''.join(item[2] for item in bucket)
        try:
            vision_values[i] = int(text) % 24
        except ValueError:
            pass
    vision_first = [vision if vision is not None else tess
                    for tess, vision in zip(row_hours, vision_values)]
    tess_first = [tess if tess is not None else vision
                  for tess, vision in zip(row_hours, vision_values)]
    candidates = [
        ('tess', row_hours),
        ('tess_first', tess_first),
        ('vision_first', vision_first),
        ('vision', vision_values),
    ]
    best = None
    for order, (name, values) in enumerate(candidates):
        observed, best_score, good = sequence_score(values)
        mismatches = observed - best_score if best_score > 0 else observed
        key = (best_score, -mismatches if best_score > 0 else observed, -order)
        if best is None or key > best[0]:
            best = (key, values, good)
    return best[1], best[2]


def resolve_hours(obs, n, extra=None):
    """Recover the consecutive hour sequence from per-row observations.

    obs[i] is a guessed hour for row i (or None); `extra` is a set of hour
    values read from the hour column (possibly misaligned / missing some rows).
    Every possible start hour is tried and the consecutive sequence matching
    the evidence best wins, so a few misread labels cannot rotate the table.
    """
    extra = set(extra or [])
    best = None
    for h0 in range(24):
        hours = [(h0 + i) % 24 for i in range(n)]
        hset = set(hours)
        score = sum(1 for o, h in zip(obs, hours) if o is not None and o == h)
        score += 2 * sum(1 for v in extra if v in hset)
        anchor_ok = 0 if (obs and obs[0] is not None and obs[0] == h0) else 1
        key = (-score, anchor_ok, h0)
        if best is None or key < best[0]:
            best = (key, hours)
    return best[1] if best else list(range(n))


def _glyph_feature(glyph):
    return common.glyph_tensor(glyph['mask'], box=24).ravel()


def _build_templates(rows, batch, hour_flags):
    """Learn the digit shapes of one poster from rows tesseract read cleanly.

    The local templates are used only when a row's OCR fails or a token is
    missing, so the normal path is unchanged.
    """
    templates = {str(d): [] for d in range(10)}
    for row, (toks, text, how), hour_first in zip(rows, batch, hour_flags):
        if not toks or len(toks) != len(row['items']):
            continue
        start = 1 if hour_first else 0
        for tok, num in zip(toks[start:], row['items'][start:]):
            if not tok or not tok.isdigit() or len(tok) != 2:
                continue
            if int(tok) > 59:
                swapped = tok[::-1]
                if int(swapped) > 59:
                    continue
                tok = swapped
            if len(tok) != num['n_glyphs']:
                continue
            for ch, glyph in zip(tok, num['glyphs']):
                templates[ch].append(_glyph_feature(glyph))
    return {d: np.stack(arr) for d, arr in templates.items() if arr}


def _vision_times_with_hours(path, row_ys, hours, image_height):
    """Older macOS Vision reader, driven by the hour mapping from the main
    table parser.  Used only as a second opinion when row OCR misses a large
    share of the minute items (dense endpoint posters, mostly line 15)."""
    with _VISION_LOCK:
        return _vision_times_with_hours_locked(path, row_ys, hours, image_height)


def _vision_times_with_hours_locked(path, row_ys, hours, image_height):
    try:
        legacy_dir = os.path.join(HERE, 'legacy')
        if legacy_dir not in sys.path:
            sys.path.insert(0, legacy_dir)
        import preprocess
        import vision_ocr
        from ocrmac import ocrmac
    except Exception:
        return None
    try:
        pairs = preprocess.convert_and_binarize_image(path)
        if len(pairs) != 1:
            return None
        _gray, binary = pairs[0]
        annotations = ocrmac.OCR(binary, framework='livetext').recognize()
        vision_rows = vision_ocr.group_rows(annotations)
    except Exception:
        return None
    hour_map = {hour: 1.0 - row_y / image_height for row_y, hour in zip(row_ys, hours)}
    result = {hour: set() for hour in hours}
    for y, tokens in vision_rows:
        if not (0.10 < y < 0.85):
            continue
        nums = []
        for tok in tokens:
            if len(tok) >= 2 and vision_ocr.is_num(tok[0]):
                nums.append((tok[0], tok[2][0]))
        if not nums:
            continue
        nums.sort(key=lambda value: value[1])
        best_hour, best_distance = None, 1e9
        for hour, hour_y in hour_map.items():
            distance = abs(y - hour_y)
            if distance < best_distance:
                best_distance, best_hour = distance, hour
        if best_hour is None or best_distance > 0.025:
            continue
        merged = vision_ocr.smart_merge_minutes(nums[1:], 0.022)
        for text, _x in merged:
            try:
                minute = int(text)
            except ValueError:
                continue
            if 0 <= minute <= 59:
                result[best_hour].add(minute)
    times = []
    for hour in sorted(result):
        for minute in sorted(result[hour]):
            times.append(f'{hour:02d}:{minute:02d}')
    return times


def _vision_row_tokens(img, minute_items, leading_hour=False):
    """Read one table row directly from the original poster with macOS Vision.

    Apple Vision is much more accurate than tesseract when a row contains
    coloured station markers or when the low-resolution poster makes the
    glyphs hard to segment.  The row is cropped from the colour image and
    tried at several chunk sizes; a candidate is accepted only when it yields
    exactly two digits per minute item, every pair is a legal minute, and the
    minutes are strictly increasing.  Those checks reject most of Vision's
    occasional extra/missing-digit mistakes.
    """
    if img is None or not minute_items:
        return None, None
    try:
        from ocrmac import ocrmac
    except Exception:
        return None, None

    heights = [glyph['h'] for item in minute_items for glyph in item['glyphs']]
    digit_h = float(np.median(heights)) if heights else 0.0
    first_pad = 1 if leading_hour else 6
    max_x = img.shape[1]
    max_y = img.shape[0]

    def read_group(group, pad_left, pad_right, target_height):
        x0 = min(item['x0'] for item in group)
        x1 = max(item['x1'] for item in group)
        y0 = min(item['y0'] for item in group)
        y1 = max(item['y1'] for item in group)
        # A small vertical margin is enough; a larger one on low-resolution
        # posters starts to pull in the table rules or neighbouring digits.
        pad_y = 6
        xa = max(0, int(x0 - pad_left))
        xb = min(max_x, int(x1 + pad_right))
        ya = max(0, int(y0 - pad_y))
        yb = min(max_y, int(y1 + pad_y))
        if xb <= xa or yb <= ya:
            return ''
        crop = img[ya:yb, xa:xb]
        if crop.size == 0:
            return ''
        im = Image.fromarray(crop)
        scale = max(1, min(5, int(round(target_height / max(1.0, digit_h)))))
        if im.width * scale > 8000:
            scale = max(1, 8000 // max(1, im.width))
        if scale > 1:
            im = im.resize((im.width * scale, im.height * scale), Image.LANCZOS)
        annotations = ocrmac.OCR(im, framework='livetext').recognize()
        text = ''.join(a[0] for a in sorted(annotations, key=lambda a: a[2][0]))
        return ''.join(ch for ch in text if ch.isdigit())

    strategies = [
        (None, first_pad, 6, 50),
        (None, first_pad, 6, 40),
        (None, first_pad, 6, 60),
        (8, 0, 0, 50),
        (6, 1, 1, 50),
        (10, 0, 0, 50),
    ]
    expected = 2 * len(minute_items)
    try:
        with _VISION_LOCK:
            for chunk_size, pad_left, pad_right, target_height in strategies:
                if chunk_size is not None and len(minute_items) <= chunk_size:
                    continue
                if chunk_size is None:
                    digits = read_group(
                        minute_items, pad_left, pad_right, target_height)
                else:
                    digits = ''
                    for start in range(0, len(minute_items), chunk_size):
                        group = minute_items[start:start + chunk_size]
                        digits += read_group(
                            group, pad_left, pad_right, target_height)
                if len(digits) != expected:
                    continue
                tokens = [digits[i:i + 2] for i in range(0, expected, 2)]
                try:
                    minutes = [int(token) for token in tokens]
                except ValueError:
                    continue
                if any(minute > 59 for minute in minutes):
                    continue
                if any(minutes[i] >= minutes[i + 1]
                       for i in range(len(minutes) - 1)):
                    continue
                label = ('full' if chunk_size is None else f'chunk{chunk_size}')
                return tokens, f'{label}_pad{pad_left}_h{target_height}'
    except Exception:
        return None, None
    return None, None


def _classify_number(num, templates):
    if num['n_glyphs'] != 2 or not templates:
        return None
    digits = []
    for glyph in num['glyphs']:
        feature = _glyph_feature(glyph)
        best = None
        for digit, arr in templates.items():
            distances = np.sum((arr - feature) ** 2, axis=1)
            index = int(np.argmin(distances))
            distance = float(distances[index])
            if best is None or distance < best[0]:
                best = (distance, digit)
        if best is None:
            return None
        digits.append(best[1])
    return ''.join(digits)


def _classify_mask(mask, templates):
    if mask is None or not templates or not mask.any():
        return None
    feature = common.glyph_tensor(mask, box=24).ravel()
    best = None
    for digit, arr in templates.items():
        distances = np.sum((arr - feature) ** 2, axis=1)
        index = int(np.argmin(distances))
        candidate = (float(distances[index]), digit)
        if best is None or candidate < best:
            best = candidate
    return best[1] if best else None


def _combine_glyphs(glyphs):
    min_x = min(glyph['x0'] for glyph in glyphs)
    min_y = min(glyph['y0'] for glyph in glyphs)
    max_x = max(glyph['x0'] + glyph['w'] for glyph in glyphs)
    max_y = max(glyph['y0'] + glyph['h'] for glyph in glyphs)
    canvas = np.zeros((max_y - min_y, max_x - min_x), bool)
    for glyph in glyphs:
        x = glyph['x0'] - min_x
        y = glyph['y0'] - min_y
        canvas[y:y + glyph['h'], x:x + glyph['w']] |= glyph['mask']
    return canvas


def _classify_item(num, templates):
    """Classify one minute item, merging marker-split digit fragments.

    A coloured station marker can split a digit into two or more components.
    The row item still represents one two-digit minute, so the glyphs are
    grouped by their x positions into left/right digits and the masks are
    recombined before template matching.
    """
    if not templates:
        return None
    if num['n_glyphs'] == 2:
        return _classify_number(num, templates)
    glyphs = sorted(num.get('glyphs') or [], key=lambda glyph: glyph['x0'])
    if len(glyphs) <= 1:
        return None
    xs = [glyph['x0'] for glyph in glyphs]
    gaps = [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]
    if not gaps:
        return None
    split = max(range(len(gaps)), key=lambda i: gaps[i])
    widths = [glyph['w'] for glyph in glyphs]
    median_width = float(np.median(widths)) if widths else 0.0
    if gaps[split] <= max(2.0, 0.4 * median_width):
        return None
    left = _classify_mask(_combine_glyphs(glyphs[:split + 1]), templates)
    right = _classify_mask(_combine_glyphs(glyphs[split + 1:]), templates)
    if left is None or right is None:
        return None
    return left + right


def _text_minute_tokens(text, hour, hour_first):
    """Recover a row's minutes when the row items were under-segmented.

    Some line 18 weekend panels print a compact pattern (09 19 29 39 49 59)
    and the glyph extractor can see only part of the row.  The OCR line text
    still contains the complete sequence, so use it when it is internally
    consistent.
    """
    digits = ''.join(ch for ch in (text or '') if ch.isdigit())
    if not digits:
        return None
    candidates = []
    if hour_first:
        for prefix in (f'{hour:02d}', str(hour)):
            if digits.startswith(prefix) and len(digits) > len(prefix):
                candidates.append(digits[len(prefix):])
    candidates.append(digits)
    for candidate in candidates:
        if len(candidate) < 4 or len(candidate) % 2:
            continue
        tokens = [candidate[i:i + 2]
                  for i in range(0, len(candidate), 2)]
        try:
            minutes = [int(token) for token in tokens]
        except ValueError:
            continue
        if any(minute > 59 for minute in minutes):
            continue
        if any(minutes[i] >= minutes[i + 1]
               for i in range(len(minutes) - 1)):
            continue
        return tokens
    return None


def _hour_counts(times):
    counts = {}
    for item in times:
        counts.setdefault(int(item['hour']), set()).add(int(item['minute']))
    return {hour: len(minutes) for hour, minutes in counts.items()}


def _hour_deviation(counts, expected):
    return sum(
        abs(counts.get(hour, 0) - expected.get(hour, 0))
        for hour in set(counts) | set(expected)
    )


def build_timetable(nums, med_h, meta_for_image, overrides=None, overrides_panels=None,
                    source_path=None):
    out = []
    strip_ranges = _vertical_strip_ranges(meta_for_image.get('img'), nums)
    if strip_ranges:
        nums = [n for n in nums
                if not any(start <= n['x0'] <= end for start, end in strip_ranges)]
    panels = split_panels(nums, meta_for_image.get('img_w', 10000))
    overrides_panels = overrides_panels or {}
    for pi, panel in enumerate(panels):
        if len(panel) < 5:
            continue
        raw_rows = cluster_rows(panel, 0.6 * med_h)
        # Posters such as line 18 put the station title, legend and vertical
        # direction banner immediately left of the table.  Those glyphs are
        # picked up as extra numbers in the same rows as the timetable (or as
        # short junk rows), so trim the left margin before finding the table.
        firsts = [min(r['items'], key=lambda n: n['x0']) for r in raw_rows
                  if len(r['items']) >= 2]
        if firsts:
            xs = sorted(n['x0'] for n in firsts)
            window = 3.0 * med_h
            best_start = best_end = 0
            for i in range(len(xs)):
                j = i
                while j < len(xs) and xs[j] - xs[i] <= window:
                    j += 1
                if j - i > best_end - best_start:
                    best_start, best_end = i, j
            margin_x = float(np.median(xs[best_start:best_end]))
            for row in raw_rows:
                row['items'] = [n for n in row['items']
                                if n['x0'] >= margin_x - 2.0 * med_h]
            raw_rows = [row for row in raw_rows if len(row['items']) >= 2]
        rows = select_table_rows(raw_rows, med_h)
        if len(rows) < 3:
            continue
        rows = [dict(yc=r['yc'], items=sorted(r['items'], key=lambda n: n['x0'])) for r in rows]
        minute_x = _first_minute_x(rows, med_h)

        def first_minute_item(items):
            if minute_x is None:
                return items[0]
            cutoff = minute_x - 0.5 * med_h
            for n in items:
                if n['x0'] >= cutoff:
                    return n
            return items[0]

        lefts = [first_minute_item(r['items']) for r in rows]
        mode_x = float(np.median([n['x0'] for n in lefts]))
        # Two-digit hour labels can be right-aligned and therefore sit a
        # little right of the single-digit hour column.  Leave enough room
        # for them while still rejecting title/legend rows.
        near = [abs(n['x0'] - mode_x) <= 3.0 * med_h for n in lefts]
        if sum(near) < 0.5 * len(rows):
            near = [False] * len(rows)
        idx = [i for i, ok in enumerate(near) if ok] or list(range(len(rows)))
        a, b = idx[0], idx[-1]
        rows = rows[a:b + 1]; lefts = lefts[a:b + 1]; near = near[a:b + 1]

        minute_x = _first_minute_x(rows, med_h)
        # read the hour column straight from the image (works even when the
        # hour glyphs merge with the table or were dropped from the rows)
        row_hours, separate = read_hour_column_img(
            meta_for_image.get('img'), rows, med_h, minute_x=minute_x)
        if not separate and minute_x is not None:
            candidates = _minute_column_candidates(rows, med_h)
            if candidates:
                current_index = min(
                    range(len(candidates)),
                    key=lambda index: abs(candidates[index] - minute_x),
                )
                order = []
                for distance in range(1, 4):
                    for index in (current_index - distance, current_index + distance):
                        if 0 <= index < len(candidates):
                            order.append(candidates[index])
                for candidate in order:
                    candidate_hours, candidate_separate = read_hour_column_img(
                        meta_for_image.get('img'), rows, med_h, minute_x=candidate)
                    if candidate_separate:
                        row_hours = candidate_hours
                        separate = True
                        minute_x = candidate
                        break
        if separate:
            hour_flags = [False] * len(rows)
            if minute_x is not None:
                cutoff = minute_x - 0.5 * med_h
                kept_rows = []
                kept_hours = []
                for row, row_hour in zip(rows, row_hours):
                    items = [n for n in row['items'] if n['x0'] >= cutoff]
                    if not items:
                        continue
                    kept_rows.append(dict(yc=row['yc'], items=items))
                    kept_hours.append(row_hour)
                rows = kept_rows
                row_hours = kept_hours
                hour_flags = [False] * len(rows)
                lefts = [r['items'][0] for r in rows]
        else:
            if minute_x is not None:
                cutoff = minute_x - 0.5 * med_h
                hour_flags = [
                    bool(r['items']) and r['items'][0]['x0'] < cutoff
                    for r in rows
                ]
            else:
                hour_flags = [True] * len(rows)

        strip_set = {value for value in row_hours if value is not None}
        row_items_list = [list(r['items']) for r in rows]
        batch = read_rows_batch(row_items_list, hour_flags)
        if separate:
            obs = list(row_hours)
        else:
            obs = []
            for i, (ok, (toks, text, how)) in enumerate(zip(hour_flags, batch)):
                v = None
                if ok and toks and toks[0] and toks[0].isdigit() and int(toks[0]) <= 24:
                    v = int(toks[0])
                obs.append(v)
        hours = resolve_hours(obs, len(rows), extra=strip_set)
        templates = _build_templates(rows, batch, hour_flags)
        expected_by_hour = {}
        for items, hour_first, hour in zip(row_items_list, hour_flags, hours):
            start = 1 if hour_first else 0
            expected_by_hour[int(hour)] = (
                expected_by_hour.get(int(hour), 0) + len(items[start:])
            )
        expected_items = sum(expected_by_hour.values())

        times = []
        flags = []
        img = meta_for_image.get('img')
        for (r, lm, hour_first, row_items, (toks, text, how), v) in zip(
                rows, lefts, hour_flags, row_items_list, batch, hours):
            row_flags = []
            if toks is not None and len(toks) != len(row_items):
                row_flags.append(dict(row_y=round(r['yc']), kind='count_mismatch',
                                      got=len(toks), want=len(row_items),
                                      text=text[:100]))
            start = 1 if hour_first else 0
            minute_items = row_items[start:]
            repaired = False
            if toks is not None and len(toks) == len(row_items):
                minute_tokens = list(toks[start:])
                # Only fill individual tokens tesseract missed; valid tokens
                # remain the source of truth.
                for i, (tok, num) in enumerate(zip(minute_tokens, minute_items)):
                    if tok is not None and tok.isdigit():
                        continue
                    pred = _classify_item(num, templates)
                    if pred is not None:
                        minute_tokens[i] = pred
                        repaired = True
            else:
                minute_tokens = None
                if toks is None:
                    row_flags.append(dict(row_y=round(r['yc']),
                                          kind='ocr_fail', text=text[:100]))
                # Marker-damaged rows can contain one- and three/four-glyph
                # items.  Reconstruct as much of the row as possible; the
                # per-row Vision check below can still replace it with a
                # complete reading.
                preds = [_classify_item(num, templates) for num in minute_items]
                got = sum(pred is not None for pred in preds)
                if (len(minute_items) >= 3
                        and got >= max(3, int(round(0.6 * len(minute_items))))):
                    minute_tokens = preds
                    repaired = True
                if minute_tokens is None and toks is not None:
                    row_flags.append(dict(row_y=round(r['yc']),
                                          kind='ocr_fail', text=text[:100]))
            if repaired:
                row_flags.append(dict(row_y=round(r['yc']),
                                      kind='template_repair'))
            if minute_tokens is not None:
                missing = sum(tok is None for tok in minute_tokens)
                if missing:
                    row_flags.append(dict(
                        row_y=round(r['yc']), kind='partial_repair',
                        missing=missing, total=len(minute_items)))
            if minute_tokens is None and len(panels) > 1:
                text_tokens = _text_minute_tokens(
                    text, int(v), bool(hour_first))
                if text_tokens is not None:
                    row_times = [
                        dict(hour=int(v), minute=int(tok), terminal=None,
                             color=None)
                        for tok in text_tokens
                    ]
                    row_flags.append(dict(
                        row_y=round(r['yc']), kind='text_row',
                        recovered=len(text_tokens), items=len(minute_items)))
                    times.extend(row_times)
                    flags.extend(row_flags)
                    continue
            row_times = []
            if minute_tokens is not None:
                for tok, num in zip(minute_tokens, minute_items):
                    if tok is None or not tok.isdigit():
                        if tok is not None:
                            row_flags.append(dict(row_y=round(r['yc']),
                                                  kind='bad_minute', text=tok))
                        continue
                    mv = int(tok)
                    if mv > 59:
                        # common tesseract failure: the two digits of a minute
                        # are read in reverse order ("80" for "08").  Repair
                        # when the swapped value is a legal minute.
                        sw = tok[::-1]
                        if len(sw) == 2 and sw.isdigit() and int(sw) <= 59:
                            row_flags.append(dict(
                                row_y=round(r['yc']), kind='repaired_swap',
                                text=tok, fixed=sw))
                            tok = sw; mv = int(sw)
                        else:
                            row_flags.append(dict(
                                row_y=round(r['yc']), kind='bad_minute',
                                text=tok))
                            continue
                    row_times.append(dict(hour=int(v), minute=mv, terminal=None,
                                          color=num.get('marker')))
            row_suspect = False
            if row_times:
                minutes = [item['minute'] for item in row_times]
                row_suspect = any(minutes[i] >= minutes[i + 1]
                                  for i in range(len(minutes) - 1))
                if row_suspect:
                    row_flags.append(dict(row_y=round(r['yc']),
                                          kind='non_monotonic'))
            # Rows that needed a repair are exactly the ones Vision can help
            # most with.  Keep the tesseract result when Vision cannot produce
            # a complete, self-consistent row.
            if (img is not None and len(panels) == 1 and minute_items
                    and (row_flags or row_suspect
                         or len(row_times) < len(minute_items))):
                tokens, strategy = _vision_row_tokens(
                    img, minute_items, leading_hour=bool(hour_first))
                if tokens is not None:
                    row_times = [
                        dict(hour=int(v), minute=int(tok), terminal=None,
                             color=None)
                        for tok in tokens
                    ]
                    row_flags.append(dict(row_y=round(r['yc']),
                                          kind='vision_row',
                                          strategy=strategy))
            times.extend(row_times)
            flags.extend(row_flags)
        if source_path and len(panels) == 1 and expected_items >= 10:
            current_counts = _hour_counts(times)
            current_score = _hour_deviation(current_counts, expected_by_hour)
            if current_score > 0:
                vision = _vision_times_with_hours(
                    source_path, [row['yc'] for row in rows], hours,
                    meta_for_image['img'].shape[0])
                if vision:
                    vision_by_hour = {}
                    for text in vision:
                        vision_by_hour.setdefault(int(text[:2]), set()).add(int(text[3:5]))
                    vision_counts = {hour: len(minutes)
                                     for hour, minutes in vision_by_hour.items()}
                    current_by_hour = {}
                    for item in times:
                        current_by_hour.setdefault(int(item['hour']), set()).add(
                            int(item['minute']))
                    vision_plus = {hour: set(minutes)
                                   for hour, minutes in vision_by_hour.items()}
                    current_plus = {hour: set(minutes)
                                    for hour, minutes in current_by_hour.items()}
                    # Fill only hours a candidate missed entirely; the
                    # per-hour score then decides whether that helps.
                    for hour, minutes in current_by_hour.items():
                        if hour not in vision_plus:
                            vision_plus[hour] = set(minutes)
                    for hour, minutes in vision_by_hour.items():
                        if hour not in current_plus:
                            current_plus[hour] = set(minutes)
                    candidates = [
                        ('current', current_by_hour),
                        ('current_plus', current_plus),
                        ('vision', vision_by_hour),
                        ('vision_plus', vision_plus),
                    ]
                    best_name, best_by_hour, best_key = None, None, None
                    scores = {}
                    for order, (name, by_hour) in enumerate(candidates):
                        counts = {hour: len(minutes)
                                  for hour, minutes in by_hour.items()}
                        score = _hour_deviation(counts, expected_by_hour)
                        scores[name] = score
                        key = (score, order)
                        if best_key is None or key < best_key:
                            best_key = key
                            best_name = name
                            best_by_hour = by_hour
                    if best_name != 'current':
                        times = [
                            dict(hour=hour, minute=minute, terminal=None, color=None)
                            for hour in sorted(best_by_hour)
                            for minute in sorted(best_by_hour[hour])
                        ]
                        flags.append(dict(
                            kind='vision_fallback',
                            chosen=best_name,
                            current=sum(current_counts.values()),
                            vision=sum(vision_counts.values()),
                            expected=expected_items,
                            scores=scores,
                        ))
        ov = overrides_panels.get(pi, overrides)
        if ov:
            times = apply_overrides(times, ov)
        times.sort(key=lambda t: (t['hour'], t['minute']))
        out.append(dict(times=times, flags=flags, n_rows=len(rows), panel=pi,
                        expected_items=expected_items,
                        expected_by_hour=dict(expected_by_hour),
                        row_ys=[round(r['yc'], 1) for r in rows],
                        hours=list(hours)))
    return out


def apply_overrides(times, ov):
    """Apply manual corrections.

    ov is a list of:
      {"row_set": {"hour": H, "minutes": [...]}}  replace all minutes in hour H
      {"del": [h, m]}                              delete one departure
      {"add": [h, m]}                              add one departure
      [h, old_m, new_m]                            rename one departure
    """
    for o in ov:
        if isinstance(o, dict) and 'row_set' in o:
            H = o['row_set']['hour']
            mins = [int(m) for m in o['row_set']['minutes']]
            times = [t for t in times if t['hour'] != H]
            times += [dict(hour=H, minute=m, terminal=None, color=None) for m in mins]
        elif isinstance(o, dict) and 'set_times' in o:
            times = [dict(hour=int(h) % 24, minute=int(m), terminal=None, color=None)
                     for h, m in o['set_times']]
        elif isinstance(o, dict) and 'del' in o:
            h, m = o['del']; times = [t for t in times if not (t['hour'] == h and t['minute'] == m)]
        elif isinstance(o, dict) and 'add' in o:
            h, m = o['add']; times.append(dict(hour=h, minute=m, terminal=None, color=None))
        elif isinstance(o, (list, tuple)) and len(o) == 3:
            h, m, nm = o
            for t in times:
                if t['hour'] == h and t['minute'] == m:
                    t['minute'] = nm
    return times


# ---------------------------------------------------------------- build stage
def build_one(path, meta_map, overrides_all, orig=None):
    base = os.path.basename(orig or path).rsplit('.', 1)[0]
    suffix = base.split('-')[-1]
    rel = os.path.relpath(orig or path, ROOT)
    m = dict(meta_map.get(suffix, {}) or {})
    # per-image overrides win (meta["_images"][<image base>])
    m.update((meta_map.get('_images', {}) or {}).get(base, {}) or {})
    # per-panel metadata (two timetables in one image, e.g. line 18)
    panels_meta = (meta_map.get('_panels', {}) or {}).get(base, {}) or {}
    # overrides: a plain list applies to every panel; "path#i" or a
    # {"0": [...], "1": [...]} dict targets individual panels
    ov = overrides_all.get(rel)
    ov_panels = {}
    for i in range(6):
        if f'{rel}#{i}' in overrides_all:
            ov_panels[i] = overrides_all[f'{rel}#{i}']
    if isinstance(ov, dict) and not isinstance(ov, list):
        for k, v in ov.items():
            try:
                ov_panels[int(k)] = v
            except (TypeError, ValueError):
                pass
        ov = None
    nums, meta = common.extract_numbers(path)
    tts = build_timetable(nums, meta['med_h'], dict(m, **meta), overrides=ov,
                          overrides_panels=ov_panels, source_path=orig or path)
    recs = []
    for i, tt in enumerate(tts):
        pm = panels_meta.get(str(tt.get('panel', i)), {}) or {}
        issues, stats = checker.check_times(tt['times'])
        recs.append(dict(
            id=base if len(tts) == 1 else f'{base}#{i}',
            source=rel, suffix=suffix,
            line=base.split('-')[0], station=parse_station_name(path),
            direction=pm.get('direction', m.get('direction')),
            service=pm.get('service', m.get('service')),
            legend=pm.get('legend', m.get('legend')), times=tt['times'],
            _issues=issues, _stats=stats, _flags=tt['flags']))
    return recs


def build_line(line, meta_map=None, overrides_all=None):
    meta_map = dict(meta_map or {})
    overrides_all = dict(overrides_all or {})
    # per-line hand-written metadata / overrides (safe for parallel workers)
    mp = os.path.join(META, line, 'meta.json')
    if os.path.exists(mp):
        meta_map.update(json.load(open(mp)))
    op = os.path.join(OUT, line, 'overrides.json')
    if os.path.exists(op):
        overrides_all.update(json.load(open(op)))
    paths = images_for(line)
    recs, report = [], []
    for p in paths:
        try:
            rs = build_one(p, meta_map, overrides_all)
        except Exception as e:
            report.append(dict(source=os.path.relpath(p, ROOT), error=repr(e)[:300]))
            continue
        for r in rs:
            report.append(dict(source=r['source'], id=r['id'], n_times=len(r['times']),
                               stats=r.pop('_stats'), issues=r.pop('_issues'),
                               flags=r.pop('_flags')))
            recs.append(r)
    os.makedirs(OUT, exist_ok=True)
    jsonl = os.path.join(OUT, f'{line}.jsonl')
    compact.write_records(jsonl, recs)
    os.makedirs(os.path.join(OUT, line), exist_ok=True)
    json.dump(report, open(os.path.join(OUT, line, 'report.json'), 'w'),
              ensure_ascii=False, indent=1)
    bad = sum(1 for r in report if r.get('issues') or r.get('flags') or r.get('error'))
    print(f'[{line}] {len(recs)} timetables, {bad}/{len(report)} images need review -> {jsonl}')
    return recs, report


def write_line(line, recs, report):
    os.makedirs(OUT, exist_ok=True)
    jsonl = os.path.join(OUT, f'{line}.jsonl')
    compact.write_records(jsonl, recs)
    os.makedirs(os.path.join(OUT, line), exist_ok=True)
    json.dump(report, open(os.path.join(OUT, line, 'report.json'), 'w'),
              ensure_ascii=False, indent=1)
    bad = sum(1 for r in report if r.get('issues') or r.get('flags') or r.get('error'))
    print(f'[{line}] {len(recs)} timetables, {bad}/{len(report)} images need review -> {jsonl}')


def line_meta(line, meta_map):
    mm = dict(meta_map)
    mp = os.path.join(META, line, 'meta.json')
    if os.path.exists(mp):
        mm.update(json.load(open(mp)))
    return mm


def line_overrides(line, overrides_all):
    oo = dict(overrides_all)
    op = os.path.join(OUT, line, 'overrides.json')
    if os.path.exists(op):
        oo.update(json.load(open(op)))
    return oo


def build_all(lines, meta_map, overrides_all, jobs=8):
    from concurrent.futures import ThreadPoolExecutor
    tasks = []
    for line in lines:
        mm = line_meta(line, meta_map)
        oo = line_overrides(line, overrides_all)
        for p in images_for(line):
            tasks.append((line, p, mm, oo))
    results = defaultdict(lambda: ([], []))
    lock = __import__('threading').Lock()

    def work(t):
        line, p, mm, oo = t
        try:
            rs = build_one(p, mm, oo)
        except Exception as e:
            return line, [], [dict(source=os.path.relpath(p, ROOT), error=repr(e)[:300])]
        rep = []
        for r in rs:
            rep.append(dict(source=r['source'], id=r['id'], n_times=len(r['times']),
                            stats=r.pop('_stats'), issues=r.pop('_issues'), flags=r.pop('_flags')))
        return line, rs, rep

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for line, rs, rep in ex.map(work, tasks):
            results[line][0].extend(rs)
            results[line][1].extend(rep)
    for line in lines:
        write_line(line, *results[line])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('stage', choices=['build', 'build-all', 'one'])
    ap.add_argument('line', nargs='?')
    ap.add_argument('--lines', default=None)
    ap.add_argument('--meta', default=None)
    ap.add_argument('--jobs', type=int, default=8)
    a = ap.parse_args()
    meta_map = {}
    if a.meta and os.path.exists(a.meta):
        meta_map = json.load(open(a.meta))
    overrides = json.load(open(OVERRIDES)) if os.path.exists(OVERRIDES) else {}
    if a.stage == 'build':
        build_line(a.line, meta_map, overrides)
    elif a.stage == 'one':
        for r in build_one(a.line, meta_map, overrides):
            print(json.dumps(r, ensure_ascii=False)[:2000])
    else:
        lines = a.lines.split(',') if a.lines else [l for l in
                 ['1','2','3','4','5','6','7','8','9','10','11','12','13','14','15','16',
                  '17','18','19','S1','亦庄','八通','大兴机场','房山','昌平','燕房','首都机场']]
        build_all(lines, meta_map, overrides, jobs=a.jobs)


if __name__ == '__main__':
    main()
