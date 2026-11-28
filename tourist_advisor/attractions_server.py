import re
from dataclasses import asdict, replace
from typing import Any

from mcp.server.fastmcp import FastMCP

from .attractions import MAX_DISTANCE, Place, distance_m, lookup_mediawiki, wants_meal
from .services import City, ServiceError, json_request


server = FastMCP("tourist-attractions")


def interest_query(interests):
    words = re.findall(r"[а-яёa-z]{3,}", interests.casefold())
    if "набережная" in words:
        return "intitle:набережная"
    if any(word in {"гора", "горы", "гор", "горные", "горный", "холм", "холмы", "возвышенности", "смотровая", "смотровые"} for word in words):
        return "гора OR холм OR смотровая"
    stop_words = {"очень", "люблю", "интересует", "интересуют", "хочу", "посмотреть", "нравится", "нравятся"}
    return " ".join([word for word in words if word not in stop_words][:4])


CUISINES = {"russian": "русская кухня", "japanese": "японская кухня", "italian": "итальянская кухня",
            "balkan": "балканская кухня", "asian": "азиатская кухня", "pizza": "пицца", "burger": "бургеры",
            "international": "международная кухня", "georgian": "грузинская кухня", "sushi": "суши",
            "steak_house": "стейки", "ramen": "рамен", "mexican": "мексиканская кухня"}


def lookup_restaurants(city):
    data = json_request("https://photon.komoot.io/reverse", params={
        "lat": city.latitude, "lon": city.longitude, "radius": 10, "osm_tag": "amenity:restaurant", "limit": 50,
    })
    nodes = {str(props["osm_id"]): props for row in data.get("features", [])
             if (props := row.get("properties", {})).get("osm_type") == "N" and props.get("osm_id")}
    if not nodes:
        return []
    details = json_request("https://api.openstreetmap.org/api/0.6/nodes.json", params={"nodes": ",".join(nodes)})
    places = []
    for row in details.get("elements", []):
        tags = row.get("tags", {})
        if tags.get("amenity") != "restaurant" or not tags.get("name") or tags.get("access") == "private":
            continue
        dist = distance_m(city, row)
        if dist > MAX_DISTANCE:
            continue
        indoor = (tags.get("indoor_seating") == "yes" or tags.get("indoor") == "yes"
                  or bool(tags.get("level") or tags.get("addr:floor")))
        indoor = indoor and tags.get("indoor_seating") != "no" and tags.get("location") not in {"outdoor", "roof", "rooftop"}
        props = nodes[str(row["id"])]
        address = ", ".join(filter(None, (props.get("street"), props.get("housenumber"))))
        cuisines = [CUISINES.get(key, key.replace("_", " ")) for key in tags.get("cuisine", "").split(";") if key]
        facts = []
        if cuisines:
            facts.append("По данным карты здесь предлагают следующее: " + ", ".join(cuisines) + ".")
        if address:
            facts.append("Адрес по карте — " + address + ".")
        places.append(Place(-row["id"], tags["name"], "indoor" if indoor else "unknown",
                            dist, " ".join(facts) or "Это ресторан.", "restaurant", row["lat"], row["lon"],
                            tags.get("opening_hours", "")))
    return places


def museum_hours(city, places):
    # Match the museum itself, not the closest shop or another branch.
    data = json_request("https://photon.komoot.io/reverse", params={
        "lat": city.latitude, "lon": city.longitude, "radius": 10, "osm_tag": "tourism:museum", "limit": 50,
    })
    for kind, key in (("node", "N"), ("way", "W"), ("relation", "R")):
        ids = [str(p["osm_id"]) for f in data.get("features", [])
               if (p := f.get("properties", {})).get("osm_type") == key]
        if not ids:
            continue
        rows = json_request(f"https://api.openstreetmap.org/api/0.6/{kind}s.json", params={kind+"s": ",".join(ids)})
        for row in rows.get("elements", []):
            tags = row.get("tags", {})
            if not tags.get("opening_hours"):
                continue
            names = {tags.get("wikipedia", "").removeprefix("ru:"), tags.get("name"), tags.get("official_name")}
            for place in list(places.values()):
                if place.title in names:
                    places[place.id] = replace(place, hours=tags["opening_hours"],
                                               hours_url=f"https://www.openstreetmap.org/{kind}/{row['id']}")


@server.tool(structured_output=True)
def search_attractions(latitude: float, longitude: float, interests: str = "") -> dict[str, Any]:
    """Найти достопримечательности, музеи и объекты по интересам вокруг координат."""
    city = City(0, "", latitude, longitude, "", "", "")
    near = f"nearcoord:10km,{latitude},{longitude}"
    keyword_search = {"generator": "search", "gsrnamespace": 0, "gsrlimit": 12}
    searches = [
        ({"generator": "geosearch", "ggscoord": f"{latitude}|{longitude}",
          "ggsradius": MAX_DISTANCE, "ggslimit": 30}, False),
        ({**keyword_search, "gsrsearch": f"{near} музей"}, False),
    ]
    keywords = interest_query(interests)
    if keywords:
        searches.append(({**keyword_search, "gsrsearch": f"{near} {keywords}"}, True))

    places = {}
    interest_ids = set()
    partial = False
    for search, is_thematic in searches:
        try:
            for place in lookup_mediawiki(city, search):
                if place.id not in places or len(place.extract) > len(places[place.id].extract):
                    places[place.id] = place
                if is_thematic:
                    interest_ids.add(place.id)
        except ServiceError:
            partial = True
    try:
        museum_hours(city, places)
    except ServiceError:
        pass
    if wants_meal(interests):
        try:
            for place in lookup_restaurants(city):
                places[place.id] = place
        except ServiceError:
            partial = True
    return {"places": [asdict(place) for place in places.values()],
            "interest_ids": sorted(interest_ids), "partial": partial}


if __name__ == "__main__":
    server.run(transport="stdio")
