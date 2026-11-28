from dataclasses import asdict
from typing import Any

from mcp.server.fastmcp import FastMCP

from .attractions import MAX_DISTANCE, lookup_mediawiki
from .services import City, ServiceError


server = FastMCP("tourist-attractions")


@server.tool(structured_output=True)
def search_attractions(latitude: float, longitude: float) -> dict[str, Any]:
    """Найти статьи о достопримечательностях и музеях вокруг координат."""
    city = City(0, "", latitude, longitude, "", "", "")
    searches = (
        {"generator": "geosearch", "ggscoord": f"{latitude}|{longitude}",
         "ggsradius": MAX_DISTANCE, "ggslimit": 30},
        {"generator": "search", "gsrnamespace": 0, "gsrlimit": 12,
         "gsrsearch": f"nearcoord:10km,{latitude},{longitude} музей"},
    )
    places = {}
    partial = False
    for search in searches:
        try:
            for place in lookup_mediawiki(city, search):
                places[place.id] = place
        except ServiceError:
            partial = True
    return {"places": [asdict(place) for place in places.values()], "partial": partial}


if __name__ == "__main__":
    server.run(transport="stdio")
