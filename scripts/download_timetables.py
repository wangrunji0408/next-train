#!/usr/bin/env python3
"""Download Beijing subway timetable images from the operators' websites.

Sources
-------
* Beijing Subway (bjsubway.com): JSON API ``lineStations`` / ``getStationDetail``.
  Each timetable image's remote filename contains line, station, direction and
  service type; that metadata is written back to
  ``scripts/ocr/meta/<line>/meta.json`` so the OCR pipeline stays in sync.
* MTR Beijing (mtr.bj.cn): one timetable image per station/direction/service,
  in page order.
* Beijing Rail Operations (bjmoa.cn): timetable images grouped by station.

Images are stored as ``timetables/<line>-<station>-<n>.<ext>``.  With
``--prune`` local images that are no longer published are removed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
META_DIR = ROOT / "scripts" / "ocr" / "meta"
DATA_FILE = ROOT / "data" / "timetable.jsonl"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

BJSUBWAY_SITE_LINES = {
    "1号线八通线": ("1", "八通"),
    "2号线": ("2",),
    "3号线": ("3",),
    "5号线": ("5",),
    "6号线": ("6",),
    "7号线": ("7",),
    "8号线": ("8",),
    "9号线": ("9",),
    "10号线": ("10",),
    "11号线": ("11",),
    "12号线": ("12",),
    "13号线": ("13",),
    "15号线": ("15",),
    "18号线": ("18",),
    "S1线": ("S1",),
    "昌平线": ("昌平",),
    "房山线": ("房山",),
    "亦庄线": ("亦庄",),
    "首都机场线": ("首都机场",),
}
IMAGE_PREFIX_TO_ROUTE = {
    "1号线": "1",
    "八通线": "八通",
    "2号线": "2",
    "3号线": "3",
    "5号线": "5",
    "6号线": "6",
    "7号线": "7",
    "8号线": "8",
    "9号线": "9",
    "10号线": "10",
    "11号线": "11",
    "12号线": "12",
    "13号线": "13",
    "15号线": "15",
    "18号线": "18",
    "S1线": "S1",
    "昌平线": "昌平",
    "房山线": "房山",
    "亦庄线": "亦庄",
    "首都机场线": "首都机场",
}
BJSUBWAY_ROUTES = {route for routes in BJSUBWAY_SITE_LINES.values() for route in routes}
MTR_ROUTES = {"4", "14", "16", "17"}
BJMOA_LINE_IDS = {24: "燕房", 26: "大兴机场", 16: "19"}
BJMOA_ROUTES = set(BJMOA_LINE_IDS.values())
ALL_ROUTES = BJSUBWAY_ROUTES | MTR_ROUTES | BJMOA_ROUTES

SERVICE_BY_OPERATING_TIME = {
    "工作日": "weekday",
    "双休日": "weekend",
    "平日": "mon-thu_weekend",
    "星期五": "friday",
    "周五": "friday",
}

_thread_local = threading.local()


def get_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "HEAD"],
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _thread_local.session = session
    return session


def fetch_json(url: str):
    response = get_session().get(url, timeout=30)
    response.raise_for_status()
    return response.json()


def remote_md5(headers) -> str | None:
    content_md5 = headers.get("Content-MD5")
    if content_md5:
        try:
            return base64.b64decode(content_md5).hex()
        except Exception:  # noqa: BLE001
            pass
    etag = headers.get("ETag", "").strip()
    if etag.startswith("W/"):
        etag = etag[2:]
    etag = etag.strip('"')
    if re.fullmatch(r"[0-9a-fA-F]{32}", etag):
        return etag.lower()
    return None


def head_info(url: str) -> tuple[str | None, float]:
    """Return (content md5, Last-Modified timestamp) without downloading."""
    last_error = None
    for _ in range(3):
        try:
            response = get_session().head(url, timeout=30)
            response.raise_for_status()
            timestamp = 0.0
            last_modified = response.headers.get("Last-Modified")
            if last_modified:
                try:
                    timestamp = parsedate_to_datetime(last_modified).timestamp()
                except Exception:  # noqa: BLE001
                    pass
            return remote_md5(response.headers), timestamp
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(1)
    logger.warning("HEAD failed for %s: %s", url, last_error)
    return None, 0.0


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_image(url: str, path: Path) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    for attempt in range(3):
        try:
            response = get_session().get(url, stream=True, timeout=120)
            response.raise_for_status()
            with temp_path.open("wb") as fh:
                for chunk in response.iter_content(chunk_size=1 << 16):
                    if chunk:
                        fh.write(chunk)
            expected = response.headers.get("Content-Length")
            if expected and temp_path.stat().st_size != int(expected):
                raise RuntimeError(
                    f"incomplete download: {temp_path.stat().st_size}/{expected} bytes"
                )
            temp_path.replace(path)
            return True
        except Exception as exc:  # noqa: BLE001
            if temp_path.exists():
                temp_path.unlink()
            if attempt < 2:
                time.sleep(2**attempt)
            else:
                logger.error("Failed to download %s: %s", url, exc)
    return False


# ---------------------------------------------------------------------------
# BJSubway (bjsubway.com JSON API)


def clean_direction(raw: str, station_names: set[str]) -> str | None:
    """Convert "苹果园站" to "苹果园" but keep real names like "北京西站"."""
    parts = []
    for part in raw.split("、"):
        part = part.strip()
        if not part:
            return None
        if part in station_names:
            parts.append(part)
        elif part.endswith("站") and part[:-1] in station_names:
            parts.append(part[:-1])
        else:
            return None
    return "、".join(parts)


def parse_service_tail(tail: str, route: str) -> tuple[str | None, str]:
    if tail == "":
        # 18 号线 posters hold both weekday/weekend tables in one image;
        # 首都机场线 posters without a weekday marker are Mon-Thu/Weekend.
        if route == "18":
            return None, ""
        if route == "首都机场":
            return "mon-thu_weekend", ""
        return None, ""
    tail = tail.lstrip("-")
    if tail == "工作日双休日中线":
        return "weekend", "mid"
    match = re.fullmatch(r"(工作日|双休日|周五|星期五)(?:-?(\d+))?", tail)
    if not match:
        return None, tail
    return SERVICE_BY_OPERATING_TIME[match.group(1)], match.group(2) or ""


def parse_remote_image(url: str, station: str, station_names: set[str]):
    filename = url.rsplit("/", 1)[-1]
    stem = filename.rsplit(".", 1)[0]
    parts = stem.split("-")
    if len(parts) < 3:
        return None, f"unexpected filename: {filename}"
    route = IMAGE_PREFIX_TO_ROUTE.get(parts[0])
    if route is None:
        return None, f"unknown line prefix: {filename}"
    rest = "-".join(parts[2:])
    match = re.match(r"^(.*?)方向(.*)$", rest)
    if not match:
        return None, f"no direction in filename: {filename}"
    direction = clean_direction(match.group(1), station_names)
    if direction is None:
        return None, f"unknown destination {match.group(1)!r}: {filename}"
    service, variant = parse_service_tail(match.group(2), route)
    if service is None and route not in ("18",):
        return None, f"no service type in filename: {filename}"
    return {
        "route": route,
        "station": station,
        "direction": direction,
        "service": service,
        "variant": variant,
        "url": url,
        "filename": filename,
        "etag_md5": None,
        "last_modified": 0.0,
    }, None


def fetch_bjsubway_entries(routes: set[str]):
    line_data = fetch_json("https://www.bjsubway.com/api/guanwang/v2/lineStations")["data"]
    station_names = {
        station["stationName"]
        for line in line_data
        for station in line["stations"]
    }
    # "首都机场" is used as a direction on the Capital Airport Express but is
    # not itself a station name in the website's station list.
    station_names.add("首都机场")
    station_locations: dict[int, str] = {}
    for line in line_data:
        local_routes = BJSUBWAY_SITE_LINES.get(line["lineCnName"])
        if not local_routes or not (set(local_routes) & routes):
            continue
        for station in line["stations"]:
            station_locations.setdefault(station["accLocation"], station["stationName"])

    def fetch_station(location: int):
        url = (
            "https://www.bjsubway.com/api/guanwang/v2/getStationDetail"
            f"?accLocation={location}"
        )
        try:
            data = fetch_json(url)["data"]
        except Exception as exc:  # noqa: BLE001
            return [], [f"{location}: {exc}"]
        schedules = data.get("station", {}).get("trainSchedules") or []
        entries = []
        skipped = []
        for item in schedules:
            station = item.get("stationNameCn") or data["station"]["stationName"]
            entry, reason = parse_remote_image(item["imagePath"], station, station_names)
            if entry is None:
                skipped.append(reason)
                continue
            if entry["route"] in routes:
                entries.append(entry)
        return entries, skipped

    entries: dict[str, dict] = {}
    skipped: set[str] = set()
    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(fetch_station, location) for location in station_locations]
        for future in as_completed(futures):
            station_entries, station_skipped = future.result()
            skipped.update(station_skipped)
            for entry in station_entries:
                entries[entry["url"]] = entry

    for reason in sorted(skipped):
        logger.warning("Skipping bjsubway image: %s", reason)

    entry_list = list(entries.values())
    logger.info("Fetching metadata for %d bjsubway images...", len(entry_list))
    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = {executor.submit(head_info, entry["url"]): entry for entry in entry_list}
        for future in as_completed(futures):
            entry = futures[future]
            entry["etag_md5"], entry["last_modified"] = future.result()

    # Several stale posters still exist on the site under slightly different
    # filenames (e.g. line 7's pre-2026 duplicates).  Keep the newest image for
    # each (station, direction, service, variant).
    newest: dict[tuple, dict] = {}
    for entry in entry_list:
        key = (
            entry["route"],
            entry["station"],
            entry["direction"],
            entry["service"],
            entry["variant"],
        )
        old = newest.get(key)
        if old is None or entry["last_modified"] > old["last_modified"]:
            if old is not None:
                logger.info(
                    "Ignoring older duplicate %s (superseded by %s)",
                    old["filename"],
                    entry["filename"],
                )
            newest[key] = entry
        else:
            logger.info(
                "Ignoring older duplicate %s (superseded by %s)",
                entry["filename"],
                old["filename"],
            )
    return list(newest.values()), station_names


def load_current_records():
    records = defaultdict(list)
    if DATA_FILE.exists():
        with DATA_FILE.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    record = json.loads(line)
                    records[record["filename"]].append(record)
    return records


def load_meta(route: str) -> dict:
    path = META_DIR / route / "meta.json"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def effective_meta(meta: dict, base: str, suffix: str) -> dict:
    value = dict(meta.get(suffix) or {})
    value.update((meta.get("_images") or {}).get(base) or {})
    return value


def suffix_key(suffix: str):
    return (0, int(suffix)) if suffix.isdigit() else (1, suffix)


def variant_key(entry: dict):
    variant = entry["variant"]
    if variant == "":
        return (0, 0)
    if variant == "mid":
        return (1000, 0)
    if variant.isdigit():
        return (1, int(variant))
    return (2, variant)


def describe_local_files(route, output_dir, data_records, meta, station_names):
    result = []
    for path in sorted(output_dir.glob(f"{route}-*")):
        if path.suffix.lower() not in (".jpg", ".png"):
            continue
        stem = path.stem
        parts = stem.split("-")
        if len(parts) < 3:
            continue
        station = parts[1]
        suffix = parts[-1]
        meta_value = effective_meta(meta, stem, suffix)
        direction = meta_value.get("direction")
        service = meta_value.get("service")
        source = "meta"
        if route != "18":
            records = [
                record
                for record in data_records.get(path.name, [])
                if record.get("route") == route
            ]
            if records:
                directions = {
                    clean_direction(record["destination"], station_names)
                    or record["destination"]
                    for record in records
                }
                services = {
                    SERVICE_BY_OPERATING_TIME.get(record["operating_time"])
                    for record in records
                }
                if len(directions) == 1 and len(services) == 1 and None not in services:
                    direction = next(iter(directions))
                    service = next(iter(services))
                    source = "data"
        if direction:
            direction = clean_direction(direction, station_names) or direction
        result.append(
            {
                "path": path,
                "base": stem,
                "suffix": suffix,
                "station": station,
                "direction": direction,
                "service": service,
                "source": source,
            }
        )
    return result


def group_by_semantic(items, key_func):
    groups = defaultdict(list)
    for item in items:
        groups[key_func(item)].append(item)
    return groups


def directions_compatible(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    left_parts = set(left.split("、"))
    right_parts = set(right.split("、"))
    if not left_parts or not right_parts:
        return False
    return bool(left_parts & right_parts) and (
        left_parts <= right_parts or right_parts <= left_parts
    )


def map_remote_to_local(
    route: str, output_dir: Path, local_files, remote_entries, meta, station_names
):
    """Pair local files with remote entries and decide added/deleted files."""
    paired = []
    new_remote = []
    delete_local = []
    used = defaultdict(set)
    for item in local_files:
        used[item["station"]].add(item["suffix"])

    local_by_station = defaultdict(list)
    for item in local_files:
        local_by_station[item["station"]].append(item)
    remote_by_station = defaultdict(list)
    for entry in remote_entries:
        remote_by_station[entry["station"]].append(entry)

    for station in sorted(set(local_by_station) | set(remote_by_station)):
        locals_here = local_by_station.get(station, [])
        remotes_here = remote_by_station.get(station, [])

        local_groups = group_by_semantic(
            locals_here, lambda item: (item["direction"], item["service"])
        )
        remote_groups = group_by_semantic(
            remotes_here, lambda entry: (entry["direction"], entry["service"])
        )

        left_local_groups = {}
        left_remote_groups = {}
        for key in sorted(set(local_groups) | set(remote_groups), key=str):
            local_list = sorted(local_groups.get(key, []), key=lambda item: suffix_key(item["suffix"]))
            remote_list = sorted(remote_groups.get(key, []), key=variant_key)
            count = min(len(local_list), len(remote_list))
            for local, remote in zip(local_list[:count], remote_list[:count]):
                paired.append((local, remote))
            if len(local_list) > count:
                left_local_groups[key] = local_list[count:]
            if len(remote_list) > count:
                left_remote_groups[key] = remote_list[count:]

        # Destination labels occasionally change without the station or service
        # changing (e.g. 房山线 gained "、国家图书馆", 9 号线 weekend trains
        # terminate at 郭公庄).  Pair those leftovers when one direction is a
        # subset of the other.
        for service in sorted(
            {key[1] for key in left_local_groups} | {key[1] for key in left_remote_groups},
            key=str,
        ):
            local_directions = sorted(
                [key[0] for key in left_local_groups if key[1] == service], key=str
            )
            for local_direction in local_directions:
                if (local_direction, service) not in left_local_groups:
                    continue
                candidates = [
                    key[0]
                    for key in left_remote_groups
                    if key[1] == service
                    and directions_compatible(local_direction, key[0])
                ]
                if not candidates:
                    continue
                remote_direction = min(
                    candidates,
                    key=lambda value: (
                        len(set(local_direction.split("、")) ^ set(value.split("、"))),
                        value,
                    ),
                )
                local_list = sorted(
                    left_local_groups.pop((local_direction, service)),
                    key=lambda item: suffix_key(item["suffix"]),
                )
                remote_list = sorted(
                    left_remote_groups.pop((remote_direction, service)),
                    key=variant_key,
                )
                count = min(len(local_list), len(remote_list))
                for local, remote in zip(local_list[:count], remote_list[:count]):
                    paired.append((local, remote))
                if len(local_list) > count:
                    left_local_groups[(local_direction, service)] = local_list[count:]
                if len(remote_list) > count:
                    left_remote_groups[(remote_direction, service)] = remote_list[count:]

        for files in left_local_groups.values():
            delete_local.extend(files)
        for entries in left_remote_groups.values():
            new_remote.extend(entries)

    # Give brand new images a free suffix, preferring one whose line-level
    # metadata already has the right direction/service.
    new_files = []
    for entry in sorted(
        new_remote,
        key=lambda entry: (
            entry["station"],
            entry["direction"],
            entry["service"] or "",
            variant_key(entry),
            entry["filename"],
        ),
    ):
        station = entry["station"]
        used_suffixes = used[station]
        candidates = []
        for suffix, value in meta.items():
            if suffix.startswith("_") or suffix in used_suffixes:
                continue
            top_direction = value.get("direction")
            if top_direction:
                top_direction = clean_direction(top_direction, station_names) or top_direction
            if top_direction != entry["direction"]:
                continue
            if entry["service"] is not None and value.get("service") != entry["service"]:
                continue
            candidates.append(suffix)
        if candidates:
            suffix = min(candidates, key=suffix_key)
        else:
            number = 1
            while str(number) in used_suffixes:
                number += 1
            suffix = str(number)
        used_suffixes.add(suffix)
        extension = Path(entry["filename"]).suffix.lower() or ".jpg"
        path = output_dir / f"{route}-{station}-{suffix}{extension}"
        new_files.append({"path": path, "base": path.stem, "suffix": suffix, "entry": entry})

    return paired, new_files, delete_local


def update_meta_for_route(route, meta, kept, station_names):
    """Align per-image direction/service metadata with the official site."""
    changed = False
    images = meta.setdefault("_images", {})
    for base, direction, service in kept:
        existing = effective_meta(meta, base, base.rsplit("-", 1)[-1])
        old_direction = existing.get("direction")
        old_service = existing.get("service")
        if old_direction is not None:
            old_direction = clean_direction(old_direction, station_names) or old_direction
        need_direction = old_direction != direction
        need_service = service is not None and old_service != service
        if not need_direction and not need_service:
            continue
        entry = dict(images.get(base) or {})
        if need_direction:
            entry["direction"] = direction
        if need_service:
            entry["service"] = service
        images[base] = entry
        changed = True
    return changed


def sync_bjsubway(routes: set[str], output_dir: Path, check: bool, prune: bool) -> int:
    routes = routes & BJSUBWAY_ROUTES
    if not routes:
        return 0
    logger.info("Syncing Beijing Subway: %s", ",".join(sorted(routes)))
    entries, station_names = fetch_bjsubway_entries(routes)
    data_records = load_current_records()
    entries_by_route = defaultdict(list)
    for entry in entries:
        entries_by_route[entry["route"]].append(entry)

    failures = 0
    for route in sorted(routes):
        meta = load_meta(route)
        local_files = describe_local_files(
            route, output_dir, data_records, meta, station_names
        )
        paired, new_files, delete_files = map_remote_to_local(
            route,
            output_dir,
            local_files,
            entries_by_route.get(route, []),
            meta,
            station_names,
        )
        updates = []
        unchanged = 0
        for local, remote in paired:
            if remote.get("etag_md5") and md5_file(local["path"]) == remote["etag_md5"]:
                unchanged += 1
            else:
                updates.append((local, remote))

        moved_to_keep = {local["base"] for local, _ in paired}
        new_bases = {new_file["base"] for new_file in new_files}
        kept_bases = moved_to_keep | new_bases
        new_count = len(new_files)
        kept_meta = []
        for local, remote in paired:
            kept_meta.append((local["base"], remote["direction"], remote["service"]))
        for new_file in new_files:
            kept_meta.append(
                (
                    new_file["base"],
                    new_file["entry"]["direction"],
                    new_file["entry"]["service"],
                )
            )

        if check:
            print(
                f"[{route}] update={len(updates)} unchanged={unchanged} "
                f"new={new_count} "
                f"{'remove' if prune else 'unmatched'}={len(delete_files)}"
            )
            continue

        for local, remote in updates:
            if not download_image(remote["url"], local["path"]):
                failures += 1
        for new_file in new_files:
            if not download_image(new_file["entry"]["url"], new_file["path"]):
                failures += 1
        if prune:
            for local in delete_files:
                if local["path"].exists():
                    local["path"].unlink()
        meta_changed = update_meta_for_route(route, meta, kept_meta, station_names)
        if prune:
            images = meta.get("_images") or {}
            stale = [base for base in images if base not in kept_bases]
            for base in stale:
                images.pop(base, None)
            panels = meta.get("_panels") or {}
            for base in list(panels):
                if base not in kept_bases:
                    panels.pop(base, None)
                    meta_changed = True
            meta_changed = meta_changed or bool(stale)
        if meta_changed:
            meta_path = META_DIR / route / "meta.json"
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            with meta_path.open("w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False, indent=1)
                fh.write("\n")
        removed = len(delete_files) if prune else 0
        print(
            f"[{route}] update={len(updates)} unchanged={unchanged} "
            f"new={new_count} removed={removed}"
            + (" meta-updated" if meta_changed else "")
        )
    return failures


# ---------------------------------------------------------------------------
# MTR Beijing


def fetch_text(url: str) -> str:
    response = get_session().get(url, timeout=30)
    response.raise_for_status()
    return response.content.decode("utf-8", "replace")


def sync_mtr(routes: set[str], output_dir: Path, check: bool, prune: bool) -> int:
    failures = 0
    for route in sorted(routes & MTR_ROUTES):
        line_url = f"https://www.mtr.bj.cn/service/line/line-{route}.html"
        soup = BeautifulSoup(fetch_text(line_url), "html.parser")
        stations = []
        seen = set()
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if "/service/line/station/" not in href:
                continue
            url = urljoin("https://www.mtr.bj.cn", href)
            name = anchor.get_text(strip=True)
            if not name or url in seen:
                continue
            seen.add(url)
            stations.append((url, name))

        def station_images(item):
            url, name = item
            page = BeautifulSoup(fetch_text(url), "html.parser")
            images = []
            for image in page.find_all("img"):
                alt = image.get("alt") or ""
                src = image.get("src") or ""
                if "时刻表" not in alt:
                    continue
                if not (src.startswith("//") or src.startswith("http")):
                    continue
                images.append("https:" + src if src.startswith("//") else src)
            return name, images

        remote = []
        with ThreadPoolExecutor(max_workers=8) as executor:
            for name, images in executor.map(station_images, stations):
                for index, url in enumerate(images, 1):
                    remote.append(
                        {
                            "path": output_dir / f"{route}-{name}-{index}.jpg",
                            "url": url,
                        }
                    )

        updates = []
        unchanged = 0
        planned = set()
        for item in remote:
            planned.add(item["path"].name)
            remote_md5_value, _ = head_info(item["url"])
            if (
                item["path"].exists()
                and remote_md5_value
                and md5_file(item["path"]) == remote_md5_value
            ):
                unchanged += 1
            else:
                updates.append(item)
        local_files = {
            path.name: path
            for path in output_dir.glob(f"{route}-*")
            if path.suffix.lower() in (".jpg", ".png")
        }
        stale = [path for name, path in local_files.items() if name not in planned]
        new_count = sum(1 for item in updates if not item["path"].exists())
        if check:
            print(
                f"[{route}] update={len(updates)} unchanged={unchanged} "
                f"new={new_count} "
                f"{'remove' if prune else 'unmatched'}={len(stale)}"
            )
            continue
        for item in updates:
            if not download_image(item["url"], item["path"]):
                failures += 1
        if prune:
            for path in stale:
                path.unlink()
        print(
            f"[{route}] update={len(updates)} unchanged={unchanged} "
            f"new={new_count} "
            f"removed={len(stale) if prune else 0}"
        )
    return failures


# ---------------------------------------------------------------------------
# Beijing Rail Operations (bjmoa.cn)


def sync_bjmoa(routes: set[str], output_dir: Path, check: bool, prune: bool) -> int:
    failures = 0
    for line_id, route in sorted(BJMOA_LINE_IDS.items()):
        if route not in routes:
            continue
        url = f"https://www.bjmoa.cn/trainTimeList_363.html?sline={line_id}"
        soup = BeautifulSoup(fetch_text(url), "html.parser")
        container = soup.find("div", class_="mod-roads")
        if container is None:
            logger.warning("No timetable container for line %s", route)
            continue
        counts = defaultdict(int)
        remote = []
        for image in container.find_all("img"):
            src = image.get("data-original") or image.get("src") or ""
            if "bii.com.cn/file/" not in src or not src.lower().endswith(
                (".jpg", ".png")
            ):
                continue
            if src.startswith("//"):
                src = "https:" + src
            station = image.get("alt") or ""
            if not station:
                continue
            counts[station] += 1
            extension = Path(src).suffix.lower()
            remote.append(
                {
                    "path": output_dir / f"{route}-{station}-{counts[station]}{extension}",
                    "url": src,
                }
            )

        updates = []
        unchanged = 0
        for item in remote:
            if item["path"].exists():
                # HEAD is unreliable for bii.com.cn; fetch the image to compare.
                response = get_session().get(item["url"], timeout=120)
                response.raise_for_status()
                if hashlib.md5(response.content).hexdigest() == md5_file(item["path"]):
                    unchanged += 1
                    continue
            updates.append(item)
        planned = {item["path"].name for item in remote}
        stale = [
            path
            for path in output_dir.glob(f"{route}-*")
            if path.suffix.lower() in (".jpg", ".png") and path.name not in planned
        ]
        new_count = sum(1 for item in updates if not item["path"].exists())
        if check:
            print(
                f"[{route}] update={len(updates)} unchanged={unchanged} "
                f"new={new_count} "
                f"{'remove' if prune else 'unmatched'}={len(stale)}"
            )
            continue
        for item in updates:
            if not download_image(item["url"], item["path"]):
                failures += 1
        if prune:
            for path in stale:
                path.unlink()
        print(
            f"[{route}] update={len(updates)} unchanged={unchanged} "
            f"new={new_count} "
            f"removed={len(stale) if prune else 0}"
        )
    return failures


def parse_routes(value: str | None) -> set[str]:
    if not value:
        return set(ALL_ROUTES)
    routes = {item.strip() for item in value.split(",") if item.strip()}
    unknown = routes - ALL_ROUTES
    if unknown:
        raise SystemExit(f"未知线路: {','.join(sorted(unknown))}")
    return routes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="从各运营方官网同步北京地铁时刻表图片"
    )
    parser.add_argument(
        "-l",
        "--line",
        help="线路（如 1、14、燕房；多条用逗号分隔；默认全部）",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=str(ROOT / "timetables"),
        help="图片输出目录（默认 timetables/）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只比对并输出差异，不下载、不删除、不改元数据",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="删除官网已不存在的本地图片",
    )
    args = parser.parse_args(argv)
    routes = parse_routes(args.line)
    output_dir = Path(args.output)

    failures = 0
    failures += sync_bjsubway(routes, output_dir, args.check, args.prune)
    failures += sync_mtr(routes, output_dir, args.check, args.prune)
    failures += sync_bjmoa(routes, output_dir, args.check, args.prune)
    if failures:
        logger.error("%d image downloads failed", failures)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
