from dataclasses import asdict
from typing import Any

from mcp.server.fastmcp import FastMCP

from .services import find_cities, json_request
from .weather import DAILY_FIELDS, FORECAST_URL


server = FastMCP("tourist-weather")


@server.tool(structured_output=True)
def geocode_city(name: str) -> dict[str, Any]:
    """Найти населённый пункт и его координаты по названию."""
    return {"cities": [asdict(city) for city in find_cities(name)]}


@server.tool(structured_output=True)
def get_forecast(latitude: float, longitude: float, timezone: str) -> dict[str, Any]:
    """Получить суточные прогнозы Open-Meteo в местном часовом поясе."""
    return json_request(FORECAST_URL, params={
        "latitude": latitude, "longitude": longitude,
        "hourly": "temperature_2m,weather_code,precipitation,precipitation_probability,wind_gusts_10m",
        "timezone": timezone, "forecast_days": 16, "daily": ",".join(DAILY_FIELDS),
    })


if __name__ == "__main__":
    server.run(transport="stdio")
