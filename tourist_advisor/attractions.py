import re
from dataclasses import dataclass
from math import asin, cos, radians, sin, sqrt

from .mcp_client import call_tool
from .services import ServiceError, json_request


WIKI_API = "https://ru.wikipedia.org/w/api.php"
MAX_DISTANCE = 10_000
INACTIVE = re.compile(r"бывш|закрыт|ликвидирован|несохранив|утрачен|под открытым небом", re.I)
INDOOR_CATEGORY = re.compile(r"^(?:(?:художественные|исторические|краеведческие|литературные|мемориальные|научные|технические) )?(?:музеи\b|выставочные (?:залы|центры)\b)", re.I)
LANDSCAPE_TITLE = re.compile(r"\b(?:гора|горы|холм|холмы|возвышенность|смотровая площадка)\b", re.I)
OUTDOOR_CATEGORY = re.compile(r"^(?:парки\b|скверы\b|набережные\b|улицы\b|площади\b|сады\b|ботанические сады\b|памятники\b)", re.I)


@dataclass(frozen=True)
class Place:
    id: int
    title: str
    kind: str
    distance_m: int
    extract: str

    category: str = "sight"
    latitude: float | None = None
    longitude: float | None = None
    hours: str = ""
    hours_url: str = ""

    @property
    def url(self):
        if self.category == "restaurant":
            return f"https://www.openstreetmap.org/node/{-self.id}"
        return f"https://ru.wikipedia.org/?curid={self.id}"


@dataclass(frozen=True)
class PlacesReport:
    places: tuple[Place, ...]
    partial: bool = False


def distance_m(city, point):
    latitude, longitude = radians(city.latitude), radians(city.longitude)
    other_lat, other_lon = radians(point["lat"]), radians(point["lon"])
    a = sin((other_lat - latitude) / 2) ** 2
    a += cos(latitude) * cos(other_lat) * sin((other_lon - longitude) / 2) ** 2
    return round(12_742_000 * asin(sqrt(min(a, 1))))


def classify(title, extract, categories):
    if INACTIVE.search(title) or any(INACTIVE.search(category) for category in categories):
        return None
    indoor_title = re.search(r"\b(?:музей|музея|выставочный зал|выставочный центр)\b", title, re.I)
    if (indoor_title and any(INDOOR_CATEGORY.match(category) for category in categories)
            and not INACTIVE.search(extract)):
        return "indoor"
    if (re.search(r"\bнабережная\b", title, re.I) and re.search(r"\b(?:улица|набережная)\b", extract, re.I)):
        return "outdoor"
    if LANDSCAPE_TITLE.search(title) or any(OUTDOOR_CATEGORY.match(category) for category in categories):
        return "outdoor"
    return "unknown"


MEAL = re.compile(r"\b(?:ресторан\w*|поесть|покушать|перекус\w*|пообеда\w*|поужина\w*|ужин\w*|обед\w*|позавтрака\w*|еда|еды|еду)\b", re.I)


def wants_meal(text):
    return bool(MEAL.search(text))


class AttractionsAgent:
    def __init__(self, model):
        self.model = model

    def find(self, city, interests):
        try:
            result = call_tool("tourist_advisor.attractions_server", "search_attractions",
                               latitude=city.latitude, longitude=city.longitude, interests=interests)
            places = [Place(**row) for row in result["places"]]
            partial = result["partial"]
            interest_ids = set(result.get("interest_ids", []))
        except (ServiceError, KeyError, TypeError):
            return PlacesReport((), True)

        candidates = sorted(places, key=lambda place: (place.id not in interest_ids, place.distance_m, place.id))
        if "набережная" in interests.casefold():
            candidates.sort(key=lambda p: "набережн" not in p.title.casefold())
        indoor = [place for place in candidates if place.kind == "indoor" and place.category != "restaurant"]
        other = [place for place in candidates if place.kind != "indoor" and place.category != "restaurant"]
        food = [p for p in candidates if p.category == "restaurant"]
        food.sort(key=lambda p: (p.kind != "indoor", p.distance_m))
        candidates = indoor[:8] + food[:10] + other[:12]
        if not candidates:
            return PlacesReport((), partial)

        try:
            result = self.model.ask(
                "Упорядочь туристически интересные объекты по интересам пользователя. "
                "Ставь прямые и близкие совпадения первыми: для запроса о горах это возвышенности, холмы, "
                "природные парки и смотровые площадки. Исключи технические объекты и статьи о районах. "
                "Верни только переданные ID. Сохрани подходящие музеи как запасные варианты.",
                {"interests": interests, "places": [
                    {"id": p.id, "title": p.title, "kind": p.kind,
                     "distance_m": p.distance_m, "description": p.extract} for p in candidates
                ]},
                {"ids": {"type": "array", "items": {"type": "integer"}}},
            )
            ordered = result.get("ids")
            if isinstance(ordered, list):
                by_id = {p.id: p for p in candidates}
                matched = list(dict.fromkeys(i for i in ordered if type(i) is int and i in by_id))
                ranked = [by_id[i] for i in matched]
                ranked.extend(p for p in candidates if (p.kind == "indoor" or p.category == "restaurant") and p.id not in matched)
                if "набережная" in interests.casefold():
                    direct = [p for p in candidates if p.kind == "outdoor" and "набережн" in p.title.casefold()]
                    ranked = direct + [p for p in ranked if p not in direct]
                return PlacesReport(tuple(ranked), partial)
        except ServiceError:
            pass
        fallback = indoor[:8] + food[:10] + [place for place in other[:12] if place.kind == "outdoor"]
        fallback.sort(key=lambda place: place.id not in interest_ids)
        return PlacesReport(tuple(fallback), partial)


def lookup_mediawiki(city, query):
    data = json_request(WIKI_API, params={
        **query, "action": "query", "format": "json", "formatversion": 2,
        "prop": "coordinates|categories|extracts", "cllimit": 500,
        "clshow": "!hidden", "exintro": 1, "explaintext": 1, "exlimit": 20,
    })
    places = []
    try:
        for page in data.get("query", {}).get("pages", []):
            if not page.get("coordinates") or page.get("ns") != 0:
                continue
            distance = distance_m(city, page["coordinates"][0])
            if distance > MAX_DISTANCE:
                continue
            categories = [c["title"].split(":", 1)[-1] for c in page.get("categories", [])]
            extract = page.get("extract", "")[:600]
            kind = classify(page["title"], extract, categories)
            if kind is not None:
                places.append(Place(page["pageid"], page["title"], kind, distance, extract,
                                    latitude=page["coordinates"][0]["lat"], longitude=page["coordinates"][0]["lon"]))
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        raise ServiceError("Некорректная выдача MediaWiki") from exc
    return places
