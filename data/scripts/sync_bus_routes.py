"""Refresh bus stops and published schedules against the existing simulated paths."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

import requests

from fetch_bus_data import compute_service_summary, fetch_route_data, get_route_list, merge_direction_schedules
from fetch_dsat_stops import DELAY, fetch_direction
from patch_service_hours_by_day import NO_SERVICE, period_buckets, window_for
from route_offsets import distance_m2, geometry_key, METERS_PER_DEG_LAT, METERS_PER_DEG_LNG
from validate_output import in_macau, v_bus_stops

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = ROOT / "data/bus_reference"
PUBLIC = ROOT / "public/data"
CATALOGUE_URL = "https://macaubus.app/api/v1/stops"
# A new stop must be on the existing course between its neighbours. A platform
# correction can be farther from a road centreline inside a terminus.
INSERTION_LIMIT_M = 25
PLATFORM_LIMIT_M = 45


class ReviewNeeded(ValueError):
    """The change needs route evidence that the scheduled job does not have."""


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value, compact=False):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":")) if compact else (
        json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    )
    if path.read_text(encoding="utf-8") != text:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8", newline="\n")
        temporary.replace(path)


def base(code):
    return code.split("/")[0]


def read_sources(code):
    try:
        data = fetch_route_data(code)
        if not data.get("directions"):
            raise ReviewNeeded("MO Transport route page did not yield a stop list")
        directions = []
        for direction in (0, 1):
            time.sleep(DELAY)
            stops, ok = fetch_direction(code, direction)
            if not ok:
                raise ReviewNeeded(f"DSAT direction {direction} unavailable")
            directions.append(stops)
        if not directions[0] and directions[1]:
            raise ReviewNeeded("missing outward direction")
        if directions[0] and directions[0] == directions[1]:
            directions[1] = []
        return code, {"directions": directions, "mo": data}
    except (requests.RequestException, ValueError) as exc:
        return code, {"error": str(exc)}


def catalogue_stops():
    response = requests.get(CATALOGUE_URL, params={"locale": "zh-Hant"}, timeout=20)
    response.raise_for_status()
    entries = response.json()["data"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("empty or invalid stop catalogue")
    found = {}
    ambiguous = set()
    for item in entries:
        stop_id = item["code"] + (f"/{item['laneName']}" if item.get("laneName") else "")
        coordinate = item.get("coordinate") or {}
        point = [coordinate.get("longitude"), coordinate.get("latitude")]
        if not in_macau(*point) or coordinate.get("crs") != "EPSG:4326" or not item.get("name"):
            continue
        stop = {"id": stop_id, "name": stop_id, "nameCn": item["name"], "coordinates": point, "routeIds": []}
        if stop_id in found and found[stop_id] != stop:
            ambiguous.add(stop_id)
        found[stop_id] = stop
    return {key: value for key, value in found.items() if key not in ambiguous}


def catalogue_stop_for(stop_id, existing, catalogue):
    latest = catalogue.get(stop_id)
    if latest is None:
        raise ReviewNeeded(f"no exact DSAT coordinate for {stop_id}")
    current = existing.get(stop_id)
    if current and distance_m2(current["coordinates"], latest["coordinates"]) > PLATFORM_LIMIT_M ** 2:
        raise ReviewNeeded(f"published and DSAT coordinates disagree for {stop_id}")
    return current or latest


def stop_anchors(previous, incoming):
    """Find the old calls in order, ignoring only new intermediate base codes."""
    bases = set(map(base, previous))
    kept = [index for index, stop in enumerate(incoming) if base(stop) in bases]
    if (len(kept) != len(previous) or not kept or kept[0] != 0 or kept[-1] != len(incoming) - 1
            or [base(incoming[index]) for index in kept] != list(map(base, previous))):
        raise ReviewNeeded("stop removed, reordered, duplicated or terminus changed")
    return dict(zip(kept, range(len(previous)), strict=True))


def project(point, coords, start, end):
    """Return a fractional vertex index and a point on the ordered road segment."""
    scale = METERS_PER_DEG_LNG * math.cos(math.radians(point[1]))
    best = (math.inf, None, None)
    for i in range(start, end):
        a, b = coords[i], coords[i + 1]
        dx = (b[0] - a[0]) * scale
        dy = (b[1] - a[1]) * METERS_PER_DEG_LAT
        length_squared = dx * dx + dy * dy
        if not length_squared:
            continue
        px = (point[0] - a[0]) * scale
        py = (point[1] - a[1]) * METERS_PER_DEG_LAT
        t = min(1.0, max(0.0, (px * dx + py * dy) / length_squared))
        candidate = [a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])]
        distance = distance_m2(point, candidate)
        if distance < best[0]:
            best = (distance, i + t, candidate)
    return best


def place_direction(previous, incoming, offsets, coords, existing, catalogue):
    if not previous and not incoming:
        return []
    anchors = stop_anchors(previous, incoming)
    result = []
    for index, stop in enumerate(incoming):
        match = anchors.get(index)
        if base(stop) == "M172" and (match is None or stop != previous[match]):
            raise ReviewNeeded("Amaral platform reassignment needs the terminal layout checked")
        if match is not None and (stop == previous[match] or match in (0, len(previous) - 1)):
            offset = offsets[match]
            if stop != previous[match]:
                point = catalogue_stop_for(stop, existing, catalogue)["coordinates"]
                if distance_m2(point, coords[offset]) > PLATFORM_LIMIT_M ** 2:
                    raise ReviewNeeded(f"terminus platform {stop} is off the existing path")
            result.append((offset, coords[offset]))
            continue
        # A platform stays between the preceding and following old stops. A
        # new stop is constrained to exactly the old leg where it is inserted.
        before = max(i for i in anchors if i < index)
        after = min(i for i in anchors if i > index)
        lower, upper = offsets[anchors[before]], offsets[anchors[after]]
        point = catalogue_stop_for(stop, existing, catalogue)["coordinates"]
        distance, position, coordinate = project(point, coords, lower, upper)
        limit = INSERTION_LIMIT_M if match is None else PLATFORM_LIMIT_M
        if distance > limit ** 2 or position in (lower, upper):
            raise ReviewNeeded(f"{stop} is not on the expected leg (limit {limit} m)")
        result.append((position, coordinate))
    if any(a[0] + 1e-6 >= b[0] for a, b in zip(result, result[1:])):
        raise ReviewNeeded("stop positions overlap or run out of order")
    return result


def update_geometry(route, positions, junction):
    """Insert points along existing segments and shift all vertex references."""
    coords = route["geometry"]["geometry"]["coordinates"]
    inserted = {index: point for index, point in positions if index != int(index)}
    indexed = dict(enumerate(coords)) | inserted
    keys = sorted(indexed) if inserted else range(len(coords))
    new_index = {key: i for i, key in enumerate(keys)}
    route["stopOffsets"] = [new_index[index] for index, _ in positions]
    if not inserted:
        return
    if not route.get("roadProfile") or junction is None:
        raise ReviewNeeded("missing road profile or junction data")
    coords = [indexed[key] for key in keys]
    route["geometry"]["geometry"]["coordinates"] = coords
    fingerprint = geometry_key(coords)
    profile = route["roadProfile"]
    for section in profile["sections"]:
        section["start"] = new_index[section["start"]]
        section["end"] = new_index[section["end"]]
    profile["geometryKey"] = junction["geometryKey"] = fingerprint
    terminal = route["geometry"]["properties"].get("amaralLayout")
    if terminal:
        # This separate fingerprint uses compact JSON and SHA-256, like
        # patch-amaral-terminal.mjs. Macau coordinates do not use exponents.
        values = [[int(v) if v == int(v) else v for v in point] for point in coords]
        encoded = json.dumps(values, separators=(",", ":")).encode()
        terminal["geometryKey"] = hashlib.sha256(encoded).hexdigest()[:16]


def service_fields(schedule, previous):
    if not schedule:
        raise ReviewNeeded("service hours or headways unavailable")
    for row in schedule:
        if not any(period_buckets(row["period"])):
            raise ReviewNeeded(f"unknown service day: {row['period']}")
        if not row.get("no_service") and not 0 < row["freq_min"] <= row["freq_max"] <= 120:
            raise ReviewNeeded("invalid headway")
    fields = {}
    for bucket, suffix in (("weekday", ""), ("sat", "Sat"), ("sun", "Sun")):
        window = window_for(schedule, bucket)
        if window is None:
            # A former operating window disappearing is ambiguous. Do not
            # turn an incomplete scrape into a day-of-week cancellation.
            if window_for(previous, bucket) not in (None, NO_SERVICE):
                raise ReviewNeeded(f"missing service hours for {bucket}")
            window = NO_SERVICE
        start, end = (None, None) if window == NO_SERVICE else window
        if start is not None and not 0 <= start < end <= 30:
            raise ReviewNeeded(f"invalid service hours for {bucket}")
        fields[f"serviceHoursStart{suffix}"] = start
        fields[f"serviceHoursEnd{suffix}"] = end
    if not any(row.get("freq_min", 0) for row in schedule):
        raise ReviewNeeded("missing operating frequency")
    fields["frequency"] = compute_service_summary(schedule)["avg_freq"]
    return fields


def candidate(route, reference, junction, source, existing, catalogue):
    incoming = source["directions"]
    if not incoming[0]:
        raise ReviewNeeded("DSAT returned no stops; confirm whether the service is suspended or retired")
    mo = source["mo"].get("directions", [])
    split = route["directionSplitIndex"]
    old_stops = route["stopsForward"]
    previous = [old_stops[:split], old_stops[split:]]
    stop_change = incoming != previous
    schedule = merge_direction_schedules(mo)
    schedule_change = schedule != reference["schedule"]
    if not stop_change and not schedule_change:
        return None
    if [list(map(base, direction)) for direction in incoming if direction] != [
        list(map(base, direction["stops"])) for direction in mo
    ]:
        raise ReviewNeeded("DSAT and MO Transport stop sequences disagree")
    fields = service_fields(schedule, reference["schedule"])
    pending = []
    if stop_change:
        if route["stopsBackward"]:
            raise ReviewNeeded("unexpected separate backward path")
        coords = route["geometry"]["geometry"]["coordinates"]
        offsets = route["stopOffsets"]
        incoming = [direction.copy() for direction in incoming]
        positions = []
        for old, new, indices in zip(previous, incoming, (offsets[:split], offsets[split:]), strict=True):
            if old and new:
                # An endpoint so far off the current course cannot move with
                # the rest of the route. Keep it and report that separately.
                for i in (0, -1):
                    if old[i] != new[i] and base(old[i]) == base(new[i]):
                        try:
                            point = catalogue_stop_for(new[i], existing, catalogue)["coordinates"]
                            if distance_m2(point, coords[indices[i]]) > PLATFORM_LIMIT_M ** 2:
                                raise ReviewNeeded(f"terminus platform {new[i]} is off the existing path")
                        except ReviewNeeded as reason:
                            if str(reason) not in pending:
                                pending.append(str(reason))
                            new[i] = old[i]
            positions += place_direction(old, new, indices, coords, existing, catalogue)
        stop_change = incoming != previous
        if stop_change:
            update_geometry(route, positions, junction)
            route["stopsForward"] = [*incoming[0], *incoming[1]]
            route["directionSplitIndex"] = len(incoming[0])
            reference["directions"] = [{key: direction[key] for key in (
                "direction", "direction_name", "stops", "stations", "lats", "lngs",
            )} for direction in mo]
    if schedule_change:
        route.update(fields)
        summary = compute_service_summary(schedule)
        reference.update(schedule=schedule, avg_freq=summary["avg_freq"],
                         service_start=summary["start_hour"], service_end=summary["end_hour"])
    return stop_change, schedule_change, pending


def summary(updated, review):
    lines = ["### Bus route refresh", "", f"Updated routes: {', '.join(updated) or 'none'}", ""]
    if review:
        lines += ["Routes kept for review:", "", *(
            f"- {code}: {' '.join(why.split())}" for code, why in sorted(review.items())
        )]
    report = "\n".join(lines) + "\n"
    print(report)
    if target := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(report)


def run(args):
    routes = read_json(PUBLIC / "bus-routes.json")
    published_stops = read_json(PUBLIC / "bus-stops.json")
    stops = {s["id"]: s for s in published_stops}
    references = {r["id"]: r for r in read_json(REFERENCE / "routes.json")}
    dsat = read_json(REFERENCE / "dsat_stops.json")
    junctions = read_json(PUBLIC / "bus-junctions.json")
    route_ids = {route["id"] for route in routes}

    if args.source:
        source = read_json(args.source)
    else:
        listed = {route["id"] for route in get_route_list()}
        if len(route_ids & listed) < len(route_ids) * 0.9:
            raise ValueError("MO Transport catalogue is incomplete")
        catalogue = catalogue_stops()
        with ThreadPoolExecutor(max_workers=4) as pool:
            upstream = dict(pool.map(read_sources, sorted(route_ids & listed)))
        source = {"routes": upstream, "listed": sorted(listed), "stops": catalogue}
    listed = set(source["listed"])
    missing = route_ids - listed
    review = dict.fromkeys(listed - route_ids, "new route needs a checked road path")
    review.update(dict.fromkeys(missing, "missing from MO Transport; route retirement needs confirmation"))
    upstream = source["routes"]
    failures = (route_ids - upstream.keys() - missing) | {k for k, v in upstream.items() if "error" in v}
    if len(failures) + len(missing) > len(routes) * 0.1:
        raise ValueError("too many upstream route responses missing or unavailable")
    stop_updates = False
    updated = []
    for index, old in enumerate(routes):
        code = old["id"]
        if code in review:
            continue
        feed = upstream.get(code, {"error": "missing route response"})
        if "error" in feed:
            review[code] = feed["error"]
            continue
        # A single rejected route must never leave partial changes in memory.
        route = deepcopy(old)
        reference = deepcopy(references[code])
        junction = deepcopy(junctions["routes"].get(code))
        try:
            changes = candidate(route, reference, junction, feed, stops, source["stops"])
        except (ReviewNeeded, KeyError, ValueError) as exc:
            review[code] = str(exc)
            continue
        if not changes:
            continue
        changed_stops, changed_schedule, pending = changes
        if pending:
            review[code] = "; ".join(pending)
        if not changed_stops and not changed_schedule:
            continue
        updated.append(code)
        routes[index] = route
        references[code] = reference
        if junction is not None:
            junctions["routes"][code] = junction
        if changed_stops:
            stop_updates = True
            split = route["directionSplitIndex"]
            forward, backward = route["stopsForward"][:split], route["stopsForward"][split:]
            dsat["routes"][code] = dict(forward=forward, backward=backward, forwardOk=True, backwardOk=True)
            for stop_id in forward + backward:
                if stop_id not in stops:
                    stops[stop_id] = source["stops"][stop_id]

    summary(updated, review)
    if not updated or not args.apply:
        return
    if stop_updates:
        served = {}
        for route in routes:
            for stop_id in set(route["stopsForward"] + route["stopsBackward"]):
                served.setdefault(stop_id, []).append(route["id"])
        published_stops = [dict(stops[code], routeIds=route_codes) for code, route_codes in sorted(served.items())]
        if errors := v_bus_stops(published_stops):
            raise ValueError("; ".join(errors))
        dsat["fetchedAtUtc"] = datetime.now(timezone.utc).isoformat()
        write_json(REFERENCE / "dsat_stops.json", dsat)
        write_json(PUBLIC / "bus-stops.json", published_stops)
        write_json(PUBLIC / "bus-junctions.json", junctions, compact=True)
    write_json(REFERENCE / "routes.json", list(references.values()))
    write_json(PUBLIC / "bus-routes.json", routes, compact=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the validated candidates to the data files")
    parser.add_argument("--source", type=Path, help="replay captured inputs locally")
    try:
        run(parser.parse_args())
    except (OSError, ValueError, KeyError, requests.RequestException) as error:
        print(f"Bus refresh failed: {error}", file=sys.stderr)
        sys.exit(1)
