import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import lru_cache
from itertools import permutations
from math import ceil

from opening_hours import OpeningHours

from .activities import Activity
from .attractions import Place, distance_m
from .services import ServiceError, json_request


SOLAR_EVENT = {"sunrise": "рассвет", "sunset": "закат"}


def clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def day_window(query, defaults=(600, 1080)):
    def read(pattern, default):
        match = re.search(
            pattern + r"\s*(\d{1,2})(?:[:.](\d{2}))?"
            r"(?![\d:]|\.\d|\s*(?:км|метр|руб|музе|ноябр|декабр|январ|феврал|март|апрел|мая|июн|июл|август|сентябр|октябр))",
            query, re.I,
        )
        if not match:
            return default
        hour, minute = int(match[1]), int(match[2] or 0)
        if hour > 23 or minute > 59:
            raise ValueError
        return hour * 60 + minute

    start = read(r"\bс", defaults[0])
    end = read(r"\bдо", defaults[1])
    interval = re.search(r"\b(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})\b", query)
    if interval:
        start, end = day_window(f"с {interval[1]} до {interval[2]}")
    if start >= end:
        raise ValueError
    return start, end


def outdoor_slots(weather, window, limits, activity=None, duration=90):
    """Return feasible starts with durations, or the reason this activity has no slot."""
    sensitivities = activity.sensitivities if activity else ()
    if "unknown_requirements" in sensitivities:
        return {}, "не удалось определить, какие погодные условия нужны для этого занятия"
    if "site" in sensitivities:
        reason = "для этого занятия нужны данные об условиях непосредственно на месте"
        if weather.status == "unavailable":
            return {}, f"{reason}. Городской прогноз на эту дату тоже недоступен"
        hazards = weather.explain(weather.conditions(*window, sensitivities))
        reason += ". Доступен только городской прогноз"
        return {}, f"{reason}. По городу {hazards}" if hazards else reason
    if activity and activity.time in SOLAR_EVENT:
        event = (weather.solar or {}).get(activity.time)
        label = SOLAR_EVENT[activity.time]
        if event is None:
            return {}, f"в прогнозе отсутствует время события «{label}»"
        start = max(limits[0], event - 10)
        duration = 30
        if not limits[0] <= event < limits[1]:
            return {}, f"{label} в {clock(event)} выходит за заданные часы посещений"
        if start + duration > limits[1]:
            return {}, "в заданные часы не помещается получасовая остановка"
        starts = (start,)
    else:
        duration = min(duration, window[1] - window[0])
        starts = range(window[0], window[1] - duration + 1, 5) if duration >= 30 else ()
    slots, hazards = {}, set()
    for start in starts:
        conditions = weather.conditions(start, start + duration, sensitivities)
        if conditions:
            hazards.update(conditions)
        else:
            slots[start] = duration
    return slots, "" if slots else weather.explain(hazards) or "в заданные часы мало времени"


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
    activities: tuple[Activity, ...] = ()


def schedule(visits, weather, window, radius, *, activities=None, limits=None):
    activities = activities or {}
    limits = limits or window
    places = [p for p, _ in visits]
    roads = road_table(places)
    walking_possible = weather.status == "clear" or any(not row["hazards"] for row in (weather.hourly or {}).values())
    paths = road_table(places, walking=True) if walking_possible else {}
    midnight = datetime.combine(weather.date, time())
    rules = {}
    outdoor = {}
    for p in places:
        if p.kind != "indoor":
            slots = {}
            for activity in activities.get(p, (None,)):
                allowed, _ = outdoor_slots(weather, window, limits, activity,
                                           duration=60 if p.category == "restaurant" else 90)
                for start, duration in allowed.items():
                    linked = slots.setdefault((start, duration), [])
                    if activity:
                        linked.append(activity)
            outdoor[p] = sorted(slots.items(), key=lambda pair: (-len(pair[1]), pair[0]))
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
        return True

    @lru_cache(None)
    def transfer(a, b, departure):
        key = a.id, b.id
        walk_seconds, walk_metres = paths.get(key, (None, None))
        if walk_seconds is not None and walk_metres is not None and walk_metres <= 1500:
            minutes = max(5, 5 * ceil(walk_seconds / 300))
            if not weather.conditions(departure, departure + minutes):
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
            minute = limits[0]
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
                target = min(max(780, window[0]), window[1] - duration)
                if food and window[1] - window[0] >= 420 and target - 60 <= earliest <= target:
                    target = earliest
                if p.kind != "indoor":
                    slots = outdoor[p]
                    if food:
                        slots = sorted(slots, key=lambda pair: abs(pair[0][0] - target))
                else:
                    starts = range(max(earliest, window[0]), window[1] - duration + 1, 5)
                    if food:
                        starts = sorted(starts, key=lambda t: abs(t - target))
                    slots = (((start, duration), ()) for start in starts)
                slot = next((((start, length), linked) for (start, length), linked in slots
                             if start >= earliest and available(p, start, length)), None)
                if slot is None:
                    break
                (start, duration), linked = slot
                if food:
                    lunch_penalty = abs(start - target)
                known = p.id in rules and rules[p.id].is_open(midnight + timedelta(minutes=start))
                stops.append(Stop(p, start, start+duration, *leg, known, tuple(linked)))
                minute = start + duration
            else:
                preference = (len({activity for s in stops for activity in s.activities}),
                              any(s.place.category == "restaurant" for s in stops), len(stops),
                              sum(s.hours_known for s in stops), -lunch_penalty,
                              -sum(s.travel for s in stops), -sum(places.index(s.place) for s in stops))
                if preference > score:
                    best, score = stops, preference
    return best
