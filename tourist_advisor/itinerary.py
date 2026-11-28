import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import lru_cache
from itertools import permutations
from math import ceil

from opening_hours import OpeningHours

from .attractions import Place, distance_m
from .services import ServiceError, json_request


def clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def day_window(query):
    def read(pattern, default):
        match = re.search(pattern + r"\s*(\d{1,2})(?:[:.](\d{2}))?(?![\d.:]|\s*(?:км|метр|руб|музе|ноябр|декабр|январ|феврал|март|апрел|мая|июн|июл|август|сентябр|октябр))", query, re.I)
        if not match:
            return default
        hour, minute = int(match[1]), int(match[2] or 0)
        if hour > 23 or minute > 59:
            raise ValueError
        return hour * 60 + minute

    start = read(r"\bс", 600)
    end = read(r"\bдо", 1080)
    interval = re.search(r"\b(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})\b", query)
    if interval:
        start, end = day_window(f"с {interval[1]} до {interval[2]}")
    if start >= end:
        raise ValueError
    return start, end


def road_table(places, walking=False):
    points = [p for p in places if p.latitude is not None and p.longitude is not None]
    if len(points) < 2:
        return {}
    coords = ";".join(f"{p.longitude:.6f},{p.latitude:.6f}" for p in points)
    try:
        base = ("https://routing.openstreetmap.de/routed-foot/table/v1/driving/" if walking else
                "https://router.project-osrm.org/table/v1/driving/")
        data = json_request(base + coords,
                            params={"annotations": "duration,distance"}, timeout=8)
        return {(a.id, b.id): (data["durations"][i][j], data["distances"][i][j])
                for i, a in enumerate(points) for j, b in enumerate(points)}
    except (ServiceError, KeyError, IndexError, TypeError):
        return {}


@dataclass(frozen=True)
class Stop:
    place: Place
    start: int
    end: int
    travel: int
    mode: str
    hours_known: bool


def schedule(visits, weather, window, radius, *, preferred=()):
    places = [p for p, _ in visits]
    roads = road_table(places)
    paths = road_table(places, walking=True) if weather.status == "clear" and not radius else {}
    midnight = datetime.combine(weather.date, time())
    rules = {}
    for p in places:
        if p.hours:
            try:
                rules[p.id] = OpeningHours(p.hours)
            except ValueError:
                pass

    @lru_cache(None)
    def available(p, start, duration):
        begin = midnight + timedelta(minutes=start)
        rule = rules.get(p.id)
        if rule:
            change = rule.next_change(begin)
            if rule.is_closed(begin) or (change and change < begin + timedelta(minutes=duration)):
                return False
        hours = range(start // 60, (start + duration - 1) // 60 + 1)
        return p.kind == "indoor" or not any((weather.hourly or {}).get(h, {}).get("hazards") for h in hours)

    @lru_cache(None)
    def transfer(a, b, departure):
        key = a.id, b.id
        walk_seconds, walk_metres = paths.get(key, (None, None))
        if walk_seconds is not None and walk_metres is not None and walk_metres <= 1500:
            minutes = max(5, 5 * ceil(walk_seconds / 300))
            hours = range(departure // 60, (departure + minutes - 1) // 60 + 1)
            if all(not (weather.hourly or {}).get(h, {}).get("hazards") for h in hours):
                return minutes, "пешком по пешеходному маршруту OSRM"
        if key in roads:
            seconds, metres = roads[key]
            if seconds is None or metres is None or (radius and metres > radius):
                return None
            return max(10, 5 * ceil((seconds / 60 + 10) / 5)), "такси с запасом на подачу, по дорогам OSRM"
        if a.latitude is None or b.latitude is None:
            metres = a.distance_m + b.distance_m
        else:
            metres = distance_m(a, {"lat": b.latitude, "lon": b.longitude})
        if radius and metres > radius:
            return None
        return 5 * ceil((15 + metres / 150) / 5), "такси, ориентировочный запас без дорожных данных"

    best, score = [], ()
    for size in range(1, len(places) + 1):
        for order in permutations(places, size):
            if sum(p.category == "restaurant" for p in order) > 1:
                continue
            stops = []
            minute = window[0]
            lunch_penalty = 0
            for p in order:
                leg = transfer(stops[-1].place, p, minute) if stops else (0, "")
                if leg is None:
                    break
                food = p.category == "restaurant"
                visit_minutes = 120 if not stops and window[1] - window[0] >= 420 and p.kind == "indoor" else 90
                duration = min(60 if food else visit_minutes, window[1] - window[0])
                if duration < 30:
                    break
                earliest = minute + leg[0]
                if food:
                    target = min(max(780, window[0]), window[1] - duration)
                    if window[1] - window[0] >= 420 and target - 60 <= earliest <= target:
                        target = earliest
                    # Try times closest to lunch first, including earlier slots for short trips.
                    slots = sorted(range(earliest, window[1]-duration+1, 5), key=lambda t: abs(t-target))
                else:
                    slots = range(earliest, window[1]-duration+1, 5)
                start = next((t for t in slots if available(p, t, duration)), None)
                if start is None:
                    break
                if food:
                    lunch_penalty = abs(start - target)
                known = p.id in rules and rules[p.id].is_open(midnight + timedelta(minutes=start))
                stops.append(Stop(p, start, start+duration, *leg, known))
                minute = start + duration
            else:
                preference = (any(s.place.id in preferred for s in stops), any(s.place.category == "restaurant" for s in stops), len(stops),
                              sum(s.hours_known for s in stops), -lunch_penalty,
                              -sum(s.travel for s in stops), -sum(places.index(s.place) for s in stops))
                if preference > score:
                    best, score = stops, preference
    return best
