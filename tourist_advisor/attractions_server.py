import re
from dataclasses import asdict
from typing import Any

from mcp.server.fastmcp import FastMCP

from .attractions import MAX_DISTANCE, lookup_mediawiki
from .services import City, ServiceError


server = FastMCP("tourist-attractions")


def interest_query(interests):
    words = re.findall(r"[а-яёa-z]{3,}", interests.casefold())
    if any(word in {"гора", "горы", "гор", "горные", "горный", "холм", "холмы", "возвышенности", "смотровая", "смотровые"} for word in words):
        return "гора OR холм OR смотровая"
    stop_words = {"очень", "люблю", "интересует", "интересуют", "хочу", "посмотреть", "нравится", "нравятся"}
    return " ".join([word for word in words if word not in stop_words][:4])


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
    return {"places": [asdict(place) for place in places.values()],
            "interest_ids": sorted(interest_ids), "partial": partial}


if __name__ == "__main__":
    server.run(transport="stdio")
