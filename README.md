# Next Train

A dependency-free web app that shows when the next train leaves the nearest
metro station in Beijing. Timetables come from the operators' official
station posters, OCR'd into structured data.

## Features

- 📍 locate the nearest station (or search by name)
- 🕐 next departure + live countdown
- ↔️ pick a direction for multi-terminus stations
- 🌗 light/dark theme, Chinese/English UI
- 📊 27 lines, 1987 timetables (weekday / weekend variants)

## Run

```bash
python3 -m http.server 8000
# open http://localhost:8000/
```

Everything is static; opening `index.html` via `file://` fails on `fetch`.
For geolocation on a phone (HTTPS is required), use
`.venv/bin/python scripts/serve_https.py 8443`.

## Layout

```
.
├── index.html / app.js / i18n.js   # front end, no build step
├── data/
│   ├── routes.json                 # line colours + station coordinates
│   └── timetable.jsonl             # the dataset (27 lines)
├── timetables/                     # poster images (gitignored, ~2 GB)
├── scripts/
│   ├── parse_ocr.py                # ★ poster image -> data/lines/*.jsonl
│   ├── ocr/                        # OCR engine (hour column + per-row Vision, templates, meta)
│   ├── download_timetables.py      # fetch posters from the three operators
│   ├── check_timetable.py          # data quality checks
│   ├── check_line_updates.py       # report differences without changing files
│   ├── merge_lines.py              # data/lines/*.jsonl -> data/timetable.jsonl
│   ├── fetch_osm_subway.py         # refresh station coordinates from OSM
│   └── serve_https.py              # local HTTPS server for phone testing
└── work/                           # parse artefacts (gitignored)
```

## Data format

One JSON object per timetable in `data/timetable.jsonl`:

```json
{"filename": "1-万寿路-1.jpg", "route": "1", "station": "万寿路",
 "destination": "环球度假区", "operating_time": "工作日",
 "schedule_times": ["05:11", "05:15", "05:19"]}
```

`operating_time` is one of `工作日` / `双休日` / `平日` / `星期五`.

## Refreshing the data

```bash
.venv/bin/python scripts/download_timetables.py --check
.venv/bin/python scripts/download_timetables.py -l 14
.venv/bin/python scripts/parse_ocr.py --lines 14,17
.venv/bin/python scripts/merge_lines.py -k -o data/timetable.jsonl
.venv/bin/python scripts/check_timetable.py -f data/timetable.jsonl
```

`--check` compares the operators' current images with the local copies and
does not write anything.  Pass `--prune` to `download_timetables.py` to remove
local images that the operators no longer publish.

Parsing runs in a process pool (`--jobs N`) because macOS Vision is not
usable from background threads.  The main parser uses Vision as a fallback
for coloured hour columns and reassembled marker-damaged rows.

Setup: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
plus `brew install tesseract` (eng + snum language data).  The parser also
uses Apple Vision through `ocrmac` as a fallback, so full OCR accuracy
currently requires macOS.

## Sources

- Beijing Subway — <https://www.bjsubway.com/> (20 lines; the downloader uses the site's JSON API)
- MTR Beijing — <https://www.mtr.bj.cn/service/line/> (4/14/16/17)
- Beijing Rail Operations — <https://www.bjmoa.cn/trainTimeList_363.html> (19, 燕房, 大兴机场)

Line colours follow the Beijing Metro colour template (DB11/T 657.2).

## Limitations

- Static timetable; holidays and temporary changes are not reflected.
- Full OCR accuracy relies on macOS Vision; on other platforms marker-heavy or
  dense posters may fall back to tesseract only.
- 燕房 / 大兴机场 posters use a square layout handled by a separate fallback parser.
